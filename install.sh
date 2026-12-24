#!/usr/bin/env bash
# Installs (or updates) plex-sequential-streaming the same way Sonarr/Radarr are installed:
#   app in /opt/plex-sequential-streaming, data+config in /var/lib/plex-sequential-streaming,
#   systemd unit "plex-sequential-streaming".
# Safe to re-run: it updates the code and restarts the service.
#
# Usage:  sudo ./install.sh
#   PSS_USER   user the service runs as   (default: the user who ran sudo)
#   PSS_GROUP  group the service runs as  (default: "media" if it exists, else PSS_USER's group)
#   e.g.    sudo PSS_USER=plex PSS_GROUP=media ./install.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run with sudo"; exit 1; }

NAME=plex-sequential-streaming
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP=/opt/$NAME
DATA=/var/lib/$NAME
RUN_USER=${PSS_USER:-${SUDO_USER:-}}
[ -n "$RUN_USER" ] && [ "$RUN_USER" != root ] || { echo "Set PSS_USER to the user the service should run as"; exit 1; }
id "$RUN_USER" >/dev/null 2>&1 || { echo "User $RUN_USER does not exist"; exit 1; }
if [ -n "${PSS_GROUP:-}" ]; then RUN_GROUP=$PSS_GROUP
elif getent group media >/dev/null; then RUN_GROUP=media
else RUN_GROUP=$(id -gn "$RUN_USER"); fi
# render/video give ffmpeg access to the GPU for VAAPI; only add the ones that exist
EXTRA_GROUPS=$(for g in render video; do getent group "$g" >/dev/null && printf '%s ' "$g"; done)

command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || echo "WARNING: ffmpeg/ffprobe not found in PATH (needed for the browser player)"

# ---- install / update app code ----
mkdir -p "$APP" "$DATA"
rm -rf "$APP/plex_sequential_streaming" "$APP/static"
cp -a "$SRC/plex_sequential_streaming" "$SRC/static" \
      "$SRC/requirements.txt" "$SRC/config.env.example" "$SRC/README.md" "$APP/"
find "$APP/plex_sequential_streaming" -name __pycache__ -prune -exec rm -rf {} +
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/python" -m pip install -q --upgrade pip
"$APP/venv/bin/python" -m pip install -q -r "$APP/requirements.txt"
if [ ! -f "$DATA/config.env" ]; then
  install -m 600 "$SRC/config.env.example" "$DATA/config.env"
  echo "NOTE: created $DATA/config.env from the example. Fill in the qBittorrent/Sonarr/Radarr settings."
fi
chown -R "$RUN_USER:$RUN_GROUP" "$APP" "$DATA"
chmod 600 "$DATA/config.env"

cat > /etc/systemd/system/$NAME.service <<UNIT
[Unit]
Description=Plex Sequential Streaming Daemon
After=syslog.target network-online.target plexmediaserver.service
Wants=network-online.target
[Service]
User=$RUN_USER
Group=$RUN_GROUP
SupplementaryGroups=$EXTRA_GROUPS
UMask=0002
Type=simple
WorkingDirectory=$APP
EnvironmentFile=$DATA/config.env
ExecStart=$APP/venv/bin/python -m plex_sequential_streaming
TimeoutStopSec=20
KillMode=mixed
Restart=on-failure
[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable $NAME
systemctl restart $NAME
sleep 3
systemctl --no-pager status $NAME | head -5
PORT=$(grep -oP '^PSS_PORT=\K\d+' "$DATA/config.env" || echo 8282)
echo "Open http://$(hostname -I | awk '{print $1}'):$PORT"
