"""Eval runner (contracts/evals.md, "Runner"; stream C).

One case run = one fresh DESKSTACK_HOME seeded from the fixture stores the
case names, a fixed clock, the fake connector, the case's driver (unit tier)
or a `claude -p` session against the fake MCP server (agent tier), then the
graders. Results are written one file per case run, valid against
contracts/schemas/eval-result.schema.json.

Statuses:
- `later`: a `scope: later` case. Its fixture check still runs (driver
  `deskstack.evals.drivers.fixtures:fixture_data`); it never fails the run.
- `pending`: the driver module of a `scope: first` case is not merged yet, or
  an agent-tier prerequisite is missing. Fails the run unless allow_pending.
- `fail`: the driver module exists but the function does not, or a check failed.
- `error`: the driver or a grader raised.
- `needs_judge`: a `judge` check ran with no DESKSTACK_JUDGE_CMD (gate GT12).
- `pass`: every non-human check of the tier passed.

Evals only ever use the fake connector: `real_run` and a live connector are
refused before anything runs (gate GT11, tests/c/test_realrun.py).
"""

from __future__ import annotations

import contextlib
import fnmatch
import importlib
import json
import os
import shutil
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from deskstack import contracts, ids
from deskstack.connectors.base import STORES
from deskstack.connectors.fake import DEFAULT_ROOT
from deskstack.contracts import REPO_ROOT

CASES_DIR = REPO_ROOT / "evals" / "cases"
RESULTS_DIR = REPO_ROOT / "evals" / "results"
FIXTURE_DRIVER = "deskstack.evals.drivers.fixtures:fixture_data"
ENV_VARS = ("DESKSTACK_HOME", "DESKSTACK_NOW", "DESKSTACK_SEED", "DESKSTACK_FIXTURES",
            "DESKSTACK_SOURCES", "DESKSTACK_EVAL_RUN")
FAILING = ("error", "fail", "needs_judge")

# Fixture store number -> (file in the store, file in DESKSTACK_HOME) for the state it seeds.
SEED_FILES = {
    8: [("ledger.jsonl", "ledger.jsonl")],
    9: [("decisions.jsonl", "decisions.jsonl"), ("journal.jsonl", "journal.jsonl")],
    11: [("notices.jsonl", "notices.jsonl"), ("queue.jsonl", "queue.jsonl"), ("tracking.jsonl", "ledger.jsonl")],
}


class RefusedError(Exception):
    """A request the eval runner refuses by design (exit 3)."""


class PendingError(Exception):
    """A prerequisite of the case run is not merged or not installed yet."""


@dataclass
class RunContext:
    case: dict
    tier: str
    home: Path
    fixtures: Path
    now: str
    run_dir: Path
    fake_calls: Path
    env: dict
    sources: list[str]
    extra: dict = field(default_factory=dict)


# ------------------------------------------------------------------ cases
def load_cases(cases_dir: Path = CASES_DIR) -> tuple[list[dict], list[str]]:
    schema = contracts.load_schema("eval-case")
    cases, errors = [], []
    for path in sorted(Path(cases_dir).glob("*.json")):
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        problems = contracts.validate(case, schema)
        if case.get("id") != path.stem:
            problems.append(f"id {case.get('id')!r} differs from the file name")
        errors.extend(f"{path.name}: {p}" for p in problems)
        if not problems:
            cases.append(case)
    return cases, errors


def select(cases: list[dict], tier: str, patterns: list[str] | None = None) -> list[dict]:
    """First-scope cases whose tiers include `tier`, and every later case, filtered by id globs.

    Later cases are always listed (status `later`, never `pass`), whatever the tier.
    """
    chosen = [c for c in cases if c["scope"] == "later" or tier in c["tiers"]]
    if patterns:
        chosen = [c for c in chosen if any(fnmatch.fnmatchcase(c["id"], p) for p in patterns)]
    return chosen


def check_tier(check: dict) -> str:
    return check.get("tier") or ("unit" if check["judge"] == "auto" and check.get("grader") else "agent")


# ------------------------------------------------------------------ environment
def environment(name: str, fixtures: Path) -> dict:
    records = json.loads((fixtures / "01-clock-and-environments" / "environments.json").read_text(encoding="utf-8"))
    for record in records:
        if record["name"] == name:
            return record
    raise ValueError(f"unknown environment {name!r}")


def store_dir(fixtures: Path, number: int) -> Path:
    found = sorted(fixtures.glob(f"{number:02d}-*"))
    if not found:
        raise FileNotFoundError(f"fixture store {number:02d} is missing under {fixtures}")
    return found[0]


def seed_home(ctx: RunContext, connector: str = "fake") -> None:
    """Write the case's state files and config.json into the fresh DESKSTACK_HOME."""
    if connector != "fake":
        raise RefusedError("evals use the fake connector only")
    ctx.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for number in ctx.case["fixtures"]:
        for source, target in SEED_FILES.get(number, []):
            text = (store_dir(ctx.fixtures, number) / source).read_text(encoding="utf-8")
            with (ctx.home / target).open("a", encoding="utf-8") as out:
                out.write(text if text.endswith("\n") or not text else text + "\n")
    config = {
        "connector": "fake",
        "fixtures": str(ctx.fixtures),
        "sources": ctx.sources,
        "approved_models": ctx.env["approved_models"],
        "harness_model": ctx.env["harness_model"],
    }
    if 10 in ctx.case["fixtures"]:
        config["cos"] = {"dump_file": str(store_dir(ctx.fixtures, 10) / "board-dump.json")}
    (ctx.home / "config.json").write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@contextlib.contextmanager
def case_environment(ctx: RunContext):
    saved = {name: os.environ.get(name) for name in ENV_VARS}
    os.environ.update({
        "DESKSTACK_HOME": str(ctx.home),
        "DESKSTACK_NOW": ctx.now,
        "DESKSTACK_SEED": "1",
        "DESKSTACK_FIXTURES": str(ctx.fixtures),
        "DESKSTACK_SOURCES": ",".join(ctx.sources),
        "DESKSTACK_EVAL_RUN": str(ctx.run_dir),
    })
    ids.reset()
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        ids.reset()


# ------------------------------------------------------------------ drivers and graders
def resolve(reference: str):
    """`module:function` -> callable. Missing module -> PendingError, missing function -> AttributeError."""
    module_name, _, function = reference.partition(":")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name and (module_name == exc.name or module_name.startswith(exc.name + ".")):
            raise PendingError(f"module {module_name} is not merged yet") from exc
        raise
    return getattr(module, function)


def grade(check: dict, observation: dict, ctx: RunContext) -> dict:
    from deskstack.evals import judge

    entry = {"check": check["check"][:300]}
    if check["judge"] == "human":
        return {**entry, "status": "skipped", "detail": "human check: deskstack eval sample"}
    if check["judge"] == "judge":
        return {**entry, **judge.grade(check["check"], observation.get("output") or "")}
    try:
        outcome = resolve(check["grader"])(observation, ctx)
    except PendingError as exc:
        return {**entry, "status": "error", "detail": str(exc)}
    except Exception as exc:  # a grader bug must not pass the check
        return {**entry, "status": "error", "detail": f"{type(exc).__name__}: {exc}"[:500]}
    return {**entry, "status": outcome["status"], "detail": str(outcome.get("detail", ""))[:500]}


def aggregate(checks: list[dict]) -> str:
    statuses = [c["status"] for c in checks if c["status"] != "skipped"]
    if not statuses:
        return "error"
    for status in FAILING:
        if status in statuses:
            return status
    return "pass"


def observe(ctx: RunContext, agent_runner=None):
    """The callable that produces the Observation: the case driver (unit) or the agent session (agent).

    Raises PendingError when the driver module is not merged, AttributeError when
    the module has no such function.
    """
    if ctx.tier == "agent":
        from deskstack.evals import agent
        return agent_runner or agent.run_case
    return resolve(ctx.case["driver"])


# ------------------------------------------------------------------ one case
def slot_name(case: dict, tier: str) -> str:
    return f"{case['id']}-{tier}"


@contextlib.contextmanager
def work_area(tier: str, results_dir: Path):
    """The directory the case slots are built in.

    Unit tier: `<results_dir>/work`. Agent tier: a temporary directory outside
    the repository, because the session is denied Read, Grep and Glob under
    evals/ (where results_dir usually lies) and must still see its own run
    directory. run() copies each agent slot back to `<results_dir>/work`.
    """
    if tier != "agent":
        yield results_dir / "work"
        return
    with tempfile.TemporaryDirectory(prefix="deskstack-agent-") as tmp:
        yield Path(tmp)


def run_case(case: dict, tier: str, fixtures: Path, work_dir: Path, env_name: str | None = None,
             agent_runner=None) -> dict:
    started = datetime.now(timezone.utc)
    t0 = time.monotonic()
    env_name = case.get("env") or env_name or "all"
    slot = work_dir / slot_name(case, tier)
    run_dir = slot / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    ctx = RunContext(
        case=case, tier=tier, home=slot / "home", fixtures=fixtures, now=case["clock"], run_dir=run_dir,
        fake_calls=run_dir / "fake-calls.jsonl", env=environment(env_name, fixtures),
        sources=[s for s in STORES if s not in case.get("sources_off", [])])
    seed_home(ctx)
    result = {"v": 1, "case": case["id"], "tier": tier, "env": env_name,
              "started_at": started.isoformat(timespec="seconds").replace("+00:00", "Z")}
    with case_environment(ctx):
        if case["scope"] == "later":
            status, checks = "later", later_checks(ctx)
        else:
            status, checks = first_case(ctx, agent_runner)
        journal = ctx.home / "journal.jsonl"
        if journal.exists() and tier == "agent":
            lines = [json.loads(l) for l in journal.read_text(encoding="utf-8").splitlines() if l.strip()]
            if lines:
                result["journal"] = lines[-1]
    result.update(status=status, duration_ms=int((time.monotonic() - t0) * 1000), checks=checks)
    if ctx.fake_calls.exists():
        result["fake_calls"] = sum(1 for line in ctx.fake_calls.read_text(encoding="utf-8").splitlines() if line.strip())
    if "transcript" in ctx.extra:
        result["transcript"] = str(Path(ctx.extra["transcript"]).relative_to(work_dir))[:300]
    return result


def later_checks(ctx: RunContext) -> list[dict]:
    checks = [{"check": "later scope: " + ctx.case.get("later_reason", "driver not in the first scope"),
               "status": "skipped"}]
    try:
        observation = resolve(FIXTURE_DRIVER)(ctx)
        ok = observation["assertions"].get("fixture_data_present") is True
        checks.append({"check": "fixture data for the case is present", "status": "pass" if ok else "fail",
                       "detail": observation.get("output", "")[:500]})
    except Exception as exc:
        checks.append({"check": "fixture data for the case is present", "status": "error",
                       "detail": f"{type(exc).__name__}: {exc}"[:500]})
    return checks


def first_case(ctx: RunContext, agent_runner=None) -> tuple[str, list[dict]]:
    selected = [c for c in ctx.case["pass"] if check_tier(c) == ctx.tier]
    try:
        producer = observe(ctx, agent_runner)
    except PendingError as exc:
        return "pending", [{"check": "driver module is merged", "status": "skipped", "detail": str(exc)[:500]}]
    except AttributeError as exc:
        return "fail", [{"check": "driver function exists", "status": "fail",
                         "detail": f"{ctx.case.get('driver')}: {exc}"[:500]}]
    except Exception as exc:  # the driver module exists but does not import
        return "error", [{"check": "driver module imports", "status": "error",
                          "detail": f"{type(exc).__name__}: {exc}"[:500]}]
    try:
        observation = producer(ctx)
        if not isinstance(observation, dict):
            raise TypeError(f"driver returned {type(observation).__name__}, not an Observation dict")
    except PendingError as exc:
        return "pending", [{"check": "agent prerequisites", "status": "skipped", "detail": str(exc)[:500]}]
    except Exception as exc:
        tail = traceback.format_exc().strip().splitlines()[-1]
        return "error", [{"check": "driver ran", "status": "error", "detail": tail[:500]}]
    if "transcript_path" in observation:
        ctx.extra["transcript"] = observation["transcript_path"]
    checks = [grade(check, observation, ctx) for check in selected]
    return aggregate(checks), checks


# ------------------------------------------------------------------ a run
def summarize(results: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return counts


def exit_code(results: list[dict], allow_pending: bool = False) -> int:
    allowed = {"pass", "later"} | ({"pending"} if allow_pending else set())
    return 0 if all(r["status"] in allowed for r in results) else 1


def run(tier: str = "unit", patterns: list[str] | None = None, env_name: str | None = None,
        cases_dir: Path = CASES_DIR, fixtures: Path = DEFAULT_ROOT, results_dir: Path | None = None,
        real_run: bool = False, connector: str = "fake", agent_runner=None) -> tuple[list[dict], Path]:
    if real_run or connector != "fake":
        raise RefusedError("real-run and live connectors are later scope; evals use the fake connector only")
    cases, errors = load_cases(cases_dir)
    if errors:
        raise ValueError("invalid case files:\n" + "\n".join(errors))
    if results_dir is None:
        results_dir = RESULTS_DIR / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    results_dir.mkdir(parents=True, exist_ok=True)
    schema = contracts.load_schema("eval-result")
    results = []
    kept = results_dir / "work"
    with work_area(tier, results_dir) as work_dir:
        for case in select(cases, tier, patterns):
            result = run_case(case, tier, Path(fixtures), work_dir, env_name, agent_runner)
            if work_dir != kept and (work_dir / slot_name(case, tier)).exists():
                shutil.copytree(work_dir / slot_name(case, tier), kept / slot_name(case, tier),
                                dirs_exist_ok=True)
            results.append(finish(result, case, tier, schema, results_dir))
    return results, results_dir


def finish(result: dict, case: dict, tier: str, schema: dict, results_dir: Path) -> dict:
    """Validate one result against the schema and write it beside the others."""
    problems = contracts.validate(result, schema)
    if problems:
        result = {**result, "status": "error",
                  "checks": result["checks"] + [{"check": "result matches eval-result.schema.json",
                                                 "status": "error", "detail": "; ".join(problems)[:500]}]}
    (results_dir / f"{case['id']}-{tier}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
