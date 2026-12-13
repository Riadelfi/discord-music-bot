<div align="center">

<img src="assets/banner.png" alt="Discord Music Bot Banner" width="100%" />

# 🎵 Discord Music Bot

**A lightweight, self-hosted Discord slash-command bot for YouTube playback, local audio uploads, timestamp seeking, and voice channel utilities.**

[![Latest Release](https://img.shields.io/github/v/release/Riadelfi/discord-music-bot?style=for-the-badge&color=5865F2)](https://github.com/Riadelfi/discord-music-bot/releases/latest)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![discord.py 2.7+](https://img.shields.io/badge/discord.py-2.7%2B-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-Audio%20Engine-007808?style=for-the-badge&logo=ffmpeg&logoColor=white)](https://ffmpeg.org/)
[![yt-dlp](https://img.shields.io/badge/yt--dlp-YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white)](https://github.com/yt-dlp/yt-dlp)
[![License: MIT](https://img.shields.io/badge/License-MIT-F7DF1E?style=for-the-badge)](LICENSE)

[Features](#-features) • [Commands](#-commands) • [Quick Start](#-quick-start) • [24/7 Cloud Hosting](#-247-linux--google-cloud-hosting) • [Configuration](#-configuration) • [Troubleshooting](#-troubleshooting)

</div>

---

## ✨ Features

- **🎬 YouTube & Search Playback** — Paste a YouTube link, direct audio URL, or just type a song name to search and play immediately.
- **📁 Audio File Uploads** — Upload `MP3`, `WAV`, `FLAC`, `OGG`, `OPUS`, `M4A`, `AAC`, `WEBM`, and more directly in Discord. Files are cached locally so they never expire mid-queue.
- **⏪ Smart Rewind & Seek** — Jump to exact timestamps (`1:30`, `45`, `0`) or jump relative to the current time (`-15`, `+30`, `-1:00`).
- **📋 Live Queue & Progress Bar** — View the currently playing track with a visual progress bar, queue length, loop state, and requester info.
- **🔊 Full Playback Controls** — Pause, resume, skip, volume (`0–200%`), and track/queue looping across multiple servers simultaneously.
- **🛠️ Voice Utilities** — Built-in `/kickvoice` and `/rejoin` commands with instant chat-based `stop` cancellation.
- **☁️ Ready for 24/7 Hosting** — Includes one-click Windows batch scripts (`setup.bat` / `start.bat`) and an automated Linux `systemd` installer (`setup_linux.sh`).

---

## 🎮 Commands

### 🎵 Music

| Command | Arguments | Description |
| :--- | :--- | :--- |
| `/play` | `url` *(or)* `file` | Play a YouTube URL, song search query, direct audio link, or uploaded audio file |
| `/pause` | — | Pause the current track |
| `/resume` | — | Resume paused playback |
| `/skip` | — | Skip the current track |
| `/rewind` | `time` | Jump to a timestamp (`1:30`, `45`, `0`) or relative offset (`-15`, `+30`, `-1:00`) |
| `/queue` | — | Show the current track's progress bar and upcoming queue |
| `/volume` | `percent` (`0–200`) | Adjust playback volume (`100` = original loudness) |
| `/loop` | `mode` | Repeat `Off`, `Current track`, or `Whole queue` |
| `/stop` | — | Stop playback, clear the queue, and cancel any active voice kick/rejoin |
| `/leave` | — | Disconnect the bot from the voice channel |

### 🎙️ Voice Utilities

| Command | Arguments | Description |
| :--- | :--- | :--- |
| `/kickvoice` | `member` | Continuously disconnect the tagged member whenever they join a voice channel |
| `/rejoin` | `[seconds]` `[duration]` `[channel]` `[member]` | Continuously leave and rejoin a voice channel at the specified interval (`0.5–60s`) |

> **Tip:** Type **`stop`** (or **`стоп`**) in any text channel—or run **`/stop`**—to immediately cancel active `/kickvoice` and `/rejoin` loops.

---

## 🚀 Quick Start

### Prerequisites

- **Python 3.10+**
- **FFmpeg + `ffprobe`** installed and on your system `PATH`
- A **Discord Bot Token** from the [Discord Developer Portal](https://discord.com/developers/applications)

### 1. Configure Discord Bot Permissions

Invite your bot with scopes **`bot`** and **`applications.commands`**, and grant these permissions:

- `View Channels`
- `Send Messages`
- `Embed Links`
- `Connect` & `Speak`
- `Move Members` *(required for `/kickvoice`)*

*(Optional)* Enable **Message Content Intent** under **Bot → Privileged Gateway Intents** so typing `stop` in chat stops active voice loops.

### 2. Install & Run (Windows)

First, install FFmpeg if you don't already have it:

```powershell
winget install --id Gyan.FFmpeg -e
```

#### Option A — Download Release ZIP *(No Git required)*
1. Download the latest **`discord-music-bot-v*.zip`** from the [Releases page](https://github.com/Riadelfi/discord-music-bot/releases/latest).
2. Extract the ZIP folder anywhere on your PC.
3. Double-click **`setup.bat`** to install dependencies and create `.env`.
4. Open **`.env`**, paste your `DISCORD_TOKEN`, and double-click **`start.bat`**.

#### Option B — Clone with Git
```powershell
git clone https://github.com/Riadelfi/discord-music-bot.git
cd discord-music-bot
.\setup.bat
```

Open the newly created `.env` file, paste your `DISCORD_TOKEN`, and start the bot:

```powershell
.\start.bat
```

---

## ☁️ 24/7 Linux / Google Cloud Hosting

Run the included [`setup_linux.sh`](setup_linux.sh) script on any Debian/Ubuntu VPS (such as a Google Cloud Always Free `e2-micro` VM) to install Python, FFmpeg, dependencies, and register an auto-restarting `systemd` service:

```bash
git clone https://github.com/Riadelfi/discord-music-bot.git
cd discord-music-bot
cp .env.example .env
nano .env   # Add your DISCORD_TOKEN

chmod +x setup_linux.sh
./setup_linux.sh
```

Manage the background service anytime:

```bash
sudo systemctl status discord-music-bot   # Check status
journalctl -u discord-music-bot -f        # View live logs
sudo systemctl restart discord-music-bot  # Restart bot
```

---

## ⚙️ Configuration

Copy [`.env.example`](.env.example) to `.env` and customize any option:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DISCORD_TOKEN` | *(required)* | Your Discord bot token |
| `DEV_GUILD_ID` | *(unset)* | Optional server ID for instant dev command sync; leave unset for global sync across all servers |
| `DEFAULT_VOLUME` | `50` | Starting playback volume percentage (`0–200`) |
| `MAX_QUEUE` | `100` | Maximum queued tracks per server |
| `MAX_TRACK_MINUTES` | `180` | Maximum allowed track length in minutes |
| `MAX_UPLOAD_MB` | `100` | Maximum uploaded file size in MB |
| `IDLE_TIMEOUT_SECONDS` | `300` | Seconds of empty queue before auto-disconnect |
| `EMPTY_CHANNEL_TIMEOUT_SECONDS` | `60` | Seconds alone in a voice channel before auto-disconnect |
| `FFMPEG_PATH` / `FFPROBE_PATH` | `ffmpeg` / `ffprobe` | Custom binary paths if not on `PATH` |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

---

## 🔧 Troubleshooting

<details>
<summary><b>YouTube playback fails or returns an error</b></summary>

YouTube regularly updates its streaming endpoints. Update `yt-dlp` and restart the bot:

```bash
# Windows
.\.venv\Scripts\python.exe -m pip install -U yt-dlp

# Linux
./.venv/bin/pip install -U yt-dlp && sudo systemctl restart discord-music-bot
```
</details>

<details>
<summary><b>Slash commands don't appear in a server</b></summary>

- Make sure the bot was invited with both `bot` and `applications.commands` scopes.
- Leave `DEV_GUILD_ID` commented out in `.env` so commands sync globally to all servers.
- Press `Ctrl + R` in Discord to refresh cached global commands.
</details>

<details>
<summary><b>Bot joins voice channel but produces no audio</b></summary>

Reinstall voice & DAVE encryption dependencies and confirm `ffmpeg -version` works:

```bash
pip install -U "discord.py[voice]" davey
```
</details>

---

## 📄 License

Distributed under the **MIT License**. See [`LICENSE`](LICENSE) for more information.
