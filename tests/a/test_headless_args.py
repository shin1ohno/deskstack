"""Arguments for an unattended `claude -p`: real connector tools are read-only, everything else is denied."""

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
)
READS = (
    "mcp__claude_ai_Gmail__search_threads", "mcp__claude_ai_Gmail__get_thread",
    "mcp__claude_ai_Google_Calendar__list_events", "mcp__claude_ai_Google_Calendar__get_event",
    "mcp__claude_ai_Slack__slack_read_thread", "mcp__claude_ai_Slack__slack_search_public",
    "mcp__claude_ai_Linear__ListIssues", "mcp__claude_ai_Linear__RetrieveEntities",
)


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
        args = settings_gen.headless_args()
        self.assertEqual(values(args, "--permission-mode"), ["dontAsk"])
        self.assertEqual(values(args, "--permission-prompts"), ["none"])
        self.assertIn("--no-session-persistence", args)

    def test_reads_are_allowed_and_writes_are_denied_by_name(self):
        args = settings_gen.headless_args()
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
        args = settings_gen.headless_args(observed=[new_send, other_server, READS[0], "ToolSearch"])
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
                settings_gen.headless_args(observed=[name])

    def test_a_prompt_after_the_arguments_is_not_read_as_a_tool(self):
        args = settings_gen.headless_args() + ["the prompt"]
        self.assertNotIn("the prompt", values(args, "--allowedTools"))
        self.assertNotIn("the prompt", values(args, "--disallowedTools"))

    def test_a_write_tool_listed_as_read_is_refused(self):
        for tool in ("send_message", "create_draft", "download_gmail_attachment", "getaway_send", "*", "get_*"):
            with self.subTest(tool), self.assertRaises(ValueError):
                settings_gen.headless_args(connectors=connectors(read=["get_thread", tool], write=["reply"]))

    def test_a_tool_in_both_lists_is_refused(self):
        with self.assertRaises(ValueError):
            settings_gen.headless_args(connectors=connectors(read=["get_thread"], write=["get_thread"]))


class CheckHeadlessArgsTest(unittest.TestCase):
    """The check a launcher runs on the final command line, after it added its own arguments."""

    def refused(self, args):
        with self.assertRaises(ValueError):
            settings_gen.check_headless_args(args)

    def without(self, *drop):
        args = settings_gen.headless_args()
        for item in drop:
            args.remove(item)
        return args

    def test_generated_arguments_pass_with_a_prompt_and_an_own_tool(self):
        args = ["claude", "-p", *settings_gen.headless_args(), "--allowedTools", "Bash(/opt/deskstack *)", "--", "hi"]
        settings_gen.check_headless_args(args)

    def test_missing_dont_ask_is_refused(self):
        self.refused(self.without("--permission-mode", "dontAsk"))

    def test_another_mode_is_refused(self):
        self.refused([("auto" if arg == "dontAsk" else arg) for arg in settings_gen.headless_args()])
        for extra in (["--permission-mode", "auto"], ["--permission-mode=bypassPermissions"],
                      ["--dangerously-skip-permissions"]):
            with self.subTest(extra):
                self.refused(settings_gen.headless_args() + extra)

    def test_missing_prompt_or_persistence_flag_is_refused(self):
        self.refused(self.without("--permission-prompts", "none"))
        self.refused(self.without("--no-session-persistence"))

    def test_an_added_connector_tool_is_refused_unless_it_is_a_read(self):
        for flag in ("--allowedTools", "--allowed-tools"):
            for tool in (WRITES[0], "mcp__claude_ai_Gmail", "mcp__claude_ai_Gmail__*", "mcp__other__get", "*",
                         f"Read,{WRITES[0]}", f"Read {WRITES[0]}"):
                with self.subTest(flag=flag, tool=tool):
                    self.refused(settings_gen.headless_args() + [flag, tool])
                    self.refused(settings_gen.headless_args() + [f"{flag}={tool}"])
        settings_gen.check_headless_args(settings_gen.headless_args() + ["--allowedTools", READS[0]])

    def test_a_write_tool_left_out_of_the_deny_list_is_refused(self):
        args = settings_gen.headless_args()
        at = args.index("--disallowedTools") + 1
        args[at] = ",".join(tool for tool in args[at].split(",") if tool != WRITES[0])
        self.refused(args)


if __name__ == "__main__":
    unittest.main()
