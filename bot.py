"""Discord audio-file music bot.

Main use case:
    /play url:<YouTube link, search query, or audio URL>
    /play file:<attach an audio file>

The bot downloads audio/attachments into a temporary cache immediately, so
queued files do not depend on expiring CDN attachment URLs.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
DEV_GUILD_ID = os.getenv("DEV_GUILD_ID")
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "ffmpeg")
FFPROBE_PATH = os.getenv("FFPROBE_PATH", "ffprobe")
MAX_QUEUE = int(os.getenv("MAX_QUEUE", "100"))
MAX_TRACK_MINUTES = int(os.getenv("MAX_TRACK_MINUTES", "180"))
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))
IDLE_TIMEOUT = int(os.getenv("IDLE_TIMEOUT_SECONDS", "300"))
EMPTY_CHANNEL_TIMEOUT = int(os.getenv("EMPTY_CHANNEL_TIMEOUT_SECONDS", "60"))
DEFAULT_VOLUME = int(os.getenv("DEFAULT_VOLUME", "50"))
YTDLP_COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "").strip()

AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".m4a", ".aac",
    ".wma", ".webm", ".mka", ".aiff", ".aif",
}
PROTOCOL_WHITELIST = "http,https,tcp,tls,crypto"
REMOTE_FFMPEG_BEFORE = (
    f"-protocol_whitelist {PROTOCOL_WHITELIST} "
    "-reconnect 1 -reconnect_streaming 1 -reconnect_delay_max 5"
)
FFMPEG_OPTIONS = "-vn"

CACHE_DIR = Path(tempfile.gettempdir()) / "discord_audio_bot"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("musicbot")


class TrackError(Exception):
    """A problem with a requested track that is safe to show to the user."""


class LoopMode(str, Enum):
    OFF = "off"
    TRACK = "track"
    QUEUE = "queue"


@dataclass(slots=True)
class Track:
    source: str
    title: str
    duration: Optional[float]
    requester: discord.Member
    is_remote: bool
    temporary_file: Optional[Path] = None
    announced: bool = False

    def cleanup(self) -> None:
        if self.temporary_file is None:
            return
        try:
            self.temporary_file.unlink(missing_ok=True)
        except OSError:
            log.warning("Could not delete temporary audio file %s", self.temporary_file)
        self.temporary_file = None


@dataclass(slots=True)
class ProbeResult:
    duration: Optional[float]
    title: Optional[str]


def fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def parse_timestamp(raw: str, current_pos: float) -> float:
    """Parse an absolute timestamp (e.g. '1:30', '45', '1:02:15') or relative offset ('-15', '+30', '-1:00')."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty time value.")

    sign = 0
    if text[0] == "+":
        sign = 1
        text = text[1:].strip()
    elif text[0] == "-":
        sign = -1
        text = text[1:].strip()

    if not text:
        raise ValueError("Missing time after sign.")

    if ":" in text:
        parts = text.split(":")
        if len(parts) not in (2, 3):
            raise ValueError("Use MM:SS or HH:MM:SS format.")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            raise ValueError("Invalid numbers in timestamp.") from None
        if any(n < 0 for n in nums):
            raise ValueError("Timestamp parts cannot be negative.")
        if len(nums) == 2:
            minutes, secs = nums
            if secs >= 60:
                raise ValueError("Seconds must be less than 60 in MM:SS format.")
            amount = minutes * 60 + secs
        else:
            hours, minutes, secs = nums
            if minutes >= 60 or secs >= 60:
                raise ValueError("Minutes and seconds must be less than 60 in HH:MM:SS format.")
            amount = hours * 3600 + minutes * 60 + secs
    else:
        try:
            amount = float(text)
        except ValueError:
            raise ValueError("Use seconds (e.g. 45, -15, +30) or MM:SS (e.g. 1:30).") from None
        if amount < 0:
            raise ValueError("Invalid time value.")

    if sign != 0:
        return max(0.0, current_pos + sign * amount)
    return max(0.0, amount)


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def track_embed(heading: str, track: Track, footer: Optional[str] = None) -> discord.Embed:
    title = discord.utils.escape_markdown(shorten(track.title, 100))
    embed = discord.Embed(title=heading, description=f"**{title}**", color=discord.Color.blurple())
    embed.add_field(name="Duration", value=fmt_time(track.duration))
    embed.add_field(name="Requested by", value=track.requester.mention)
    if footer:
        embed.set_footer(text=footer)
    return embed


def humans_in(channel: discord.abc.Connectable) -> int:
    return sum(1 for member in channel.members if not member.bot)  # type: ignore[attr-defined]


def cleanup_tracks(tracks) -> None:
    for track in tracks:
        track.cleanup()


async def probe_audio(source: str, *, is_remote: bool) -> ProbeResult:
    """Validate that source contains audio and read duration/title using ffprobe."""
    args = [FFPROBE_PATH, "-v", "error"]
    if is_remote:
        args += ["-protocol_whitelist", PROTOCOL_WHITELIST]
    args += ["-print_format", "json", "-show_format", "-show_streams", "-i", source]

    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise TrackError("ffprobe isn't installed on the bot's host.") from None

    try:
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TrackError("Timed out while reading that audio file.") from None

    if proc.returncode != 0:
        raise TrackError("That doesn't look like a valid audio file.")

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        raise TrackError("I couldn't read that file's metadata.") from None

    if not any(stream.get("codec_type") == "audio" for stream in data.get("streams", [])):
        raise TrackError("That file has no audio stream.")

    fmt = data.get("format", {})
    try:
        duration: Optional[float] = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None

    tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    title = tags.get("title")
    if title and tags.get("artist"):
        title = f"{tags['artist']} – {title}"
    return ProbeResult(duration=duration, title=title)


async def save_attachment(file: discord.Attachment) -> Path:
    """Save a Discord attachment now rather than relying on its CDN URL later."""
    if file.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise TrackError(f"Files larger than {MAX_UPLOAD_MB} MB aren't allowed by this bot.")

    suffix = Path(file.filename).suffix.lower()
    target = CACHE_DIR / f"{file.id}_{time.time_ns()}{suffix}"
    try:
        await file.save(target)
    except (discord.HTTPException, discord.NotFound, discord.Forbidden):
        target.unlink(missing_ok=True)
        raise TrackError("I couldn't download that attachment from Discord.") from None
    return target


def is_youtube_url(value: str) -> bool:
    try:
        host = (urlparse(value).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def _download_youtube_sync(query: str) -> tuple[Path, str, Optional[float]]:
    """Resolve a YouTube URL/search or audio link and download its best audio to the temp cache."""
    query = query.strip()
    if not query:
        raise TrackError("The audio URL or search query is empty.")

    if query.startswith(("http://", "https://")):
        target = query
    else:
        target = f"ytsearch1:{query}"

    prefix = f"yt_{time.time_ns()}"
    output_template = str(CACHE_DIR / f"{prefix}_%(id)s.%(ext)s")

    def reject_long(info, *, incomplete):
        duration = info.get("duration")
        if duration is not None and float(duration) > MAX_TRACK_MINUTES * 60:
            return f"Tracks longer than {MAX_TRACK_MINUTES} minutes aren't allowed."
        return None

    opts = {
        "format": "bestaudio/best",
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "match_filter": reject_long,
    }

    cookies_path: Optional[Path] = None
    if YTDLP_COOKIES_FILE:
        candidate = Path(YTDLP_COOKIES_FILE)
        if candidate.is_file():
            cookies_path = candidate
        else:
            log.warning("YTDLP_COOKIES_FILE is set to %s but the file does not exist.", candidate)
    else:
        default_cookies = Path(__file__).resolve().parent / "cookies.txt"
        if default_cookies.is_file():
            cookies_path = default_cookies

    if cookies_path is not None:
        opts["cookiefile"] = str(cookies_path)

    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=True)
            if info is None:
                raise TrackError("I couldn't find that YouTube track.")
            if info.get("entries") is not None:
                entries = [entry for entry in info.get("entries", []) if entry]
                if not entries:
                    raise TrackError("I couldn't find that YouTube track.")
                info = entries[0]
    except DownloadError as exc:
        message = str(exc)
        if f"Tracks longer than {MAX_TRACK_MINUTES} minutes" in message:
            raise TrackError(f"Tracks longer than {MAX_TRACK_MINUTES} minutes aren't allowed.") from None
        if "Sign in to confirm" in message or "not a bot" in message.lower():
            log.warning("YouTube bot-check triggered on this server IP. Add cookies.txt (or YTDLP_COOKIES_FILE) to resolve.")
            raise TrackError(
                "YouTube blocked this server's IP with a bot check. "
                "Add a `cookies.txt` file on the server or upload an MP3 instead."
            ) from None
        raise TrackError(
            "YouTube couldn't provide that track. Try another video, update yt-dlp, "
            "or use an uploaded MP3 instead."
        ) from None

    files = [
        path for path in CACHE_DIR.glob(f"{prefix}_*")
        if path.is_file() and path.suffix not in {".part", ".ytdl"}
    ]
    if not files:
        raise TrackError("The YouTube download finished, but I couldn't locate the audio file.")

    path = max(files, key=lambda item: item.stat().st_size)
    title = str(info.get("title") or "YouTube track")
    duration_raw = info.get("duration")
    try:
        duration = float(duration_raw) if duration_raw is not None else None
    except (TypeError, ValueError):
        duration = None
    return path, title, duration


async def download_youtube(query: str) -> tuple[Path, str, Optional[float]]:
    try:
        return await asyncio.to_thread(_download_youtube_sync, query)
    except TrackError:
        raise
    except Exception:
        log.exception("Unexpected YouTube download error")
        raise TrackError("Something went wrong while downloading that YouTube track.") from None


class GuildPlayer:
    def __init__(self, cog: "Music", guild: discord.Guild) -> None:
        self.cog = cog
        self.guild = guild
        self.queue: deque[Track] = deque()
        self.current: Optional[Track] = None
        self.source: Optional[discord.PCMVolumeTransformer] = None
        self.volume = DEFAULT_VOLUME / 100
        self.loop_mode = LoopMode.OFF
        self.text_channel: Optional[discord.abc.Messageable] = None

        self._wakeup = asyncio.Event()
        self._track_done = asyncio.Event()
        self._skip_flag = False
        self._seek_to: Optional[float] = None
        self._last_played: Optional[Track] = None
        self._elapsed = 0.0
        self._resumed_at: Optional[float] = None
        self.task = asyncio.create_task(self._run())

    def add(self, track: Track) -> None:
        self.queue.append(track)
        self._wakeup.set()

    def skip(self) -> bool:
        vc = self.guild.voice_client
        if vc is not None and (vc.is_playing() or vc.is_paused()):
            self._seek_to = None
            self._skip_flag = True
            vc.stop()
            return True
        return False

    def seek(self, seconds: float) -> Optional[float]:
        vc = self.guild.voice_client
        if self.current is None or vc is None or not (vc.is_playing() or vc.is_paused()):
            return None
        target = max(0.0, seconds)
        if self.current.duration is not None and self.current.duration > 1.0:
            target = min(target, max(0.0, self.current.duration - 1.0))
        self._seek_to = target
        self._skip_flag = False
        vc.stop()
        return target

    def stop(self) -> None:
        cleanup_tracks(self.queue)
        self.queue.clear()
        self.loop_mode = LoopMode.OFF
        self._seek_to = None
        vc = self.guild.voice_client
        if vc is not None and (vc.is_playing() or vc.is_paused()):
            self._skip_flag = True
            vc.stop()

    def pause(self) -> bool:
        vc = self.guild.voice_client
        if vc is not None and vc.is_playing():
            vc.pause()
            if self._resumed_at is not None:
                self._elapsed += time.monotonic() - self._resumed_at
                self._resumed_at = None
            return True
        return False

    def resume(self) -> bool:
        vc = self.guild.voice_client
        if vc is not None and vc.is_paused():
            vc.resume()
            self._resumed_at = time.monotonic()
            return True
        return False

    def set_volume(self, percent: int) -> None:
        self.volume = percent / 100
        if self.source is not None:
            self.source.volume = self.volume

    def elapsed(self) -> float:
        total = self._elapsed
        if self._resumed_at is not None:
            total += time.monotonic() - self._resumed_at
        return total

    async def notify(self, **kwargs) -> None:
        if self.text_channel is None:
            return
        try:
            await self.text_channel.send(allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        except discord.HTTPException:
            pass

    def _after(self, error: Optional[Exception]) -> None:
        if error:
            log.error("Playback error in guild %s: %s", self.guild.id, error)
        self.cog.bot.loop.call_soon_threadsafe(self._track_done.set)

    async def _next_track(self) -> Optional[Track]:
        finished, skipped = self.current, self._skip_flag
        self._skip_flag = False
        self.current = None

        if finished is not None:
            if self._seek_to is not None:
                return finished
            if self.loop_mode is LoopMode.TRACK and not skipped:
                return finished
            if self.loop_mode is LoopMode.QUEUE and not skipped:
                self.queue.append(finished)
            else:
                finished.cleanup()

        while not self.queue:
            self._wakeup.clear()
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=IDLE_TIMEOUT)
            except asyncio.TimeoutError:
                return None
        return self.queue.popleft()

    async def _run(self) -> None:
        try:
            while True:
                track = await self._next_track()
                if track is None:
                    await self.notify(content="👋 Leaving because the queue has been empty for a while.")
                    break

                vc = self.guild.voice_client
                if vc is None or not vc.is_connected():
                    track.cleanup()
                    break

                start_at = self._seek_to or 0.0
                self._seek_to = None
                before_parts: list[str] = []
                if start_at > 0:
                    before_parts.append(f"-ss {start_at:.3f}")
                if track.is_remote:
                    before_parts.append(REMOTE_FFMPEG_BEFORE)
                before_options = " ".join(before_parts) if before_parts else None
                try:
                    source = discord.PCMVolumeTransformer(
                        discord.FFmpegPCMAudio(
                            track.source,
                            executable=FFMPEG_PATH,
                            before_options=before_options,
                            options=FFMPEG_OPTIONS,
                        ),
                        volume=self.volume,
                    )
                    self.current, self.source = track, source
                    self._track_done.clear()
                    self._elapsed, self._resumed_at = start_at, time.monotonic()
                    vc.play(source, after=self._after)
                except Exception:
                    self.current, self.source = None, None
                    log.exception("Could not start playback for %r", track.title)
                    track.cleanup()
                    await self.notify(content=f"❌ Couldn't play **{shorten(track.title, 80)}**, skipping it.")
                    continue

                if track is not self._last_played and not track.announced:
                    await self.notify(embed=track_embed("▶️ Now playing", track))
                track.announced = False
                self._last_played = track
                await self._track_done.wait()
                self.source = None
                if self._resumed_at is not None:
                    self._elapsed += time.monotonic() - self._resumed_at
                    self._resumed_at = None
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Player loop crashed in guild %s", self.guild.id)
        finally:
            await self.destroy()

    async def destroy(self) -> None:
        queued = list(self.queue)
        self.queue.clear()
        current = self.current
        self.current = None

        if self.task is not asyncio.current_task():
            self.task.cancel()

        registered = self.cog.players.get(self.guild.id)
        if registered is self:
            del self.cog.players[self.guild.id]
        elif registered is not None:
            cleanup_tracks(queued)
            if current is not None:
                current.cleanup()
            return

        vc = self.guild.voice_client
        if vc is not None:
            try:
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                await vc.disconnect(force=True)
            except Exception:
                log.exception("Error while disconnecting in guild %s", self.guild.id)

        cleanup_tracks(queued)
        if current is not None:
            current.cleanup()


class Music(commands.Cog):
    def __init__(self, bot: "MusicBot") -> None:
        self.bot = bot
        self.players: dict[int, GuildPlayer] = {}
        self._connect_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def cog_unload(self) -> None:
        for player in list(self.players.values()):
            await player.destroy()

    def _get_or_create_player(self, guild: discord.Guild) -> GuildPlayer:
        player = self.players.get(guild.id)
        if player is None:
            player = GuildPlayer(self, guild)
            self.players[guild.id] = player
        return player

    async def _control_check(self, interaction: discord.Interaction) -> Optional[GuildPlayer]:
        assert interaction.guild is not None
        vc = interaction.guild.voice_client
        player = self.players.get(interaction.guild_id)  # type: ignore[arg-type]
        if player is None or vc is None:
            await interaction.response.send_message("I'm not playing anything right now.", ephemeral=True)
            return None
        user_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
        if user_channel is None or user_channel != vc.channel:
            await interaction.response.send_message(
                f"Join {vc.channel.mention} to control the music.", ephemeral=True  # type: ignore[union-attr]
            )
            return None
        return player

    @app_commands.command(name="play", description="Play a YouTube/audio URL or uploaded file")
    @app_commands.describe(
        url="YouTube link, audio URL, or song/search name, e.g. 'Daft Punk Get Lucky'",
        file="Attach an MP3/WAV/FLAC/OGG/M4A/etc.",
    )
    async def play(
        self,
        interaction: discord.Interaction,
        url: Optional[str] = None,
        file: Optional[discord.Attachment] = None,
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        assert guild is not None and isinstance(member, discord.Member)

        supplied = sum(value is not None for value in (url, file))
        if supplied != 1:
            await interaction.response.send_message(
                "Please provide exactly one source: `url` or `file`.", ephemeral=True
            )
            return

        channel = member.voice.channel if member.voice else None
        if channel is None:
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
            return
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.connect and perms.speak):
            await interaction.response.send_message(
                f"I need **View Channel**, **Connect** and **Speak** permissions in {channel.mention}.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        temp_file: Optional[Path] = None
        try:
            if url is not None:
                temp_file, title, duration = await download_youtube(url)
                source = str(temp_file)
                is_remote = False
            else:
                assert file is not None
                ext = Path(file.filename).suffix.lower()
                ctype = (file.content_type or "").lower()
                if not (ctype.startswith("audio/") or ext in AUDIO_EXTENSIONS):
                    raise TrackError(
                        "That doesn't look like an audio file. Supported: "
                        + ", ".join(sorted(e.lstrip(".") for e in AUDIO_EXTENSIONS))
                    )
                temp_file = await save_attachment(file)
                source = str(temp_file)
                fallback_title = Path(file.filename).stem
                is_remote = False
                info = await probe_audio(source, is_remote=False)
                title = info.title or fallback_title
                duration = info.duration

            if duration and duration > MAX_TRACK_MINUTES * 60:
                raise TrackError(f"Tracks longer than {MAX_TRACK_MINUTES} minutes aren't allowed.")
        except TrackError as exc:
            if temp_file is not None:
                temp_file.unlink(missing_ok=True)
            await interaction.followup.send(f"❌ {exc}")
            return

        track = Track(
            source=source,
            title=title,
            duration=duration,
            requester=member,
            is_remote=is_remote,
            temporary_file=temp_file,
        )

        async with self._connect_locks[guild.id]:
            existing = self.players.get(guild.id)
            if existing is not None and len(existing.queue) >= MAX_QUEUE:
                track.cleanup()
                await interaction.followup.send(f"❌ The queue is full ({MAX_QUEUE} tracks).")
                return

            voice_mod = self.bot.get_cog("VoiceModeration")
            if voice_mod is not None:
                voice_mod.stop_rejoin_session(guild.id)

            vc = guild.voice_client
            busy = existing is not None and (existing.current is not None or bool(existing.queue))
            if vc is not None and not vc.is_connected():
                await vc.disconnect(force=True)
                vc = None
            if vc is not None and vc.channel != channel and busy:
                track.cleanup()
                await interaction.followup.send(
                    f"❌ I'm already playing music in {vc.channel.mention}. Join that channel to add tracks."
                )
                return
            try:
                if vc is None:
                    await channel.connect(self_deaf=True)
                elif vc.channel != channel:
                    await vc.move_to(channel)
            except (asyncio.TimeoutError, discord.ClientException, discord.HTTPException) as exc:
                track.cleanup()
                log.warning("Voice connect failed in guild %s: %r", guild.id, exc)
                await interaction.followup.send("❌ I couldn't join your voice channel. Please try again.")
                return

            player = self._get_or_create_player(guild)
            player.text_channel = interaction.channel  # type: ignore[assignment]
            starting_now = player.current is None and not player.queue
            track.announced = starting_now
            player.add(track)

        embed = track_embed("▶️ Now playing" if starting_now else "➕ Added to queue", track)
        if not starting_now:
            embed.set_footer(text=f"Position #{len(player.queue)}")
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="pause", description="Pause the current track")
    async def pause(self, interaction: discord.Interaction) -> None:
        player = await self._control_check(interaction)
        if player and player.pause():
            await interaction.response.send_message("⏸️ Paused.")
        elif player:
            await interaction.response.send_message("Nothing is playing (or it's already paused).", ephemeral=True)

    @app_commands.command(name="resume", description="Resume playback")
    async def resume(self, interaction: discord.Interaction) -> None:
        player = await self._control_check(interaction)
        if player and player.resume():
            await interaction.response.send_message("▶️ Resumed.")
        elif player:
            await interaction.response.send_message("Playback isn't paused.", ephemeral=True)

    @app_commands.command(name="skip", description="Skip the current track")
    async def skip(self, interaction: discord.Interaction) -> None:
        player = await self._control_check(interaction)
        if player is None:
            return
        title = player.current.title if player.current else "the current track"
        if player.skip():
            await interaction.response.send_message(
                f"⏭️ Skipped **{discord.utils.escape_markdown(shorten(title, 80))}**."
            )
        else:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    @app_commands.command(name="rewind", description="Jump to a timestamp or rewind/forward the current song")
    @app_commands.describe(time="Timestamp (e.g. 1:30, 45, 0) or relative jump (e.g. -15, +30, -1:00)")
    async def rewind(self, interaction: discord.Interaction, time: str) -> None:
        player = await self._control_check(interaction)
        if player is None:
            return
        if player.current is None:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return

        current_pos = player.elapsed()
        try:
            target = parse_timestamp(time, current_pos)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        new_pos = player.seek(target)
        if new_pos is None:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return

        track = player.current
        if track and track.duration:
            width = 20
            pos = min(width - 1, int(min(new_pos, track.duration) / track.duration * width))
            bar = "▬" * pos + "🔘" + "▬" * (width - pos - 1)
            await interaction.response.send_message(
                f"⏪ Moved to **{fmt_time(new_pos)} / {fmt_time(track.duration)}**\n{bar}"
            )
        else:
            await interaction.response.send_message(f"⏪ Moved to **{fmt_time(new_pos)}**.")

    @app_commands.command(name="stop", description="Stop playback and clear the queue (or stop active voice kicks / rejoin)")
    async def stop(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        author = interaction.user
        stopped_kick_names: list[str] = []
        stopped_rejoin = False
        voice_mod: Optional[VoiceModeration] = self.bot.get_cog("VoiceModeration")  # type: ignore[assignment]
        if guild is not None and voice_mod is not None:
            is_privileged = (
                isinstance(author, discord.Member)
                and (
                    author.guild_permissions.administrator
                    or author.guild_permissions.move_members
                    or author.id == guild.owner_id
                )
            )
            targets = voice_mod.active_kicks.get(guild.id)
            if targets:
                for target_id, info in list(targets.items()):
                    if info.issuer_id == author.id or is_privileged:
                        del targets[target_id]
                        m = guild.get_member(target_id)
                        stopped_kick_names.append(m.mention if m else f"<@{target_id}>")
                if stopped_kick_names and not targets:
                    voice_mod.active_kicks.pop(guild.id, None)
                    voice_mod._stop_watchdog(guild.id)

            session = voice_mod.active_rejoins.get(guild.id)
            if session is not None and (session.issuer_id == author.id or is_privileged):
                voice_mod.stop_rejoin_session(guild.id)
                stopped_rejoin = True

        extra_stops: list[str] = []
        if stopped_kick_names:
            extra_stops.append(f"🛑 Stopped voice kick for {', '.join(stopped_kick_names)}.")
        if stopped_rejoin:
            extra_stops.append("🛑 Stopped constant voice rejoin.")

        player = self.players.get(interaction.guild_id)  # type: ignore[arg-type]
        vc = interaction.guild.voice_client if interaction.guild else None
        has_player = player is not None and vc is not None and (vc.is_playing() or vc.is_paused() or player.queue)

        if has_player:
            user_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
            if user_channel == vc.channel:  # type: ignore[union-attr]
                player.stop()  # type: ignore[union-attr]
                if extra_stops:
                    await interaction.response.send_message(
                        f"⏹️ Stopped playback and cleared queue.\n" + "\n".join(extra_stops)
                    )
                else:
                    await interaction.response.send_message("⏹️ Stopped and cleared the queue.")
                return

        if extra_stops:
            await interaction.response.send_message("\n".join(extra_stops))
            return

        if player is None or vc is None:
            await interaction.response.send_message("I'm not playing anything right now.", ephemeral=True)
            return

        user_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
        if user_channel is None or user_channel != vc.channel:
            await interaction.response.send_message(
                f"Join {vc.channel.mention} to control the music.", ephemeral=True  # type: ignore[union-attr]
            )
            return
        player.stop()
        await interaction.response.send_message("⏹️ Stopped and cleared the queue.")

    @app_commands.command(name="leave", description="Disconnect the bot from the voice channel")
    async def leave(self, interaction: discord.Interaction) -> None:
        player = await self._control_check(interaction)
        if player is None:
            return
        await interaction.response.send_message("👋 Bye!")
        await player.destroy()

    @app_commands.command(name="volume", description="Set playback volume (0-200%)")
    @app_commands.describe(percent="0 to 200; 100 = original loudness")
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int, 0, 200]) -> None:
        player = await self._control_check(interaction)
        if player is None:
            return
        player.set_volume(percent)
        await interaction.response.send_message(f"🔊 Volume set to **{percent}%**.")

    @app_commands.command(name="loop", description="Repeat the current track or the whole queue")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Off", value="off"),
        app_commands.Choice(name="Current track", value="track"),
        app_commands.Choice(name="Whole queue", value="queue"),
    ])
    async def loop_cmd(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        player = await self._control_check(interaction)
        if player is None:
            return
        player.loop_mode = LoopMode(mode.value)
        await interaction.response.send_message(f"🔁 Loop mode: **{mode.name}**.")

    @app_commands.command(name="queue", description="Show the current track and queue")
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self.players.get(interaction.guild_id)  # type: ignore[arg-type]
        if player is None or (player.current is None and not player.queue):
            await interaction.response.send_message("The queue is empty.", ephemeral=True)
            return

        embed = discord.Embed(title="🎶 Queue", color=discord.Color.blurple())
        if player.current:
            track = player.current
            now_val = f"**{discord.utils.escape_markdown(shorten(track.title, 80))}**"
            if track.duration:
                elapsed = player.elapsed()
                width = 20
                pos = min(width - 1, int(min(elapsed, track.duration) / track.duration * width))
                bar = "▬" * pos + "🔘" + "▬" * (width - pos - 1)
                now_val += f"\n{bar}\n{fmt_time(elapsed)} / {fmt_time(track.duration)}"
            else:
                now_val += f" [{fmt_time(track.duration)}]"
            embed.add_field(name="Now playing", value=now_val, inline=False)
        if player.queue:
            lines = [
                f"`{i}.` {discord.utils.escape_markdown(shorten(track.title, 60))} "
                f"[{fmt_time(track.duration)}] · {track.requester.display_name}"
                for i, track in enumerate(itertools.islice(player.queue, 10), start=1)
            ]
            if len(player.queue) > 10:
                lines.append(f"…and {len(player.queue) - 10} more")
            embed.add_field(name="Up next", value="\n".join(lines), inline=False)
            known = [track.duration for track in player.queue if track.duration is not None]
            embed.set_footer(text=f"{len(player.queue)} queued · {fmt_time(sum(known))} · loop: {player.loop_mode.value}")
        else:
            embed.set_footer(text=f"loop: {player.loop_mode.value}")
        await interaction.response.send_message(embed=embed)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        guild = member.guild
        if self.bot.user is not None and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                player = self.players.get(guild.id)
                if player is not None:
                    await player.destroy()
            return

        vc = guild.voice_client
        if vc is None or vc.channel is None:
            return
        if before.channel != vc.channel or after.channel == vc.channel or humans_in(vc.channel) > 0:
            return

        voice_mod = self.bot.get_cog("VoiceModeration")
        if voice_mod is not None and guild.id in voice_mod.active_rejoins:
            return

        await asyncio.sleep(EMPTY_CHANNEL_TIMEOUT)
        vc = guild.voice_client
        if vc is None or vc.channel is None or humans_in(vc.channel) > 0:
            return
        player = self.players.get(guild.id)
        if player is not None:
            await player.notify(content="👋 Everyone left the voice channel, so I disconnected.")
            await player.destroy()
        else:
            await vc.disconnect(force=True)


@dataclass(slots=True)
class KickTarget:
    member: discord.Member
    issuer_id: int
    channel_id: Optional[int]


@dataclass(slots=True)
class RejoinSession:
    channel_id: int
    target_member_id: Optional[int]
    interval: float
    duration: Optional[int]
    issuer_id: int
    task: asyncio.Task
    start_time: float


class VoiceModeration(commands.Cog):
    def __init__(self, bot: "MusicBot") -> None:
        self.bot = bot
        # guild_id -> {target_member_id: KickTarget}
        self.active_kicks: dict[int, dict[int, KickTarget]] = defaultdict(dict)
        self._watchdogs: dict[int, asyncio.Task] = {}
        # guild_id -> RejoinSession
        self.active_rejoins: dict[int, RejoinSession] = {}

    async def cog_unload(self) -> None:
        for task in self._watchdogs.values():
            task.cancel()
        self._watchdogs.clear()
        self.active_kicks.clear()
        for session in list(self.active_rejoins.values()):
            session.task.cancel()
        self.active_rejoins.clear()

    def stop_rejoin_session(self, guild_id: int) -> bool:
        session = self.active_rejoins.pop(guild_id, None)
        if session is not None:
            if not session.task.done():
                session.task.cancel()
            guild = self.bot.get_guild(guild_id)
            if guild is not None and guild.voice_client is not None:
                asyncio.create_task(self._safe_disconnect(guild.voice_client))
            return True
        return False

    async def _safe_disconnect(self, vc: discord.VoiceClient) -> None:
        try:
            await vc.disconnect(force=True)
        except Exception:
            pass

    async def _rejoin_loop(
        self,
        guild_id: int,
        initial_channel_id: int,
        target_member_id: Optional[int],
        interval: float,
        duration: Optional[int],
        text_channel_id: Optional[int],
    ) -> None:
        start_time = time.monotonic()
        try:
            while True:
                if duration is not None and (time.monotonic() - start_time) >= duration:
                    break

                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    break

                channel = None
                if target_member_id is not None:
                    member = guild.get_member(target_member_id)
                    if (
                        member
                        and member.voice
                        and member.voice.channel
                        and isinstance(member.voice.channel, (discord.VoiceChannel, discord.StageChannel))
                    ):
                        channel = member.voice.channel
                if channel is None:
                    channel = guild.get_channel(initial_channel_id)

                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    log.warning("Voice channel %s not found in guild %s", initial_channel_id, guild_id)
                    break

                vc = guild.voice_client
                try:
                    if vc is None or not vc.is_connected():
                        if vc is not None:
                            await vc.disconnect(force=True)
                        await channel.connect(self_deaf=False, timeout=8.0)
                    elif vc.channel != channel:
                        await vc.move_to(channel)
                except (asyncio.TimeoutError, discord.ClientException, discord.HTTPException) as exc:
                    log.warning("Voice connect error in rejoin loop for guild %s: %r", guild_id, exc)

                await asyncio.sleep(interval)

                if duration is not None and (time.monotonic() - start_time) >= duration:
                    break

                guild = self.bot.get_guild(guild_id)
                if guild is not None:
                    vc = guild.voice_client
                    if vc is not None:
                        try:
                            await vc.disconnect(force=True)
                        except Exception as exc:
                            log.warning("Voice disconnect error in rejoin loop for guild %s: %r", guild_id, exc)

                await asyncio.sleep(interval)

        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Unexpected error in rejoin loop for guild %s", guild_id)
        finally:
            guild = self.bot.get_guild(guild_id)
            if guild is not None and guild.voice_client is not None:
                try:
                    await guild.voice_client.disconnect(force=True)
                except Exception:
                    pass
            self.active_rejoins.pop(guild_id, None)
            if (
                text_channel_id is not None
                and duration is not None
                and (time.monotonic() - start_time) >= duration
                and guild is not None
            ):
                text_ch = guild.get_channel(text_channel_id)
                if isinstance(text_ch, discord.abc.Messageable):
                    try:
                        await text_ch.send(f"⏹️ Constant rejoin completed ({duration}s reached).")
                    except discord.HTTPException:
                        pass

    def _ensure_watchdog(self, guild_id: int) -> None:
        task = self._watchdogs.get(guild_id)
        if task is None or task.done():
            self._watchdogs[guild_id] = asyncio.create_task(self._watchdog_loop(guild_id))

    def _stop_watchdog(self, guild_id: int) -> None:
        task = self._watchdogs.pop(guild_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _watchdog_loop(self, guild_id: int) -> None:
        try:
            while True:
                targets = self.active_kicks.get(guild_id)
                if not targets:
                    break
                guild = self.bot.get_guild(guild_id)
                if guild is not None:
                    for target_id in list(targets.keys()):
                        member = guild.get_member(target_id)
                        if member and member.voice and member.voice.channel:
                            try:
                                await member.move_to(None, reason="Target of active voice kick")
                                log.info("Watchdog kicked %s from voice in guild %s", member, guild_id)
                            except (discord.Forbidden, discord.HTTPException) as exc:
                                log.warning("Watchdog could not kick %s: %s", member, exc)
                await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Error in voice kick watchdog for guild %s", guild_id)
        finally:
            self._watchdogs.pop(guild_id, None)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        guild = member.guild
        if guild is None:
            return
        targets = self.active_kicks.get(guild.id)
        if not targets or member.id not in targets:
            return

        if after.channel is not None:
            try:
                await member.move_to(None, reason="Target of active voice kick")
                log.info("Instantly kicked %s from voice channel %s in guild %s", member, after.channel, guild.id)
            except discord.Forbidden:
                log.warning("Permission denied when trying to kick %s from voice", member)
            except discord.HTTPException as exc:
                log.warning("HTTP error when trying to kick %s from voice: %s", member, exc)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return

        raw_content = message.content.strip().lower()
        if self.bot.user is not None:
            raw_content = raw_content.replace(f"<@{self.bot.user.id}>", "").replace(f"<@!{self.bot.user.id}>", "").strip()

        stop_phrases = {
            "stop", "!stop", "стоп", "/stop",
            "stopkick", "!stopkick", "stop kick", "стоп кик", "stop vckick",
            "stoprejoin", "!stoprejoin", "stop rejoin", "стоп режоин", "стоп реджон",
        }
        if raw_content in stop_phrases:
            guild = message.guild
            targets = self.active_kicks.get(guild.id)
            session = self.active_rejoins.get(guild.id)
            if not targets and not session:
                return

            author = message.author
            is_privileged = (
                isinstance(author, discord.Member)
                and (
                    author.guild_permissions.administrator
                    or author.guild_permissions.move_members
                    or author.id == guild.owner_id
                )
            )

            stopped: list[discord.Member] = []
            if targets:
                for target_id, info in list(targets.items()):
                    if info.issuer_id == author.id or is_privileged:
                        member = guild.get_member(target_id)
                        stopped.append(member or info.member)
                        del targets[target_id]

            stopped_rejoin = False
            if session is not None and (session.issuer_id == author.id or is_privileged):
                self.stop_rejoin_session(guild.id)
                stopped_rejoin = True

            messages: list[str] = []
            if stopped:
                if not targets:
                    self.active_kicks.pop(guild.id, None)
                    self._stop_watchdog(guild.id)
                mentions = ", ".join(m.mention for m in stopped)
                messages.append(f"🛑 Stopped voice kick for {mentions}.")

            if stopped_rejoin:
                messages.append("🛑 Stopped constant voice rejoin.")

            if messages:
                await message.channel.send("\n".join(messages))

    @app_commands.command(name="kickvoice", description="Constantly kick a member from voice chat until you write stop")
    @app_commands.describe(member="The member to constantly kick from voice chat")
    async def kickvoice(self, interaction: discord.Interaction, member: discord.Member) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("This command only works in servers.", ephemeral=True)
            return

        author = interaction.user
        if not isinstance(author, discord.Member):
            fetched = guild.get_member(author.id)
            if fetched is not None:
                author = fetched

        bot_member = guild.me
        if not bot_member.guild_permissions.move_members:
            await interaction.response.send_message(
                "❌ I need the **Move Members** permission in this server to kick users from voice chat.",
                ephemeral=True,
            )
            return

        if member.id == self.bot.user.id:
            await interaction.response.send_message("❌ I cannot kick myself from voice chat.", ephemeral=True)
            return

        if member.id == guild.owner_id:
            await interaction.response.send_message("❌ Discord does not allow kicking the server owner.", ephemeral=True)
            return

        if bot_member.top_role <= member.top_role and guild.owner_id != bot_member.id:
            await interaction.response.send_message(
                f"❌ I cannot kick {member.mention} because their highest role is higher than or equal to my highest role.",
                ephemeral=True,
            )
            return

        targets = self.active_kicks[guild.id]
        if member.id in targets:
            await interaction.response.send_message(
                f"⚠️ {member.mention} is already being kicked from voice chat. Write **stop** or run `/stop` to cancel.",
                ephemeral=True,
            )
            return

        kicked_now = False
        if member.voice and member.voice.channel:
            try:
                await member.move_to(None, reason=f"Voice kick initiated by {author}")
                kicked_now = True
            except discord.Forbidden:
                await interaction.response.send_message(
                    f"❌ Permission denied: Discord did not allow disconnecting {member.mention}.",
                    ephemeral=True,
                )
                return
            except discord.HTTPException as exc:
                log.warning("Initial kick error for %s: %s", member, exc)

        targets[member.id] = KickTarget(
            member=member,
            issuer_id=author.id,
            channel_id=interaction.channel_id,
        )
        self._ensure_watchdog(guild.id)

        msg = f"👢 **Now constantly kicking {member.mention} from voice chat!**\n"
        if kicked_now:
            msg += "• Disconnected from voice channel.\n"
        msg += "• Whenever they try to join any voice channel, they will be kicked immediately.\n"
        msg += "• Type **stop** in chat or use `/stop` to stop."
        await interaction.response.send_message(msg)

    @app_commands.command(
        name="rejoin",
        description="Constantly leave and rejoin voice chat in the specified amount of time",
    )
    @app_commands.describe(
        seconds="Time in seconds between leaving and rejoining (e.g. 1.0, 2, 0.5)",
        duration="Total duration in seconds to keep running (optional; leave empty to run until 'stop')",
        channel="Voice channel to rejoin (defaults to your current voice channel)",
        member="Target member (if specified, bot follows and rejoins their voice channel)",
    )
    async def rejoin(
        self,
        interaction: discord.Interaction,
        seconds: app_commands.Range[float, 0.5, 60.0] = 1.0,
        duration: Optional[app_commands.Range[int, 1, 3600]] = None,
        channel: Optional[discord.VoiceChannel] = None,
        member: Optional[discord.Member] = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("This command only works in servers.", ephemeral=True)
            return

        author = interaction.user
        if not isinstance(author, discord.Member):
            fetched = guild.get_member(author.id)
            if fetched is not None:
                author = fetched

        target_channel: Optional[discord.VoiceChannel] = channel
        if target_channel is None and member is not None:
            if member.voice and member.voice.channel and isinstance(member.voice.channel, discord.VoiceChannel):
                target_channel = member.voice.channel
            else:
                await interaction.response.send_message(
                    f"❌ {member.mention} is not currently in a voice channel.", ephemeral=True
                )
                return

        if target_channel is None:
            if isinstance(author, discord.Member) and author.voice and author.voice.channel and isinstance(author.voice.channel, discord.VoiceChannel):
                target_channel = author.voice.channel
            else:
                await interaction.response.send_message(
                    "❌ Join a voice channel first, or specify a channel in the command.", ephemeral=True
                )
                return

        perms = target_channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.connect):
            await interaction.response.send_message(
                f"❌ I need **View Channel** and **Connect** permissions in {target_channel.mention}.",
                ephemeral=True,
            )
            return

        if guild.id in self.active_rejoins:
            await interaction.response.send_message(
                "⚠️ Constant rejoin is already running in this server. Type **stop** or run `/stop` to cancel.",
                ephemeral=True,
            )
            return

        music_cog = self.bot.get_cog("Music")
        if music_cog and guild.id in music_cog.players:
            music_cog.players[guild.id].stop()

        vc = guild.voice_client
        if vc is not None:
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass

        task = asyncio.create_task(
            self._rejoin_loop(
                guild_id=guild.id,
                initial_channel_id=target_channel.id,
                target_member_id=member.id if member else None,
                interval=float(seconds),
                duration=int(duration) if duration else None,
                text_channel_id=interaction.channel_id,
            )
        )
        self.active_rejoins[guild.id] = RejoinSession(
            channel_id=target_channel.id,
            target_member_id=member.id if member else None,
            interval=float(seconds),
            duration=int(duration) if duration else None,
            issuer_id=author.id,
            task=task,
            start_time=time.monotonic(),
        )

        msg = (
            f"🔄 **Now constantly rejoining {target_channel.mention}!**\n"
            f"• **Time:** Every {seconds}s (leave & join)\n"
        )
        if duration:
            msg += f"• **Duration:** Running for {duration} seconds\n"
        else:
            msg += "• **Duration:** Running until you write **stop**\n"
        if member:
            msg += f"• **Following:** {member.mention}\n"
        msg += "• Type **stop** in chat or use `/stop` to cancel anytime."
        await interaction.response.send_message(msg)


class MusicTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            await interaction.response.send_message("Commands only work inside a server.", ephemeral=True)
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        log.error("Unhandled command error: %r", error, exc_info=error)
        message = "Something went wrong. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass


class MusicBot(commands.Bot):
    def __init__(self, enable_message_content: bool = True) -> None:
        intents = discord.Intents.default()
        if enable_message_content:
            intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=MusicTree,
        )

    async def setup_hook(self) -> None:
        await self.add_cog(Music(self))
        await self.add_cog(VoiceModeration(self))
        if DEV_GUILD_ID:
            guild = discord.Object(id=int(DEV_GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Synced slash commands to dev guild %s", DEV_GUILD_ID)
        else:
            await self.tree.sync()
            log.info("Synced global slash commands")

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s)", self.user, getattr(self.user, "id", "?"))
        await self.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="/play"))


def executable_exists(value: str) -> bool:
    return Path(value).is_file() or shutil.which(value) is not None


def main() -> None:
    if not TOKEN:
        sys.exit("DISCORD_TOKEN is not set. Copy .env.example to .env and add your bot token.")
    for executable in (FFMPEG_PATH, FFPROBE_PATH):
        if not executable_exists(executable):
            sys.exit(f"'{executable}' was not found. Install FFmpeg or set its path in .env.")
    try:
        MusicBot(enable_message_content=True).run(TOKEN, log_handler=None)
    except discord.errors.PrivilegedIntentsRequired:
        log.warning("Message content intent not enabled in developer portal; running without it.")
        MusicBot(enable_message_content=False).run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
