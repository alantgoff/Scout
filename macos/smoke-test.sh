#!/usr/bin/env bash
# Install dist/Scout.dmg the way a person would, open it, and check that it
# serves, seeds, and leaves nothing running or modified. For CI: it uses the
# real /Applications and home folder, so it refuses to run anywhere else.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "${CI:-}" == "true" ]] || { echo "CI only: this writes to /Applications and ~/.scout." >&2; exit 1; }

LOG="$HOME/Library/Logs/Scout/server.log"
WORK="$HOME/Library/Application Support/Scout"
finish() { screencapture -x dist/screen.png || true; cp "$LOG" dist/server.log 2>/dev/null || true; }
trap finish EXIT
fail() { echo "✗ $*" >&2; cat "$LOG" >&2 || true; exit 1; }

hdiutil attach -quiet -nobrowse -mountpoint /tmp/scout-dmg dist/Scout.dmg
ditto /tmp/scout-dmg/Scout.app /Applications/Scout.app
hdiutil detach -quiet /tmp/scout-dmg
# As if downloaded with a browser, then allowed with Open Anyway.
xattr -r -w com.apple.quarantine "00c1;$(printf %x "$(date +%s)");Safari;" /Applications/Scout.app

open_and_wait() {
  open /Applications/Scout.app
  for _ in $(seq 1 180); do
    PORT=$(pgrep -fl 'streamlit run' | sed -n 's/.*--server.port \([0-9]*\).*/\1/p' | head -1) || true
    if [[ -n "$PORT" ]] && curl -fs "http://127.0.0.1:$PORT/_stcore/health" >/dev/null; then return; fi
    sleep 1
  done
  fail "Scout never answered"
}
quit() {
  osascript -e 'tell application "Scout" to quit' || pkill -x Scout
  for _ in $(seq 1 20); do pgrep -f 'streamlit run' >/dev/null || return 0; sleep 1; done
  fail "the server outlived the app"
}

SECONDS=0
open_and_wait
echo "✓ first launch answered after ${SECONDS}s on port $PORT"
sleep 25
screencapture -x dist/first-launch.png || true
sips -Z 1100 -s format jpeg -s formatOptions 55 dist/first-launch.png --out /tmp/s.jpg >/dev/null && { echo SHOT-BEGIN; base64 -i /tmp/s.jpg | fold -w 1000; echo SHOT-END; }
[[ $(sqlite3 "$HOME/.scout/scout.db" 'select count(*) from leads') -gt 0 ]] || fail "no sample startups"
grep -q Traceback "$LOG" && fail "an error was logged"
quit
echo "✓ quitting stops the server"

echo "# mine" >> "$WORK/.env"
SECONDS=0
open_and_wait
echo "✓ second launch answered after ${SECONDS}s"
grep -q "# mine" "$WORK/.env" || fail ".env was overwritten"
pkill -9 -x Scout
for _ in $(seq 1 20); do pgrep -f 'streamlit run' >/dev/null || break; sleep 1; done
pgrep -f 'streamlit run' >/dev/null && fail "a force quit left the server running"
echo "✓ a force quit stops the server"

codesign --verify --deep --strict /Applications/Scout.app || fail "running the app changed the bundle"
echo "✓ the bundle is untouched"
