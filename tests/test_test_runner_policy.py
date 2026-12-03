"""Black-box tests for the test-runner-policy hook: real hook JSON on stdin, exit code and output checked."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/test-runner-policy"
HOOK = PLUGIN / "hook-scripts/test-runner-policy.sh"
RUNNER = PLUGIN / "hook-scripts/test-runner-policy-run.sh"
LARAVEL_LOCK = "php-artisan-test"
LARAVEL_FLAGS = "--parallel --processes=8"


def wrapped(command, lock=LARAVEL_LOCK, mode="exclusive", runner=RUNNER):
    return shlex.join(["bash", str(runner), "--lock", lock, "--mode", mode, "--", command])


class PolicyCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="trp-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.locks = self.tmp / "locks"
        self.locks.mkdir()
        self.skip_log = self.home / ".local/state/test-runner-policy/skips.log"

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in {"CLAUDE_TEST_LOCK", "TMPDIR"}}
        env.update(HOME=str(self.home), TEST_RUNNER_POLICY_LOCK_DIR=str(self.locks))
        env.update(extra)
        return env

    def repo_config(self, value, raw=False):
        (self.repo / ".test-runner-policy.json").write_text(value if raw else json.dumps(value))

    def home_config(self, value):
        path = self.home / ".config/test-runner-policy.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def run_hook(self, command, cwd=None, stdin=None, **env):
        payload = stdin if stdin is not None else json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(cwd or self.repo),
            "tool_input": {"command": command},
        })
        return subprocess.run(["bash", str(HOOK)], input=payload, text=True, capture_output=True,
                              cwd=str(cwd or self.repo), env=self.env(**env), timeout=20)

    def reason(self, result):
        """Deny reason, or None when the call is allowed."""
        if result.returncode == 2:
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        if not result.stdout.strip():
            return None
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        if output["permissionDecision"] == "deny":
            return output["permissionDecisionReason"]
        return None

    def assertAllowed(self, command, **kw):
        result = self.run_hook(command, **kw)
        self.assertIsNone(self.reason(result), (command, result.stdout, result.stderr))
        return result

    def assertBlocked(self, command, **kw):
        result = self.run_hook(command, **kw)
        reason = self.reason(result)
        self.assertIsNotNone(reason, (command, result.stdout, result.stderr))
        return reason


class Laravel(PolicyCase):
    def test_plain_artisan_test_is_blocked_with_exact_corrected_command(self):
        reason = self.assertBlocked("php artisan test")
        self.assertIn(wrapped(f"php artisan test {LARAVEL_FLAGS}"), reason)

    def test_filter_arguments_are_kept_after_the_added_flags(self):
        reason = self.assertBlocked("php artisan test --filter=Foo")
        self.assertIn(wrapped(f"php artisan test {LARAVEL_FLAGS} --filter=Foo"), reason)

    def test_unlocked_commands_are_blocked(self):
        for command in [
            "php artisan test", "./vendor/bin/phpunit", "vendor/bin/paratest",
            "vendor/bin/pest", "php ./vendor/bin/phpunit", "php artisan test --parallel",
            "php artisan test --parallel --processes=8",
            "docker compose exec -T php artisan test --parallel",
            "docker compose -p test -f compose.yml exec -T app php artisan test",
            "docker exec -w /app -e APP_ENV=testing container php artisan test",
            "docker run --rm --entrypoint php -v /repo:/app image artisan test",
            "docker compose exec app sh -lc 'php artisan test'",
            "docker-compose -f compose.yml exec app php artisan test",
            "docker exec app flock /tmp/php-artisan-test.lock php artisan test",
            f"docker exec app bash {RUNNER} --lock {LARAVEL_LOCK} -- 'php artisan test'",
            ["bash", "-lc", "docker compose exec app php artisan test"],
            "bash <<'EOF'\nphp artisan test\nEOF",
            "sudo -u www php artisan test", "env APP_ENV=testing php artisan test",
            "cd app && php artisan test",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(command)

    def test_docker_form_gets_the_runner_around_the_whole_docker_command(self):
        reason = self.assertBlocked("docker compose exec -T app php artisan test")
        self.assertIn(wrapped(f"docker compose exec -T app php artisan test {LARAVEL_FLAGS}"), reason)

    def test_nested_shell_form_is_corrected_inside_the_quotes(self):
        reason = self.assertBlocked("docker compose exec app sh -lc 'php artisan test'")
        self.assertIn(wrapped(f"docker compose exec app sh -lc 'php artisan test {LARAVEL_FLAGS}'"), reason)

    def test_runner_without_flags_is_still_blocked_for_the_flags(self):
        command = wrapped("php artisan test")
        reason = self.assertBlocked(command)
        self.assertIn(LARAVEL_FLAGS, reason)
        self.assertNotIn("must hold", reason)  # lock is held, only the flags are missing

    def test_wrapped_and_flocked_commands_with_flags_are_allowed(self):
        lock = self.locks / f"{LARAVEL_LOCK}.lock"
        for command in [
            wrapped(f"docker compose exec -T app php artisan test {LARAVEL_FLAGS}"),
            f"bash {RUNNER} --lock {LARAVEL_LOCK} --mode exclusive -- 'vendor/bin/phpunit'",
            f"{RUNNER} --lock {LARAVEL_LOCK} -- 'vendor/bin/phpunit'",
            f"flock {lock} docker compose exec -T app php artisan test {LARAVEL_FLAGS}",
            f"flock {lock} bash -lc 'php artisan test {LARAVEL_FLAGS}'",
            f"flock {lock} vendor/bin/phpunit",
            # The previous laravel-test-lock runner keeps working during migration.
            f"bash /x/laravel-test-lock-run.sh 'php artisan test {LARAVEL_FLAGS}'",
            wrapped("php artisan test --parallel --processes 8"),
        ]:
            with self.subTest(command=command):
                self.assertAllowed(command)

    def test_default_lock_file_is_the_old_tmp_path_so_old_flock_commands_share_it(self):
        env = {k: v for k, v in os.environ.items() if k not in {"TEST_RUNNER_POLICY_LOCK_DIR", "CLAUDE_TEST_LOCK", "TMPDIR"}}
        env["HOME"] = str(self.home)
        command = f"flock /tmp/php-artisan-test.lock php artisan test {LARAVEL_FLAGS}"
        payload = json.dumps({"cwd": str(self.repo), "tool_input": {"command": command}})
        result = subprocess.run(["bash", str(HOOK)], input=payload, text=True, capture_output=True, cwd=self.repo, env=env)
        self.assertIsNone(self.reason(result))
        denied = subprocess.run(["bash", str(HOOK)], input=json.dumps({"cwd": str(self.repo), "tool_input": {"command": "php artisan test"}}),
                                text=True, capture_output=True, cwd=self.repo, env=env)
        self.assertIn("php-artisan-test", self.reason(denied))

    def test_flock_that_does_not_own_the_lock_does_not_count(self):
        lock = self.locks / f"{LARAVEL_LOCK}.lock"
        for command in [
            f"echo {RUNNER}; php artisan test {LARAVEL_FLAGS}",
            f"echo '{RUNNER}' && docker compose exec app php artisan test {LARAVEL_FLAGS}",
            f"bash {RUNNER} --lock {LARAVEL_LOCK} -- 'php artisan test {LARAVEL_FLAGS}'; vendor/bin/phpunit",
            f"echo flock {lock}; php artisan test {LARAVEL_FLAGS}",
            f"flock /tmp/wrong.lock php artisan test {LARAVEL_FLAGS}",
            f"flock -s {lock} php artisan test {LARAVEL_FLAGS}",
            "echo php artisan test; docker compose exec app vendor/bin/pest",
            f"bash {RUNNER} --lock some-other-lock -- 'vendor/bin/phpunit'",
        ]:
            with self.subTest(command=command):
                self.assertBlocked(command)

    def test_block_message_repeats_a_short_command_but_not_a_long_one(self):
        self.assertIn("vendor/bin/phpunit", self.assertBlocked("vendor/bin/phpunit"))
        filler = "x" * 5000
        reason = self.assertBlocked(f"cat > f <<'E'\n{filler}\nE\nvendor/bin/phpunit")
        self.assertNotIn(filler, reason)
        self.assertLess(len(reason), 900)
        self.assertIn("<the test command only>", reason)

    def test_codex_argv_array_is_supported(self):
        reason = self.assertBlocked(["bash", "-lc", "docker compose exec app php artisan test"])
        self.assertIn(LARAVEL_FLAGS, reason)
        self.assertAllowed(["bash", "-lc", "git status"])


class FalsePositives(PolicyCase):
    def test_test_words_outside_command_position_never_match(self):
        for command in [
            'git commit -m "add test"', "grep -r test src/", "cat tests/a.php",
            "echo 'php artisan test'", "echo go test", "ls tests/", "git status",
            "cat <<'EOF'\nphp artisan test\nEOF",
            "git commit -m \"$(cat <<'EOF'\nphp artisan test\nEOF\n)\"",
            "docker compose exec app echo 'php artisan test'",
            "git log --grep='pytest'", "npm install jest", "cargo build --tests",
            "grep -rn 'vendor/bin/phpunit' .", "rg phpunit",
        ]:
            with self.subTest(command=command):
                result = self.assertAllowed(command)
                self.assertEqual(result.stdout.strip(), "")

    def test_other_frameworks_are_detected_but_enforce_nothing_by_default(self):
        for command in ["pytest -x", "npx vitest run", "jest --ci", "go test ./...", "cargo test",
                        "npm run test:unit", "pnpm run test", "yarn run test", "bun run test", "bun test",
                        "playwright test"]:
            with self.subTest(command=command):
                self.assertAllowed(command)


class RequireForbid(PolicyCase):
    def sample(self):
        self.repo_config([{"match": ["bun e2e/run-all.ts"], "mode": "off", "forbid": ["--workers=1"]}])

    def test_forbidden_flag_is_blocked_and_removed_in_the_corrected_command(self):
        self.sample()
        reason = self.assertBlocked("bun e2e/run-all.ts --workers=1 smoke")
        self.assertIn("--workers=1", reason)
        self.assertIn("bun e2e/run-all.ts smoke", reason)

    def test_forbidden_flag_with_separate_value_is_found(self):
        self.sample()
        self.assertBlocked("bun e2e/run-all.ts --workers 1")
        self.assertAllowed("bun e2e/run-all.ts --workers 4")
        self.assertAllowed("bun e2e/run-all.ts --workers=2")

    def test_forbidden_flag_inside_cd_chain_uses_the_cd_target_config(self):
        self.sample()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        self.assertAllowed("bun e2e/run-all.ts --workers=1", cwd=elsewhere)
        self.assertBlocked(f"cd {self.repo} && bun e2e/run-all.ts --workers=1", cwd=elsewhere)

    def test_missing_required_flag_is_appended(self):
        self.repo_config([{"match": ["npm run test*"], "require": ["--ci"]}])
        reason = self.assertBlocked("npm run test:unit")
        self.assertIn("npm run test:unit --ci", reason)
        self.assertAllowed("npm run test:unit --ci")
        self.assertAllowed("npm run lint")

    def test_required_flag_may_carry_a_value_after_equals_or_space(self):
        self.repo_config([{"match": ["pytest"], "require": ["-n=4"]}])
        self.assertBlocked("pytest")
        self.assertAllowed("pytest -n 4")
        self.assertAllowed("pytest -n=4")

    def test_flag_without_value_in_rule_accepts_a_value_form(self):
        self.assertAllowed(wrapped("php artisan test --parallel --processes=8"))
        self.assertBlocked(wrapped("php artisan test --parallel --processes=2"))
        self.assertAllowed(wrapped("php artisan test --parallel=1 --processes=8"))

    def test_flags_in_other_segments_do_not_satisfy_the_rule(self):
        self.repo_config([{"match": ["pytest"], "require": ["--strict"]}])
        self.assertBlocked("echo --strict; pytest")
        self.assertBlocked("pytest # --strict")

    def test_wrapper_forms_are_seen_through(self):
        self.repo_config([{"match": ["vitest"], "require": ["--run"]}])
        for command in ["npx vitest", "pnpm exec vitest", "bunx vitest", "./node_modules/.bin/vitest",
                        "env CI=1 vitest", "bash -c 'vitest'", "yarn vitest"]:
            with self.subTest(command=command):
                self.assertBlocked(command)
        self.assertAllowed("npx vitest --run")

    def test_python_module_and_launcher_forms(self):
        self.repo_config([{"match": ["pytest"], "require": ["-q"]}])
        for command in ["python -m pytest", "python3 -m pytest tests/", "uv run pytest", "poetry run pytest"]:
            with self.subTest(command=command):
                self.assertBlocked(command)


class Modes(PolicyCase):
    def test_shared_mode_requires_the_runner_with_the_same_slots(self):
        self.repo_config([{"match": ["pnpm test"], "lock": "web", "mode": "shared:2"}])
        reason = self.assertBlocked("pnpm test")
        self.assertIn(wrapped("pnpm test", "web", "shared:2"), reason)
        self.assertAllowed(wrapped("pnpm test", "web", "shared:2"))
        # An exclusive flock is not a shared slot.
        self.assertBlocked(f"flock {self.locks / 'web.lock'} pnpm test")

    def test_off_mode_needs_no_queue(self):
        self.repo_config([{"match": ["pnpm test"], "lock": "web", "mode": "off"}])
        self.assertAllowed("pnpm test")

    def test_exclusive_rule_accepts_a_flock_on_its_lock_file(self):
        self.repo_config([{"match": ["pnpm test"], "lock": "web", "mode": "exclusive"}])
        self.assertBlocked("pnpm test")
        self.assertAllowed(f"flock {self.locks / 'web.lock'} pnpm test")

    def test_locks_with_different_names_are_independent_queues(self):
        self.repo_config([{"match": ["pnpm test"], "lock": "web", "mode": "exclusive"}])
        self.assertBlocked(wrapped("pnpm test", "other"))

    def test_same_lock_name_with_different_modes_takes_the_stricter_one_and_warns_once(self):
        self.repo_config([
            {"match": ["pnpm test"], "lock": "q", "mode": "shared:3"},
            {"match": ["pytest"], "lock": "q", "mode": "exclusive"},
            {"match": ["jest"], "lock": "q", "mode": "shared:2"},
        ])
        result = self.run_hook("pnpm test")
        reason = self.reason(result)
        self.assertIn(wrapped("pnpm test", "q", "exclusive"), reason)
        self.assertEqual(result.stderr.lower().count("warning"), 1, result.stderr)
        self.assertIn("q", result.stderr)

    def test_smaller_shared_count_beats_larger_and_beats_off(self):
        self.repo_config([
            {"match": ["pnpm test"], "lock": "q", "mode": "shared:3"},
            {"match": ["jest"], "lock": "q", "mode": "shared:2"},
            {"match": ["pytest"], "lock": "q", "mode": "off"},
        ])
        self.assertIn(wrapped("pnpm test", "q", "shared:2"), self.assertBlocked("pnpm test"))
        self.assertIn(wrapped("pytest", "q", "shared:2"), self.assertBlocked("pytest"))

    def test_same_mode_for_one_lock_name_does_not_warn(self):
        self.repo_config([
            {"match": ["pnpm test"], "lock": "q", "mode": "shared:2"},
            {"match": ["jest"], "lock": "q", "mode": "shared:2"},
        ])
        self.assertEqual(self.run_hook("pnpm test").stderr, "")


class SkipEscapeHatch(PolicyCase):
    def setUp(self):
        super().setUp()
        self.repo_config([
            {"match": ["bun e2e/run-all.ts"], "mode": "off", "forbid": ["--workers=1"]},
            {"match": ["pytest", "vitest", "jest", "go test", "cargo test", "phpunit"], "mode": "off", "require": ["--strict-policy"]},
        ])

    def test_skip_with_reason_is_allowed_and_logged(self):
        result = self.assertAllowed('TEST_RUNNER_POLICY_SKIP="debugging flaky worker" bun e2e/run-all.ts --workers=1')
        self.assertEqual(result.stdout.strip(), "")
        line = self.skip_log.read_text().strip()
        self.assertIn("debugging flaky worker", line)
        self.assertIn(str(self.repo), line)
        self.assertRegex(line, r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")
        self.assertEqual(len(self.skip_log.read_text().splitlines()), 1)

    def test_skip_is_appended_not_overwritten(self):
        for reason in ("first", "second"):
            self.assertAllowed(f'TEST_RUNNER_POLICY_SKIP="{reason}" bun e2e/run-all.ts --workers=1')
        text = self.skip_log.read_text()
        self.assertEqual(len(text.splitlines()), 2)
        self.assertLess(text.index("first"), text.index("second"))

    def test_skip_for_a_command_that_needs_no_skip_logs_nothing(self):
        self.assertAllowed('TEST_RUNNER_POLICY_SKIP="why" bun e2e/run-all.ts')
        self.assertFalse(self.skip_log.exists())

    def test_skip_is_refused_for_a_real_runner_binary(self):
        for command in [
            "php artisan test", "vendor/bin/phpunit", "vendor/bin/paratest", "vendor/bin/pest",
            "pytest", "python -m pytest", "npx vitest", "jest", "go test ./...", "cargo test",
            "docker compose exec app php artisan test",
        ]:
            with self.subTest(command=command):
                reason = self.assertBlocked(f'TEST_RUNNER_POLICY_SKIP="because" {command}')
                self.assertIn("TEST_RUNNER_POLICY_SKIP", reason)
                self.assertIn("refused", reason)
        self.assertFalse(self.skip_log.exists())

    def test_skip_without_a_reason_is_not_honoured(self):
        for prefix in ['TEST_RUNNER_POLICY_SKIP=""', "TEST_RUNNER_POLICY_SKIP=", 'TEST_RUNNER_POLICY_SKIP="  "']:
            with self.subTest(prefix=prefix):
                self.assertBlocked(f"{prefix} bun e2e/run-all.ts --workers=1")
        self.assertFalse(self.skip_log.exists())

    def test_skip_covers_only_its_own_command_segment(self):
        self.assertBlocked('TEST_RUNNER_POLICY_SKIP="x" true; bun e2e/run-all.ts --workers=1')
        self.assertBlocked('echo TEST_RUNNER_POLICY_SKIP="x"; bun e2e/run-all.ts --workers=1')
        self.assertBlocked('TEST_RUNNER_POLICY_SKIP="x" bun e2e/run-all.ts --workers=1; bun e2e/run-all.ts --workers=1')

    def test_skip_through_env_is_honoured(self):
        self.assertAllowed('env TEST_RUNNER_POLICY_SKIP="why" bun e2e/run-all.ts --workers=1')

    def test_unwritable_skip_log_still_allows_with_a_warning(self):
        self.home.chmod(0o500)
        self.addCleanup(self.home.chmod, 0o700)
        if os.access(self.home, os.W_OK):
            self.skipTest("running as a user that ignores permissions")
        result = self.assertAllowed('TEST_RUNNER_POLICY_SKIP="why" bun e2e/run-all.ts --workers=1')
        self.assertIn("warning", result.stderr.lower())


class ConfigLoading(PolicyCase):
    def test_no_config_uses_builtin_defaults(self):
        self.assertBlocked("php artisan test")
        self.assertAllowed("pytest")

    def test_home_config_is_used_when_the_repo_has_none(self):
        self.home_config([{"match": ["pytest"], "require": ["--from-home"]}])
        self.assertIn("--from-home", self.assertBlocked("pytest"))

    def test_repo_config_wins_over_home_config_entirely(self):
        self.home_config([{"match": ["pytest"], "require": ["--from-home"]}])
        self.repo_config([{"match": ["pytest"], "require": ["--from-repo"]}])
        reason = self.assertBlocked("pytest")
        self.assertIn("--from-repo", reason)
        self.assertNotIn("--from-home", reason)
        self.home_config([{"match": ["jest"], "require": ["--from-home"]}])
        self.assertAllowed("jest")  # home file is ignored once the repo has one

    def test_repo_config_is_found_from_a_subdirectory(self):
        self.repo_config([{"match": ["pytest"], "require": ["--x"]}])
        sub = self.repo / "a/b"
        sub.mkdir(parents=True)
        self.assertBlocked("pytest", cwd=sub)

    def test_repo_rules_extend_and_override_the_builtin_ones(self):
        self.repo_config([{"match": ["artisan test"], "mode": "off", "require": []}, {"match": ["pytest"], "require": ["-q"]}])
        self.assertAllowed("php artisan test")
        self.assertBlocked("vendor/bin/phpunit")  # built-in rule still applies
        self.assertBlocked("pytest")

    def test_builtin_rules_can_be_turned_off(self):
        self.repo_config({"builtin": False, "rules": [{"match": ["pytest"], "require": ["-q"]}]})
        self.assertAllowed("php artisan test")
        self.assertBlocked("pytest")

    def test_malformed_json_fails_open_with_a_warning(self):
        self.repo_config("{not json", raw=True)
        result = self.run_hook("php artisan test")
        self.assertIsNone(self.reason(result))
        self.assertIn("warning", result.stderr.lower())
        self.assertIn(".test-runner-policy.json", result.stderr)

    def test_wrong_top_level_type_fails_open_with_a_warning(self):
        for value in ['"text"', "42", "null", '{"rules": "no"}']:
            with self.subTest(value=value):
                self.repo_config(value, raw=True)
                result = self.run_hook("php artisan test")
                self.assertIsNone(self.reason(result))
                self.assertIn("warning", result.stderr.lower())

    def test_empty_config_file_fails_open_with_a_warning(self):
        self.repo_config("", raw=True)
        result = self.run_hook("php artisan test")
        self.assertIsNone(self.reason(result))
        self.assertIn("warning", result.stderr.lower())

    def test_bad_rule_is_skipped_with_a_warning_and_the_rest_still_apply(self):
        self.repo_config([
            {"match": ["pytest"], "mode": "bogus"},
            {"match": []},
            {"nomatch": 1},
            "text",
            {"match": ["jest"], "mode": "shared:0"},
            {"match": ["vitest"], "require": "--run"},
            {"match": ["cargo test"], "require": ["-q"]},
        ])
        result = self.run_hook("cargo test")
        self.assertIn("-q", self.reason(result))
        self.assertEqual(result.stderr.lower().count("warning"), 6, result.stderr)
        for command in ["pytest", "jest", "vitest"]:
            self.assertAllowed(command)

    def test_unreadable_config_fails_open(self):
        path = self.repo / ".test-runner-policy.json"
        path.mkdir()  # a directory where a file is expected
        result = self.run_hook("php artisan test")
        self.assertIsNone(self.reason(result))
        self.assertIn("warning", result.stderr.lower())


class HookInput(PolicyCase):
    def test_garbage_input_never_blocks_the_session(self):
        for payload in ["", "not json", "[]", "null", "{}", '{"tool_input": null}', '{"tool_input": {"command": 5}}',
                        '{"tool_input": {"command": ["a", 5]}}', '{"tool_input": {}}']:
            with self.subTest(payload=payload):
                result = self.run_hook(None, stdin=payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "")

    def test_unterminated_quote_does_not_crash(self):
        self.assertAllowed("echo 'unterminated")
        self.assertAllowed('git commit -m "add test')

    def test_absurd_nesting_is_denied_not_crashed(self):
        reason = self.assertBlocked("env " * 60 + "php artisan test")
        self.assertIn("nesting", reason)


class Runner(PolicyCase):
    def run_runner(self, *args, **env):
        return subprocess.run(["bash", str(RUNNER), *args], capture_output=True, text=True, env=self.env(**env), timeout=30)

    def worker(self, log, sleep="0.3"):
        script = self.tmp / "worker.py"
        script.write_text(
            "import pathlib, sys, time\n"
            "p = pathlib.Path(sys.argv[1]); tag = sys.argv[2]\n"
            "open(p, 'a').write(f'enter {tag} {time.time()}\\n')\n"
            f"time.sleep({sleep})\n"
            "open(p, 'a').write(f'exit {tag} {time.time()}\\n')\n"
        )
        return lambda tag: shlex.join(["python3", str(script), str(log), tag])

    def events(self, log):
        return [(e.split()[0], e.split()[1], float(e.split()[2])) for e in log.read_text().splitlines()]

    def test_exclusive_runs_commands_one_after_another_and_prints_the_holder(self):
        log = self.tmp / "events"
        work = self.worker(log)
        procs = [subprocess.Popen(["bash", str(RUNNER), "--lock", "t", "--mode", "exclusive", "--", work(tag)],
                                  env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for tag in "ab"]
        err = [p.communicate(timeout=20)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0])
        kinds = [kind for kind, _, _ in self.events(log)]
        self.assertEqual(kinds, ["enter", "exit", "enter", "exit"])
        waiting = [e for e in err if "Waiting" in e]
        self.assertEqual(len(waiting), 1, err)
        self.assertIn("pid=", waiting[0])  # who holds it
        self.assertIn("cwd=", waiting[0])

    def test_exclusive_shares_the_queue_with_a_plain_flock_on_the_lock_file(self):
        log = self.tmp / "events"
        work = self.worker(log)
        lock = self.locks / "t.lock"
        procs = [
            subprocess.Popen(["bash", str(RUNNER), "--lock", "t", "--", work("a")], env=self.env(), stderr=subprocess.PIPE),
            subprocess.Popen(["flock", str(lock), "bash", "-c", work("b")], env=self.env(), stderr=subprocess.PIPE),
        ]
        for p in procs:
            p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0)
        self.assertEqual([k for k, _, _ in self.events(log)], ["enter", "exit", "enter", "exit"])

    def test_different_lock_names_do_not_wait_on_each_other(self):
        log = self.tmp / "events"
        work = self.worker(log, sleep="0.6")
        procs = [subprocess.Popen(["bash", str(RUNNER), "--lock", name, "--", work(name)], env=self.env(),
                                  stderr=subprocess.PIPE) for name in ("one", "two")]
        for p in procs:
            p.communicate(timeout=20)
        self.assertEqual([k for k, _, _ in self.events(log)][:2], ["enter", "enter"])

    def test_exit_status_is_preserved(self):
        self.assertEqual(self.run_runner("--lock", "t", "--", "exit 7").returncode, 7)
        self.assertEqual(self.run_runner("--lock", "t", "--mode", "shared:2", "--", "exit 5").returncode, 5)
        self.assertEqual(self.run_runner("--lock", "t", "--mode", "off", "--", "exit 3").returncode, 3)

    def test_unusable_lock_location_refuses_to_run_the_command(self):
        marker = self.tmp / "should-not-run"
        result = self.run_runner("--lock", "t", "--", f"touch {marker}", TEST_RUNNER_POLICY_LOCK_DIR=str(self.tmp / "missing"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())

    def test_bad_usage_exits_2(self):
        for args in [[], ["--lock", "t"], ["--mode", "exclusive", "--", "true"], ["--lock", "t", "--mode", "shared:x", "--", "true"],
                     ["--lock", "t", "--mode", "bogus", "--", "true"], ["--lock", "bad/name", "--", "true"]]:
            with self.subTest(args=args):
                self.assertEqual(self.run_runner(*args).returncode, 2)

    def test_off_mode_runs_in_parallel_without_a_lock_file(self):
        log = self.tmp / "events"
        work = self.worker(log, sleep="0.6")
        procs = [subprocess.Popen(["bash", str(RUNNER), "--lock", "t", "--mode", "off", "--", work(tag)], env=self.env(),
                                  stderr=subprocess.PIPE) for tag in "ab"]
        for p in procs:
            p.communicate(timeout=20)
        self.assertEqual([k for k, _, _ in self.events(log)][:2], ["enter", "enter"])
        self.assertEqual(list(self.locks.iterdir()), [])

    def test_shared_mode_allows_n_at_once_and_queues_the_rest(self):
        log = self.tmp / "events"
        work = self.worker(log, sleep="0.8")
        procs = []
        for tag in "abc":
            procs.append(subprocess.Popen(["bash", str(RUNNER), "--lock", "t", "--mode", "shared:2", "--", work(tag)],
                                          env=self.env(), stderr=subprocess.PIPE, text=True))
            time.sleep(0.15)
        err = [p.communicate(timeout=30)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0, 0])
        events = self.events(log)
        self.assertEqual([k for k, _, _ in events][:2], ["enter", "enter"])  # two slots taken at once
        third = next(t for k, tag, t in events if k == "enter" and tag == "c")
        first_exit = min(t for k, _, t in events if k == "exit")
        self.assertGreaterEqual(third, first_exit)  # the third waited for a free slot
        self.assertIn("Waiting", err[2])
        self.assertEqual(err[0], "")

    def test_old_single_argument_usage_still_uses_the_php_artisan_test_lock(self):
        log = self.tmp / "events"
        work = self.worker(log)
        lock = self.locks / "php-artisan-test.lock"
        procs = [subprocess.Popen(["bash", str(RUNNER), work("a")], env=self.env(), stderr=subprocess.PIPE),
                 subprocess.Popen(["flock", str(lock), "bash", "-c", work("b")], env=self.env(), stderr=subprocess.PIPE)]
        for p in procs:
            p.communicate(timeout=20)
        self.assertEqual([k for k, _, _ in self.events(log)], ["enter", "exit", "enter", "exit"])

    def test_claude_test_lock_env_still_points_the_laravel_lock_at_a_custom_file(self):
        custom = self.tmp / "custom.lock"
        log = self.tmp / "events"
        work = self.worker(log)
        procs = [subprocess.Popen(["bash", str(RUNNER), "--lock", LARAVEL_LOCK, "--", work("a")],
                                  env=self.env(CLAUDE_TEST_LOCK=str(custom)), stderr=subprocess.PIPE),
                 subprocess.Popen(["flock", str(custom), "bash", "-c", work("b")], stderr=subprocess.PIPE)]
        for p in procs:
            p.communicate(timeout=20)
        self.assertEqual([k for k, _, _ in self.events(log)], ["enter", "exit", "enter", "exit"])


class Packaging(unittest.TestCase):
    def test_manifests_exist_for_both_clients_and_registry_lists_the_plugin(self):
        registry = json.loads((ROOT / "plugin-sources.json").read_text())
        entry = next(p for p in registry["plugins"] if p["name"] == "test-runner-policy")
        self.assertEqual(sorted(entry["clients"]), ["claude", "codex"])
        for client in ("claude", "codex"):
            manifest = json.loads((PLUGIN / f".{client}-plugin/plugin.json").read_text())
            hooks = manifest["hooks"]["hooks"] if client == "codex" else manifest["hooks"]
            self.assertEqual(hooks["PreToolUse"][0]["matcher"], "Bash")
        self.assertTrue((PLUGIN / "README.md").is_file())

    def test_package_works_when_relocated_without_the_repo(self):
        with tempfile.TemporaryDirectory(prefix="relocated plugin ") as directory:
            folder = Path(directory) / "test-runner-policy"
            shutil.copytree(PLUGIN, folder)
            work = Path(directory) / "work"
            (work / ".git").mkdir(parents=True)
            for client in ("claude", "codex"):
                manifest = json.loads((folder / f".{client}-plugin/plugin.json").read_text())
                hooks = manifest["hooks"]["hooks"] if client == "codex" else manifest["hooks"]
                command = hooks["PreToolUse"][0]["hooks"][0]["command"]
                env = dict(os.environ, CLAUDE_PLUGIN_ROOT=str(folder), PLUGIN_ROOT=str(folder), HOME=directory)
                run = lambda c: subprocess.run(command, shell=True, cwd=work, env=env, text=True, capture_output=True,
                                               input=json.dumps({"cwd": str(work), "tool_input": {"command": c}}))
                self.assertIn('"permissionDecision": "deny"', run("php artisan test").stdout)
                result = run("git status")
                self.assertEqual((result.returncode, result.stdout.strip()), (0, ""))


if __name__ == "__main__":
    unittest.main()
