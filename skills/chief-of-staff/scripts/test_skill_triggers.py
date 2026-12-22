"""Tests for skill_triggers.py: the Skills: line every CoS brief carries.

The fixture is a pstack root and a home built from this checkout
(cookbooks/pstack and the owner skills' sources), so no test depends on what
is deployed on the host. Skills generated at apply time (gws, herdr,
herdr-core) and the Claude app's synced skills have no repo source; in the
fixture they are absent, as on a host without them.
"""
import atexit
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "skill_triggers.py"
SKILL_DIR = HERE.parent
REFERENCES = SKILL_DIR / "references"
REPO = HERE.parents[5]
COOKBOOKS = REPO / "cookbooks"
PSTACK = COOKBOOKS / "pstack" / "files"
OWNER_SOURCES = COOKBOOKS / "claude-code" / "files" / "skills"
spec = importlib.util.spec_from_file_location("skill_triggers", SCRIPT)
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)

GATES = ("one-line", "recompute", "retired-forms", "events", "classes", "owner-scan", "task-kind", "index",
         "unreadable")
# Declared only to say what the task is: no vendored or owner skill has a trigger for it. Any other event
# that fires nothing is a mistake in the tables.
NO_SKILL_EVENTS = {"review-no-diff"}
# The owner's words this design answers (owner-request.md of 2026-12-08, lines 6 and 8).
OWNER_REFRAME = "diffをみたのですが、ちょっと違和感がある。pstackのreframe使って"
OWNER_SCOPE = "1が基本。対象をpstackだけじゃなくて、writing skillとか私のスキルも含めてほしい"


def vendor():
    text = (PSTACK / "VENDOR.md").read_text(encoding="utf-8")
    commit = re.search(r"^Commit: ([0-9a-f]{40})$", text, re.M).group(1)
    revision = re.search(r"^Adapter revision: (r[0-9]+)$", text, re.M).group(1)
    paths = re.findall(r"^100644 blob [0-9a-f]{40} +[0-9]+\tpstack/(\S+)$", text, re.M)
    return "%s-%s" % (commit[:12], revision), paths


def recipe_owner_skills():
    """{name: where it lands} for every owner skill a cookbook deploys."""
    skills = (COOKBOOKS / "claude-code" / "skills.rb").read_text(encoding="utf-8")
    shared = re.search(r"^shared_skills = %w\(([^)]*)\)", skills, re.M).group(1).split()
    claude_only = re.search(r"^%w\(([^)]*)\)\.each do \|skill_name\|\n  directory \"#\{node\[:setup\]\[:home\]\}"
                            r"/\.claude/skills/", skills, re.M).group(1).split()
    out = {name: "agents" for name in shared}
    out.update({name: "claude" for name in claude_only})
    if 'include_recipe "chief-of-staff-skill.rb"' in skills:
        out["chief-of-staff"] = "agents"
    for recipe in ("notion/default.rb", "herdr/agent-skill.rb", "herdr-core/default.rb"):
        text = (COOKBOOKS / recipe).read_text(encoding="utf-8")
        out[re.search(r'^skill_dir = "#\{node\[:setup\]\[:home\]\}/\.agents/skills/([a-z0-9-]+)"', text,
                      re.M).group(1)] = "generated" if recipe != "notion/default.rb" else "agents"
    gws = (COOKBOOKS / "gws" / "default.rb").read_text(encoding="utf-8")
    out.update({name: "generated" for name in re.search(r"^gws_skills = %w\(([^)]*)\)", gws, re.M).group(1).split()})
    return out


def owner_source(name):
    for path in (OWNER_SOURCES / name / "SKILL.md", COOKBOOKS / "notion" / "files" / "skills" / name / "SKILL.md"):
        if path.is_file():
            return path
    return None


def build_fixture(base):
    """(pstack root, home) under base, copied from the checkout."""
    version, _ = vendor()
    root = Path(base) / "pstack"
    shutil.copytree(PSTACK / "upstream" / "skills", root / version / "skills")
    shutil.copytree(PSTACK / "cos", root / version / "cos")
    (root / "CURRENT").write_text(version + "\n", encoding="utf-8")
    home = Path(base) / "home"
    for name, where in recipe_owner_skills().items():
        source = owner_source(name)
        if where == "generated" or source is None:
            continue
        target = home / (".agents" if where == "agents" else ".claude") / "skills" / name
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, target / "SKILL.md")
    return root, home


_SITE = {}


def site_reference():
    """The owner and synced rows, as chief-of-staff-skill.rb renders them into ~/.config/deskstack/skills-site.md:
    one file per test process (instances that skip setUp, as MutationTest builds them, use it too)."""
    if "path" not in _SITE:
        base = tempfile.mkdtemp(prefix="skills-site-")
        atexit.register(shutil.rmtree, base, True)
        _SITE["path"] = write_site_reference(base)
    return _SITE["path"]


def write_site_reference(base):
    recipe = (COOKBOOKS / "claude-code" / "chief-of-staff-skill.rb").read_text(encoding="utf-8")
    body = re.search(r'skills-site\.md" do\n  content <<~\'MD\'\n(.*?)\n  MD\n', recipe, re.S).group(1)
    lines = body.split("\n")
    indent = min(len(line) - len(line.lstrip(" ")) for line in lines if line.strip())
    path = Path(base) / "skills-site.md"
    path.write_text("\n".join(line[indent:] for line in lines) + "\n", encoding="utf-8")
    return path


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT)] + list(args), capture_output=True, text=True)


def split_line(line):
    """(head, now items, later items, tail) of a Skills: line."""
    match = re.fullmatch(r"(.*Before you start, read: )(.*?)(\. When its event comes, read: )(.*?)"
                         r"(\. Record each in .*)", line)
    later = [] if match.group(4) == "none" else match.group(4).split(", ")
    return match.group(1), match.group(2).split(", "), match.group(3), later, match.group(5)


def join_line(head, now, mid, later, tail):
    return head + ", ".join(now) + mid + (", ".join(later) or "none") + tail


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="skill-triggers-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root, self.home = build_fixture(self.tmp)
        self.site = site_reference()
        self.ov = self.overlay()

    def overlay(self, module=st):
        return module.Overlay(str(self.root), str(self.home), str(REFERENCES / "skills.md"),
                              site_reference=str(site_reference()))

    def args(self):
        return ["--pstack-root", str(self.root), "--home", str(self.home), "--reference", str(REFERENCES / "skills.md"),
                "--site-reference", str(site_reference())]

    def task(self, name, kind=None, owner_words=None):
        task_dir = self.tmp / "state" / name
        task_dir.mkdir(parents=True, exist_ok=True)
        if kind is not None:
            (task_dir / "task.json").write_text(json.dumps({"id": name, "task_kind": kind}), encoding="utf-8")
        if owner_words is not None:
            source = task_dir / "owner-words.md"
            source.write_text(owner_words, encoding="utf-8")
            (task_dir / "owner-request.json").write_text(json.dumps({
                "schema": "owner-request-v1", "source_path": str(source),
                "source_sha256": hashlib.sha256(owner_words.encode()).hexdigest()}), encoding="utf-8")
        return task_dir

    def brief(self, task_dir, events, owner=(), declined=(), also=(), line=None, extra="", index=None):
        """brief-1.md holding the rendered line (or `line`), and its index (or `index`)."""
        rendered, text, _, _ = st.render(self.ov, task_dir, 1, events, owner, declined, also)
        (task_dir / "skills-1.md").write_text(text if index is None else index, encoding="utf-8")
        path = task_dir / "brief-1.md"
        path.write_text("You are the execution worker.\n%s\n%sAcceptance criteria:\n- x\n"
                        % (rendered if line is None else line, extra), encoding="utf-8")
        return path, rendered

    def expected_paths(self, events):
        """Every row path an event set fires, read from the overlay rows themselves."""
        return {str(r["path"]) for r in self.ov.rows.values() if set(r["events"]) & set(events)}


class LineTest(Base):
    def test_not_named_fails_for_every_event_and_path(self):
        """T1: every skill mapped to a declared event is named, and dropping any named path fails check"""
        failures = self.dropped_path_failures(st)
        self.assertEqual(failures, [])

    def dropped_path_failures(self, module):
        """Cases where a line with one named path deleted still passes `check` (empty when G2 holds)."""
        passed = []
        ov = self.overlay(module)
        for event in ov.events:
            task_dir = self.task("t1-" + event.replace("/", "-"))
            line = module.build_line(ov, task_dir, 1, [event])
            named = {p.split(" ", 1)[-1] for p in split_line(line)[1] + split_line(line)[3]}
            self.assertLessEqual(self.expected_paths([event, "before-done"]), named, event)
            self.assertIn(str(ov.worker), named)
            head, now, mid, later, tail = split_line(line)
            for i in range(len(now)):
                cut = join_line(head, now[:i] + now[i + 1:], mid, later, tail)
                self.check_dropped(module, ov, task_dir, cut, now[i], passed)
            for i in range(len(later)):
                cut = join_line(head, now, mid, later[:i] + later[i + 1:], tail)
                self.check_dropped(module, ov, task_dir, cut, later[i].split(" ", 1)[1], passed)
        return passed

    def check_dropped(self, module, ov, task_dir, cut, path, passed):
        brief = task_dir / "brief-1.md"
        brief.write_text("x\n%s\n" % cut, encoding="utf-8")
        got = module.check_brief(brief, ov)
        if not got:
            passed.append(path)
        elif module is st:
            self.assertTrue(got[0].startswith("recompute: "), got)
            self.assertIn(path, got[0])

    def test_line_names_owner_also_and_orders_lists(self):
        """The RF D1 task: playbook first, start-event files before work, step files later"""
        task_dir = self.task("d1")
        line = st.build_line(self.ov, task_dir, 1, ["ts-edit", "bug-fix", "trust-boundary", "test-change",
                                                    "docs-or-commit-text", "before-commit"])
        v = self.ov.version_dir / "skills"
        agents = self.home / ".agents" / "skills"
        _, now, _, later, _ = split_line(line)
        self.assertEqual(now, [str(self.ov.worker), str(v / "poteto-mode/playbooks/bug-fix.md"),
                               str(v / "principle-boundary-discipline/SKILL.md"),
                               str(v / "principle-test-behavior-not-implementation/SKILL.md"),
                               str(v / "typescript-best-practices/SKILL.md"), str(agents / "security-review/SKILL.md")])
        self.assertEqual(later, ["before-done %s" % (v / "principle-prove-it-works/SKILL.md"),
                                 "docs-or-commit-text %s" % (v / "technical-writing/SKILL.md"),
                                 "docs-or-commit-text %s" % (v / "unslop/SKILL.md"),
                                 "before-commit %s" % (agents / "verify/SKILL.md")])
        self.assertTrue(line.startswith("Skills: events=before-commit,before-done,bug-fix,docs-or-commit-text,"
                                        "test-change,trust-boundary,ts-edit owner=none declined=none also=none "
                                        "index=%s/skills-1.md. " % task_dir))
        self.assertTrue((task_dir / "skills-1.md").is_file())
        owned = st.build_line(self.ov, task_dir, 1, ["bug-fix"], owner=["reframe"], also=[("how", "subsystem")])
        _, now, _, _, _ = split_line(owned)
        self.assertEqual(now[1:], [str(v / "reframe/SKILL.md"), str(v / "poteto-mode/playbooks/bug-fix.md"),
                                   str(v / "how/SKILL.md")])

    def test_refusals(self):
        """two playbooks, a never-class owner skill, an owner-class also, a task kind without its event"""
        task_dir = self.task("refuse", kind="plan")
        cases = {"more than one playbook": dict(events=["bug-fix", "feature", "plan"]),
                 "never runs in a worker": dict(events=["plan"], owner=["chief-of-staff"]),
                 "only playbook and situational": dict(events=["plan"], also=[("reframe", "x")]),
                 "task_kind plan needs": dict(events=["bug-fix"]),
                 "unknown event": dict(events=["plan", "nope"])}
        for message, kwargs in cases.items():
            with self.subTest(message=message):
                with self.assertRaisesRegex(st.Refusal, message):
                    st.build_line(self.ov, task_dir, 1, **kwargs)
        result = run("line", "--task-dir", str(task_dir), "--attempt", "1", "--events", "bug-fix", *self.args())
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("task_kind plan needs one of the events plan", result.stderr)

    def test_each_task_kind_accepts_the_events_it_can_deliver(self):
        """A kind accepts every event that can be its deliverable, so no brief declares a false one:
        an audit has no diff, a plan task may end in a diagnosis. Work that changes code stays refused."""
        cases = {"review": (["review-diff", "review-no-diff"], ["bug-fix", "investigation"]),
                 "plan": (["plan", "investigation", "diagnosis-live", "diagnosis-artifact"], ["feature", "review-diff"]),
                 "research": (["investigation", "web-research", "diagnosis-live", "diagnosis-artifact",
                               "review-no-diff"], ["bug-fix", "review-diff"]),
                 "build": (["bug-fix", "refactor"], [])}
        for kind, (accepted, refused) in cases.items():
            for event in accepted:
                with self.subTest(kind=kind, event=event):
                    task_dir = self.task("kind-%s-%s" % (kind, event), kind=kind)
                    line = st.build_line(self.ov, task_dir, 1, [event])
                    brief = task_dir / "brief-1.md"
                    brief.write_text("x\n%s\n" % line, encoding="utf-8")
                    self.assertEqual(st.check_brief(brief, self.ov), [])
            for event in refused:
                with self.subTest(kind=kind, event=event):
                    with self.assertRaisesRegex(st.Refusal, "task_kind %s needs" % kind):
                        st.build_line(self.ov, self.task("kind-%s-%s" % (kind, event), kind=kind), 1, [event])

    def test_a_review_without_a_diff_names_no_diff_review_skill(self):
        paths = {event: st.render(self.ov, self.task(event), 1, [event])[2] for event in ("review-diff", "review-no-diff")}
        self.assertEqual([name for _, name, _ in paths["review-diff"]],
                         ["blast-radius", "principle-minimize-reader-load"])
        self.assertEqual(paths["review-no-diff"], [])

    def test_apply_window_fails_closed(self):
        """claude-code applied before pstack: an r5 CONTROLLER.md without ## Skills makes line exit 2"""
        controller = self.ov.version_dir / "cos" / "CONTROLLER.md"
        controller.write_text("# Controller adapter for Method routing\n\n## Methods\n", encoding="utf-8")
        result = run("line", "--task-dir", str(self.task("window")), "--attempt", "1", "--events", "bug-fix",
                     *self.args())
        self.assertEqual(result.returncode, 2)
        self.assertIn("has no '## Skills' table", result.stderr)

    def test_deterministic(self):
        """T10: two event orders give one line"""
        task_dir = self.task("t10")
        one = st.build_line(self.ov, task_dir, 1, ["ts-edit", "bug-fix", "before-commit"])
        two = st.build_line(self.ov, task_dir, 1, ["before-commit", "ts-edit", "bug-fix", "ts-edit"])
        self.assertEqual(one, two)

    def test_budget_warns_and_never_refuses(self):
        """T11: over 49152 bytes before work warns on stderr and exits 0"""
        task_dir = self.task("t11")
        start = [e for e, m in self.ov.events.items() if m["timing"] == "start"]
        size = sum(Path(p).stat().st_size for p in self.expected_paths(start) if Path(p).is_file())
        self.assertGreater(size, st.BUDGET_BYTES)
        result = run("line", "--task-dir", str(task_dir), "--attempt", "1", "--events", ",".join(start), *self.args())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("over 49152", result.stderr)
        self.assertTrue(result.stdout.startswith("Skills: "))
        small = run("line", "--task-dir", str(task_dir), "--attempt", "1", "--events", "bug-fix", *self.args())
        self.assertEqual((small.returncode, small.stderr), (0, ""))

    def test_carry_adds_unnamed_fired_events(self):
        """T12: --carry adds the events of used entries with named: no, and prints missing situations"""
        task_dir = self.task("t12")
        report = task_dir / "skills-report-1.json"
        report.write_text(json.dumps({"schema": "skills-report-v1", "entries": [
            {"skill": "principle-explain-the-number", "named": "no", "event": "measured-number", "status": "used"},
            {"skill": "tdd", "named": "no", "event": "cheap-test-target", "status": "skipped"},
            {"skill": None, "status": "missing", "situation": "edited a generated YAML file"}]}), encoding="utf-8")
        result = run("line", "--task-dir", str(task_dir), "--attempt", "2", "--events", "bug-fix", "--carry",
                     str(report), *self.args())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("events=before-done,bug-fix,measured-number ", result.stdout)
        self.assertIn("edited a generated YAML file", result.stderr)


class SiteReferenceTest(Base):
    def test_line_works_without_the_site_reference(self):
        """Without skills-site.md the overlay has no owner or synced rows, and `line` still names the pstack
        skills an event fires."""
        missing = self.tmp / "no-such-skills-site.md"
        args = ["--pstack-root", str(self.root), "--home", str(self.home), "--reference",
                str(REFERENCES / "skills.md"), "--site-reference", str(missing)]
        result = run("line", "--task-dir", str(self.task("no-site", kind="feature")), "--attempt", "1",
                     "--events", "feature,before-done", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("Skills: "), result.stdout)
        bare = st.Overlay(str(self.root), str(self.home), str(REFERENCES / "skills.md"), site_reference=str(missing))
        self.assertEqual({row["source"] for row in bare.rows.values()}, {"pstack"})
        self.assertEqual({row["source"] for row in self.ov.rows.values()}, {"pstack", "owner", "synced"})
        owner_only = [name for name, row in self.ov.rows.items() if row["source"] == "owner"]
        self.assertTrue(owner_only)
        self.assertNotIn(owner_only[0], result.stdout.split("index=")[0])

    def test_the_generic_reference_holds_no_owner_rows(self):
        text = (REFERENCES / "skills.md").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?m)^## Owner skills$")
        self.assertNotRegex(text, r"(?m)^## Synced skills$")


class OverlayTest(Base):
    def coverage(self, ov):
        """Problems of the overlays against the checkout's vendored and deployed skills."""
        _, paths = vendor()
        want = {p.split("/")[1] for p in paths if p.startswith("skills/")}
        want |= {"playbooks/" + p.rsplit("/", 1)[1][:-3] for p in paths if p.startswith("skills/poteto-mode/playbooks/")}
        have = {n for n, r in ov.rows.items() if r["source"] == "pstack"}
        owners = set(recipe_owner_skills())
        have_owner = {n for n, r in ov.rows.items() if r["source"] == "owner"}
        errs = ["uncovered: %s" % n for n in sorted((want - have) | (owners - have_owner))]
        errs += ["row without a skill: %s" % n for n in sorted((have - want) | (have_owner - owners))]
        for name, row in ov.rows.items():
            evented = row["cls"] in ("playbook", "situational")
            if evented != bool(row["events"]):
                errs.append("%s: %s %s events" % (name, row["cls"], "without" if evented else "with"))
            for event in row["events"]:
                if event not in ov.events:
                    errs.append("%s: unknown event %s" % (name, event))
                elif row["cls"] == "playbook" and ov.events[event]["timing"] != "playbook":
                    errs.append("%s: playbook row on a %s event" % (name, ov.events[event]["timing"]))
        used = {e for r in ov.rows.values() for e in r["events"]}
        errs += ["event %s fires no skill" % e for e in ov.events if e not in used | NO_SKILL_EVENTS]
        errs += ["event %s fires a skill; take it off NO_SKILL_EVENTS" % e for e in sorted(used & NO_SKILL_EVENTS)]
        return errs

    def test_coverage(self):
        """T2: one row per vendored skill, playbook and deployed owner skill; events consistent"""
        counts = {}
        for row in self.ov.rows.values():
            counts[row["source"]] = counts.get(row["source"], 0) + 1
        self.assertEqual(counts, {"pstack": 76, "owner": 29, "synced": 14})
        self.assertEqual(len(self.ov.events), 69)
        self.assertEqual(self.coverage(self.ov), [])
        controller = self.ov.version_dir / "cos" / "CONTROLLER.md"
        text = controller.read_text(encoding="utf-8")
        controller.write_text(re.sub(r"^\| technical-writing \|.*\n", "", text, flags=re.M), encoding="utf-8")
        self.assertEqual(self.coverage(self.overlay()), ["uncovered: technical-writing"])

    def drift(self, ov, pstack_files=PSTACK / "upstream"):
        """Rows whose Desc differs from the digest of their source file in the checkout."""
        out = []
        for name, row in ov.rows.items():
            if row["source"] == "pstack" and row["desc"] != "-":
                rel = ("skills/poteto-mode/%s.md" % name) if name.startswith("playbooks/") else "skills/%s/SKILL.md" % name
                source = pstack_files / rel
            elif row["source"] == "owner":
                source = owner_source(name)
            else:
                continue
            if source is not None and st.desc_sha(source) != row["desc"]:
                out.append(name)
        return out

    def test_desc_sha_drift(self):
        """T3: every Desc matches its checkout source; an edited description names its row"""
        self.assertEqual(self.drift(self.ov), [])
        copy = self.tmp / "upstream"
        shutil.copytree(PSTACK / "upstream", copy)
        skill = copy / "skills" / "technical-writing" / "SKILL.md"
        skill.write_text(skill.read_text(encoding="utf-8").replace("description:", "description: Changed.", 1),
                         encoding="utf-8")
        self.assertEqual(self.drift(self.ov, copy), ["technical-writing"])
        deployed = self.ov.rows["technical-writing"]["path"]
        self.assertEqual(self.ov.mark("technical-writing"), "")
        shutil.copy(skill, deployed)
        self.assertEqual(self.ov.mark("technical-writing"), "stale")
        self.assertIn("technical-writing/SKILL.md [stale]", st.index_text(self.ov, ["before-done"]))

    def test_description_forms(self):
        """Folded, quoted and plain descriptions collapse to the same text"""
        base = self.tmp / "forms"
        base.mkdir()
        forms = {"plain": "description: Use when x.\n  More y.\n", "folded": "description: >\n  Use when x.\n  More y.\n",
                 "quoted": 'description: "Use when x. More y."\n'}
        for name, body in forms.items():
            (base / name).mkdir()
            (base / name / "SKILL.md").write_text("---\nname: %s\n%sother: 1\n---\nbody\n" % (name, body),
                                                  encoding="utf-8")
            with self.subTest(form=name):
                self.assertEqual(st.description(base / name / "SKILL.md"), "Use when x. More y.")

    def test_list_reports_rows_and_marks(self):
        result = run("list", *self.args())
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = result.stdout.strip().split("\n")[-1]
        self.assertTrue(summary.startswith("summary: pstack 76 owner 29 synced 14 events 69 unclassified none stale none "
                                           "absent "), summary)
        absent = summary.split(" absent ")[1].split(",")
        generated = sorted(n for n, w in recipe_owner_skills().items() if w == "generated")
        synced = sorted(n for n, r in self.ov.rows.items() if r["source"] == "synced")
        self.assertEqual(sorted(absent), sorted(generated + synced))
        extra = self.home / ".agents" / "skills" / "brand-new"
        extra.mkdir(parents=True)
        (extra / "SKILL.md").write_text("---\nname: brand-new\ndescription: x\n---\n", encoding="utf-8")
        self.assertIn("unclassified brand-new ", run("list", *self.args()).stdout)


class IndexTest(Base):
    def index_files(self, text):
        out = {}
        for raw in text.split("\n"):
            match = re.fullmatch(r"- \*?([a-z0-9-]+): .* -> (.*)", raw)
            if match:
                out[match.group(1)] = match.group(2).split(", ")
        return out

    def short(self, path):
        path = str(path)
        for prefix, var in ((self.ov.version_dir / "skills", "$P"), (self.home / ".agents" / "skills", "$A"),
                            (self.home / ".claude" / "skills" / "synced", "$Y"), (self.home / ".claude" / "skills", "$C")):
            if path.startswith(str(prefix) + "/"):
                return var + path[len(str(prefix)):]
        return path

    def test_index_lists_every_skill_whatever_was_declared(self):
        """T4: the mid-task path cannot hide a skill"""
        declared_sets = [[]] + [[e] for e in self.ov.events]
        for declared in declared_sets:
            with self.subTest(declared=declared):
                text = st.index_text(self.ov, sorted(set(declared) | {"before-done"}))
                files = self.index_files(text)
                self.assertEqual(set(files), set(self.ov.events))
                for name, row in self.ov.rows.items():
                    if row["cls"] not in ("playbook", "situational"):
                        continue
                    for event in row["events"]:
                        entry = [f for f in files[event] if f.split(" [")[0] == self.short(row["path"])]
                        self.assertEqual(len(entry), 1, (name, event, files[event]))
                        if not Path(row["path"]).is_file():
                            self.assertTrue(entry[0].endswith(" [absent]"), entry)
                for event in declared:
                    self.assertIn("- *%s: " % event, text)
                owner_line = [l for l in text.split("\n") if l.startswith("## Only when the owner names them: ")][0]
                self.assertIn("reframe", owner_line.split(": ", 1)[1].split(", "))
                never_line = [l for l in text.split("\n") if l.startswith("## Never for workers: ")][0]
                self.assertIn("chief-of-staff", never_line.split(": ", 1)[1].split(", "))


class OwnerTest(Base):
    def test_scan_owner(self):
        """T6"""
        self.assertEqual(st.scan_owner(self.ov, OWNER_REFRAME), ["reframe"])
        self.assertEqual(st.scan_owner(self.ov, OWNER_SCOPE), ["writing"])
        self.assertEqual(st.scan_owner(self.ov, "verify the result"), [])
        self.assertEqual(st.scan_owner(self.ov, "please run /reframe"), ["reframe"])
        self.assertEqual(st.scan_owner(self.ov, "read ~/.agents/skills/verify/SKILL.md"), [])
        task_dir = self.task("t6", owner_words=OWNER_REFRAME)
        result = run("scan-owner", "--task-dir", str(task_dir), *self.args())
        self.assertEqual((result.returncode, result.stdout), (0, "reframe\n"))
        self.assertEqual(run("scan-owner", "--task-dir", str(self.task("t6-none")), *self.args()).stdout, "")

    def test_owner_named_skill_must_be_placed(self):
        task_dir = self.task("t6-gate", owner_words=OWNER_SCOPE)
        with self.assertRaisesRegex(st.Refusal, "the owner named writing"):
            st.build_line(self.ov, task_dir, 1, ["bug-fix"])
        line = st.build_line(self.ov, task_dir, 1, ["bug-fix"], declined=[("writing", "scope-not-invocation")])
        self.assertIn(" declined=writing:scope-not-invocation ", line)
        self.assertNotIn("writing/SKILL.md", line)


class CheckTest(Base):
    def bad_briefs(self):
        """{gate: brief path} with one fixture per gate, each failing that gate only."""
        good_dir = self.task("good")
        good, line = self.brief(good_dir, ["bug-fix", "before-commit"])
        out = {"_good": good}
        d = self.task("g-one-line")
        out["one-line"], _ = self.brief(d, ["bug-fix", "before-commit"], extra=line.replace(str(good_dir), str(d)) + "\n")
        d = self.task("g-recompute")
        _, rendered = self.brief(d, ["bug-fix"])
        out["recompute"], _ = self.brief(d, ["bug-fix"], line=rendered.replace("bug-fix.md", "feature.md"))
        d = self.task("g-retired")
        out["retired-forms"], _ = self.brief(d, ["bug-fix"], extra="Pstack: purpose=bug-fix\n")
        d = self.task("g-events")
        out["events"], _ = self.brief(d, ["bug-fix", "feature"])
        d = self.task("g-classes")
        out["classes"], _ = self.brief(d, ["bug-fix"], also=[("chief-of-staff", "x")])
        d = self.task("g-owner", owner_words=OWNER_REFRAME)
        out["owner-scan"], _ = self.brief(d, ["bug-fix"])
        d = self.task("g-kind", kind="review")
        out["task-kind"], _ = self.brief(d, ["bug-fix"])
        d = self.task("g-index")
        out["index"], _ = self.brief(d, ["bug-fix"], index="# stale index\n")
        d = self.task("g-unreadable")
        path, _ = self.brief(d, ["bug-fix"])
        path.write_bytes(path.read_bytes() + b"\xff\xfe broken\n")
        out["unreadable"] = path
        return out

    def outcome(self, module, path):
        try:
            return module.check_brief(path, self.overlay(module))
        except module.Refusal as exc:
            return ["refusal: %s" % exc]

    def test_check_gates(self):
        """T7: the exact line passes; each bad brief fails with its gate named"""
        briefs = self.bad_briefs()
        self.assertEqual(self.outcome(st, briefs.pop("_good")), [])
        self.assertEqual(sorted(briefs), sorted(GATES))
        for gate, path in briefs.items():
            with self.subTest(gate=gate):
                got = self.outcome(st, path)
                prefix = "refusal: unreadable" if gate == "unreadable" else gate + ": "
                self.assertEqual([g for g in got if not g.startswith(prefix)], [], got)
                self.assertTrue(got)
        result = run("check", "--brief", str(briefs["unreadable"]), *self.args())
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len(result.stderr.strip().split("\n")), 1)
        result = run("check", "--brief", str(briefs["events"]), *self.args())
        self.assertEqual((result.returncode, result.stdout.split(":")[0]), (1, "events"))
        good = run("check", "--brief", str(self.tmp / "state" / "good" / "brief-1.md"), *self.args())
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)

    def test_owner_scan_gate_accepts_owner_or_declined(self):
        d = self.task("g-owner-ok", owner_words=OWNER_REFRAME)
        path, _ = self.brief(d, ["bug-fix"], owner=["reframe"])
        self.assertEqual(self.outcome(st, path), [])
        path, _ = self.brief(d, ["bug-fix"], declined=[("reframe", "already-applied")])
        self.assertEqual(self.outcome(st, path), [])


class MutationTest(Base):
    """Each `# gate:` line is load-bearing: disabling it lets its bad fixture pass."""

    def mutant(self, gate):
        source = SCRIPT.read_text(encoding="utf-8")
        marked = [line for line in source.split("\n") if line.endswith("# gate: " + gate)]
        self.assertEqual(len(marked), 1, "gate %s must mark exactly one line" % gate)
        match = re.fullmatch(r"( *)if .+:  # gate: " + re.escape(gate), marked[0])
        self.assertIsNotNone(match, "gate %s must mark one `if ...:` line" % gate)
        path = self.tmp / ("mutant_%s.py" % gate.replace("-", "_"))
        path.write_text(source.replace(marked[0], "%sif False:  # gate: %s" % (match.group(1), gate)), encoding="utf-8")
        mutant_spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(mutant_spec)
        mutant_spec.loader.exec_module(module)
        return module

    def test_markers_are_the_known_gates(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(sorted(set(re.findall(r"# gate: ([a-z-]+)$", source, re.M))), sorted(GATES))

    def test_every_gate_is_load_bearing(self):
        checks = CheckTest("outcome")
        checks.tmp, checks.root, checks.home, checks.ov = self.tmp, self.root, self.home, self.ov
        briefs = checks.bad_briefs()
        briefs.pop("_good")
        for gate in GATES:
            with self.subTest(gate=gate):
                self.assertTrue(checks.outcome(st, briefs[gate]), "the fixture for %s must fail" % gate)
                self.assertEqual(checks.outcome(self.mutant(gate), briefs[gate]), [],
                                 "with gate %s disabled its fixture still failed" % gate)

    def test_t1_fails_without_the_recompute_gate(self):
        """T1 depends on G2: with it disabled, a line missing a path passes check"""
        lines = LineTest("dropped_path_failures")
        lines.tmp, lines.root, lines.home, lines.ov = self.tmp, self.root, self.home, self.ov
        self.assertNotEqual(lines.dropped_path_failures(self.mutant("recompute")), [])


class RecordTest(Base):
    def setUp(self):
        super().setUp()
        self.dir = self.task("rec")
        path, self.line = self.brief(self.dir, ["bug-fix"], owner=["reframe"])
        roles = st.line_roles(self.line, self.ov)
        by_path = {p: (how, name) for p, (how, name) in roles.items()}
        self.entries = [{"skill": name, "path": p, "named": how, "event": None if how == "owner" else
                         next(e for e in self.ov.rows[name]["events"] if e in ("bug-fix", "before-done")),
                         "fired": "start" if how != "later" else "end", "status": "used", "reason": "applied"}
                        for p, (how, name) in by_path.items()]
        self.entries.append({"skill": "technical-writing", "path": str(self.ov.rows["technical-writing"]["path"]),
                             "named": "no", "event": "docs-or-commit-text", "fired": "mid", "status": "used",
                             "reason": "wrote the commit message"})

    def report(self, entries=None, line_sha=None):
        doc = {"schema": "skills-report-v1", "task_id": "rec", "attempt": 1,
               "line_sha": line_sha or hashlib.sha256(self.line.encode()).hexdigest(),
               "entries": self.entries if entries is None else entries}
        (self.dir / "skills-report-1.json").write_text(json.dumps(doc), encoding="utf-8")
        return st.validate_report(self.dir, 1, self.ov)

    def with_entry(self, skill, **change):
        entries = [dict(e) for e in self.entries]
        for e in entries:
            if e["skill"] == skill:
                e.update(change)
        return entries

    def test_valid_report(self):
        """T5: a mid-task, unnamed technical-writing entry is accepted"""
        counts, violations = self.report()
        self.assertEqual(violations, [])
        self.assertEqual((counts["unnamed-fired"], counts["used"]), (1, len(self.entries)))
        result = run("record", "--task-dir", str(self.dir), "--attempt", "1", *self.args())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout.startswith("skills: used %d skipped 0 missing 0 unnamed-fired 1 stale 0 "
                                                 "violations []" % len(self.entries)))

    def test_rejections(self):
        """T5: each broken report names its violation"""
        missing_entry = [e for e in self.entries if e["skill"] != "principle-prove-it-works"]
        question_dir = self.dir / "inbox"
        cases = {
            "unknown skill": self.entries + [{"skill": "nope", "named": "no", "event": "debugging", "fired": "mid",
                                              "status": "used"}],
            "does not fire on event": self.with_entry("technical-writing", event="debugging"),
            "never-class and was used": self.entries + [{"skill": "chief-of-staff", "path": "x", "named": "no",
                                                         "event": None, "fired": "mid", "status": "used"}],
            "owner-named skill skipped without": self.with_entry("reframe", status="skipped", reason="other:not-needed"),
            "has 0 entries, not 1": missing_entry,
            "missing without situation": self.entries + [{"skill": None, "status": "missing"}],
            "not in the closed set": self.with_entry("principle-prove-it-works", status="skipped", reason="lazy"),
        }
        for message, entries in cases.items():
            with self.subTest(message=message):
                _, violations = self.report(entries)
                self.assertTrue(any(message in v for v in violations), violations)
        _, violations = self.report(line_sha="0" * 64)
        self.assertIn("line_sha differs from the brief's Skills: line", violations)
        question_dir.mkdir()
        (question_dir / "1-q.json").write_text("{}", encoding="utf-8")
        _, violations = self.report(self.with_entry("reframe", status="skipped", reason="other:owner-agreed",
                                                    question="1-q.json"))
        self.assertEqual(violations, [])
        result = run("record", "--task-dir", str(self.dir), "--attempt", "1", *self.args())
        self.assertEqual(result.returncode, 0)
        self.report(missing_entry)
        self.assertEqual(run("record", "--task-dir", str(self.dir), "--attempt", "1", *self.args()).returncode, 1)

    # --- the synced bucket name may change while the worker runs ---------------

    def synced_skill(self, bucket, name):
        """The path of a skill the Claude app synced into this fixture's home, under one bucket."""
        path = self.home / ".claude" / "skills" / "synced" / bucket / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text("---\nname: %s\ndescription: fixture\n---\n" % name, encoding="utf-8")
        return str(path)

    def synced_brief(self, **line):
        """A brief that names the synced skill pdf in bucket-old, which is then renamed to bucket-new.
        Returns (the path on the line, the path on the host now, the entries of every other named file)."""
        old = self.synced_skill("bucket-old", "pdf")
        self.ov = self.overlay()
        _, self.line = self.brief(self.dir, ["bug-fix"] + line.pop("events", []), **line)
        others = [{"skill": name, "path": path, "named": how, "event": None, "fired": "start", "status": "used"}
                  for path, (how, name) in st.line_roles(self.line, self.ov).items() if path != old]
        synced = self.home / ".claude" / "skills" / "synced"
        (synced / "bucket-old").rename(synced / "bucket-new")
        self.ov = self.overlay()
        return old, str(synced / "bucket-new" / "pdf" / "SKILL.md"), others

    def synced_entry(self, path, named, **change):
        return dict({"skill": "pdf", "path": path, "named": named, "event": None, "fired": "start",
                     "status": "used"}, **change)

    def test_a_synced_entry_matches_after_the_bucket_was_renamed(self):
        """The path on the line and the path the worker read both stand for the skill, in its own role"""
        for named, line in (("now", {"events": ["pdf-file"]}), ("owner", {"owner": ["pdf"]}),
                            ("also", {"also": [("pdf", "fixture")]})):
            self.dir = self.task("synced-" + named)
            old, new, others = self.synced_brief(**line)
            for path in (old, new):
                with self.subTest(named=named, path=path):
                    self.assertEqual(self.report(others + [self.synced_entry(path, named)])[1], [])
            wrong = "owner" if named == "now" else "now"
            with self.subTest(named=named, recorded_as=wrong):
                self.assertEqual(len(self.report(others + [self.synced_entry(new, wrong)])[1]), 1)
            result = run("record", "--task-dir", str(self.dir), "--attempt", "1", *self.args())
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.report(others + [self.synced_entry(new, named)])
            result = run("record", "--task-dir", str(self.dir), "--attempt", "1", *self.args())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            shutil.rmtree(self.home / ".claude" / "skills" / "synced")

    def test_two_entries_for_one_synced_skill_in_two_buckets_are_refused(self):
        old, new, others = self.synced_brief(events=["pdf-file"])
        _, violations = self.report(others + [self.synced_entry(old, "now"), self.synced_entry(new, "now")])
        self.assertEqual(violations, ["%s has 2 entries, not 1" % old])

    def test_a_synced_path_with_another_skill_name_is_refused(self):
        old, new, others = self.synced_brief(events=["pdf-file"])
        docx = self.synced_skill("bucket-new", "docx")
        for skill, path in (("docx", old), ("docx", new), ("pdf", docx), ("principle-prove-it-works", new)):
            with self.subTest(skill=skill, path=path):
                _, violations = self.report(others + [self.synced_entry(path, "now", skill=skill)])
                self.assertEqual(len(violations), 2, violations)
                self.assertTrue(violations[0].startswith("entry %d: " % len(others)), violations)
                self.assertEqual(violations[1], "%s has 0 entries, not 1" % old)

    def test_a_pstack_path_still_needs_an_exact_match(self):
        """Only synced paths match by name: a pstack or owner file read from another place is not the named one"""
        path, self.line = self.brief(self.dir, ["bug-fix", "before-commit"])
        entries = [{"skill": name, "path": p, "named": how, "event": None, "fired": "start", "status": "used"}
                   for p, (how, name) in st.line_roles(self.line, self.ov).items()]
        self.assertEqual(self.report(entries)[1], [])
        version = self.ov.version_dir.name
        for skill, there, elsewhere in (("principle-prove-it-works", version, "0123456789ab-r42"),
                                        ("verify", "/.agents/skills/", "/.claude/skills/")):
            with self.subTest(skill=skill):
                named = next(e["path"] for e in entries if e["skill"] == skill)
                moved = named.replace(there, elsewhere)
                self.assertNotEqual(moved, named)
                _, violations = self.report([dict(e, path=moved) if e["skill"] == skill else e for e in entries])
                self.assertEqual(len(violations), 2, violations)
                self.assertIn("the line does not name %s" % moved, violations[0])
                self.assertEqual(violations[1], "%s has 0 entries, not 1" % named)


class KitTest(Base):
    """kits ride the same events, index and report (design section 7)."""

    def plan(self, delivery="pull"):
        plan = {"harness": "claude", "route": "agent", "kits": ["floor", "git-pr", "lang-ruby"],
                "kit_reasons": {"floor": "always", "git-pr": "event before-commit", "lang-ruby": "scope a.rb"},
                "kits_sha": "a" * 64, "kit_delivery": delivery, "kit_file": "/plans/p/kits.md",
                "at_trigger": [{"kit": "lang-ruby", "path": "/r/ruby.md", "when": "before the first edit of a *.rb file"}],
                "on_demand": [{"kit": "git-pr", "path": "/d/git-commit-detail.md"}]}
        path = self.tmp / ("plan-%s.json" % delivery)
        path.write_text(json.dumps(plan), encoding="utf-8")
        return path

    def line_with_kits(self, task_dir, delivery="pull"):
        return st.build_line(self.ov, task_dir, 1, ["bug-fix", "before-commit"], kits_plan=self.plan(delivery))

    def test_index_lists_pull_file_at_trigger_and_record_rule(self):
        task_dir = self.task("kits-pull")
        self.line_with_kits(task_dir)
        index = (task_dir / "skills-1.md").read_text(encoding="utf-8")
        self.assertIn("Before you start, read: /plans/p/kits.md (the kits git-pr, lang-ruby;", index)
        self.assertIn("- kit:lang-ruby before the first edit of a *.rb file -> /r/ruby.md", index)
        self.assertIn("kit:git-pr -> /d/git-commit-detail.md", index)
        self.assertIn('{"skill": "kit:<name>"', index)
        kits = json.loads((task_dir / "kits-1.json").read_text(encoding="utf-8"))
        self.assertEqual(kits["kits"], ["floor", "git-pr", "lang-ruby"])

    def test_push_index_says_pushed_and_no_pull_line(self):
        task_dir = self.task("kits-push")
        self.line_with_kits(task_dir, "push")
        index = (task_dir / "skills-1.md").read_text(encoding="utf-8")
        self.assertIn("Pushed at launch (already in your instructions): floor, git-pr, lang-ruby.", index)
        self.assertNotIn("Before you start, read: /plans/p/kits.md", index)

    def test_without_kits_the_index_has_no_kit_section(self):
        task_dir = self.task("no-kits")
        st.build_line(self.ov, task_dir, 1, ["bug-fix"])
        self.assertNotIn("## Kits", (task_dir / "skills-1.md").read_text(encoding="utf-8"))

    def test_check_passes_with_kits_and_fails_when_the_kit_section_is_dropped(self):
        task_dir = self.task("kits-check")
        line = self.line_with_kits(task_dir)
        brief = task_dir / "brief-1.md"
        brief.write_text("You are the execution worker.\n%s\nAcceptance criteria:\n- x\n" % line, encoding="utf-8")
        self.assertEqual(st.check_brief(brief, self.ov), [])
        index = task_dir / "skills-1.md"
        index.write_text(index.read_text(encoding="utf-8").split("## Kits")[0], encoding="utf-8")
        self.assertTrue(any(f.startswith("index:") for f in st.check_brief(brief, self.ov)))

    def test_refuses_a_static_plan(self):
        path = self.tmp / "static.json"
        path.write_text(json.dumps({"harness": "claude", "profile": "dev"}), encoding="utf-8")
        with self.assertRaisesRegex(st.Refusal, "not a composed launch plan"):
            st.build_line(self.ov, self.task("static"), 1, ["bug-fix"], kits_plan=path)

    def test_record_requires_one_entry_per_kit(self):
        task_dir = self.task("kits-record")
        line = self.line_with_kits(task_dir)
        (task_dir / "brief-1.md").write_text("x\n%s\n" % line, encoding="utf-8")
        roles = st.line_roles(line, self.ov)
        entries = [{"skill": name, "path": p, "named": how, "event": None, "fired": "start", "status": "skipped",
                    "reason": "event-did-not-occur"} for p, (how, name) in roles.items()]

        def report(kit_entries):
            doc = {"schema": "skills-report-v1", "attempt": 1, "line_sha": hashlib.sha256(line.encode()).hexdigest(),
                   "entries": entries + kit_entries}
            (task_dir / "skills-report-1.json").write_text(json.dumps(doc), encoding="utf-8")
            return st.validate_report(task_dir, 1, self.ov)[1]

        good = [{"skill": "kit:git-pr", "status": "used"},
                {"skill": "kit:lang-ruby", "status": "skipped", "reason": "event-did-not-occur"}]
        self.assertEqual(report(good), [])
        self.assertIn("kit:lang-ruby has 0 entries, not 1", report(good[:1]))
        self.assertIn("kit:git-pr has 2 entries, not 1", report(good + good[:1]))
        self.assertTrue(any("kit:infra is not a kit of this attempt" in v
                            for v in report(good + [{"skill": "kit:infra", "status": "used"}])))
        self.assertTrue(any("not in the closed set" in v
                            for v in report([good[0], dict(good[1], reason="lazy")])))


class StatsTest(Base):
    def test_stats_aggregates_reports(self):
        """T13"""
        for name, status, reason in (("s1", "used", None), ("s2", "skipped", "event-did-not-occur")):
            d = self.task(name)
            self.brief(d, ["bug-fix"])
            entry = {"skill": "principle-prove-it-works", "named": "later", "event": "before-done", "fired": "end",
                     "status": status}
            if reason:
                entry["reason"] = reason
            extra = [{"skill": "technical-writing", "named": "no", "event": "docs-or-commit-text", "fired": "mid",
                      "status": "used"}, {"skill": None, "status": "missing", "situation": "situation " + name}]
            (d / "skills-report-1.json").write_text(json.dumps({"schema": "skills-report-v1",
                                                                "entries": [entry] + extra}), encoding="utf-8")
        self.brief(self.task("s3"), ["bug-fix"])
        out = st.stats(self.tmp / "state", self.ov)
        self.assertEqual(out["reports"], 2)
        self.assertEqual(out["briefs_without_report"], 1)
        self.assertEqual(out["skills"]["principle-prove-it-works"],
                         {"named": 2, "used": 1, "skipped": {"event-did-not-occur": 1}, "unnamed-fired": 0})
        self.assertEqual(out["skills"]["technical-writing"]["unnamed-fired"], 2)
        self.assertEqual(out["events"]["docs-or-commit-text"], {"used": 2, "skipped": 0, "unnamed-fired": 2})
        self.assertEqual(sorted(m["situation"] for m in out["missing"]), ["situation s1", "situation s2"])
        self.assertEqual(out["briefs_without_line"], 0)
        result = run("stats", "--state-dir", str(self.tmp / "state"), *self.args())
        self.assertEqual(json.loads(result.stdout)["reports"], 2)

    def test_stats_counts_briefs_that_never_used_the_routing(self):
        """2026-12-09 to 12-12: 75 briefs without the line read as `reports: 0, briefs_without_report: 0`"""
        for name, text in (("old", "Pstack: before you start, read x/SKILL.md\n"),
                           ("free", "Relevant skills (pstack, read these): x/SKILL.md\n")):
            (self.task(name) / "brief-1.md").write_text(text, encoding="utf-8")
        (self.task("broken") / "brief-1.md").write_bytes(b"Skills: \xff\xfe\n")
        self.brief(self.task("good"), ["bug-fix"])
        self.task("waived", kind="build")
        (self.tmp / "state" / "waived" / "task.json").write_text(json.dumps({"attempts": [
            {"number": 1}, {"number": 2, "skills_gate": {"state": "waived", "waivers": [
                {"command": "bind", "reason": "no skill fits", "at": "x", "owner": "o", "refused": []}]}}]}),
            encoding="utf-8")
        result = run("stats", "--state-dir", str(self.tmp / "state"), *self.args())
        out = json.loads(result.stdout)
        self.assertEqual((out["briefs_without_line"], out["briefs_without_report"], out["reports"]), (2, 1, 0))
        self.assertEqual(out["unreadable"], [str(self.tmp / "state" / "broken" / "brief-1.md")])
        self.assertEqual(out["waivers"], [{"task": "waived", "attempt": 2, "command": "bind",
                                           "reason": "no skill fits"}])
        self.assertEqual(st.stats(self.tmp / "state", self.ov, since=2 ** 40)["briefs_without_line"], 0)


# The Method experiment's names and the retired brief line forms; none may come back.
RETIRED = ("method-eligible", "method-arm", "method-review-of", "method-metrics", "method-host.json", "method-repos",
           "method-paused", "Review method", "Method:", "Pstack:")


class ReferenceTest(unittest.TestCase):
    def test_retired_tokens_are_gone(self):
        """T8: scans the CoS sources and pstack cos/; positive control finds today's names.
        skill_triggers.py names the retired line forms to reject them, so it is not scanned."""
        files = [SKILL_DIR / "SKILL.md", COOKBOOKS / "claude-code" / "chief-of-staff-skill.rb", PSTACK / "VENDOR.md"]
        files += sorted(REFERENCES.glob("*.md")) + sorted((PSTACK / "cos").glob("*.md"))
        files += [p for p in sorted(HERE.glob("*.py")) if p.name not in (Path(__file__).name, SCRIPT.name)]
        self.assertGreater(len(files), 30)
        found = {}
        for path in files:
            text = path.read_text(encoding="utf-8")
            for token in RETIRED:
                if token in text:
                    found.setdefault(str(path.relative_to(REPO)), []).append(token)
        self.assertEqual(found, {})
        self.assertIn("Skills:", (REFERENCES / "brief.md").read_text(encoding="utf-8"))
        self.assertIn("skill_triggers.py", (REFERENCES / "dispatch.md").read_text(encoding="utf-8"))

    def test_templates(self):
        """T9: brief, dispatch and procedures carry the Skills line, the mid-task rules and the record step"""
        text = (REFERENCES / "brief.md").read_text(encoding="utf-8")
        worker = text[text.index("You are the execution worker for task <id>"):text.index("## Reviewer brief")]
        reviewer = text[text.index("## Reviewer brief"):]
        for name, block in (("worker", worker), ("reviewer", reviewer)):
            with self.subTest(block=name):
                self.assertEqual(len(re.findall(r"^Skills: ", block, re.M)), 1)
        self.assertIn("Skills: <exact output of scripts/skill_triggers.py line; references/skills.md>", worker)
        self.assertIn("Skills: <exact output of scripts/skill_triggers.py line with at least --events review-diff, or "
                      "review-no-diff when there is no diff>, in place of the worker template's Skills line", reviewer)
        flat = " ".join(worker.split())
        self.assertIn("task skills and the files the Skills line names;", flat)
        self.assertIn("Relevant primary sources: ", flat)
        self.assertIn("read the trigger index the Skills line names", flat)
        self.assertIn("read every file on its line before you act on it", flat)
        self.assertIn("read the index again after a compaction or a resume", flat)
        self.assertIn("write <task-dir>/skills-report-<n>.json", flat)
        for label in ("Method", "Writable", "Tests", "Review method", "Pstack"):
            with self.subTest(label=label):
                self.assertNotRegex(text, r"(?m)^%s: " % label)
        grants = re.findall(r"(?m)^Grants: .*$", text)
        self.assertEqual(len(grants), 1)
        self.assertNotIn("method", grants[0].lower())
        dispatch = (REFERENCES / "dispatch.md").read_text(encoding="utf-8")
        section = dispatch[dispatch.index("### Skills in briefs\n"):]
        section = " ".join(section[:section.index("\n### ", 5)].split())
        self.assertIn("references/skills.md", section)
        self.assertIn("If `line` or `check` exits 2, do not launch", section)
        self.assertNotIn("Method routing", dispatch)
        procedures = " ".join((REFERENCES / "procedures.md").read_text(encoding="utf-8").split())
        self.assertIn("skill_triggers.py check --brief` exits 0 before launch", procedures)
        self.assertIn("At every receive, run `skill_triggers.py record", procedures)
        self.assertIn("write the brief with `scripts/brief.py`", procedures)
        self.assertIn("written by `scripts/brief.py`", section)

    def test_a_merged_skill_change_reaches_the_running_controller(self):
        """The step between an applied change and the next dispatch: read again, then check and record once"""
        text = (REFERENCES / "procedures.md").read_text(encoding="utf-8")
        section = text.split("\n### After a change to this skill\n", 1)[1].split("\n### ", 1)[0]
        steps = re.findall(r"^[0-9]\. (.*(?:\n   .*)*)", section, re.M)
        flat = [" ".join(step.split()) for step in steps]
        self.assertIn("before its next dispatch", " ".join(section.split()))
        self.assertTrue(flat[0].startswith("Read again every changed file"), flat)
        self.assertIn("scratch scripts, memory files and compaction summary", flat[1])
        for command in ("check", "record"):
            self.assertIn("`skill_triggers.py %s`" % command, flat[2])
        self.assertIn("one real task", flat[2])
        self.assertIn("No other dispatch starts until then", flat[2])

    def test_remote_store_reads_task_kind_and_waivers_despite_stale_export(self):
        tmp = Path(tempfile.mkdtemp(prefix="cos-st-remote-"))
        self.addCleanup(shutil.rmtree, tmp)
        import test_remote_store as trs
        host = trs.Host(tmp, "remote")
        tid = "0123456789abcdef"
        stale = {
            **trs.new_task(tid),
            "task_kind": "build",
            "attempts": [{"number": 1, "nonce": "a" * 16}],
        }
        authoritative = {
            **stale,
            "task_kind": "review",
            "attempts": [{"number": 1, "nonce": "a" * 16,
                          "skills_gate": {"waivers": [{"command": "check", "reason": "waived"}]}}],
        }
        import item_store
        import ledger_import
        seed = tmp / "seed"
        (seed / tid).mkdir(parents=True)
        (seed / tid / "task.json").write_text(json.dumps(authoritative), encoding="utf-8")
        service = item_store.SqliteItemStore(host.service)
        try:
            ledger_import.import_ledger(seed, service)
        finally:
            service.close()
        (host.root / tid).mkdir(parents=True, exist_ok=True)
        (host.root / tid / "task.json").write_text(json.dumps(stale), encoding="utf-8")
        with host.env():
            self.assertEqual(st.task_kind(host.root / tid), "review")
            waivers = st.gate_waivers(host.root / tid)
        self.assertEqual(len(waivers), 1)
        self.assertEqual(waivers[0]["reason"], "waived")


if __name__ == "__main__":
    unittest.main()
