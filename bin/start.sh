#!/bin/zsh
# start.sh - start one Night in one Rex session.
#
# The Apple Shortcut calls only this script (Time of Day 00:01, Run Immediately).
# It checks the host and the lock, then opens Rex session `nightly-MMDD` and runs
# nightly.py inside it. The session stays open after the Night ends.
#
#   bin/start.sh                 start the Night
#   bin/start.sh --dry-run       run everything except push and Linear writes
#   bin/start.sh --pick-only     print the queue and skip reasons, then exit
#   bin/start.sh --issue LAG-n   run one Ticket by hand
#
# Exit codes of this script: 0 session started, 2 setup error (host, lock, Rex,
# secrets, Python). The Night's own exit code (0 done, 1 Brake, 2 setup) is read
# with `rex wait -s nightly-MMDD`.
set -uo pipefail

# Shortcuts starts this script with a minimal PATH; Rex lives in Homebrew.
export PATH="$PATH:/opt/homebrew/bin:$HOME/.local/bin"

HERE="${0:A:h:h}"
ENV_FILE="${NIGHTLY_ENV:-$HOME/.secrets/nightly.env}"
CONFIG="${NIGHTLY_CONFIG:-$HERE/nightly.toml}"
LOCK="${NIGHTLY_LOCK:-$HOME/Library/Application Support/nightly/lock}"
LOG_DIR="${NIGHTLY_LOG_DIR:-$HOME/Library/Logs/nightly}"

ts() { date '+%Y-%m-%d %H:%M:%S'; }
fail() { echo "$(ts) ERROR $*" >&2; exit 2; }

# 1. secrets and host: only the Mac mini runs the Night.
[[ -r "$ENV_FILE" ]] || fail "no secrets file at $ENV_FILE (see nightly.env.example)"
want=$(grep -E '^NIGHTLY_HOST=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
want="${want%\"}"; want="${want#\"}"
[[ -n "$want" ]] || fail "NIGHTLY_HOST is not set in $ENV_FILE"
here=$(scutil --get LocalHostName 2>/dev/null || hostname -s)
[[ "$here" == "$want" ]] || fail "Nightly runs only on $want; this is $here. Nothing done."

# 2. Python 3.11+ (tomllib); macOS /usr/bin/python3 is often 3.9.
PY=""
for candidate in /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 \
                 /opt/homebrew/bin/python3.11 python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null 2>&1 && \
     "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    PY=$(command -v "$candidate")
    break
  fi
done
[[ -n "$PY" ]] || fail "no Python 3.11+ found (brew install python@3.13). Nothing done."

# 3. one Night at a time (the supervisor takes the same flock for its lifetime).
mkdir -p "${LOCK:h}"
if ! "$PY" - "$LOCK" <<'PROBE'
import fcntl, sys
try:
    handle = open(sys.argv[1], "a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
PROBE
then
  fail "another Night is already running. Nothing done."
fi

# 4. Rex is the only way the Night runs: one named session, kept open.
command -v rex >/dev/null 2>&1 || fail "rex is not on PATH. Nothing done."
mkdir -p "$LOG_DIR"
NIGHT_ID="nightly-$(date +%m%d)"

export NIGHTLY_ENV="$ENV_FILE"
export NIGHTLY_CONFIG="$CONFIG"
export NIGHTLY_LOCK="$LOCK"
export NIGHTLY_LOG_DIR="$LOG_DIR"

rex new "$NIGHT_ID" --keep-open --cwd "$HERE" \
  --env NIGHTLY_ENV --env NIGHTLY_CONFIG --env NIGHTLY_LOCK --env NIGHTLY_LOG_DIR \
  -- "$PY" "$HERE/nightly.py" "$@"
rc=$?
[[ $rc -eq 0 ]] || fail "rex new failed ($rc). Nothing done."

echo "$(ts) Night started in Rex session $NIGHT_ID"
echo "  watch: rex capture -s $NIGHT_ID --trim"
echo "  wait:  rex wait -s $NIGHT_ID"
echo "  logs:  $LOG_DIR/$NIGHT_ID.log"
exit 0
