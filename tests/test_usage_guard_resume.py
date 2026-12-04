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

    def test_wakes_after_the_reset_time_only_when_usage_is_unreadable(self):
        self.usage(99, resets_in=4)
        proc = self.start()
        self.assert_waiting(proc)
        (self.cache / "usage.json").unlink()
        self.assertIsNone(proc.poll())
        self.assertEqual(self.finish(proc)[0], 2)

    def test_returns_the_blocked_prompt(self):
        self.usage(99)
        proc = self.start("UserPromptSubmit", prompt="fix the login bug")
        self.assert_waiting(proc)
        self.usage(5)
        self.assertIn("fix the login bug", self.finish(proc)[1])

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
        settings = {"env": {"CLAUDE_USAGE_GUARD_SESSION_THRESHOLD": "98"}}
        (self.config / "settings.json").write_text(json.dumps(settings))
        self.assertEqual(self.finish(proc)[0], 2)


if __name__ == "__main__":
    unittest.main()
