#!/usr/bin/env python3
"""PreToolUse(Bash) hook: enforce a test-run policy for any test framework.

A command counts as a test run only when a token in command position matches a
rule (see README.md); words inside quotes, paths or messages never match.
This scans common shell/exec forms rather than implementing a shell interpreter.
"""

from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _shell_command_scan import shell_segments, strip_heredoc_bodies, tokenize  # noqa: E402


HERE = Path(__file__).resolve().parent
RUNNER = HERE / "test-runner-policy-run.sh"
CONFIG_NAME = ".test-runner-policy.json"
SKIP_VAR = "TEST_RUNNER_POLICY_SKIP"
LARAVEL_LOCK = "php-artisan-test"  # same lock file name as the old /tmp/php-artisan-test.lock
RUNNER_NAMES = {"test-runner-policy-run.sh": None, "laravel-test-lock-run.sh": LARAVEL_LOCK}
SHELLS = {"bash", "sh", "dash", "zsh", "ksh"}
WRAPPERS = {"env", "sudo", "command", "exec", "nohup", "time"}
KEYWORDS = {"!", "then", "do", "if", "while"}
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
LOCK_NAME = re.compile(r"[A-Za-z0-9_.-]+")
MAX_DEPTH = 32
MAX_ECHOED_COMMAND = 400  # characters of a corrected command repeated in the message
SKIP_LOG = ".local/state/test-runner-policy/skips.log"
EXCLUSIVE = "exclusive"
OFF = "off"


class NestingError(Exception):
    pass


class Rule:
    def __init__(self, match, lock=None, mode=OFF, require=(), forbid=()):
        self.match = [m.split() for m in match]
        self.patterns = list(match)
        self.lock = lock
        self.mode = mode
        self.require = list(require)
        self.forbid = list(forbid)

    @property
    def needs_lock(self):
        return self.mode != OFF


def builtin_rules():
    return [
        Rule(["artisan test"], LARAVEL_LOCK, EXCLUSIVE, require=["--parallel", "--processes=8"]),
        Rule(["phpunit", "paratest", "pest"], LARAVEL_LOCK, EXCLUSIVE),
        Rule(["pytest", "vitest", "jest", "playwright", "go test", "cargo test", "bun test",
              "npm test", "pnpm test", "yarn test",
              "npm run test*", "pnpm run test*", "yarn run test*", "bun run test*"]),
    ]


# ---------------------------------------------------------------- modes and locks

def parse_mode(mode):
    """Return the mode as written, or None when invalid."""
    if mode in (EXCLUSIVE, OFF):
        return mode
    match = re.fullmatch(r"shared:([1-9][0-9]*)", mode) if isinstance(mode, str) else None
    return mode if match else None


def strictness(mode):
    """Lower is stricter: exclusive, then fewer shared slots, then more, then off."""
    if mode == OFF:
        return (float("inf"), 1)
    if mode == EXCLUSIVE:
        return (1, 0)
    return (int(mode.split(":")[1]), 1)


def lock_dir():
    return os.environ.get("TEST_RUNNER_POLICY_LOCK_DIR") or os.environ.get("TMPDIR") or "/tmp"


def exclusive_lock_file(name):
    if name == LARAVEL_LOCK and os.environ.get("CLAUDE_TEST_LOCK"):
        return os.environ["CLAUDE_TEST_LOCK"]
    return os.path.join(lock_dir(), f"{name}.lock")


# ---------------------------------------------------------------- config

def find_config(start):
    current = Path(start).resolve()
    for folder in [current, *current.parents]:
        candidate = folder / CONFIG_NAME
        if candidate.exists():
            return candidate
        if (folder / ".git").exists():
            break
    home = Path(os.path.expanduser("~/.config/test-runner-policy.json"))
    return home if home.exists() else None


def parse_rule(entry, index):
    if not isinstance(entry, dict):
        raise ValueError(f"rule {index} is not an object")
    match = entry.get("match")
    if not isinstance(match, list) or not match or not all(isinstance(m, str) and m.split() for m in match):
        raise ValueError(f"rule {index} needs a non-empty \"match\" list of strings")
    mode = parse_mode(entry.get("mode", OFF))
    if mode is None:
        raise ValueError(f"rule {index} has an invalid \"mode\" (use exclusive, shared:N or off)")
    for key in ("require", "forbid"):
        value = entry.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ValueError(f"rule {index} has an invalid \"{key}\" (list of strings expected)")
    lock = entry.get("lock")
    if lock is None:
        if mode != OFF:
            lock = re.sub(r"[^A-Za-z0-9_.-]+", "-", match[0].strip()).strip("-") or "tests"
    elif not isinstance(lock, str) or not LOCK_NAME.fullmatch(lock):
        raise ValueError(f"rule {index} has an invalid \"lock\" name (letters, digits, _ . - only)")
    return Rule(match, lock, mode, entry.get("require", []), entry.get("forbid", []))


def unify_lock_modes(rules, warnings):
    """Rules naming one lock share one queue; the stricter mode wins."""
    modes = {}
    for rule in rules:
        if rule.lock:
            modes.setdefault(rule.lock, set()).add(rule.mode)
    for lock, found in modes.items():
        if len(found) > 1:
            winner = min(found, key=strictness)
            warnings.append(f"warning: rules for lock \"{lock}\" disagree on the mode ({', '.join(sorted(found))}); using {winner}")
            for rule in rules:
                if rule.lock == lock:
                    rule.mode = winner


def load_rules(start):
    """Return (rules or None to fail open, warnings)."""
    warnings = []
    path = find_config(start)
    if path is None:
        return builtin_rules(), warnings
    try:
        data = json.loads(path.read_text())
        if isinstance(data, list):
            entries, use_builtin = data, True
        elif isinstance(data, dict) and isinstance(data.get("rules", []), list):
            entries, use_builtin = data.get("rules", []), data.get("builtin", True) is not False
        else:
            raise ValueError("top level must be a rule list or an object with a \"rules\" list")
    except (OSError, ValueError) as error:  # JSONDecodeError is a ValueError
        warnings.append(f"warning: ignoring {path}: {error}; no test policy is enforced until it is fixed")
        return None, warnings
    rules = []
    for index, entry in enumerate(entries):
        try:
            rules.append(parse_rule(entry, index))
        except ValueError as error:
            warnings.append(f"warning: {path}: {error}; rule skipped")
    if use_builtin:
        rules.extend(builtin_rules())
    unify_lock_modes(rules, warnings)
    return rules, warnings


# ---------------------------------------------------------------- token helpers

def skip_options(tokens, value_options):
    """Return arguments after leading options, respecting options with values."""
    index = 0
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        index += 1
        if option == "--":
            break
        if option in value_options:
            index += 1
    return tokens[index:]


def shell_script(tokens):
    for index, token in enumerate(tokens):
        if token.startswith("-") and "c" in token[1:] and not token.startswith("--"):
            return tokens[index + 1] if index + 1 < len(tokens) else ""
    return None


def has_flag(args, item):
    """Is the flag present, as `--x`, `--x=v`, or `--x v` (for an item like `--x=v`)?"""
    if "=" in item:
        name, value = item.split("=", 1)
        if item in args:
            return True
        return any(a == name and i + 1 < len(args) and args[i + 1] == value for i, a in enumerate(args))
    return any(a == item or a.startswith(item + "=") for a in args)


def remove_flag(text, item):
    if "=" in item:
        name, value = item.split("=", 1)
        pattern = rf"\s+{re.escape(name)}(?:=|\s+){re.escape(value)}(?=[\s'\")]|$)"
    else:
        pattern = rf"\s+{re.escape(item)}(?:=[^\s'\")]*)?(?=[\s'\")]|$)"
    return re.sub(pattern, "", text, count=1)


def glob_regex(token, first):
    body = re.escape(token).replace(r"\*", r"[^\s'\"]*")
    return (r"(?:[^\s'\"]*/)?" if first else "") + body


def pattern_regex(pattern):
    parts = pattern.split()
    return re.compile(r"(?<![^\s'\"(])" + r"\s+".join(glob_regex(p, i == 0) for i, p in enumerate(parts)))


def core_tokens(tokens):
    """Strip php/python launchers so `php artisan test` and `python -m pytest` read as the real tool."""
    tokens = list(tokens)
    for _ in range(4):
        if not tokens:
            break
        exe = os.path.basename(tokens[0])
        if exe == "php" or re.fullmatch(r"php\d+(?:\.\d+)?", exe):
            tokens = skip_options(tokens[1:], {"-d", "-c", "--define", "--php-ini"})
        elif re.fullmatch(r"python\d*(?:\.\d+)?", exe) and "-m" in tokens:
            tokens = tokens[tokens.index("-m") + 1:]
        else:
            break
    return tokens


def is_real_runner(tokens):
    tokens = core_tokens(tokens)
    if not tokens:
        return False
    exe = os.path.basename(tokens[0])
    if exe in {"phpunit", "paratest", "pest", "pytest", "vitest", "jest"}:
        return True
    return (exe == "artisan" and tokens[1:2] == ["test"]) or (exe in {"go", "cargo"} and tokens[1:2] == ["test"])


# ---------------------------------------------------------------- scanning

class Hit:
    def __init__(self, rule, pattern, tokens, segment, start, locked, skip):
        self.rule, self.pattern, self.tokens = rule, pattern, tokens
        self.segment, self.start, self.locked, self.skip = segment, start, locked, skip


class Scanner:
    def __init__(self, rules):
        self.rules = rules
        self.hits = []
        self.exclusive_files = {
            os.path.abspath(exclusive_lock_file(r.lock)): r.lock
            for r in rules if r.lock and r.mode == EXCLUSIVE
        }

    def scan_command(self, command, locked, depth, in_container, skip, base=None):
        if depth > MAX_DEPTH:
            raise NestingError("shell nesting exceeds hook scan limit")
        if isinstance(command, list):
            return self.scan_tokens(command, locked, depth + 1, in_container, skip, shlex.join(command), None)
        stripped = strip_heredoc_bodies(command)
        offset = 0 if stripped == command else None
        for segment in shell_segments(stripped):
            tokens = tokenize(segment)
            if tokens is None:
                tokens = segment.split()
            start = base + offset if base is not None and offset is not None else None
            self.scan_tokens(tokens, locked, depth + 1, in_container, skip, segment, start)
            if offset is not None:
                offset += len(segment) + 1

    def nested(self, script, outer_segment, outer_start, locked, depth, in_container, skip):
        found = outer_segment.find(script) if script else -1
        base = outer_start + found if outer_start is not None and found >= 0 else None
        self.scan_command(script, locked, depth + 1, in_container, skip, base)

    def match_rule(self, tokens):
        if not tokens:
            return None
        for rule in self.rules:
            for pattern, parts in zip(rule.patterns, rule.match):
                if len(tokens) < len(parts):
                    continue
                if not fnmatch.fnmatchcase(os.path.basename(tokens[0]), parts[0]):
                    continue
                if all(fnmatch.fnmatchcase(t, p) for t, p in zip(tokens[1:], parts[1:])):
                    return rule, pattern
        return None

    def scan_tokens(self, tokens, locked, depth, in_container, skip, segment, start):
        if depth > MAX_DEPTH:
            raise NestingError("shell nesting exceeds hook scan limit")
        tokens = list(tokens)
        while tokens and (ASSIGNMENT.match(tokens[0]) or tokens[0] in KEYWORDS):
            token = tokens.pop(0)
            if token.startswith(SKIP_VAR + "="):
                skip = token.split("=", 1)[1]
        if not tokens:
            return
        executable = os.path.basename(tokens[0])
        args = tokens[1:]
        recurse = lambda t, lk=locked, ic=in_container: self.scan_tokens(t, lk, depth + 1, ic, skip, segment, start)

        matched = self.match_rule(tokens)
        if matched:
            self.hits.append(Hit(matched[0], matched[1], tokens, segment, start, locked, skip))
            return

        if executable in WRAPPERS:
            return recurse(skip_options(args, {"-u", "--user", "-g", "--group", "-C", "--chdir", "--unset"}))

        if executable in RUNNER_NAMES:
            return self.runner(executable, args, locked, depth, in_container, skip, segment, start)

        if executable in SHELLS:
            script = shell_script(args)
            if script is not None:
                return self.nested(script, segment, start, locked, depth, in_container, skip)
            args = skip_options(args, {"--rcfile", "--init-file"})
            if args and os.path.basename(args[0]) in RUNNER_NAMES:
                return self.runner(os.path.basename(args[0]), args[1:], locked, depth, in_container, skip, segment, start)
            return  # Other script files aren't read or executed by this hook.

        if executable == "flock":
            args = skip_options(args, {"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"})
            exclusive = not any(o in {"-s", "--shared", "-u", "--unlock"} for o in tokens[1:])
            if args:
                held = locked
                name = self.exclusive_files.get(os.path.abspath(args[0]))
                if name and exclusive and not in_container:
                    held = locked | {(name, EXCLUSIVE)}
                child = args[1:]
                if child[:1] in (["-c"], ["--command"]):
                    return self.nested(" ".join(child[1:]), segment, start, held, depth, in_container, skip)
                return recurse(child, held)
            return

        if executable in {"docker", "docker-compose"}:
            if executable == "docker":
                args = skip_options(args, {"--context", "-c", "--host", "-H", "--config"})
                if args[:1] == ["compose"]:
                    args = args[1:]
            args = skip_options(args, {"-p", "--project-name", "-f", "--file", "--env-file", "--profile", "--project-directory", "--parallel"})
            if not args or args[0] not in {"exec", "run"}:
                return
            args = skip_options(args[1:], {
                "-e", "--env", "--env-file", "-w", "--workdir", "-u", "--user",
                "--entrypoint", "--network", "--name", "-v", "--volume", "--mount",
                "-p", "--publish", "--cpus", "-m", "--memory", "--index", "--cap-add",
                "--hostname", "--add-host", "--device", "--pull", "--restart",
            })
            # The next token is the container, compose service, or image name.
            # Host lock state is deliberately retained across this Docker boundary.
            return recurse(args[1:], locked, True) if args else None

        if executable == "php" or re.fullmatch(r"php\d+(?:\.\d+)?", executable):
            return recurse(skip_options(args, {"-d", "-c", "--define", "--php-ini"}))
        if re.fullmatch(r"python\d*(?:\.\d+)?", executable) and "-m" in args:
            return recurse(args[args.index("-m") + 1:])

        inner = self.launcher_inner(executable, args)
        if inner is not None:
            return recurse(inner)

    @staticmethod
    def launcher_inner(executable, args):
        if executable in {"npx", "bunx", "pnpx", "uvx"}:
            return skip_options(args, {"-p", "--package"})
        if executable in {"npm", "pnpm", "yarn", "bun"} and args:
            if args[0] in {"exec", "dlx", "x"}:
                return skip_options(args[1:], {"-p", "--package"})
            if executable in {"pnpm", "yarn"} and not args[0].startswith("-"):
                return args  # `yarn vitest`, `pnpm vitest`
        if executable == "uv" and args[:1] == ["run"]:
            return skip_options(args[1:], {"--with", "-p", "--python", "--directory"})
        if executable in {"poetry", "pipenv", "pdm", "rye"} and args[:1] == ["run"]:
            return args[1:]
        if executable == "bundle" and args[:1] == ["exec"]:
            return args[1:]
        return None

    def runner(self, name, args, locked, depth, in_container, skip, segment, start):
        lock, mode, index = RUNNER_NAMES[name], EXCLUSIVE, 0
        if lock is None:  # the new runner takes options
            while index < len(args):
                if args[index] == "--lock" and index + 1 < len(args):
                    lock, index = args[index + 1], index + 2
                elif args[index] == "--mode" and index + 1 < len(args):
                    mode, index = args[index + 1], index + 2
                elif args[index] == "--":
                    index += 1
                    break
                else:
                    break
        command = args[index] if index < len(args) else None
        held = locked
        # A runner inside a container locks the container, not the host.
        if lock and not in_container and parse_mode(mode):
            held = locked | {(lock, mode)}
        if command is not None:
            self.nested(command, command, None, held, depth, in_container, skip)


# ---------------------------------------------------------------- verdict

def build_fixed_command(whole, hits_with_fixes):
    """Apply each hit's segment fix to the whole command; None if one cannot be placed."""
    result = whole
    ordered = sorted(hits_with_fixes, key=lambda h: -1 if h[0].start is None else h[0].start, reverse=True)
    for hit, new_segment in ordered:
        old = hit.segment
        if hit.start is not None and result[hit.start:hit.start + len(old)] == old:
            result = result[:hit.start] + new_segment + result[hit.start + len(old):]
        elif old in result:
            result = result.replace(old, new_segment, 1)
        else:
            return None
    return result


def fix_segment(hit, missing, present):
    segment = hit.segment
    for item in present:
        segment = remove_flag(segment, item)
    if missing:
        found = pattern_regex(hit.pattern).search(segment)
        if not found:
            return None
        segment = segment[:found.end()] + " " + " ".join(missing) + segment[found.end():]
    return segment


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
    }}))


def warn(message):
    print(f"test-runner-policy: {message}", file=sys.stderr)


def lookup_dir(command, cwd):
    """The directory whose config applies: the first `cd <dir>` in the command, else the session cwd."""
    if isinstance(command, str):
        for segment in shell_segments(strip_heredoc_bodies(command)):
            tokens = tokenize(segment)
            if tokens and tokens[0] == "cd" and len(tokens) == 2:
                target = Path(os.path.expanduser(tokens[1]))
                target = target if target.is_absolute() else Path(cwd) / target
                if target.is_dir():
                    return str(target)
                break
    return cwd


def log_skips(reasons, cwd):
    try:
        path = Path(os.path.expanduser("~")) / SKIP_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            for reason in reasons:
                handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\tcwd={cwd}\treason={' '.join(reason.split())}\n")
    except OSError as error:
        warn(f"warning: could not write the skip log: {error}")


def evaluate(command, cwd):
    """Return a deny reason, or None when the command is allowed."""
    whole = shlex.join(command) if isinstance(command, list) else command
    rules, warnings = load_rules(lookup_dir(command, cwd))
    for message in warnings:
        warn(message)
    if rules is None:
        return None
    scanner = Scanner(rules)
    try:
        scanner.scan_command(command, frozenset(), 0, False, None)
    except NestingError as error:
        return f"test-runner-policy: {error}; split the command into simpler calls."

    problems, fixes, locks, skipped, refused, empty_skip = [], [], set(), [], False, False
    for hit in scanner.hits:
        rule = hit.rule
        missing = [r for r in rule.require if not has_flag(hit.tokens, r)]
        present = [f for f in rule.forbid if has_flag(hit.tokens, f)]
        lock_key = (rule.lock, rule.mode)
        lock_missing = rule.needs_lock and lock_key not in hit.locked
        if not (missing or present or lock_missing):
            continue
        reason = (hit.skip or "").strip() if hit.skip is not None else None
        if reason:
            if is_real_runner(hit.tokens):
                refused = True
            else:
                skipped.append(reason)
                continue
        elif hit.skip is not None:
            empty_skip = True
        if lock_missing:
            locks.add(lock_key)
            problems.append(f"- Runs of lock \"{rule.lock}\" ({rule.mode}) must go through the queue runner, which waits in line when the lock is busy.")
        if missing:
            problems.append(f"- Missing required flag(s): {' '.join(missing)}")
        if present:
            problems.append(f"- Forbidden flag(s): {' '.join(present)}")
        fixes.append((hit, fix_segment(hit, missing, present)))

    if not fixes and not refused and not empty_skip:
        if skipped:
            log_skips(skipped, cwd)
        return None

    corrected = build_fixed_command(whole, fixes) if all(f is not None for _, f in fixes) else None
    lines = ["test-runner-policy: this test run breaks the policy."] + problems
    if refused:
        lines.append(f"- {SKIP_VAR} refused: it never applies to a real test runner (artisan test, phpunit, paratest, pest, pytest, vitest, jest, go test, cargo test). Fix the command instead.")
    if empty_skip:
        lines.append(f"- {SKIP_VAR} needs a non-empty reason, e.g. {SKIP_VAR}=\"why this run is exempt\".")
    if corrected is None and fixes:
        lines.append("\nCould not rewrite the command automatically; apply the changes listed above by hand.")
    elif corrected is not None and fixes:
        final = corrected
        too_long = len(corrected) > MAX_ECHOED_COMMAND
        if too_long:
            final = "<the test command only>"
        for lock, mode in sorted(locks, key=lambda k: str(k)):
            final = shlex.join(["bash", str(RUNNER), "--lock", lock, "--mode", mode, "--", final])
        lines.append("\nRun this instead:\n\n" + final)
        if too_long:
            lines.append("\nThe command was not repeated here because it is long. Run the test command in its own call, apart from file writes.")
    return "\n".join(lines)


def main():
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(command, (str, list)) or (isinstance(command, list) and not all(isinstance(x, str) for x in command)):
            return 0
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) and os.path.isdir(payload.get("cwd")) else os.getcwd()
        reason = evaluate(command, cwd)
        if reason:
            deny(reason)
    except Exception as error:  # a broken policy must never break the session
        warn(f"warning: hook failed and let the command through: {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
