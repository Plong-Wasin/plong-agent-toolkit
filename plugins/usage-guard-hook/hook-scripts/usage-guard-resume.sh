#!/bin/bash
# Wake a session that usage-guard.sh stopped, once the limit no longer blocks it.
#
# Registered with "asyncRewake": true beside the guard, so it runs in the
# background and exit code 2 starts a new turn, with stderr shown to the model.
# usage-guard.sh itself decides what is blocked. While it is, the waiter asks
# again every poll, so an early reset or a raised threshold resumes too.
#
# One waiter per session. It stands down without waking when the session gets a
# prompt or tool call past the guard, ends, or Claude Code exits.
#
# Not for claude -p: there the hook runs in the foreground and would hang the run.
#
# Tunables:
#   CLAUDE_USAGE_GUARD_RESUME        session (default): 5-hour limit only
#                                    all: weekly limits too / off: never resume
#   CLAUDE_USAGE_GUARD_RESUME_POLL   seconds between checks (default 60)
#   CLAUDE_USAGE_GUARD_RESUME_GRACE  seconds after the reset time before an
#                                    unreadable usage counts as reset (default 60)
INPUT=$(cat)
EVENT=$(jq -r '.hook_event_name // empty' <<< "$INPUT")
SESSION=$(jq -r '.session_id // empty' <<< "$INPUT" | tr -cd 'A-Za-z0-9_-')
[ -n "$SESSION" ] || exit 0

GUARD="$(dirname "$0")/usage-guard.sh"
CONFIG_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
PROFILE_KEY=$(printf '%s' "$CONFIG_DIR" | cksum | cut -d' ' -f1)
STATE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/claude-usage-guard/$PROFILE_KEY/resume"
ARMED="$STATE_DIR/$SESSION.armed"   # exists while a wake is still wanted
PROMPT="$STATE_DIR/$SESSION.prompt" # the last prompt the guard blocked
INFO="$STATE_DIR/$SESSION.$$.info"  # "<kind> <resets_at>" of the current block

disarm() { rm -f "${ARMED:?}" "${PROMPT:?}"; }
stand_down() { disarm; exit 0; }
[ "$EVENT" = "SessionEnd" ] && stand_down

# Claude Code is the first ancestor that is not a shell.
OWNER=$PPID
while [[ "$(ps -o comm= -p "$OWNER")" =~ ^(ba|da|z|fi)?sh$ ]]; do
  OWNER=$(ps -o ppid= -p "$OWNER" | tr -d ' ')
done
[[ " $(ps -o args= -p "$OWNER") " =~ \ (-p|--print)\  ]] && exit 0

# Settings edited while waiting do not reach this process's environment.
reload_settings() {
  local f line
  for f in "$CONFIG_DIR/settings.json" \
           "${CLAUDE_PROJECT_DIR:-.}/.claude/settings.json" \
           "${CLAUDE_PROJECT_DIR:-.}/.claude/settings.local.json"; do
    [ -f "$f" ] || continue
    while IFS= read -r line; do
      export "${line?}"
    done < <(jq -r '.env // {} | to_entries[]
      | select(.key | test("^CLAUDE_USAGE_GUARD_[A-Z_]+$"))
      | "\(.key)=\(.value)"' "$f" 2>/dev/null)
  done
}

# Sets STATE to blocked, open or unknown, as the guard sees it now.
check() {
  local out
  rm -f "${INFO:?}"
  out=$(jq -c '.hook_event_name = "PreToolUse"' <<< "$INPUT" \
    | CLAUDE_USAGE_GUARD_INFO="$INFO" bash "$GUARD")
  if [ -f "$INFO" ]; then
    STATE=blocked
    read -r KIND RESETS < "$INFO"
    rm -f "${INFO:?}"
  elif [[ "$out" == *"could not read plan usage"* ]]; then
    STATE=unknown
  else
    STATE=open
  fi
}

wanted() {
  case "${CLAUDE_USAGE_GUARD_RESUME:-session}" in
    off) return 1 ;;
    all) return 0 ;;
    *) [ "$KIND" != "weekly" ] ;;
  esac
}

mkdir -p "$STATE_DIR"
KIND=""; RESETS=""
check
# The guard lets this call through, so the session is working again.
[ "$STATE" = "blocked" ] || stand_down
wanted || stand_down

[ "$EVENT" = "UserPromptSubmit" ] && jq -r '.prompt // empty' <<< "$INPUT" > "$PROMPT"
touch "$ARMED"
exec 9>"$STATE_DIR/$SESSION.lock"
flock -n 9 || exit 0

RESET_EPOCH=0
while :; do
  [ -n "$RESETS" ] && RESET_EPOCH=$(date -d "$RESETS" +%s 2>/dev/null || echo 0)
  # Short sleeps against the wall clock, so a suspended laptop does not drift.
  sleep "${CLAUDE_USAGE_GUARD_RESUME_POLL:-60}" 9>&-
  [ -f "$ARMED" ] || exit 0
  kill -0 "$OWNER" 2>/dev/null || stand_down
  reload_settings
  [ "${CLAUDE_USAGE_GUARD_DISABLE:-0}" = "1" ] && break
  check
  [ "$STATE" = "open" ] && break
  if [ "$STATE" = "blocked" ]; then
    wanted || stand_down
  elif [ "$RESET_EPOCH" -gt 0 ] \
    && [ "$(date +%s)" -ge $(( RESET_EPOCH + ${CLAUDE_USAGE_GUARD_RESUME_GRACE:-60} )) ]; then
    break
  fi
done

[ -f "$ARMED" ] || exit 0
{
  echo "usage-guard: the plan limit no longer blocks this session. Continue the work that was interrupted, repeating any tool call that was denied."
  if [ -s "$PROMPT" ]; then
    echo "This prompt from the user was blocked and has not been answered yet:"
    cat "$PROMPT"
  fi
} >&2
disarm
exit 2
