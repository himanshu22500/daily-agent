#!/usr/bin/env bash
# Keep the WhatsApp daemon (#174) running on the Mac: whatsapp/server.js,
# started at login and again if it stops. Run by `daily-agent messages
# connect whatsapp` after the QR scan; safe to run again.
#
# Logs:      digests/whatsapp.{out,err}.log
# Uninstall: launchctl unload ~/Library/LaunchAgents/com.daily-agent.whatsapp.plist
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
LABEL="com.daily-agent.whatsapp"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
NODE="$(command -v node || true)"
TOKEN="$(grep '^DAILY_AGENT_WHATSAPP_TOKEN=' "$PROJECT_DIR/.env" | cut -d= -f2- | tr -d "'\"")"

if [ -z "$NODE" ]; then echo "node isn't on PATH." >&2; exit 1; fi
if [ -z "$TOKEN" ]; then echo "No DAILY_AGENT_WHATSAPP_TOKEN in $PROJECT_DIR/.env." >&2; exit 1; fi
mkdir -p "$HOME/Library/LaunchAgents" "$PROJECT_DIR/digests"

cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$NODE</string><string>$PROJECT_DIR/whatsapp/server.js</string></array>
  <key>WorkingDirectory</key><string>$PROJECT_DIR/whatsapp</string>
  <key>EnvironmentVariables</key>
  <dict><key>DAILY_AGENT_WHATSAPP_TOKEN</key><string>$TOKEN</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$PROJECT_DIR/digests/whatsapp.out.log</string>
  <key>StandardErrorPath</key><string>$PROJECT_DIR/digests/whatsapp.err.log</string>
</dict>
</plist>
PLIST_EOF
chmod 600 "$PLIST"  # it holds the token
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "Installed $LABEL (logs in $PROJECT_DIR/digests/whatsapp.*.log)."
