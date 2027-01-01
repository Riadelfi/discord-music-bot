#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE_NAME="discord-music-bot"

cd "$APP_DIR"
echo "==> Pulling latest changes from GitHub..."
git pull --ff-only

echo "==> Updating Python dependencies and yt-dlp..."
"$APP_DIR/.venv/bin/pip" install -U -r requirements.txt yt-dlp

echo "==> Restarting $SERVICE_NAME..."
sudo systemctl restart "$SERVICE_NAME"
sudo systemctl status "$SERVICE_NAME" --no-pager -l
