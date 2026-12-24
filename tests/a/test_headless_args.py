"""Arguments for an unattended `claude -p`: connector reads and one deskstack command, nothing else."""

import copy
import unittest

from deskstack import settings_gen

# Written out here, not read from settings/guardrails.json, so that moving one of these to `read` fails.
WRITES = (
    "mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Gmail__reply", "mcp__claude_ai_Gmail__forward",
    "mcp__claude_ai_Gmail__create_draft", "mcp__claude_ai_Gmail__trash_thread",
    "mcp__claude_ai_Gmail__download_gmail_attachment",
    "mcp__claude_ai_Google_Calendar__create_event", "mcp__claude_ai_Google_Calendar__update_event",
    "mcp__claude_ai_Google_Calendar__delete_event", "mcp__claude_ai_Google_Calendar__respond_to_event",
    "mcp__claude_ai_Slack__slack_send_message", "mcp__claude_ai_Slack__slack_schedule_message",
    "mcp__claude_ai_Slack__slack_send_message_draft", "mcp__claude_ai_Slack__slack_update_canvas",
    "mcp__claude_ai_Slack__authenticate",
    "mcp__claude_ai_Linear__CreateIssue", "mcp__claude_ai_Linear__UpdateIssue",
    "mcp__claude_ai_Linear__PostComment", "mcp__claude_ai_Linear__MergePullRequest",
    "mcp__claude_ai_Linear__PrepareFileUpload", "mcp__claude_ai_Linear__RunAutomation",
    "mcp__claude_ai_Linear__PromptCodingSession", "mcp__claude_ai_Linear__UpdateAttachment",
    "mcp__claude_ai_Google_Drive__share_file", "mcp__claude_ai_Google_Docs__update_doc",
    "mcp__claude_ai_Google_Sheets__update_values", "mcp__claude_ai_Google_Slides__update_presentation",
)
READS = (
    "mcp__claude_ai_Gmail__search_threads", "mcp__claude_ai_Gmail__get_thread",
    "mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Google_Calendar__get_event",
    "mcp__claude_ai_Slack__slack_read_thread", "mcp__claude_ai_Slack__slack_search_public",
    "mcp__claude_ai_Linear__ListIssues", "mcp__claude_ai_Linear__RetrieveEntities",
)


DESKSTACK = "/opt/deskstack/bin/deskstack"
TICK = f"Bash({DESKSTACK} l1 tick --closed)"


def generate(**kwargs):
    return settings_gen.headless_args(DESKSTACK, **kwargs)


def values(args, flag):
    """Values of `flag`, as the CLI reads them: every argument up to the next flag, split on commas."""
    start = args.index(flag) + 1
    found = []
    for arg in args[start:]:
        if arg.startswith("--"):
            break
        found += arg.split(",")
    return found


def connectors(server="claude_ai_Gmail", **lists):
    """The committed classes with the given lists of one server replaced."""
    changed = copy.deepcopy(settings_gen.guardrails()["connectors"])
    changed[server].update(lists)
    return changed


class HeadlessArgsTest(unittest.TestCase):
    def test_nobody_is_asked_and_nothing_is_kept(self):
        args = generate()
        self.assertEqual(values(args, "--permission-mode"), ["dontAsk"])
        self.assertEqual(values(args, "--permission-prompts"), ["none"])
        self.assertIn("--no-session-persistence", args)

    def test_only_two_built_in_tools_exist_and_user_settings_are_not_read(self):
        args = generate()
        self.assertEqual(values(args, "--tools"), ["Bash", "ToolSearch"])
        self.assertEqual(values(args, "--setting-sources"), ["project"])

    def test_the_only_bash_rule_is_the_closed_tick(self):
        allowed = values(generate(), "--allowedTools")
        self.assertEqual([tool for tool in allowed if not tool.startswith("mcp__")], [TICK])

    def test_a_deskstack_path_that_could_widen_the_rule_is_refused(self):
        for path in ("deskstack", "bin/deskstack", "/opt/*/deskstack", "/opt/a b/deskstack", "/opt/x) Bash(rm",
                     "/opt/../tmp/deskstack", "/opt/..", "/opt/./x", "/opt/a,b/deskstack", ""):
            with self.subTest(path), self.assertRaises(ValueError):
                settings_gen.headless_args(path)

    def test_a_deskstack_command_that_must_stay_with_the_owner_is_refused(self):
        self.assertEqual(settings_gen.bash_rules(DESKSTACK, ["l4 tick --closed"]),
                         {f"Bash({DESKSTACK} l4 tick --closed)"})
        for command in ("*", "l1 *", "l1 tick *", "l1 tick --closed > x", "", "eval run", "setup approve", "realrun plan",
                        "fake-mcp", "decide record", "decide choose", "draft approve", "draft discard", "l1 answer",
                        "l1 brief"):
            with self.subTest(command), self.assertRaises(ValueError):
                settings_gen.bash_rules(DESKSTACK, [command])

    def test_reads_are_allowed_and_writes_are_denied_by_name(self):
        args = generate()
        allowed, denied = values(args, "--allowedTools"), values(args, "--disallowedTools")
        for tool in READS:
            self.assertIn(tool, allowed)
            self.assertNotIn(tool, denied)
        for tool in WRITES:
            self.assertIn(tool, denied)
            self.assertNotIn(tool, allowed)

    def test_an_unclassified_tool_is_denied(self):
        new_send = "mcp__claude_ai_Gmail__send_later"
        other_server = "mcp__some-server__get_thing"
        args = generate(observed=[new_send, other_server, READS[0], "ToolSearch"])
        allowed, denied = values(args, "--allowedTools"), values(args, "--disallowedTools")
        for tool in (new_send, other_server):
            self.assertIn(tool, denied)
            self.assertNotIn(tool, allowed)
        self.assertIn(READS[0], allowed)
        self.assertNotIn(READS[0], denied)
        self.assertNotIn("ToolSearch", denied)

    def test_an_observed_name_cannot_add_a_rule(self):
        for name in ("mcp__x__a,mcp__claude_ai_Gmail__reply", "mcp__x__*", "mcp__x__a --allowedTools"):
            with self.subTest(name), self.assertRaises(ValueError):
                generate(observed=[name])

    def test_a_prompt_after_the_arguments_is_not_read_as_a_tool(self):
        args = generate() + ["the prompt"]
        self.assertNotIn("the prompt", values(args, "--allowedTools"))
        self.assertNotIn("the prompt", values(args, "--disallowedTools"))

    def test_a_write_tool_listed_as_read_is_refused(self):
        for tool in ("send_message", "create_draft", "download_gmail_attachment", "getaway_send", "*", "get_*"):
            with self.subTest(tool), self.assertRaises(ValueError):
                generate(connectors=connectors(read=["get_thread", tool], write=["reply"]))

    def test_a_tool_in_both_lists_is_refused(self):
        with self.assertRaises(ValueError):
            generate(connectors=connectors(read=["get_thread"], write=["get_thread"]))


class CheckHeadlessArgsTest(unittest.TestCase):
    """The check a launcher runs on its final arguments, everything after the program name."""

    def check(self, args, **kwargs):
        settings_gen.check_headless_args(args, DESKSTACK, **kwargs)

    def refused(self, args, **kwargs):
        with self.assertRaises(ValueError):
            self.check(args, **kwargs)

    def without(self, flag):
        """The generated arguments without `flag` and its values."""
        args = generate()
        start = args.index(flag)
        end = start + 1
        while end < len(args) and not args[end].startswith("--"):
            end += 1
        return args[:start] + args[end:]

    def changed(self, flag, value):
        args = generate()
        args[args.index(flag) + 1] = value
        return args

    def test_a_launcher_command_line_passes(self):
        own = ["-p", "--model", "some-model", "--output-format", "stream-json", "--verbose", "--max-budget-usd", "1"]
        self.check(own + generate() + ["the prompt"])
        self.check(own + generate() + ["--", "the prompt"])

    def test_every_generated_flag_is_required_once(self):
        for flag in ("--permission-mode", "--permission-prompts", "--no-session-persistence", "--tools",
                     "--setting-sources", "--allowedTools", "--disallowedTools"):
            with self.subTest(flag):
                self.refused(self.without(flag))
                again = generate()[generate().index(flag):][:1 if flag == "--no-session-persistence" else 2]
                self.refused(generate() + again)

    def test_another_mode_is_refused(self):
        self.refused(self.changed("--permission-mode", "auto"))
        for extra in (["--permission-mode", "auto"], ["--permission-mode=bypassPermissions"],
                      ["--dangerously-skip-permissions"], ["--allow-dangerously-skip-permissions"]):
            with self.subTest(extra):
                self.refused(generate() + extra)

    def test_another_set_of_built_in_tools_is_refused(self):
        self.check(self.changed("--tools", "ToolSearch,Bash"))
        for value in ("Bash", "Bash,ToolSearch,SendMessage", "Bash,ToolSearch,Agent", "default", "", "Bash(ls),ToolSearch"):
            with self.subTest(value):
                self.refused(self.changed("--tools", value))

    def test_other_setting_sources_are_refused(self):
        for value in ("user", "project,user", "project,local", ""):
            with self.subTest(value):
                self.refused(self.changed("--setting-sources", value))

    def test_a_flag_that_can_bring_in_rules_tools_or_folders_needs_an_expected_value(self):
        for flag in ("--settings", "--mcp-config", "--plugin-url", "--plugin-dir", "--agents", "--add-dir",
                     "--permission-prompt-tool"):
            with self.subTest(flag):
                self.refused([flag, "/run/x"] + generate())
                self.refused([f"{flag}=/run/x"] + generate())
                self.check([flag, "/run/x"] + generate(), expected={flag: "/run/x"})
                self.check([f"{flag}=/run/x"] + generate(), expected={flag: "/run/x"})
                self.refused([flag, "/run/y"] + generate(), expected={flag: "/run/x"})
                self.refused([flag, "/run/x", "/run/y"] + generate(), expected={flag: "/run/x"})
                self.refused([flag, "/run/x", flag, "/run/x"] + generate(), expected={flag: "/run/x"})
                self.refused(generate(), expected={flag: "/run/x"})

    def test_an_unknown_or_short_flag_is_refused(self):
        for extra in (["--continue"], ["-c"], ["-r", "x"], ["--some-new-flag"], ["-pc"]):
            with self.subTest(extra):
                self.refused(extra + generate())

    def test_a_launcher_flag_that_would_take_the_next_flag_as_its_value_is_refused(self):
        self.refused(["-p", "--model"] + generate())  # the CLI would read --permission-mode as the model name
        self.refused(["-p", "--verbose=x"] + generate())

    def test_expected_cannot_loosen_a_required_flag(self):
        self.refused(self.changed("--permission-mode", "auto"), expected={"--permission-mode": "auto"})
        self.refused(generate() + ["--dangerously-skip-permissions"], expected={"--dangerously-skip-permissions": None})

    def test_an_allowed_tool_outside_the_generated_rules_is_refused(self):
        allowed = generate()[generate().index("--allowedTools") + 1]
        self.check(self.changed("--allowedTools", f"{READS[0]} {TICK}"))
        for tool in (WRITES[0], "mcp__claude_ai_Gmail", "mcp__claude_ai_Gmail__*", "mcp__other__get", "*", "Read",
                     "WebFetch", "Bash", "Bash(*)", f"Bash({DESKSTACK} *)", f"Bash({DESKSTACK}:*)",
                     f"Bash({DESKSTACK} l1 tick *)", f"Bash({DESKSTACK} eval run)", "Bash(/tmp/deskstack l1 tick --closed)",
                     f"{READS[0]}(x)", "Bash(", ")"):
            with self.subTest(tool):
                self.refused(self.changed("--allowedTools", f"{allowed},{tool}"))
                self.refused(self.changed("--allowedTools", f"{allowed} {tool}"))
                self.refused(generate() + ["--allowed-tools", tool])

    def test_a_write_tool_is_denied_only_by_its_exact_name(self):
        denied = generate()[generate().index("--disallowedTools") + 1]
        self.assertIn(WRITES[0], denied.split(","))
        for other in ("", f"{WRITES[0]}(x)", f"{WRITES[0]}_all", WRITES[0].lower() + "X", f"Bash({WRITES[0]})"):
            with self.subTest(other):
                self.refused(self.changed("--disallowedTools", ",".join(
                    other if tool == WRITES[0] else tool for tool in denied.split(","))))

    def test_only_one_prompt_and_nothing_flag_like_after_the_separator(self):
        for tail in (["--", "--permission-mode", "auto"], ["--", "-p"], ["--", "--help"], ["--", "one", "two"],
                     ["one", "two"], ["one", "--", "two"]):
            with self.subTest(tail):
                self.refused(generate() + tail)


if __name__ == "__main__":
    unittest.main()
