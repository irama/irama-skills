#!/usr/bin/env bash
# Install, or remove, the launchd agent that runs the conductor loop (loop.py) every 60 s.
#
#   install-loop.sh [--dry-run]               install and load
#   install-loop.sh --uninstall [--dry-run]   unload and delete
#
# Install resolves the absolute paths of claude and python3 from the current shell, because
# launchd gives the loop no login-shell PATH. It writes them, and this shell's PATH, into
# ~/Library/LaunchAgents/org.<user>.conductor-loop.plist (StartInterval 60, RunAtLoad true,
# AbandonProcessGroup true so the supervisors a tick starts outlive the tick) and loads it.
# --dry-run prints the plist and writes nothing. The plist holds no secret.
set -euo pipefail

LABEL="org.$(id -un).conductor-loop"   # resolved at run time: no user name in the repo
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/conductor-loop.log"
ASSETS="$(cd "$(dirname "$0")" && pwd -P)"

mode=install dry=0
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) mode=uninstall ;;
    --dry-run) dry=1 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$mode" = uninstall ]; then
  if [ "$dry" = 1 ]; then
    echo "would unload $LABEL and delete $PLIST"
    exit 0
  fi
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "removed $LABEL. The log and ~/.claude/state/programmes are kept."
  exit 0
fi

claude_bin=$(command -v claude) || { echo "claude is not on PATH" >&2; exit 1; }
python_bin=$(command -v python3) || { echo "python3 is not on PATH" >&2; exit 1; }

# ponytail: paths go into the plist unescaped; a path holding & or < breaks the XML.
plist_body=$(cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$python_bin</string>
    <string>$ASSETS/loop.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$PATH</string>
    <key>CONDUCTOR_CLAUDE_BIN</key><string>$claude_bin</string>
  </dict>
  <key>StartInterval</key><integer>60</integer>
  <key>RunAtLoad</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF
)

if [ "$dry" = 1 ]; then
  printf '# %s\n%s\n' "$PLIST" "$plist_body"
  exit 0
fi

mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
printf '%s\n' "$plist_body" >"$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout returns before the service is gone; a bootstrap that races it can fail with
# "Bootstrap failed: 5: Input/output error". Poll (bounded) until it is really unloaded.
wait_tries=0
while [ "$wait_tries" -lt 10 ] && launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; do
  wait_tries=$((wait_tries + 1))
  sleep 0.5
done
boot_tries=0
until launchctl bootstrap "gui/$(id -u)" "$PLIST"; do
  boot_tries=$((boot_tries + 1))
  [ "$boot_tries" -lt 3 ] || {
    echo "launchctl bootstrap failed 3 times for $LABEL; check: launchctl print gui/$(id -u)/$LABEL" >&2
    exit 1
  }
  sleep 1
done
echo "loaded $LABEL. Log: $LOG. Remove with: $0 --uninstall"
