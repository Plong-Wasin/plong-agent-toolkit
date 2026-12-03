#!/usr/bin/env bash
# One policy for Claude Code and Codex.
set -euo pipefail
exec python3 -B "$(dirname "${BASH_SOURCE[0]}")/test-runner-policy-check.py"
