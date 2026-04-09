import discord
from discord.ext import commands, tasks
import copy
import json
import os
import tempfile
import threading
import shutil
import sys
import re
import io
import signal
import asyncio
import secrets
import traceback
import socket
import platform
from pathlib import Path
import admin_panel
from datetime import datetime, timedelta, timezone

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    PIL_AVAILABLE = True
except Exception:
    PIL_AVAILABLE = False

try:
    from aiohttp import web
    AIOHTTP_AVAILABLE = True
except Exception:
    web = None
    AIOHTTP_AVAILABLE = False

def _load_dotenv_file(path, override=False):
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
    """Load .env from CWD and script directory, if present."""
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

# Bot setup with intents
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True  # Enable status/activity tracking for members panel
intents.guilds = True
intents.voice_states = True  # Enable voice state tracking
intents.reactions = True  # Enable reaction tracking

bot = commands.Bot(
    command_prefix='!',
    intents=intents,
    help_command=None,
    allowed_mentions=discord.AllowedMentions(
        everyone=False,
        roles=False,
        users=True,
        replied_user=True
    )
)

# ── Global security: block commands from DMs ──
@bot.check
async def guild_only_check(ctx):
    if ctx.guild is None:
        return False
    return True

# File paths for data storage
LEVELS_FILE = 'levels.json'
CONFIG_FILE = 'config.json'
LAST_SEEN_FILE = 'last_seen.json'
MODERATION_LOG_FILE = 'moderation_logs.json'

# Default configuration
DEFAULT_CONFIG = {
    "xp_per_message": 5,
    "xp_cooldown_seconds": 25,
    "xp_per_second_voice_deafened": 0.1,  # XP when user is deafened
    "xp_per_second_voice_muted": 0.2,     # XP when user is server-muted
    "xp_per_second_voice_push_to_talk": 0.3,  # XP when user is self-muted (PTT-style)
    "xp_per_second_voice_active": 0.4,    # XP when user has open mic
    "level_roles": {
        "1": None, # normal emojis, allowed to connect, speak & chat
        "3": None, # allowed to join to create VC, add reactions
        "5": None, # use external emoji and stickers with custom logo
        "10": None, # use attached files and embed links with custom logo
        "15": None, # priority speaker & soundboards with custom logo
        "30": None, # allowed to mention @everyone or higher roles allowed to changenickname with custom logo
        "40": None, # allowed to create private threads and use external sounds with custom logo
        "50": None, # allowed to use voice activity with custom logo
        "70": None, # allowed to use activities with custom logo
        "80": None, # allowed to use external apps with custom logo
        "90": None, # allowed to use application commands with custom logo
        "100": None, # with exclusive ingame reward banner with custom logo on discord
        "110": None,
        "120": None,
        "130": None,
        "140": None,
        "150": None,
        "160": None,
        "170": None,
        "180": None,
        "190": None,
        "200": None
    }
}

# Track voice channel join times
voice_tracking = {}
# Track last seen online times {user_id_str: iso_timestamp} — loaded below after load_json is defined
last_seen_data = {}

# ── Anti-spam moderation ──
# {user_id: [timestamp, timestamp, ...]}
_spam_msg_times = {}
# {user_id: [(timestamp, content_hash), ...]}
_spam_msg_hashes = {}
# {user_id: [timestamp, ...]}  for links/attachments
_spam_link_times = {}
# {user_id: int}  warning count (resets on bot restart)
_spam_warnings = {}
# {user_id: datetime}  mute expiry
_spam_muted_until = {}

# Anti-spam thresholds
SPAM_MSG_LIMIT = 5          # max messages ...
SPAM_MSG_WINDOW = 5         # ... in this many seconds
SPAM_DUP_LIMIT = 3          # max identical messages ...
SPAM_DUP_WINDOW = 30        # ... in this many seconds
SPAM_LINK_LIMIT = 4         # max link/attachment messages ...
SPAM_LINK_WINDOW = 10       # ... in this many seconds
SPAM_MUTE_DURATIONS = [300, 1800, 3600]  # 5m, 30m, 1h escalation

SHUTDOWN_IN_PROGRESS = False
RESTART_REQUESTED = False
SIGNAL_SHUTDOWN_REQUESTED = False
JSON_IO_LOCK = threading.RLock()


def _safe_int_env(name, default):
    raw = os.getenv(name, str(default))
    try:
        return int(raw)
    except Exception:
        return default


# Load or create data files
def load_json(filename, default):
    """Load JSON safely; recover from malformed files instead of crashing startup."""
    if not os.path.exists(filename):
        return copy.deepcopy(default)

    try:
        with open(filename, 'r', encoding='utf-8') as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        backup_name = f"{filename}.corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S')}.bak"
        safe_default = copy.deepcopy(default)
        try:
            os.replace(filename, backup_name)
            print(
                f"⚠️ Invalid JSON in {filename} "
                f"(line {e.lineno}, col {e.colno}). Backed up to {backup_name}."
            )
        except Exception as backup_error:
            print(
                f"⚠️ Invalid JSON in {filename} "
                f"(line {e.lineno}, col {e.colno}). Backup failed: {backup_error}"
            )

        try:
            save_json(filename, safe_default)
        except Exception as write_error:
            print(f"⚠️ Failed to recreate {filename} with defaults: {write_error}")
        return safe_default
    except Exception as e:
        print(f"⚠️ Failed to load {filename}: {e}. Using defaults.")
        return copy.deepcopy(default)

def save_json(filename, data):
    """Atomically write JSON with fsync to reduce corruption risk on crash/stop."""
    path = os.path.abspath(filename)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    serialized = json.dumps(data, indent=4, ensure_ascii=False)

    with JSON_IO_LOCK:
        fd = None
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{os.path.basename(path)}.",
                suffix=".tmp",
                dir=directory,
                text=True,
            )
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                fd = None  # owned by file object now
                f.write(serialized)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass


def persist_runtime_state():
    """Best-effort data persistence used during shutdown/restart paths."""
    try:
        if "levels_data" in globals():
            save_json(LEVELS_FILE, levels_data)
    except Exception as e:
        print(f"⚠️ Failed to save {LEVELS_FILE}: {e}")

    try:
        if "config" in globals():
            save_json(CONFIG_FILE, config)
    except Exception as e:
        print(f"⚠️ Failed to save {CONFIG_FILE}: {e}")

    try:
        if "last_seen_data" in globals():
            save_json(LAST_SEEN_FILE, last_seen_data)
    except Exception as e:
        print(f"⚠️ Failed to save {LAST_SEEN_FILE}: {e}")


async def graceful_shutdown(reason="shutdown requested"):
    """Stop background loops, flush files, and close Discord connection safely."""
    global SHUTDOWN_IN_PROGRESS
    if SHUTDOWN_IN_PROGRESS:
        return
    SHUTDOWN_IN_PROGRESS = True

    print(f"🛑 Graceful shutdown started: {reason}")

    # Stop loop first to avoid writes racing with final persistence.
    try:
        if 'voice_xp_loop' in globals() and voice_xp_loop.is_running():
            voice_xp_loop.stop()
    except Exception as e:
        print(f"⚠️ Failed to stop voice loop cleanly: {e}")

    try:
        if admin_panel.ADMIN_API_STARTED:
            await admin_panel.stop_admin_api()
    except Exception as e:
        print(f"⚠️ Failed to stop admin API cleanly: {e}")

    persist_runtime_state()

    try:
        if not bot.is_closed():
            await bot.close()
    except Exception as e:
        print(f"⚠️ Failed to close bot cleanly: {e}")
    finally:
        # Final safety save after gateway close to capture latest in-memory state.
        persist_runtime_state()
        print("✅ Graceful shutdown complete.")


def schedule_graceful_shutdown(reason, restart=False):
    """Thread-safe shutdown scheduling for signals and command handlers."""
    global RESTART_REQUESTED
    if restart:
        RESTART_REQUESTED = True

    loop = getattr(bot, "loop", None)
    if loop and loop.is_running():
        def _task():
            asyncio.create_task(graceful_shutdown(reason))
        loop.call_soon_threadsafe(_task)
    else:
        persist_runtime_state()


def handle_termination_signal(signum, _frame):
    """Handle Ctrl+C / SIGTERM by scheduling a graceful shutdown."""
    global SIGNAL_SHUTDOWN_REQUESTED
    if SIGNAL_SHUTDOWN_REQUESTED:
        return
    SIGNAL_SHUTDOWN_REQUESTED = True

    try:
        signal_name = signal.Signals(signum).name
    except Exception:
        signal_name = str(signum)

    print(f"⚠️ Received {signal_name}. Shutting down safely...")
    schedule_graceful_shutdown(f"os signal {signal_name}", restart=False)

# Initialize data
levels_data = load_json(LEVELS_FILE, {})
last_seen_data = load_json(LAST_SEEN_FILE, {})
config = load_json(CONFIG_FILE, DEFAULT_CONFIG)
# Force current chat XP policy even if config.json has older values.
config["xp_per_message"] = DEFAULT_CONFIG["xp_per_message"]
config["xp_cooldown_seconds"] = DEFAULT_CONFIG["xp_cooldown_seconds"]
# Backfill new/optional voice keys for older config files.
config.setdefault("xp_per_second_voice_deafened", DEFAULT_CONFIG["xp_per_second_voice_deafened"])
config.setdefault("xp_per_second_voice_muted", DEFAULT_CONFIG["xp_per_second_voice_muted"])
config.setdefault("xp_per_second_voice_push_to_talk", DEFAULT_CONFIG["xp_per_second_voice_push_to_talk"])
config.setdefault("xp_per_second_voice_active", DEFAULT_CONFIG["xp_per_second_voice_active"])
MAX_LEVEL = 200
QUADRUPLE_XP_START_LEVEL = 50
MYTHIC_XP_START_LEVEL = 120
BOT_START_TIME = datetime.now()

# ── Initialize admin panel module ──
admin_panel.init(
    bot=bot,
    get_voice_tracking=lambda: voice_tracking,
    get_bot_start_time=lambda: BOT_START_TIME,
    get_config=lambda: config,
    set_config=lambda c: globals().__setitem__("config", c),
    default_config=DEFAULT_CONFIG,
    config_file=CONFIG_FILE,
    save_json_fn=save_json,
    persist_fn=persist_runtime_state,
    schedule_shutdown_fn=schedule_graceful_shutdown,
    get_shutdown_flags=lambda: (SHUTDOWN_IN_PROGRESS, RESTART_REQUESTED),
    get_last_seen=lambda: last_seen_data,
    mod_log_file=MODERATION_LOG_FILE,
    tickets_dir=os.path.join(os.path.dirname(os.path.abspath(__file__)), "gmtickets"),
)

LEVEL_UP_CHANNEL_ID = 1442376064612438106
USER_COMMAND_CHANNEL_ID = 1466867686826053747
CHAT_COMMAND_ROLE_IDS = {
    1447452322753024151,
    1446733022878502924,
    1460486328247386204,
    1456663820343967744,
}
CHAT_COMMAND_ROLE_NAMES = {
    "operations manager",
}
VERIFY_BUTTON_CHANNEL_ID = 1471408762735820851
VERIFY_REVIEW_CHANNEL_ID = 1471420612428693680
VERIFY_APPROVED_ROLE_ID = 1471377731555164184
VERIFY_REVIEWER_ROLE_IDS = {
    1460486328247386204,  # operations manager
}
VERIFY_REVIEWER_ROLE_NAMES = {
    "operations manager",
}
LF_CLAN_ROLE_ID = 1471377805450281114
RECRUITMENT_CHANNEL_ID = 1461009860148723804
ROLE_CREATION_REASON = "Auto-created by bot for level milestones"
VERIFY_BUTTON_TEXT = "Are you a ClanMaster, Looking for member? Click Verify button"
LF_CLAN_BUTTON_TEXT = "Looking for Clan, click LF Clan to find desired clan"
PERSISTENT_VIEWS_REGISTERED = False

# Titles awarded at (or above) milestone levels. The highest milestone not exceeding
# the user's current level determines their title.
LEVEL_TITLES = {
    1: "Trainee",
    3: "Rookie",
    5: "Mover",
    10: "Performer",
    15: "Rising",
    30: "Icon",
    40: "Elite",
    50: "Master",
    70: "Savage",
    80: "Champion",
    90: "Grand Champion",
    100: "World Class",
    110: "Legend",
    120: "Mythic",
    130: "Immortal",
    140: "Ascendant",
    150: "Transcendent",
    160: "Celestial",
    170: "Ethereal",
    180: "Cosmic",
    190: "Apex",
    200: "Infinite"
}

MEME_THEMES = {
    "community": [
        "Sabi nila tahimik daw iDatePH Revival, tapos pag-open mo ng #general may 300 unread na agad. Solid.",
        "Quick check lang daw sa server, tapos pagdilat mo may tatlong clan invite at ubos na tulog mo.",
        "Starter pack ng iDatePH Revival: isang hype ping, biglang VC tambay, at sampung tao na 'real quick lang'.",
        "Yung 'last game na' sa server, next thing you know umaga na pala sa Pinas.",
    ],
    "grind": [
        "Nagtatry ka mag-touch grass, pero iDatePH Revival be like: 'Boss, may daily XP pa tayo.'",
        "Compute ka pa ng XP/hour na parang scientist, tapos nadistract kasi ang kulit sa voice.",
        "Leveling routine: chat, voice, kain, balik grind, repeat hanggang title upgrade.",
        "Ikaw: 'Matutulog ako maaga.' Leaderboard: 'Sure ka ba dyan?'",
    ],
    "clan": [
        "Pagkapost ng LF Clan mo, after 5 seconds may 'bro check DMs' na agad.",
        "Lahat ng clan: 'Chill lang kami.' Also lahat ng clan: 3-hour mandatory VC.",
        "Sabi ng clan nyo 'casual lang', tapos may nilapag na 20-point strategy doc.",
        "Yung clanmate mong 'brb lang' pero bumalik next event season na.",
    ],
    "recruitment": [
        "Recruitment channel pag sweldo: mas mabilis pa sa concert ticket selling.",
        "Clan leader: 'Need active members.' Same leader: AFK pag raid call.",
        "Yung new recruit na 'chill lang ako', tapos after 2 days top chatter na.",
        "Recruitment logic sa iDatePH Revival: vibe check muna, stats later.",
    ],
    "voice": [
        "Pumasok ka sa voice for 5 minutes lang, ayun 3 hours ka na kasi may kwentuhan session.",
        "VC mood: may naglalaro, may kumakanta, may nagla-life advice na walang preno.",
        "Pag sinabi nilang 'mic check', biglang lahat podcast host ang energy.",
        "Voice chat sa iDatePH Revival, dito ang 'AFK' naging personality.",
    ],
    "events": [
        "Pag may event announcement, biglang lahat strategist at analyst.",
        "Plan: 30 mins practice. Reality: memes, konting gulo, tapos panalo pa rin somehow.",
        "Event day na, tapos may magtatanong ulit: 'Anong oras nga ulit?'",
        "Events sa iDatePH Revival: 50% prep, 50% panic, 100% core memory.",
    ],
}

MEME_THEME_ROTATION = ["community", "grind", "clan", "recruitment", "voice", "events"]

MEME_SITUATION_KEYWORDS = {
    "grind": "grind",
    "xp": "grind",
    "level": "grind",
    "rank": "grind",
    "clan": "clan",
    "member": "recruitment",
    "recruit": "recruitment",
    "verify": "recruitment",
    "voice": "voice",
    "vc": "voice",
    "event": "events",
    "raid": "events",
}

MEME_SPECIAL_SITUATION_ALIASES = {
    "chinese_new_year": (
        "chinese new year",
        "lunar new year",
        "cny",
        "gong xi fa cai",
        "spring festival",
    ),
}

MEME_SPECIAL_SITUATION_LINES = {
    "chinese_new_year": [
        "Chinese New Year prep sa server: may pa-red packet jokes pero ang tunay na goal ay red rank sa leaderboard.",
        "CNY reunion daw chill lang, pero sa VC parang family karaoke finals hanggang umaga.",
        "Lunar New Year energy: tikoy on one hand, grind plan on the other hand.",
        "Gong Xi Fa Cai sa lahat, pero yung pinaka-swerte today yung naka-unmute habang may event call.",
        "Chinese New Year be like: fireworks sa labas, notification storm sa Discord sa loob.",
    ],
}

MEME_GENERIC_SITUATION_TEMPLATES = [
    "Sa topic na '{situation}', yung plano mabilis lang dapat, pero naging whole season arc.",
    "Pag usapang '{situation}' sa server, automatic lahat biglang analyst at coach.",
    "Real talk sa '{situation}': one message lang sana, tapos naging 200-message debate.",
    "Yung '{situation}' na akala mo casual lang, pero naging core memory ng buong server.",
]

PH_TIME_OFFSET = timedelta(hours=8)
TAGALOG_MEME_OPENERS = [
    "Hoy mga lods, meme drop:",
    "Sige na nga, meme muna:",
    "Eto na, para good vibes:",
    "Real talk lang:",
]

MEME_IMAGE_PALETTES = [
    ((255, 183, 3), (251, 133, 0)),
    ((131, 56, 236), (58, 12, 163)),
    ((6, 214, 160), (17, 138, 178)),
    ((239, 71, 111), (255, 209, 102)),
    ((41, 50, 65), (75, 101, 132)),
]
MEME_PHOTO_DIR = Path("meme_photos")
MEME_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MEME_CANVAS_SIZE = (1080, 1350)
MEME_TOP_PANEL_RATIO = 0.58
MEME_PUNCHLINES = [
    "HAHAHAHA RELATE",
    "ARAY KO NAMAN",
    "SOBRANG TOTOO",
    "LITERAL NA AKO YAN",
]


def get_title(level):
    """Return the highest title unlocked at or below the given level."""
    unlocked_levels = [lvl for lvl in LEVEL_TITLES if level >= lvl]
    if not unlocked_levels:
        return "Newcomer"
    return LEVEL_TITLES[max(unlocked_levels)]


def build_progress_bar(current, total, length=12):
    """Return a compact text progress bar and percent."""
    if total <= 0:
        return "█" * length, 100.0

    ratio = max(0.0, min(1.0, current / total))
    filled = int(round(ratio * length))
    bar = ("█" * filled) + ("░" * (length - filled))
    return bar, ratio * 100


def format_duration(seconds):
    """Format seconds into a compact h/m/s string."""
    total_seconds = int(max(0, seconds))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    secs = total_seconds % 60

    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _normalize_situation_text(situation):
    return " ".join(str(situation or "").strip().lower().split())


def _resolve_special_meme_situation(situation):
    normalized = _normalize_situation_text(situation)
    if not normalized:
        return None

    for special_key, aliases in MEME_SPECIAL_SITUATION_ALIASES.items():
        for alias in aliases:
            alias_text = _normalize_situation_text(alias)
            if alias_text and alias_text in normalized:
                return special_key
    return None


def resolve_meme_theme(situation):
    """Pick a meme theme from situation text; fallback to rotating default."""
    normalized = _normalize_situation_text(situation)
    for keyword, theme in MEME_SITUATION_KEYWORDS.items():
        if keyword in normalized:
            return theme

    today_ph = datetime.utcnow() + PH_TIME_OFFSET
    return MEME_THEME_ROTATION[today_ph.toordinal() % len(MEME_THEME_ROTATION)]


def get_random_meme(situation=""):
    """Return a random meme line and metadata for this request."""
    raw_situation = " ".join(str(situation or "").strip().split())
    normalized_situation = _normalize_situation_text(raw_situation)
    now_ph = datetime.utcnow() + PH_TIME_OFFSET
    seed = secrets.randbelow(2**31)

    if normalized_situation:
        special_key = _resolve_special_meme_situation(normalized_situation)
        if special_key:
            lines = MEME_SPECIAL_SITUATION_LINES.get(special_key, [])
            if lines:
                line = lines[secrets.randbelow(len(lines))]
                return special_key, line, now_ph, seed

        safe_situation = raw_situation[:80] + "..." if len(raw_situation) > 80 else raw_situation
        template = MEME_GENERIC_SITUATION_TEMPLATES[
            secrets.randbelow(len(MEME_GENERIC_SITUATION_TEMPLATES))
        ]
        return resolve_meme_theme(normalized_situation), template.format(situation=safe_situation), now_ph, seed

    theme = resolve_meme_theme(normalized_situation)
    memes = MEME_THEMES.get(theme, MEME_THEMES["community"])
    meme_index = secrets.randbelow(len(memes))
    return theme, memes[meme_index], now_ph, seed


def _blend_color(c1, c2, t):
    return (
        int(c1[0] + (c2[0] - c1[0]) * t),
        int(c1[1] + (c2[1] - c1[1]) * t),
        int(c1[2] + (c2[2] - c1[2]) * t),
    )


def _wrap_text(draw, text, font, max_width):
    words = text.split()
    lines = []
    current = []

    for word in words:
        trial = " ".join(current + [word]).strip()
        if not trial:
            continue
        bbox = draw.textbbox((0, 0), trial, font=font)
        width = bbox[2] - bbox[0]
        if width <= max_width or not current:
            current.append(word)
        else:
            lines.append(" ".join(current))
            current = [word]

    if current:
        lines.append(" ".join(current))

    return lines


def _load_meme_font(size):
    bundled_candidates = []
    if Path("meme_fonts").exists():
        bundled_candidates.extend(
            str(path) for path in sorted(Path("meme_fonts").glob("*.ttf"))
        )
        bundled_candidates.extend(
            str(path) for path in sorted(Path("meme_fonts").glob("*.otf"))
        )

    font_candidates = bundled_candidates + [
        "DejaVuSans-Bold.ttf",
        "DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "C:/Windows/Fonts/impact.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for font_path in dict.fromkeys(font_candidates):
        try:
            return ImageFont.truetype(font_path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _get_meme_photo(seed, width, height):
    """Load a deterministic local photo for meme bottom panel."""
    if not MEME_PHOTO_DIR.exists() or not MEME_PHOTO_DIR.is_dir():
        return None

    files = sorted(
        p for p in MEME_PHOTO_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in MEME_PHOTO_EXTENSIONS
    )
    if not files:
        return None

    chosen = files[seed % len(files)]
    try:
        with Image.open(chosen) as source:
            source = source.convert("RGB")
            resample = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS
            return ImageOps.fit(source, (width, height), method=resample)
    except Exception:
        return None


def _has_local_meme_photos():
    if not MEME_PHOTO_DIR.exists() or not MEME_PHOTO_DIR.is_dir():
        return False
    return any(
        p.is_file() and p.suffix.lower() in MEME_PHOTO_EXTENSIONS
        for p in MEME_PHOTO_DIR.iterdir()
    )


def _split_meme_text(text):
    """Split opener and body for top-panel styling."""
    raw = (text or "").strip()
    if ":" in raw:
        opener, body = raw.split(":", 1)
        opener = opener.strip()
        body = body.strip()
        return opener, body
    return "Meme Drop", raw


def _draw_text_with_shadow(
    draw,
    x,
    y,
    text,
    font,
    fill,
    shadow=(0, 0, 0),
    shadow_offset=(4, 4),
    stroke_width=2,
    stroke_fill=(0, 0, 0),
):
    sx, sy = shadow_offset
    draw.text((x + sx, y + sy), text, font=font, fill=shadow)
    draw.text(
        (x, y),
        text,
        font=font,
        fill=fill,
        stroke_width=stroke_width,
        stroke_fill=stroke_fill,
    )


def create_meme_image(text, seed):
    """Create a portrait meme card with punchy typography and return PNG bytes."""
    width, height = MEME_CANVAS_SIZE
    top_height = int(height * MEME_TOP_PANEL_RATIO)
    bottom_height = height - top_height

    image = Image.new("RGB", (width, height), (0, 0, 0))
    draw = ImageDraw.Draw(image)

    # Top panel background: dark gradient + accent border
    top_a = (8, 8, 8)
    top_b = (22, 22, 22)
    for y in range(top_height):
        ratio = y / max(1, top_height - 1)
        draw.line([(0, y), (width, y)], fill=_blend_color(top_a, top_b, ratio))

    draw.rectangle([(18, 18), (width - 18, top_height - 18)], outline=(247, 191, 66), width=4)

    photo = _get_meme_photo(seed, width, bottom_height)
    if photo is not None:
        image.paste(photo, (0, top_height))
    else:
        # Better fallback: brighter gradient with playful circles
        color_a, color_b = MEME_IMAGE_PALETTES[seed % len(MEME_IMAGE_PALETTES)]
        for y in range(bottom_height):
            ratio = y / max(1, (bottom_height - 1))
            draw.line(
                [(0, top_height + y), (width, top_height + y)],
                fill=_blend_color(color_a, color_b, ratio)
            )
        for i in range(8):
            cx = (i * 137 + seed * 53) % width
            cy = top_height + ((i * 97 + seed * 31) % bottom_height)
            r = 34 + ((i * 13 + seed) % 28)
            draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=(255, 255, 255), width=3)

    draw.line([(0, top_height), (width, top_height)], fill=(247, 191, 66), width=6)

    # Sticker accents
    sticker_font = _load_meme_font(34)
    draw.ellipse([(48, 54), (220, 226)], fill=(255, 87, 87), outline=(255, 255, 255), width=3)
    _draw_text_with_shadow(draw, 84, 115, "HAHA", sticker_font, fill=(255, 255, 255), stroke_width=1)
    draw.ellipse([(width - 238, 54), (width - 66, 226)], fill=(255, 193, 7), outline=(255, 255, 255), width=3)
    _draw_text_with_shadow(draw, width - 206, 115, "OMG", sticker_font, fill=(0, 0, 0), stroke_width=1, stroke_fill=(255, 255, 255))

    opener, body_text = _split_meme_text(text)
    body_text = body_text if body_text else opener
    punchline = MEME_PUNCHLINES[seed % len(MEME_PUNCHLINES)]

    max_text_width = width - 130
    available_height = top_height - 270

    opener_font = _load_meme_font(88)
    body_font = _load_meme_font(68)
    punch_font = _load_meme_font(78)
    opener_lines = []
    body_lines = []
    punch_lines = []

    opener_size = 88
    while opener_size >= 48:
        body_size = max(40, int(opener_size * 0.75))
        punch_size = max(44, int(opener_size * 0.86))
        opener_font = _load_meme_font(opener_size)
        body_font = _load_meme_font(body_size)
        punch_font = _load_meme_font(punch_size)

        opener_lines = _wrap_text(draw, opener.upper(), opener_font, max_text_width)
        body_lines = _wrap_text(draw, body_text, body_font, max_text_width)
        punch_lines = _wrap_text(draw, punchline, punch_font, max_text_width)

        opener_spacing = int(opener_size * 0.22)
        body_spacing = int(body_size * 0.24)
        punch_spacing = int(punch_size * 0.2)
        block_gap = 22

        def block_height(lines, font, spacing):
            h = 0
            for i, ln in enumerate(lines):
                bb = draw.textbbox((0, 0), ln, font=font)
                h += (bb[3] - bb[1]) + (spacing if i < len(lines) - 1 else 0)
            return h

        total_h = (
            block_height(opener_lines, opener_font, opener_spacing)
            + block_gap
            + block_height(body_lines, body_font, body_spacing)
            + block_gap
            + block_height(punch_lines, punch_font, punch_spacing)
        )
        if total_h <= available_height:
            break
        opener_size -= 4

    y = 150 + max(0, (available_height - total_h) // 2)

    def draw_centered_block(lines, font, color, spacing, y_start):
        y_pos = y_start
        for line in lines:
            bb = draw.textbbox((0, 0), line, font=font)
            line_w = bb[2] - bb[0]
            line_h = bb[3] - bb[1]
            x = (width - line_w) // 2
            _draw_text_with_shadow(
                draw,
                x,
                y_pos,
                line,
                font=font,
                fill=color,
                shadow=(0, 0, 0),
                shadow_offset=(3, 3),
                stroke_width=2,
                stroke_fill=(0, 0, 0),
            )
            y_pos += line_h + spacing
        return y_pos

    y = draw_centered_block(opener_lines, opener_font, (247, 191, 66), opener_spacing, y)
    y += 22
    y = draw_centered_block(body_lines, body_font, (243, 243, 243), body_spacing, y)
    y += 22
    draw_centered_block(punch_lines, punch_font, (247, 191, 66), punch_spacing, y)

    # Bottom-right watermark chip
    watermark = "iDatePH Revival"
    font_tag = _load_meme_font(28)
    wm_bbox = draw.textbbox((0, 0), watermark, font=font_tag)
    wm_w = wm_bbox[2] - wm_bbox[0]
    wm_h = wm_bbox[3] - wm_bbox[1]
    chip_x2 = width - 26
    chip_y2 = height - 26
    chip_x1 = chip_x2 - wm_w - 30
    chip_y1 = chip_y2 - wm_h - 14
    draw.rounded_rectangle([(chip_x1, chip_y1), (chip_x2, chip_y2)], radius=14, fill=(0, 0, 0), outline=(255, 255, 255), width=2)
    draw.text((chip_x1 + 15, chip_y1 + 6), watermark, font=font_tag, fill=(255, 255, 255))

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    output.seek(0)
    return output


def _extract_applicant_id_from_embed(message):
    """Read applicant user ID from submission embed field."""
    if not message.embeds:
        return None

    embed = message.embeds[0]
    for field in embed.fields:
        if field.name.lower() == "applicant id":
            raw = str(field.value).strip()
            if raw.isdigit():
                return int(raw)
    return None


def _set_review_status_field(embed, text):
    """Upsert the review status field in an embed."""
    status_index = None
    for i, field in enumerate(embed.fields):
        if field.name == "Review Status":
            status_index = i
            break

    if status_index is None:
        embed.add_field(name="Review Status", value=text, inline=False)
    else:
        embed.set_field_at(status_index, name="Review Status", value=text, inline=False)


class VerifyApplicationModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Verify Application")
        self.clan_name = discord.ui.TextInput(
            label="Clan",
            placeholder="Enter your clan name",
            required=True,
            max_length=100
        )
        self.clan_tag = discord.ui.TextInput(
            label="Tag",
            placeholder="Pick a unique tag (letters/numbers, up to 8 chars)",
            required=True,
            max_length=8
        )
        self.ign = discord.ui.TextInput(
            label="What is your IGN",
            placeholder="Put your In-Game name",
            required=True,
            max_length=100
        )
        self.current_level = discord.ui.TextInput(
            label="Current Level In-game",
            placeholder="Enter your current in-game level",
            required=True,
            max_length=50
        )
        self.add_item(self.clan_name)
        self.add_item(self.clan_tag)
        self.add_item(self.ign)
        self.add_item(self.current_level)

    async def on_submit(self, interaction: discord.Interaction):
        tag = self.clan_tag.value.strip()
        clan = self.clan_name.value.strip()
        ign = self.ign.value.strip()
        current_level = self.current_level.value.strip()

        if not re.fullmatch(r"[A-Za-z0-9]{1,8}", tag):
            await interaction.response.send_message(
                "❌ Tag must be letters/numbers only, up to 8 characters.",
                ephemeral=True
            )
            return

        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ This form can only be used in a server.", ephemeral=True)
            return

        review_channel = guild.get_channel(VERIFY_REVIEW_CHANNEL_ID) or bot.get_channel(VERIFY_REVIEW_CHANNEL_ID)
        if not review_channel:
            await interaction.response.send_message("❌ Review channel is not configured or not found.", ephemeral=True)
            return

        embed = discord.Embed(
            title="📝 Verify Request",
            description=f"New verify request from {interaction.user.mention}",
            color=discord.Color.orange(),
            timestamp=datetime.now()
        )
        embed.add_field(name="Applicant", value=f"{interaction.user.mention}", inline=True)
        embed.add_field(name="Applicant ID", value=str(interaction.user.id), inline=True)
        embed.add_field(name="Clan Name", value=clan, inline=False)
        embed.add_field(name="Tag", value=tag, inline=True)
        embed.add_field(name="IGN", value=ign, inline=True)
        embed.add_field(name="Current Level In-game", value=current_level, inline=True)
        embed.add_field(name="Review Status", value="Pending", inline=False)
        embed.set_footer(text="Admin review required")

        try:
            await review_channel.send(embed=embed, view=VerifyReviewView())
            await interaction.response.send_message("✅ Your verify request has been sent for admin review.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ I don't have permission to send to the review channel.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Failed to submit verify request: {e}", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print("❌ VerifyApplicationModal error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Verify form error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Verify form error: {error}", ephemeral=True)
        except Exception:
            pass


class VerifyStartView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success, custom_id="verify_start_button")
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = VerifyApplicationModal()
        await interaction.response.send_modal(modal)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        print("❌ VerifyStartView error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Verify button error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Verify button error: {error}", ephemeral=True)
        except Exception:
            pass


class VerifyReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _ensure_admin(self, interaction: discord.Interaction):
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if member is None and interaction.guild:
            member = interaction.guild.get_member(interaction.user.id)

        if member is None:
            await interaction.response.send_message("❌ Could not validate your server roles for this action.", ephemeral=True)
            return False

        has_review_role = any(
            (role.id in VERIFY_REVIEWER_ROLE_IDS) or (role.name.lower() in VERIFY_REVIEWER_ROLE_NAMES)
            for role in member.roles
        )
        if not (member.guild_permissions.administrator or has_review_role):
            await interaction.response.send_message(
                "❌ Only admins or Operations Manager can review verify requests.",
                ephemeral=True
            )
            return False
        return True

    async def _finalize_review(self, interaction: discord.Interaction, review_message: discord.Message, approved: bool, reason: str = None):
        applicant_id = _extract_applicant_id_from_embed(review_message)
        if not applicant_id:
            await interaction.response.send_message("❌ Could not read applicant ID from request.", ephemeral=True)
            return

        embed = review_message.embeds[0] if review_message.embeds else discord.Embed(title="Verify Request")

        if approved:
            member = interaction.guild.get_member(applicant_id)
            if member is None:
                try:
                    member = await interaction.guild.fetch_member(applicant_id)
                except Exception:
                    member = None

            role = interaction.guild.get_role(VERIFY_APPROVED_ROLE_ID)
            if not role:
                await interaction.response.send_message("❌ Approved role not found in this server.", ephemeral=True)
                return

            if not member:
                await interaction.response.send_message("❌ Applicant is no longer in this server.", ephemeral=True)
                return

            try:
                await member.add_roles(role, reason=f"Verify approved by {interaction.user}")
            except discord.Forbidden:
                await interaction.response.send_message("❌ Missing permission to assign the approved role.", ephemeral=True)
                return
            except Exception as e:
                await interaction.response.send_message(f"❌ Failed to assign role: {e}", ephemeral=True)
                return

            _set_review_status_field(embed, f"✅ Accepted by {interaction.user.mention}")
            embed.color = discord.Color.green()
            review_text = f"✅ Accepted. Role <@&{VERIFY_APPROVED_ROLE_ID}> assigned to <@{applicant_id}>."

            # DM applicant about successful verification and recruitment posting access.
            dm_sent = False
            dm_error = None
            try:
                guild_name = interaction.guild.name if interaction.guild else "the server"
                guild_icon = interaction.guild.icon.url if interaction.guild and interaction.guild.icon else None
                recruitment_link = (
                    f"https://discord.com/channels/{interaction.guild.id}/{RECRUITMENT_CHANNEL_ID}"
                    if interaction.guild else
                    "https://discord.com/channels/1440884686304837816/1461009860148723804"
                )
                approved_embed = discord.Embed(
                    title="Application Review Update",
                    description="### ✅ Verification Approved\nYour request has been reviewed by staff.",
                    color=discord.Color.from_rgb(87, 242, 135),
                    timestamp=datetime.now()
                )
                approved_embed.set_author(name=guild_name, icon_url=guild_icon or discord.Embed.Empty)
                approved_embed.add_field(name="Status", value="`Approved`", inline=True)
                approved_embed.add_field(name="Type", value="`Verify Application`", inline=True)
                approved_embed.add_field(
                    name="What you can do now",
                    value=f"You can now post for recruitment in <#{RECRUITMENT_CHANNEL_ID}>.",
                    inline=False
                )
                approved_embed.add_field(
                    name="Recruitment Channel",
                    value=f"[Open channel]({recruitment_link})",
                    inline=False
                )
                approved_embed.set_footer(text="Congrats, you're all set.")
                if guild_icon:
                    approved_embed.set_thumbnail(url=guild_icon)

                target_user = bot.get_user(applicant_id) or member
                if target_user is None:
                    try:
                        target_user = await bot.fetch_user(applicant_id)
                    except Exception as e:
                        dm_error = e

                if target_user:
                    dm_channel = await target_user.create_dm()
                    await dm_channel.send(embed=approved_embed)
                    await dm_channel.send(
                        "Your role is activated and you can now post for recruitment here: "
                        f"{recruitment_link}"
                    )
                    dm_sent = True
            except Exception as e:
                dm_error = e

            if dm_sent:
                print(f"✅ Approval DM sent to user ID {applicant_id}")
                review_text += " Applicant was notified via DM."
            elif dm_error:
                print(f"❌ Approval DM failed for user ID {applicant_id}: {dm_error}")
                review_text += f" Couldn't DM applicant ({dm_error})."
        else:
            reason_text = reason.strip() if reason else "No reason provided."
            _set_review_status_field(
                embed,
                f"❌ Rejected by {interaction.user.mention}\nReason: {reason_text}"
            )
            embed.color = discord.Color.red()
            review_text = "❌ Rejected. No role assigned."

            dm_sent = False
            dm_error = None
            applicant_member = interaction.guild.get_member(applicant_id)
            target_user = applicant_member
            if target_user is None:
                target_user = bot.get_user(applicant_id)
            if target_user is None:
                try:
                    target_user = await bot.fetch_user(applicant_id)
                except Exception as e:
                    dm_error = e

            if target_user:
                try:
                    guild_name = interaction.guild.name if interaction.guild else "the server"
                    guild_icon = interaction.guild.icon.url if interaction.guild and interaction.guild.icon else None
                    safe_reason = reason_text.strip() or "No reason provided."
                    safe_reason = safe_reason.replace("```", "'''")
                    if len(safe_reason) > 900:
                        safe_reason = safe_reason[:897] + "..."

                    dm_embed = discord.Embed(
                        title="Application Review Update",
                        description="### ❌ Verification Not Approved\nYour request has been reviewed by staff.",
                        color=discord.Color.from_rgb(237, 66, 69),
                        timestamp=datetime.now()
                    )
                    dm_embed.set_author(name=guild_name, icon_url=guild_icon or discord.Embed.Empty)
                    dm_embed.add_field(name="Status", value="`Declined`", inline=True)
                    dm_embed.add_field(name="Type", value="`Verify Application`", inline=True)
                    dm_embed.add_field(name="Reason", value=f"```{safe_reason}```", inline=False)
                    dm_embed.add_field(
                        name="Next Step",
                        value="You can update your details and submit a new verify form anytime.",
                        inline=False
                    )
                    dm_embed.set_footer(text="Need help? Contact a server admin.")
                    if guild_icon:
                        dm_embed.set_thumbnail(url=guild_icon)

                    await target_user.send(embed=dm_embed)
                    dm_sent = True
                except Exception as e:
                    dm_error = e

            if dm_sent:
                review_text += " Applicant was notified via DM."
            elif dm_error:
                review_text += f" Couldn't DM applicant ({dm_error})."

        for child in self.children:
            child.disabled = True

        await review_message.edit(embed=embed, view=self)
        await interaction.response.send_message(review_text, ephemeral=True)

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="verify_review_accept")
    async def accept_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_admin(interaction):
            return
        await self._finalize_review(interaction, interaction.message, approved=True)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, custom_id="verify_review_reject")
    async def reject_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_admin(interaction):
            return
        await interaction.response.send_modal(VerifyRejectReasonModal(self, interaction.message.id))

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        print("❌ VerifyReviewView error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Review action error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Review action error: {error}", ephemeral=True)
        except Exception:
            pass


class VerifyRejectReasonModal(discord.ui.Modal):
    def __init__(self, review_view: VerifyReviewView, review_message_id: int):
        super().__init__(title="Reject Verify Request")
        self.review_view = review_view
        self.review_message_id = review_message_id
        self.reason = discord.ui.TextInput(
            label="Reason for rejection",
            placeholder="Enter the reason to send to the applicant",
            required=True,
            max_length=200
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("❌ This action can only be used in a server.", ephemeral=True)
            return

        try:
            review_message = await interaction.channel.fetch_message(self.review_message_id)
        except Exception:
            await interaction.response.send_message("❌ Could not find the verify request message.", ephemeral=True)
            return

        await self.review_view._finalize_review(
            interaction,
            review_message,
            approved=False,
            reason=self.reason.value
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print("❌ VerifyRejectReasonModal error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Reject reason error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Reject reason error: {error}", ephemeral=True)
        except Exception:
            pass


class LFClanRoleView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="LF Clan", style=discord.ButtonStyle.primary, custom_id="lf_clan_role_button")
    async def lf_clan_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ This button can only be used in a server.", ephemeral=True)
            return

        role = guild.get_role(LF_CLAN_ROLE_ID)
        if not role:
            await interaction.response.send_message("❌ LF Clan role not found.", ephemeral=True)
            return

        member = interaction.user if isinstance(interaction.user, discord.Member) else guild.get_member(interaction.user.id)
        if not member:
            await interaction.response.send_message("❌ Could not find your member profile in this server.", ephemeral=True)
            return

        if role in member.roles:
            await interaction.response.send_message(f"ℹ️ You already have {role.mention}.", ephemeral=True)
            return

        try:
            await member.add_roles(role, reason="User clicked LF Clan button")
            await interaction.response.send_message(f"✅ You now have {role.mention}.", ephemeral=True)
        except discord.Forbidden:
            await interaction.response.send_message("❌ I don't have permission to assign that role.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Failed to assign role: {e}", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        print("❌ LFClanRoleView error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ LF Clan button error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ LF Clan button error: {error}", ephemeral=True)
        except Exception:
            pass


# ── Confession System ──
CONFESSION_CHANNEL_ID = 1476191086904082502  # Channel where anonymous confessions are posted
CONFESSION_GUIDELINES_CHANNEL_ID = 1476192753586143242  # Channel where guidelines + agree button are posted
CONFESSION_ACCESS_ROLE_ID = 1476193269754101781  # Role granted on agree — allows access to confession channel
CONFESSION_LOG_CHANNEL_ID = 1480221320057978911  # Channel where confession logs (with real identity) are sent
CONFESSION_LOG_CHANNEL_ID_2 = 1480739784266743898  # Second channel where confession logs are also sent
CONFESSION_ACTION_LOG_CHANNEL_ID = 1480591169644924978  # Channel for warning/ban action logs
CONFESSION_ACTION_LOG_CHANNEL_ID_2 = 1481188673478201517  # Second channel for warning/ban action logs
_BOT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFESSION_BANS_FILE = os.path.join(_BOT_DIR, "confession_bans.json")
CONFESSION_COUNTER_FILE = os.path.join(_BOT_DIR, "confession_counter.json")
CONFESSION_WARNINGS_FILE = os.path.join(_BOT_DIR, "confession_warnings.json")
CONFESSION_AUTO_BAN_THRESHOLD = 3  # Auto-ban after this many warnings
CONFESSION_MOD_ROLE_IDS = {1446733022878502924, 1456663820343967744}  # Roles allowed to use warn commands

# Load confession bans
def _load_confession_bans():
    try:
        with open(CONFESSION_BANS_FILE, 'r') as f:
            return set(json.load(f))
    except Exception:
        return set()

def _save_confession_bans(bans):
    try:
        with open(CONFESSION_BANS_FILE, 'w') as f:
            json.dump(list(bans), f)
    except Exception as e:
        print(f"⚠️ Failed to save confession bans: {e}")

confession_bans = _load_confession_bans()

# Load / save confession warnings
def _load_confession_warnings():
    try:
        with open(CONFESSION_WARNINGS_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return {}

def _save_confession_warnings(warnings):
    try:
        with open(CONFESSION_WARNINGS_FILE, 'w') as f:
            json.dump(warnings, f)
    except Exception as e:
        print(f"⚠️ Failed to save confession warnings: {e}")

confession_warnings = _load_confession_warnings()

def _add_confession_warning(user_id):
    """Add a warning to a user. Returns (new_count, auto_banned)."""
    uid = str(user_id)
    confession_warnings[uid] = confession_warnings.get(uid, 0) + 1
    _save_confession_warnings(confession_warnings)
    count = confession_warnings[uid]
    auto_banned = False
    if count >= CONFESSION_AUTO_BAN_THRESHOLD:
        confession_bans.add(uid)
        _save_confession_bans(confession_bans)
        auto_banned = True
    return count, auto_banned

def _get_confession_warning_count(user_id):
    return confession_warnings.get(str(user_id), 0)

def _clear_confession_warnings(user_id):
    uid = str(user_id)
    if uid in confession_warnings:
        del confession_warnings[uid]
        _save_confession_warnings(confession_warnings)

async def _send_confession_action_log(action, user, admin, reason=None, details=None):
    """Send a warning/ban action log to the admin action log channels."""
    try:
        color_map = {
            "WARNING": discord.Color.from_str("#ffa500"),
            "AUTO-BAN": discord.Color.from_str("#ff0000"),
            "BAN": discord.Color.from_str("#cc0000"),
            "UNBAN": discord.Color.from_str("#2ecc71"),
            "CLEAR WARNINGS": discord.Color.from_str("#3498db"),
        }

        embed = discord.Embed(
            title=f"⚠️ Confession Moderation — {action}",
            color=color_map.get(action, discord.Color.greyple()),
            timestamp=datetime.now(),
        )
        embed.add_field(name="User", value=f"{user.mention} (`{user}` / `{user.id}`)", inline=False)
        embed.add_field(name="Action By", value=f"{admin.mention}", inline=True)
        embed.add_field(name="Action", value=f"`{action}`", inline=True)
        if reason:
            embed.add_field(name="Reason", value=reason[:1024], inline=False)
        if details:
            embed.add_field(name="Details", value=details[:1024], inline=False)
        embed.set_footer(text="Confession Moderation Log")

        for ch_id in [CONFESSION_ACTION_LOG_CHANNEL_ID, CONFESSION_ACTION_LOG_CHANNEL_ID_2]:
            try:
                log_channel = bot.get_channel(ch_id)
                if log_channel:
                    await log_channel.send(embed=embed)
                else:
                    print(f"⚠️ Confession action log channel {ch_id} not found.")
            except Exception as e:
                print(f"⚠️ Failed to send confession action log to channel {ch_id}: {e}")
    except Exception as e:
        print(f"⚠️ Error preparing confession action log: {e}")

def _get_next_confession_number():
    """Get and increment the confession counter."""
    try:
        with open(CONFESSION_COUNTER_FILE, 'r') as f:
            data = json.load(f)
            num = data.get("next", 1)
    except Exception:
        num = 1
    # Save incremented counter
    try:
        with open(CONFESSION_COUNTER_FILE, 'w') as f:
            json.dump({"next": num + 1}, f)
    except Exception as e:
        print(f"⚠️ Failed to save confession counter: {e}")
    return num

def _confession_number_exists(confession_number):
    """Check if a confession number has been used (i.e. is less than the next counter value)."""
    try:
        with open(CONFESSION_COUNTER_FILE, 'r') as f:
            data = json.load(f)
            return 1 <= confession_number < data.get("next", 1)
    except Exception:
        return False

async def _send_confession_log_to_channel(confession_number, user, content, is_reply=False, reply_to=None):
    """Send confession log details to the admin log channels."""
    embed = discord.Embed(
        title=f"📋 Confession Log #{confession_number}",
        color=discord.Color.from_str("#ff6b6b") if not is_reply else discord.Color.from_str("#5865f2"),
        timestamp=datetime.now(),
    )
    embed.add_field(name="Confession #", value=str(confession_number), inline=True)
    embed.add_field(name="User ID", value=str(user.id), inline=True)
    embed.add_field(name="Username", value=str(user), inline=True)
    embed.add_field(name="Display Name", value=getattr(user, 'display_name', str(user)), inline=True)
    if is_reply and reply_to is not None:
        embed.add_field(name="Reply To", value=f"Confession #{reply_to}", inline=True)
    embed.add_field(name="Content", value=content[:1024], inline=False)
    embed.set_footer(text="Confession Log • Confidential")

    for ch_id in (CONFESSION_LOG_CHANNEL_ID, CONFESSION_LOG_CHANNEL_ID_2):
        try:
            log_channel = bot.get_channel(ch_id)
            if not log_channel:
                print(f"⚠️ Confession log channel {ch_id} not found.")
                continue
            await log_channel.send(embed=embed)
        except Exception as e:
            print(f"⚠️ Failed to send confession log #{confession_number} to channel {ch_id}: {e}")


class ConfessionModal(discord.ui.Modal, title="📝 Submit a Confession"):
    """Modal popup for typing a confession."""
    confession_text = discord.ui.TextInput(
        label="Your Confession",
        placeholder="Type your anonymous confession here...",
        style=discord.TextStyle.long,
        required=True,
        min_length=1,
        max_length=2000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        user_id = str(user.id)

        # Check if user is banned from confessing
        if user_id in confession_bans:
            await interaction.response.send_message(
                "❌ You have been banned from submitting confessions.", ephemeral=True
            )
            return

        confession_number = _get_next_confession_number()
        content = str(self.confession_text)

        # Post anonymously in the confession channel
        channel = bot.get_channel(CONFESSION_CHANNEL_ID)
        if not channel:
            await interaction.response.send_message(
                "❌ Confession channel not found. Contact an admin.", ephemeral=True
            )
            return

        embed = discord.Embed(
            description=content,
            color=discord.Color.from_str("#2b2d31"),
            timestamp=datetime.now(),
        )
        embed.set_author(name=f"Anonymous Confession #{confession_number}", icon_url="https://cdn.discordapp.com/embed/avatars/0.png")
        embed.set_footer(text=f"Confession #{confession_number} • Use /confess to submit your own")

        try:
            msg = await channel.send(embed=embed)
            # Add reaction for engagement
            try:
                await msg.add_reaction("❤️")
            except Exception:
                pass
        except Exception as e:
            await interaction.response.send_message(
                f"❌ Failed to post confession: {e}", ephemeral=True
            )
            return

        # Send log to admin log channel
        await _send_confession_log_to_channel(confession_number, user, content)

        await interaction.response.send_message(
            f"✅ Your confession **#{confession_number}** has been posted anonymously!",
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print(f"❌ ConfessionModal error: {error}")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send("❌ Something went wrong submitting your confession.", ephemeral=True)
            else:
                await interaction.response.send_message("❌ Something went wrong submitting your confession.", ephemeral=True)
        except Exception:
            pass


class ConfessionReplyModal(discord.ui.Modal, title="💬 Reply to a Confession"):
    """Modal popup for replying to a confession anonymously."""
    target_number = discord.ui.TextInput(
        label="Confession # to reply to",
        placeholder="e.g. 5",
        style=discord.TextStyle.short,
        required=True,
        max_length=10,
    )
    reply_text = discord.ui.TextInput(
        label="Your Anonymous Reply",
        placeholder="Type your anonymous reply here...",
        style=discord.TextStyle.long,
        required=True,
        min_length=1,
        max_length=2000,
    )

    async def on_submit(self, interaction: discord.Interaction):
        user = interaction.user
        user_id = str(user.id)

        if user_id in confession_bans:
            await interaction.response.send_message(
                "❌ You have been banned from submitting confessions.", ephemeral=True
            )
            return

        # Validate target confession number
        try:
            target_num = int(str(self.target_number).strip())
        except ValueError:
            await interaction.response.send_message(
                "❌ Invalid confession number. Please enter a number.", ephemeral=True
            )
            return

        if not _confession_number_exists(target_num):
            await interaction.response.send_message(
                f"❌ Confession #{target_num} not found.", ephemeral=True
            )
            return

        confession_number = _get_next_confession_number()
        content = str(self.reply_text)

        channel = bot.get_channel(CONFESSION_CHANNEL_ID)
        if not channel:
            await interaction.response.send_message(
                "❌ Confession channel not found. Contact an admin.", ephemeral=True
            )
            return

        embed = discord.Embed(
            description=content,
            color=discord.Color.from_str("#5865f2"),
            timestamp=datetime.now(),
        )
        embed.set_author(
            name=f"Anonymous Reply #{confession_number} → Confession #{target_num}",
            icon_url="https://cdn.discordapp.com/embed/avatars/1.png",
        )
        embed.set_footer(text=f"Reply #{confession_number} to Confession #{target_num} • Use /confess-reply")

        try:
            msg = await channel.send(embed=embed)
            try:
                await msg.add_reaction("💬")
            except Exception:
                pass
        except Exception as e:
            await interaction.response.send_message(
                f"❌ Failed to post reply: {e}", ephemeral=True
            )
            return

        await _send_confession_log_to_channel(confession_number, user, content, is_reply=True, reply_to=target_num)

        await interaction.response.send_message(
            f"✅ Your anonymous reply **#{confession_number}** to confession **#{target_num}** has been posted!",
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        print(f"❌ ConfessionReplyModal error: {error}")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send("❌ Something went wrong submitting your reply.", ephemeral=True)
            else:
                await interaction.response.send_message("❌ Something went wrong submitting your reply.", ephemeral=True)
        except Exception:
            pass


# ── Confession Slash Commands ──
@bot.tree.command(name="confess", description="Submit an anonymous confession")
@discord.app_commands.describe(message="Your anonymous confession message")
async def confess_command(interaction: discord.Interaction, message: str):
    """Post an anonymous confession in the confession channel."""
    user = interaction.user
    user_id = str(user.id)

    if user_id in confession_bans:
        await interaction.response.send_message(
            "❌ You have been banned from submitting confessions.", ephemeral=True
        )
        return

    confession_number = _get_next_confession_number()

    # Post anonymously in the confession channel
    channel = bot.get_channel(CONFESSION_CHANNEL_ID)
    if not channel:
        await interaction.response.send_message(
            "❌ Confession channel not found. Contact an admin.", ephemeral=True
        )
        return

    embed = discord.Embed(
        description=f'"{message}"',
        color=discord.Color.from_str("#2ecc71"),
    )
    embed.set_author(name=f"Anonymous Confession (#{confession_number})")
    embed.set_footer(text="Use /confess to submit your own")

    try:
        msg = await channel.send(embed=embed)
        try:
            await msg.add_reaction("❤️")
        except Exception:
            pass
    except Exception as e:
        await interaction.response.send_message(
            f"❌ Failed to post confession: {e}", ephemeral=True
        )
        return

    # Send log to admin log channel
    await _send_confession_log_to_channel(confession_number, user, message)

    await interaction.response.send_message(
        f"✅ Your confession **#{confession_number}** has been posted anonymously!",
        ephemeral=True,
    )

@bot.tree.command(name="confess-reply", description="Reply anonymously to a confession")
@discord.app_commands.describe(number="Confession number to reply to", message="Your anonymous reply")
async def confess_reply_command(interaction: discord.Interaction, number: int, message: str):
    """Reply anonymously to a confession by number."""
    user = interaction.user
    user_id = str(user.id)

    if user_id in confession_bans:
        await interaction.response.send_message(
            "❌ You have been banned from submitting confessions.", ephemeral=True
        )
        return

    if not _confession_number_exists(number):
        await interaction.response.send_message(
            f"❌ Confession #{number} not found.", ephemeral=True
        )
        return

    confession_number = _get_next_confession_number()

    channel = bot.get_channel(CONFESSION_CHANNEL_ID)
    if not channel:
        await interaction.response.send_message(
            "❌ Confession channel not found. Contact an admin.", ephemeral=True
        )
        return

    embed = discord.Embed(
        description=f'"{message}"',
        color=discord.Color.from_str("#5865f2"),
    )
    embed.set_author(name=f"Anonymous Reply (#{confession_number}) → Confession #{number}")
    embed.set_footer(text="Use /confess-reply to reply anonymously")

    try:
        msg = await channel.send(embed=embed)
        try:
            await msg.add_reaction("💬")
        except Exception:
            pass
    except Exception as e:
        await interaction.response.send_message(
            f"❌ Failed to post reply: {e}", ephemeral=True
        )
        return

    await _send_confession_log_to_channel(confession_number, user, message, is_reply=True, reply_to=number)

    await interaction.response.send_message(
        f"✅ Your anonymous reply **#{confession_number}** to confession **#{number}** has been posted!",
        ephemeral=True,
    )



# ── Confession Admin Commands (prefix) ──
@bot.command(name="confessionlog")
@commands.has_permissions(administrator=True)
async def confession_log_cmd(ctx, number: int):
    """Reveal who submitted a specific confession. Admin only."""
    if not _confession_number_exists(number):
        await ctx.send(f"❌ Confession #{number} not found.", delete_after=10)
        return

    await ctx.send(
        f"ℹ️ Confession #{number} exists. Check the log channel <#{CONFESSION_LOG_CHANNEL_ID}> for details.",
        delete_after=30,
    )
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="confessban")
@commands.has_permissions(administrator=True)
async def confess_ban_cmd(ctx, member: discord.Member, *, reason: str = None):
    """Ban a user from submitting confessions. Usage: !confessban @user [reason]"""
    user_id = str(member.id)
    already_banned = user_id in confession_bans
    confession_bans.add(user_id)
    _save_confession_bans(confession_bans)

    reason_text = reason.strip() if reason else "No reason provided."

    # Log to action channel
    warning_count = _get_confession_warning_count(member.id)
    await _send_confession_action_log(
        "BAN", member, ctx.author,
        reason=reason_text,
        details=f"Warnings at time of ban: {warning_count}"
    )

    # DM the user
    try:
        dm_embed = discord.Embed(
            title="🚫 Confession Ban",
            description="You have been **banned** from submitting confessions.",
            color=discord.Color.red(),
            timestamp=datetime.now(),
        )
        dm_embed.add_field(name="Reason", value=reason_text, inline=False)
        dm_embed.set_footer(text="Contact an admin if you believe this is a mistake.")
        await member.send(embed=dm_embed)
    except Exception:
        pass

    status = "was already banned but ban was reaffirmed" if already_banned else "has been banned from confessing"
    await ctx.send(f"🚫 {member.mention} {status}. Reason: {reason_text}", delete_after=15)
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="confessunban")
@commands.has_permissions(administrator=True)
async def confess_unban_cmd(ctx, member: discord.Member):
    """Unban a user from submitting confessions and clear their warnings."""
    user_id = str(member.id)
    was_banned = user_id in confession_bans
    confession_bans.discard(user_id)
    _save_confession_bans(confession_bans)
    _clear_confession_warnings(member.id)

    # Log to action channel
    await _send_confession_action_log(
        "UNBAN", member, ctx.author,
        details="Warnings have been cleared."
    )

    status = "has been unbanned and warnings cleared" if was_banned else "was not banned, but warnings have been cleared"
    await ctx.send(f"✅ {member.mention} {status}.", delete_after=15)
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="confesswarn")
async def confess_warn_cmd(ctx, member: discord.Member, *, reason: str = None):
    """Warn a user for confession abuse. Auto-bans after 3 warnings. Usage: !confesswarn @user [reason]"""
    if not (ctx.author.guild_permissions.administrator or any(r.id in CONFESSION_MOD_ROLE_IDS for r in ctx.author.roles)):
        await ctx.send("❌ You don't have permission to use this command.", delete_after=10)
        return
    reason_text = reason.strip() if reason else "Explicit or NSFW content."
    new_count, auto_banned = _add_confession_warning(member.id)

    # Log to action channel
    await _send_confession_action_log(
        "WARNING", member, ctx.author,
        reason=reason_text,
        details=f"Warning #{new_count} of {CONFESSION_AUTO_BAN_THRESHOLD}"
    )

    # DM the user
    try:
        dm_embed = discord.Embed(
            title="⚠️ Confession Warning",
            description=f"You have received a warning for your confession content.\n\n"
                        f"**Warning {new_count}/{CONFESSION_AUTO_BAN_THRESHOLD}**",
            color=discord.Color.orange(),
            timestamp=datetime.now(),
        )
        dm_embed.add_field(name="Reason", value=reason_text, inline=False)
        if auto_banned:
            dm_embed.add_field(
                name="🚫 Auto-Banned",
                value=f"You have reached {CONFESSION_AUTO_BAN_THRESHOLD} warnings and have been **automatically banned** from submitting confessions.",
                inline=False,
            )
        else:
            remaining = CONFESSION_AUTO_BAN_THRESHOLD - new_count
            dm_embed.add_field(
                name="Notice",
                value=f"You have {remaining} warning(s) remaining before an automatic ban.",
                inline=False,
            )
        dm_embed.set_footer(text="Please follow the confession guidelines.")
        await member.send(embed=dm_embed)
    except Exception:
        pass

    reply = f"⚠️ {member.mention} has been warned ({new_count}/{CONFESSION_AUTO_BAN_THRESHOLD}). Reason: {reason_text}"
    if auto_banned:
        reply += f"\n🚫 **Auto-banned** — reached {CONFESSION_AUTO_BAN_THRESHOLD} warnings."
        # Send separate auto-ban log
        await _send_confession_action_log(
            "AUTO-BAN", member, ctx.author,
            reason=reason_text,
            details=f"Automatically banned after reaching {CONFESSION_AUTO_BAN_THRESHOLD} warnings."
        )

    await ctx.send(reply, delete_after=20)
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="confesswarnings")
async def confess_warnings_cmd(ctx, member: discord.Member):
    """Check how many confession warnings a user has."""
    if not (ctx.author.guild_permissions.administrator or any(r.id in CONFESSION_MOD_ROLE_IDS for r in ctx.author.roles)):
        await ctx.send("❌ You don't have permission to use this command.", delete_after=10)
        return
    count = _get_confession_warning_count(member.id)
    is_banned = str(member.id) in confession_bans

    embed = discord.Embed(
        title=f"📋 Confession Warnings — {member.display_name}",
        color=discord.Color.red() if is_banned else (discord.Color.orange() if count > 0 else discord.Color.green()),
        timestamp=datetime.now(),
    )
    embed.add_field(name="Warnings", value=f"{count}/{CONFESSION_AUTO_BAN_THRESHOLD}", inline=True)
    embed.add_field(name="Status", value="🚫 Banned" if is_banned else "✅ Active", inline=True)
    embed.set_footer(text=f"User ID: {member.id}")

    await ctx.send(embed=embed, delete_after=30)
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="confessclearwarnings")
async def confess_clear_warnings_cmd(ctx, member: discord.Member):
    """Clear all confession warnings for a user."""
    if not (ctx.author.guild_permissions.administrator or any(r.id in CONFESSION_MOD_ROLE_IDS for r in ctx.author.roles)):
        await ctx.send("❌ You don't have permission to use this command.", delete_after=10)
        return
    old_count = _get_confession_warning_count(member.id)
    _clear_confession_warnings(member.id)

    # Log to action channel
    await _send_confession_action_log(
        "CLEAR WARNINGS", member, ctx.author,
        details=f"Cleared {old_count} warning(s)."
    )

    await ctx.send(f"✅ Cleared {old_count} warning(s) for {member.mention}.", delete_after=15)
    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="confessionstats")
@commands.has_permissions(administrator=True)
async def confession_stats_cmd(ctx):
    """Show confession statistics."""
    # Get total confessions from the counter file
    try:
        with open(CONFESSION_COUNTER_FILE, 'r') as f:
            data = json.load(f)
            total = data.get("next", 1) - 1
    except Exception:
        total = 0

    warned_users = len([uid for uid, cnt in confession_warnings.items() if cnt > 0])

    embed = discord.Embed(
        title="📊 Confession Statistics",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Total Confessions", value=str(total), inline=True)
    embed.add_field(name="Banned Users", value=str(len(confession_bans)), inline=True)
    embed.add_field(name="Warned Users", value=str(warned_users), inline=True)
    embed.add_field(name="Confession Channel", value=f"<#{CONFESSION_CHANNEL_ID}>", inline=True)
    await ctx.send(embed=embed)

@bot.command(name="setconfessionchannel")
@commands.has_permissions(administrator=True)
async def set_confession_channel_cmd(ctx, channel: discord.TextChannel):
    """Change the confession channel."""
    global CONFESSION_CHANNEL_ID
    CONFESSION_CHANNEL_ID = channel.id
    await ctx.send(f"✅ Confession channel set to {channel.mention}")

class ConfessionAgreeView(discord.ui.View):
    """Persistent view with an I Agree button that grants confession access role."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="✅ I Agree — Let me Confess", style=discord.ButtonStyle.success, custom_id="confession_agree_button")
    async def agree_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if not member:
            await interaction.response.send_message("❌ Could not verify your identity.", ephemeral=True)
            return

        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ This can only be used in a server.", ephemeral=True)
            return

        role = guild.get_role(CONFESSION_ACCESS_ROLE_ID)
        if not role:
            await interaction.response.send_message("❌ Confession access role not found. Contact an admin.", ephemeral=True)
            return

        if role in member.roles:
            await interaction.response.send_message(
                f"ℹ️ You already have access to the confessions channel! Head over to <#{CONFESSION_CHANNEL_ID}>",
                ephemeral=True,
            )
            return

        try:
            await member.add_roles(role, reason="Agreed to confession guidelines")
            await interaction.response.send_message(
                f"✅ You now have access to the confessions channel! Head over to <#{CONFESSION_CHANNEL_ID}> and use `/confess` to post anonymously. 🎭",
                ephemeral=True,
            )
        except discord.Forbidden:
            await interaction.response.send_message("❌ I don't have permission to assign that role.", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"❌ Failed to assign role: {e}", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Error: {error}", ephemeral=True)
        except Exception:
            pass


@bot.command(name="confessionsetup")
@commands.has_permissions(administrator=True)
async def confession_setup_cmd(ctx):
    """Send the confession guidelines + agree button to the guidelines channel."""
    channel = bot.get_channel(CONFESSION_GUIDELINES_CHANNEL_ID)
    if not channel:
        await ctx.send("❌ Confession guidelines channel not found.")
        return

    embed = discord.Embed(
        title="📝 Anonymous Confessions",
        description=(
            "Welcome to the **Confessions Channel**! 🎭\n"
            "Share your thoughts, feelings, and secrets **completely anonymously**.\n"
            "Nobody — not even admins — will know who posted. 🤫\n"
            "\n━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        color=discord.Color.from_str("#2ecc71"),
    )
    embed.add_field(
        name="📌 How to Confess",
        value=(
            "Type the following command **anywhere** in the server:\n"
            "```\n/confess [your message]\n```\n"
            "Your confession will appear here anonymously!"
        ),
        inline=False,
    )
    embed.add_field(
        name="💬 How to Reply",
        value=(
            "Want to reply to a confession? Use:\n"
            "```\n/confess-reply [confession #] [your reply]\n```\n"
            "Example: `/confess-reply 5 same feels bro`"
        ),
        inline=False,
    )
    embed.add_field(
        name="📜 Rules",
        value=(
            "```\n"
            "1. No doxxing or revealing personal info\n"
            "2. No harassment, bullying, or threats\n"
            "3. No NSFW or explicit content\n"
            "4. No spam or flooding confessions\n"
            "5. Keep it respectful — be kind\n"
            "```\n"
            "⚠️ Violators may be **banned** from confessing."
        ),
        inline=False,
    )
    embed.set_footer(text="Click the button below to agree and gain access • Your identity is kept confidential 🎉")

    await channel.send(embed=embed, view=ConfessionAgreeView())
    await ctx.send(f"✅ Confession guidelines with agree button posted in {channel.mention}")


# ── GM Ticket System ──
TICKET_SETUP_CHANNEL_ID = 1474808453380706356
TICKET_CATEGORY_ID = 1474809055166988378
TICKET_DONATION_CATEGORY_ID = 1475063641911853106
TICKET_GM_ROLE_ID = 1474803576709710025
TICKET_DONATION_ROLE_ID = 1460486328247386204
TICKET_DONATION_ROLE_ID_2 = 1446733022878502924
TICKET_CO_DEV_ROLE_ID = 1447452322753024151  # Co Developers — can view & interact on GM tickets
TICKETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gmtickets")
os.makedirs(TICKETS_DIR, exist_ok=True)

TICKET_TYPES = {
    "ban_appeal": {
        "label": "Ban Appeal",
        "emoji": "🔓",
        "style": discord.ButtonStyle.danger,
        "description": "Appeal a ban on your account",
        "prompt": "Please describe your ban appeal. Include your in-game name, the reason you were banned (if known), and why you believe the ban should be lifted.",
    },
    "gm_assistance": {
        "label": "GM Assistance",
        "emoji": "🛡️",
        "style": discord.ButtonStyle.primary,
        "description": "Get help from a GM for in-game issues",
        "prompt": "Please describe the issue you need help with (in-game rewards, report users, bugs, etc). Include your in-game name and any relevant details.",
    },
    "donation": {
        "label": "Donation",
        "emoji": "💰",
        "style": discord.ButtonStyle.success,
        "description": "Support the server with a donation",
        "prompt": "Thank you for your interest in supporting our server! Please provide details about your donation or what you'd like to contribute.",
    },
}


def _ticket_filename(ticket_data):
    """Build a descriptive filename like donation-username-14.json."""
    ticket_id = ticket_data.get("ticket_id", "unknown")
    ticket_type = ticket_data.get("type", "ticket").replace("_", "-")
    username = ticket_data.get("user_name", "unknown")[:12]
    return f"{ticket_type}-{username}-{ticket_id}.json"


def _save_ticket(ticket_data):
    """Save ticket data to a JSON file in gmtickets/."""
    filename = _ticket_filename(ticket_data)
    filepath = os.path.join(TICKETS_DIR, filename)
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(ticket_data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️ Failed to save ticket {ticket_data.get('ticket_id')}: {e}")


def _load_ticket(ticket_id):
    """Load ticket data by searching for a JSON file ending with -{ticket_id}.json."""
    # Search for any file ending with -{ticket_id}.json
    suffix = f"-{ticket_id}.json"
    for f in os.listdir(TICKETS_DIR):
        if f.endswith(suffix) and f.replace('.json', '').rsplit('-', 1)[-1] == str(ticket_id):
            filepath = os.path.join(TICKETS_DIR, f)
            try:
                with open(filepath, 'r', encoding='utf-8') as fh:
                    return json.load(fh)
            except Exception:
                pass
    return None


def _get_next_ticket_id():
    """Get the next ticket number by counting existing ticket JSON files."""
    existing = [f for f in os.listdir(TICKETS_DIR) if f.endswith(".json")]
    return len(existing) + 1


class TicketCreateView(discord.ui.View):
    """Persistent view with 3 buttons for ticket creation."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Ban Appeal", emoji="🔓", style=discord.ButtonStyle.danger, custom_id="ticket_ban_appeal")
    async def ban_appeal_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_ticket(interaction, "ban_appeal")

    @discord.ui.button(label="GM Assistance", emoji="🛡️", style=discord.ButtonStyle.primary, custom_id="ticket_gm_assistance")
    async def gm_assistance_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_ticket(interaction, "gm_assistance")

    @discord.ui.button(label="Donation", emoji="💰", style=discord.ButtonStyle.success, custom_id="ticket_donation")
    async def donation_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_ticket(interaction, "donation")

    async def _create_ticket(self, interaction: discord.Interaction, ticket_type: str):
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ This can only be used in a server.", ephemeral=True)
            return

        # Check if user already has an open ticket
        category = guild.get_channel(TICKET_CATEGORY_ID)
        if category:
            for ch in category.text_channels:
                if ch.topic and f"user:{interaction.user.id}" in ch.topic:
                    await interaction.response.send_message(
                        f"❌ You already have an open ticket: {ch.mention}\nPlease close that ticket before opening a new one.",
                        ephemeral=True
                    )
                    return

        await interaction.response.defer(ephemeral=True)

        ticket_info = TICKET_TYPES[ticket_type]
        ticket_id = _get_next_ticket_id()
        channel_name = f"{ticket_info['label'].lower().replace(' ', '-')}-{interaction.user.name[:12]}-{ticket_id}"

        # Get category and the appropriate role for this ticket type
        if ticket_type == "donation":
            category = guild.get_channel(TICKET_DONATION_CATEGORY_ID)
            assigned_role = guild.get_role(TICKET_DONATION_ROLE_ID)
        else:
            category = guild.get_channel(TICKET_CATEGORY_ID)
            assigned_role = guild.get_role(TICKET_GM_ROLE_ID)

        if not category:
            await interaction.followup.send("❌ Ticket category not found. Contact an admin.", ephemeral=True)
            return

        # Set permissions: deny @everyone, allow ticket user + assigned role + bot
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, attach_files=True,
                embed_links=True, read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                manage_messages=True, read_message_history=True
            ),
        }
        if assigned_role:
            overwrites[assigned_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, attach_files=True,
                embed_links=True, read_message_history=True, manage_messages=True
            )
        # Add second donation role to permissions
        if ticket_type == "donation":
            donation_role_2 = guild.get_role(TICKET_DONATION_ROLE_ID_2)
            if donation_role_2:
                overwrites[donation_role_2] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, attach_files=True,
                    embed_links=True, read_message_history=True, manage_messages=True
                )
        # Add Co Developers role to GM Assistance & Ban Appeal tickets
        if ticket_type in ("gm_assistance", "ban_appeal"):
            co_dev_role = guild.get_role(TICKET_CO_DEV_ROLE_ID)
            if co_dev_role:
                overwrites[co_dev_role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, attach_files=True,
                    embed_links=True, read_message_history=True, manage_messages=True
                )

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                topic=f"user:{interaction.user.id} | type:{ticket_type} | ticket:{ticket_id}",
                overwrites=overwrites,
                reason=f"GM Ticket #{ticket_id} by {interaction.user}"
            )
        except discord.Forbidden:
            await interaction.followup.send("❌ I don't have permission to create channels.", ephemeral=True)
            return
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to create ticket channel: {e}", ephemeral=True)
            return

        # Build the ticket embed
        embed = discord.Embed(
            title=f"{ticket_info['emoji']} {ticket_info['label']} — Ticket #{ticket_id}",
            description=ticket_info["prompt"],
            color=discord.Color.gold(),
            timestamp=datetime.now()
        )
        embed.add_field(name="Ticket Owner", value=interaction.user.mention, inline=True)
        embed.add_field(name="Ticket Type", value=ticket_info["label"], inline=True)
        embed.add_field(name="Status", value="🟢 Open", inline=True)
        embed.set_footer(text=f"Ticket #{ticket_id} • Please describe your issue below")

        # Send the opening message with close button
        role_mention = assigned_role.mention if assigned_role else ("@Community Manager" if ticket_type == "donation" else "@GM")
        # Add second donation role mention
        if ticket_type == "donation":
            donation_role_2 = guild.get_role(TICKET_DONATION_ROLE_ID_2)
            if donation_role_2:
                role_mention += f" {donation_role_2.mention}"
        await ticket_channel.send(
            content=f"{interaction.user.mention} {role_mention}\n━━━━━━━━━━━━━━━━━━━━━━━━━",
            embed=embed,
            view=TicketCloseView()
        )

        # Save ticket data
        ticket_data = {
            "ticket_id": ticket_id,
            "user_id": str(interaction.user.id),
            "user_name": str(interaction.user),
            "display_name": interaction.user.display_name,
            "ticket_type": ticket_type,
            "ticket_label": ticket_info["label"],
            "channel_id": str(ticket_channel.id),
            "channel_name": channel_name,
            "guild_id": str(guild.id),
            "status": "open",
            "created_at": datetime.now().isoformat(),
            "closed_at": None,
            "closed_by": None,
        }
        _save_ticket(ticket_data)

        # Log to moderation logs
        _log_moderation_event({
            "timestamp": datetime.now().isoformat(),
            "user_id": str(interaction.user.id),
            "user_name": str(interaction.user),
            "display_name": interaction.user.display_name,
            "reason": f"Opened ticket #{ticket_id}: {ticket_info['label']}",
            "action": "ticket_open",
            "warning_number": 0,
            "mute_duration": 0,
            "channel": channel_name,
            "message_content": "",
        })

        await interaction.followup.send(
            f"✅ Your ticket has been created: {ticket_channel.mention}",
            ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        print("❌ TicketCreateView error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Ticket error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Ticket error: {error}", ephemeral=True)
        except Exception:
            pass


class TicketCloseView(discord.ui.View):
    """View with a Close Ticket button — only GM role or admin can close."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="ticket_close_button")
    async def close_ticket_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if not member:
            await interaction.response.send_message("❌ Could not verify your permissions.", ephemeral=True)
            return

        # Check if user is GM role, donation role, or admin
        is_admin = member.guild_permissions.administrator
        has_gm_role = any(role.id in (TICKET_GM_ROLE_ID, TICKET_DONATION_ROLE_ID, TICKET_DONATION_ROLE_ID_2, TICKET_CO_DEV_ROLE_ID) for role in member.roles)

        if not is_admin and not has_gm_role:
            await interaction.response.send_message(
                "❌ Only GMs, Community Managers, or admins can close tickets.", ephemeral=True
            )
            return

        await interaction.response.defer()

        channel = interaction.channel
        ticket_id = None

        # Parse ticket ID from channel topic
        if channel.topic:
            for part in channel.topic.split("|"):
                part = part.strip()
                if part.startswith("ticket:"):
                    try:
                        ticket_id = int(part.split(":")[1])
                    except (ValueError, IndexError):
                        pass

        # Update ticket data
        if ticket_id:
            ticket_data = _load_ticket(ticket_id)
            if ticket_data:
                # Create a directory for this ticket's attachments
                ticket_type = ticket_data.get("type", "ticket").replace("_", "-")
                ticket_user = ticket_data.get("user_name", "unknown")[:12]
                ticket_files_dir = os.path.join(TICKETS_DIR, f"{ticket_type}-{ticket_user}-{ticket_id}_files")
                conversation = []
                try:
                    async for msg in channel.history(limit=500, oldest_first=True):
                        entry = {
                            "author": str(msg.author),
                            "author_id": str(msg.author.id),
                            "is_bot": msg.author.bot,
                            "timestamp": msg.created_at.isoformat(),
                            "content": msg.content or "",
                        }
                        if msg.embeds:
                            entry["embeds"] = [
                                {"title": e.title or "", "description": (e.description or "")[:200]}
                                for e in msg.embeds
                            ]
                        if msg.attachments:
                            saved_attachments = []
                            for a in msg.attachments:
                                att_info = {"filename": a.filename, "url": a.url}
                                # Try to download and save locally
                                try:
                                    os.makedirs(ticket_files_dir, exist_ok=True)
                                    # Prefix with msg id to avoid name collisions
                                    safe_name = f"{msg.id}_{a.filename}"
                                    local_path = os.path.join(ticket_files_dir, safe_name)
                                    await a.save(local_path)
                                    att_info["local_path"] = local_path
                                except Exception:
                                    pass  # Keep URL even if download fails
                                saved_attachments.append(att_info)
                            entry["attachments"] = saved_attachments
                        conversation.append(entry)
                except Exception as e:
                    print(f"⚠️ Failed to capture ticket conversation: {e}")

                ticket_data["status"] = "closed"
                ticket_data["closed_at"] = datetime.now().isoformat()
                ticket_data["closed_by"] = str(interaction.user)
                ticket_data["closed_by_id"] = str(interaction.user.id)
                ticket_data["conversation"] = conversation
                _save_ticket(ticket_data)

                # Log to moderation logs
                _log_moderation_event({
                    "timestamp": datetime.now().isoformat(),
                    "user_id": ticket_data.get("user_id", ""),
                    "user_name": ticket_data.get("user_name", ""),
                    "display_name": ticket_data.get("display_name", ""),
                    "reason": f"Ticket #{ticket_id} closed by {interaction.user} ({ticket_data.get('ticket_label', '')})",
                    "action": "ticket_close",
                    "warning_number": 0,
                    "mute_duration": 0,
                    "channel": channel.name,
                    "message_content": "",
                })

        # Send closing message and delete channel after a delay
        embed = discord.Embed(
            title="🔒 Ticket Closed",
            description=f"This ticket has been closed by {interaction.user.mention}.\nThis channel will be deleted in **5 seconds**.",
            color=discord.Color.red(),
            timestamp=datetime.now()
        )
        await channel.send(embed=embed)
        await asyncio.sleep(5)

        try:
            await channel.delete(reason=f"Ticket #{ticket_id} closed by {interaction.user}")
        except Exception as e:
            print(f"⚠️ Failed to delete ticket channel: {e}")

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        print("❌ TicketCloseView error:")
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Close ticket error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Close ticket error: {error}", ephemeral=True)
        except Exception:
            pass


# ── Support Ticket System ──
SUPPORT_TICKET_CATEGORY_ID = 1442176737382367353
SUPPORT_TICKET_TRANSCRIPT_CHANNEL_ID = 1457358601374011496
SUPPORT_TICKET_ROLE_ID = 1446152425273557134
SUPPORT_TICKET_ROLE_ID_2 = 1447452322753024151
SUPPORT_TICKET_OPS_MANAGER_ROLE_ID = 1460486328247386204  # Operations Manager — view-only monitoring
SUPPORT_TICKET_MONITOR_ROLE_ID = 1446733022878502924     # View-only monitoring role
SUPPORT_TICKETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "support_tickets")
os.makedirs(SUPPORT_TICKETS_DIR, exist_ok=True)


def _support_ticket_filename(ticket_data):
    """Build a filename like game-support-username-14.json."""
    ticket_id = ticket_data.get("ticket_id", "unknown")
    username = ticket_data.get("user_name", "unknown")[:12]
    return f"game-support-{username}-{ticket_id}.json"


def _save_support_ticket(ticket_data):
    filename = _support_ticket_filename(ticket_data)
    filepath = os.path.join(SUPPORT_TICKETS_DIR, filename)
    try:
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(ticket_data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"⚠️ Failed to save support ticket {ticket_data.get('ticket_id')}: {e}")


def _load_support_ticket(ticket_id):
    suffix = f"-{ticket_id}.json"
    for f in os.listdir(SUPPORT_TICKETS_DIR):
        if f.endswith(suffix) and f.replace('.json', '').rsplit('-', 1)[-1] == str(ticket_id):
            filepath = os.path.join(SUPPORT_TICKETS_DIR, f)
            try:
                with open(filepath, 'r', encoding='utf-8') as fh:
                    return json.load(fh)
            except Exception:
                pass
    return None


def _get_next_support_ticket_id():
    existing = [f for f in os.listdir(SUPPORT_TICKETS_DIR) if f.endswith(".json")]
    return len(existing) + 1


class SupportTicketView(discord.ui.View):
    """Persistent view with Client Support, Download Support, and Chat with Support buttons."""
    def __init__(self):
        super().__init__(timeout=None)

    async def _create_support_ticket(self, interaction: discord.Interaction, ticket_type: str, label: str, emoji: str):
        """Shared ticket creation logic for all support types."""
        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("❌ This can only be used in a server.", ephemeral=True)
            return

        # Check if user already has an open support ticket
        category = guild.get_channel(SUPPORT_TICKET_CATEGORY_ID)
        if category:
            for ch in category.text_channels:
                if ch.topic and f"user:{interaction.user.id}" in ch.topic and "support_ticket:" in ch.topic:
                    await interaction.response.send_message(
                        f"❌ You already have an open support ticket: {ch.mention}",
                        ephemeral=True
                    )
                    return

        await interaction.response.defer(ephemeral=True)

        ticket_id = _get_next_support_ticket_id()
        slug = ticket_type.replace("_", "-")
        channel_name = f"{slug}-{interaction.user.name[:12]}-{ticket_id}"

        assigned_role = guild.get_role(SUPPORT_TICKET_ROLE_ID)
        assigned_role_2 = guild.get_role(SUPPORT_TICKET_ROLE_ID_2)

        if not category:
            await interaction.followup.send("❌ Support ticket category not found. Contact an admin.", ephemeral=True)
            return

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, attach_files=True,
                embed_links=True, read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True,
                manage_messages=True, read_message_history=True
            ),
        }
        if assigned_role:
            overwrites[assigned_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, attach_files=True,
                embed_links=True, read_message_history=True, manage_messages=True
            )
        if assigned_role_2:
            overwrites[assigned_role_2] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, attach_files=True,
                embed_links=True, read_message_history=True, manage_messages=True
            )
        # Operations Manager — view-only access for monitoring staff
        ops_manager_role = guild.get_role(SUPPORT_TICKET_OPS_MANAGER_ROLE_ID)
        if ops_manager_role:
            overwrites[ops_manager_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=False, attach_files=False,
                embed_links=False, read_message_history=True
            )
        # Additional monitor role — view-only
        monitor_role = guild.get_role(SUPPORT_TICKET_MONITOR_ROLE_ID)
        if monitor_role:
            overwrites[monitor_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=False, attach_files=False,
                embed_links=False, read_message_history=True
            )

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                topic=f"user:{interaction.user.id} | type:{ticket_type} | support_ticket:{ticket_id}",
                overwrites=overwrites,
                reason=f"Support Ticket #{ticket_id} by {interaction.user}"
            )
        except discord.Forbidden:
            await interaction.followup.send("❌ I don't have permission to create channels.", ephemeral=True)
            return
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to create ticket channel: {e}", ephemeral=True)
            return

        # Build the ticket embed
        embed = discord.Embed(
            title=f"{emoji} {label} — Ticket #{ticket_id}",
            description="Please describe your concern below and a staff member will assist you shortly.",
            color=discord.Color.blue(),
            timestamp=datetime.now()
        )
        embed.add_field(name="Ticket Owner", value=interaction.user.mention, inline=True)
        embed.add_field(name="Type", value=label, inline=True)
        embed.add_field(name="Status", value="🟢 Open", inline=True)
        embed.set_footer(text=f"Ticket #{ticket_id} • Describe your issue below")

        role_mention = assigned_role.mention if assigned_role else ""
        if assigned_role_2:
            role_mention += f" {assigned_role_2.mention}"
        if not role_mention:
            role_mention = "@Staff"
        await ticket_channel.send(
            content=f"{interaction.user.mention} {role_mention}\n━━━━━━━━━━━━━━━━━━━━━━━━━",
            embed=embed,
            view=SupportTicketControlView()
        )

        # Save ticket data
        ticket_data = {
            "ticket_id": ticket_id,
            "type": ticket_type,
            "user_id": str(interaction.user.id),
            "user_name": str(interaction.user),
            "display_name": interaction.user.display_name,
            "channel_id": str(ticket_channel.id),
            "channel_name": channel_name,
            "guild_id": str(guild.id),
            "status": "open",
            "claimed_by": None,
            "claimed_by_id": None,
            "created_at": datetime.now().isoformat(),
            "closed_at": None,
            "closed_by": None,
            "closed_by_id": None,
            "close_reason": None,
        }
        _save_support_ticket(ticket_data)

        _log_moderation_event({
            "timestamp": datetime.now().isoformat(),
            "user_id": str(interaction.user.id),
            "user_name": str(interaction.user),
            "display_name": interaction.user.display_name,
            "reason": f"Opened support ticket #{ticket_id}: {label}",
            "action": "support_ticket_open",
            "warning_number": 0,
            "mute_duration": 0,
            "channel": channel_name,
            "message_content": "",
        })

        await interaction.followup.send(
            f"✅ Your support ticket has been created: {ticket_channel.mention}",
            ephemeral=True
        )

    @discord.ui.button(label="Client Support", emoji="🛡️", style=discord.ButtonStyle.secondary, custom_id="support_ticket_client")
    async def client_support_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_support_ticket(interaction, "client_support", "Client Support", "🛡️")

    @discord.ui.button(label="Download Support", emoji="📥", style=discord.ButtonStyle.secondary, custom_id="support_ticket_download")
    async def download_support_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_support_ticket(interaction, "download_support", "Download Support", "📥")

    @discord.ui.button(label="Chat with Support", emoji="💬", style=discord.ButtonStyle.secondary, custom_id="support_ticket_chat")
    async def chat_support_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_support_ticket(interaction, "chat_support", "Chat with Support", "💬")

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Ticket error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Ticket error: {error}", ephemeral=True)
        except Exception:
            pass


class SupportTicketCloseModal(discord.ui.Modal, title="Close Support Ticket"):
    """Modal to ask for a close reason."""
    reason = discord.ui.TextInput(
        label="Reason for closing",
        placeholder="e.g. resolved, duplicate, no response...",
        style=discord.TextStyle.short,
        required=True,
        max_length=200,
    )

    async def on_submit(self, interaction: discord.Interaction):
        await _close_support_ticket(interaction, str(self.reason))


class SupportTicketControlView(discord.ui.View):
    """View with Close and Claim buttons for support tickets."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="support_ticket_close")
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if not member:
            await interaction.response.send_message("❌ Could not verify your permissions.", ephemeral=True)
            return

        is_admin = member.guild_permissions.administrator
        has_role = any(role.id in (SUPPORT_TICKET_ROLE_ID, SUPPORT_TICKET_ROLE_ID_2) for role in member.roles)

        # Parse ticket info from channel topic
        channel = interaction.channel
        ticket_id = None
        ticket_owner_id = None
        if channel.topic:
            for part in channel.topic.split("|"):
                part = part.strip()
                if part.startswith("support_ticket:"):
                    try:
                        ticket_id = int(part.split(":")[1])
                    except (ValueError, IndexError):
                        pass
                elif part.startswith("user:"):
                    try:
                        ticket_owner_id = part.split(":")[1].strip()
                    except IndexError:
                        pass

        is_ticket_owner = ticket_owner_id and str(interaction.user.id) == ticket_owner_id

        if ticket_id:
            ticket_data = _load_support_ticket(ticket_id)
            if ticket_data and ticket_data.get("claimed_by_id"):
                # Ticket is claimed — only claimer or admin can close
                is_claimer = str(interaction.user.id) == str(ticket_data.get("claimed_by_id"))
                if not is_admin and not is_claimer:
                    await interaction.response.send_message(
                        "❌ Only the staff who claimed this ticket or an admin can close it.",
                        ephemeral=True
                    )
                    return
            else:
                # Not claimed yet — only admin can close
                if not is_admin:
                    await interaction.response.send_message(
                        "❌ This ticket hasn't been claimed yet. A staff member must claim it first before it can be closed.",
                        ephemeral=True
                    )
                    return
        else:
            if not is_admin and not has_role:
                await interaction.response.send_message("❌ Only support staff or admins can close tickets.", ephemeral=True)
                return

        # Show the close reason modal
        await interaction.response.send_modal(SupportTicketCloseModal())

    @discord.ui.button(label="Claim Ticket", emoji="🙋", style=discord.ButtonStyle.primary, custom_id="support_ticket_claim")
    async def claim_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if not member:
            await interaction.response.send_message("❌ Could not verify your permissions.", ephemeral=True)
            return

        has_role = any(role.id in (SUPPORT_TICKET_ROLE_ID, SUPPORT_TICKET_ROLE_ID_2) for role in member.roles)

        if not has_role:
            await interaction.response.send_message("❌ Only Game & General Support staff can claim tickets.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        channel = interaction.channel
        guild = interaction.guild
        ticket_id = None
        if channel.topic:
            for part in channel.topic.split("|"):
                part = part.strip()
                if part.startswith("support_ticket:"):
                    try:
                        ticket_id = int(part.split(":")[1])
                    except (ValueError, IndexError):
                        pass

        if ticket_id:
            ticket_data = _load_support_ticket(ticket_id)
            if ticket_data:
                if ticket_data.get("claimed_by"):
                    await interaction.followup.send(
                        f"ℹ️ This ticket is already claimed by **{ticket_data['claimed_by']}**.",
                        ephemeral=True
                    )
                    return
                ticket_data["claimed_by"] = str(interaction.user)
                ticket_data["claimed_by_id"] = str(interaction.user.id)
                _save_support_ticket(ticket_data)

                # ── Lock channel: remove Game Support role, keep Co Devs + Ops Manager ──
                try:
                    # Remove only the Game Support role (role1) from the channel
                    role1 = guild.get_role(SUPPORT_TICKET_ROLE_ID)
                    if role1:
                        await channel.set_permissions(role1, overwrite=None)
                    # Keep Co Developers (role2) access so they can monitor & interact
                    role2 = guild.get_role(SUPPORT_TICKET_ROLE_ID_2)
                    if role2:
                        await channel.set_permissions(
                            role2,
                            view_channel=True, send_messages=True, attach_files=True,
                            embed_links=True, read_message_history=True, manage_messages=True
                        )
                    # Keep Operations Manager view access (monitoring)
                    ops_mgr = guild.get_role(SUPPORT_TICKET_OPS_MANAGER_ROLE_ID)
                    if ops_mgr:
                        await channel.set_permissions(
                            ops_mgr,
                            view_channel=True, send_messages=False, attach_files=False,
                            embed_links=False, read_message_history=True
                        )
                    # Keep additional monitor role view access
                    monitor_role = guild.get_role(SUPPORT_TICKET_MONITOR_ROLE_ID)
                    if monitor_role:
                        await channel.set_permissions(
                            monitor_role,
                            view_channel=True, send_messages=False, attach_files=False,
                            embed_links=False, read_message_history=True
                        )

                    # Add the claimer explicitly
                    await channel.set_permissions(
                        member,
                        view_channel=True, send_messages=True, attach_files=True,
                        embed_links=True, read_message_history=True, manage_messages=True
                    )
                except Exception as e:
                    print(f"⚠️ Failed to update channel permissions after claim: {e}")

        embed = discord.Embed(
            description=f"🙋 **{interaction.user.mention}** has claimed this ticket.",
            color=discord.Color.green()
        )
        await channel.send(embed=embed)
        await interaction.followup.send("✅ You have claimed this ticket.", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        traceback.print_exc()
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"❌ Error: {error}", ephemeral=True)
            else:
                await interaction.response.send_message(f"❌ Error: {error}", ephemeral=True)
        except Exception:
            pass


async def _close_support_ticket(interaction: discord.Interaction, reason: str):
    """Close a support ticket: save data, send transcript embed, delete channel."""
    await interaction.response.defer()

    channel = interaction.channel
    ticket_id = None

    if channel.topic:
        for part in channel.topic.split("|"):
            part = part.strip()
            if part.startswith("support_ticket:"):
                try:
                    ticket_id = int(part.split(":")[1])
                except (ValueError, IndexError):
                    pass

    ticket_data = _load_support_ticket(ticket_id) if ticket_id else None

    # Capture conversation
    if ticket_data:
        files_dir = os.path.join(SUPPORT_TICKETS_DIR, f"game-support-{ticket_data.get('user_name', 'unknown')[:12]}-{ticket_id}_files")
        conversation = []
        try:
            async for msg in channel.history(limit=500, oldest_first=True):
                entry = {
                    "author": str(msg.author),
                    "author_id": str(msg.author.id),
                    "is_bot": msg.author.bot,
                    "timestamp": msg.created_at.isoformat(),
                    "content": msg.content or "",
                }
                if msg.embeds:
                    entry["embeds"] = [
                        {"title": e.title or "", "description": (e.description or "")[:200]}
                        for e in msg.embeds
                    ]
                if msg.attachments:
                    saved_attachments = []
                    for a in msg.attachments:
                        att_info = {"filename": a.filename, "url": a.url}
                        try:
                            os.makedirs(files_dir, exist_ok=True)
                            safe_name = f"{msg.id}_{a.filename}"
                            local_path = os.path.join(files_dir, safe_name)
                            await a.save(local_path)
                            att_info["local_path"] = local_path
                        except Exception:
                            pass
                        saved_attachments.append(att_info)
                    entry["attachments"] = saved_attachments
                conversation.append(entry)
        except Exception as e:
            print(f"⚠️ Failed to capture support ticket conversation: {e}")

        ticket_data["status"] = "closed"
        ticket_data["closed_at"] = datetime.now().isoformat()
        ticket_data["closed_by"] = str(interaction.user)
        ticket_data["closed_by_id"] = str(interaction.user.id)
        ticket_data["close_reason"] = reason
        ticket_data["conversation"] = conversation
        _save_support_ticket(ticket_data)

        # ── Send transcript embed to transcript channel ──
        try:
            transcript_channel = interaction.guild.get_channel(SUPPORT_TICKET_TRANSCRIPT_CHANNEL_ID)
            if transcript_channel:
                # Resolve mentions
                opener_id = ticket_data.get("user_id", "")
                opener_mention = f"<@{opener_id}>" if opener_id else "Unknown"
                closer_mention = interaction.user.mention
                claimed_by = ticket_data.get("claimed_by", None)
                claimed_mention = f"<@{ticket_data.get('claimed_by_id', '')}>" if ticket_data.get("claimed_by_id") else "Unclaimed"

                created_at = ticket_data.get("created_at", "")
                try:
                    open_dt = datetime.fromisoformat(created_at)
                    open_time_str = open_dt.strftime("%B %d, %Y %I:%M %p")
                except Exception:
                    open_time_str = created_at

                transcript_embed = discord.Embed(
                    title="Ticket Closed",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.now()
                )
                transcript_embed.add_field(name="🟣 Ticket ID", value=str(ticket_id), inline=True)
                transcript_embed.add_field(name="🟢 Opened By", value=opener_mention, inline=True)
                transcript_embed.add_field(name="🔴 Closed By", value=closer_mention, inline=True)
                transcript_embed.add_field(name="🟠 Open Time", value=open_time_str, inline=True)
                transcript_embed.add_field(name="🟢 Claimed By", value=claimed_mention, inline=True)
                transcript_embed.add_field(name="\u200b", value="\u200b", inline=True)  # spacer
                transcript_embed.add_field(name="🟢 Reason", value=reason or "No reason provided", inline=False)

                await transcript_channel.send(embed=transcript_embed)
        except Exception as e:
            print(f"⚠️ Failed to send support ticket transcript: {e}")

        _log_moderation_event({
            "timestamp": datetime.now().isoformat(),
            "user_id": ticket_data.get("user_id", ""),
            "user_name": ticket_data.get("user_name", ""),
            "display_name": ticket_data.get("display_name", ""),
            "reason": f"Support Ticket #{ticket_id} closed by {interaction.user} — {reason}",
            "action": "support_ticket_close",
            "warning_number": 0,
            "mute_duration": 0,
            "channel": channel.name,
            "message_content": "",
        })

    # Send closing message and delete channel
    embed = discord.Embed(
        title="🔒 Ticket Closed",
        description=f"This ticket has been closed by {interaction.user.mention}.\n**Reason:** {reason}\nThis channel will be deleted in **5 seconds**.",
        color=discord.Color.red(),
        timestamp=datetime.now()
    )
    await channel.send(embed=embed)
    await asyncio.sleep(5)

    try:
        await channel.delete(reason=f"Support Ticket #{ticket_id} closed by {interaction.user}")
    except Exception as e:
        print(f"⚠️ Failed to delete support ticket channel: {e}")


async def ensure_level_roles(guild):
    """
    Ensure roles exist for every milestone level and update config mapping.
    Creates a role named after the title if it doesn't exist.
    Returns (created, reused, failed) lists of role names.
    """
    created, reused, failed = [], [], []

    for level, title in LEVEL_TITLES.items():
        # Try to find existing role by name (case-insensitive)
        role = discord.utils.find(lambda r: r.name.lower() == title.lower(), guild.roles)

        if not role:
            try:
                role = await guild.create_role(
                    name=title,
                    mentionable=True,
                    reason=ROLE_CREATION_REASON
                )
                created.append(title)
            except Exception as e:
                failed.append(f"{title} ({e})")
                continue
        else:
            reused.append(title)

        # Update config mapping
        config["level_roles"][str(level)] = str(role.id)

    save_json(CONFIG_FILE, config)
    return created, reused, failed

# XP curve: normal below 50, quadruple from 50+
def _base_xp_for_level(level):
    return 5 * (level ** 2) + 50 * level + 100

def _base_level_increment(level):
    return _base_xp_for_level(level) - _base_xp_for_level(level - 1)

def xp_for_level(level):
    """Calculate total XP needed to reach a level.

    Scaling tiers:
      - Below level 50: base XP curve
      - Level 50-119: 4x the base increment per level
      - Level 120+: 10x at 120, 11x at 121, 12x at 122, ... (+1x each level)
    """
    if level <= 0:
        return 0

    level = min(level, MAX_LEVEL)

    if level < QUADRUPLE_XP_START_LEVEL:
        return _base_xp_for_level(level)

    # Accumulate the 4x tier (levels 50 through min(level, 119))
    xp_total = _base_xp_for_level(QUADRUPLE_XP_START_LEVEL - 1)
    quadruple_end = min(level, MYTHIC_XP_START_LEVEL - 1)
    for lvl in range(QUADRUPLE_XP_START_LEVEL, quadruple_end + 1):
        xp_total += _base_level_increment(lvl) * 4

    # Accumulate the mythic tier (level 120+): 10x at 120, 11x at 121, ...
    for lvl in range(MYTHIC_XP_START_LEVEL, level + 1):
        multiplier = 10 + (lvl - MYTHIC_XP_START_LEVEL)
        xp_total += _base_level_increment(lvl) * multiplier

    return xp_total

def get_level_from_xp(xp):
    """Calculate current level based on XP (capped at MAX_LEVEL)."""
    level = 0
    while level < MAX_LEVEL and xp >= xp_for_level(level + 1):
        level += 1
    return level


def sync_levels_from_xp_for_guild(guild_id):
    """
    Recalculate levels from XP for every saved user in a guild.
    Returns (updated_count, unchanged_count, invalid_xp_fixed_count).
    """
    guild_id = str(guild_id)
    if guild_id not in levels_data or not levels_data[guild_id]:
        return 0, 0, 0

    updated = 0
    unchanged = 0
    invalid_xp_fixed = 0

    # Iterate over a snapshot to avoid runtime errors if other tasks update data.
    for _, data in list(levels_data[guild_id].items()):
        raw_xp = data.get("xp", 0)
        try:
            xp_value = float(raw_xp)
        except (TypeError, ValueError):
            xp_value = 0.0
            data["xp"] = 0
            invalid_xp_fixed += 1

        try:
            old_level = int(data.get("level", 0))
        except (TypeError, ValueError):
            old_level = 0

        new_level = get_level_from_xp(xp_value)
        if new_level != old_level:
            data["level"] = new_level
            updated += 1
        else:
            unchanged += 1

    return updated, unchanged, invalid_xp_fixed

# User data management
def get_user_data(guild_id, user_id):
    guild_id = str(guild_id)
    user_id = str(user_id)
    
    if guild_id not in levels_data:
        levels_data[guild_id] = {}
    
    if user_id not in levels_data[guild_id]:
        levels_data[guild_id][user_id] = {
            "xp": 0,
            "level": 0,
            "last_message": None,
            "stats": {
                "messages_sent": 0,
                "emojis_sent": 0,
                "attachments_sent": 0,
                "embeds_sent": 0,
                "voice_time_seconds": 0,
                "reactions_added": 0
            }
        }
    
    # Add stats if it doesn't exist (for existing users)
    if "stats" not in levels_data[guild_id][user_id]:
        levels_data[guild_id][user_id]["stats"] = {
            "messages_sent": 0,
            "emojis_sent": 0,
            "attachments_sent": 0,
            "embeds_sent": 0,
            "voice_time_seconds": 0,
            "reactions_added": 0
        }
    
    return levels_data[guild_id][user_id]

async def check_and_assign_role(member, new_level):
    """Check if user reached a level milestone and assign role"""
    added_roles, _ = await reconcile_member_level_roles(member, new_level)
    return added_roles[0] if added_roles else None


def _get_mapped_level_roles(guild):
    """Return {level_requirement: discord.Role} for configured milestone roles found in guild."""
    mapped = {}
    for level_str, role_id in config.get("level_roles", {}).items():
        if not role_id:
            continue
        try:
            level_req = int(level_str)
            role_obj = guild.get_role(int(role_id))
        except (TypeError, ValueError):
            continue
        if role_obj:
            mapped[level_req] = role_obj
    return mapped


async def reconcile_member_level_roles(member, current_level):
    """
    Ensure member has the correct configured level roles for current_level.
    Adds missing eligible roles and removes ineligible configured level roles.
    Returns (added_roles, removed_roles).
    """
    mapped_roles = _get_mapped_level_roles(member.guild)
    if not mapped_roles:
        return [], []

    eligible_roles = [role for lvl, role in mapped_roles.items() if current_level >= lvl]
    eligible_ids = {role.id for role in eligible_roles}
    all_mapped_roles = list(mapped_roles.values())

    to_add = [role for role in eligible_roles if role not in member.roles]
    to_remove = [role for role in all_mapped_roles if (role in member.roles and role.id not in eligible_ids)]

    added_roles = []
    removed_roles = []

    if to_add:
        try:
            await member.add_roles(*to_add, reason=f"Auto level-role sync for Level {current_level}")
            added_roles.extend(to_add)
        except discord.Forbidden:
            print(f"❌ Missing permissions to add level roles for {member.name}")
        except Exception as e:
            print(f"❌ Error adding level roles for {member.name}: {e}")

    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason=f"Auto level-role sync for Level {current_level}")
            removed_roles.extend(to_remove)
        except discord.Forbidden:
            print(f"❌ Missing permissions to remove level roles for {member.name}")
        except Exception as e:
            print(f"❌ Error removing level roles for {member.name}: {e}")

    return added_roles, removed_roles

async def send_level_up_notice(member, new_level, total_xp, assigned_role=None):
    """Send level-up notice to the configured level-up channel only."""
    channel = member.guild.get_channel(LEVEL_UP_CHANNEL_ID) or bot.get_channel(LEVEL_UP_CHANNEL_ID)
    if not channel:
        print(f"⚠️ Level-up channel {LEVEL_UP_CHANNEL_ID} not found. Skipping notice.")
        return
    
    unlocked_title = get_title(new_level)
    embed_color = member.color if member.color.value != 0 else discord.Color.fuchsia()

    if new_level >= MAX_LEVEL:
        next_level_text = f"Max level reached ({MAX_LEVEL})"
        progress_value = f"`{'█' * 12}` 100.0%\n`MAX LEVEL`"
    else:
        xp_for_current = xp_for_level(new_level)
        xp_for_next = xp_for_level(new_level + 1)
        segment_current = max(0, total_xp - xp_for_current)
        segment_total = max(1, xp_for_next - xp_for_current)
        bar, pct = build_progress_bar(segment_current, segment_total)
        progress_value = f"`{bar}` {pct:.1f}%\n`{segment_current:.0f}/{segment_total:.0f} XP`"
        next_level_text = f"Level {new_level + 1} at {xp_for_next:.0f} XP"

    now_text = datetime.now().strftime("%I:%M %p").lstrip("0")
    embed = discord.Embed(
        title="🎉 Level Up!",
        description=f"{member.mention} reached **Level {new_level}** and unlocked **{unlocked_title}**",
        color=embed_color
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="🏷️ Title", value=unlocked_title, inline=True)
    embed.add_field(name="💎 Total XP", value=f"{total_xp:.0f} XP", inline=True)
    embed.add_field(name="🎯 Next Milestone", value=next_level_text, inline=False)
    embed.add_field(name="📈 Progress", value=progress_value, inline=False)

    if assigned_role:
        embed.add_field(
            name="🎭 Role Unlocked!",
            value=f"You received the **Level {new_level} - {assigned_role.name}** role!",
            inline=False
        )

    embed.set_footer(text=f"{member.display_name} • keep chatting to level up • Today at {now_text}")

    try:
        await channel.send(embed=embed)
    except discord.Forbidden:
        print(f"❌ Missing permissions to send level-up message to channel {LEVEL_UP_CHANNEL_ID}")
    except Exception as e:
        print(f"❌ Failed to send level-up message: {e}")

# Voice XP tracking loop
@tasks.loop(seconds=1)
async def voice_xp_loop():
    """Award XP to users in voice channels every second based on their voice state"""
    current_time = datetime.now()
    users_to_update = []
    
    for guild_id, users in list(voice_tracking.items()):
        guild = bot.get_guild(int(guild_id))
        if not guild:
            continue
            
        for user_id, join_time in list(users.items()):
            member = guild.get_member(int(user_id))
            if not member:
                continue
            
            # Get member's voice state
            voice_state = member.voice
            if not voice_state:
                # User is no longer in voice, skip
                continue
            
            # Calculate time in voice
            time_in_voice = (current_time - join_time).total_seconds()
            
            # Award XP based on voice state
            if time_in_voice >= 1:
                # Determine XP rate based on voice state
                if voice_state.self_deaf or voice_state.deaf:
                    xp_gain = config.get("xp_per_second_voice_deafened", 0.1)
                    state = "deafened"
                elif voice_state.mute:
                    # Server-muted users.
                    xp_gain = config.get("xp_per_second_voice_muted", 0.2)
                    state = "muted"
                elif voice_state.self_mute:
                    # Self-muted is treated as push-to-talk style earning.
                    xp_gain = config.get("xp_per_second_voice_push_to_talk", 0.3)
                    state = "push_to_talk"
                else:
                    xp_gain = config.get("xp_per_second_voice_active", 0.4)
                    state = "active"
                
                users_to_update.append((guild_id, user_id, xp_gain, state))
    
    # Update XP for users
    for guild_id, user_id, xp_gain, state in users_to_update:
        user_data = get_user_data(guild_id, user_id)
        old_level = user_data["level"]
        
        # Add voice XP based on state
        user_data["xp"] += xp_gain
        
        # Accumulate voice time (add 1 second)
        user_data["stats"]["voice_time_seconds"] += 1
        
        # Calculate new level
        new_level = get_level_from_xp(user_data["xp"])
        user_data["level"] = new_level
        
        # Check for level up (done in bulk to avoid spam)
        if new_level > old_level:
            guild = bot.get_guild(int(guild_id))
            if guild:
                member = guild.get_member(int(user_id))
                if member:
                    assigned_role = await check_and_assign_role(member, new_level)
                    await send_level_up_notice(member, new_level, user_data["xp"], assigned_role)
                    print(f"🎉 {member.name} leveled up to {new_level} via voice XP ({state})!")
    
    # Save data every loop if there were updates
    if users_to_update:
        save_json(LEVELS_FILE, levels_data)

@bot.event
async def on_ready():
    global PERSISTENT_VIEWS_REGISTERED
    print(f'{bot.user} is now online!')
    print(f'Bot ID: {bot.user.id}')
    print('------')
    if not PERSISTENT_VIEWS_REGISTERED:
        bot.add_view(VerifyStartView())
        bot.add_view(VerifyReviewView())
        bot.add_view(LFClanRoleView())
        bot.add_view(TicketCreateView())
        bot.add_view(TicketCloseView())
        bot.add_view(SupportTicketView())
        bot.add_view(SupportTicketControlView())
        bot.add_view(ConfessionAgreeView())
        PERSISTENT_VIEWS_REGISTERED = True
    save_json(CONFIG_FILE, config)

    # Sync slash commands to each guild (guild sync = instant, global sync = up to 1hr)
    try:
        for guild in bot.guilds:
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            print(f"✅ Synced {len(synced)} slash command(s) to {guild.name}")
    except Exception as e:
        print(f"⚠️ Failed to sync slash commands: {e}")
    
    # Initialize voice tracking for users already in voice channels
    for guild in bot.guilds:
        guild_id = str(guild.id)
        if guild_id not in voice_tracking:
            voice_tracking[guild_id] = {}
        
        for channel in guild.voice_channels:
            for member in channel.members:
                if not member.bot:
                    user_id = str(member.id)
                    voice_tracking[guild_id][user_id] = datetime.now()
                    print(f"🎤 Tracking {member.name} in {channel.name}")
    
    # Start voice XP tracking loop
    if not voice_xp_loop.is_running():
        voice_xp_loop.start()
        print("✅ Voice XP tracking started!")

    # Start admin API panel for website control.
    if admin_panel.BOT_ADMIN_API_ENABLED and not admin_panel.ADMIN_API_STARTED:
        await admin_panel.start_admin_api()

    # Snapshot all currently online users for last_seen tracking
    now_iso = datetime.now().isoformat()
    for guild in bot.guilds:
        for member in guild.members:
            if not member.bot and str(member.status) != "offline":
                last_seen_data[str(member.id)] = now_iso


@bot.event
async def on_presence_update(before, after):
    """Track when users go offline to record their last seen time."""
    if after.bot:
        return
    user_id = str(after.id)
    before_status = str(before.status)
    after_status = str(after.status)
    # When user goes offline, record the timestamp
    if after_status == "offline" and before_status != "offline":
        last_seen_data[user_id] = datetime.now().isoformat()
    # When user comes online, update to "now" (they are currently online)
    elif after_status != "offline" and before_status == "offline":
        last_seen_data[user_id] = datetime.now().isoformat()


# ── Setup commands are registered from setup_commands.py ──
import setup_commands
setup_commands.register(
    bot,
    VERIFY_BUTTON_CHANNEL_ID=VERIFY_BUTTON_CHANNEL_ID,
    VERIFY_BUTTON_TEXT=VERIFY_BUTTON_TEXT,
    VerifyStartView=VerifyStartView,
    LF_CLAN_BUTTON_TEXT=LF_CLAN_BUTTON_TEXT,
    LFClanRoleView=LFClanRoleView,
    TICKET_SETUP_CHANNEL_ID=TICKET_SETUP_CHANNEL_ID,
    TicketCreateView=TicketCreateView,
    ensure_level_roles=ensure_level_roles,
    SupportTicketView=SupportTicketView,
)

@bot.event
async def on_voice_state_update(member, before, after):
    """Track when users join/leave voice channels"""
    if member.bot:
        return
    
    guild_id = str(member.guild.id)
    user_id = str(member.id)
    
    # Initialize guild tracking if needed
    if guild_id not in voice_tracking:
        voice_tracking[guild_id] = {}
    
    # User joined a voice channel (wasn't in voice before, now is)
    if before.channel is None and after.channel is not None:
        voice_tracking[guild_id][user_id] = datetime.now()
        print(f"🎤 {member.name} joined voice channel: {after.channel.name}")
        print(f"   Currently tracking: {list(voice_tracking[guild_id].keys())}")
    
    # User left a voice channel (was in voice, now isn't)
    elif before.channel is not None and after.channel is None:
        if user_id in voice_tracking.get(guild_id, {}):
            join_time = voice_tracking[guild_id][user_id]
            time_spent = (datetime.now() - join_time).total_seconds()
            
            del voice_tracking[guild_id][user_id]
            print(f"🎤 {member.name} left voice channel: {before.channel.name} (spent {time_spent:.0f}s)")
            print(f"   Currently tracking: {list(voice_tracking[guild_id].keys())}")
    
    # User switched voice channels (stay tracked)
    elif before.channel != after.channel and before.channel is not None and after.channel is not None:
        # Keep the original join time when switching channels
        if user_id not in voice_tracking.get(guild_id, {}):
            voice_tracking[guild_id][user_id] = datetime.now()
        print(f"🎤 {member.name} switched from {before.channel.name} to {after.channel.name}")

@bot.event
async def on_reaction_add(reaction, user):
    """Track when users add reactions"""
    if user.bot:
        return
    
    if reaction.message.guild:
        guild_id = str(reaction.message.guild.id)
        user_id = str(user.id)
        user_data = get_user_data(guild_id, user_id)
        user_data["stats"]["reactions_added"] += 1
        save_json(LEVELS_FILE, levels_data)

# ── Anti-spam helpers ──
import hashlib as _hashlib
import re as _re
_URL_PATTERN = _re.compile(r'https?://\S+', _re.IGNORECASE)

def _content_hash(text):
    return _hashlib.md5((text or "").strip().lower().encode("utf-8", errors="ignore")).hexdigest()

async def _check_spam(message):
    """Check if a message is spam. Returns a reason string if spam, else None."""
    author = message.author
    uid = author.id
    now = datetime.now()

    # Exempt admins and moderators
    if message.guild:
        perms = author.guild_permissions
        if perms.administrator or perms.manage_messages:
            return None

    # Check if user is muted
    mute_until = _spam_muted_until.get(uid)
    if mute_until and now < mute_until:
        remaining = int((mute_until - now).total_seconds())
        mins = remaining // 60
        secs = remaining % 60
        return f"muted ({mins}m {secs}s remaining)"

    # 1) Message rate check
    times = _spam_msg_times.setdefault(uid, [])
    cutoff = now - timedelta(seconds=SPAM_MSG_WINDOW)
    times[:] = [t for t in times if t > cutoff]
    times.append(now)
    if len(times) > SPAM_MSG_LIMIT:
        return "sending messages too fast"

    # 2) Duplicate message check
    hashes = _spam_msg_hashes.setdefault(uid, [])
    cutoff_dup = now - timedelta(seconds=SPAM_DUP_WINDOW)
    hashes[:] = [(t, h) for t, h in hashes if t > cutoff_dup]
    msg_hash = _content_hash(message.content)
    hashes.append((now, msg_hash))
    dup_count = sum(1 for _, h in hashes if h == msg_hash)
    if dup_count >= SPAM_DUP_LIMIT:
        return "sending duplicate messages"

    # 3) Link / attachment spam check
    has_link = bool(_URL_PATTERN.search(message.content or ""))
    has_attachment = bool(message.attachments)
    if has_link or has_attachment:
        link_times = _spam_link_times.setdefault(uid, [])
        cutoff_link = now - timedelta(seconds=SPAM_LINK_WINDOW)
        link_times[:] = [t for t in link_times if t > cutoff_link]
        link_times.append(now)
        if len(link_times) > SPAM_LINK_LIMIT:
            return "sending too many links/attachments"

    return None

async def _handle_spam(message, reason):
    """Delete spam message, warn user, and optionally mute."""
    uid = message.author.id
    warnings = _spam_warnings.get(uid, 0) + 1
    _spam_warnings[uid] = warnings

    # Delete the spam message
    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound):
        pass

    # Determine action based on warning count
    mute_mins = 0
    if warnings == 1:
        # First warning — just a notice
        notice = (
            f"⚠️ **Spam Detected** — {message.author.mention}, please slow down!\n"
            f"Reason: **{reason}**\n"
            f"This is your **1st warning**. Further spam will result in a mute."
        )
    else:
        # Mute with escalating duration
        mute_idx = min(warnings - 2, len(SPAM_MUTE_DURATIONS) - 1)
        mute_secs = SPAM_MUTE_DURATIONS[mute_idx]
        mute_mins = mute_secs // 60
        _spam_muted_until[uid] = datetime.now() + timedelta(seconds=mute_secs)

        # Try to timeout the user via Discord's built-in timeout
        try:
            await message.author.timeout(
                timedelta(seconds=mute_secs),
                reason=f"Anti-spam: {reason} (warning #{warnings})"
            )
        except Exception:
            pass  # Fallback: bot-level mute tracking still works

        notice = (
            f"🔇 **Muted** — {message.author.mention} has been muted for **{mute_mins} minutes**.\n"
            f"Reason: **{reason}** (warning #{warnings})"
        )

    try:
        await message.channel.send(notice, delete_after=15)
    except Exception:
        pass

    # Log the moderation event to file
    _log_moderation_event({
        "timestamp": datetime.now().isoformat(),
        "user_id": str(uid),
        "user_name": str(message.author),
        "display_name": message.author.display_name,
        "reason": reason,
        "action": "mute" if warnings > 1 else "warning",
        "warning_number": warnings,
        "mute_duration": mute_mins if warnings > 1 else 0,
        "channel": message.channel.name if hasattr(message.channel, 'name') else str(message.channel.id),
        "message_content": (message.content or "")[:200],
    })

def _log_moderation_event(entry):
    """Append a moderation event to the log file."""
    try:
        if os.path.exists(MODERATION_LOG_FILE):
            with open(MODERATION_LOG_FILE, 'r', encoding='utf-8') as f:
                logs = json.load(f)
        else:
            logs = []
        logs.append(entry)
        # Keep last 500 entries to prevent file from growing too large
        if len(logs) > 500:
            logs = logs[-500:]
        save_json(MODERATION_LOG_FILE, logs)
    except Exception as e:
        print(f"\u26a0\ufe0f Failed to log moderation event: {e}")

@bot.event
async def on_message(message):
    # Ignore bot messages
    if message.author.bot:
        return

    # ── Anti-spam check (before command processing) ──
    if message.guild:
        spam_reason = await _check_spam(message)
        if spam_reason:
            await _handle_spam(message, spam_reason)
            return
    
    # Process commands first. If this is a valid command, delete the user's
    # command message so only bot responses remain in chat.
    ctx = await bot.get_context(message)
    if ctx.valid:
        allow_any_channel_commands = {"meme", "memepic"}
        invoked_command = (
            ctx.command.qualified_name.lower()
            if ctx.command and getattr(ctx.command, "qualified_name", None)
            else ""
        )
        skip_command_channel_restriction = invoked_command in allow_any_channel_commands

        is_admin = message.author.guild_permissions.administrator if message.guild else False
        has_higher_role = (
            any(
                (role.id in CHAT_COMMAND_ROLE_IDS) or (role.name.lower() in CHAT_COMMAND_ROLE_NAMES)
                for role in message.author.roles
            )
            if message.guild else
            False
        )

        # Restrict normal users to one command channel.
        if (
            message.guild
            and not is_admin
            and not has_higher_role
            and not skip_command_channel_restriction
            and message.channel.id != USER_COMMAND_CHANNEL_ID
        ):
            try:
                await message.reply(
                    f"❌ Please use bot commands only in <#{USER_COMMAND_CHANNEL_ID}>.",
                    mention_author=False
                )
            except Exception:
                pass
            try:
                await message.delete()
            except (discord.Forbidden, discord.NotFound):
                pass
            except Exception as e:
                print(f"⚠️ Failed to delete out-of-channel command message: {e}")
            return

        await bot.invoke(ctx)
        # Log command usage to moderation logs
        _log_moderation_event({
            "timestamp": datetime.now().isoformat(),
            "user_id": str(message.author.id),
            "user_name": str(message.author),
            "display_name": message.author.display_name,
            "reason": f"Used command: !{invoked_command}",
            "action": "command",
            "warning_number": 0,
            "mute_duration": 0,
            "channel": message.channel.name if hasattr(message.channel, 'name') else str(message.channel.id),
            "message_content": (message.content or "")[:200],
        })
        try:
            await message.delete()
        except (discord.Forbidden, discord.NotFound):
            pass
        except Exception as e:
            print(f"⚠️ Failed to delete command message: {e}")
        return
    
    # Only process XP in guild messages
    if not message.guild:
        return
    
    guild_id = str(message.guild.id)
    user_id = str(message.author.id)
    
    # Get user data
    user_data = get_user_data(guild_id, user_id)
    
    # Track message statistics
    user_data["stats"]["messages_sent"] += 1
    
    # Count emojis (both Unicode and custom Discord emojis)
    import re
    # Custom Discord emojis: <:name:id> or <a:name:id>
    custom_emojis = re.findall(r'<a?:\w+:\d+>', message.content)
    # Unicode emojis (approximate count)
    emoji_pattern = re.compile("["
        u"\U0001F600-\U0001F64F"  # emoticons
        u"\U0001F300-\U0001F5FF"  # symbols & pictographs
        u"\U0001F680-\U0001F6FF"  # transport & map symbols
        u"\U0001F1E0-\U0001F1FF"  # flags (iOS)
        u"\U00002702-\U000027B0"
        u"\U000024C2-\U0001F251"
        "]+", flags=re.UNICODE)
    unicode_emojis = emoji_pattern.findall(message.content)
    total_emojis = len(custom_emojis) + len(unicode_emojis)
    user_data["stats"]["emojis_sent"] += total_emojis
    
    # Count attachments (images, files, etc.)
    if message.attachments:
        user_data["stats"]["attachments_sent"] += len(message.attachments)
    
    # Count embeds
    if message.embeds:
        user_data["stats"]["embeds_sent"] += len(message.embeds)
    
    # Check cooldown with UTC-aware timestamps to avoid naive/aware subtraction errors.
    now = datetime.now(timezone.utc)
    cooldown = config.get("xp_cooldown_seconds", 25)
    
    if user_data["last_message"]:
        try:
            last_raw = str(user_data["last_message"]).strip()
            # Accept both +00:00 and trailing Z forms.
            last_time = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
            if last_time.tzinfo is None:
                last_time = last_time.replace(tzinfo=timezone.utc)
            else:
                last_time = last_time.astimezone(timezone.utc)
            if (now - last_time).total_seconds() < cooldown:
                # Still save stats even if on cooldown
                save_json(LEVELS_FILE, levels_data)
                return
        except Exception:
            # Ignore bad historical timestamp and continue awarding XP.
            pass
    
    # Award XP
    old_level = user_data["level"]
    xp_gain = config.get("xp_per_message", 5)
    user_data["xp"] += xp_gain
    user_data["last_message"] = now.isoformat()
    
    # Calculate new level
    new_level = get_level_from_xp(user_data["xp"])
    user_data["level"] = new_level
    
    # Save data
    save_json(LEVELS_FILE, levels_data)
    
    # Check for level up
    if new_level > old_level:
        print(f"🎉 {message.author.name} leveled up from {old_level} to {new_level}!")
        
        # Try to assign role
        assigned_role = await check_and_assign_role(message.author, new_level)
        await send_level_up_notice(message.author, new_level, user_data["xp"], assigned_role)

@bot.command(name='help')
@commands.cooldown(1, 3, commands.BucketType.user)
async def help_command(ctx, command_name: str = None):
    """Show help for bot commands."""
    admin_commands = {
        "setlevelrole", "removelevelrole", "setuproles", "setxp", "addxp", "removexp",
        "resetuser", "resetserver", "setlevel", "restart", "shutdown", "setupverify", "setuplfclan", "debugvoice", "botstatus", "setupsupport",
        "syncvoice", "synclevels", "dm", "purgemsg"
    }

    command_groups = {
        "General Commands": [
            "help", "pf", "rank", "leaderboard", "showlevelroles", "voicestats",
            "topchatters", "topvoice", "serverstats", "server", "xprates", "xplevel", "meme", "memepic"
        ],
        "Music Commands": [
            "play", "skip", "stop", "leave", "queue", "nowplaying"
        ],
        "Admin Commands": [
            "setlevelrole", "removelevelrole", "setuproles", "setxp", "addxp",
            "removexp", "resetuser", "resetserver", "setlevel", "restart", "shutdown", "setupverify", "setuplfclan", "setupsupport",
            "chat", "reply", "join", "dm", "debugvoice", "botstatus", "syncvoice", "synclevels", "purgemsg"
        ]
    }

    if command_name:
        cmd = bot.get_command(command_name.lower())
        if not cmd:
            await ctx.send(f"❌ Command `{command_name}` not found. Try `!help`.")
            return

        usage = f"!{cmd.qualified_name} {cmd.signature}".strip()
        if cmd.name == "chat":
            requested = (command_name or "").strip().lower()
            shown_name = "reply" if requested == "reply" else "chat"
            usage = f"!{shown_name} [#channel] <message>"
        aliases = ", ".join([f"`{a}`" for a in cmd.aliases]) if cmd.aliases else "None"
        if cmd.name in {"chat", "join"}:
            role_mentions = ", ".join(f"<@&{role_id}>" for role_id in sorted(CHAT_COMMAND_ROLE_IDS))
            access = f"Admin or one of: {role_mentions}"
        elif cmd.name in admin_commands:
            access = "Admin"
        else:
            access = "Everyone"

        embed = discord.Embed(
            title=f"Help: !{cmd.qualified_name}",
            color=discord.Color.blurple()
        )
        embed.add_field(name="Description", value=cmd.help or "No description available.", inline=False)
        embed.add_field(name="Usage", value=f"`{usage}`", inline=False)
        embed.add_field(name="Aliases", value=aliases, inline=True)
        embed.add_field(name="Access", value=access, inline=True)
        await ctx.send(embed=embed)
        return

    embed = discord.Embed(
        title="📘 Bot Commands",
        description="Use `!help <command>` for details on a specific command.",
        color=discord.Color.blurple()
    )

    def add_chunked_field(target_embed: discord.Embed, field_name: str, lines):
        """Add one or more fields while respecting Discord's 1024-char field limit."""
        chunk = []
        chunk_len = 0
        chunk_index = 0

        for line in lines:
            extra = len(line) + (1 if chunk else 0)  # newline if needed
            if chunk and (chunk_len + extra > 1024):
                suffix = "" if chunk_index == 0 else f" (cont. {chunk_index})"
                target_embed.add_field(
                    name=f"{field_name}{suffix}",
                    value="\n".join(chunk),
                    inline=False
                )
                chunk = [line]
                chunk_len = len(line)
                chunk_index += 1
            else:
                chunk.append(line)
                chunk_len += extra

        if chunk:
            suffix = "" if chunk_index == 0 else f" (cont. {chunk_index})"
            target_embed.add_field(
                name=f"{field_name}{suffix}",
                value="\n".join(chunk),
                inline=False
            )

    for group_name, command_names in command_groups.items():
        lines = []
        for name in command_names:
            cmd = bot.get_command(name)
            if not cmd:
                continue
            lines.append(f"`!{cmd.name}` - {cmd.help or 'No description'}")

        if lines:
            add_chunked_field(embed, group_name, lines)

    await ctx.send(embed=embed)

@bot.command(name='pf', aliases=['profile', 'stats'])
@commands.cooldown(1, 5, commands.BucketType.user)
async def profile(ctx, member: discord.Member = None):
    """Check detailed profile and statistics for a user"""
    member = member or ctx.author
    
    if member.bot:
        await ctx.send("Bots don't have profiles!")
        return
    
    user_data = get_user_data(ctx.guild.id, member.id)
    current_level = user_data["level"]
    current_xp = user_data["xp"]
    stats = user_data["stats"]
    current_title = get_title(current_level)

    # Calculate XP progress
    xp_for_current = xp_for_level(current_level)
    if current_level >= MAX_LEVEL:
        xp_progress = 1
        xp_needed = 1
        progress_value = f"`{'█' * 12}` 100.0%\n`MAX LEVEL`"
        next_goal_text = "Max level reached"
    else:
        xp_for_next = xp_for_level(current_level + 1)
        xp_progress = max(0, current_xp - xp_for_current)
        xp_needed = max(1, xp_for_next - xp_for_current)
        bar, pct = build_progress_bar(xp_progress, xp_needed)
        progress_value = f"`{bar}` {pct:.1f}%\n`{xp_progress:.0f}/{xp_needed:.0f} XP`"
        next_goal_text = f"Level {current_level + 1} at {xp_for_next:.0f} XP"

    # Voice status
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)
    current_session_time = 0
    if guild_id in voice_tracking and user_id in voice_tracking[guild_id]:
        current_session_time = (datetime.now() - voice_tracking[guild_id][user_id]).total_seconds()
        voice_status = f"🟢 Active ({format_duration(current_session_time)})"
    else:
        voice_status = "⚫ Offline"

    total_voice_time = stats['voice_time_seconds'] + current_session_time

    # Calculate rank
    rank = 0
    total_ranked = 0
    guild_id_str = str(ctx.guild.id)
    if guild_id_str in levels_data:
        sorted_users = sorted(
            levels_data[guild_id_str].items(),
            key=lambda x: x[1]["xp"],
            reverse=True
        )
        total_ranked = len(sorted_users)
        rank = next((i + 1 for i, (uid, _) in enumerate(sorted_users) if uid == user_id), 0)

    total_interactions = (
        stats['messages_sent'] + stats['reactions_added'] +
        stats['attachments_sent'] + stats['embeds_sent']
    )

    embed_color = member.color if member.color.value != 0 else discord.Color.blurple()
    embed = discord.Embed(
        title=f"✨ {member.display_name}'s Profile",
        description=f"{member.mention}\n**{current_title}** • Level **{current_level}**",
        color=embed_color,
        timestamp=datetime.now()
    )
    embed.set_thumbnail(url=member.display_avatar.url)

    embed.add_field(
        name="💎 Experience",
        value=f"**Total XP:** {current_xp:.0f}\n**Next Goal:** {next_goal_text}",
        inline=False
    )
    embed.add_field(
        name="📈 Progress",
        value=progress_value,
        inline=False
    )
    embed.add_field(
        name="💬 Chat",
        value=f"Messages: **{stats['messages_sent']:,}**\n"
              f"Emojis: **{stats['emojis_sent']:,}**\n"
              f"Reactions: **{stats['reactions_added']:,}**",
        inline=True
    )
    embed.add_field(
        name="📎 Media",
        value=f"Attachments: **{stats['attachments_sent']:,}**\n"
              f"Embeds: **{stats['embeds_sent']:,}**",
        inline=True
    )
    embed.add_field(
        name="🎤 Voice",
        value=f"Time: **{format_duration(total_voice_time)}**\n"
              f"Status: {voice_status}",
        inline=True
    )

    rank_text = f"#{rank} of {total_ranked}" if rank and total_ranked else "Not ranked yet"
    embed.add_field(
        name="🏅 Server Standing",
        value=f"Rank: **{rank_text}**\nInteractions: **{total_interactions:,}**",
        inline=False
    )

    embed.set_footer(text=f"Joined {member.joined_at.strftime('%B %d, %Y')}")
    
    await ctx.send(embed=embed)

@bot.command(name='rank')
@commands.cooldown(1, 5, commands.BucketType.user)
async def rank(ctx, member: discord.Member = None):
    """Check your current rank and XP"""
    member = member or ctx.author
    
    if member.bot:
        await ctx.send("Bots don't have ranks!")
        return
    
    user_data = get_user_data(ctx.guild.id, member.id)
    current_level = user_data["level"]
    current_title = get_title(current_level)
    current_xp = user_data["xp"]
    xp_for_current = xp_for_level(current_level)
    if current_level >= MAX_LEVEL:
        progress_text = f"MAX (Level {MAX_LEVEL})"
    else:
        xp_for_next = xp_for_level(current_level + 1)
        xp_progress = current_xp - xp_for_current
        xp_needed = xp_for_next - xp_for_current
        progress_text = f"{xp_progress:.0f}/{xp_needed:.0f} XP to Level {current_level + 1}"
    
    embed = discord.Embed(
        title=f"📊 {member.display_name}'s Rank",
        color=discord.Color.blue()
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Level", value=f"**{current_level}**", inline=True)
    embed.add_field(name="Title", value=current_title, inline=True)
    embed.add_field(name="Total XP", value=f"**{current_xp:.0f}**", inline=True)
    embed.add_field(name="Progress", value=progress_text, inline=False)
    
    # Show if user is currently in voice
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)
    if guild_id in voice_tracking and user_id in voice_tracking[guild_id]:
        time_in_voice = (datetime.now() - voice_tracking[guild_id][user_id]).total_seconds()
        minutes = int(time_in_voice // 60)
        seconds = int(time_in_voice % 60)
        
        # Determine XP rate based on voice state
        voice_state = member.voice
        if voice_state:
            if voice_state.self_deaf or voice_state.deaf:
                xp_rate = config.get("xp_per_second_voice_deafened", 0.1)
                state_text = "🔇 Deafened"
            elif voice_state.mute:
                xp_rate = config.get("xp_per_second_voice_muted", 0.2)
                state_text = "🔕 Muted"
            elif voice_state.self_mute:
                xp_rate = config.get("xp_per_second_voice_push_to_talk", 0.3)
                state_text = "⌨️ Push-to-Talk"
            else:
                xp_rate = config.get("xp_per_second_voice_active", 0.4)
                state_text = "🎙️ Active (Open Mic)"
            
            xp_earned = time_in_voice * xp_rate
            embed.add_field(
                name="🎤 Voice Activity",
                value=f"{state_text} | **{xp_rate} XP/s**\nIn voice for {minutes}m {seconds}s\n💎 Earned ~{xp_earned:.1f} XP this session",
                inline=False
            )
    
    await ctx.send(embed=embed)

@bot.command(name='leaderboard')
@commands.cooldown(1, 10, commands.BucketType.user)
async def leaderboard(ctx, limit: int = 10):
    """Show the server leaderboard"""
    guild_id = str(ctx.guild.id)
    
    if guild_id not in levels_data or not levels_data[guild_id]:
        await ctx.send("No ranking data available yet!")
        return

    # Keep leaderboard levels in sync even for offline/inactive users.
    updated, _, invalid_xp_fixed = sync_levels_from_xp_for_guild(guild_id)
    if updated or invalid_xp_fixed:
        save_json(LEVELS_FILE, levels_data)
    
    # Sort users by XP
    sorted_users = sorted(
        list(levels_data[guild_id].items()),
        key=lambda x: x[1]["xp"],
        reverse=True
    )[:limit]
    
    embed = discord.Embed(
        title=f"🏆 Top {min(limit, len(sorted_users))} Players",
        color=discord.Color.gold()
    )
    
    description = []
    for idx, (user_id, data) in enumerate(sorted_users, 1):
        member = ctx.guild.get_member(int(user_id))
        if member:
            medal = "🥇" if idx == 1 else "🥈" if idx == 2 else "🥉" if idx == 3 else f"**{idx}.**"
            title = get_title(data['level'])
            description.append(
                f"{medal} {member.mention} - Level **{data['level']}** ({title}) ({data['xp']:.0f} XP)"
            )
    
    embed.description = "\n".join(description)
    await ctx.send(embed=embed)

@bot.command(name='setlevelrole')
@commands.has_permissions(administrator=True)
async def set_level_role(ctx, level: int, role: discord.Role):
    """Assign a role to be given at a specific level"""
    config["level_roles"][str(level)] = str(role.id)
    save_json(CONFIG_FILE, config)
    
    await ctx.send(f"✅ Role **{role.name}** will now be awarded at Level **{level}**!")

@bot.command(name='removelevelrole')
@commands.has_permissions(administrator=True)
async def remove_level_role(ctx, level: int):
    """Remove a level role assignment"""
    if str(level) in config["level_roles"]:
        config["level_roles"][str(level)] = None
        save_json(CONFIG_FILE, config)
        await ctx.send(f"✅ Removed role assignment for Level **{level}**!")
    else:
        await ctx.send(f"❌ No role assigned for Level **{level}**!")

@bot.command(name='showlevelroles')
async def show_level_roles(ctx):
    """Show all configured level roles"""
    level_roles = config.get("level_roles", {})
    
    embed = discord.Embed(
        title="🎭 Level Roles Configuration",
        color=discord.Color.green()
    )
    
    description = []
    for level_str, role_id in sorted(level_roles.items(), key=lambda x: int(x[0])):
        if role_id:
            role = ctx.guild.get_role(int(role_id))
            if role:
                description.append(f"Level **{level_str}** → {role.mention}")
            else:
                description.append(f"Level **{level_str}** → Role Not Found")
        else:
            description.append(f"Level **{level_str}** → Not Set")
    
    embed.description = "\n".join(description) if description else "No level roles configured"
    await ctx.send(embed=embed)



@bot.command(name='setxp')
@commands.has_permissions(administrator=True)
async def set_xp(ctx, member: discord.Member, xp: int):
    """Set a member's XP (Admin only)"""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !setxp on {member} — xp={xp}")
    user_data = get_user_data(ctx.guild.id, member.id)
    old_level = user_data["level"]
    user_data["xp"] = xp
    new_level = get_level_from_xp(xp)
    user_data["level"] = new_level
    
    save_json(LEVELS_FILE, levels_data)

    # Sync level roles (add/remove) based on recalculated level.
    await reconcile_member_level_roles(member, new_level)
    
    await ctx.send(f"✅ Set {member.mention}'s XP to **{xp}** (Level **{new_level}**)")

@bot.command(name='addxp')
@commands.has_permissions(administrator=True)
async def add_xp(ctx, member: discord.Member, xp: int):
    """Add XP to a member (Admin only)"""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !addxp on {member} — xp={xp}")
    user_data = get_user_data(ctx.guild.id, member.id)
    old_level = user_data["level"]
    old_xp = user_data["xp"]
    user_data["xp"] += xp
    new_level = get_level_from_xp(user_data["xp"])
    user_data["level"] = new_level
    
    save_json(LEVELS_FILE, levels_data)

    # Sync level roles (add/remove) based on recalculated level.
    await reconcile_member_level_roles(member, new_level)
    
    embed = discord.Embed(
        title="✅ XP Added",
        description=f"Added **{xp} XP** to {member.mention}",
        color=discord.Color.green()
    )
    embed.add_field(name="Old XP", value=f"{old_xp} XP (Level {old_level})", inline=True)
    embed.add_field(name="New XP", value=f"{user_data['xp']} XP (Level {new_level})", inline=True)
    
    await ctx.send(embed=embed)

@bot.command(name='removexp')
@commands.has_permissions(administrator=True)
async def remove_xp(ctx, member: discord.Member, xp: int):
    """Remove XP from a member (Admin only)"""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !removexp on {member} — xp={xp}")
    user_data = get_user_data(ctx.guild.id, member.id)
    old_level = user_data["level"]
    old_xp = user_data["xp"]
    user_data["xp"] = max(0, user_data["xp"] - xp)  # Don't go below 0
    new_level = get_level_from_xp(user_data["xp"])
    user_data["level"] = new_level
    
    save_json(LEVELS_FILE, levels_data)

    # Sync level roles (add/remove) based on recalculated level.
    await reconcile_member_level_roles(member, new_level)
    
    embed = discord.Embed(
        title="✅ XP Removed",
        description=f"Removed **{xp} XP** from {member.mention}",
        color=discord.Color.orange()
    )
    embed.add_field(name="Old XP", value=f"{old_xp} XP (Level {old_level})", inline=True)
    embed.add_field(name="New XP", value=f"{user_data['xp']} XP (Level {new_level})", inline=True)
    
    await ctx.send(embed=embed)

@bot.command(name='resetuser')
@commands.has_permissions(administrator=True)
async def reset_user(ctx, member: discord.Member):
    """Reset a user's XP and level to 0 (Admin only)"""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !resetuser on {member}")
    guild_id = str(ctx.guild.id)
    user_id = str(member.id)
    
    if guild_id in levels_data and user_id in levels_data[guild_id]:
        old_data = levels_data[guild_id][user_id].copy()
        levels_data[guild_id][user_id] = {
            "xp": 0,
            "level": 0,
            "last_message": None
        }
        save_json(LEVELS_FILE, levels_data)
        
        embed = discord.Embed(
            title="🔄 User Reset",
            description=f"Reset {member.mention}'s progress",
            color=discord.Color.red()
        )
        embed.add_field(name="Previous Stats", value=f"Level **{old_data['level']}** ({old_data['xp']} XP)", inline=False)
        embed.add_field(name="New Stats", value="Level **0** (0 XP)", inline=False)
        
        await ctx.send(embed=embed)
    else:
        await ctx.send(f"❌ {member.mention} has no ranking data to reset!")

@bot.command(name='resetserver')
@commands.has_permissions(administrator=True)
async def reset_server(ctx):
    """Reset ALL leveling data for the server (Admin only)"""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !resetserver in {ctx.guild.name}")
    # Confirmation message
    embed = discord.Embed(
        title="⚠️ WARNING: Server Reset",
        description="This will **delete all XP and level data** for everyone in this server!\n\nReact with ✅ to confirm or ❌ to cancel.",
        color=discord.Color.red()
    )
    
    msg = await ctx.send(embed=embed)
    await msg.add_reaction("✅")
    await msg.add_reaction("❌")
    
    def check(reaction, user):
        return user == ctx.author and str(reaction.emoji) in ["✅", "❌"] and reaction.message.id == msg.id
    
    try:
        reaction, user = await bot.wait_for('reaction_add', timeout=30.0, check=check)
        
        if str(reaction.emoji) == "✅":
            guild_id = str(ctx.guild.id)
            
            if guild_id in levels_data:
                user_count = len(levels_data[guild_id])
                levels_data[guild_id] = {}
                save_json(LEVELS_FILE, levels_data)
                
                embed = discord.Embed(
                    title="✅ Server Reset Complete",
                    description=f"Successfully reset **{user_count}** users' data!",
                    color=discord.Color.green()
                )
                await ctx.send(embed=embed)
            else:
                await ctx.send("❌ No ranking data found for this server!")
        else:
            await ctx.send("❌ Server reset cancelled.")
            
    except TimeoutError:
        await ctx.send("❌ Server reset cancelled (timeout).")

@bot.command(name='setlevel')
@commands.has_permissions(administrator=True)
async def set_level(ctx, member: discord.Member, level: int):
    """Set a member's level directly (Admin only)"""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !setlevel on {member} — level={level}")
    if level < 0:
        await ctx.send("❌ Level cannot be negative!")
        return
    if level > MAX_LEVEL:
        await ctx.send(f"❌ Level cannot be higher than {MAX_LEVEL}!")
        return
    
    user_data = get_user_data(ctx.guild.id, member.id)
    old_level = user_data["level"]
    
    # Calculate XP needed for this level
    xp_needed = xp_for_level(level)
    user_data["xp"] = xp_needed
    user_data["level"] = level
    
    save_json(LEVELS_FILE, levels_data)

    # Sync level roles (add/remove) based on recalculated level.
    await reconcile_member_level_roles(member, level)
    
    embed = discord.Embed(
        title="✅ Level Set",
        description=f"Set {member.mention} to Level **{level}**",
        color=discord.Color.blue()
    )
    embed.add_field(name="Old Level", value=f"Level {old_level}", inline=True)
    embed.add_field(name="New Level", value=f"Level {level}", inline=True)
    embed.add_field(name="XP", value=f"{xp_needed} XP", inline=True)
    
    await ctx.send(embed=embed)

@bot.command(name='restart', aliases=['restartbot'])
@commands.has_permissions(administrator=True)
async def restart_bot(ctx):
    """Restart the bot process (Admin only)."""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !restart")
    await ctx.send("♻️ Restart requested. Saving data and restarting safely...")
    schedule_graceful_shutdown(
        reason=f"restart command by {ctx.author} ({ctx.author.id})",
        restart=True
    )


@bot.command(name='shutdown', aliases=['stopbot', 'closebot'])
@commands.has_permissions(administrator=True)
async def shutdown_bot(ctx):
    """Gracefully shut down the bot process (Admin only)."""
    print(f"🔐 ADMIN ACTION: {ctx.author} ({ctx.author.id}) used !shutdown")
    await ctx.send("🛑 Shutdown requested. Saving data and closing safely...")
    schedule_graceful_shutdown(
        reason=f"shutdown command by {ctx.author} ({ctx.author.id})",
        restart=False
    )

@bot.command(name='join')
async def join_voice(ctx):
    """Join your current voice channel (Admin or Chat Role)."""
    if not ctx.guild:
        await ctx.send("❌ This command can only be used in a server.")
        return

    has_chat_role = any(
        (role.id in CHAT_COMMAND_ROLE_IDS) or (role.name.lower() in CHAT_COMMAND_ROLE_NAMES)
        for role in ctx.author.roles
    )
    is_admin = ctx.author.guild_permissions.administrator
    if not (is_admin or has_chat_role):
        role_mentions = ", ".join(f"<@&{role_id}>" for role_id in sorted(CHAT_COMMAND_ROLE_IDS))
        your_role_ids = ", ".join(str(role.id) for role in ctx.author.roles) or "none"
        await ctx.send(
            f"❌ You need Admin or one of these roles: {role_mentions}\n"
            f"Your role IDs: `{your_role_ids}`"
        )
        return

    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("❌ Join a voice channel first.")
        return

    target_channel = ctx.author.voice.channel
    bot_member = ctx.guild.me or ctx.guild.get_member(bot.user.id)
    if bot_member is not None:
        perms = target_channel.permissions_for(bot_member)
        if not perms.connect:
            await ctx.send("❌ I don't have permission to connect to that voice channel.")
            return
        if not perms.speak:
            await ctx.send("❌ I don't have permission to speak in that voice channel.")
            return

    voice = ctx.guild.voice_client
    try:
        if voice and voice.is_connected():
            if voice.channel and voice.channel.id == target_channel.id:
                await ctx.send(f"ℹ️ I'm already in {target_channel.mention}.")
                return
            await voice.move_to(target_channel)
            await ctx.send(f"✅ Moved to {target_channel.mention}.")
            return

        # Disconnect any stale voice client first
        if voice:
            try:
                await voice.disconnect(force=True)
            except Exception:
                pass
            await asyncio.sleep(0.5)

        vc = await target_channel.connect(reconnect=True, self_deaf=True)
        print(f"🔊 Voice connect returned: {vc}, is_connected={vc.is_connected() if vc else 'N/A'}")

        # Wait up to 5 seconds for the connection to actually establish
        for _ in range(10):
            if vc and vc.is_connected():
                break
            await asyncio.sleep(0.5)

        if vc and vc.is_connected():
            await ctx.send(f"✅ Joined {target_channel.mention}.")
            print(f"✅ Successfully joined voice channel: {target_channel.name}")
        else:
            await ctx.send(f"⚠️ Connection to {target_channel.mention} may have failed. Please try again.")
            print(f"⚠️ Voice connection not established after timeout. vc={vc}")
    except Exception as e:
        print(f"❌ Voice join error: {e}")
        traceback.print_exc()
        await ctx.send(f"❌ Could not join voice channel: {e}")


@bot.command(name='chat', aliases=['reply'])
async def chat_channel(ctx, *, content: str = None):
    """Send a message as the bot to a specific channel/chat (Admin or Chat Role). Supports attachments."""
    if not ctx.guild:
        await ctx.send("❌ This command can only be used in a server.")
        return

    has_chat_role = any(
        (role.id in CHAT_COMMAND_ROLE_IDS) or (role.name.lower() in CHAT_COMMAND_ROLE_NAMES)
        for role in ctx.author.roles
    )
    is_admin = ctx.author.guild_permissions.administrator
    if not (is_admin or has_chat_role):
        role_mentions = ", ".join(f"<@&{role_id}>" for role_id in sorted(CHAT_COMMAND_ROLE_IDS))
        your_role_ids = ", ".join(str(role.id) for role in ctx.author.roles) or "none"
        await ctx.send(
            f"❌ You need Admin or one of these roles: {role_mentions}\n"
            f"Your role IDs: `{your_role_ids}`"
        )
        return

    attachments = list(ctx.message.attachments) if ctx.message and ctx.message.attachments else []
    # Fallback: allow replying to a message and forwarding its attachments.
    if not attachments and ctx.message and ctx.message.reference:
        referenced = ctx.message.reference.resolved
        if isinstance(referenced, discord.Message) and referenced.attachments:
            attachments = list(referenced.attachments)

    if not content and not attachments:
        await ctx.send("Usage: `!chat [#channel] <message>` (you can also attach files/photos)")
        return

    target_channel = ctx.channel
    message = content.strip() if content else ""
    parts = message.split(maxsplit=1)
    first = parts[0] if parts else ""
    rest = parts[1] if len(parts) > 1 else ""

    def get_channel_or_thread_by_id(channel_id: int):
        getter = getattr(ctx.guild, "get_channel_or_thread", None)
        if getter:
            return getter(channel_id)
        return ctx.guild.get_channel(channel_id)

    def parse_channel_mention(token: str):
        if token.startswith("<#") and token.endswith(">"):
            channel_id_str = token[2:-1]
            if channel_id_str.isdigit():
                return get_channel_or_thread_by_id(int(channel_id_str))
        return None

    # Support accidental format: "!chat # <#channel> message"
    if first == "#":
        rest_parts = rest.split(maxsplit=1)
        mention_token = rest_parts[0] if rest_parts else ""
        mention_channel = parse_channel_mention(mention_token)
        if mention_channel:
            target_channel = mention_channel
            message = rest_parts[1] if len(rest_parts) > 1 else ""
    else:
        # Preferred format: "!chat <#channel> message"
        mention_channel = parse_channel_mention(first)
        if mention_channel:
            target_channel = mention_channel
            message = rest
        # Optional plain name format: "!chat #channel-name message"
        elif first.startswith("#") and len(first) > 1:
            all_messageable = [c for c in ctx.guild.channels if hasattr(c, "send")]
            all_messageable.extend([t for t in ctx.guild.threads if hasattr(t, "send")])
            name_channel = discord.utils.get(all_messageable, name=first[1:])
            if name_channel:
                target_channel = name_channel
                message = rest

    message = message.strip()

    # ── Security: sanitize message content ──
    if message:
        message = message.replace("@everyone", "@​everyone").replace("@here", "@​here")
        if len(message) > 2000:
            await ctx.send("❌ Message too long. Discord limits messages to 2000 characters.")
            return

    if not message and not attachments:
        await ctx.send("❌ Missing message text or attachment. Usage: `!chat [#channel] <message>`")
        return
    if not hasattr(target_channel, "send"):
        await ctx.send("❌ That target does not support chat messages. Use a text channel, thread, or voice channel chat.")
        return

    try:
        sent_attachments = 0
        failed_attachments = 0

        # Send message text first (if any).
        if message:
            await target_channel.send(content=message)

        # Send attachments one-by-one so one failure doesn't block all files.
        for attachment in attachments:
            try:
                file = await attachment.to_file()
                await target_channel.send(file=file)
                sent_attachments += 1
            except Exception:
                failed_attachments += 1

        # If there was no text and no attachment could be sent, surface failure.
        if not message and attachments and sent_attachments == 0:
            await ctx.send("❌ Could not send the attachment(s). Check file size/type and bot permissions.")
            return

        # Optional warning when some attachments failed.
        if failed_attachments > 0:
            await ctx.send(f"⚠️ Sent {sent_attachments} attachment(s), failed {failed_attachments}.")

        if target_channel.id != ctx.channel.id:
            extra = f" with {sent_attachments} attachment(s)" if sent_attachments else ""
            await ctx.send(f"✅ Sent message to {target_channel.mention}{extra}")
    except discord.Forbidden:
        await ctx.send("❌ I don't have permission to send messages in that channel.")
    except Exception as e:
        await ctx.send(f"❌ Failed to send message: {e}")

@bot.command(name='dm')
@commands.has_permissions(administrator=True)
async def dm_user(ctx, user: discord.Member, *, message: str):
    """Send a DM to a user as the bot (Admin only)."""
    try:
        await user.send(message)
        await ctx.send(f"✅ Sent DM to {user.mention}")
    except discord.Forbidden:
        await ctx.send("❌ I can't DM that user. They may have DMs disabled.")
    except Exception as e:
        await ctx.send(f"❌ Failed to DM user: {e}")

@bot.command(name='purgemsg', aliases=['purge', 'clearmsg'])
@commands.has_permissions(administrator=True)
async def purge_messages(ctx, amount: int):
    """Delete recent messages in the current channel chat (Admin only, max 1000)."""
    if amount <= 0:
        await ctx.send("❌ Please provide a number greater than 0.")
        return
    if amount > 1000:
        await ctx.send("❌ Maximum allowed is 1000 messages per command.")
        return

    try:
        if not hasattr(ctx.channel, "history"):
            await ctx.send("❌ This channel type does not support message history.")
            return

        # Collect messages from current channel chat (text, thread, voice-chat).
        target_messages = []
        async for msg in ctx.channel.history(limit=min(amount + 25, 1025)):
            # on_message may already delete the command, so just skip if present.
            if msg.id == ctx.message.id:
                continue
            target_messages.append(msg)
            if len(target_messages) >= amount:
                break

        if not target_messages:
            await ctx.send("ℹ️ No messages found to delete.")
            return

        now = datetime.now().astimezone()
        bulk_candidates = []
        single_delete = []

        for msg in target_messages:
            # Bulk delete only supports messages newer than 14 days.
            if (now - msg.created_at).total_seconds() < (14 * 24 * 60 * 60):
                bulk_candidates.append(msg)
            else:
                single_delete.append(msg)

        deleted_count = 0

        # Use bulk delete where supported for speed.
        if bulk_candidates and hasattr(ctx.channel, "delete_messages"):
            for i in range(0, len(bulk_candidates), 100):
                chunk = bulk_candidates[i:i + 100]
                try:
                    await ctx.channel.delete_messages(chunk)
                    deleted_count += len(chunk)
                except Exception:
                    # Fallback to per-message delete for this chunk.
                    for msg in chunk:
                        try:
                            await msg.delete()
                            deleted_count += 1
                        except Exception:
                            pass
        else:
            single_delete.extend(bulk_candidates)

        # Delete old/remaining messages one-by-one.
        for msg in single_delete:
            try:
                await msg.delete()
                deleted_count += 1
            except Exception:
                pass

        notice = await ctx.send(f"🧹 Deleted **{deleted_count}** messages.")
        try:
            await notice.delete(delay=5)
        except Exception:
            pass
    except discord.Forbidden:
        await ctx.send("❌ I don't have permission to manage messages in this channel.")
    except Exception as e:
        await ctx.send(f"❌ Failed to purge messages: {e}")

@bot.command(name='voicestats')
@commands.cooldown(1, 10, commands.BucketType.user)
async def voice_stats(ctx):
    """Show who is currently earning voice XP"""
    guild_id = str(ctx.guild.id)
    
    # Debug: Show what's being tracked
    print(f"Debug - Guild ID: {guild_id}")
    print(f"Debug - Voice tracking keys: {list(voice_tracking.keys())}")
    if guild_id in voice_tracking:
        print(f"Debug - Tracked users in this guild: {list(voice_tracking[guild_id].keys())}")
    
    if guild_id not in voice_tracking or not voice_tracking[guild_id]:
        # Check if anyone is actually in voice
        users_in_voice = []
        for channel in ctx.guild.voice_channels:
            for member in channel.members:
                if not member.bot:
                    users_in_voice.append(f"{member.display_name} in {channel.name}")
        
        if users_in_voice:
            await ctx.send(f"⚠️ Voice tracking issue detected!\n\nUsers in voice but not tracked:\n" + "\n".join(users_in_voice) + "\n\nTry having them leave and rejoin voice channels.")
        else:
            await ctx.send("No one is currently in voice channels!")
        return
    
    embed = discord.Embed(
        title="🎤 Voice Channel Activity",
        description="Users currently earning XP in voice channels:",
        color=discord.Color.purple()
    )
    
    current_time = datetime.now()
    found_users = False
    for user_id, join_time in voice_tracking[guild_id].items():
        member = ctx.guild.get_member(int(user_id))
        if member and member.voice:
            found_users = True
            time_in_voice = (current_time - join_time).total_seconds()
            minutes = int(time_in_voice // 60)
            seconds = int(time_in_voice % 60)
            
            # Determine XP rate and state
            voice_state = member.voice
            if voice_state.self_deaf or voice_state.deaf:
                xp_rate = config.get("xp_per_second_voice_deafened", 0.1)
                state_emoji = "🔇"
                state_text = "Deafened"
            elif voice_state.mute:
                xp_rate = config.get("xp_per_second_voice_muted", 0.2)
                state_emoji = "🔕"
                state_text = "Muted"
            elif voice_state.self_mute:
                xp_rate = config.get("xp_per_second_voice_push_to_talk", 0.3)
                state_emoji = "⌨️"
                state_text = "Push-to-Talk"
            else:
                xp_rate = config.get("xp_per_second_voice_active", 0.4)
                state_emoji = "🎙️"
                state_text = "Active"
            
            xp_earned = time_in_voice * xp_rate
            
            embed.add_field(
                name=f"{state_emoji} {member.display_name}",
                value=f"**{state_text}** | {xp_rate} XP/s\n⏱️ {minutes}m {seconds}s\n💎 ~{xp_earned:.1f} XP earned",
                inline=True
            )
    
    if not found_users:
        await ctx.send("No tracked users found (they may have left).")
    else:
        embed.set_footer(
            text="🎙️ Active | ⌨️ Push-to-Talk | 🔕 Muted | 🔇 Deafened"
        )
        await ctx.send(embed=embed)

@bot.command(name='debugvoice')
@commands.has_permissions(administrator=True)
async def debug_voice(ctx):
    """Debug command to check voice tracking (Admin only)"""
    guild_id = str(ctx.guild.id)
    
    embed = discord.Embed(
        title="🔧 Voice Tracking Debug",
        color=discord.Color.orange()
    )
    
    # Show who's actually in voice channels
    in_voice = []
    for channel in ctx.guild.voice_channels:
        for member in channel.members:
            if not member.bot:
                in_voice.append(f"✅ {member.display_name} in {channel.name}")
    
    if in_voice:
        embed.add_field(
            name="Users in Voice Channels",
            value="\n".join(in_voice),
            inline=False
        )
    else:
        embed.add_field(
            name="Users in Voice Channels",
            value="None",
            inline=False
        )
    
    # Show who's being tracked
    if guild_id in voice_tracking and voice_tracking[guild_id]:
        tracked = []
        for user_id in voice_tracking[guild_id].keys():
            member = ctx.guild.get_member(int(user_id))
            if member:
                tracked.append(f"📊 {member.display_name}")
        
        if tracked:
            embed.add_field(
                name="Tracked Users",
                value="\n".join(tracked),
                inline=False
            )
        else:
            embed.add_field(
                name="Tracked Users",
                value="None (IDs exist but members not found)",
                inline=False
            )
    else:
        embed.add_field(
            name="Tracked Users",
            value="None",
            inline=False
        )
    
    # Show XP loop status
    embed.add_field(
        name="Voice XP Loop Status",
        value="✅ Running" if voice_xp_loop.is_running() else "❌ Not Running",
        inline=False
    )
    
    await ctx.send(embed=embed)

@bot.command(name='botstatus', aliases=['statusbot'])
@commands.has_permissions(administrator=True)
@commands.cooldown(1, 10, commands.BucketType.user)
async def bot_status(ctx):
    """Show bot health status (Admin only)."""
    uptime = datetime.now() - BOT_START_TIME
    uptime_text = str(uptime).split('.')[0]
    latency_ms = bot.latency * 1000 if bot.latency is not None else 0
    tracked_users = sum(len(users) for users in voice_tracking.values())

    checks = [
        ("Gateway", not bot.is_closed(), "Connected" if not bot.is_closed() else "Disconnected"),
        ("Voice XP Loop", voice_xp_loop.is_running(), "Running" if voice_xp_loop.is_running() else "Stopped"),
        ("Levels File", os.path.exists(LEVELS_FILE), "Found" if os.path.exists(LEVELS_FILE) else "Missing"),
        ("Config File", os.path.exists(CONFIG_FILE), "Found" if os.path.exists(CONFIG_FILE) else "Missing"),
    ]
    healthy = all(item[1] for item in checks)

    embed = discord.Embed(
        title="Bot Status",
        description="Healthy" if healthy else "Issue detected",
        color=discord.Color.green() if healthy else discord.Color.orange()
    )
    embed.add_field(name="Latency", value=f"{latency_ms:.0f} ms", inline=True)
    embed.add_field(name="Uptime", value=uptime_text, inline=True)
    embed.add_field(name="Servers", value=str(len(bot.guilds)), inline=True)
    embed.add_field(name="Tracked Voice Users", value=str(tracked_users), inline=True)

    check_lines = []
    for check_name, passed, detail in checks:
        check_lines.append(f"{'OK' if passed else 'FAIL'} {check_name}: {detail}")
    embed.add_field(name="Health Checks", value="\n".join(check_lines), inline=False)

    await ctx.send(embed=embed)

@bot.command(name='whereami')
@commands.has_permissions(administrator=True)
async def where_am_i(ctx):
    """Show host/process info for this running bot instance (Admin only)."""
    uptime = datetime.now() - BOT_START_TIME
    uptime_text = str(uptime).split('.')[0]
    await ctx.send(
        "🧭 Bot Runtime Location\n"
        f"Host: `{socket.gethostname()}`\n"
        f"OS: `{platform.platform()}`\n"
        f"PID: `{os.getpid()}`\n"
        f"CWD: `{os.getcwd()}`\n"
        f"Started: `{BOT_START_TIME.isoformat()}`\n"
        f"Uptime: `{uptime_text}`"
    )

@bot.command(name='topchatters')
@commands.cooldown(1, 10, commands.BucketType.user)
async def top_chatters(ctx, limit: int = 10):
    """Show the most active chatters by message count"""
    guild_id = str(ctx.guild.id)
    
    if guild_id not in levels_data or not levels_data[guild_id]:
        await ctx.send("No chat data available yet!")
        return
    
    # Sort users by messages sent
    sorted_users = sorted(
        list(levels_data[guild_id].items()),
        key=lambda x: x[1].get("stats", {}).get("messages_sent", 0),
        reverse=True
    )[:limit]
    
    embed = discord.Embed(
        title=f"💬 Top {min(limit, len(sorted_users))} Chatters",
        description="Users with the most messages sent",
        color=discord.Color.blue()
    )
    
    description = []
    for idx, (user_id, data) in enumerate(sorted_users, 1):
        member = ctx.guild.get_member(int(user_id))
        if member:
            messages = data.get("stats", {}).get("messages_sent", 0)
            emojis = data.get("stats", {}).get("emojis_sent", 0)
            medal = "🥇" if idx == 1 else "🥈" if idx == 2 else "🥉" if idx == 3 else f"**{idx}.**"
            description.append(
                f"{medal} {member.mention} - {messages:,} messages ({emojis:,} emojis)"
            )
    
    embed.description = "\n".join(description) if description else "No data available"
    await ctx.send(embed=embed)

@bot.command(name='topvoice')
@commands.cooldown(1, 10, commands.BucketType.user)
async def top_voice(ctx, limit: int = 10):
    """Show the users with the most voice time"""
    guild_id = str(ctx.guild.id)
    
    if guild_id not in levels_data or not levels_data[guild_id]:
        await ctx.send("No voice data available yet!")
        return
    
    # Calculate total voice time including current sessions
    user_voice_times = {}
    
    for user_id, data in list(levels_data[guild_id].items()):
        # Get accumulated voice time from stats
        total_voice_time = data.get("stats", {}).get("voice_time_seconds", 0)
        
        # Add current session time if user is in voice
        if user_id in voice_tracking.get(guild_id, {}):
            current_session = (datetime.now() - voice_tracking[guild_id][user_id]).total_seconds()
            total_voice_time += current_session
        
        user_voice_times[user_id] = total_voice_time
    
    # Sort users by total voice time (accumulated + current session)
    sorted_users = sorted(
        user_voice_times.items(),
        key=lambda x: x[1],
        reverse=True
    )[:limit]
    
    embed = discord.Embed(
        title=f"🎤 Top {min(limit, len(sorted_users))} Voice Users",
        description="Users with the most voice chat time",
        color=discord.Color.green()
    )
    
    description = []
    for idx, (user_id, voice_seconds) in enumerate(sorted_users, 1):
        member = ctx.guild.get_member(int(user_id))
        if member and voice_seconds > 0:  # Only show users with voice time
            hours = int(voice_seconds // 3600)
            minutes = int((voice_seconds % 3600) // 60)
            medal = "🥇" if idx == 1 else "🥈" if idx == 2 else "🥉" if idx == 3 else f"**{idx}.**"
            
            # Check if user is currently in voice
            is_active = user_id in voice_tracking.get(guild_id, {})
            status = " 🟢" if is_active else ""
            
            description.append(
                f"{medal} {member.mention}{status} - {hours}h {minutes}m"
            )
    
    if not description:
        await ctx.send("No voice activity recorded yet!")
        return
    
    embed.description = "\n".join(description)
    embed.set_footer(text="🟢 = Currently in voice")
    await ctx.send(embed=embed)

@bot.command(name='serverstats')
@commands.cooldown(1, 10, commands.BucketType.user)
async def server_stats(ctx):
    """Show overall server statistics"""
    guild_id = str(ctx.guild.id)
    
    if guild_id not in levels_data or not levels_data[guild_id]:
        await ctx.send("No server data available yet!")
        return
    
    total_messages = 0
    total_emojis = 0
    total_attachments = 0
    total_reactions = 0
    total_voice_time = 0
    active_users = 0
    
    for user_id, data in list(levels_data[guild_id].items()):
        stats = data.get("stats", {})
        total_messages += stats.get("messages_sent", 0)
        total_emojis += stats.get("emojis_sent", 0)
        total_attachments += stats.get("attachments_sent", 0)
        total_reactions += stats.get("reactions_added", 0)
        
        # Add accumulated voice time
        voice_time = stats.get("voice_time_seconds", 0)
        
        # Add current session time if user is in voice
        if user_id in voice_tracking.get(guild_id, {}):
            current_session = (datetime.now() - voice_tracking[guild_id][user_id]).total_seconds()
            voice_time += current_session
        
        total_voice_time += voice_time
        
        if stats.get("messages_sent", 0) > 0:
            active_users += 1
    
    total_voice_hours = int(total_voice_time // 3600)
    
    # Count currently active voice users
    active_voice_users = len(voice_tracking.get(guild_id, {}))
    
    embed = discord.Embed(
        title=f"📊 {ctx.guild.name} Statistics",
        description="Overall server activity statistics",
        color=discord.Color.gold()
    )
    embed.set_thumbnail(url=ctx.guild.icon.url if ctx.guild.icon else None)
    
    embed.add_field(
        name="💬 Chat Activity",
        value=f"**Messages:** {total_messages:,}\n"
              f"**Emojis:** {total_emojis:,}\n"
              f"**Reactions:** {total_reactions:,}",
        inline=True
    )
    
    embed.add_field(
        name="📎 Media",
        value=f"**Attachments:** {total_attachments:,}",
        inline=True
    )
    
    embed.add_field(
        name="🎤 Voice",
        value=f"**Total Time:** {total_voice_hours:,}h\n"
              f"**Active Now:** {active_voice_users} users",
        inline=True
    )
    
    embed.add_field(
        name="👥 Users",
        value=f"**Active Users:** {active_users:,}\n"
              f"**Total Members:** {ctx.guild.member_count:,}",
        inline=False
    )
    
    await ctx.send(embed=embed)

@bot.command(name='server')
@commands.cooldown(1, 10, commands.BucketType.user)
async def server_info(ctx):
    """Show basic server information"""
    guild = ctx.guild
    if not guild:
        await ctx.send("❌ This command can only be used in a server.")
        return

    owner_name = guild.owner.mention if guild.owner else "Unknown"
    created_text = guild.created_at.strftime("%B %d, %Y")

    embed = discord.Embed(
        title="🛡️ Server Information",
        color=discord.Color.blurple()
    )
    embed.add_field(name="Server Name", value=guild.name, inline=False)
    embed.add_field(name="Members", value=f"{guild.member_count:,}", inline=True)
    embed.add_field(name="Owner", value=owner_name, inline=True)
    embed.add_field(name="Created On", value=created_text, inline=False)

    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)

    await ctx.send(embed=embed)

@bot.command(name='syncvoice')
@commands.has_permissions(administrator=True)
async def sync_voice(ctx):
    """Manually initialize voice tracking for users currently in voice (Admin only)"""
    guild_id = str(ctx.guild.id)
    
    if guild_id not in voice_tracking:
        voice_tracking[guild_id] = {}
    
    synced_users = []
    for channel in ctx.guild.voice_channels:
        for member in channel.members:
            if not member.bot:
                user_id = str(member.id)
                if user_id not in voice_tracking[guild_id]:
                    voice_tracking[guild_id][user_id] = datetime.now()
                    synced_users.append(f"{member.display_name} in {channel.name}")
    
    if synced_users:
        embed = discord.Embed(
            title="✅ Voice Tracking Synced",
            description="Started tracking the following users:",
            color=discord.Color.green()
        )
        embed.add_field(
            name="Users Now Tracked",
            value="\n".join(synced_users),
            inline=False
        )
        await ctx.send(embed=embed)
    else:
        await ctx.send("No new users to sync - all voice users are already being tracked!")

@bot.command(name='synclevels', aliases=['resynclevels', 'fixlevels'])
@commands.has_permissions(administrator=True)
async def sync_levels(ctx):
    """Recalculate stored levels from XP and auto-fix level roles (Admin only)"""
    guild_id = str(ctx.guild.id)

    if guild_id not in levels_data or not levels_data[guild_id]:
        await ctx.send("No level data found for this server.")
        return

    updated, unchanged, invalid_xp_fixed = sync_levels_from_xp_for_guild(guild_id)
    role_added = 0
    role_removed = 0
    role_sync_failed = 0

    # Iterate over a snapshot so concurrent XP updates won't resize the dict mid-loop.
    for user_id, data in list(levels_data[guild_id].items()):
        member = ctx.guild.get_member(int(user_id))
        if member is None:
            try:
                member = await ctx.guild.fetch_member(int(user_id))
            except Exception:
                member = None

        if not member or member.bot:
            continue

        try:
            member_level = int(data.get("level", 0))
        except (TypeError, ValueError):
            member_level = 0

        try:
            added_roles, removed_roles = await reconcile_member_level_roles(member, member_level)
            role_added += len(added_roles)
            role_removed += len(removed_roles)
        except Exception:
            role_sync_failed += 1

    save_json(LEVELS_FILE, levels_data)

    embed = discord.Embed(
        title="🔄 Level Sync Complete",
        description="Recalculated levels from XP and synchronized level roles.",
        color=discord.Color.green()
    )
    embed.add_field(name="Updated Users", value=str(updated), inline=True)
    embed.add_field(name="Unchanged Users", value=str(unchanged), inline=True)
    embed.add_field(name="Invalid XP Fixed", value=str(invalid_xp_fixed), inline=True)
    embed.add_field(name="Roles Added", value=str(role_added), inline=True)
    embed.add_field(name="Roles Removed", value=str(role_removed), inline=True)
    embed.add_field(name="Role Sync Failed", value=str(role_sync_failed), inline=True)
    embed.set_footer(text="Leaderboard levels should now match the current XP curve.")
    await ctx.send(embed=embed)

@bot.command(name='xprates')
@commands.cooldown(1, 5, commands.BucketType.user)
async def xp_rates(ctx):
    """Show all XP earning rates"""
    embed = discord.Embed(
        title="💎 XP Earning Rates",
        description="How to earn XP in this server:",
        color=discord.Color.gold()
    )
    
    embed.add_field(
        name="💬 Chat Messages",
        value=f"**{config.get('xp_per_message', 5)} XP** per message\n"
              f"Cooldown: {config.get('xp_cooldown_seconds', 25)} seconds",
        inline=False
    )
    
    embed.add_field(
        name="🎤 Voice Chat",
        value=f"🎙️ **Active (Open Mic):** {config.get('xp_per_second_voice_active', 0.4):.1f} XP/sec\n"
              f"⌨️ **Push-to-Talk:** {config.get('xp_per_second_voice_push_to_talk', 0.3):.1f} XP/sec\n"
              f"🔕 **Muted:** {config.get('xp_per_second_voice_muted', 0.2):.1f} XP/sec\n"
              f"🔇 **Deafened:** {config.get('xp_per_second_voice_deafened', 0.1):.1f} XP/sec",
        inline=False
    )
    
    # Calculate some helpful comparisons
    active_hour = config.get("xp_per_second_voice_active", 0.4) * 3600
    ptt_hour = config.get("xp_per_second_voice_push_to_talk", 0.3) * 3600
    muted_hour = config.get("xp_per_second_voice_muted", 0.2) * 3600
    deafened_hour = config.get("xp_per_second_voice_deafened", 0.1) * 3600
    
    embed.add_field(
        name="📊 Hourly Comparison",
        value=f"🎙️ Active: **{active_hour:.0f} XP/hour**\n"
              f"⌨️ Push-to-Talk: **{ptt_hour:.0f} XP/hour**\n"
              f"🔕 Muted: **{muted_hour:.0f} XP/hour**\n"
              f"🔇 Deafened: **{deafened_hour:.0f} XP/hour**",
        inline=False
    )
    
    embed.add_field(
        name="💡 Tips",
        value="• Keep your mic active (not muted) to earn **3.5x more XP**!\n"
              "• Avoid being deafened if you want to earn XP efficiently\n"
              "• Combine chat and voice activity for maximum XP gain",
        inline=False
    )
    
    await ctx.send(embed=embed)

@bot.command(name='xplevel', aliases=['levelxp', 'xpforlevel'])
@commands.cooldown(1, 5, commands.BucketType.user)
async def xp_for_exact_level(ctx, level: int):
    """Show exact total XP required to reach a specific level"""
    if level < 0:
        await ctx.send("❌ Level cannot be negative.")
        return
    if level > MAX_LEVEL:
        await ctx.send(f"❌ Level cannot be higher than {MAX_LEVEL}.")
        return

    total_xp_needed = xp_for_level(level)
    if level == 0:
        previous_total = 0
    else:
        previous_total = xp_for_level(level - 1)
    this_level_delta = total_xp_needed - previous_total

    embed = discord.Embed(
        title=f"📌 XP Requirement for Level {level}",
        color=discord.Color.teal()
    )
    embed.add_field(name="Total XP Needed", value=f"**{total_xp_needed:.0f} XP**", inline=False)
    embed.add_field(name="XP For This Level", value=f"**{this_level_delta:.0f} XP**", inline=True)
    if level < MAX_LEVEL:
        next_total = xp_for_level(level + 1)
        embed.add_field(
            name=f"Next Level ({level + 1})",
            value=f"**{next_total:.0f} XP** total",
            inline=True
        )
    else:
        embed.add_field(name="Next Level", value="MAX LEVEL reached", inline=True)

    await ctx.send(embed=embed)

# ── Usage guides for every command (used by global error handler) ──
COMMAND_USAGE = {
    "xplevel":        {"usage": "!xplevel <level>",        "example": "!xplevel 120",               "desc": "Show XP needed for a specific level"},
    "pf":             {"usage": "!pf [member]",             "example": "!pf @User",                  "desc": "View your or another member's profile"},
    "rank":           {"usage": "!rank [member]",           "example": "!rank @User",                "desc": "View your or another member's rank card"},
    "leaderboard":    {"usage": "!leaderboard [limit]",     "example": "!leaderboard 20",            "desc": "Show the server XP leaderboard"},
    "setlevelrole":   {"usage": "!setlevelrole <level> <@role>", "example": "!setlevelrole 10 @Veteran", "desc": "Assign a role to a level milestone (Admin)"},
    "removelevelrole":{"usage": "!removelevelrole <level>", "example": "!removelevelrole 10",        "desc": "Remove a level-role assignment (Admin)"},
    "showlevelroles": {"usage": "!showlevelroles",          "example": "!showlevelroles",            "desc": "Show all configured level-role mappings"},
    "setxp":          {"usage": "!setxp <@member> <xp>",    "example": "!setxp @User 5000",          "desc": "Set a member's XP (Admin)"},
    "addxp":          {"usage": "!addxp <@member> <xp>",    "example": "!addxp @User 1000",          "desc": "Add XP to a member (Admin)"},
    "removexp":       {"usage": "!removexp <@member> <xp>", "example": "!removexp @User 500",        "desc": "Remove XP from a member (Admin)"},
    "resetuser":      {"usage": "!resetuser <@member>",     "example": "!resetuser @User",           "desc": "Reset a member's XP and level (Admin)"},
    "resetserver":    {"usage": "!resetserver",             "example": "!resetserver",               "desc": "Reset all XP/level data for the server (Admin)"},
    "setlevel":       {"usage": "!setlevel <@member> <level>", "example": "!setlevel @User 50",     "desc": "Set a member's level directly (Admin)"},
    "restart":        {"usage": "!restart",                 "example": "!restart",                   "desc": "Restart the bot (Admin)"},
    "shutdown":       {"usage": "!shutdown",                "example": "!shutdown",                  "desc": "Shut down the bot (Admin)"},
    "join":           {"usage": "!join",                    "example": "!join",                      "desc": "Make the bot join your voice channel"},
    "chat":           {"usage": "!chat <message>",          "example": "!chat Hello everyone!",      "desc": "Send a message as the bot"},
    "dm":             {"usage": "!dm <@member> <message>",  "example": "!dm @User Hello!",           "desc": "Send a DM to a user as the bot (Admin)"},
    "purgemsg":       {"usage": "!purgemsg <amount>",       "example": "!purgemsg 50",               "desc": "Delete recent messages in channel (Admin, max 1000)"},
    "voicestats":     {"usage": "!voicestats",              "example": "!voicestats",                "desc": "Show current voice channel stats"},
    "debugvoice":     {"usage": "!debugvoice",              "example": "!debugvoice",                "desc": "Show voice tracking debug info"},
    "botstatus":      {"usage": "!botstatus",               "example": "!botstatus",                 "desc": "Show bot status and uptime"},
    "whereami":       {"usage": "!whereami",                "example": "!whereami",                  "desc": "Show current channel/server info"},
    "topchatters":    {"usage": "!topchatters [limit]",     "example": "!topchatters 15",            "desc": "Show top chatters by messages sent"},
    "topvoice":       {"usage": "!topvoice [limit]",        "example": "!topvoice 15",               "desc": "Show top members by voice time"},
    "serverstats":    {"usage": "!serverstats",             "example": "!serverstats",               "desc": "Show server statistics"},
    "server":         {"usage": "!server",                  "example": "!server",                    "desc": "Show server info"},
    "syncvoice":      {"usage": "!syncvoice",               "example": "!syncvoice",                 "desc": "Re-sync voice channel tracking"},
    "synclevels":     {"usage": "!synclevels",              "example": "!synclevels",                "desc": "Recalculate all levels from XP"},
    "xprates":        {"usage": "!xprates",                 "example": "!xprates",                   "desc": "Show current XP rate configuration"},
    "meme":           {"usage": "!meme [topic]",            "example": "!meme grind",                "desc": "Generate a random meme"},
    "memepic":        {"usage": "!memepic [topic]",         "example": "!memepic clan",              "desc": "Generate a meme with a photo"},
    "help":           {"usage": "!help [command]",          "example": "!help setxp",                "desc": "Show help for commands"},
}

COMMAND_LOG_CHANNEL_ID = 1480233205238857880  # Channel where non-admin command usage is logged

@bot.event
async def on_command(ctx):
    """Log non-admin prefix command usage to the command log channel."""
    try:
        # Skip if user is admin
        if ctx.author.guild_permissions.administrator:
            return
    except Exception:
        pass  # DM or missing guild — still log it

    try:
        log_channel = bot.get_channel(COMMAND_LOG_CHANNEL_ID)
        if not log_channel:
            return

        now = datetime.now()
        time_str = now.strftime("%Y-%m-%d %H:%M:%S")
        username = str(ctx.author)
        full_command = ctx.message.content[:200] if ctx.message else f"!{ctx.command}"

        embed = discord.Embed(
            color=discord.Color.from_str("#a8a8a8"),
            timestamp=now,
        )
        embed.add_field(name="Time", value=time_str, inline=True)
        embed.add_field(name="User", value=username, inline=True)
        embed.add_field(name="Command", value=f"`{full_command}`", inline=False)
        embed.set_footer(text="Command Usage Log")

        await log_channel.send(embed=embed)
    except Exception as e:
        print(f"⚠️ Failed to log command usage: {e}")

@bot.event
async def on_command_error(ctx, error):
    """Global error handler — shows a friendly usage guide for every command."""

    # Unwrap errors wrapped inside CommandInvokeError
    if isinstance(error, commands.CommandInvokeError):
        error = error.original

    # ── Check failure (e.g. guild-only guard, DM commands) ──
    if isinstance(error, commands.CheckFailure):
        # Silently ignore DM commands and permission failures
        return

    # ── Missing argument or bad argument ──
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        cmd_name = ctx.command.qualified_name if ctx.command else "unknown"
        info = COMMAND_USAGE.get(cmd_name)

        embed = discord.Embed(
            title="❌ Invalid Command Usage",
            description=str(error),
            color=discord.Color.red()
        )

        if info:
            embed.add_field(
                name="📖 How to Use",
                value=(
                    f"**`{info['usage']}`**\n"
                    f"{info['desc']}\n\n"
                    f"**Example:** `{info['example']}`"
                ),
                inline=False
            )
        else:
            # Fallback: auto-generate from signature
            sig = " ".join(f"<{p.name}>" if p.required else f"[{p.name}]"
                           for p in ctx.command.params.values()
                           if p.name not in ("self", "ctx"))
            embed.add_field(
                name="📖 How to Use",
                value=f"**`!{cmd_name} {sig}`**",
                inline=False
            )

        await ctx.send(embed=embed)
        return

    # ── Missing permissions ──
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("🔒 You don't have permission to use this command.")
        return

    # ── Command not found ──
    if isinstance(error, commands.CommandNotFound):
        return  # Silently ignore unknown commands

    # ── Cooldown ──
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.send(f"⏳ This command is on cooldown. Try again in **{error.retry_after:.1f}s**.")
        return

    # ── Everything else — log it ──
    cmd_label = ctx.command.qualified_name if ctx.command else "unknown"
    print(f"❌ Unhandled command error in '{cmd_label}': {error}")
    traceback.print_exception(type(error), error, error.__traceback__)


@bot.command(name='meme', aliases=['motd'])
@commands.cooldown(1, 15, commands.BucketType.user)
async def meme_of_the_day(ctx, *, situation: str = ""):
    """Post a random iDatePH Revival meme (optional: !meme <situation>)"""
    _, meme_text, _, meme_seed = get_random_meme(situation)

    opener = TAGALOG_MEME_OPENERS[meme_seed % len(TAGALOG_MEME_OPENERS)]
    if situation:
        safe_situation = situation.strip().replace("`", "'")
        if len(safe_situation) > 60:
            safe_situation = safe_situation[:57] + "..."
        await ctx.send(f"{opener} ({safe_situation}) {meme_text}")
        return

    await ctx.send(f"{opener} {meme_text}")


@bot.command(name='memepic', aliases=['memeimg', 'mphoto'])
@commands.cooldown(1, 15, commands.BucketType.user)
async def meme_photo(ctx, *, situation: str = ""):
    """Generate a meme photo with Tagalog humor (optional: !memepic <situation>)"""
    if not PIL_AVAILABLE:
        await ctx.send("❌ Meme photo generator needs Pillow. Install with: `pip install pillow`")
        return

    _, meme_text, _, meme_seed = get_random_meme(situation)
    opener_index = meme_seed % len(TAGALOG_MEME_OPENERS)
    opener = TAGALOG_MEME_OPENERS[opener_index]
    full_text = f"{opener} {meme_text}"

    if situation:
        safe_situation = situation.strip().replace("`", "'")
        if len(safe_situation) > 60:
            safe_situation = safe_situation[:57] + "..."
        full_text = f"{opener} ({safe_situation}) {meme_text}"

    has_photos = _has_local_meme_photos()
    image_bytes = create_meme_image(full_text, meme_seed)
    file = discord.File(fp=image_bytes, filename="idateph_meme.png")
    await ctx.send(file=file)
    if not has_photos:
        await ctx.send("Tip: add real photos to `meme_photos/` (jpg/png/webp) para exact yung style na may photo sa baba.")

# ── AI Command (Groq + Gemini fallback) ──
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
GROQ_TIMEOUT = int(os.getenv("GROQ_TIMEOUT_SECONDS", "15"))
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip()
GEMINI_TIMEOUT = int(os.getenv("GEMINI_TIMEOUT_SECONDS", "15"))
GEMINI_API_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"

_ai_cooldowns = {}  # {user_id: last_used_timestamp}
AI_COOLDOWN_SECONDS = 5

AI_SYSTEM_PROMPT = (
    "You are iDatePH Revival Bot, a friendly and helpful AI assistant in a Filipino Discord gaming community server called iDatePH Revival. "
    "Keep your responses concise, helpful, and friendly. "
    "You can answer questions, help with general knowledge, give advice, or just chat. "
    "If asked about the server, you help with server-related questions. "
    "Respond naturally and keep answers under 1500 characters when possible. "
    "You may use casual Filipino/Taglish if the user speaks in Filipino."
)


async def _try_groq(session, prompt):
    """Attempt Groq API. Returns response text or None on failure."""
    if not GROQ_API_KEY:
        return None
    try:
        import aiohttp as _aiohttp
        payload = {
            "model": GROQ_MODEL,
            "messages": [
                {"role": "system", "content": AI_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 512,
            "temperature": 0.8,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {GROQ_API_KEY}",
        }
        async with session.post(GROQ_API_URL, json=payload, headers=headers, timeout=_aiohttp.ClientTimeout(total=GROQ_TIMEOUT)) as resp:
            if resp.status != 200:
                print(f"⚠️ Groq API returned {resp.status}, falling back to Gemini")
                return None
            data = await resp.json()
            choices = data.get("choices", [])
            if choices:
                return choices[0].get("message", {}).get("content", "").strip() or None
    except Exception as e:
        print(f"⚠️ Groq request failed: {e}, falling back to Gemini")
    return None


async def _try_gemini(session, prompt):
    """Attempt Gemini API. Returns response text or None on failure."""
    if not GEMINI_API_KEY:
        return None
    try:
        import aiohttp as _aiohttp
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "systemInstruction": {"parts": [{"text": AI_SYSTEM_PROMPT}]},
            "generationConfig": {"maxOutputTokens": 512, "temperature": 0.8},
        }
        url = f"{GEMINI_API_URL}?key={GEMINI_API_KEY}"
        async with session.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=_aiohttp.ClientTimeout(total=GEMINI_TIMEOUT)) as resp:
            if resp.status != 200:
                print(f"⚠️ Gemini API returned {resp.status}")
                return None
            data = await resp.json()
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                return "".join(p.get("text", "") for p in parts).strip() or None
    except Exception as e:
        print(f"⚠️ Gemini request failed: {e}")
    return None


@bot.command(name='ai', aliases=['ask'])
async def ai_command(ctx, *, prompt: str = None):
    """Ask the AI a question and get a response."""
    if not ctx.guild:
        await ctx.send("❌ This command can only be used in a server.")
        return

    if not GROQ_API_KEY and not GEMINI_API_KEY:
        await ctx.send("❌ AI feature is not configured. Ask an admin to set an API key.")
        return

    if not prompt:
        await ctx.send("Usage: `!ai <your question or message>`\nExample: `!ai What is the meaning of life?`")
        return

    # Rate limiting
    user_id = ctx.author.id
    now = datetime.now()
    last_used = _ai_cooldowns.get(user_id)
    if last_used and (now - last_used).total_seconds() < AI_COOLDOWN_SECONDS:
        remaining = AI_COOLDOWN_SECONDS - int((now - last_used).total_seconds())
        await ctx.send(f"⏳ Please wait **{remaining}s** before using `!ai` again.")
        return
    _ai_cooldowns[user_id] = now

    # Show typing indicator while waiting for response
    async with ctx.typing():
        try:
            import aiohttp as _aiohttp
            response_text = None

            async with _aiohttp.ClientSession() as session:
                # Try Groq first (faster), fallback to Gemini
                response_text = await _try_groq(session, prompt)
                if not response_text:
                    response_text = await _try_gemini(session, prompt)

            if not response_text:
                await ctx.send("❌ AI could not generate a response right now. Please try again later.")
                return

            # Cap response length for Discord (2000 char limit)
            if len(response_text) > 1900:
                response_text = response_text[:1900] + "..."

            # Send as an embed for a cleaner look
            embed = discord.Embed(
                description=response_text,
                color=discord.Color.from_str("#4285f4"),
            )
            embed.set_author(
                name="iDatePH AI",
                icon_url=bot.user.display_avatar.url if bot.user else None,
            )
            embed.set_footer(text=f"Asked by {ctx.author.display_name}")
            await ctx.send(embed=embed)

        except asyncio.TimeoutError:
            await ctx.send("❌ AI request timed out. Please try again.")
        except Exception as e:
            print(f"❌ AI command error: {e}")
            traceback.print_exc()
            await ctx.send("❌ Something went wrong with the AI. Please try again later.")


# Run the bot
if __name__ == "__main__":
    TOKEN = os.getenv("DISCORD_BOT_TOKEN", "").strip()

    if not TOKEN:
        print("ERROR: Please set DISCORD_BOT_TOKEN environment variable")
        print("You can set it in a .env file or export it in your terminal")
    else:
        for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
            if sig is None:
                continue
            try:
                signal.signal(sig, handle_termination_signal)
            except Exception as e:
                print(f"⚠️ Could not register signal {sig}: {e}")

        try:
            bot.run(TOKEN)
        except KeyboardInterrupt:
            print("⌨️ KeyboardInterrupt received. Exiting...")
        finally:
            persist_runtime_state()

        if RESTART_REQUESTED:
            print("♻️ Restarting process...")
            os.execv(sys.executable, [sys.executable] + sys.argv)
