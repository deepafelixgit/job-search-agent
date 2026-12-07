#!/bin/sh
# Double-click this file in Finder to start the web app and open it in your browser.
# If the app is already running (perhaps with older code), that copy is stopped first, so the app
# always runs the latest code. A background Claude Code run that is writing applications keeps going.
# "Already running" means any Python program from this folder holding the app's address (port 5055),
# however it was started (app.py, or "python -c 'import app ...'").
cd "$(dirname "$0")" || exit 1
HERE="$(pwd -P)"
for pid in $(lsof -ti tcp:5055 -sTCP:LISTEN 2>/dev/null); do
  dir="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')"
  if ps -p "$pid" -o command= | grep -qi "python" && [ "$dir" = "$HERE" ]; then
    echo "Stopping the app that was already running (process $pid)..."
    kill "$pid"
  fi
done
sleep 1
if lsof -ti tcp:5055 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Another program is using the app's address (port 5055), so the app can't start."
  echo "Close that program (or restart the Mac) and double-click Start Job Agent again."
  read -r -p "Press Return to close this window." _
  exit 1
fi
./.venv/bin/python app.py
