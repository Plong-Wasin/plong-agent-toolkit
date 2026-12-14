"""The usage-guard waiter that wakes a session after the guard stopped it."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/usage-guard-hook/hook-scripts"
WAITER = SCRIPTS / "usage-guard-resume.sh"
GUARD = SCRIPTS / "usage-guard.sh"


class ResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config"
        self.config.mkdir()
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")},
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "CLAUDE_USAGE_GUARD_TTL": "9999",
            "CLAUDE_USAGE_GUARD_RESUME_POLL": "0.2",
            "CLAUDE_USAGE_GUARD_RESUME_GRACE": "0",
        }
        key = subprocess.run(["cksum"], input=str(self.config), capture_output=True, text=True)
        self.cache = self.root / "cache/claude-usage-guard" / key.stdout.split()[0]
        self.cache.mkdir(parents=True)

    def usage(self, percent, resets_in=3600, kind="session"):
        resets = datetime.now(timezone.utc) + timedelta(seconds=resets_in)
        limit = {"kind": kind, "percent": percent, "resets_at": resets.isoformat()}
        # Replaced atomically, as the guard does, so a poll never reads half a file.
        new = self.cache / "usage.new"
        new.write_text(json.dumps({"limits": [limit]}))
        new.replace(self.cache / "usage.json")

    def start(self, event="PreToolUse", **extra):
        data = {"hook_event_name": event, "session_id": "s1", **extra}
        proc = subprocess.Popen(
            ["bash", str(WAITER)], env=self.env, cwd=self.root, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        proc.stdin.write(json.dumps(data))
        proc.stdin.close()
        proc.stdin = None
        self.addCleanup(proc.communicate)
        self.addCleanup(proc.kill)
        return proc

    def finish(self, proc):
        _, err = proc.communicate(timeout=15)
        return proc.returncode, err

    def assert_waiting(self, proc):
        time.sleep(1.5)
        self.assertIsNone(proc.poll())

    def test_exits_quietly_when_not_blocked(self):
        self.usage(10)
        self.assertEqual(self.finish(self.start()), (0, ""))

    def test_wakes_when_usage_drops_before_the_reset_time(self):
        self.usage(99)
        proc = self.start()
        self.assert_waiting(proc)
        self.usage(5)
        code, err = self.finish(proc)
        self.assertEqual(code, 2)
        self.assertIn("Continue", err)

    def test_wakes_after_the_reset_time_when_usage_is_unreadable(self):
        self.usage(99, resets_in=4)
        proc = self.start()
        self.assert_waiting(proc)
        (self.cache / "usage.json").unlink()
        self.assertIsNone(proc.poll())
        self.assertEqual(self.finish(proc)[0], 2)

    def guard(self, prompt):
        data = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": prompt}
        out = subprocess.run(
            ["bash", str(GUARD)], env=self.env, input=json.dumps(data),
            capture_output=True, text=True, check=True,
        ).stdout
        return json.loads(out)

    def context(self, result):
        return result.get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_wake_returns_every_blocked_prompt_in_order(self):
        self.usage(99)
        self.guard("fix the login bug")
        proc = self.start("UserPromptSubmit", prompt="fix the login bug")
        self.assert_waiting(proc)
        self.guard("also\nadd a test")
        self.usage(5)
        err = self.finish(proc)[1]
        self.assertLess(err.index("fix the login bug"), err.index("also\nadd a test"))
        self.assertEqual(self.context(self.guard("next")), "")

    def test_next_prompt_that_passes_carries_the_blocked_ones_once(self):
        self.usage(99)
        self.guard("first")
        self.guard("second")
        self.usage(5)
        context = self.context(self.guard("third"))
        self.assertIn("first", context)
        self.assertIn("second", context)
        self.assertEqual(self.context(self.guard("fourth")), "")

    def test_blocked_image_is_reported_as_lost(self):
        self.usage(99)
        self.assertIn("images are not kept", self.guard("[Image #1] look")["reason"])
        self.usage(5)
        self.assertIn("were not kept", self.context(self.guard("next")))

    def test_blocked_prompts_survive_exit_but_not_clear(self):
        self.usage(99)
        self.guard("keep me")
        self.finish(self.start("SessionEnd", reason="prompt_input_exit"))
        self.usage(5)
        self.assertIn("keep me", self.context(self.guard("back")))
        self.usage(99)
        self.guard("drop me")
        self.finish(self.start("SessionEnd", reason="clear"))
        self.usage(5)
        self.assertEqual(self.context(self.guard("fresh")), "")

    def test_stands_down_when_the_session_works_again(self):
        self.usage(99)
        self.env["CLAUDE_USAGE_GUARD_RESUME_POLL"] = "4"
        waiting = self.start()
        self.assert_waiting(waiting)
        self.usage(5)
        self.finish(self.start("UserPromptSubmit", prompt="hi"))
        self.assertEqual(self.finish(waiting), (0, ""))

    def test_stands_down_when_the_session_ends(self):
        self.usage(99)
        waiting = self.start()
        self.assert_waiting(waiting)
        self.finish(self.start("SessionEnd"))
        self.assertEqual(self.finish(waiting), (0, ""))

    def test_one_waiter_per_session(self):
        self.usage(99)
        self.assert_waiting(self.start())
        self.assertEqual(self.finish(self.start()), (0, ""))

    def test_weekly_limit_needs_opting_in(self):
        self.usage(99, kind="weekly_all")
        self.assertEqual(self.finish(self.start()), (0, ""))
        self.env["CLAUDE_USAGE_GUARD_RESUME"] = "all"
        self.assert_waiting(self.start())

    def test_off(self):
        self.usage(99)
        self.env["CLAUDE_USAGE_GUARD_RESUME"] = "off"
        self.assertEqual(self.finish(self.start()), (0, ""))

    def test_raised_threshold_in_settings_wakes(self):
        self.usage(95)
        proc = self.start()
        self.assert_waiting(proc)
        # 95% is under 99 by more than the 3-point margin, so the raised threshold wakes the session.
        settings = {"env": {"CLAUDE_USAGE_GUARD_SESSION_THRESHOLD": "99"}}
        (self.config / "settings.json").write_text(json.dumps(settings))
        self.assertEqual(self.finish(proc)[0], 2)

    def preToolUse(self):
        data = {"hook_event_name": "PreToolUse", "session_id": "s2", "tool_name": "Bash"}
        out = subprocess.run(
            ["bash", str(GUARD)], env=self.env, input=json.dumps(data),
            capture_output=True, text=True, check=True,
        ).stdout
        return json.loads(out) if out.strip() else {}

    def test_does_not_wake_early_for_a_dip_inside_the_margin(self):
        # The default threshold is 93 and the margin 3: a session that wakes at 92% is blocked again by its own next turn.
        self.usage(95)
        proc = self.start()
        self.assert_waiting(proc)
        self.usage(91)
        self.assert_waiting(proc)
        self.usage(80)
        self.assertEqual(self.finish(proc)[0], 2)

    def test_margin_zero_wakes_as_soon_as_the_guard_allows(self):
        self.env["CLAUDE_USAGE_GUARD_RESUME_MARGIN"] = "0"
        self.usage(95)
        proc = self.start()
        self.assert_waiting(proc)
        self.usage(92)
        self.assertEqual(self.finish(proc)[0], 2)

    def test_early_wake_names_the_time_the_usage_and_the_reset(self):
        self.usage(99, resets_in=3600)
        proc = self.start()
        self.assert_waiting(proc)
        self.usage(80)
        err = self.finish(proc)[1]
        self.assertIn("It is now ", err)
        self.assertIn("stopped at ", err)
        self.assertIn("80%", err)
        self.assertIn("before the reset at ", err)
        self.assertIn("repeating any tool call that was denied", err)
        self.assertIn("wait for the next usage-guard wake", err)

    def test_wake_after_the_reset_says_the_limit_reset(self):
        self.usage(99, resets_in=3)
        proc = self.start()
        code, err = self.finish(proc)
        self.assertEqual(code, 2)
        self.assertIn("The limit reset at ", err)
        self.assertIn("It is now ", err)

    def test_guard_ignores_a_cached_limit_whose_reset_time_has_passed(self):
        self.usage(100, resets_in=-60)
        self.assertEqual(self.preToolUse(), {})

    def test_block_message_tells_the_model_the_time_and_that_a_wake_follows(self):
        self.usage(100, resets_in=3600)
        out = self.preToolUse()
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Now ", reason)
        self.assertIn("wake message", reason)
        self.assertIn("do not retry", reason)


if __name__ == "__main__":
    unittest.main()
