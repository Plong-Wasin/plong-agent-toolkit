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
#   CLAUDE_USAGE_GUARD_RESUME_MARGIN points under the threshold the usage must fall
#                                    before the waiter wakes the session ahead of the
#                                    reset time (default 3, 0 = wake as soon as the guard
#                                    lets a call through). A wake at 98% against a 99%
#                                    threshold is stopped again by its own next turn.
INPUT=$(cat)
EVENT=$(jq -r '.hook_event_name // empty' <<< "$INPUT")
SESSION=$(jq -r '.session_id // empty' <<< "$INPUT" | tr -cd 'A-Za-z0-9_-')
[ -n "$SESSION" ] || exit 0

GUARD="$(dirname "$0")/usage-guard.sh"
CONFIG_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
PROFILE_KEY=$(printf '%s' "$CONFIG_DIR" | cksum | cut -d' ' -f1)
STATE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/claude-usage-guard/$PROFILE_KEY/resume"
ARMED="$STATE_DIR/$SESSION.armed"   # exists while a wake is still wanted
INFO="$STATE_DIR/$SESSION.$$.info"  # "<kind> <resets_at>" of the current block

disarm() { rm -f "${ARMED:?}"; }
stand_down() { disarm; exit 0; }
if [ "$EVENT" = "SessionEnd" ]; then
  # /clear drops the conversation, so its blocked prompts go too. After an exit
  # they wait for claude --resume.
  [ "$(jq -r '.reason // empty' <<< "$INPUT")" = "clear" ] && bash "$GUARD" --take-prompts "$SESSION" >/dev/null
  stand_down
fi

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
STOPPED_AT=$(date '+%Y-%m-%d %H:%M')
check
# The guard lets this call through, so the session is working again.
[ "$STATE" = "blocked" ] || stand_down
wanted || stand_down

touch "$ARMED"
exec 9>"$STATE_DIR/$SESSION.lock"
flock -n 9 || exit 0

# Usage under the threshold by at least the margin, as "<pct> <threshold>", or nothing when it is not.
# Only asked for ahead of the reset time; after it the usage is back to normal.
under_margin() {
  local status s_pct s_resets w_pct w_resets pct threshold default margin
  status=$(bash "$GUARD" --status) || return 1
  read -r s_pct s_resets w_pct w_resets <<< "$status"
  [[ "$s_pct" =~ ^[0-9]+(\.[0-9]+)?$ ]] || return 1
  if [ "$KIND" = "weekly" ]; then
    pct=$w_pct; threshold="${CLAUDE_USAGE_GUARD_WEEKLY_THRESHOLD:-}"; default=95
  else
    pct=$s_pct; threshold="${CLAUDE_USAGE_GUARD_SESSION_THRESHOLD:-}"; default=93
  fi
  [[ "$threshold" =~ ^[0-9]+(\.[0-9]+)?$ ]] || threshold=$default
  margin="${CLAUDE_USAGE_GUARD_RESUME_MARGIN:-3}"
  [[ "$margin" =~ ^[0-9]+(\.[0-9]+)?$ ]] || margin=3
  awk -v p="$pct" -v t="$threshold" -v m="$margin" 'BEGIN { exit !(p + 0 <= t - m) }' || return 1
  echo "$pct $threshold $margin"
}

# Why the loop ended, for the wake message: reset, below, unreadable or disabled.
WHY=""; WHY_DETAIL=""
RESET_EPOCH=0
while :; do
  [ -n "$RESETS" ] && RESET_EPOCH=$(date -d "$RESETS" +%s 2>/dev/null || echo 0)
  # Short sleeps against the wall clock, so a suspended laptop does not drift.
  sleep "${CLAUDE_USAGE_GUARD_RESUME_POLL:-60}" 9>&-
  [ -f "$ARMED" ] || exit 0
  kill -0 "$OWNER" 2>/dev/null || stand_down
  reload_settings
  if [ "${CLAUDE_USAGE_GUARD_DISABLE:-0}" = "1" ]; then WHY=disabled; break; fi
  check
  if [ "$STATE" = "open" ]; then
    if [ "$RESET_EPOCH" -gt 0 ] && [ "$(date +%s)" -lt "$RESET_EPOCH" ]; then
      # Ahead of the reset time the guard only says the usage is under the threshold, not that
      # it will stay there: wake only when it is under by the margin.
      if WHY_DETAIL=$(under_margin); then WHY=below; break; fi
    else
      WHY=reset; break
    fi
  elif [ "$STATE" = "blocked" ]; then
    wanted || stand_down
  elif [ "$RESET_EPOCH" -gt 0 ] \
    && [ "$(date +%s)" -ge $(( RESET_EPOCH + ${CLAUDE_USAGE_GUARD_RESUME_GRACE:-60} )) ]; then
    WHY=unreadable; break
  fi
done

[ -f "$ARMED" ] || exit 0
NOW=$(date '+%Y-%m-%d %H:%M')
RESET_AT=""
[ "$RESET_EPOCH" -gt 0 ] && RESET_AT=$(date -d "@$RESET_EPOCH" '+%Y-%m-%d %H:%M')
case "$WHY" in
  below)
    read -r PCT THRESHOLD MARGIN <<< "$WHY_DETAIL"
    REASON="Usage fell to ${PCT}%, at least ${MARGIN} points under the ${THRESHOLD}% threshold, before the reset at ${RESET_AT:-an unknown time}. It can reach the threshold again if the work uses more: if a call is denied again, end your turn and wait for the next usage-guard wake message." ;;
  reset)
    REASON="The limit reset at ${RESET_AT:-an unknown time}, so usage is back to normal." ;;
  unreadable)
    REASON="Usage could not be read, and the reset time ${RESET_AT} has passed." ;;
  disabled)
    REASON="The guard was turned off for this session (CLAUDE_USAGE_GUARD_DISABLE=1)." ;;
  *)
    REASON="" ;;
esac
{
  echo "usage-guard: the plan limit no longer blocks this session. It is now ${NOW}; this session was stopped at ${STOPPED_AT}${RESET_AT:+ (limit reset time ${RESET_AT})}. ${REASON}"
  echo "Continue the work that was interrupted, repeating any tool call that was denied. A usage-guard denial you saw earlier was true when it was written and is now old: compare its time with the time above. If a call is denied again, end your turn and wait for the next usage-guard wake message; do not ask the user to override the guard."
  bash "$GUARD" --take-prompts "$SESSION"
} >&2
disarm
exit 2
