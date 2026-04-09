import asyncio
import base64
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import discord
from discord.ext import commands

try:
    import yt_dlp
except Exception:
    yt_dlp = None


def _load_dotenv_file(path: str, override: bool = False):
    """Lightweight .env loader (no external dependency required)."""
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if not key:
                    continue
                if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                    value = value[1:-1]
                if override or key not in os.environ:
                    os.environ[key] = value
    except Exception as e:
        print(f"⚠️ Failed to load .env file {path}: {e}")


def _load_dotenv_auto():
    candidates = []
    try:
        candidates.append(os.path.abspath(".env"))
    except Exception:
        pass
    try:
        candidates.append(str(Path(__file__).resolve().with_name(".env")))
    except Exception:
        pass

    seen = set()
    for candidate in candidates:
        normalized = os.path.abspath(candidate)
        if normalized in seen:
            continue
        seen.add(normalized)
        _load_dotenv_file(normalized, override=False)


_load_dotenv_auto()


YTDL_OPTIONS = {
    "format": "bestaudio*/bestaudio/best[acodec!=none]",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

SPOTIFY_TRACK_RE = re.compile(
    r"^https?://open\.spotify\.com/track/[A-Za-z0-9]+(?:\?.*)?$",
    re.IGNORECASE,
)
SPOTIFY_PLAYLIST_RE = re.compile(
    r"^https?://open\.spotify\.com/(?:user/[^/]+/)?playlist/([A-Za-z0-9]+)(?:\?.*)?$",
    re.IGNORECASE,
)


def _safe_int_env(name: str, default: int) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        return int(raw)
    except Exception:
        return default


SPOTIFY_PLAYLIST_MAX_TRACKS = max(1, min(_safe_int_env("SPOTIFY_PLAYLIST_MAX_TRACKS", 30), 200))


def _parse_youtube_player_clients(raw: str) -> List[str]:
    """Parse and validate requested yt-dlp YouTube player clients."""
    allowed = {
        "web",
        "web_safari",
        "web_embedded",
        "tv",
        "ios",
        "android",
    }
    items = []
    for token in (raw or "").split(","):
        name = token.strip().lower()
        if name and name in allowed and name not in items:
            items.append(name)
    return items or ["web"]


def _parse_cookies_from_browser(raw: str) -> Optional[Tuple[str, ...]]:
    """
    Parse COOKIES_FROM_BROWSER value into yt-dlp cookiesfrombrowser tuple.
    Supports values like: chrome, firefox, edge, safari
    """
    supported = {"chrome", "firefox", "edge", "safari"}
    value = (raw or "").strip().lower()
    if not value:
        return None

    # Accept accidental multi-value input and pick first valid browser.
    for token in value.replace(";", ",").split(","):
        browser = token.strip().lower()
        if browser in supported:
            return (browser,)
    return None


def _build_ytdl_options() -> Dict[str, object]:
    """Build yt-dlp options with optional environment-based overrides."""
    options: Dict[str, object] = dict(YTDL_OPTIONS)

    # Optional cookie file for YouTube anti-bot / age-gate / region-gate cases.
    cookie_file = os.getenv("YTDL_COOKIES_FILE", "").strip()
    if cookie_file and os.path.exists(cookie_file):
        options["cookiefile"] = cookie_file
    else:
        cookies_from_browser = _parse_cookies_from_browser(
            os.getenv("COOKIES_FROM_BROWSER", "")
        )
        if cookies_from_browser:
            options["cookiesfrombrowser"] = cookies_from_browser

    # Optional user agent override.
    user_agent = os.getenv(
        "YTDL_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36",
    ).strip()
    if user_agent:
        options["http_headers"] = {"User-Agent": user_agent}

    # Prefer web client by default; some server IPs get 403 with android client URLs.
    player_clients = _parse_youtube_player_clients(
        os.getenv("YTDL_YOUTUBE_CLIENTS", "web")
    )
    options["extractor_args"] = {
        "youtube": {
            "player_client": player_clients,
        }
    }
    return options


def _resolve_ffmpeg() -> Tuple[str, bool]:
    """
    Resolve ffmpeg executable path.
    Priority:
    1) FFMPEG_PATH / FFMPEG_EXECUTABLE env
    2) ffmpeg from PATH
    """
    explicit = (os.getenv("FFMPEG_PATH", "") or os.getenv("FFMPEG_EXECUTABLE", "")).strip()
    if explicit:
        exists = os.path.exists(explicit) or shutil.which(explicit) is not None
        return explicit, exists

    found = shutil.which("ffmpeg")
    if found:
        return found, True

    return "ffmpeg", False


def _select_best_audio_format(formats: List[dict]) -> Optional[dict]:
    """Pick the best available audio-capable format from yt-dlp format list."""
    audio_only_candidates = []
    muxed_candidates = []
    for fmt in formats or []:
        if not isinstance(fmt, dict):
            continue
        if not fmt.get("url"):
            continue
        acodec = str(fmt.get("acodec") or "").lower()
        if not acodec or acodec == "none":
            continue
        vcodec = str(fmt.get("vcodec") or "").lower()
        score = (
            float(fmt.get("abr") or 0),
            float(fmt.get("asr") or 0),
            float(fmt.get("tbr") or 0),
        )
        if vcodec == "none":
            audio_only_candidates.append((score, fmt))
        else:
            muxed_candidates.append((score, fmt))

    candidates = audio_only_candidates or muxed_candidates
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


@dataclass
class Track:
    title: str
    stream_url: str
    webpage_url: str
    requester_id: int
    duration: Optional[int] = None
    resolver_query: Optional[str] = None
    http_headers: Optional[Dict[str, str]] = None


@dataclass
class GuildMusicState:
    queue: List[Track] = field(default_factory=list)
    current: Optional[Track] = None
    announce_channel_id: Optional[int] = None
    voice_channel_id: Optional[int] = None


def _is_url(value: str) -> bool:
    lowered = (value or "").strip().lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _is_spotify_url(value: str) -> bool:
    raw = (value or "").strip()
    if not raw:
        return False
    try:
        host = (urllib.parse.urlparse(raw).hostname or "").lower()
    except Exception:
        return False
    return host.endswith("spotify.com") or host.endswith("spotify.link") or host.endswith("spoti.fi")


def _extract_spotify_playlist_id(query: str) -> Optional[str]:
    value = (query or "").strip()
    if not value:
        return None

    if value.lower().startswith("spotify:playlist:"):
        parts = value.split(":")
        if len(parts) >= 3 and parts[2]:
            return parts[2]
        return None

    match = SPOTIFY_PLAYLIST_RE.match(value)
    if match:
        return match.group(1)
    return None


def _format_duration(seconds: Optional[int]) -> str:
    if not seconds or seconds < 1:
        return "live/unknown"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _spotify_to_search_query(query: str) -> str:
    if not SPOTIFY_TRACK_RE.match((query or "").strip()):
        return query

    try:
        cleaned = query.split("?", 1)[0]
        endpoint = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(cleaned, safe="")
        with urllib.request.urlopen(endpoint, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
        title = str(payload.get("title", "")).strip()
        # oEmbed title is usually like: "Song Name - song by Artist Name"
        if title:
            return title.replace(" - song by ", " ").replace(" by ", " ")
    except Exception:
        return query
    return query


class SpotifyClient:
    TOKEN_URL = "https://accounts.spotify.com/api/token"
    API_BASE = "https://api.spotify.com/v1"

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._access_token: Optional[str] = None
        self._access_token_expiry = 0.0

    @classmethod
    def from_env(cls) -> Optional["SpotifyClient"]:
        client_id = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
        client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            return None
        return cls(client_id, client_secret)

    def _request_json(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
    ) -> dict:
        default_headers = {
            "Accept": "application/json",
            "User-Agent": "iDateMusicBot/1.0 (+https://discord.com)",
        }
        merged_headers = {**default_headers, **(headers or {})}
        request = urllib.request.Request(url, data=data, headers=merged_headers)

        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                payload = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""

            api_message = ""
            if body:
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        err = parsed.get("error")
                        if isinstance(err, dict):
                            api_message = str(err.get("message", "")).strip()
                        elif isinstance(err, str):
                            api_message = err.strip()
                except Exception:
                    api_message = body.strip()

            message = api_message or str(e)
            raise RuntimeError(
                f"Spotify API request failed ({e.code}): {message}"
            ) from e

        return json.loads(payload)

    def _ensure_access_token(self) -> str:
        now = time.time()
        if self._access_token and now < (self._access_token_expiry - 30):
            return self._access_token

        body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode("utf-8")
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
        payload = self._request_json(
            self.TOKEN_URL,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data=body,
        )

        token = str(payload.get("access_token", "")).strip()
        if not token:
            raise RuntimeError("Spotify API authentication failed.")

        expires_in = int(payload.get("expires_in", 3600))
        self._access_token = token
        self._access_token_expiry = now + max(60, expires_in)
        return token

    def _api_get(self, path_with_query: str) -> dict:
        token = self._ensure_access_token()
        return self._request_json(
            f"{self.API_BASE}{path_with_query}",
            headers={"Authorization": f"Bearer {token}"},
        )

    def fetch_playlist_tracks(self, playlist_id: str, max_tracks: int) -> Tuple[str, List[str]]:
        try:
            meta = self._api_get(f"/playlists/{playlist_id}?fields=name")
            playlist_name = str(meta.get("name", "")).strip() or "Spotify Playlist"
        except RuntimeError as e:
            msg = str(e).lower()
            if "(403)" in msg or "forbidden" in msg:
                raise RuntimeError(
                    "Spotify denied access to this playlist (403). "
                    "Make sure it is PUBLIC (not private/collaborative). "
                    "Client-credentials mode can only read public playlists."
                ) from e
            raise

        search_queries: List[str] = []
        offset = 0
        while len(search_queries) < max_tracks:
            page_size = min(100, max_tracks - len(search_queries))
            try:
                payload = self._api_get(
                    "/playlists/"
                    f"{playlist_id}/tracks"
                    f"?limit={page_size}&offset={offset}"
                    "&additional_types=track"
                    "&fields=items(track(name,artists(name),is_local,type)),next"
                )
            except RuntimeError as e:
                msg = str(e).lower()
                if "(403)" in msg or "forbidden" in msg:
                    raise RuntimeError(
                        "Spotify denied track access (403). "
                        "Playlist may be private/collaborative or restricted for API access."
                    ) from e
                raise

            items = payload.get("items", []) or []
            if not items:
                break

            for item in items:
                track = (item or {}).get("track") or {}
                if not isinstance(track, dict):
                    continue
                if track.get("is_local"):
                    continue
                if track.get("type") not in (None, "track"):
                    continue

                name = str(track.get("name", "")).strip()
                artist_names = [
                    str(artist.get("name", "")).strip()
                    for artist in (track.get("artists") or [])
                    if isinstance(artist, dict) and str(artist.get("name", "")).strip()
                ]
                if not name:
                    continue

                if artist_names:
                    search_queries.append(f"{name} {' '.join(artist_names)}")
                else:
                    search_queries.append(name)

                if len(search_queries) >= max_tracks:
                    break

            if not payload.get("next"):
                break
            offset += len(items)

        return playlist_name, search_queries


class MusicManager:
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.states: Dict[int, GuildMusicState] = {}
        self.ytdl_options = _build_ytdl_options() if yt_dlp else {}
        self.ytdl = yt_dlp.YoutubeDL(self.ytdl_options) if yt_dlp else None
        self.spotify_client = SpotifyClient.from_env()
        self.spotify_playlist_max_tracks = SPOTIFY_PLAYLIST_MAX_TRACKS
        self.ffmpeg_executable, self.ffmpeg_available = _resolve_ffmpeg()
        self.opus_available = self._ensure_opus_loaded()

        youtube_clients = (
            (self.ytdl_options.get("extractor_args") or {})
            .get("youtube", {})
            .get("player_client", [])
        )
        if youtube_clients:
            print(f"ℹ️ yt-dlp YouTube clients: {', '.join(str(c) for c in youtube_clients)}")
        if self.ytdl_options.get("cookiefile"):
            print(f"ℹ️ yt-dlp cookie file: {self.ytdl_options.get('cookiefile')}")
        elif self.ytdl_options.get("cookiesfrombrowser"):
            browser_name = self.ytdl_options.get("cookiesfrombrowser")[0]
            print(f"ℹ️ yt-dlp cookies from browser: {browser_name}")

        if not self.ffmpeg_available:
            print(
                "⚠️ ffmpeg not found. Set FFMPEG_PATH (or install ffmpeg and add it to PATH)."
            )
        if not self.opus_available:
            print(
                "⚠️ Opus library not found. Install libopus (e.g. libopus0) so Discord voice can transmit audio."
            )

    def ffmpeg_error_text(self) -> str:
        return (
            "❌ ffmpeg was not found.\n"
            "Install ffmpeg and add it to PATH, or set `FFMPEG_PATH` in `.env`.\n"
            "Example: `FFMPEG_PATH=/usr/bin/ffmpeg`"
        )

    def opus_error_text(self) -> str:
        return (
            "❌ Opus library was not found.\n"
            "Install system package `libopus0` (or equivalent), then restart the bot."
        )

    @staticmethod
    def _ensure_opus_loaded() -> bool:
        if discord.opus.is_loaded():
            return True

        candidates = []
        env_path = os.getenv("OPUS_LIBRARY", "").strip()
        if env_path:
            candidates.append(env_path)
        candidates.extend(["libopus.so.0", "libopus.so", "opus"])

        for candidate in candidates:
            try:
                discord.opus.load_opus(candidate)
                return True
            except Exception:
                continue
        return False

    @staticmethod
    def _ffmpeg_escape(value: str) -> str:
        return str(value).replace("\\", "\\\\").replace('"', '\\"')

    def _build_ffmpeg_options_for_track(self, track: Track) -> Dict[str, str]:
        ffmpeg_options = dict(FFMPEG_OPTIONS)
        ffmpeg_options["executable"] = self.ffmpeg_executable

        before = ffmpeg_options.get("before_options", "")
        force_ipv4 = os.getenv("FFMPEG_FORCE_IPV4", "1").strip().lower() not in {"0", "false", "no", "off"}
        if force_ipv4 and " -4" not in f" {before} ":
            before = f"{before} -4".strip()
        header_map: Dict[str, str] = {}

        if isinstance(track.http_headers, dict):
            for key, value in track.http_headers.items():
                if value is None:
                    continue
                key_s = str(key).strip()
                value_s = str(value).strip()
                if key_s and value_s:
                    header_map[key_s] = value_s

        env_user_agent = os.getenv("YTDL_USER_AGENT", "").strip()
        if env_user_agent and "User-Agent" not in header_map:
            header_map["User-Agent"] = env_user_agent

        if header_map:
            header_blob = "".join(f"{k}: {v}\r\n" for k, v in header_map.items())
            before = f'{before} -headers "{self._ffmpeg_escape(header_blob)}"'
            if "User-Agent" in header_map:
                before = f'{before} -user_agent "{self._ffmpeg_escape(header_map["User-Agent"])}"'

        ffmpeg_options["before_options"] = before
        return ffmpeg_options

    def _state(self, guild_id: int) -> GuildMusicState:
        if guild_id not in self.states:
            self.states[guild_id] = GuildMusicState()
        return self.states[guild_id]

    async def _get_or_reconnect_voice(self, guild: discord.Guild, state: GuildMusicState) -> Optional[discord.VoiceClient]:
        """Return connected voice client, attempting reconnect to last channel when possible."""
        voice = guild.voice_client
        if voice and voice.is_connected():
            return voice

        if not state.voice_channel_id:
            return None

        channel = guild.get_channel(state.voice_channel_id)
        if not channel or not hasattr(channel, "connect"):
            return None

        try:
            return await channel.connect(reconnect=True)
        except Exception as e:
            print(f"⚠️ Failed to reconnect voice in guild {guild.id}: {e}")
            return None

    async def _extract_track(self, raw_query: str, requester_id: int) -> Track:
        if not self.ytdl:
            raise RuntimeError("yt-dlp is not installed.")

        raw_query = (raw_query or "").strip()
        query = _spotify_to_search_query(raw_query)

        # Spotify links cannot be streamed directly by yt-dlp.
        if _is_spotify_url(raw_query) and _is_url(query):
            raise RuntimeError(
                "Spotify links cannot be played directly. "
                "Use a YouTube URL or search text instead."
            )

        source_query = query if _is_url(query) else f"ytsearch1:{query}"
        loop = asyncio.get_running_loop()

        def _extract():
            try:
                return self.ytdl.extract_info(source_query, download=False)
            except Exception as e:
                message = str(e)
                lowered = message.lower()
                if "requested format is not available" in lowered:
                    try:
                        fallback_options = _build_ytdl_options()
                        fallback_options["format"] = "bestaudio*/bestaudio/best[acodec!=none]"
                        fallback_ytdl = yt_dlp.YoutubeDL(fallback_options)
                        return fallback_ytdl.extract_info(source_query, download=False)
                    except Exception as fallback_error:
                        raise RuntimeError(str(fallback_error)) from fallback_error
                if "drm" in lowered:
                    raise RuntimeError(
                        "This source is DRM-protected and cannot be played by yt-dlp."
                    ) from e
                if "sign in to confirm you’re not a bot" in lowered or "sign in to confirm you're not a bot" in lowered:
                    raise RuntimeError(
                        "YouTube is blocking anonymous requests. "
                        "Set YTDL_COOKIES_FILE to an exported browser cookies.txt file, "
                        "then restart the bot."
                    ) from e
                raise RuntimeError(message) from e

        info = await loop.run_in_executor(None, _extract)
        if info is None:
            raise RuntimeError("No result found.")

        if "entries" in info:
            entries = [entry for entry in info.get("entries", []) if entry]
            if not entries:
                raise RuntimeError("No playable entries found.")
            info = entries[0]

        stream_url = info.get("url")
        acodec = str(info.get("acodec") or "").lower()
        vcodec = str(info.get("vcodec") or "").lower()
        selected_http_headers = (
            dict(info.get("http_headers"))
            if isinstance(info.get("http_headers"), dict)
            else None
        )

        # If yt-dlp picked a muxed AV format (e.g. itag=18), prefer a pure audio stream.
        if stream_url and acodec not in {"", "none"} and vcodec not in {"", "none"}:
            best_audio = _select_best_audio_format(info.get("formats") or [])
            if best_audio and best_audio.get("url"):
                old_format = str(info.get("format_id") or "unknown")
                new_format = str(best_audio.get("format_id") or "unknown")
                if new_format != old_format:
                    print(
                        f"ℹ️ Switched muxed format {old_format} to audio-only {new_format} "
                        f"for: {info.get('title') or raw_query}"
                    )
                stream_url = best_audio.get("url")
                if isinstance(best_audio.get("http_headers"), dict):
                    merged_headers = dict(selected_http_headers or {})
                    merged_headers.update(dict(best_audio.get("http_headers") or {}))
                    selected_http_headers = merged_headers or None

        if not stream_url or acodec == "none":
            best_audio = _select_best_audio_format(info.get("formats") or [])
            if best_audio:
                stream_url = best_audio.get("url")
                if isinstance(best_audio.get("http_headers"), dict):
                    merged_headers = dict(selected_http_headers or {})
                    merged_headers.update(dict(best_audio.get("http_headers") or {}))
                    selected_http_headers = merged_headers or None
                if best_audio.get("format_id"):
                    print(
                        f"ℹ️ Using fallback audio format {best_audio.get('format_id')} "
                        f"for: {info.get('title') or raw_query}"
                    )
            if not stream_url:
                raise RuntimeError("No playable audio stream URL found.")
        else:
            selected_format_id = str(info.get("format_id") or "").strip()
            if selected_format_id:
                for fmt in info.get("formats") or []:
                    if not isinstance(fmt, dict):
                        continue
                    if str(fmt.get("format_id") or "").strip() != selected_format_id:
                        continue
                    if isinstance(fmt.get("http_headers"), dict):
                        merged_headers = dict(selected_http_headers or {})
                        merged_headers.update(dict(fmt.get("http_headers") or {}))
                        selected_http_headers = merged_headers or None
                    break

        title = info.get("title") or "Unknown Title"
        webpage_url = info.get("webpage_url") or info.get("original_url") or raw_query
        duration = info.get("duration")
        return Track(
            title=str(title),
            stream_url=str(stream_url),
            webpage_url=str(webpage_url),
            requester_id=requester_id,
            duration=int(duration) if isinstance(duration, (int, float)) else None,
            resolver_query=raw_query,
            http_headers=selected_http_headers,
        )

    async def _play_next(self, guild: discord.Guild):
        state = self._state(guild.id)
        voice = await self._get_or_reconnect_voice(guild, state)
        if voice is None or not voice.is_connected():
            state.current = None
            return

        if not state.queue:
            state.current = None
            return

        if not self.ffmpeg_available:
            state.current = None
            if state.announce_channel_id:
                channel = self.bot.get_channel(state.announce_channel_id)
                if channel and hasattr(channel, "send"):
                    try:
                        await channel.send(self.ffmpeg_error_text())
                    except Exception:
                        pass
            return

        track = state.queue.pop(0)
        state.current = track

        # Refresh expiring media URL just before playback (avoids stale googlevideo 403).
        refresh_query = track.webpage_url or track.resolver_query
        if refresh_query:
            try:
                refreshed = await self._extract_track(refresh_query, track.requester_id)
                track.stream_url = refreshed.stream_url
                track.http_headers = refreshed.http_headers
                if refreshed.duration:
                    track.duration = refreshed.duration
            except Exception as refresh_error:
                print(f"⚠️ Failed refreshing stream URL for {track.title}: {refresh_error}")

        ffmpeg_options = self._build_ffmpeg_options_for_track(track)
        try:
            source = discord.FFmpegPCMAudio(track.stream_url, **ffmpeg_options)
        except Exception as e:
            message = str(e).lower()
            if "ffmpeg was not found" in message:
                self.ffmpeg_available = False
                if state.announce_channel_id:
                    channel = self.bot.get_channel(state.announce_channel_id)
                    if channel and hasattr(channel, "send"):
                        try:
                            await channel.send(self.ffmpeg_error_text())
                        except Exception:
                            pass
                state.current = None
                return
            raise

        def _after_playback(error: Optional[Exception]):
            if error:
                print(f"⚠️ Music playback error in guild {guild.id}: {error}")
            future = asyncio.run_coroutine_threadsafe(self._play_next(guild), self.bot.loop)
            try:
                future.result()
            except Exception as playback_error:
                print(f"⚠️ Failed advancing music queue in guild {guild.id}: {playback_error}")

        try:
            voice.play(source, after=_after_playback)
        except Exception as play_error:
            state.current = None
            message = str(play_error)
            print(f"⚠️ Failed starting playback in guild {guild.id}: {message}")
            if state.announce_channel_id:
                channel = self.bot.get_channel(state.announce_channel_id)
                if channel and hasattr(channel, "send"):
                    try:
                        await channel.send(f"❌ Failed to start audio output: {message}")
                    except Exception:
                        pass
            return

        if state.announce_channel_id:
            channel = self.bot.get_channel(state.announce_channel_id)
            if channel and hasattr(channel, "send"):
                try:
                    await channel.send(
                        f"▶️ Now playing: **{track.title}** "
                        f"(`{_format_duration(track.duration)}`)\n{track.webpage_url}"
                    )
                except Exception:
                    pass

    async def ensure_connected(self, ctx: commands.Context) -> discord.VoiceClient:
        if not ctx.author.voice or not ctx.author.voice.channel:
            raise RuntimeError("You need to be in a voice channel first.")

        author_channel = ctx.author.voice.channel
        bot_member = ctx.guild.me or ctx.guild.get_member(self.bot.user.id)
        if bot_member is None:
            raise RuntimeError("Could not resolve bot member in this guild.")

        perms = author_channel.permissions_for(bot_member)
        if not perms.connect:
            raise RuntimeError("I don't have permission to connect to that voice channel.")
        if not perms.speak:
            raise RuntimeError("I don't have permission to speak in that voice channel.")

        state = self._state(ctx.guild.id)
        state.voice_channel_id = author_channel.id
        voice = ctx.guild.voice_client
        if voice and voice.is_connected():
            if voice.channel.id != author_channel.id:
                await voice.move_to(author_channel)
            return voice

        return await author_channel.connect()

    async def enqueue(self, ctx: commands.Context, query: str):
        voice = await self.ensure_connected(ctx)
        state = self._state(ctx.guild.id)
        state.announce_channel_id = ctx.channel.id

        track = await self._extract_track(query, ctx.author.id)
        state.queue.append(track)

        should_start = not voice.is_playing() and not voice.is_paused() and state.current is None
        if should_start:
            await self._play_next(ctx.guild)
            return "started", track, len(state.queue)
        return "queued", track, len(state.queue)

    async def enqueue_spotify_playlist(self, ctx: commands.Context, playlist_query: str) -> dict:
        if not self.spotify_client:
            raise RuntimeError(
                "Spotify playlist support requires SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET."
            )

        playlist_id = _extract_spotify_playlist_id(playlist_query)
        if not playlist_id:
            raise RuntimeError("Invalid Spotify playlist URL.")

        voice = await self.ensure_connected(ctx)
        state = self._state(ctx.guild.id)
        state.announce_channel_id = ctx.channel.id

        loop = asyncio.get_running_loop()
        playlist_name, track_queries = await loop.run_in_executor(
            None,
            lambda: self.spotify_client.fetch_playlist_tracks(
                playlist_id, self.spotify_playlist_max_tracks
            ),
        )

        if not track_queries:
            raise RuntimeError("No tracks found in that Spotify playlist.")

        added = 0
        failed = 0
        for track_query in track_queries:
            try:
                track = await self._extract_track(track_query, ctx.author.id)
                state.queue.append(track)
                added += 1
            except Exception:
                failed += 1

        if added == 0:
            raise RuntimeError("Could not resolve playlist tracks to playable sources.")

        started = False
        should_start = not voice.is_playing() and not voice.is_paused() and state.current is None
        if should_start:
            started = True
            await self._play_next(ctx.guild)

        return {
            "playlist_name": playlist_name,
            "added": added,
            "failed": failed,
            "started": started,
            "max_tracks": self.spotify_playlist_max_tracks,
        }

    async def skip(self, guild: discord.Guild) -> bool:
        voice = guild.voice_client
        if not voice or not voice.is_connected() or not voice.is_playing():
            return False
        voice.stop()
        return True

    async def stop(self, guild: discord.Guild) -> bool:
        voice = guild.voice_client
        state = self._state(guild.id)
        state.queue.clear()
        state.current = None
        if not voice or not voice.is_connected():
            return False
        if voice.is_playing() or voice.is_paused():
            voice.stop()
        return True

    async def leave(self, guild: discord.Guild) -> bool:
        voice = guild.voice_client
        state = self._state(guild.id)
        state.queue.clear()
        state.current = None
        state.announce_channel_id = None
        state.voice_channel_id = None
        if not voice or not voice.is_connected():
            return False
        await voice.disconnect()
        return True


def setup_music_commands(bot: commands.Bot) -> bool:
    if bot.get_command("play"):
        return False

    manager = MusicManager(bot)

    @bot.command(name="play", aliases=["p"])
    async def play_command(ctx: commands.Context, *, query: str = None):
        """Play music. Supports search, direct links, and Spotify playlist URLs."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return
        if not query:
            await ctx.send("Usage: `!play <youtube link | spotify track/playlist link | search text>`")
            return
        if yt_dlp is None:
            await ctx.send("❌ Missing dependency: install `yt-dlp` first.")
            return
        if not manager.ffmpeg_available:
            await ctx.send(manager.ffmpeg_error_text())
            return
        if not manager.opus_available:
            await ctx.send(manager.opus_error_text())
            return

        playlist_id = _extract_spotify_playlist_id(query)
        if playlist_id:
            progress_msg = await ctx.send("⏳ Resolving Spotify playlist and building queue...")
            try:
                result = await manager.enqueue_spotify_playlist(ctx, query)
                started_text = " and started playback" if result["started"] else ""
                await progress_msg.edit(
                    content=(
                        f"✅ Queued **{result['added']}** track(s) from "
                        f"**{result['playlist_name']}**{started_text}.\n"
                        f"Skipped/failed: **{result['failed']}** | "
                        f"Max loaded: **{result['max_tracks']}**"
                    )
                )
            except Exception as e:
                await progress_msg.edit(content=f"❌ Could not queue Spotify playlist: {e}")
            return

        try:
            status, track, queue_len = await manager.enqueue(ctx, query)
            if status == "started":
                # Playback announcement is sent by manager when track starts.
                return
            await ctx.send(
                f"✅ Queued: **{track.title}** (`{_format_duration(track.duration)}`)\n"
                f"Position in queue: **{queue_len}**"
            )
        except Exception as e:
            await ctx.send(f"❌ Could not queue track: {e}")

    @bot.command(name="skip")
    async def skip_command(ctx: commands.Context):
        """Skip the current song."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return
        ok = await manager.skip(ctx.guild)
        if not ok:
            await ctx.send("ℹ️ Nothing is currently playing.")
            return
        await ctx.send("⏭️ Skipped.")

    @bot.command(name="stop")
    async def stop_command(ctx: commands.Context):
        """Stop playback and clear the queue."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return
        await manager.stop(ctx.guild)
        await ctx.send("⏹️ Stopped and cleared queue.")

    @bot.command(name="leave", aliases=["dc", "disconnect"])
    async def leave_command(ctx: commands.Context):
        """Disconnect the bot from voice and clear queue."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return
        ok = await manager.leave(ctx.guild)
        if not ok:
            await ctx.send("ℹ️ I'm not connected to a voice channel.")
            return
        await ctx.send("👋 Disconnected from voice.")

    @bot.command(name="queue", aliases=["q"])
    async def queue_command(ctx: commands.Context):
        """Show the current queue."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return
        state = manager._state(ctx.guild.id)
        current = state.current
        if not current and not state.queue:
            await ctx.send("📭 Queue is empty.")
            return

        lines = []
        if current:
            lines.append(f"**Now:** {current.title} (`{_format_duration(current.duration)}`)")

        preview = state.queue[:10]
        if preview:
            for idx, track in enumerate(preview, start=1):
                lines.append(f"`{idx}.` {track.title} (`{_format_duration(track.duration)}`)")

        remaining = max(0, len(state.queue) - len(preview))
        if remaining:
            lines.append(f"...and **{remaining}** more.")

        await ctx.send("🎶 **Music Queue**\n" + "\n".join(lines))

    @bot.command(name="nowplaying", aliases=["np"])
    async def now_playing_command(ctx: commands.Context):
        """Show the currently playing song."""
        if not ctx.guild:
            await ctx.send("❌ This command can only be used in a server.")
            return
        state = manager._state(ctx.guild.id)
        if not state.current:
            await ctx.send("ℹ️ Nothing is currently playing.")
            return
        track = state.current
        await ctx.send(
            f"🎧 Now playing: **{track.title}** (`{_format_duration(track.duration)}`)\n{track.webpage_url}"
        )

    return True
