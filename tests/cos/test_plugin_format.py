"""The files Claude Code reads when it installs the plugin: both manifests, and the front matter of every skill,
command and agent.

`claude plugin validate` runs in CI too. It only warns about a front matter that is missing, and an agent without its
`tools` line gets every tool instead of its own list.
"""

import json
import re
import unittest

from tests import REPO_ROOT
from tests.cos.front_matter import front_matter

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
VERSION = re.compile(r"\d+\.\d+\.\d+")
# {kind: the front matter keys that need a value}
KEYS = {"skill": ("name", "description"), "command": ("description",), "agent": ("name", "description", "tools")}
DESCRIPTION_LIMIT = 1024   # characters; Claude Code shows no more of a skill's description


def document_problems(kind, name, text):
    """What is wrong with the front matter of a skill, command or agent that its path calls name."""
    parsed = front_matter(text.splitlines())
    if parsed is None:
        return ["no front matter (a first line '---' and a closing '---')"]
    keys = parsed[0]
    problems = [f"no value for {key!r}" for key in KEYS[kind] if not keys.get(key)]
    if keys.get("name", name) != name:
        problems.append(f"the name is {keys['name']!r}, its path says {name!r}")
    if len(keys.get("description", "")) > DESCRIPTION_LIMIT:
        problems.append(f"the description is longer than {DESCRIPTION_LIMIT} characters")
    return problems


def manifest_problems(plugin, marketplace):
    """What is wrong with plugin.json and marketplace.json, given as their parsed contents."""
    problems = []
    if not NAME.fullmatch(str(plugin.get("name"))):
        problems.append("plugin.json: the name is not in kebab case")
    if not VERSION.fullmatch(str(plugin.get("version"))):
        problems.append("plugin.json: the version is not MAJOR.MINOR.PATCH")
    if not plugin.get("description"):
        problems.append("plugin.json: no description")
    if not NAME.fullmatch(str(marketplace.get("name"))):
        problems.append("marketplace.json: the name is not in kebab case")
    if not (marketplace.get("owner") or {}).get("name"):
        problems.append("marketplace.json: no owner name")
    if [(entry.get("name"), entry.get("source")) for entry in marketplace.get("plugins", [])] != [(plugin.get("name"),
                                                                                                   "./")]:
        problems.append("marketplace.json: it does not list this plugin alone, at ./")
    return problems


def documents():
    """[(kind, the name its path gives, path)] of every skill, command and agent."""
    return ([("skill", path.name, path / "SKILL.md") for path in sorted((REPO_ROOT / "skills").iterdir())
             if path.is_dir()]
            + [("command", path.stem, path) for path in sorted((REPO_ROOT / "commands").glob("*.md"))]
            + [("agent", path.stem, path) for path in sorted((REPO_ROOT / "agents").glob("*.md"))])


class PluginFormatTest(unittest.TestCase):
    def test_every_skill_command_and_agent_has_its_front_matter(self):
        found = documents()
        self.assertGreater(len(found), 12)
        self.assertEqual({kind for kind, _, _ in found}, set(KEYS))
        for kind, name, path in found:
            with self.subTest(path=str(path.relative_to(REPO_ROOT))):
                self.assertTrue(path.is_file())
                self.assertEqual(document_problems(kind, name, path.read_text(encoding="utf-8")), [])

    def test_the_manifests_describe_this_plugin(self):
        folder = REPO_ROOT / ".claude-plugin"
        self.assertEqual(manifest_problems(*(json.loads((folder / name).read_text(encoding="utf-8"))
                                             for name in ("plugin.json", "marketplace.json"))), [])

    def test_a_broken_document_is_reported(self):
        good = "---\nname: probe\ndescription: >\n  Two\n  lines.\ntools: Read\n---\n# Probe\n"
        self.assertEqual(document_problems("agent", "probe", good), [])
        for text in ("# Probe\n", good.replace("---\n# Probe", "# Probe"), good.replace("name: probe\n", ""),
                     good.replace("name: probe", "name: other"), good.replace(">\n  Two\n  lines.", ""),
                     good.replace("tools: Read\n", ""), good.replace("Two", "x" * 1100)):
            with self.subTest(text=text[:60]):
                self.assertEqual(len(document_problems("agent", "probe", text)), 1)

    def test_a_broken_manifest_is_reported(self):
        plugin = {"name": "probe", "version": "1.0.0", "description": "d"}
        market = {"name": "probe", "owner": {"name": "o"}, "plugins": [{"name": "probe", "source": "./"}]}
        self.assertEqual(manifest_problems(plugin, market), [])
        for broken in (({**plugin, "name": "Pro be"}, {**market, "plugins": [{"name": "Pro be", "source": "./"}]}),
                       ({**plugin, "version": "1.0"}, market), ({**plugin, "description": ""}, market),
                       (plugin, {**market, "owner": {}}), (plugin, {**market, "plugins": []}),
                       (plugin, {**market, "plugins": [{"name": "other", "source": "./"}]})):
            with self.subTest(broken=broken):
                self.assertEqual(len(manifest_problems(*broken)), 1)


if __name__ == "__main__":
    unittest.main()
