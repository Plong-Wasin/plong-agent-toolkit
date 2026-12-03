# test-runner-policy

One `PreToolUse(Bash)` hook for Claude Code and Codex that enforces a test-run policy for any
framework: it queues runs behind named locks, requires or forbids flags, and denies a violating
command with the exact corrected command to run instead.

## What counts as a test run

A command is a test run only when a token **in command position** matches a rule. Test words in
quoted arguments, paths or messages never match: `git commit -m "add test"`, `grep -r test src/`
and `cat tests/a.php` are ignored. The scanner sees through `env`, `sudo`, `nohup`, `time`,
`bash -c`, heredocs fed to a shell, `docker exec/run` and `docker compose exec/run`, `php`,
`python -m`, `npx`/`bunx`, `pnpm|yarn|npm|bun exec`, `uv run`, `poetry run` and `flock`.

Built-in rules:

| Match | Lock (mode) | Require |
| --- | --- | --- |
| `artisan test` | `php-artisan-test` (exclusive) | `--parallel`, `--processes=8` |
| `phpunit`, `paratest`, `pest` | `php-artisan-test` (exclusive) | |
| `pytest`, `vitest`, `jest`, `playwright`, `go test`, `cargo test`, `bun test`, `npm\|pnpm\|yarn test`, `npm\|pnpm\|yarn\|bun run test*` | none (`off`) | |

The non-PHP defaults only detect the runs (which matters for the skip rule below); add a rule of
your own to enforce something on them.

## Config

`.test-runner-policy.json` at the repo root (found by walking up from the working directory, or from
the target of a leading `cd`, and stopping at the repo root), else `~/.config/test-runner-policy.json`,
else the built-in defaults. The first file found is used alone; files are never merged.

A file is a list of rules, or an object `{"rules": [...], "builtin": false}`. Your rules are checked
before the built-in ones (first match wins), so a rule for `artisan test` overrides the default.
`"builtin": false` drops the built-in rules.

```json
[
  {
    "match": ["artisan test"],
    "lock": "php-db",
    "mode": "exclusive",
    "require": ["--parallel", "--processes=8"],
    "forbid": ["--workers=1"]
  }
]
```

| Key | Meaning |
| --- | --- |
| `match` | Required. Patterns of whitespace-separated tokens. The first token is compared with the command's base name (`phpunit` matches `./vendor/bin/phpunit`); the rest must follow it. `*` is a wildcard inside a token (`npm run test*`). |
| `lock` | Queue name. Rules with the same name share one queue; different names never wait on each other. Letters, digits, `_`, `.`, `-`. Defaults to a name derived from the first pattern. |
| `mode` | `exclusive` (one run at a time), `shared:N` (N runs at once), or `off` (no queue, the default). |
| `require` | Flags that must be present. `--x` also accepts `--x=value`; `--x=v` accepts `--x=v` and `--x v`. |
| `forbid` | Flags that must be absent, matched the same way. |

If two rules name the same `lock` with different modes, the stricter one wins for the whole
queue (exclusive, then `shared:N` with the smaller N, then larger N, then `off`) and one warning
is printed on stderr.

Lock files live in `$TEST_RUNNER_POLICY_LOCK_DIR`, else `$TMPDIR`, else `/tmp`: `<lock>.lock` for
`exclusive` and `<lock>.<slot>.lock` for `shared:N`. The Laravel default is the old
`/tmp/php-artisan-test.lock` (or `$CLAUDE_TEST_LOCK` when set), so existing explicit
`flock /tmp/php-artisan-test.lock ...` commands still share the queue and still satisfy the lock.

A malformed config never breaks a session: an unreadable or invalid file prints a warning and the
hook lets every command through; a single invalid rule is skipped with a warning.

## Blocking

A violating command is denied with the reason and the corrected command, wrapped in the queue
runner when a lock is needed:

```
bash <plugin>/hook-scripts/test-runner-policy-run.sh --lock php-artisan-test --mode exclusive -- 'php artisan test --parallel --processes=8'
```

The runner waits in line, prints who holds the lock, runs the command and returns its exit status.
Usage: `test-runner-policy-run.sh --lock NAME [--mode exclusive|shared:N|off] -- "command"`.

## Escape hatch

Prefix the command with a reason:

```
TEST_RUNNER_POLICY_SKIP="debugging a flaky worker" bun e2e/run-all.ts --workers=1
```

The command is allowed and the reason is appended, with a timestamp and the working directory, to
`~/.local/state/test-runner-policy/skips.log`. The prefix covers only the command it is attached
to, and an empty reason is not accepted. The skip is **refused** (the command stays blocked) when
the command invokes a known test runner for real: `artisan test`, `phpunit`, `paratest`, `pest`,
`pytest`, `vitest`, `jest`, `go test`, `cargo test`.

## Migration from laravel-test-lock

This plugin replaces `laravel-test-lock`; install it and then uninstall the old plugin (it is not
removed for you).

- The old runner path keeps working as a lock holder, so a command written for
  `laravel-test-lock-run.sh` is still accepted for the Laravel lock.
- Same lock file, same queue, same "who holds it" message.
- New: `artisan test` must carry `--parallel --processes=8`. This enforces a rule that was
  previously only written down as instructions, and it is stricter than the old
  `php-test-parallel-hook`, which accepted any `--parallel` and suggested half the CPU cores.
  Change the `require` list in your config if 8 does not suit a repo.
- Differences in output: a denial is a JSON `permissionDecision: deny` (exit 0) instead of exit 2
  with stderr, and the old hook blocked on unreadable hook input where this one lets the call
  through.

Do not run both plugins together: each would deny commands the other suggests.
