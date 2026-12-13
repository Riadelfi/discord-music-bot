#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_USER="$(whoami)"
SERVICE_NAME="discord-music-bot"

echo "==> Installing system dependencies (Python, FFmpeg, Opus)..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip ffmpeg libopus0

echo "==> Creating Python virtual environment..."
cd "$APP_DIR"
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

if [ ! -f "$APP_DIR/.env" ]; then
  echo "WARNING: .env file not found in $APP_DIR!"
  echo "Upload your .env file to $APP_DIR and then run: sudo systemctl restart $SERVICE_NAME"
fi

echo "==> Creating systemd service ($SERVICE_NAME)..."
sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" > /dev/null <<EOF
[Unit]
Description=Discord Music Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${APP_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/.venv/bin/python ${APP_DIR}/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

echo "==> Enabling and starting $SERVICE_NAME..."
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"

echo ""
echo "Done! Your bot is now running 24/7 in the background."
echo "Useful commands:"
echo "  Check status:  sudo systemctl status $SERVICE_NAME"
echo "  View logs:     journalctl -u $SERVICE_NAME -f"
echo "  Restart bot:   sudo systemctl restart $SERVICE_NAME"
echo "  Stop bot:      sudo systemctl stop $SERVICE_NAME"
