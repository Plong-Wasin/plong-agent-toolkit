#!/usr/bin/env bash
# Run "$1" under a named queue: waits in line when the queue is full.
#   test-runner-policy-run.sh --lock NAME [--mode exclusive|shared:N|off] -- "shell command"
# A single argument keeps the old laravel-test-lock-run.sh meaning (lock php-artisan-test, exclusive).
set -euo pipefail

usage() {
  echo 'Usage: test-runner-policy-run.sh --lock NAME [--mode exclusive|shared:N|off] -- "shell command"' >&2
  exit 2
}

lock_name=""
mode="exclusive"
if [ "$#" -eq 1 ]; then
  lock_name="php-artisan-test"
else
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --lock) [ "$#" -ge 2 ] || usage; lock_name="$2"; shift 2 ;;
      --mode) [ "$#" -ge 2 ] || usage; mode="$2"; shift 2 ;;
      --) shift; break ;;
      *) usage ;;
    esac
  done
fi
[ "$#" -eq 1 ] || usage
cmd="$1"
[[ "$lock_name" =~ ^[A-Za-z0-9_.-]+$ ]] || usage
n=1
case "$mode" in
  exclusive | off) ;;
  shared:*) n="${mode#shared:}"; [[ "$n" =~ ^[1-9][0-9]*$ ]] || usage ;;
  *) usage ;;
esac

dir="${TEST_RUNNER_POLICY_LOCK_DIR:-${TMPDIR:-/tmp}}"
if [ "$mode" = off ]; then
  exec bash -c "$cmd"
fi

if [ "$mode" = exclusive ]; then
  # Keep the original PHP hook's path so old explicit flock commands share the queue.
  if [ "$lock_name" = php-artisan-test ] && [ -n "${CLAUDE_TEST_LOCK:-}" ]; then
    slot_file="$CLAUDE_TEST_LOCK"
  else
    slot_file="$dir/$lock_name.lock"
  fi
  exec 9>"$slot_file"
  if ! flock -n 9; then
    sleep 0.2  # let the holder write its info file
    echo "[test-runner-policy] another run holds lock '$lock_name': $(cat "$slot_file.holder" 2>/dev/null || echo unknown). Waiting..." >&2
    start=$(date +%s)
    flock 9
    echo "[test-runner-policy] acquired after $(( $(date +%s) - start ))s" >&2
  fi
else
  announced=0
  start=$(date +%s)
  while :; do
    for i in $(seq 1 "$n"); do
      slot_file="$dir/$lock_name.$i.lock"
      exec {fd}>"$slot_file"
      if flock -n "$fd"; then break 2; fi
      exec {fd}>&-
    done
    if [ "$announced" = 0 ]; then
      sleep 0.2
      holders=""
      for i in $(seq 1 "$n"); do
        holders="$holders [$(cat "$dir/$lock_name.$i.lock.holder" 2>/dev/null || echo unknown)]"
      done
      echo "[test-runner-policy] all $n slots of '$lock_name' are busy:$holders. Waiting..." >&2
      announced=1
    fi
    sleep 0.2
  done
  if [ "$announced" = 1 ]; then
    echo "[test-runner-policy] acquired after $(( $(date +%s) - start ))s" >&2
  fi
fi
info="$slot_file.holder"
printf 'pid=%s since=%s cwd=%s\n' "$$" "$(date '+%F %T')" "$PWD" >"$info"

# Close the lock fd in the child so nothing it spawns can keep the lock alive.
if [ "$mode" = exclusive ]; then
  if bash -c "$cmd" 9>&-; then status=0; else status=$?; fi
else
  if bash -c "$cmd" {fd}>&-; then status=0; else status=$?; fi
fi
: >"$info"
exit "$status"
