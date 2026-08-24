#!/bin/bash
# One-command update: laptop source -> Arduino UNO Q.
#
#   bash deploy-to-unoq.sh            # sync, test on the board, restart
#   bash deploy-to-unoq.sh --no-test  # skip the suite (not advised)
#   bash deploy-to-unoq.sh --rollback # restore the previous code and DB
#
# The bot runs ONLY on the board; this script never starts it on the laptop.
# Secrets travel over USB/ADB, never the network: .env is not touched here at
# all, it already lives on the board with mode 600.
set -uo pipefail

ADB="${ADB:-C:/Users/you/AppData/Local/Arduino15/internal/arduino_adb_32.0.0_e5bb3b079d590cb7/adb.exe}"
APP=/home/arduino/team-telegram-bot
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAGE="${TMPDIR:-/tmp}/unoq-deploy-$$"
export MSYS_NO_PATHCONV=1

die() { echo "ERROR: $*" >&2; exit 1; }
on_board() { "$ADB" shell "$@" 2>&1 | tr -d '\r'; }

[ -x "$ADB" ] || die "adb not found at $ADB (override with ADB=...)"
"$ADB" get-state >/dev/null 2>&1 || die "board not connected over ADB"

# --- rollback ---------------------------------------------------------------
if [ "${1:-}" = "--rollback" ]; then
  echo "== Rolling back to the previous release =="
  on_board "cd $APP && test -d .prev || { echo 'no .prev snapshot to roll back to'; exit 1; }"
  on_board "cd $APP && pkill -f '$APP/[.]venv/bin/python'; sleep 3
            cp -r .prev/*.py .prev/handlers . 2>/dev/null
            LATEST=\$(ls -1t bot.db.bak-* 2>/dev/null | head -1)
            [ -n \"\$LATEST\" ] && cp \"\$LATEST\" bot.db && echo \"restored DB from \$LATEST\"
            setsid nohup ./run-bot.sh >> logs/console.log 2>&1 < /dev/null &
            sleep 20
            tail -6 logs/bot.log"
  exit 0
fi

# --- stage ------------------------------------------------------------------
echo "== Staging from $SRC =="
rm -rf "$STAGE"; mkdir -p "$STAGE"
cd "$SRC" || die "cannot enter $SRC"
cp -r *.py requirements.txt README.md handlers tests "$STAGE"/ 2>/dev/null
find "$STAGE" -type d \( -name '__pycache__' -o -name '.pytest_cache' \) -prune -exec rm -rf {} + 2>/dev/null
echo "   $(find "$STAGE" -name '*.py' | wc -l) python files staged (no .env, no bot.db, no .venv)"

# --- snapshot the running release so --rollback has somewhere to go ----------
echo "== Snapshotting current release on the board =="
on_board "cd $APP && rm -rf .prev && mkdir -p .prev && cp -r *.py handlers .prev/ 2>/dev/null; echo '   snapshot taken'"

# --- push -------------------------------------------------------------------
# adb is a Windows binary and MSYS_NO_PATHCONV stops the shell rewriting paths
# for it, so the local side has to be handed over as a Windows path.
if command -v cygpath >/dev/null 2>&1; then
  STAGE_WIN="$(cygpath -m "$STAGE")"
else
  STAGE_WIN="$STAGE"
fi

echo "== Pushing =="
PUSH_OUT="$("$ADB" push "$STAGE_WIN/." "$APP/" 2>&1 | tr -d '\r')"
echo "$PUSH_OUT" | tail -1
rm -rf "$STAGE"
# A failed push must stop here: otherwise the suite and the restart both run
# against the previous release and report a success that never shipped.
case "$PUSH_OUT" in
  *"files pushed"*) ;;
  *) die "push failed — the running bot was left untouched";;
esac

# --- test on the board, not the laptop --------------------------------------
if [ "${1:-}" != "--no-test" ]; then
  echo "== Tests (on the board) =="
  RESULT=$(on_board "cd $APP && .venv/bin/python -m pytest -q 2>&1 | tail -3")
  echo "$RESULT"
  case "$RESULT" in
    *failed*|*error*|*ERROR*)
      echo
      echo "Tests failed — the running bot was left untouched."
      echo "Fix, re-run, or: bash deploy-to-unoq.sh --rollback"
      exit 1;;
  esac
fi

# --- restart ----------------------------------------------------------------
echo "== Restarting (backing up the DB first) =="
# The [.] stops pkill matching its own command line and killing this shell.
on_board "cd $APP && cp bot.db bot.db.bak-\$(date +%Y%m%d-%H%M%S)
          ls -1t bot.db.bak-* | tail -n +6 | xargs -r rm --   # keep 5 backups
          pkill -f '$APP/[.]venv/bin/python'
          # Wait for it to actually exit. A fixed sleep races the graceful
          # shutdown, which still holds the flock — the new instance would then
          # be refused and the deploy would leave nothing running.
          for i in \$(seq 1 40); do
            pgrep -f '$APP/[.]venv/bin/python' >/dev/null || break
            sleep 1
          done
          pgrep -f '$APP/[.]venv/bin/python' >/dev/null && echo 'WARNING: old process still alive'
          setsid nohup ./run-bot.sh >> logs/console.log 2>&1 < /dev/null &
          sleep 22
          ps -eo pid,etime,cmd | grep '$APP/[.]venv' | grep -v grep || echo 'NOT RUNNING'
          echo '--- log ---'
          tail -8 logs/bot.log"
