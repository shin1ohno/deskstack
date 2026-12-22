"""vendor/pstack/ holds exactly the pstack version that its VENDOR.md names.

VENDOR.md pins the upstream commit, lists every copied file with its git blob SHA, and gives the adapter revision.
Commit and revision together name the version. Workers read a deployed version by its name, so the content of a
version never changes. A changed byte needs a new revision and a new digest in PINNED.

These checks came from bin/test-claude-distribution in the setup repository. The checks of the deploy recipe stayed
there.
"""

import hashlib
import re
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from tests import REPO_ROOT
from tests.cos.test_deploy_list import entries

VENDOR = "vendor/pstack"
# version -> content_digest() of its tree. Add a line at the end for each new version. Never change a line. The last
# line is the version that vendor/pstack/ holds.
PINNED = {
    "a0ddd1a6e4d5-r6": "ae2833f8b7e06818498eadc3f140fa3db04923bde7dcbf1a85bc8bd46fa25b56",
}
BLOB_LINE = re.compile(r"100644 blob ([0-9a-f]{40}) +([0-9]+)\tpstack/([A-Za-z0-9._/-]+)")
WORKER_LIMIT = 6656
CONTROLLER_LIMIT = 12288
EVENT_CLASSES = ("playbook", "situational")
CLASSES = EVENT_CLASSES + ("owner", "never")
RETIRED_WORDS = ("method-eligible", "method-arm", "method-review-of", "method-metrics", "method-host.json",
                 "method-repos", "method-paused", "Review method")


def files_under(top):
    """The files under top, as sorted relative paths."""
    return sorted(path.relative_to(top).as_posix() for path in top.rglob("*") if path.is_file())


def blob_lines(vendor_md):
    return [line for line in vendor_md.split("\n") if line.startswith("100644 blob ")]


def version_of(vendor_md):
    """The version VENDOR.md names, such as a0ddd1a6e4d5-r6, or None."""
    commit = re.search(r"^Commit: ([0-9a-f]{40})$", vendor_md, re.M)
    revision = re.search(r"^Adapter revision: (r[0-9]+)$", vendor_md, re.M)
    return f"{commit.group(1)[:12]}-{revision.group(1)}" if commit and revision else None


def content_digest(tree):
    """SHA-256 over the manifest lines of VENDOR.md, then the path and bytes of every file under cos/.

    The manifest lines hold the blob SHA of every upstream file, so they cover the upstream bytes.
    """
    lines = blob_lines((tree / "VENDOR.md").read_text(encoding="utf-8"))
    digest = hashlib.sha256(("\n".join(lines) + "\n").encode())
    for path in files_under(tree / "cos"):
        digest.update(path.encode() + b"\0" + (tree / "cos" / path).read_bytes() + b"\0")
    return digest.hexdigest()


def vendor_problems(tree):
    """What keeps tree from being the version its VENDOR.md names, as messages. [] when nothing does."""
    vendor_md = (tree / "VENDOR.md").read_text(encoding="utf-8")
    problems, manifest = [], {}
    for line in blob_lines(vendor_md):
        match = BLOB_LINE.fullmatch(line)
        if match:
            manifest[match.group(3)] = (match.group(1), int(match.group(2)))
        else:
            problems.append(f"VENDOR.md manifest line is malformed: {line}")

    version = version_of(vendor_md)
    if version is None:
        problems.append("VENDOR.md must name Commit and Adapter revision")
    elif version not in PINNED:
        problems.append(f"{version} is not in PINNED")
    elif content_digest(tree) != PINNED[version]:
        problems.append(f"{version}: content changed without raising Adapter revision")
    for line in vendor_md.split("\n"):
        if line.startswith("Retired:") and not re.fullmatch(r"Retired: [0-9a-f]{12}-r[0-9]+", line):
            problems.append(f"VENDOR.md Retired line is malformed: {line}")
        elif line == f"Retired: {version}":
            problems.append(f"{version} is the current version and is retired")

    upstream = tree / "upstream"
    difference = sorted(set(files_under(upstream)) ^ set(manifest))
    if difference:
        problems.append(f"upstream/ differs from the VENDOR.md manifest: {difference}")
    if "LICENSE" not in manifest:
        problems.append("LICENSE is not vendored")
    for path, (sha, size) in manifest.items():
        if (upstream / path).is_file():
            data = (upstream / path).read_bytes()
            if (hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest(), len(data)) != (sha, size):
                problems.append(f"{path}: blob SHA or size differs from VENDOR.md")
    for path in files_under(tree):
        if stat.S_IMODE((tree / path).stat().st_mode) & 0o111:
            problems.append(f"{path}: executable")
        if "scripts" in path.split("/"):
            problems.append(f"{path}: a scripts/ directory is never vendored")
    if files_under(tree / "cos") != ["CONTROLLER.md", "WORKER.md"]:
        problems.append("cos/ must hold only CONTROLLER.md and WORKER.md")
        return problems
    if (tree / "cos/WORKER.md").stat().st_size > WORKER_LIMIT:
        problems.append(f"cos/WORKER.md is over {WORKER_LIMIT} bytes")
    return problems + controller_problems((tree / "cos/CONTROLLER.md").read_text(encoding="utf-8"), manifest)


def controller_problems(text, vendored):
    """What is wrong with cos/CONTROLLER.md, given the vendored upstream paths."""
    problems = []
    if len(text.encode()) > CONTROLLER_LIMIT:
        problems.append(f"cos/CONTROLLER.md is over {CONTROLLER_LIMIT} bytes")
    if "--tools" in text or re.search(r"/(?:home|Users|root)/|~/", text):
        problems.append("cos/CONTROLLER.md names a launch tool list or an absolute home path")
    named = [word for word in RETIRED_WORDS if word in text]
    if named:
        problems.append(f"cos/CONTROLLER.md names the retired Method experiment: {', '.join(named)}")
    section = re.search(r"^## Skills\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if section is None:
        return problems + ["cos/CONTROLLER.md has no ## Skills section"]

    rows = [[cell.strip() for cell in line.strip().removeprefix("|").removesuffix("|").split("|")]
            for line in section.group(1).split("\n") if line.startswith("|")][1:]
    rows = [cells for cells in rows if not all(re.fullmatch(r"[-: ]+", cell) for cell in cells)]
    want = {match.group(1) for path in vendored if (match := re.match(r"skills/([^/]+)/", path))}
    want |= {f"playbooks/{match.group(1)}" for path in vendored
             if (match := re.fullmatch(r"skills/poteto-mode/playbooks/([^/]+)\.md", path))}
    names = [cells[0] for cells in rows]
    if sorted(names) != sorted(want):
        problems.append("cos/CONTROLLER.md rows differ from the vendored skills and playbooks: "
                        f"{sorted(want ^ set(names)) or 'a row is there twice'}")
    for cells in rows:
        if len(cells) != 5 or cells[1] not in CLASSES:
            problems.append(f"cos/CONTROLLER.md row {cells[0]} has an unknown class or not 5 cells")
            continue
        needs_event = cells[1] in EVENT_CLASSES
        if needs_event != bool(re.fullmatch(r"[a-z0-9-]+(,[a-z0-9-]+)*", cells[2]) and cells[2] != "-"):
            problems.append(f"cos/CONTROLLER.md row {cells[0]}: {cells[1]} "
                            f"{'without' if needs_event else 'with'} an event")
    return problems


def deploy_problems(listed, files):
    """How the DEPLOY entries differ from files, the repository paths that ship, as sorted tuples."""
    problems = {("listed twice", entry) for entry in listed if listed.count(entry) > 1}
    problems |= {("not listed", path) for path in set(files) - set(listed)}
    problems |= {("listed, not a vendored file", entry) for entry in set(listed) - set(files)}
    return sorted(problems)


def edit(path, change):
    before = path.read_text(encoding="utf-8")
    after = change(before)
    if after == before:
        raise AssertionError(f"the edit of {path.name} changed nothing")
    path.write_text(after, encoding="utf-8")


def append(path, text):
    edit(path, lambda before: before + text)


def add_file(tree, path, body=b"x\n", listed=False):
    """Add upstream/<path>, and its manifest line when listed."""
    target = tree / "upstream" / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    if listed:
        sha = hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()
        add_blob_line(tree, f"100644 blob {sha} {len(body):7}\tpstack/{path}")


def add_blob_line(tree, line):
    edit(tree / "VENDOR.md", lambda text: text.replace("```text\n", f"```text\n{line}\n", 1))


def drop_file(tree, path):
    """Delete upstream/<path> and its manifest line."""
    (tree / "upstream" / path).unlink()
    edit(tree / "VENDOR.md", lambda text: re.sub(rf"^100644 blob .*\tpstack/{re.escape(path)}\n", "", text,
                                                 flags=re.M))


def replace_line(tree, name, pattern, replacement):
    edit(tree / name, lambda text: re.sub(pattern, replacement, text, count=1, flags=re.M))


def retire(tree, version):
    replace_line(tree, "VENDOR.md", r"^(Version directory: \S+\n)", rf"\g<1>Retired: {version}\n")


TDD = "upstream/skills/tdd/SKILL.md"
CONTROLLER = "cos/CONTROLLER.md"
CURRENT = list(PINNED)[-1]
# (what is wrong, the problem it must cause, the change to a good tree)
CONTROLS = (
    ("a byte is added to an upstream file", r"tdd/SKILL\.md: blob SHA", lambda t: append(t / TDD, "x")),
    ("an upstream file is edited at the same size", r"tdd/SKILL\.md: blob SHA",
     lambda t: edit(t / TDD, lambda text: text.replace("a", "b", 1))),
    ("an upstream file is not in the manifest", r"upstream/ differs .*arena",
     lambda t: add_file(t, "skills/arena/SKILL.md")),
    ("an upstream file is missing", r"upstream/ differs .*skills/why",
     lambda t: (t / "upstream/skills/why/SKILL.md").unlink()),
    ("the manifest names a path outside upstream/", r"upstream/ differs .*\.\./x\.md",
     lambda t: add_blob_line(t, f"100644 blob {'0' * 40}       1\tpstack/skills/../../x.md")),
    ("the manifest is empty", r"upstream/ differs",
     lambda t: edit(t / "VENDOR.md", lambda text: re.sub(r"^100644 blob .*\n", "", text, flags=re.M))),
    ("a manifest line is malformed", r"manifest line is malformed",
     lambda t: add_blob_line(t, "100644 blob notahexsha 1\tpstack/x.md")),
    ("a file is executable", r"tdd/SKILL\.md: executable", lambda t: (t / TDD).chmod(0o755)),
    ("an upstream script is vendored", r"scripts/ directory is never vendored",
     lambda t: add_file(t, "skills/poteto-mode/scripts/notes.md", listed=True)),
    ("LICENSE is dropped", r"LICENSE is not vendored", lambda t: drop_file(t, "LICENSE")),
    ("the Commit line is missing", r"must name Commit and Adapter revision",
     lambda t: replace_line(t, "VENDOR.md", r"^Commit: .*\n", "")),
    ("the Adapter revision line is missing", r"must name Commit and Adapter revision",
     lambda t: replace_line(t, "VENDOR.md", r"^Adapter revision: .*\n", "")),
    ("the revision is raised without a digest", r"-r[0-9]+ is not in PINNED",
     lambda t: replace_line(t, "VENDOR.md", r"^Adapter revision: r[0-9]+$", "Adapter revision: r999")),
    ("a Retired line is malformed", r"Retired line is malformed", lambda t: retire(t, "0123456789AB-r1")),
    ("the current version is retired", r"is the current version and is retired", lambda t: retire(t, CURRENT)),
    ("cos/ holds another file", r"cos/ must hold only", lambda t: (t / "cos/NOTES.md").write_text("x\n")),
    ("WORKER.md is too long", r"WORKER\.md is over 6656 bytes",
     lambda t: (t / "cos/WORKER.md").write_text("x" * 6657)),
    ("CONTROLLER.md is too long", r"CONTROLLER\.md is over 12288 bytes",
     lambda t: append(t / CONTROLLER, " " * 12289)),
    ("CONTROLLER.md names a home path", r"names a launch tool list or an absolute home path",
     lambda t: append(t / CONTROLLER, "see ~/x\n")),
    ("CONTROLLER.md names the retired experiment", r"retired Method experiment: method-eligible",
     lambda t: append(t / CONTROLLER, "[method-eligible]\n")),
    ("CONTROLLER.md has no Skills section", r"has no ## Skills section",
     lambda t: replace_line(t, CONTROLLER, r"^## Skills$", "## Rows")),
    ("CONTROLLER.md lacks a row", r"rows differ .*\['technical-writing'\]",
     lambda t: replace_line(t, CONTROLLER, r"^\| technical-writing \|.*\n", "")),
    ("a CONTROLLER.md row has an unknown class", r"row tdd has an unknown class",
     lambda t: replace_line(t, CONTROLLER, r"^\| tdd \| situational \|", "| tdd | sometimes |")),
    ("a situational CONTROLLER.md row has no event", r"row why: situational without an event",
     lambda t: replace_line(t, CONTROLLER, r"^\| why \| situational \| [a-z-]+ \|", "| why | situational | - |")),
)


class PstackVendorTest(unittest.TestCase):
    def setUp(self):
        self.vendor = REPO_ROOT / VENDOR
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)

    def copy(self, name="tree"):
        return Path(shutil.copytree(self.vendor, self.scratch / name))

    def test_the_tree_has_the_pinned_digest(self):
        self.assertEqual(version_of((self.vendor / "VENDOR.md").read_text(encoding="utf-8")), CURRENT)
        self.assertEqual(content_digest(self.vendor), PINNED[CURRENT])

    def test_the_tree_is_the_version_vendor_md_names(self):
        self.assertEqual(vendor_problems(self.vendor), [])

    def test_the_same_version_with_other_bytes_is_refused(self):
        changes = {
            "WORKER.md changed": lambda t: append(t / "cos/WORKER.md", "\n"),
            "an upstream file and its manifest line dropped": lambda t: drop_file(t, "skills/architect/SKILL.md"),
        }
        for number, (name, change) in enumerate(changes.items()):
            with self.subTest(name):
                tree = self.copy(f"same-version-{number}")
                change(tree)
                self.assertIn(f"{CURRENT}: content changed without raising Adapter revision", vendor_problems(tree))

    def test_each_wrong_tree_is_reported(self):
        for number, (name, problem, change) in enumerate(CONTROLS):
            with self.subTest(name):
                tree = self.copy(f"control-{number:02}")
                change(tree)
                self.assertRegex("\n".join(vendor_problems(tree)), problem)

    def test_an_older_version_may_be_retired(self):
        tree = self.copy()
        retire(tree, "0123456789ab-r1")
        self.assertEqual(vendor_problems(tree), [])

    def test_deploy_lists_every_vendored_file(self):
        listed = entries((self.vendor / "DEPLOY").read_text(encoding="utf-8"))
        files = [f"{VENDOR}/{path}" for path in files_under(self.vendor) if path != "DEPLOY"]
        self.assertEqual(deploy_problems(listed, files), [])

        dropped, extra = f"{VENDOR}/upstream/LICENSE", f"{VENDOR}/upstream/skills/arena/SKILL.md"
        self.assertEqual(deploy_problems([entry for entry in listed if entry != dropped], files),
                         [("not listed", dropped)])
        self.assertEqual(deploy_problems(listed + [extra], files), [("listed, not a vendored file", extra)])
        self.assertEqual(deploy_problems(listed + [dropped], files), [("listed twice", dropped)])


if __name__ == "__main__":
    unittest.main()
