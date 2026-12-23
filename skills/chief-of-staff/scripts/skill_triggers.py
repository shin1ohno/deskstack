#!/usr/bin/env python3
"""Name every skill whose trigger holds for a task: the brief's Skills: line.

Two overlays classify every skill a worker might read. cos/CONTROLLER.md in
the deployed pstack version (under --pstack-root) holds the vendored pstack rows;
references/skills.md next to this script holds the events; the site reference
(--site-reference, default ~/.config/deskstack/skills-site.md, written by the
host's setup) holds the owner's and the synced rows. Without a site reference
there are no owner or synced rows. Each row has a class (playbook, situational, owner, never),
the events that fire it, and desc-sha, the first 12 hex digits of SHA-256 over
the skill's whitespace-collapsed description.

  list                       Print every row, its path and its mark.
  scan-owner --task-dir D    Print the skill names the owner's request names.
  line --task-dir D --attempt N --events E,...  [--owner S,...]
       [--declined S:R,...] [--also S:R,...] [--carry REPORT] [--kits PLAN]
                             Write D/skills-<N>.md and print one Skills: line.
                             --kits copies the kits of a composed launch plan
                             (bin/worker-profile prepare --events ...) to
                             D/kits-<N>.json; the index then lists them.
  check --brief D/brief-<N>.md
                             Exit 0 when the brief's Skills: line is what
                             `line` prints now; else 1, one line per gate.
  record --task-dir D --attempt N
                             Validate D/skills-report-<N>.json.
  stats [--since YYYY-MM-DD] Aggregate the skills records of every host from the
                             ledger service, else every report under the state dir.

Every command takes --pstack-root (default ~/.agents/pstack), --home (default
~), --reference (default references/skills.md beside this script) and
--site-reference (default ~/.config/deskstack/skills-site.md; absent = none).
Standard library only. Each check gate is one `if` line marked `# gate: <name>`;
test_skill_triggers.py disables each in turn and expects its bad fixture to pass.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REFERENCE = HERE.parent / "references" / "skills.md"
DEFAULT_PSTACK_ROOT = "~/.agents/pstack"
DEFAULT_SITE_REFERENCE = "~/.config/deskstack/skills-site.md"
CLASSES = ("playbook", "situational", "owner", "never")
TIMINGS = ("playbook", "start", "step", "auto")
AUTO_EVENTS = ("before-done",)
BUDGET_BYTES = 49152
# tasks.py task kinds that require one of these events on the Skills: line. Each kind lists every event that
# can be what the task delivers, so a brief never declares one that does not hold: a plan task may end in a
# diagnosis, and a review may have no diff (an audit, a plan or design review).
KIND_EVENTS = {
    "plan": ("plan", "investigation", "diagnosis-live", "diagnosis-artifact"),
    "review": ("review-diff", "review-no-diff"),
    "research": ("investigation", "web-research", "diagnosis-live", "diagnosis-artifact", "review-no-diff"),
}
RETIRED_LINES = ("Pstack:", "Method:", "Review method:")
SKIP_REASONS = ("event-did-not-occur", "owner-only", "never-class", "absent-on-host")
SKIP_PREFIXES = ("override:", "conflict:", "other:")
NAMED = ("now", "later", "owner", "also", "no")
FIRED = ("start", "mid", "end")
KIT_FIELDS = ("kits", "kit_reasons", "kits_sha", "kit_delivery", "kit_file", "at_trigger", "on_demand")
STATUSES = ("used", "skipped", "missing")
NAME_RE = r"[a-z0-9][a-z0-9/-]*"
VERSION_RE = r"[0-9a-f]{12}-r[0-9]+"
PAIR_RE = re.compile(r"\A(%s):([A-Za-z0-9._-]+)\Z" % NAME_RE)
FIRST_RECORD_MONTH = "2026-12"   # tasks.py asks for a skills report since 2026-12-12 (SKILLS_GATE_SINCE)
PAGE_SECONDS = 10.0              # one page of records; the first one may have to renew the AWS session
NOT_MEASURED = "not measured"
LINE_RE = re.compile(r"\ASkills: events=(\S+) owner=(\S+) declined=(\S+) also=(\S+) index=(\S+?)\. ")


class Refusal(Exception):
    """A request the helper will not turn into a line, or an unreadable overlay."""


# --- descriptions and digests ------------------------------------------------

def collapse(text):
    return " ".join(text.split())


def description(path):
    """The text desc-sha covers: a SKILL.md frontmatter description, or the
    first three non-empty lines of a playbook."""
    text = Path(path).read_text(encoding="utf-8")
    if Path(path).name != "SKILL.md":
        return collapse(" ".join([line for line in text.split("\n") if line.strip()][:3]))
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise Refusal("%s has no frontmatter" % path)
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise Refusal("%s has no frontmatter end" % path)
    front = lines[1:end]
    for i, line in enumerate(front):
        if not line.startswith("description:"):
            continue
        value = line[len("description:"):].strip()
        parts = [] if value in (">", "|", ">-", "|-", ">+", "|+") else [value]
        for more in front[i + 1:]:
            if more and not more[0].isspace():
                break
            parts.append(more.strip())
        text = collapse(" ".join(parts))
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1]
        return text
    raise Refusal("%s has no description" % path)


def desc_sha(path):
    return hashlib.sha256(description(path).encode("utf-8")).hexdigest()[:12]


# --- overlays ----------------------------------------------------------------

def table(text, heading, where):
    """Rows of the first Markdown table under `## <heading>`, header dropped."""
    match = re.search(r"^## " + re.escape(heading) + r"\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not match:
        raise Refusal("%s has no '## %s' table" % (where, heading))
    rows = []
    for raw in match.group(1).split("\n"):
        if not raw.startswith("|"):
            if rows:
                break
            continue
        cells = [cell.strip() for cell in raw.strip().strip("|").split("|")]
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    if len(rows) < 2:
        raise Refusal("%s '## %s' has no rows" % (where, heading))
    return rows[1:]


class Overlay:
    """The events and every classified row, with paths resolved on this host.
    `version` names a deployed pstack version; by default CURRENT does."""

    def __init__(self, pstack_root=DEFAULT_PSTACK_ROOT, home="~", reference=DEFAULT_REFERENCE, version=None,
                 site_reference=DEFAULT_SITE_REFERENCE):
        self.home = Path(os.path.abspath(os.path.expanduser(home)))
        root = Path(os.path.abspath(os.path.expanduser(pstack_root)))
        if version is None:
            current = root / "CURRENT"
            if not current.is_file():
                raise Refusal("%s is missing: pstack is not deployed on this host" % current)
            version = current.read_text(encoding="utf-8").strip()
            if not re.fullmatch(VERSION_RE, version):
                raise Refusal("%s does not hold a version directory name" % current)
        self.version_dir = root / version
        self.worker = self.version_dir / "cos" / "WORKER.md"
        reference = Path(reference)
        try:
            ref_text = reference.read_text(encoding="utf-8")
            controller = self.version_dir / "cos" / "CONTROLLER.md"
            ctl_text = controller.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise Refusal("overlay unreadable: %s" % exc)
        site_path = Path(os.path.expanduser(str(site_reference)))
        try:
            site_text = site_path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            site_text = None   # no site reference: no owner or synced rows
        except (OSError, UnicodeDecodeError) as exc:
            raise Refusal("site reference unreadable: %s" % exc)
        self.events = {}
        for cells in table(ref_text, "Events", "references/skills.md"):
            if len(cells) != 3 or not re.fullmatch(NAME_RE, cells[0]) or cells[1] not in TIMINGS \
                    or cells[0] in self.events:
                raise Refusal("references/skills.md event row is malformed: %s" % " | ".join(cells))
            self.events[cells[0]] = {"timing": cells[1], "cond": cells[2]}
        self.rows = {}
        tables = [("pstack", ctl_text, "Skills", "%s/cos/CONTROLLER.md" % version)]
        if site_text is not None:
            tables += [("owner", site_text, "Owner skills", str(site_path)),
                       ("synced", site_text, "Synced skills", str(site_path))]
        for source, text, heading, where in tables:
            for cells in table(text, heading, where):
                if len(cells) != 5 or not re.fullmatch(NAME_RE, cells[0]) or cells[1] not in CLASSES \
                        or cells[0] in self.rows or not re.fullmatch(r"[0-9a-f]{12}|-", cells[3]):
                    raise Refusal("%s row is malformed: %s" % (where, " | ".join(cells)))
                events = [] if cells[2] == "-" else cells[2].split(",")
                self.rows[cells[0]] = {"source": source, "cls": cells[1], "events": events, "desc": cells[3],
                                       "note": cells[4], "path": self.resolve(source, cells[0])}

    def resolve(self, source, name):
        if source == "pstack":
            if name.startswith("playbooks/"):
                return self.version_dir / "skills" / "poteto-mode" / (name + ".md")
            if name == "poteto-mode":
                return self.version_dir / "skills" / "poteto-mode"
            return self.version_dir / "skills" / name / "SKILL.md"
        if source == "owner":
            for base in (self.home / ".agents" / "skills", self.home / ".claude" / "skills"):
                if (base / name / "SKILL.md").is_file():
                    return base / name / "SKILL.md"
            return self.home / ".agents" / "skills" / name / "SKILL.md"
        found = sorted(glob.glob(str(self.home / ".claude" / "skills" / "synced" / "*" / name / "SKILL.md")))
        return Path(found[0]) if found else self.home / ".claude" / "skills" / "synced" / "*" / name / "SKILL.md"

    def mark(self, name):
        """'' for a file whose description matches its row, else 'stale' or 'absent'."""
        row = self.rows[name]
        if row["desc"] == "-":
            return ""
        if not row["path"].is_file():
            return "absent"
        try:
            return "" if desc_sha(row["path"]) == row["desc"] else "stale"
        except (Refusal, OSError, UnicodeDecodeError):
            return "stale"

    def fired_by(self, event):
        return [name for name, row in self.rows.items() if event in row["events"]]


# --- problems shared by `line` (refusal) and `check` (gates) ------------------

def event_problems(ov, events):
    bad = ["unknown event %s" % e for e in events if e not in ov.events]
    playbooks = [e for e in events if e in ov.events and ov.events[e]["timing"] == "playbook"]
    if len(playbooks) > 1:
        bad.append("more than one playbook event: %s" % ",".join(playbooks))
    return bad


def class_problems(ov, owner, also, declined):
    bad = []
    for name in owner:
        if name not in ov.rows:
            bad.append("owner= names an unknown skill %s" % name)
        elif ov.rows[name]["cls"] == "never":
            bad.append("owner= names %s, which never runs in a worker: %s" % (name, ov.rows[name]["note"]))
    for name in [n for n, _ in also]:
        if name not in ov.rows:
            bad.append("also= names an unknown skill %s" % name)
        elif ov.rows[name]["cls"] not in ("playbook", "situational"):
            bad.append("also= names %s of class %s; only playbook and situational skills may"
                       % (name, ov.rows[name]["cls"]))
    for name in [n for n, _ in declined]:
        if name not in ov.rows:
            bad.append("declined= names an unknown skill %s" % name)
    return bad


def kind_problems(kind, events):
    need = KIND_EVENTS.get(kind)
    if need and not set(need) & set(events):
        return ["task_kind %s needs one of the events %s" % (kind, ",".join(need))]
    return []


def owner_problems(candidates, owner, declined):
    listed = set(owner) | {n for n, _ in declined}
    return ["the owner named %s; put it on owner= or declined=" % n for n in candidates if n not in listed]


# --- the owner's words ---------------------------------------------------------

def owner_text(task_dir):
    """The owner's request text from owner-request.json, or None without one."""
    path = Path(task_dir) / "owner-request.json"
    if not path.is_file():
        return None
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or receipt.get("schema") != "owner-request-v1" \
            or not isinstance(receipt.get("source_path"), str):
        raise Refusal("%s is not an owner-request-v1 receipt" % path)
    return Path(receipt["source_path"]).read_text(encoding="utf-8")


def scan_owner(ov, text):
    """Row names the text invokes explicitly: /name, $name, name skill,
    nameスキル, name を使って, name使って, pstackのname."""
    found = []
    for key in ov.rows:
        for name in {key, key.split("/")[-1]}:
            n = re.escape(name)
            word = r"(?<![A-Za-z0-9_-])%s(?![A-Za-z0-9_-])" % n
            patterns = (r"(?<![A-Za-z0-9_./~-])[/$]%s(?![A-Za-z0-9_/-])" % n,
                        word + r"\s+skills?(?![A-Za-z0-9_-])", word + r"\s*スキル", word + r"\s*(?:を\s*)?使って",
                        r"(?i:pstack)\s*の\s*%s(?![A-Za-z0-9_-])" % n)
            if any(re.search(p, text, re.I) for p in patterns) and key not in found:
                found.append(key)
    return found


# --- line and index ----------------------------------------------------------

def names_arg(value):
    return [] if value in (None, "", "none") else [n.strip() for n in value.split(",") if n.strip()]


def pairs_arg(value):
    pairs = []
    for item in names_arg(value):
        match = PAIR_RE.match(item)
        if not match:
            raise Refusal("%r is not <skill>:<reason> (reason without spaces or commas)" % item)
        pairs.append((match.group(1), match.group(2)))
    return pairs


def fmt_pairs(pairs):
    return ",".join("%s:%s" % p for p in pairs) or "none"


def render(ov, task_dir, attempt, events, owner=(), declined=(), also=()):
    """(line, index text, now [(path, name, how)], later [(event, path, name)])."""
    task_dir = Path(os.path.abspath(task_dir))
    events = sorted(set(events) | set(AUTO_EVENTS))
    known = [e for e in events if e in ov.events]
    also_names = [n for n, _ in also]
    now, later, seen = [], [], set()

    def add_now(name, how):
        path = ov.rows[name]["path"]
        if str(path) not in seen:
            seen.add(str(path))
            now.append((str(path), name, how))

    for name in owner:
        if name in ov.rows:
            add_now(name, "owner")
    for name, row in ov.rows.items():
        hit = [e for e in known if e in row["events"]]
        if any(ov.events[e]["timing"] in ("playbook", "start") for e in hit):
            add_now(name, "now")
    for name in also_names:
        if name in ov.rows:
            add_now(name, "also")
    for name, row in ov.rows.items():
        hit = [e for e in known if e in row["events"] and ov.events[e]["timing"] in ("step", "auto")]
        if hit and str(row["path"]) not in seen:
            seen.add(str(row["path"]))
            later.append((hit[0], str(row["path"]), name))
    index = task_dir / ("skills-%d.md" % attempt)
    report = task_dir / ("skills-report-%d.json" % attempt)
    line = ("Skills: events=%s owner=%s declined=%s also=%s index=%s. Read the index first. "
            "Before you start, read: %s. When its event comes, read: %s. Record each in %s."
            % (",".join(events), ",".join(owner) or "none", fmt_pairs(declined), fmt_pairs(also), index,
               ", ".join([str(ov.worker)] + [p for p, _, _ in now]),
               ", ".join("%s %s" % (e, p) for e, p, _ in later) or "none", report))
    return line, index_text(ov, events, kits_doc(task_dir, attempt)), now, later


def kits_doc(task_dir, attempt):
    """The attempt's kits (written by `line --kits`), or None."""
    path = Path(task_dir) / ("kits-%d.json" % attempt)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def copy_kits(task_dir, attempt, plan_path):
    """Copy the kit fields of a composed launch plan to <task-dir>/kits-<n>.json."""
    plan = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    if not isinstance(plan, dict) or not isinstance(plan.get("kits"), list) or "floor" not in plan["kits"]:
        raise Refusal("%s is not a composed launch plan (no kits with the floor)" % plan_path)
    doc = {"schema": "kits-attempt-v1", "plan": os.path.abspath(plan_path), "attempt": attempt}
    doc.update({field: plan.get(field) for field in KIT_FIELDS})
    Path(task_dir, "kits-%d.json" % attempt).write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n",
                                                         encoding="utf-8")


def kits_text(doc, attempt):
    """The index's Kits section: what was pushed or must be pulled, what to read when."""
    kits = [k for k in doc["kits"] if k != "floor"]
    out = ["## Kits (minimal-load floor and kits for this attempt)", ""]
    if doc.get("kit_delivery") == "pull":
        out.append("Before you start, read: %s (the kits %s; your instructions already hold the floor)."
                   % (doc["kit_file"], ", ".join(kits) or "none"))
    else:
        out.append("Pushed at launch (already in your instructions): floor%s." % "".join(", " + k for k in kits))
    if doc.get("at_trigger"):
        out.append("When its condition comes, read:")
        out += ["- kit:%s %s -> %s" % (item["kit"], item["when"], item["path"]) for item in doc["at_trigger"]]
    if doc.get("on_demand"):
        out.append("Detail when needed: " + ", ".join("kit:%s -> %s" % (i["kit"], i["path"]) for i in doc["on_demand"]))
    out.append("Record one entry per kit (%s) in skills-report-%d.json: {\"skill\": \"kit:<name>\", \"status\": "
               "\"used\" or \"skipped\", \"reason\" when skipped}." % (", ".join(kits) or "none", attempt))
    return out + [""]


def index_text(ov, declared, kits=None):
    """The per-attempt trigger index: every event, every file it fires, marks."""
    pstack = str(ov.version_dir / "skills")
    agents, claude = str(ov.home / ".agents" / "skills"), str(ov.home / ".claude" / "skills")

    def short(path):
        path = str(path)
        for prefix, var in ((pstack, "$P"), (agents, "$A"), (claude + "/synced", "$Y"), (claude, "$C")):
            if path.startswith(prefix + "/"):
                return var + path[len(prefix):]
        return path

    out = ["# Skill triggers for this attempt", "",
           "$P = %s, $A = %s, $C = %s, $Y = %s/synced (Claude app sync; absent on hosts without it)."
           % (pstack, agents, claude, claude),
           "When an event below starts to hold, at the start or at any later point, read every file on its",
           "line before you act on it, whether or not the Skills line named it. Then record it in",
           "skills-report-<n>.json. * marks an event the Skills line declared. [stale]: the description",
           "changed since its row was reviewed; read it anyway. [absent]: not on this host; record skipped",
           "with reason absent-on-host.", ""]
    for timing, title in (("playbook", "Playbook (the Skills line declares at most one)"),
                          ("start", "Situations"), ("step", "Steps"), ("auto", "Always")):
        out.append("## " + title)
        for event, meta in ov.events.items():
            if meta["timing"] != timing:
                continue
            files = []
            for name in ov.fired_by(event):
                mark = ov.mark(name)
                files.append(short(ov.rows[name]["path"]) + (" [%s]" % mark if mark else ""))
            out.append("- %s%s: %s -> %s" % ("*" if event in declared else "", event, meta["cond"],
                                             ", ".join(files) or "none"))
        out.append("")
    if kits:
        out += kits_text(kits, kits.get("attempt", 0))
    out.append("## Only when the owner names them: " +
               ", ".join(n for n, r in ov.rows.items() if r["cls"] == "owner"))
    out.append("## Never for workers: " + ", ".join(n for n, r in ov.rows.items() if r["cls"] == "never"))
    return "\n".join(out) + "\n"


def _open_store(state_dir):
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import ledger_store
    return ledger_store.open(state_dir)


def task_kind(task_dir):
    import ledger_store
    task_dir = Path(task_dir)
    store = _open_store(task_dir.parent)
    if type(store) is ledger_store.FileStore:
        path = task_dir / "task.json"
        if not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    else:
        try:
            doc = store.read_task(task_dir.name)
        except (FileNotFoundError, ValueError):
            return None
    return doc.get("task_kind") if isinstance(doc, dict) else None


def carry_events(ov, report_path):
    """Events of entries that fired unnamed and were used, and the missing situations."""
    doc = json.loads(Path(report_path).read_text(encoding="utf-8"))
    events, situations = [], []
    for entry in doc.get("entries", []):
        if entry.get("status") == "used" and entry.get("named") == "no" and entry.get("event") in ov.events:
            events.append(entry["event"])
        if entry.get("status") == "missing":
            situations.append(str(entry.get("situation")))
    return sorted(set(events)), situations


def build_line(ov, task_dir, attempt, events, owner=(), declined=(), also=(), carry=None, warn=None,
               kits_plan=None):
    """Validate the request, write the index and return the line, or Refusal."""
    if carry:
        extra, situations = carry_events(ov, carry)
        events = list(events) + extra
        for situation in situations:
            if warn:
                warn("missing in the previous attempt (map it to an event or also=): %s" % situation)
    events = sorted(set(events) | set(AUTO_EVENTS))
    bad = event_problems(ov, events) + class_problems(ov, owner, also, declined)
    bad += kind_problems(task_kind(task_dir), events)
    text = owner_text(task_dir)
    if text is not None:
        bad += owner_problems(scan_owner(ov, text), owner, declined)
    if bad:
        raise Refusal("; ".join(bad))
    if kits_plan:
        copy_kits(task_dir, attempt, kits_plan)
    line, index, now, _ = render(ov, task_dir, attempt, events, owner, declined, also)
    size = (ov.worker.stat().st_size if ov.worker.is_file() else 0) + sum(
        Path(p).stat().st_size for p, _, _ in now if Path(p).is_file())
    if size > BUDGET_BYTES and warn:
        warn("the Before you start set is %d bytes, over %d; check that each declared start event holds now"
             % (size, BUDGET_BYTES))
    Path(task_dir, "skills-%d.md" % attempt).write_text(index, encoding="utf-8")
    return line


# --- check -------------------------------------------------------------------

def parse_line(line):
    match = LINE_RE.match(line)
    if not match:
        return None
    events, owner, declined, also, index = match.groups()
    try:
        return {"events": names_arg(events), "owner": names_arg(owner), "declined": pairs_arg(declined),
                "also": pairs_arg(also), "index": index}
    except Refusal:
        return None


def named_paths(line):
    """Paths after 'Before you start, read:' and 'When its event comes, read:'."""
    match = re.search(r"Before you start, read: (.*?)\. When its event comes, read: (.*?)\. Record each in ", line)
    if not match:
        return set()
    now = {p for p in match.group(1).split(", ") if p}
    later = {item.split(" ", 1)[1] for item in match.group(2).split(", ") if " " in item}
    return now | later


def unreadable(brief):
    """Why the brief or its task directory cannot be read, or None."""
    try:
        brief.read_bytes().decode("utf-8")
        task_kind(brief.parent)
        owner_text(brief.parent)
    except (OSError, UnicodeDecodeError, ValueError, Refusal) as exc:
        return "%s: %s" % (type(exc).__name__, exc)
    return None


def check_brief(brief, ov):
    """Failed gates of one brief, one line each; empty when it passes."""
    brief = Path(os.path.abspath(brief))
    problem = unreadable(brief)
    if problem:  # gate: unreadable
        raise Refusal("unreadable: %s (%s)" % (brief, problem))
    text = brief.read_bytes().decode("utf-8", "replace")
    found = re.search(r"brief-([0-9]+)\.md\Z", brief.name)
    attempt = int(found.group(1)) if found else 1
    failures = []
    lines = [raw.rstrip("\r") for raw in text.split("\n") if raw.startswith("Skills:")]
    retired = [raw for raw in text.split("\n") if raw.startswith(RETIRED_LINES)]
    if retired:  # gate: retired-forms
        failures.append("retired-forms: the brief still has %s" % ", ".join(r.split(":")[0] for r in retired))
    if len(lines) != 1:  # gate: one-line
        failures.append("one-line: the brief has %d column-0 Skills: lines, not 1" % len(lines))
    if not lines:
        return failures
    line = lines[0]
    fields = parse_line(line) or {"events": [], "owner": [], "declined": [], "also": [], "index": ""}
    events, owner, declined, also = fields["events"], fields["owner"], fields["declined"], fields["also"]
    expected, index, _, _ = render(ov, brief.parent, attempt, events, owner, declined, also)
    if line != expected:  # gate: recompute
        got, want = named_paths(line), named_paths(expected)
        failures.append("recompute: the line is not what `line` prints for its own fields; missing %s; extra %s"
                        % (", ".join(sorted(want - got)) or "none", ", ".join(sorted(got - want)) or "none"))
    bad = event_problems(ov, events)
    if bad:  # gate: events
        failures.append("events: " + "; ".join(bad))
    bad = class_problems(ov, owner, also, declined)
    if bad:  # gate: classes
        failures.append("classes: " + "; ".join(bad))
    owner_words = owner_text(brief.parent)
    bad = owner_problems(scan_owner(ov, owner_words), owner, declined) if owner_words is not None else []
    if bad:  # gate: owner-scan
        failures.append("owner-scan: " + "; ".join(bad))
    bad = kind_problems(task_kind(brief.parent), events)
    if bad:  # gate: task-kind
        failures.append("task-kind: " + "; ".join(bad))
    path = brief.parent / ("skills-%d.md" % attempt)
    stale = not path.is_file() or path.read_text(encoding="utf-8") != index
    if stale:  # gate: index
        failures.append("index: %s is missing or differs from a fresh render; run `line` again" % path)
    return failures


# --- record and stats --------------------------------------------------------

def brief_line(task_dir, attempt):
    path = Path(task_dir) / ("brief-%d.md" % attempt)
    lines = [raw.rstrip("\r") for raw in path.read_text(encoding="utf-8").split("\n") if raw.startswith("Skills:")]
    if len(lines) != 1:
        raise Refusal("%s has %d Skills: lines, not 1" % (path, len(lines)))
    return lines[0]


def synced_name(ov, path):
    """The skill a path under ~/.claude/skills/synced/<bucket>/ names, or None for any other path."""
    root = re.escape(str(ov.home / ".claude" / "skills" / "synced"))
    found = re.fullmatch(root + r"/[^/]+/([^/]+)/SKILL\.md", str(path))
    return found.group(1) if found else None


def line_roles(line, ov):
    """{path: (how it was named, skill name)} for every skill path the line names."""
    fields = parse_line(line)
    if fields is None:
        raise Refusal("the brief's Skills: line does not parse")
    match = re.search(r"Before you start, read: (.*?)\. When its event comes, read: (.*?)\. Record each in ", line)
    by_path = {str(row["path"]): name for name, row in ov.rows.items()}

    def skill_at(path):
        return by_path.get(path) or synced_name(ov, path)

    owner, also = set(fields["owner"]), {n for n, _ in fields["also"]}
    roles = {}
    for path in [p for p in match.group(1).split(", ") if p and p != str(ov.worker)]:
        name = skill_at(path)
        roles[path] = ("owner" if name in owner else "also" if name in also else "now", name)
    for item in [i for i in match.group(2).split(", ") if " " in i]:
        path = item.split(" ", 1)[1]
        roles[path] = ("later", skill_at(path))
    return roles


def named_path(ov, roles, skill, path):
    """The path on the line that an entry for `skill` at `path` records, or None. The Claude app can rename
    the bucket directory of a synced skill while the worker runs, so a synced path matches by skill name.
    Every other path matches exactly."""
    name = synced_name(ov, path)
    if name is None and ov.rows[skill]["source"] != "synced":
        return path if path in roles else None
    if name != skill:
        return None
    return next((p for p in roles if synced_name(ov, p) == skill), None)


def validate_report(task_dir, attempt, ov):
    """(summary counts, violations) of <task-dir>/skills-report-<n>.json."""
    task_dir = Path(task_dir)
    line = brief_line(task_dir, attempt)
    roles = line_roles(line, ov)
    doc = json.loads((task_dir / ("skills-report-%d.json" % attempt)).read_text(encoding="utf-8"))
    v = []
    if not isinstance(doc, dict) or doc.get("schema") != "skills-report-v1":
        return {}, ["schema is not skills-report-v1"]
    if doc.get("attempt") != attempt:
        v.append("attempt %r is not %d" % (doc.get("attempt"), attempt))
    if doc.get("line_sha") != hashlib.sha256(line.encode("utf-8")).hexdigest():
        v.append("line_sha differs from the brief's Skills: line")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        return {}, v + ["entries is not a list"]
    counts = {"used": 0, "skipped": 0, "missing": 0, "unnamed-fired": 0}
    covered = {}
    kits = kits_doc(task_dir, attempt)
    kit_names = [k for k in (kits or {}).get("kits", []) if k != "floor"]
    kit_entries = {}
    for i, e in enumerate(entries):
        where = "entry %d" % i
        if not isinstance(e, dict) or e.get("status") not in STATUSES:
            v.append("%s: status is not one of %s" % (where, "/".join(STATUSES)))
            continue
        counts[e["status"]] += 1
        if e["status"] == "missing":
            if not str(e.get("situation") or "").strip():
                v.append("%s: missing without situation" % where)
            continue
        skill, path, named = e.get("skill"), e.get("path"), e.get("named")
        if isinstance(skill, str) and skill.startswith("kit:"):
            kit_entries.setdefault(skill[4:], []).append(i)
            if skill[4:] not in kit_names:
                v.append("%s: %s is not a kit of this attempt" % (where, skill))
            if e["status"] == "skipped":
                reason = str(e.get("reason") or "")
                if reason not in SKIP_REASONS and not (reason.startswith(SKIP_PREFIXES) and reason.split(":", 1)[1]):
                    v.append("%s: skip reason %r is not in the closed set" % (where, reason))
            continue
        if skill not in ov.rows:
            v.append("%s: unknown skill %r" % (where, skill))
            continue
        row = ov.rows[skill]
        if named not in NAMED or e.get("fired") not in FIRED:
            v.append("%s: named or fired is not one of %s / %s" % (where, "/".join(NAMED), "/".join(FIRED)))
        if e.get("event") is not None and e.get("event") not in row["events"]:
            v.append("%s: %s does not fire on event %r" % (where, skill, e.get("event")))
        if e["status"] == "used" and row["cls"] == "never":
            v.append("%s: %s is never-class and was used" % (where, skill))
        if named == "no":
            if e.get("event") not in row["events"]:
                v.append("%s: an unnamed entry needs an event that fires %s" % (where, skill))
            if e["status"] == "used":
                counts["unnamed-fired"] += 1
        else:
            on_line = named_path(ov, roles, skill, path)
            if on_line is None:
                v.append("%s: named %r but the line does not name %s for %s" % (where, named, path, skill))
            else:
                covered.setdefault(on_line, []).append(i)
                if roles[on_line][0] != named:
                    v.append("%s: named %r, but the line names it as %r" % (where, named, roles[on_line][0]))
        if e["status"] == "skipped":
            reason = str(e.get("reason") or "")
            if reason not in SKIP_REASONS and not (reason.startswith(SKIP_PREFIXES) and reason.split(":", 1)[1]):
                v.append("%s: skip reason %r is not in the closed set" % (where, reason))
            if named == "owner":
                question = e.get("question")
                if not question or not (task_dir / "inbox" / os.path.basename(str(question))).is_file():
                    v.append("%s: an owner-named skill skipped without an inbox question file" % where)
    for path in roles:
        if len(covered.get(path, [])) != 1:
            v.append("%s has %d entries, not 1" % (path, len(covered.get(path, []))))
    for name in kit_names:
        if len(kit_entries.get(name, [])) != 1:
            v.append("kit:%s has %d entries, not 1" % (name, len(kit_entries.get(name, []))))
    index = task_dir / ("skills-%d.md" % attempt)
    lines = index.read_text(encoding="utf-8").split("\n") if index.is_file() else []
    counts["stale"] = sum(l.count(" [stale]") for l in lines if l.startswith("- "))
    return counts, v


def record_overlay(line, pstack_root=DEFAULT_PSTACK_ROOT, home="~", reference=DEFAULT_REFERENCE,
                   site_reference=DEFAULT_SITE_REFERENCE):
    """The overlay of the pstack version the brief's line names, else CURRENT's. A version applied while
    the worker ran must not turn its record into violations."""
    root = os.path.abspath(os.path.expanduser(pstack_root))
    found = re.search(r"Before you start, read: %s/(%s)/cos/WORKER\.md" % (re.escape(root), VERSION_RE), line)
    if found and Path(root, found.group(1), "cos", "CONTROLLER.md").is_file():
        return Overlay(pstack_root, home, reference, version=found.group(1), site_reference=site_reference)
    return Overlay(pstack_root, home, reference, site_reference=site_reference)


def gate_waivers(task_dir, since=None):
    """The --skills-waiver records tasks.py wrote on this task's attempts."""
    import ledger_store
    store = _open_store(task_dir.parent)
    if type(store) is ledger_store.FileStore:
        path = task_dir / "task.json"
        if not path.is_file() or (since and path.stat().st_mtime < since):
            return []
        doc = json.loads(path.read_text(encoding="utf-8"))
    else:
        if not re.fullmatch(r"[0-9a-f]{16}", task_dir.name):
            return []
        try:
            doc = store.read_task(task_dir.name)
        except FileNotFoundError:
            return []
    return [{"task": task_dir.name, "attempt": attempt.get("number"), "command": w["command"], "reason": w["reason"]}
            for attempt in (doc.get("attempts") if isinstance(doc, dict) else None) or []
            for w in (attempt.get("skills_gate") or {}).get("waivers") or []]


def ledger_root():
    """The ledger root tasks.py uses ($COS_STATE_DIR, the client config's ledger_root, then the default place)."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import ledger_store
    return str(ledger_store.default_root())


def record_months(since, now):
    """The UTC months (YYYY-MM) that can hold records of attempts created from since (None: any time) to now."""
    from datetime import datetime, timezone
    last = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")
    month = FIRST_RECORD_MONTH
    if since is not None:
        month = max(month, datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m"))
    months = []
    while month <= last:
        months.append(month)
        year, number = int(month[:4]), int(month[5:])
        month = "%04d-%02d" % (year + number // 12, number % 12 + 1)
    return months


def ledger_records(state_dir, since=None):
    """(records, None): the skills records of every host for the attempts created since then, from the ledger service.
    (None, None) when this ledger keeps no records there, (None, why) when the service did not give all of them."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import ledger_store
    from datetime import datetime
    try:
        config = ledger_store.read_client_config() or {}
        if not config.get("skills_records") or ledger_store.ledger_root_of(config) != Path(state_dir).resolve():
            return None, None
        import ledger_client   # only here: most ledgers have no service, and the import takes time
        refusal = ledger_client.skills_record_refusal(config)
        if refusal:
            return None, refusal
        remote, records = ledger_client.open_remote(config), []
        for month in record_months(since, time.time()):
            after = None
            while True:
                page = remote.skills_records(month, after=after, deadline=time.monotonic() + PAGE_SECONDS)
                records += page["records"]
                after = page["next"]
                if after is None:
                    break
    except Exception as exc:   # noqa: BLE001 - the files answer instead, and stats prints why
        return None, collapse("%s: %s" % (type(exc).__name__, exc))
    return [record for record in records
            if since is None or datetime.fromisoformat(record["attempt_created_at"]).timestamp() >= since], None


def count_entries(out, task, entries):
    """Add the entries of one attempt's report, or of its record, to the numbers of stats."""
    out["reports"] += 1
    for e in entries:
        if not isinstance(e, dict):
            continue
        if e.get("status") == "missing":
            out["missing"].append({"task": task, "situation": e.get("situation")})
            continue
        s = out["skills"].setdefault(str(e.get("skill")), {"named": 0, "used": 0, "skipped": {}, "unnamed-fired": 0})
        if e.get("named") in ("now", "later", "owner", "also"):
            s["named"] += 1
        if e.get("named") == "also":
            out["also"][str(e.get("skill"))] = out["also"].get(str(e.get("skill")), 0) + 1
        if e.get("status") == "used":
            s["used"] += 1
            if e.get("named") == "no":
                s["unnamed-fired"] += 1
        elif e.get("status") == "skipped":
            reason = str(e.get("reason")).split(":", 1)[0]
            s["skipped"][reason] = s["skipped"].get(reason, 0) + 1
        if e.get("event"):
            ev = out["events"].setdefault(e["event"], {"used": 0, "skipped": 0, "unnamed-fired": 0})
            if e.get("status") in ("used", "skipped"):
                ev[e["status"]] += 1
            if e.get("status") == "used" and e.get("named") == "no":
                ev["unnamed-fired"] += 1


def count_records(out, records):
    """Add the ledger's records to stats, whose waivers and briefs are those of this host's files so far. A brief that
    led to no record is known only to the host that has the file, so those counts of another host are not measured."""
    from ledger_client import hostname
    in_files = {(waiver["task"], waiver["attempt"]) for waiver in out["waivers"]}
    out["hosts"] = hosts = {hostname(): {"reports": 0, "briefs_without_line": out["briefs_without_line"],
                                         "briefs_without_report": out["briefs_without_report"]}}
    for record in records:
        task, attempt = record["task_id"], record["attempt"]
        host = hosts.setdefault(record["host"], {"reports": 0, "briefs_without_line": NOT_MEASURED,
                                                 "briefs_without_report": NOT_MEASURED})
        if record["line_sha"] or record["entries"]:   # neither: an attempt that was received without a report
            host["reports"] += 1
            count_entries(out, task, record["entries"])
        if (task, attempt) not in in_files:
            out["waivers"] += [{"task": task, "attempt": attempt, "command": w["command"], "reason": w["reason"]}
                               for w in record["waivers"]]


def stats(state_dir, ov, since=None):
    """Per skill and event: named, used, skipped by reason, unnamed-fired; missing situations; and what
    stayed outside the routing: briefs without a Skills: line or a report, and gate waivers.

    `source` is "ledger" when the reports are the records in the ledger service, which every host sends, and "files"
    when they are the files under state_dir; `fallback` then says why a selected service was not used. The briefs are
    always counted from the files."""
    records, fallback = ledger_records(state_dir, since)
    out = {"source": "files" if records is None else "ledger", "reports": 0, "briefs_without_line": 0,
           "briefs_without_report": 0, "skills": {}, "events": {}, "missing": [], "also": {}, "waivers": [],
           "unreadable": []}
    if fallback:
        out["fallback"] = fallback
    for task_dir in sorted(p for p in Path(state_dir).iterdir() if p.is_dir()):
        try:
            out["waivers"] += gate_waivers(task_dir, since)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            out["unreadable"].append(str(task_dir / "task.json"))
        for brief in sorted(task_dir.glob("brief-*.md")):
            found = re.fullmatch(r"brief-([0-9]+)\.md", brief.name)
            if not found:
                continue
            if since and brief.stat().st_mtime < since:
                continue
            attempt = int(found.group(1))
            try:
                has_line = any(l.startswith("Skills:") for l in brief.read_text(encoding="utf-8").split("\n"))
            except (OSError, UnicodeDecodeError):
                out["unreadable"].append(str(brief))
                continue
            report = task_dir / ("skills-report-%d.json" % attempt)
            if not has_line:
                out["briefs_without_line"] += 1
                continue
            if not report.is_file():
                out["briefs_without_report"] += 1
                continue
            if records is not None:
                continue   # its record counts
            try:
                doc = json.loads(report.read_text(encoding="utf-8"))
                entries = doc["entries"]
            except (OSError, ValueError, KeyError, TypeError):
                out["unreadable"].append(str(report))
                continue
            count_entries(out, task_dir.name, entries)
    if records is not None:
        count_records(out, records)
    out["stale"] = sorted(n for n in ov.rows if ov.mark(n) == "stale")
    return out


# --- commands ----------------------------------------------------------------

def unclassified(ov):
    """Skills on this host that no row classifies."""
    present = set()
    skills = ov.version_dir / "skills"
    if skills.is_dir():
        present |= {p.name for p in skills.iterdir() if p.is_dir()}
        books = skills / "poteto-mode" / "playbooks"
        if books.is_dir():
            present |= {"playbooks/" + p.stem for p in books.glob("*.md")}
    agents, claude = ov.home / ".agents" / "skills", ov.home / ".claude" / "skills"
    if agents.is_dir():
        present |= {p.name for p in agents.iterdir() if (p / "SKILL.md").is_file()}
    if claude.is_dir():
        present |= {p.name for p in claude.iterdir()
                    if not p.is_symlink() and p.name not in ("synced", ".trash") and (p / "SKILL.md").is_file()}
    for path in glob.glob(str(claude / "synced" / "*" / "*" / "SKILL.md")):
        present.add(Path(path).parent.name)
    return sorted(present - set(ov.rows))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    cmds = {name: sub.add_parser(name) for name in ("list", "scan-owner", "line", "check", "record", "stats")}
    for name in ("scan-owner", "line", "record"):
        cmds[name].add_argument("--task-dir", required=True)
    for name in ("line", "record"):
        cmds[name].add_argument("--attempt", type=int, required=True)
    cmds["line"].add_argument("--events", required=True)
    for opt in ("--owner", "--declined", "--also", "--carry", "--kits"):
        cmds["line"].add_argument(opt)
    cmds["check"].add_argument("--brief", required=True)
    cmds["stats"].add_argument("--since")
    cmds["stats"].add_argument("--state-dir", help="the ledger root (default: tasks.py's, ledger_store.default_root)")
    for each in cmds.values():
        each.add_argument("--pstack-root", default=DEFAULT_PSTACK_ROOT)
        each.add_argument("--home", default="~")
        each.add_argument("--reference", default=str(DEFAULT_REFERENCE))
        each.add_argument("--site-reference", default=DEFAULT_SITE_REFERENCE)
    args = parser.parse_args(argv)

    def warn(message):
        print("skill_triggers: warning: %s" % message, file=sys.stderr)

    try:
        ov = Overlay(args.pstack_root, args.home, args.reference, site_reference=args.site_reference)
        if args.command == "list":
            counts = {}
            marks = {"stale": [], "absent": []}
            for name, row in ov.rows.items():
                counts[row["source"]] = counts.get(row["source"], 0) + 1
                mark = ov.mark(name)
                if mark:
                    marks[mark].append(name)
                print("%s\t%s\t%s\t%s\t%s%s" % (row["source"], name, row["cls"], ",".join(row["events"]) or "-",
                                               row["path"], ("\t[%s]" % mark) if mark else ""))
            extra = unclassified(ov)
            print("summary: pstack %d owner %d synced %d events %d unclassified %s stale %s absent %s" % (
                counts.get("pstack", 0), counts.get("owner", 0), counts.get("synced", 0), len(ov.events),
                ",".join(extra) or "none", ",".join(marks["stale"]) or "none", ",".join(marks["absent"]) or "none"))
            return 0
        if args.command == "scan-owner":
            text = owner_text(args.task_dir)
            for name in (scan_owner(ov, text) if text is not None else []):
                print(name)
            return 0
        if args.command == "line":
            print(build_line(ov, args.task_dir, args.attempt, names_arg(args.events), names_arg(args.owner),
                             pairs_arg(args.declined), pairs_arg(args.also), args.carry, warn,
                             kits_plan=args.kits))
            return 0
        if args.command == "check":
            failures = check_brief(args.brief, ov)
            for failure in failures:
                print(failure)
            if not failures:
                print("ok: %s" % os.path.abspath(args.brief))
            return 1 if failures else 0
        if args.command == "record":
            ov = record_overlay(brief_line(args.task_dir, args.attempt), args.pstack_root, args.home, args.reference,
                                args.site_reference)
            counts, violations = validate_report(args.task_dir, args.attempt, ov)
            print("skills: used %d skipped %d missing %d unnamed-fired %d stale %d violations %s" % (
                counts.get("used", 0), counts.get("skipped", 0), counts.get("missing", 0),
                counts.get("unnamed-fired", 0), counts.get("stale", 0), json.dumps(violations)))
            return 1 if violations else 0
        since = None
        if args.since:
            from datetime import datetime
            since = datetime.strptime(args.since, "%Y-%m-%d").timestamp()
        state_dir = os.path.expanduser(args.state_dir or ledger_root())
        print(json.dumps(stats(state_dir, ov, since), indent=1, sort_keys=True))
        return 0
    except Refusal as exc:
        print("skill_triggers: %s" % exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print("skill_triggers: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
