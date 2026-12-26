import nextcord
from nextcord.ext import commands, tasks
import os
import json
import re
import requests
import asyncio
import hmac
import random
import sys
import threading
import traceback
import unicodedata
import time
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, redirect, render_template_string, request, Response, session, url_for
import functools
sys.stdout.reconfigure(encoding='utf-8')
from dotenv import load_dotenv

# Load environment variables
load_dotenv()   # Replit Secrets take precedence; .env is a local fallback only
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

# ── Invite link ────────────────────────────────────────────────
CLIENT_ID = "1312104099252011150"
# Keep the install URL aligned with implemented features. Discord role
# hierarchy and channel overrides still control what SideBot can actually do.
PERMISSIONS = nextcord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    attach_files=True,
    add_reactions=True,
    read_message_history=True,
    manage_messages=True,
    manage_roles=True,
    manage_channels=True,
    kick_members=True,
    ban_members=True,
    connect=True,
    speak=True,
    create_public_threads=True,
    send_messages_in_threads=True,
    manage_events=True,
).value
INVITE_URL  = (
    f"https://discord.com/oauth2/authorize"
    f"?client_id={CLIENT_ID}&permissions={PERMISSIONS}&scope=bot%20applications.commands"
)

intents = nextcord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True

TEXT_PREFIXES = ("!", "509 ", "side bot ", "sidebot ", "bobot ", "bot ")


def sidebot_command_prefix(bot_instance, message):
    """Recognize SideBot text prefixes regardless of capitalization."""
    content = message.content
    # Return the exact spelling typed so nextcord's prefix check still matches.
    matched = [content[:len(prefix)] for prefix in TEXT_PREFIXES
               if content[:len(prefix)].casefold() == prefix]
    return commands.when_mentioned(bot_instance, message) + matched + list(TEXT_PREFIXES)


bot = commands.Bot(
    command_prefix=sidebot_command_prefix,
    case_insensitive=True,
    intents=intents,
    help_command=None,
    # AI replies and member-written text must never be able to ping everyone.
    allowed_mentions=nextcord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=True),
)

# ── Server scope and channel lookup ────────────────────────────
HOME_GUILD_ID = os.getenv("HOME_GUILD_ID", "").strip()


def is_home_guild(guild):
    """True only for The 509.

    The welcome guide, #welcome wipe, channel topics and shared resource links
    belong to The 509. Other servers that invite SideBot must not be edited.
    """
    if guild is None:
        return False
    if HOME_GUILD_ID:
        return str(guild.id) == HOME_GUILD_ID
    return re.search(r"(?<!\d)509(?!\d)", guild.name or "") is not None


def channel_key(name):
    """Compare channel names ignoring emoji, separators and fancy fonts."""
    plain = unicodedata.normalize("NFKD", name or "").casefold()
    return re.sub(r"[^a-z0-9]+", "", plain)


def find_text_channel(guild, *names):
    """Find a text channel by exact name first, then ignoring decoration."""
    if guild is None:
        return None
    for name in names:
        exact = nextcord.utils.get(guild.text_channels, name=name)
        if exact:
            return exact
    for name in names:
        wanted = channel_key(name)
        for channel in guild.text_channels:
            if channel_key(channel.name) == wanted:
                return channel
    return None


# nextcord 3.2 raises TypeError for every BucketType cooldown, so use plain functions.
def per_user(message):
    return message.author.id


def per_guild(message):
    return message.guild.id if message.guild else message.author.id


def resilient(func):
    """Keep a background loop alive: nextcord stops a loop forever on an unhandled error."""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            print(f"[loop] {func.__name__} failed, will retry next cycle:\n{traceback.format_exc()}")
    return wrapper

bot.tiktok_usernames = set()
bot.twitch_usernames = set()

# Onboarding conversation state  {user_id: {"step": str, "data": dict, "guild_id": int}}
ONBOARDING_STATE_FILE = os.path.join(os.path.dirname(__file__), "onboarding_state.json")

def load_onboarding_state():
    try:
        with open(ONBOARDING_STATE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        return {int(k): v for k, v in raw.items()
                if str(k).isdigit() and isinstance(v, dict)
                and v.get("step") in ("nickname", "name", "reason")
                and isinstance(v.get("guild_id"), int)
                and isinstance(v.get("data"), dict)}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}

onboarding_state = load_onboarding_state()

def save_onboarding_state():
    temp = ONBOARDING_STATE_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(onboarding_state, f, ensure_ascii=False)
    os.replace(temp, ONBOARDING_STATE_FILE)


# AI chat history, one entry per DM or per member per channel, so conversations never mix.
ai_conversations = {}
AI_MAX_HISTORY = 6  # keep last 6 messages (3 back-and-forth exchanges)

ANNOUNCED_FILE = os.path.join(os.path.dirname(__file__), "announced_live.json")
MEMBER_PROFILES_FILE = os.path.join(os.path.dirname(__file__), "member_profiles.json")
MAX_MEMBER_PROFILES = 20

# ── Casual responses ───────────────────────────────────────────
def _load_casual_responses():
    path = os.path.join(os.path.dirname(__file__), "casual_responses.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Warning: could not load casual_responses.json: {e}")
        return {}

casual_responses = _load_casual_responses()

def normalize_text(text: str) -> str:
    """Lowercase, strip accents, remove punctuation, collapse whitespace."""
    text = text.lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text

def casual_match(text: str):
    """Return a random reply when the message *is* a casual phrase, else None.

    Matching a trigger anywhere in the sentence hijacked real questions: every
    Creole sentence containing "w" and every message containing "help" got a
    canned reply instead of reaching the AI. Long phrases may appear anywhere;
    medium ones allow two extra words; short ones must be the whole message.
    """
    norm = normalize_text(text)
    if not norm:
        return None
    total = len(norm.split())
    for trigger in sorted(casual_responses, key=len, reverse=True):
        wanted = normalize_text(trigger)
        words = len(wanted.split())
        if norm == wanted:
            return random.choice(casual_responses[trigger])
        if words >= 4:
            allowed = True
        elif words >= 2:
            allowed = total <= words + 2 and "{COMMAND_LIST}" not in casual_responses[trigger][0]
        else:
            allowed = False
        if allowed and re.search(rf"(?<!\w){re.escape(wanted)}(?!\w)", norm):
            return random.choice(casual_responses[trigger])
    return None


# Greetings SideBot answers without being mentioned.
UNPROMPTED_CASUAL = {"sak pase", "sakpase", "sa k pase", "gg", "ggs"}
UNPROMPTED_COOLDOWN_SECONDS = 10
_unprompted_last = {}

SERVER_INVITE_REPLY = (
    "🔒 I don't post my invite link in public channels.\n"
    "DM me `invite` and I'll send it to you."
)


def invite_text():
    return (
        "👋 **Want SideBot in your own server?**\n"
        f"Open this link, pick your server and authorize:\n{INVITE_URL}\n"
        "You need **Manage Server** permission there."
    )


def is_invite_response(raw: str) -> bool:
    return "{INVITE_URL}" in raw


# (section title, ((usage, description), ...)). tests/ checks every command is listed.
HELP_SECTIONS = (
    ("🏆 XP & Badges", (
        ("rank [@member]", "Rank card"),
        ("leaderboard", "Top 10 by XP"),
        ("ranks", "XP needed for each rank"),
        ("badges [@member]", "Unlocked and special badges"),
        ("equipbadge NUMBER", "Choose your badge"),
    )),
    ("🔴 Live & Socials", (
        ("whoslive", "Who is streaming right now"),
        ("what @member socials", "Someone's saved links"),
        ("unlink PLATFORM", "Remove your saved link (or `all`)"),
    )),
    ("🌐 Resources", (
        ("links", "All resource categories"),
        ("anime | movies | football | manga | music | clips | games", "Open one category"),
    )),
    ("🤖 Everyday", (
        ("create poll A | B | C", "Start a poll"),
        ("what time is it", "Time, date, or `what calculator 2+2`"),
        ("kiye la", "Who is online in this channel"),
        ("use [1-6]", "Step-by-step manual"),
        ("ping", "Is SideBot awake?"),
        ("silent on/off", "Auto-delete my replies to you"),
        ("invite", "Add SideBot to your server (DM me)"),
        ("join [channel] / leave", "Voice channel"),
        ("509vault", "One-time code for the Vault"),
        ("dayone", "Day-one channel access"),
    )),
    ("🛠️ Moderators", (
        ("clean 10", "Delete recent messages"),
        ("kick | ban | unban", "Moderation"),
        ("create", "Channel, thread, role, poll, event"),
        ("create_role | delete_role | assign_role | create_access_role", "Roles"),
        ("create_poll CHANNEL ROLE QUESTION", "Yes/no poll that can grant a role"),
        ("assign_poll_role", "Give that role to the ✅ voters"),
        ("send MESSAGE on CHANNEL", "Post as SideBot"),
        ("custom", "Custom commands"),
        ("badge | rankicons | setupranks", "Rank and badge setup"),
        ("roleperms", "Role permissions (admin)"),
        ("vault | links set", "Vault and resource setup"),
    )),
)


def build_help_embed(dm: bool = False):
    embed = nextcord.Embed(
        title="SideBot commands",
        description=(
            "Start with `509`, `bot`, `sidebot` or `!`. Example: `509 rank`\n"
            "Mention me or DM me to chat with AI. I answer in the language you write in."
        ),
        colour=0x46D477,
    )
    for title, rows in HELP_SECTIONS:
        embed.add_field(
            name=title,
            value="\n".join(f"`{usage}` {text}" for usage, text in rows),
            inline=False,
        )
    if dm:
        embed.add_field(name="💡 Add SideBot to your server", value=f"[Invite link]({INVITE_URL})", inline=False)
    return embed


async def send_casual(message, raw):
    """Send a casual reply, expanding the help and invite placeholders."""
    if "{COMMAND_LIST}" in raw:
        await message.channel.send(embed=build_help_embed(dm=message.guild is None))
    elif is_invite_response(raw):
        await message.channel.send(SERVER_INVITE_REPLY if message.guild else invite_text())
    elif message.guild:
        await message.reply(raw)
    else:
        await message.channel.send(raw)


# ── Command-detection helpers ──────────────────────────────────
def strip_text_prefix(text):
    """Return text after a SideBot prefix, or None when there is no prefix."""
    stripped = text.strip()
    for prefix in TEXT_PREFIXES:
        if stripped[:len(prefix)].casefold() == prefix:
            return stripped[len(prefix):].strip()
    return None


def is_command_text(text: str) -> bool:
    """True when text is a prefixed SideBot command (registered or inline)."""
    rest = strip_text_prefix(text)
    if not rest:
        return False
    return bot.get_command(rest.split()[0]) is not None or rest.casefold().startswith("kiye la")


# These can carry passwords, so they never fall through to the AI provider.
SECRET_COMMANDS = {"vault", "dayone"}
# Commands that make sense in a DM. Everything else needs a server.
DM_COMMANDS = {"vault", "dayone", "invite", "list", "use", "ping", "what", "links",
               "anime", "movies", "football", "manga", "music", "clips", "games"}


def is_real_command(ctx):
    """Tell a command from a sentence that merely starts with a command word.

    "bot top 5 players ever" is a question for the AI, not `leaderboard`.
    """
    if not ctx.valid:
        return False
    command = ctx.command
    if command.name in SECRET_COMMANDS:
        return True
    view = ctx.view
    extra = view.buffer[view.index:].strip()
    if not extra:
        return True
    if isinstance(command, commands.Group):
        return command.get_command(extra.split()[0]) is not None
    return bool(command.clean_params)


# ── Tool functions for Groq tool-calling ──────────────────────
def get_current_datetime() -> str:
    """Return current date/time in Haiti/Eastern timezone."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Port-au-Prince")
    except Exception:
        from datetime import timezone, timedelta
        tz = timezone(timedelta(hours=-5))
    now = datetime.now(tz)
    return now.strftime("%A, %B %d, %Y at %I:%M %p (Haiti/Eastern time)")

_WMO_CONDITIONS = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "foggy", 48: "icy fog",
    51: "light drizzle", 53: "moderate drizzle", 55: "heavy drizzle",
    61: "light rain", 63: "moderate rain", 65: "heavy rain",
    71: "light snow", 73: "moderate snow", 75: "heavy snow",
    80: "rain showers", 81: "heavy rain showers", 82: "violent rain showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with heavy hail",
}

def get_weather(location: str) -> str:
    """Geocode via Open-Meteo and fetch current weather (no API key needed)."""
    if not (location or "").strip():
        return "No location given. Ask the user which city they mean."
    try:
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": location, "count": 1, "language": "en", "format": "json"},
            timeout=6,
        ).json()
        results = geo.get("results", [])
        if not results:
            return f"Location not found: {location}"
        r = results[0]
        lat, lon = r["latitude"], r["longitude"]
        city = r.get("name", location)
        country = r.get("country", "")
        wx = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat, "longitude": lon,
                "current_weather": "true",
                "temperature_unit": "celsius",
                "windspeed_unit": "kmh",
            },
            timeout=6,
        ).json()
        cw = wx.get("current_weather", {})
        temp_c = cw.get("temperature")
        temp_f = round(temp_c * 9 / 5 + 32, 1) if temp_c is not None else "?"
        condition = _WMO_CONDITIONS.get(cw.get("weathercode", -1), "unknown conditions")
        return f"{city}, {country}: {temp_c}°C ({temp_f}°F), {condition}"
    except Exception as e:
        print(f"[weather] lookup failed: {type(e).__name__}")
        return "Weather lookup failed."
# ──────────────────────────────────────────────────────────────

# ── Web dashboard ──────────────────────────────────────────────
web_app = Flask(__name__)
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
web_app.secret_key = os.getenv("SESSION_SECRET") or DASHBOARD_PASSWORD
web_app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Leave the session non-permanent so it lasts for the browser tab/session,
    # not indefinitely on a shared computer.
    SESSION_PERMANENT=False,
)

def require_auth(f):
    """Protect a dashboard route with the signed browser session."""
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not DASHBOARD_PASSWORD:
            return Response("Dashboard is disabled: set DASHBOARD_PASSWORD in the host's secrets.", 503)
        if session.get("dashboard_authenticated") is not True:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required"}), 401
            return redirect(url_for("dashboard_login"))
        return f(*args, **kwargs)
    return decorated

recent_events = []          # circular buffer of last 60 events
last_check_time = None      # ISO string of last live-check run
bot_start_time = None       # set in on_ready

def add_event(msg: str):
    recent_events.append({"time": datetime.now().strftime("%H:%M:%S"), "msg": msg})
    if len(recent_events) > 60:
        recent_events.pop(0)

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SideBot Monitor</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:#0f1117;color:#e3e5e8;font-family:'Segoe UI',system-ui,sans-serif;min-height:100vh}
  header{background:#1e2130;border-bottom:1px solid #2e3147;padding:18px 28px;display:flex;align-items:center;gap:14px}
  header img{width:42px;height:42px;border-radius:50%;object-fit:cover}
  header h1{font-size:1.25rem;font-weight:700;letter-spacing:.3px}
  header .badge{background:#23a55a;color:#fff;font-size:.7rem;font-weight:700;padding:2px 8px;border-radius:99px;margin-left:8px;text-transform:uppercase}
  header .uptime{margin-left:auto;font-size:.8rem;color:#8b8fa8}
  main{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px;padding:24px 28px}
  .card{background:#1e2130;border:1px solid #2e3147;border-radius:12px;padding:20px}
  .card h2{font-size:.8rem;font-weight:700;text-transform:uppercase;letter-spacing:.8px;color:#8b8fa8;margin-bottom:14px}
  .stat{font-size:2rem;font-weight:700;color:#fff}
  .stat-sub{font-size:.82rem;color:#8b8fa8;margin-top:2px}
  .pill{display:inline-flex;align-items:center;gap:6px;background:#2e3147;border-radius:99px;padding:5px 12px;font-size:.82rem;margin:3px}
  .pill.live{background:#3d1515;border:1px solid #d83c3e;color:#ff6b6b}
  .pill .dot{width:8px;height:8px;border-radius:50%;background:#23a55a;flex-shrink:0}
  .pill.live .dot{background:#d83c3e;animation:pulse 1.2s ease-in-out infinite}
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
  .pill .platform{font-size:.7rem;color:#8b8fa8;margin-left:2px}
  .empty{color:#8b8fa8;font-size:.85rem;font-style:italic}
  .event-log{max-height:320px;overflow-y:auto;display:flex;flex-direction:column;gap:6px}
  .event{font-size:.8rem;display:flex;gap:10px;padding:6px 0;border-bottom:1px solid #2e3147}
  .event:last-child{border-bottom:none}
  .event .ts{color:#5865f2;flex-shrink:0;font-family:monospace}
  .event .text{color:#c4c9d4;word-break:break-word}
  .members-list{display:flex;flex-direction:column;gap:10px}
  .member-row{display:grid;grid-template-columns:1.2fr .8fr 1fr 1fr 1fr;gap:12px;
              padding:12px 0;border-bottom:1px solid #2e3147}
  .member-row:last-child{border-bottom:none}
  .member-field{min-width:0}
  .member-label{color:#8b8fa8;font-size:.68rem;text-transform:uppercase;letter-spacing:.5px;
                margin-bottom:4px}
  .member-value{color:#e3e5e8;font-size:.84rem;overflow-wrap:anywhere}
  footer{text-align:center;padding:16px;color:#4a4f6a;font-size:.75rem}
  footer span{color:#5865f2}
  .refresh-bar{height:3px;background:#5865f2;animation:shrink 30s linear forwards}
  @keyframes shrink{from{width:100%}to{width:0%}}
  @media (max-width:700px){
    .member-row{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
    .member-field:last-child{grid-column:1/-1}
  }
</style>
</head>
<body>
<div class="refresh-bar" id="bar"></div>
<header>
  <img src="https://cdn.discordapp.com/embed/avatars/0.png" id="avatar" alt="SideBot">
  <div>
    <h1>SideBot <span class="badge" id="status-badge">Online</span></h1>
    <div id="bot-name" style="font-size:.8rem;color:#8b8fa8">Loading...</div>
  </div>
  <div class="uptime" id="uptime-txt">–</div>
</header>
<main id="main-grid">
  <div class="card">
    <h2>📊 Overview</h2>
    <div class="stat" id="guild-count">–</div>
    <div class="stat-sub">servers connected</div>
    <div style="margin-top:16px;display:flex;gap:24px">
      <div><div class="stat" id="twitch-count" style="font-size:1.4rem">–</div><div class="stat-sub">Twitch tracked</div></div>
      <div><div class="stat" id="tiktok-count" style="font-size:1.4rem">–</div><div class="stat-sub">TikTok tracked</div></div>
    </div>
    <div style="margin-top:12px;font-size:.75rem;color:#8b8fa8">Last check: <span id="last-check">–</span></div>
  </div>

  <div class="card">
    <h2>🔴 Currently Live</h2>
    <div id="live-list"><div class="empty">No one is live right now</div></div>
  </div>

  <div class="card">
    <h2>🎮 Tracked Accounts</h2>
    <div id="tracked-list"><div class="empty">No accounts tracked</div></div>
  </div>

  <div class="card" style="grid-column:1/-1">
    <h2>👥 Recent Members</h2>
    <div class="members-list" id="members-list"><div class="empty">No completed onboardings yet</div></div>
  </div>

  <div class="card" style="grid-column:1/-1">
    <h2>📋 Recent Events</h2>
    <div class="event-log" id="event-log"><div class="empty">No events yet</div></div>
  </div>
</main>
<footer>SideBot Monitor &nbsp;·&nbsp; Auto-refreshes every <span>30s</span></footer>
<script>
const escapeHtml = value => String(value ?? '—').replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
}[char]));
async function load() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();

    document.getElementById('bot-name').textContent = d.bot_name || 'SideBot';
    document.getElementById('guild-count').textContent = d.guild_count ?? '–';
    document.getElementById('twitch-count').textContent = d.tracked_twitch.length;
    document.getElementById('tiktok-count').textContent = d.tracked_tiktok.length;
    document.getElementById('last-check').textContent = d.last_check || 'Never';

    // Live
    const liveEl = document.getElementById('live-list');
    if (d.currently_live.length) {
      liveEl.innerHTML = d.currently_live.map(u =>
        `<span class="pill live"><span class="dot"></span>${escapeHtml(u)}</span>`
      ).join('');
    } else {
      liveEl.innerHTML = '<div class="empty">No one is live right now</div>';
    }

    // Tracked
    const trackedEl = document.getElementById('tracked-list');
    const all = [
      ...d.tracked_twitch.map(u => ({u, p: 'Twitch'})),
      ...d.tracked_tiktok.map(u => ({u, p: 'TikTok'}))
    ];
    if (all.length) {
      trackedEl.innerHTML = all.map(({u,p}) =>
        `<span class="pill"><span class="dot"></span>${escapeHtml(u)} <span class="platform">${p}</span></span>`
      ).join('');
    } else {
      trackedEl.innerHTML = '<div class="empty">No accounts tracked</div>';
    }

    // Recently completed member onboarding profiles
    const membersEl = document.getElementById('members-list');
    if (d.recent_members.length) {
      const formatJoinTime = value => {
        const date = new Date(value);
        return Number.isNaN(date.getTime())
          ? escapeHtml(value || 'Unknown')
          : escapeHtml(date.toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'}));
      };
      const field = (label, value) =>
        `<div class="member-field"><div class="member-label">${label}</div>` +
        `<div class="member-value">${escapeHtml(value || '—')}</div></div>`;
      membersEl.innerHTML = d.recent_members.map(member =>
        `<div class="member-row">` +
        field('Discord username', member.discord_username) +
        field('Join reason', member.reason) +
        field('Game username', member.game_username) +
        field('Console username', member.console_username) +
        field('Joined', formatJoinTime(member.join_time)) +
        `</div>`
      ).join('');
    } else {
      membersEl.innerHTML = '<div class="empty">No completed onboardings yet</div>';
    }

    // Events
    const evEl = document.getElementById('event-log');
    if (d.recent_events.length) {
      evEl.innerHTML = [...d.recent_events].reverse().map(e =>
        `<div class="event"><span class="ts">${e.time}</span><span class="text">${escapeHtml(e.msg)}</span></div>`
      ).join('');
    } else {
      evEl.innerHTML = '<div class="empty">No events yet</div>';
    }

    if (d.started_at) {
      const start = new Date(d.started_at);
      const diff = Math.floor((Date.now() - start) / 1000);
      const h = Math.floor(diff/3600), m = Math.floor((diff%3600)/60), s = diff%60;
      document.getElementById('uptime-txt').textContent =
        `Uptime ${h}h ${m}m ${s}s`;
    }
  } catch(e) { console.error(e); }
}
load();
// Reset progress bar and reload every 30 s
setInterval(() => {
  const bar = document.getElementById('bar');
  bar.style.animation = 'none';
  bar.offsetHeight; // reflow
  bar.style.animation = '';
  load();
}, 30000);
</script>
</body>
</html>
"""

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in · SideBot Monitor</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:#0f1117;color:#e3e5e8;font-family:'Segoe UI',system-ui,sans-serif;
       min-height:100vh;display:grid;place-items:center;padding:24px}
  .card{width:min(100%,380px);background:#1e2130;border:1px solid #2e3147;
        border-radius:12px;padding:28px;box-shadow:0 16px 40px rgba(0,0,0,.25)}
  h1{font-size:1.35rem;margin-bottom:8px}
  p{color:#8b8fa8;font-size:.9rem;margin-bottom:22px}
  label{display:block;color:#c4c9d4;font-size:.82rem;font-weight:600;margin-bottom:8px}
  input{width:100%;background:#0f1117;color:#e3e5e8;border:1px solid #3a3f59;
        border-radius:7px;padding:11px 12px;font-size:1rem}
  input:focus{outline:2px solid #5865f2;border-color:transparent}
  button{width:100%;margin-top:16px;background:#5865f2;color:#fff;border:0;border-radius:7px;
         padding:11px 14px;font-size:.95rem;font-weight:700;cursor:pointer}
  button:hover{background:#4752c4}
  .error{background:#3d1515;border:1px solid #d83c3e;color:#ff8c8c;border-radius:7px;
         padding:10px 12px;font-size:.82rem;margin-bottom:16px}
</style>
</head>
<body>
  <main class="card">
    <h1>SideBot Monitor</h1>
    <p>Sign in to view the private bot dashboard.</p>
    {% if error %}<div class="error">{{ error }}</div>{% endif %}
    <form method="post">
      <label for="password">Admin password</label>
      <input id="password" name="password" type="password" autocomplete="current-password"
             required autofocus>
      <button type="submit">Sign in</button>
    </form>
  </main>
</body>
</html>
"""

@web_app.route("/login", methods=["GET", "POST"])
def dashboard_login():
    if not DASHBOARD_PASSWORD:
        return Response("Dashboard is disabled: set DASHBOARD_PASSWORD in the host's secrets.", 503)
    error = None
    if request.method == "POST":
        submitted_password = request.form.get("password", "")
        if hmac.compare_digest(submitted_password.encode(), DASHBOARD_PASSWORD.encode()):
            session["dashboard_authenticated"] = True
            return redirect(url_for("dashboard"))
        time.sleep(1)  # slow down password guessing
        error = "Incorrect password."
    return render_template_string(LOGIN_HTML, error=error)

@web_app.route("/")
@require_auth
def dashboard():
    return render_template_string(DASHBOARD_HTML)

@web_app.route("/health")
def health():
    """Public lightweight endpoint for uptime monitors."""
    return jsonify({"status": "ok"}), 200

@web_app.route("/api/status")
@require_auth
def api_status():
    return jsonify({
        "bot_name":       bot.user.name if bot.user else "SideBot",
        "bot_online":     not bot.is_closed(),
        "guild_count":    len(bot.guilds),
        "tracked_twitch": sorted(bot.twitch_usernames),
        "tracked_tiktok": sorted(bot.tiktok_usernames),
        "currently_live": sorted(announced_live_sessions),
        "last_check":     last_check_time,
        "started_at":     bot_start_time,
        "recent_members": list(reversed(member_profiles[-MAX_MEMBER_PROFILES:])),
        "recent_events":  recent_events,
    })

def run_web_server():
    port = int(os.getenv("PORT", "5000"))
    web_app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
# ──────────────────────────────────────────────────────────────

# ── Sports scores via ESPN public API ─────────────────────────
ESPN_LEAGUES = (
    ("Premier League", "soccer/eng.1"), ("La Liga", "soccer/esp.1"),
    ("Champions League", "soccer/uefa.champions"), ("Serie A", "soccer/ita.1"),
    ("Bundesliga", "soccer/ger.1"), ("Ligue 1", "soccer/fra.1"), ("MLS", "soccer/usa.1"),
    ("NBA", "basketball/nba"), ("NFL", "football/nfl"), ("MLB", "baseball/mlb"), ("NHL", "hockey/nhl"),
)
TEAM_ALIASES = {
    "barca": "barcelona", "psg": "paris saint-germain", "man u": "manchester united",
    "man utd": "manchester united", "man united": "manchester united",
    "man city": "manchester city", "spurs": "tottenham", "juve": "juventus",
    "atletico": "atletico madrid",
}
SPORTS_FILLER = {"fc", "cf", "the", "score", "scores", "schedule", "match", "game", "games",
                 "today", "tonight", "tomorrow", "next", "last", "live", "result", "results"}


def sports_sides(query):
    """Split "Madrid vs Barca" into word lists that must each match one event."""
    sides = []
    for side in re.split(r"\s+(?:vs?|versus|against|-)\.?\s+", (query or "").strip(), flags=re.I):
        plain = normalize_text(side)
        plain = " ".join(w for w in plain.split() if w not in SPORTS_FILLER)
        plain = normalize_text(TEAM_ALIASES.get(plain, plain).replace("-", " "))
        if plain:
            sides.append(plain.split())
    return sides


def match_sports_events(league, events, sides, now=None):
    """Return (sort key, text) for the events that match every requested side."""
    from zoneinfo import ZoneInfo
    now = now or datetime.now(timezone.utc)
    rows = []
    for event in events:
        competition = (event.get("competitions") or [{}])[0]
        teams = competition.get("competitors") or []
        if len(teams) < 2:
            continue
        names = [t.get("team", {}).get("displayName", "?") for t in teams[:2]]
        haystack = set(normalize_text(" ".join(names).replace("-", " ")).split())
        if not all(all(word in haystack for word in side) for side in sides):
            continue
        kind = event.get("status", {}).get("type", {})
        state = kind.get("state", "")
        try:
            start = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        when = start.astimezone(ZoneInfo("America/New_York")).strftime("%a %b %d, %I:%M %p ET")
        if state == "pre":
            text = f"[{league}] {names[0]} vs {names[1]}, scheduled {when}"
        else:
            text = (f"[{league}] {names[0]} {teams[0].get('score', '?')}-{teams[1].get('score', '?')} "
                    f"{names[1]} ({kind.get('description', state)}, {when})")
        order = {"in": 0, "pre": 1}.get(state, 2)
        rows.append(((order, abs((start - now).total_seconds())), text))
    return rows


def get_sports_scores(team_or_match: str) -> str:
    """Live, recent (3 days) and upcoming (7 days) games from ESPN's public scoreboard."""
    from concurrent.futures import ThreadPoolExecutor
    sides = sports_sides(team_or_match)
    if not sides:
        return "No team given. Ask the user which team they mean."
    today = datetime.now(timezone.utc)
    dates = f"{today - timedelta(days=3):%Y%m%d}-{today + timedelta(days=7):%Y%m%d}"

    def fetch(entry):
        league, path = entry
        try:
            response = requests.get(
                f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard",
                params={"dates": dates, "limit": 300}, timeout=8,
            )
            response.raise_for_status()
            return match_sports_events(league, response.json().get("events", []), sides)
        except (requests.RequestException, ValueError, AttributeError, TypeError):
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch, ESPN_LEAGUES))
    if all(result is None for result in results):
        return "The sports service is unreachable right now."
    rows = sorted((row for result in results if result for row in result), key=lambda row: row[0])
    if rows:
        return "\n".join(text for _, text in rows[:6])
    return (f"No game found for '{team_or_match}' from 3 days ago to 7 days ahead in: "
            + ", ".join(name for name, _ in ESPN_LEAGUES) + ".")
# ──────────────────────────────────────────────────────────────

def load_announced_sessions():
    """Load persisted announced-live set from disk."""
    try:
        with open(ANNOUNCED_FILE, "r") as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()

def save_announced_sessions():
    """Persist the current announced-live set to disk."""
    _atomic_json_save(ANNOUNCED_FILE, sorted(announced_live_sessions))

announced_live_sessions = load_announced_sessions()

# Completed onboarding profiles are kept locally so the dashboard retains them
# across bot restarts.  The list is intentionally bounded to the dashboard's
# recent-members view.
member_profiles_lock = threading.Lock()

def load_member_profiles():
    """Load the most recent completed onboarding profiles from disk."""
    try:
        with open(MEMBER_PROFILES_FILE, "r", encoding="utf-8") as f:
            profiles = json.load(f)
        if not isinstance(profiles, list):
            return []
        return profiles[-MAX_MEMBER_PROFILES:]
    except (FileNotFoundError, json.JSONDecodeError):
        return []

def record_member_profile(profile):
    """Append one completed onboarding profile and persist it atomically."""
    with member_profiles_lock:
        member_profiles.append(profile)
        del member_profiles[:-MAX_MEMBER_PROFILES]
        temp_file = f"{MEMBER_PROFILES_FILE}.tmp"
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(member_profiles, f, ensure_ascii=False, indent=2)
        os.replace(temp_file, MEMBER_PROFILES_FILE)

member_profiles = load_member_profiles()

# Load and save usernames
def load_usernames(filename):
    try:
        with open(filename, "r") as file:
            return {line.strip() for line in file if line.strip()}
    except FileNotFoundError:
        return set()

bot.tiktok_usernames = load_usernames(os.path.join(os.path.dirname(__file__), "tiktok_users.txt"))
bot.twitch_usernames = load_usernames(os.path.join(os.path.dirname(__file__), "twitch_users.txt"))


WELCOME_GUIDE_MARKER = "🇭🇹 **WELCOME TO THE 509!**"
WELCOME_GUIDE = """🇭🇹 **WELCOME TO THE 509!** 🎮

**Byenveni lakay ou!** Haitian gaming, football, anime, and good vibes!

**📍 CHANNEL GUIDE**
💬 #509-chat: General chat
⚽ #fc27-contents: FC27 and Clubs
🎬 #clips: Highlights
🍿 #anime-movies-forum: Recommendations
📢 #self-promote: Your content
🌐 #useful-websites: Resources
🎮 #free-games: Free games
🗳️ #polls: Voting
🏆 #leaderboard: XP ranks
🤖 #bot-commands: Bot commands
🔴 #live-notifications: Live alerts

**🏆 RANKS**
NPC → Random → Side Character → Regular → Main Character → Certified → GOAT → 👑 Himothy
Earn XP by chatting. Use bot rank and bot leaderboard.

**🤖 SIDEBOT**
bot list: Commands
bot create poll Messi | Ronaldo | X: Poll
509website: Resources
🔐 day-one: Private password-verified access.

**📜 RULES**
1. Respect everyone. No harassment or discrimination.
2. No spam, scams, or harmful links.
3. **Use the right channel for each topic.**
4. Respect privacy and moderators.
5. Follow Discord's rules.

**🚀 GET STARTED**
Say hello in #509-chat!
🇭🇹 **THE 509, PLIS KE YON SÈVÈ, SE YON KOMINOTE!** 🔵🔴
"""


async def ensure_welcome_guide(guild):
    """Keep a persistent guide in #welcome and preserve unrelated pinned messages."""
    if not is_home_guild(guild):
        return
    channel = find_text_channel(guild, "welcome")
    if not channel:
        return
    try:
        pinned = await channel.pins()
        if any(m.author.id == bot.user.id and m.content.startswith(WELCOME_GUIDE_MARKER) for m in pinned):
            return
        async for message in channel.history(limit=100):
            if message.author.id == bot.user.id and message.content.startswith(WELCOME_GUIDE_MARKER):
                if channel.permissions_for(guild.me).manage_messages:
                    try:
                        await message.pin(reason="509 welcome guide")
                    except nextcord.DiscordException:
                        pass
                return
        guide = await channel.send(WELCOME_GUIDE, allowed_mentions=nextcord.AllowedMentions.none())
        if channel.permissions_for(guild.me).manage_messages:
            try:
                await guide.pin(reason="509 welcome guide")
            except nextcord.DiscordException:
                pass
    except nextcord.DiscordException as exc:
        print(f"Welcome guide setup failed in {guild.name}: {exc}")


@tasks.loop(minutes=15)
@resilient
async def welcome_cleanup():
    """Leave pinned messages alone and remove all unpinned #welcome messages."""
    for guild in bot.guilds:
        # Never wipe another server's #welcome.
        if not is_home_guild(guild):
            continue
        channel = find_text_channel(guild, "welcome")
        if not channel:
            continue
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.read_message_history and perms.manage_messages):
            print(f"[welcome] Missing permissions to clean #{channel.name} in {guild.name}")
            continue
        try:
            removed = 0
            async for message in channel.history(limit=1000):
                if message.pinned or message.content.startswith(WELCOME_GUIDE_MARKER):
                    continue
                try:
                    await message.delete()
                    removed += 1
                except nextcord.DiscordException as exc:
                    print(f"[welcome] Could not delete message {message.id}: {exc}")
            if removed:
                print(f"[welcome] Cleared {removed} unpinned messages in {guild.name}")
        except nextcord.DiscordException as exc:
            print(f"[welcome] Cleanup failed in {guild.name}: {exc}")


@welcome_cleanup.before_loop
async def welcome_cleanup_ready():
    await bot.wait_until_ready()


FREE_GAMES_FILE = os.path.join(os.path.dirname(__file__), "free_games_seen.json")

def load_free_games_seen():
    try:
        with open(FREE_GAMES_FILE, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}

free_games_seen = load_free_games_seen()

def save_free_games_seen():
    temp = FREE_GAMES_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(free_games_seen, handle)
    os.replace(temp, FREE_GAMES_FILE)

def fetch_free_game_offers():
    """GamerPower official public API, full-game offers only."""
    response = requests.get(
        "https://www.gamerpower.com/api/giveaways",
        params={"type": "game", "sort-by": "date"},
        headers={"User-Agent": "SideBot-509/1.0 (Discord community free games alerts)"},
        timeout=20,
    )
    if response.status_code == 201:
        return []
    response.raise_for_status()
    data = response.json()
    return data if isinstance(data, list) else []

@tasks.loop(hours=2)
@resilient
async def free_games_watch():
    """Announce newly discovered full game giveaways without startup flooding."""
    try:
        offers = await asyncio.to_thread(fetch_free_game_offers)
    except (requests.RequestException, ValueError) as exc:
        print(f"[free games] API error: {exc}")
        return
    now_ids = {str(item["id"]) for item in offers if isinstance(item, dict) and "id" in item}
    for guild in bot.guilds:
        channel = find_text_channel(guild, "free-games")
        if not channel or not channel.permissions_for(guild.me).send_messages:
            continue
        key = str(guild.id)
        # At first run store current active deals, don't flood the channel.
        if key not in free_games_seen:
            free_games_seen[key] = sorted(now_ids)
            save_free_games_seen()
            continue
        recorded = set(map(str, free_games_seen.get(key, [])))
        for offer in reversed(offers):
            if not isinstance(offer, dict):
                continue
            identifier = str(offer.get("id", ""))
            if not identifier or identifier in recorded or offer.get("status", "Active").lower() != "active":
                continue
            title = str(offer.get("title", "Free game"))[:150]
            link = str(offer.get("gamerpower_url", ""))
            if not link.startswith("https://www.gamerpower.com/"):
                link = "https://www.gamerpower.com/"
            platforms = str(offer.get("platforms", "Various platforms"))[:180]
            expires = str(offer.get("end_date", "See offer page"))[:80]
            try:
                await channel.send(
                    f"🎮 **FREE GAME ALERT**\n**{nextcord.utils.escape_markdown(title)}**\n"
                    f"Platform: {nextcord.utils.escape_markdown(platforms)}\n"
                    f"Ends: {nextcord.utils.escape_markdown(expires)}\n"
                    f"Claim details: {link}\n"
                    "Source: GamerPower.com • Check offer restrictions before claiming.",
                    allowed_mentions=nextcord.AllowedMentions.none()
                )
            except nextcord.DiscordException as exc:
                print(f"[free games] failed to post in {guild.name}: {exc}")
                break
            recorded.add(identifier)
            free_games_seen[key] = sorted(recorded)[-1000:]
            save_free_games_seen()

@free_games_watch.before_loop
async def free_games_wait_ready():
    await bot.wait_until_ready()


async def remove_stale_vault_slash_commands():
    """Unregister only the retired /vault command; preserve other slash commands."""
    def remove_commands():
        token = os.getenv("DISCORD_TOKEN")
        if not token:
            return
        app_id = str(bot.user.id)
        headers = {"Authorization": f"Bot {token}"}
        endpoints = [f"https://discord.com/api/v10/applications/{app_id}/commands"]
        endpoints += [
            f"https://discord.com/api/v10/applications/{app_id}/guilds/{guild.id}/commands"
            for guild in bot.guilds
        ]
        for endpoint in endpoints:
            try:
                response = requests.get(endpoint, headers=headers, timeout=12)
                response.raise_for_status()
                commands_data = response.json()
                for item in commands_data:
                    if item.get("name") != "vault":
                        continue
                    deleted = requests.delete(
                        endpoint + "/" + str(item["id"]), headers=headers, timeout=12
                    )
                    deleted.raise_for_status()
                    print(f"[vault] Removed stale /vault command from {endpoint.split('/commands')[0]}")
            except (requests.RequestException, ValueError, KeyError) as exc:
                print(f"[vault] Slash cleanup failed: {type(exc).__name__}: {str(exc)[:160]}")
    await asyncio.to_thread(remove_commands)


@bot.event
async def on_ready():
    global bot_start_time
    bot_start_time = bot_start_time or datetime.now(timezone.utc).isoformat()
    print(f"Bot is ready! Logged in as {bot.user.name}")
    print("Mwen back anbet! 🚀")
    print("[vault] ACTIVE MODE: random six-digit single-use DM codes; 509vault issues a code")
    if not getattr(bot, "_stale_vault_checked", False):
        bot._stale_vault_checked = True
        await remove_stale_vault_slash_commands()
    if not getattr(bot, "_dashboard_started", False):
        threading.Thread(target=run_web_server, daemon=True).start()
        bot._dashboard_started = True
    add_event(f"Bot online as {bot.user.name}")
    if not check_live_status.is_running():
        check_live_status.start()
    if not dayone_expiry_check.is_running():
        dayone_expiry_check.start()
    if not welcome_cleanup.is_running():
        welcome_cleanup.start()
    if not missed_join_monitor.is_running():
        missed_join_monitor.start()
    if not rank_role_monitor.is_running():
        rank_role_monitor.start()
    if not free_games_watch.is_running():
        free_games_watch.start()
    for guild in bot.guilds:
        try:
            await ensure_rank_roles(guild)
            badge_roles = existing_rank_badge_roles(guild)
            if badge_roles:
                await sync_all_rank_badge_roles(guild, badge_roles)
            await ensure_welcome_guide(guild)
            await ensure_channel_topics(guild)
            await cleanup_stale_vault_roles(guild)
        except Exception:
            print(f"[startup] Setup failed in {guild.name}:\n{traceback.format_exc()}")

@bot.event
async def on_guild_join(guild):
    """Send a simple welcome message when the bot joins a new server."""
    await ensure_rank_roles(guild)
    await ensure_welcome_guide(guild)
    await ensure_channel_topics(guild)
    # Try #general first, then the first text channel we can send to
    target = (
        nextcord.utils.get(guild.text_channels, name="general")
        or next((c for c in guild.text_channels if c.permissions_for(guild.me).send_messages), None)
    )
    if target:
        try:
            await target.send(
                "Yo! SideBot here. 👋\n"
                "Mention me to ask anything: games, scores, weather, or just chat. Mwen pale kreyòl tou.\n"
                "Type `bot help` to see my commands."
            )
            add_event(f"🆕 Joined server: {guild.name}")
        except Exception as e:
            print(f"[on_guild_join] Could not send welcome to {guild.name}: {e}")


# Track Discord joins across scheduled GitHub Actions runner restarts.
# On first deployment, recover only joins within the last 72 hours.
JOIN_RECEIPTS_FILE = os.path.join(os.path.dirname(__file__), "welcome_join_receipts.json")
# The dictionary loader is declared later in this file, so load directly here.
try:
    with open(JOIN_RECEIPTS_FILE, encoding="utf-8") as receipt_handle:
        receipt_state = json.load(receipt_handle)
        welcome_join_receipts = receipt_state if isinstance(receipt_state, dict) else {}
except (OSError, ValueError):
    welcome_join_receipts = {}

def save_welcome_join_receipts():
    temp = JOIN_RECEIPTS_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(welcome_join_receipts, handle, ensure_ascii=False, indent=2)
    os.replace(temp, JOIN_RECEIPTS_FILE)

@tasks.loop(minutes=30)
@resilient
async def missed_join_monitor():
    """Catch member joins missed during downtime without repeating old welcomes."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=72)
    for guild in bot.guilds:
        state = welcome_join_receipts.setdefault(str(guild.id), {})
        try:
            members = list(guild.members)
            # REST fetch avoids depending entirely on the gateway member cache.
            if guild.member_count and len(members) < guild.member_count:
                members = [member async for member in guild.fetch_members(limit=None)]
            to_onboard = []
            for member in members:
                if member.bot or not member.joined_at:
                    continue
                join_stamp = member.joined_at.isoformat()
                prior = state.get(str(member.id))
                if prior == join_stamp:
                    continue
                if member.joined_at < cutoff:
                    # Record older members so they aren't processed again.
                    state[str(member.id)] = join_stamp
                    continue
                to_onboard.append(member)
            save_welcome_join_receipts()
            for member in to_onboard[:30]:
                await on_member_join(member)
        except (nextcord.DiscordException, OSError, ValueError) as exc:
            print(f"[welcome] Could not reconcile recent joins in {guild.name}: {exc}")

@missed_join_monitor.before_loop
async def missed_join_monitor_ready():
    await bot.wait_until_ready()

@bot.event
async def on_member_join(member):
    """Assign the configured welcome role and start the onboarding DM flow."""
    if member.bot:
        return
    stamp = (member.joined_at or datetime.now(timezone.utc)).isoformat()
    state = welcome_join_receipts.setdefault(str(member.guild.id), {})
    if state.get(str(member.id)) == stamp:
        return
    state[str(member.id)] = stamp
    save_welcome_join_receipts()
    # Do not grant all server roles to new members.
    welcome_role_name = os.getenv("WELCOME_ROLE_NAME", "").strip()
    if welcome_role_name:
        role = nextcord.utils.get(member.guild.roles, name=welcome_role_name)
        if role and not role.managed and not role.permissions.administrator and role < member.guild.me.top_role:
            try:
                await member.add_roles(role, reason="Configured welcome role")
                print(f"Assigned welcome role {role.name} to {member.name}")
            except nextcord.DiscordException as e:
                print(f"Could not assign welcome role: {e}")
        else:
            print(f"Skipping unavailable or unsafe welcome role: {welcome_role_name}")

    # Start onboarding via DM
    try:
        onboarding_state[member.id] = {
            "step": "nickname",
            "data": {},
            "guild_id": member.guild.id,
            "started": time.time(),
        }
        save_onboarding_state()
        await member.send(
            f"Alo **{member.display_name}**! 👋 Welcome to The 509! / Byenveni nan The 509!\n\n"
            f"**What's your nickname? / Kijan w vle nou rele w nan server a?**\n"
            f"Reply with the name you'd like us to call you. / Reponn ak non ou vle nou rele w.\n"
            f"Your answers are shared with the server. Reply `skip` to skip. / Ekri `skip` pou sote sa."
        )
    except Exception as e:
        # DMs are closed: do not treat a much later DM as an onboarding answer.
        onboarding_state.pop(member.id, None)
        save_onboarding_state()
        print(f"Could not DM a new member for onboarding: {type(e).__name__}")


ONBOARDING_MAX_AGE_SECONDS = 7 * 86400


def onboarding_active(user_id):
    """Drop abandoned onboardings so an old one can't swallow a new conversation."""
    state = onboarding_state.get(user_id)
    if not state:
        return False
    if time.time() - state.setdefault("started", time.time()) > ONBOARDING_MAX_AGE_SECONDS:
        onboarding_state.pop(user_id, None)
        save_onboarding_state()
        return False
    return True


async def handle_onboarding(message):
    """Handle step-by-step onboarding DM conversation."""
    user_id = message.author.id
    state = onboarding_state.get(user_id)
    if not state:
        return

    step = state["step"]
    data = state["data"]
    text = message.content.strip()

    if text.casefold() in ("skip", "cancel", "stop"):
        onboarding_state.pop(user_id, None)
        save_onboarding_state()
        await message.channel.send("No problem, skipped! Ask me anything. / Pa gen pwoblèm!")
        return

    if step in ("nickname", "name"):
        if not text or len(text) > 64:
            await message.channel.send(
                "Please send a nickname (1–64 characters). / Voye non ou vle nou rele w la (1–64 karaktè)."
            )
            return
        data["name"] = text
        state["step"] = "reason"
        save_onboarding_state()
        await message.channel.send(
            f"Nice to meet you, **{nextcord.utils.escape_markdown(text)}**! / "
            f"Kontan konnen w, **{nextcord.utils.escape_markdown(text)}**!\n\n"
            "**Why did you join? / Poukisa w rantre nan sèvè a?**\n"
            "1️⃣ Gaming\n"
            "2️⃣ Just chatting\n"
            "3️⃣ Gaming and just chatting\n"
            "4️⃣ Other\n\n"
            "Reply with **1**, **2**, **3**, or **4**. / Reponn ak **1**, **2**, **3**, oswa **4**."
        )
    elif step == "reason":
        reasons = {"1": "Gaming", "2": "Just chatting", "3": "Gaming and just chatting", "4": "Other"}
        chosen = reasons.get(text.casefold()) if text in reasons else next(
            (label for label in reasons.values() if label.casefold() == text.casefold()), None
        )
        if not chosen:
            await message.channel.send(
                "Please reply **1**, **2**, **3**, or **4**. / Tanpri reponn **1**, **2**, **3**, oswa **4**."
            )
            return
        data["reason"] = chosen
        await finish_onboarding(message, state)


async def finish_onboarding(message, state):
    """Send summary to the member-info channel and thank the user."""
    data = state["data"]
    user_id = message.author.id
    guild_id = state["guild_id"]

    await message.channel.send(
        "✅ Thanks, you're all set. Enjoy the server! / Mèsi, enjoy sèvè a! 🎮🔥"
    )

    guild = bot.get_guild(guild_id)
    member = guild.get_member(user_id) if guild else None
    joined_at = getattr(member, "joined_at", None)
    profile = {
        "discord_username": getattr(message.author, "name", None)
        or getattr(message.author, "display_name", "Unknown"),
        "reason": data.get("reason", "—"),
        "game_username": data.get("game_username", "—"),
        "console_username": data.get("console_username", "—"),
        "join_time": (
            joined_at.isoformat()
            if joined_at
            else datetime.now(timezone.utc).isoformat()
        ),
    }
    record_member_profile(profile)
    onboarding_state.pop(user_id, None)
    save_onboarding_state()

    # Post summary to #member-info (fallback to #general)
    if guild:
        info_channel = (
            find_text_channel(guild, "member-info")
            or find_text_channel(guild, "general")
        )
        if info_channel:
            mention = member.mention if member else f"User {user_id}"
            lines = [
                f"📋 **Nouvo manm:** {mention}",
                f"👤 Non: **{nextcord.utils.escape_markdown(data.get('name', '—'))}**",
                f"🎯 Rezon: **{data.get('reason', '—')}**",
            ]
            if "game_username" in data:
                lines.append(f"🎮 Username {data['reason']}: **{data['game_username']}**")
            if "console_username" in data:
                lines.append(f"🕹️ Console username: **{data['console_username']}**")
            try:
                await info_channel.send("\n".join(lines))
            except nextcord.DiscordException as exc:
                print(f"[onboarding] Could not post summary in {guild.name}: {exc}")


_GROQ_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_current_datetime",
            "description": "Get the current date and time in Haiti/Eastern timezone. Call this whenever the user asks about time or date.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Fetch real current weather for a location using Open-Meteo (free, no API key). ALWAYS call this for weather questions — never guess temperatures.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {"type": "string", "description": "City or location name, e.g. 'Miami' or 'Port-au-Prince'"}
                },
                "required": ["location"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_sports_scores",
            "description": "Live scores, results from the last 3 days and fixtures for the next 7 days, from ESPN. ALWAYS call this for questions about scores, results, schedules or who a team plays.",
            "parameters": {
                "type": "object",
                "properties": {
                    "team_or_match": {"type": "string", "description": "Team name or matchup, e.g. 'Real Madrid' or 'Real Madrid vs Barcelona'"}
                },
                "required": ["team_or_match"],
            },
        },
    },
]

_GROQ_SYSTEM = (
    "You are SideBot, the Discord bot of The 509, a Haitian gaming and hangout community "
    "(EA FC, COD, football, anime, TikTok, Twitch). Be concise, casual and gaming-aware. "
    "Keep replies under 1500 characters and use only Discord markdown, no tables. "
    "LANGUAGE: reply in English by default. Reply in another language only when the user's latest "
    "message is clearly written in it. Never mix languages. In Haitian Creole, be natural and casual. "
    "FACTS: for weather, scores, results, schedules or fixtures you MUST call the matching tool and "
    "only report what it returned. If it fails or finds nothing, say so plainly. "
    "Never write that you are calling a tool, and never invent scores, dates, links or live status. "
    "If something may have changed since your training, say you are not sure. "
    "ABILITIES: you cannot run commands, join servers, open links, moderate or DM people from chat. "
    "Point to the command instead: `bot rank`, `bot leaderboard`, `bot whoslive`, `bot links`, "
    "`bot create poll A | B`, `bot help`. To add you to a server, tell them to DM you the word invite."
)

GROQ_MODELS = tuple(dict.fromkeys(
    m for m in (os.getenv("GROQ_MODEL", "").strip(), "openai/gpt-oss-120b", "openai/gpt-oss-20b") if m
))
AI_MAX_TOOL_ROUNDS = 3
AI_COOLDOWN_SECONDS = 3
_ai_last_request = {}
_groq_client = None


def groq_client():
    global _groq_client
    if _groq_client is None:
        from openai import OpenAI
        _groq_client = OpenAI(
            api_key=os.getenv("GROQ_API_KEY"),
            base_url="https://api.groq.com/openai/v1",
            timeout=30, max_retries=1,
        )
    return _groq_client


def run_ai_tool(name, arguments):
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        args = {}
    if not isinstance(args, dict):
        args = {}
    if name == "get_current_datetime":
        return get_current_datetime()
    if name == "get_weather":
        return get_weather(str(args.get("location") or ""))
    if name == "get_sports_scores":
        return get_sports_scores(str(args.get("team_or_match") or ""))
    return f"Unknown tool '{name}'."


def _ai_completion(model, messages, use_tools):
    """Run one conversation turn on one model, resolving tool calls."""
    client = groq_client()
    messages = list(messages)
    for round_number in range(AI_MAX_TOOL_ROUNDS + 1):
        # gpt-oss spends part of this budget on hidden reasoning. The old limit
        # of 200 could run out before any visible text was produced.
        request = {"model": model, "messages": messages, "max_completion_tokens": 1500}
        if "gpt-oss" in model:
            request["reasoning_effort"] = "low"
        if use_tools:
            request["tools"] = _GROQ_TOOLS
            request["tool_choice"] = "auto" if round_number < AI_MAX_TOOL_ROUNDS else "none"
        reply = client.chat.completions.create(**request).choices[0].message
        if not reply.tool_calls:
            return (reply.content or "").strip()
        # Send back only the documented fields, not the SDK's extra ones.
        messages.append({
            "role": "assistant",
            "content": reply.content or "",
            "tool_calls": [
                {"id": call.id, "type": "function",
                 "function": {"name": call.function.name, "arguments": call.function.arguments or "{}"}}
                for call in reply.tool_calls
            ],
        })
        for call in reply.tool_calls:
            messages.append({
                "role": "tool", "tool_call_id": call.id,
                "content": run_ai_tool(call.function.name, call.function.arguments),
            })
    return ""


def get_ai_response(conversation: str, user_message: str) -> str:
    """Answer one message. Only successful exchanges are kept in history."""
    import openai
    history = ai_conversations.get(conversation, [])
    system = _GROQ_SYSTEM + f" Current date and time: {get_current_datetime()}."
    messages = [{"role": "system", "content": system}, *history,
                {"role": "user", "content": user_message[:4000]}]
    failure = None
    for model in GROQ_MODELS:
        for use_tools in (True, False):
            attempt = messages if use_tools else messages + [{
                "role": "system",
                "content": "Tools are unavailable for this reply. Do not state live data; say you could not look it up.",
            }]
            try:
                reply = _ai_completion(model, attempt, use_tools)
            except openai.BadRequestError as exc:
                failure = exc  # e.g. a malformed tool call: retry without tools
                print(f"[AI] {model} rejected the request (tools={use_tools}): {ai_error_label(exc)}")
                continue
            except (openai.RateLimitError, openai.NotFoundError, openai.APIConnectionError,
                    openai.InternalServerError) as exc:
                failure = exc
                print(f"[AI] {model} unavailable: {ai_error_label(exc)}")
                break
            if reply:
                ai_conversations[conversation] = [
                    *history,
                    {"role": "user", "content": user_message[:4000]},
                    {"role": "assistant", "content": reply},
                ][-AI_MAX_HISTORY:]
                return reply
            failure = RuntimeError("empty reply")
    raise failure or RuntimeError("no AI model available")


def ai_error_label(exc):
    """Describe a failure without member messages: workflow logs may be public."""
    status = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    return " ".join(str(part) for part in (type(exc).__name__, status, code) if part)


def split_message(text, limit=1900):
    """Split long text on line or word breaks to respect Discord's 2000 limit."""
    parts = []
    text = text.strip()
    while len(text) > limit:
        cut_at = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        if cut_at < limit // 2:
            cut_at = limit
        parts.append(text[:cut_at].rstrip())
        text = text[cut_at:].lstrip()
    if text:
        parts.append(text)
    return parts


async def answer_with_ai(message, prompt):
    """Reply to a member with AI. DMs and each channel keep separate history."""
    if not os.getenv("GROQ_API_KEY"):
        await message.channel.send("AI chat isn't set up right now. Try `bot help` for commands.")
        return
    now = time.monotonic()
    if now - _ai_last_request.get(message.author.id, float("-inf")) < AI_COOLDOWN_SECONDS:
        await message.channel.send("One at a time! Give me a few seconds. ⏳", delete_after=5)
        return
    _ai_last_request[message.author.id] = now
    conversation = (f"server_{message.channel.id}_{message.author.id}" if message.guild
                    else f"dm_{message.author.id}")
    try:
        async with message.channel.typing():
            reply = await asyncio.to_thread(get_ai_response, conversation, prompt)
    except Exception as exc:
        print(f"[AI] No reply: {ai_error_label(exc)}")
        add_event(f"❌ AI error: {ai_error_label(exc)}")
        await message.channel.send("I can't answer right now. Try again in a minute. 😅")
        return
    add_event(f"🤖 AI reply to {message.author.display_name}")
    quiet = nextcord.AllowedMentions(everyone=False, roles=False, users=False, replied_user=True)
    for index, part in enumerate(split_message(reply)):
        if index == 0 and message.guild:
            try:
                await message.reply(part, allowed_mentions=quiet)
                continue
            except nextcord.HTTPException:
                pass  # the original message was deleted
        await message.channel.send(part, allowed_mentions=quiet)


# Social links are keyed by guild and member ID, never just display name.
SOCIAL_LINKS_FILE = os.path.join(os.path.dirname(__file__), "social_links.json")
SOCIAL_CHANNEL_KEYS = {"selfpromote", "selfpromo", "selfpromotion"}
SOCIAL_HOSTS = {
    "youtube": {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"},
    "tiktok": {"tiktok.com", "www.tiktok.com", "m.tiktok.com"},
    "twitch": {"twitch.tv", "www.twitch.tv"},
    "instagram": {"instagram.com", "www.instagram.com"},
}
social_links_lock = threading.Lock()


def load_social_links():
    try:
        with open(SOCIAL_LINKS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


social_links = load_social_links()


def extract_social_links(content):
    """Accept only recognized public profile URLs, not arbitrary external links."""
    from urllib.parse import urlsplit
    found = {}
    for raw in re.findall(r"https?://[^\s<>]+", content, flags=re.IGNORECASE):
        url = raw.rstrip(".,!?;:)]}>")
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower()
            path = parsed.path.strip("/")
            platform = next((p for p, hosts in SOCIAL_HOSTS.items() if host in hosts), None)
            if not platform or not path:
                continue
            first = path.split("/")[0]
            if platform == "youtube":
                valid = first.startswith("@") or first.lower() in ("channel", "c", "user")
                if not valid or (first.lower() in ("channel", "c", "user") and len(path.split("/")) < 2):
                    continue
            elif platform == "tiktok":
                if not first.startswith("@"):
                    continue
            elif platform == "twitch":
                if first.lower() in ("videos", "directory", "downloads", "settings"):
                    continue
            elif platform == "instagram":
                if first.lower() in ("p", "reel", "reels", "stories", "explore", "accounts"):
                    continue
            found[platform] = url
        except ValueError:
            continue
    return found



def discover_social_profiles(content):
    """Normalize URLs or usernames in #self-promote.

    A plain handle is a *candidate*, not proof that accounts exist.
    Platform-labeled handles avoid guessing: 'twitch venloud'.
    """
    found = extract_social_links(content)
    text = content.strip()
    if found:
        return found
    handle_re = r"@?([A-Za-z0-9_.-]{2,30})"
    bare = re.fullmatch(handle_re, text)
    tagged = re.fullmatch(
        r"(youtube|yt|twitch|tiktok|instagram|insta)\s*[:=\-]?\s*" + handle_re,
        text, re.IGNORECASE,
    )
    if tagged:
        platform = {"yt":"youtube", "insta":"instagram"}.get(tagged.group(1).lower(), tagged.group(1).lower())
        handle = tagged.group(2)
        platforms = (platform,)
    elif bare:
        handle = bare.group(1)
        platforms = ("youtube", "twitch", "tiktok", "instagram")
    else:
        return {}
    if handle.lower() in NOT_HANDLES:
        return {}
    # URL construction is a candidate only. Monitoring performs its own checks.
    urls = {
        "youtube": f"https://www.youtube.com/@{handle}",
        "twitch": f"https://www.twitch.tv/{handle}",
        "tiktok": f"https://www.tiktok.com/@{handle}",
        "instagram": f"https://www.instagram.com/{handle}/",
    }
    # Skip platforms where the handle could never exist (Twitch has no dots, for example).
    return {platform: urls[platform] for platform in platforms
            if re.fullmatch(HANDLE_RULES[platform], handle)}


NOT_HANDLES = {
    "youtube", "twitch", "tiktok", "instagram", "hello", "hey", "yo", "hi", "thanks", "thank", "welcome",
    "discord", "live", "link", "nice", "cool", "ok", "okay", "yes", "no", "wow", "lol", "lmao", "gg", "ggs",
    "fire", "great", "dope", "bet", "merci", "mesi", "wi", "non", "sub", "subscribe", "follow", "done", "bot",
}
HANDLE_RULES = {
    "youtube": r"[A-Za-z0-9_.-]{3,30}",
    "twitch": r"[A-Za-z0-9_]{4,25}",
    "tiktok": r"[A-Za-z0-9_.]{2,24}",
    "instagram": r"[A-Za-z0-9_.]{1,30}",
}


def store_social_links(guild_id, user_id, links, explicit):
    """Save links and return the ones that changed.

    A posted URL replaces the old link. A guess built from a bare username only
    fills gaps, so a one-word chat message can't overwrite a real profile.
    """
    record = social_links.setdefault(str(guild_id), {}).setdefault(str(user_id), {})
    changed = {p: url for p, url in links.items()
               if record.get(p) != url and (explicit or p not in record)}
    if changed:
        record.update(changed)
        save_social_links()
    return changed


CHANNEL_TOPICS = {
    "bots": "🤖 Bot updates, testing and automation talk for The 509. Keep commands in #bot-commands.",
    "bot-commands": "⌨️ Run SideBot commands here: 509 list, 509 rank, 509 links and more. Results appear in their dedicated channels.",
    "clips": "🎬 Drop your best gameplay clips, funny moments, highlights and edits. Show the 509 what you got!",
    "free-games": "🎁 Free-to-claim PC and console game deals, claim links and limited-time giveaways. Check expiration dates!",
    "leaderboard": "🏆 The 509 XP rankings, rank cards, badges and leaderboard. Chat to earn XP and climb to Himothy.",
    "live-notifications": "🔴 YouTube, Twitch and TikTok livestream alerts from our community. Jump in and show support!",
    "polls": "🗳️ Community votes, hot takes and decisions. Pick your answer and let The 509 decide!",
    "self-promote": "📣 Share YouTube, Twitch, TikTok and Instagram! Post a profile link or just your username (e.g. venloud). SideBot replies with possible profiles, saves them and checks YouTube/Twitch/TikTok for live streams.",
    "useful-websites": "🌐 Share useful websites, tools and resources for games, anime, movies, sports and more. Use 509 links to explore.",
    "509-chat": "🇭🇹 Lakay nou! General chat for The 509: games, music, football, jokes and everyday conversation.",
    "fc27-contents": "⚽ EA SPORTS FC 27, Clubs squads, match clips, tactics, highlights and team discussions.",
    "anime-movies-forum": "🍿 Anime, movies and TV discussions. Share reviews, recommendations, watchlists and what you're watching next.",
}
async def ensure_channel_topics(guild):
    """Set channel topics when SideBot starts. Intentionally never edit #welcome."""
    me = guild.me
    if not me or not is_home_guild(guild):
        return
    for channel in guild.text_channels:
        if channel.name.casefold() == "welcome":
            continue
        topic = CHANNEL_TOPICS.get(channel.name.casefold())
        if not topic or channel.topic == topic:
            continue
        if not channel.permissions_for(me).manage_channels:
            print(f"[topics] Cannot edit #{channel.name}: Manage Channels required")
            continue
        try:
            await channel.edit(topic=topic, reason="The 509 channel descriptions")
        except nextcord.DiscordException as exc:
            print(f"[topics] Failed updating #{channel.name}: {exc}")


def save_social_links():
    temp = SOCIAL_LINKS_FILE + ".tmp"
    with social_links_lock:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(social_links, f, ensure_ascii=False, indent=2)
        os.replace(temp, SOCIAL_LINKS_FILE)


def social_query(message):
    """Handle 'bot what @member youtube' or 'bot @member socials'."""
    if not message.guild:
        return None
    text = message.content.strip()
    match = re.match(
        r"^(?:509|bot|bobot|sidebot|side bot)\s+(?:(?:what(?:'s| is)?|give|show|get)\s+)?(.+?)\s+"
        r"(youtube|tiktok|twitch|instagram|insta|yt|socials?|links?)\s*\??$",
        text, flags=re.IGNORECASE
    )
    if not match:
        return None
    subject, platform = match.groups()
    subject = re.sub(r"^(?:is|are|does|of|for)\s+", "", subject.strip(), flags=re.I)
    platform = {"insta": "instagram", "yt": "youtube", "social": "all", "socials": "all", "link": "all", "links": "all"}.get(platform.lower(), platform.lower())
    member = next((m for m in message.mentions if m.id != bot.user.id), None)
    if member is None:
        lookup = subject.lstrip("@").casefold()
        matches = [m for m in message.guild.members if
                   m.name.casefold() == lookup or m.display_name.casefold() == lookup or
                   (getattr(m, "global_name", None) or "").casefold() == lookup]
        if not matches:
            return None  # an ordinary sentence ending in "links" or "youtube"
        if len(matches) != 1:
            return "Several members match that name. Mention them directly, for example: `bot what @user youtube`."
        member = matches[0]
    record = social_links.get(str(message.guild.id), {}).get(str(member.id), {})
    if not record:
        return f"No saved social links for {member.mention} yet. Post a profile link in #self-promote."
    if platform == "all":
        return f"Social links for {member.mention}:\n" + "\n".join(f"**{p.title()}:** {url}" for p, url in sorted(record.items()))
    url = record.get(platform)
    return f"{member.mention}'s {platform.title()}: {url}" if url else f"No {platform.title()} link saved for {member.mention} yet."


# ── Message counts, accolades and one-time Vault access ───────────────
MESSAGE_COUNTS_FILE = os.path.join(os.path.dirname(__file__), "message_counts.json")
BADGES_FILE = os.path.join(os.path.dirname(__file__), "badges.json")
EQUIPPED_RANK_BADGES_FILE = os.path.join(os.path.dirname(__file__), "equipped_rank_badges.json")
RANK_BADGE_ASSET_DIR = os.path.join(os.path.dirname(__file__), "assets", "rank_badges")
VAULT_FILE = os.path.join(os.path.dirname(__file__), "vault_access.json")
VAULT_ROLE_NAME = "Secret Access"
VAULT_JOIN_TIMEOUT_SECONDS = 300

SPECIAL_BADGES = {
    "veteran": ("🐐", "509 Veteran"),
    "royalty": ("👑", "509 Royalty"),
    "hall": ("🏆", "Hall of 509"),
    "fc_champion": ("⚽", "FC Champion"),
    "funniest_clip": ("😂", "Funniest Clip"),
    "anime_plug": ("🍥", "Anime Plug"),
    "football_expert": ("🏟️", "Football Expert"),
    "grinder": ("🎮", "Grinder"),
}

def _load_json_dict(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}

def _atomic_json_save(path, value):
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)

message_counts = _load_json_dict(MESSAGE_COUNTS_FILE)
badge_data = _load_json_dict(BADGES_FILE)
equipped_rank_badges = _load_json_dict(EQUIPPED_RANK_BADGES_FILE)
vault_data = _load_json_dict(VAULT_FILE)
vault_pending = {}  # (guild_id, user_id) -> {"joined": bool, "task": asyncio.Task}
vault_one_time_codes = {}  # (guild_id, user_id) -> (code, expiry_monotonic)
VAULT_CODE_TTL = 300


def _vault_channel_ready(guild):
    """Six-digit Vault mode needs only a protected voice channel and access role."""
    entry = vault_data.get(str(guild.id), {})
    try:
        role = guild.get_role(int(entry.get("role_id", 0)))
        channel = guild.get_channel(int(entry.get("channel_id", 0)))
    except (TypeError, ValueError):
        return False
    return bool(role and isinstance(channel, nextcord.VoiceChannel) and role < guild.me.top_role)


async def issue_vault_code(author, guild):
    import secrets
    from time import monotonic
    if not _vault_channel_ready(guild):
        return False, "Vault channel or Secret Access role not configured. Ask an admin to run Vault setup."
    member = guild.get_member(author.id)
    if member is None:
        try:
            member = await guild.fetch_member(author.id)
        except nextcord.DiscordException:
            return False, "I couldn't confirm your membership in this server."
    key = (guild.id, member.id)
    code = f"{secrets.randbelow(900000) + 100000:06d}"
    vault_one_time_codes[key] = (code, monotonic() + VAULT_CODE_TTL)
    try:
        await author.send(
            f"🔐 **The 509 Vault** | **{guild.name}**\n"
            f"Your one-time access code: **{code}**\n"
            "Send ONLY these six digits in any text channel of that server within 5 minutes. "
            "The code works once. SideBot will remove your message and its confirmation."
        )
    except nextcord.DiscordException:
        vault_one_time_codes.pop(key, None)
        return False, "I couldn't DM you. Enable DMs and try again."
    return True, "Check your DMs for a one-time Vault code."

def save_message_counts():
    _atomic_json_save(MESSAGE_COUNTS_FILE, message_counts)

def save_badges():
    _atomic_json_save(BADGES_FILE, badge_data)

def save_equipped_rank_badges():
    _atomic_json_save(EQUIPPED_RANK_BADGES_FILE, equipped_rank_badges)

def save_vault():
    _atomic_json_save(VAULT_FILE, vault_data)

def record_message_count(message):
    """Count normal member messages for the rank-card footer."""
    if not message.guild or message.author.bot:
        return
    content = message.content.strip()
    if not content or is_command_text(content) or content.startswith("/"):
        return
    guild_counts = message_counts.setdefault(str(message.guild.id), {})
    key = str(message.author.id)
    guild_counts[key] = max(0, int(guild_counts.get(key, 0))) + 1
    save_message_counts()

def badges_for(guild_id, user_id):
    """Every member has The 509 badge; special badges are explicit grants."""
    stored = badge_data.get(str(guild_id), {}).get(str(user_id), [])
    rendered = [("🇭🇹", "The 509")]
    for code in stored:
        if code in SPECIAL_BADGES:
            rendered.append(SPECIAL_BADGES[code])
    return rendered

def format_badges(guild_id, user_id):
    return " • ".join(f"{emoji} {name}" for emoji, name in badges_for(guild_id, user_id))

def earned_rank_number(xp):
    """Return the highest rank badge number earned by XP (1..8)."""
    earned = 1
    for index, (_, threshold, _) in enumerate(XP_RANKS, 1):
        if xp >= threshold:
            earned = index
    return earned

def rank_badge_name(number):
    if 1 <= int(number) <= len(XP_RANKS):
        return XP_RANKS[int(number) - 1][0]
    return "Unknown"

def equipped_rank_number(guild_id, user_id, xp):
    """Return a valid equipped rank badge, falling back to current rank."""
    earned = earned_rank_number(xp)
    raw = equipped_rank_badges.get(str(guild_id), {}).get(str(user_id), earned)
    try:
        selected = int(raw)
    except (TypeError, ValueError):
        selected = earned
    return selected if 1 <= selected <= earned else earned

def set_equipped_rank_number(guild_id, user_id, number, xp):
    earned = earned_rank_number(xp)
    number = int(number)
    if number < 1 or number > earned:
        return False, earned
    equipped_rank_badges.setdefault(str(guild_id), {})[str(user_id)] = number
    save_equipped_rank_badges()
    return True, earned

def unlocked_rank_badges_text(xp):
    earned = earned_rank_number(xp)
    return " • ".join(
        f"{index} — {name}" for index, (name, _, _) in enumerate(XP_RANKS[:earned], 1)
    )

def _vault_digest(secret, salt):
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", secret.encode(), bytes.fromhex(salt), 260000).hex()

def _vault_entry(guild_id):
    return vault_data.setdefault(str(guild_id), {})

def _vault_configured(guild_id):
    entry = vault_data.get(str(guild_id), {})
    return bool(entry.get("channel_id") and entry.get("role_id") and entry.get("salt") and entry.get("digest"))

async def _vault_remove_access(member, reason):
    entry = vault_data.get(str(member.guild.id), {})
    role = member.guild.get_role(int(entry.get("role_id", 0))) if entry else None
    if role and role in member.roles and role < member.guild.me.top_role:
        try:
            await member.remove_roles(role, reason=reason)
        except nextcord.DiscordException as exc:
            print(f"[vault] Could not remove role from {member.id}: {exc}")
    key = (member.guild.id, member.id)
    pending = vault_pending.pop(key, None)
    task = pending.get("task") if pending else None
    if task and task is not asyncio.current_task() and not task.done():
        task.cancel()

async def _vault_expire_if_unused(guild_id, user_id):
    try:
        await asyncio.sleep(VAULT_JOIN_TIMEOUT_SECONDS)
        guild = bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        state = vault_pending.get((guild_id, user_id))
        if member and state and not state.get("joined"):
            await _vault_remove_access(member, "Vault join window expired")
    except asyncio.CancelledError:
        pass

async def _vault_grant(member, password):
    entry = vault_data.get(str(member.guild.id), {})
    if not _vault_configured(member.guild.id):
        return False, "The Vault has not been configured yet."
    expected = entry.get("digest", "")
    salt = entry.get("salt", "")
    if not hmac.compare_digest(_vault_digest(password, salt), expected):
        return False, "Invalid code."
    role = member.guild.get_role(int(entry["role_id"]))
    channel = member.guild.get_channel(int(entry["channel_id"]))
    if not role or not isinstance(channel, nextcord.VoiceChannel) or role >= member.guild.me.top_role:
        return False, "Vault configuration is invalid. Ask an admin to run the setup again."
    try:
        await member.add_roles(role, reason="One-time Vault code verified")
    except nextcord.DiscordException as exc:
        return False, f"Couldn't grant Vault access: {exc}"
    key = (member.guild.id, member.id)
    previous = vault_pending.pop(key, None)
    if previous and previous.get("task") and not previous["task"].done():
        previous["task"].cancel()
    task = asyncio.create_task(_vault_expire_if_unused(member.guild.id, member.id))
    vault_pending[key] = {"joined": False, "task": task}
    return True, f"🔓 Access granted. {channel.mention} is visible for 5 minutes. Access ends when you leave it."

async def cleanup_stale_vault_roles(guild):
    """On restart, one-time access must never silently become permanent."""
    entry = vault_data.get(str(guild.id), {})
    role = guild.get_role(int(entry.get("role_id", 0))) if entry else None
    channel = guild.get_channel(int(entry.get("channel_id", 0))) if entry else None
    if not role or not isinstance(channel, nextcord.VoiceChannel) or role >= guild.me.top_role:
        return
    for member in list(role.members):
        if not member.voice or member.voice.channel != channel:
            try:
                await member.remove_roles(role, reason="Clearing stale one-time Vault access after restart")
            except nextcord.DiscordException:
                pass

# XP is server-specific. Only normal messages count, with a cooldown.
XP_FILE = os.path.join(os.path.dirname(__file__), "xp_scores.json")
XP_RANKS = (
    ("NPC", 0, 0x95A5A6),
    ("Random", 100, 0xCD7F32),
    ("Side Character", 350, 0xBCC6CC),
    ("Regular", 800, 0xFFD700),
    ("Main Character", 1600, 0x40E0D0),
    ("Certified", 3000, 0x3498DB),
    ("GOAT", 5500, 0x9B59B6),
    ("Himothy", 10000, 0xE74C3C),
)
OLD_RANK_NAMES = ("Rookie", "Bronze", "Silver", "Gold", "Platinum", "Diamond", "Master", "Legend")
XP_COOLDOWN_SECONDS = 60
XP_PER_MESSAGE = 10
RANK_BADGE_ROLE_PREFIX = "Badge | "
xp_mutex = threading.Lock()
xp_last_award = {}


def load_xp_scores():
    try:
        with open(XP_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


xp_scores = load_xp_scores()


def save_xp_scores():
    with xp_mutex:
        temp = XP_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(xp_scores, f, ensure_ascii=False)
        os.replace(temp, XP_FILE)


def rank_for_xp(xp):
    return max((r for r in XP_RANKS if xp >= r[1]), key=lambda r: r[1])


async def ensure_rank_roles(guild):
    """Rename existing rank roles where possible, preserving member assignments."""
    roles = {}
    for index, (name, threshold, color) in enumerate(XP_RANKS):
        old_role = nextcord.utils.get(guild.roles, name=f"Rank | {OLD_RANK_NAMES[index]}")
        new_role = nextcord.utils.get(guild.roles, name=f"Rank | {name}")
        if old_role and not new_role:
            try:
                await old_role.edit(name=f"Rank | {name}", reason="SideBot rank name update")
            except nextcord.DiscordException as exc:
                print(f"Cannot rename rank role in {guild.name}: {exc}")
    # Create any roles that could not be renamed.
    roles = {}
    for name, threshold, color in XP_RANKS:
        role_name = f"Rank | {name}"
        role = nextcord.utils.get(guild.roles, name=role_name)
        if role is None:
            try:
                role = await guild.create_role(
                    name=role_name, colour=nextcord.Colour(color),
                    permissions=nextcord.Permissions.none(),
                    reason="SideBot activity rank",
                )
            except nextcord.DiscordException as exc:
                print(f"Cannot create {role_name} in {guild.name}: {exc}")
        if role:
            roles[name] = role
    return roles


def guild_supports_role_icons(guild):
    """Discord currently exposes uploaded role icons to Level 2 boosted servers."""
    features = {str(feature).upper() for feature in getattr(guild, "features", ())}
    return getattr(guild, "premium_tier", 0) >= 2 or "ROLE_ICONS" in features


def existing_rank_badge_roles(guild):
    roles = {}
    for number, (name, _, _) in enumerate(XP_RANKS, 1):
        role = nextcord.utils.get(guild.roles, name=f"{RANK_BADGE_ROLE_PREFIX}{name}")
        if role:
            roles[number] = role
    return roles


async def ensure_rank_badge_roles(guild, refresh_icons=False):
    """Create decorative role-icon roles backed by the exact 509 badge PNGs."""
    if not guild_supports_role_icons(guild):
        return {}, "Role icons require Discord Server Boost Level 2."
    if not guild.me or not guild.me.guild_permissions.manage_roles:
        return {}, "SideBot needs Manage Roles."

    try:
        from rank_card_assets import rank_badge_icon_bytes
    except ImportError:
        return {}, "The 509 rank badge asset module is missing."

    roles = {}
    failures = []
    for number, (name, _, _) in enumerate(XP_RANKS, 1):
        role_name = f"{RANK_BADGE_ROLE_PREFIX}{name}"
        role = nextcord.utils.get(guild.roles, name=role_name)
        icon_bytes = rank_badge_icon_bytes(number, 64)
        if icon_bytes is None:
            failures.append(f"{number} {name}: badge PNG missing")
            continue
        try:
            if role is None:
                role = await guild.create_role(
                    name=role_name,
                    permissions=nextcord.Permissions.none(),
                    colour=nextcord.Colour.default(),
                    hoist=False,
                    mentionable=False,
                    icon=icon_bytes,
                    reason="SideBot equippable 509 rank badge",
                )
            elif refresh_icons or role.icon is None:
                role = await role.edit(
                    icon=icon_bytes,
                    reason="Refresh SideBot 509 rank badge icon",
                )
        except nextcord.Forbidden:
            failures.append(f"{number} {name}: role is above SideBot or permission denied")
            continue
        except nextcord.HTTPException as exc:
            failures.append(f"{number} {name}: Discord rejected icon ({exc})")
            continue
        if role:
            roles[number] = role
    return roles, "; ".join(failures) if failures else None


async def sync_member_rank_badge_role(member, xp=None, roles=None):
    """Apply exactly one decorative badge role matching the member's equipped badge."""
    if member.bot or not guild_supports_role_icons(member.guild):
        return False
    if xp is None:
        xp = max(0, int(xp_scores.get(str(member.guild.id), {}).get(str(member.id), 0)))
    roles = roles or existing_rank_badge_roles(member.guild)
    if not roles:
        return False

    selected = equipped_rank_number(member.guild.id, member.id, xp)
    chosen = roles.get(selected)
    if not chosen or not member.guild.me or chosen >= member.guild.me.top_role:
        return False

    current = [role for role in member.roles if role in set(roles.values())]
    remove = [
        role for role in current
        if role != chosen and role < member.guild.me.top_role
    ]
    try:
        if remove:
            await member.remove_roles(*remove, reason="SideBot equipped rank badge changed")
        if chosen not in member.roles:
            await member.add_roles(chosen, reason="SideBot equipped 509 rank badge")
        return True
    except nextcord.DiscordException as exc:
        print(f"Could not sync badge role for {member.id}: {exc}")
        return False


async def sync_all_rank_badge_roles(guild, roles=None):
    roles = roles or existing_rank_badge_roles(guild)
    synced = 0
    if not roles:
        return synced
    for user_id, earned in list(xp_scores.get(str(guild.id), {}).items()):
        member = guild.get_member(int(user_id))
        if member and not member.bot:
            if await sync_member_rank_badge_role(member, max(0, int(earned)), roles):
                synced += 1
    return synced


async def apply_rank_role(member, xp):
    """Keep the earned rank, remove only SideBot rank roles."""
    roles = await ensure_rank_roles(member.guild)
    chosen = roles.get(rank_for_xp(xp)[0])
    if not chosen:
        return
    known = set(roles.values())
    remove = [role for role in member.roles if role in known and role != chosen]
    try:
        if remove:
            await member.remove_roles(*remove, reason="SideBot rank updated")
        if chosen not in member.roles:
            await member.add_roles(chosen, reason="SideBot activity rank")
    except nextcord.DiscordException as exc:
        print(f"Could not update rank for {member.id}: {exc}")
    # If native Discord rank icons are configured, keep the equipped icon role in sync.
    badge_roles = existing_rank_badge_roles(member.guild)
    if badge_roles:
        await sync_member_rank_badge_role(member, xp, badge_roles)


async def grant_message_xp(message):
    if not message.guild or message.author.bot or not isinstance(message.author, nextcord.Member):
        return
    # Do not award points for commands, very short messages, or repeated spam.
    content = message.content.strip()
    if len(content) < 8 or content.startswith("/") or strip_text_prefix(content) is not None:
        return
    from time import monotonic
    key = (message.guild.id, message.author.id)
    now = monotonic()
    if now - xp_last_award.get(key, float("-inf")) < XP_COOLDOWN_SECONDS:
        return
    xp_last_award[key] = now
    guild_data = xp_scores.setdefault(str(message.guild.id), {})
    user_key = str(message.author.id)
    previous = max(0, int(guild_data.get(user_key, 0)))
    updated = previous + XP_PER_MESSAGE
    guild_data[user_key] = updated
    save_xp_scores()
    if previous == 0 or rank_for_xp(previous)[0] != rank_for_xp(updated)[0]:
        await apply_rank_role(message.author, updated)
        add_event(f"Rank up: {message.author.display_name} -> {rank_for_xp(updated)[0]}")



# Configurable resource directory. Only owner-provided URLs are returned.
RESOURCE_LINKS_FILE = os.path.join(os.path.dirname(__file__), "resource_links.json")


def load_editable_json(path):
    """Load a file members edit from Discord.

    The live copy is untracked so a code update (git reset) can't erase it. If
    it is missing, use the state saved by the last run, then the repo defaults.
    """
    here, name = os.path.split(os.path.abspath(path))
    for candidate in (path, os.path.join(here, "..", ".state", name), os.path.join(here, "defaults", name)):
        data = _load_json_dict(candidate)
        if data:
            return data
    return {}

RESOURCE_CATEGORIES = ("anime", "movies", "football", "manga", "music", "clips", "games")

resource_links = load_editable_json(RESOURCE_LINKS_FILE)

def save_resource_links():
    temporary = RESOURCE_LINKS_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(resource_links, handle, indent=2, ensure_ascii=False)
    os.replace(temporary, RESOURCE_LINKS_FILE)

def resource_url_valid(url):
    from urllib.parse import urlsplit
    try:
        result = urlsplit(url)
        return result.scheme == "https" and bool(result.netloc) and not result.username and not result.password
    except ValueError:
        return False

def resource_reply(category):
    item = resource_links.get(category, {})
    if not isinstance(item, dict):
        item = {}
    url = str(item.get("url", ""))
    if not resource_url_valid(url):
        # `509 anime` already has an approved text; use it instead of "not configured".
        shortcut = RESOURCE_SHORTCUT_TEXT.get("movie" if category == "movies" else category)
        return shortcut or f"No {category} resource configured yet. Ask a moderator."
    description = str(item.get("description", ""))[:160]
    return (f"🇭🇹 **THE 509 — {category.upper()}**\n"
            f"{description}\n{url}\n"
            "⚠️ Only use trustworthy and lawful sources.")

def resource_status_lines():
    return "\n".join(
        f"• {key}: {'not configured' if resource_reply(key).startswith('No ') else 'available'}"
        for key in RESOURCE_CATEGORIES
    )


async def require_home_guild(ctx):
    """Resource links are shared, so only The 509's managers may change them."""
    if is_home_guild(ctx.guild):
        return True
    await ctx.send("Resource links can only be changed from The 509 server.")
    return False


@bot.group(name="links", invoke_without_command=True)
async def links_command(ctx):
    status = resource_status_lines()
    await ctx.send(
        "🇭🇹 **THE 509 — USEFUL LINKS**\n" + status +
        "\nTry bot anime, bot movies, bot football, etc.\n" +
        "Moderators: bot links set anime https://example.com",
        allowed_mentions=nextcord.AllowedMentions.none())

@links_command.command(name="set")
@commands.has_permissions(manage_guild=True)
async def links_set(ctx, category: str, url: str):
    if not await require_home_guild(ctx):
        return
    category = category.casefold()
    if category not in RESOURCE_CATEGORIES or len(url) > 1200 or not resource_url_valid(url):
        await ctx.send("Use a valid category and HTTPS URL. See bot links.")
        return
    resource_links.setdefault(category, {})["url"] = url
    try:
        save_resource_links()
    except OSError as exc:
        await ctx.send(f"Could not save the URL: {exc}")
        return
    await ctx.send(f"Updated {category} resource.", allowed_mentions=nextcord.AllowedMentions.none())

@links_command.command(name="remove")
@commands.has_permissions(manage_guild=True)
async def links_remove(ctx, category: str):
    if not await require_home_guild(ctx):
        return
    category = category.casefold()
    if category not in RESOURCE_CATEGORIES:
        await ctx.send("Unknown resource category.")
        return
    resource_links.setdefault(category, {})["url"] = ""
    save_resource_links()
    await ctx.send(f"Removed {category} link.")

def register_resource_commands():
    for category in RESOURCE_CATEGORIES:
        async def resource_command(ctx, _category=category):
            await ctx.send(resource_reply(_category),
                           allowed_mentions=nextcord.AllowedMentions.none())
        resource_command.__name__ = f"resource_{category}_command"
        bot.command(name=category)(resource_command)

register_resource_commands()


# Temporary private preference per user. Silent mode deletes standard ctx.send
# responses after 10 seconds; Discord text replies cannot be truly ephemeral.
silent_command_users = set()

@bot.command(name="silent")
async def silent_command(ctx, mode: str = "on"):
    if mode.casefold() in ("on", "enable"):
        silent_command_users.add(ctx.author.id)
        await ctx.send("Silent mode enabled. My command replies will disappear after 10 seconds.",
                       delete_after=10)
    elif mode.casefold() in ("off", "disable"):
        silent_command_users.discard(ctx.author.id)
        await ctx.send("Silent mode disabled.", delete_after=10)
    else:
        await ctx.send("Usage: 509 silent on | 509 silent off", delete_after=10)

# Commands whose result belongs in a dedicated channel.
ROUTED_COMMANDS = {
    "create poll": "polls",
    "rank": "leaderboard", "ranks": "leaderboard", "leaderboard": "leaderboard",
}


@bot.before_invoke
async def prepare_command_output(ctx):
    """Tidy the invocation, then apply channel routing and silent mode.

    This must be a before_invoke hook. nextcord gives on_command a *copy* of the
    context, so replacing ctx.send there never affected the running command.
    """
    if not ctx.guild:
        return
    name = ctx.command.qualified_name
    origin = ctx.channel
    # clean deletes its own invocation; a `what` question should stay above its answer.
    if name not in ("clean", "what"):
        try:
            await ctx.message.delete()
        except nextcord.DiscordException:
            pass

    target = find_text_channel(ctx.guild, ROUTED_COMMANDS[name]) if name in ROUTED_COMMANDS else None
    if target and target.id != origin.id:
        perms = target.permissions_for(ctx.guild.me)
        # Without a usable destination the result stays where it was asked for.
        if perms.view_channel and perms.send_messages and perms.embed_links and perms.attach_files:
            announced = False

            async def routed_send(*args, **kwargs):
                nonlocal announced
                kwargs.pop("reference", None)
                kwargs.pop("mention_author", None)
                sent = await target.send(*args, **kwargs)
                if not announced:
                    announced = True
                    try:
                        await origin.send(f"{ctx.author.mention} posted in {target.mention} ✅", delete_after=8)
                    except nextcord.DiscordException:
                        pass
                return sent
            ctx.send = routed_send
            return

    # Never auto-delete polls, rank cards or the leaderboard.
    if ctx.author.id in silent_command_users and name != "silent" and name not in ROUTED_COMMANDS:
        original_send = ctx.send

        async def temporary_send(*args, **kwargs):
            kwargs.setdefault("delete_after", 10)
            return await original_send(*args, **kwargs)
        ctx.send = temporary_send


@bot.event
async def on_command_error(ctx, error):
    """Always tell the member why a command did nothing."""
    if isinstance(error, commands.CommandNotFound):
        return
    if ctx.command and ctx.command.has_error_handler():
        return
    root = ctx.command.root_parent or ctx.command if ctx.command else None
    if ctx.guild and root and root.name in SECRET_COMMANDS:
        # A mistyped password command must not stay visible.
        try:
            await ctx.message.delete()
        except nextcord.DiscordException:
            pass
    if isinstance(error, commands.CommandInvokeError):
        error = error.original

    def pretty(names):
        return ", ".join(n.replace("_", " ").title() for n in names)

    usage = f"`bot {ctx.command.qualified_name} {ctx.command.signature}`".replace(" `", "`") if ctx.command else "`bot help`"
    if isinstance(error, commands.NoPrivateMessage):
        text = "That command only works in a server."
    elif isinstance(error, commands.MissingPermissions):
        text = f"You need **{pretty(error.missing_permissions)}** to do that."
    elif isinstance(error, commands.BotMissingPermissions):
        text = f"I need **{pretty(error.missing_permissions)}** to do that. Ask an admin."
    elif isinstance(error, commands.CommandOnCooldown):
        text = f"Slow down! Try again in {error.retry_after:.0f}s."
    elif isinstance(error, commands.MemberNotFound):
        text = "I couldn't find that member. Mention them with @."
    elif isinstance(error, commands.ChannelNotFound):
        text = "I couldn't find that channel. Mention it with #."
    elif isinstance(error, commands.UserInputError):
        text = f"Usage: {usage}"
    elif isinstance(error, commands.CheckFailure):
        text = "You can't use that command here."
    elif isinstance(error, nextcord.Forbidden):
        text = "Discord blocked that. Check my permissions and that my role is above the target role."
    else:
        text = "Something went wrong with that command. It's been logged."
        trace = "".join(traceback.format_tb(error.__traceback__))
        print(f"[command] {ctx.command} failed: {type(error).__name__}\n{trace}")
        add_event(f"❌ {ctx.command} failed: {type(error).__name__}")
    try:
        await ctx.send(f"⚠️ {text}", delete_after=15 if ctx.guild else None)
    except nextcord.DiscordException:
        pass


@bot.event
async def on_application_command_error(interaction, error):
    original = getattr(error, "original", error)
    trace = "".join(traceback.format_tb(original.__traceback__))
    print(f"[slash] failed: {type(original).__name__}\n{trace}")
    try:
        if interaction.response.is_done():
            await interaction.followup.send("⚠️ Something went wrong. Try again in a moment.", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ Something went wrong. Try again in a moment.", ephemeral=True)
    except nextcord.DiscordException:
        pass


# Restricted Dyno-style custom command templates. No eval or arbitrary {!command}.
CUSTOM_COMMANDS_FILE = os.path.join(os.path.dirname(__file__), "custom_commands.json")
custom_commands = load_editable_json(CUSTOM_COMMANDS_FILE).get("commands")
if not isinstance(custom_commands, dict):
    custom_commands = {}

def save_custom_commands():
    path = CUSTOM_COMMANDS_FILE + ".tmp"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"commands": custom_commands}, handle, ensure_ascii=False, indent=2)
    os.replace(path, CUSTOM_COMMANDS_FILE)

def render_custom_command(template, ctx, arguments):
    import secrets
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/New_York"))
    member = ctx.author
    guild = ctx.guild
    channel = ctx.channel
    xp = xp_scores.get(str(guild.id), {}).get(str(member.id), 0)
    xp = max(0, int(xp))
    rank = rank_for_xp(xp)[0]
    avatar = str(member.display_avatar.url)
    def date_str(date):
        return date.strftime("%Y-%m-%d") if date else "Unknown"
    variables = {
        "user": member.mention, "username": member.name,
        "avatar": avatar, "server": guild.name, "channel": channel.name,
        "user.id": str(member.id), "user.name": str(member),
        "user.username": member.name, "user.discriminator": str(getattr(member, "discriminator", "0")),
        "user.discrim": str(getattr(member, "discriminator", "0")),
        "user.nick": member.display_name, "user.avatar": avatar,
        "user.mention": member.mention,
        "user.createdAt": date_str(member.created_at),
        "user.joinedAt": date_str(getattr(member, "joined_at", None)),
        "user.level": rank, "user.xp": str(xp),
        "user.short_xp": f"{xp / 1000:.1f}K" if xp >= 1000 else str(xp),
        "server.id": str(guild.id), "server.name": guild.name,
        "server.icon": str(guild.icon.url) if guild.icon else "",
        "server.memberCount": str(guild.member_count or len(guild.members)),
        "server.ownerID": str(guild.owner_id),
        "server.createdAt": date_str(guild.created_at),
        "channel.id": str(channel.id), "channel.name": channel.name,
        "channel.mention": channel.mention,
        "time": now.strftime("%H:%M"), "time12": now.strftime("%I:%M %p"),
        "date": now.strftime("%Y-%m-%d"), "datetime": now.strftime("%Y-%m-%d %H:%M"),
        "datetime12": now.strftime("%Y-%m-%d %I:%M %p"),
        "prefix": "509 ",
    }
    flags = {"delete": False, "silent": False, "dm": False, "noeveryone": False}
    checks = {"require": [], "not": []}
    target_channel = None
    def replacement(match):
        nonlocal target_channel
        key = match.group(1).strip()
        low = key.casefold()
        if low in flags:
            flags[low] = True
            return ""
        if low.startswith("require:") or low.startswith("not:"):
            kind, value = key.split(":", 1)
            checks[kind.casefold()].append(value.strip())
            return ""
        if low.startswith("respond:#"):
            target_channel = key.split("#", 1)[1].strip()
            return ""
        if low.startswith("choose:"):
            variants = key[7:].split(";")
            return secrets.choice(variants) if variants else ""
        if key.startswith("&"):
            role = nextcord.utils.get(guild.roles, name=key[1:])
            return role.mention if role else ""
        if key.startswith("#"):
            destination = nextcord.utils.get(guild.text_channels, name=key[1:])
            return destination.mention if destination else ""
        # Never permit automatic server-wide mentions in user-authored custom commands.
        if low in ("everyone", "here"):
            return ""
        return variables.get(key, match.group(0))
    rendered = re.sub(r"\{([^{}\n]{1,150})\}", replacement, template)
    rendered = rendered.replace("{choice}", "")
    def arg_replace(match):
        start = int(match.group(1))
        if start < 1:
            return ""
        return (" ".join(arguments[start-1:]) if match.group(2) else
                arguments[start-1] if len(arguments) >= start else "")
    rendered = re.sub(r"\$(\d+)(\+?)", arg_replace, rendered)
    return rendered[:1950], flags, checks, target_channel

def custom_command_allowed(ctx, checks):
    for item in checks["require"]:
        if item.casefold() == "servermod":
            if not ctx.author.guild_permissions.manage_guild:
                return False
        elif item.startswith("#"):
            if ctx.channel.name.casefold() != item[1:].casefold():
                return False
        elif not any(role.name.casefold() == item.casefold() for role in ctx.author.roles):
            return False
    for item in checks["not"]:
        if item.startswith("#") and ctx.channel.name.casefold() == item[1:].casefold():
            return False
        if not item.startswith("#") and any(role.name.casefold() == item.casefold() for role in ctx.author.roles):
            return False
    return True

@bot.group(name="custom", invoke_without_command=True)
async def custom_group(ctx):
    await ctx.send("Custom commands: 509 custom list | 509 custom add NAME | RESPONSE | 509 custom remove NAME")

@custom_group.command(name="list")
@commands.guild_only()
async def custom_list(ctx):
    names = sorted(custom_commands.get(str(ctx.guild.id), {}))
    for part in split_message("Custom triggers: " + (", ".join(names) if names else "(none)")):
        await ctx.send(part)

@custom_group.command(name="add")
@commands.has_permissions(manage_guild=True)
async def custom_add(ctx, *, specification: str):
    parts = specification.split("|", 1)
    if len(parts) != 2:
        await ctx.send("Usage: 509 custom add NAME | Your response with {user} and $1")
        return
    name, template = parts[0].strip().casefold(), parts[1].strip()
    if not re.fullmatch(r"[a-z0-9_-]{2,32}", name) or not 1 <= len(template) <= 1900:
        await ctx.send("Use a 2-32 character name and a response under 1900 characters.")
        return
    if name == "509website" or bot.get_command(name):
        await ctx.send("This name is reserved by a built-in command.")
        return
    # Privileged operations must be implemented with permission-checked Python commands.
    if "{!" in template or "{dm:" in template:
        await ctx.send("Executable commands and DMing other users aren't supported.")
        return
    custom_commands.setdefault(str(ctx.guild.id), {})[name] = template
    save_custom_commands()
    await ctx.send(f"Configured custom trigger: 509 {name}")

@custom_group.command(name="remove")
@commands.has_permissions(manage_guild=True)
async def custom_remove(ctx, name: str):
    removed = custom_commands.setdefault(str(ctx.guild.id), {}).pop(name.casefold(), None)
    save_custom_commands()
    await ctx.send("Removed." if removed is not None else "Not found.")

async def handle_custom_trigger(message):
    if not message.guild:
        return False
    text = message.content.strip()
    found = re.match(r"^(?:509|bot|sidebot|bobot|side bot)\s+([a-z0-9_-]+)(?:\s+(.*))?$", text, flags=re.I | re.S)
    if not found:
        return False
    name = found.group(1).casefold()
    template = custom_commands.get(str(message.guild.id), {}).get(name)
    if not template or bot.get_command(name):
        return False
    ctx = await bot.get_context(message)
    arguments = (found.group(2) or "").split()
    rendered, flags, checks, target_name = render_custom_command(template, ctx, arguments)
    if not custom_command_allowed(ctx, checks):
        return True
    if flags["delete"]:
        try:
            await message.delete()
        except nextcord.DiscordException:
            pass
    destination = nextcord.utils.get(message.guild.text_channels, name=target_name) if target_name else message.channel
    if destination is None:
        return True
    try:
        if flags["dm"]:
            await message.author.send(rendered, allowed_mentions=nextcord.AllowedMentions.none())
        elif rendered.strip():
            await destination.send(rendered, allowed_mentions=nextcord.AllowedMentions(users=True, roles=False, everyone=False))
    except nextcord.DiscordException as exc:
        print(f"Custom command {name} failed: {exc}")
    return True


def safe_calculator_expression(expression):
    """Arithmetic-only parser. Never execute arbitrary Python expressions."""
    import ast
    import operator
    operations = {ast.Add: operator.add, ast.Sub: operator.sub,
                  ast.Mult: operator.mul, ast.Div: operator.truediv,
                  ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
                  ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}
    expression = expression.strip().replace("×", "*").replace("÷", "/").replace("^", "**")
    if not expression or len(expression) > 100:
        raise ValueError("Invalid expression length.")
    tree = ast.parse(expression, mode="eval")
    def walk(node, depth=0):
        if depth > 16:
            raise ValueError("Too deeply nested.")
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if abs(node.value) > 1e12:
                raise ValueError("Number too large.")
            return node.value
        if isinstance(node, ast.UnaryOp) and type(node.op) in operations:
            return operations[type(node.op)](walk(node.operand, depth + 1))
        if isinstance(node, ast.BinOp) and type(node.op) in operations:
            a, b = walk(node.left, depth + 1), walk(node.right, depth + 1)
            if isinstance(node.op, ast.Pow) and (abs(b) > 10 or abs(a) > 1e6):
                raise ValueError("Exponent too large.")
            result = operations[type(node.op)](a, b)
            if abs(result) > 1e15:
                raise ValueError("Result too large.")
            return result
        raise ValueError("Not arithmetic.")
    return walk(tree.body)


@bot.command(name="what")
@commands.cooldown(1, 2, per_user)
async def what_command(ctx, *, question: str = ""):
    """Use any SideBot prefix with what time/day/calculator."""
    from zoneinfo import ZoneInfo
    request = re.sub(r"\s+", " ", question.casefold().strip(" ?!."))
    now = datetime.now(ZoneInfo("America/New_York"))
    if request in ("time", "time is it", "the time", "current time", "time now"):
        await ctx.send(f"🕒 It's **{now:%I:%M %p}** Eastern time.")
        return
    if request in ("day", "day is it", "day today", "today", "the day", "date", "date is it", "the date"):
        await ctx.send(f"📅 Today is **{now:%A, %B %d, %Y}** (Eastern time).")
        return
    member_request = re.fullmatch(
        r"(.+?)\s+(nickname|nick|socials?|tiktok|youtube|yt|twitch|instagram|insta|rank)$",
        request,
    )
    if member_request:
        subject, item = member_request.groups()
        if not ctx.guild:
            await ctx.send("Member lookups only work in a server.")
            return
        if ctx.message.mentions:
            member = next((m for m in ctx.message.mentions if not m.bot), None)
        else:
            lookup = subject.lstrip("@").casefold()
            matches = [
                m for m in ctx.guild.members if
                m.name.casefold() == lookup or
                m.display_name.casefold() == lookup or
                (getattr(m, "global_name", None) or "").casefold() == lookup
            ]
            member = matches[0] if len(matches) == 1 else None
        if member is None:
            await ctx.send("Member not found uniquely. Mention them directly.")
            return
        if item in ("nickname", "nick"):
            await ctx.send(f"**{member.name}**'s nickname: **{nextcord.utils.escape_markdown(member.nick or member.display_name)}**",
                           allowed_mentions=nextcord.AllowedMentions.none())
            return
        if item == "rank":
            scores = xp_scores.get(str(ctx.guild.id), {})
            xp = max(0, int(scores.get(str(member.id), 0)))
            place = 1 + sum(int(value) > xp for value in scores.values())
            await ctx.send(f"**{member.display_name}**: **{rank_for_xp(xp)[0]}**, {xp:,} XP, server position #{place}.",
                           allowed_mentions=nextcord.AllowedMentions.none())
            return
        platform = {"social": "all", "socials": "all", "yt": "youtube", "insta": "instagram"}.get(item, item)
        record = social_links.get(str(ctx.guild.id), {}).get(str(member.id), {})
        if not record:
            await ctx.send("No saved social profiles for that member. They can submit a handle in #self-promote.")
            return
        if platform == "all":
            answer = "\n".join(f"**{key.title()}**: {url}" for key, url in sorted(record.items()))
            await ctx.send(f"Saved profiles for **{member.display_name}**:\n{answer}",
                           allowed_mentions=nextcord.AllowedMentions.none())
        else:
            url = record.get(platform)
            await ctx.send(f"**{member.display_name}**'s {platform.title()}: {url}" if url
                           else f"No saved {platform.title()} profile for {member.display_name}.",
                           allowed_mentions=nextcord.AllowedMentions.none())
        return

    if request in ("channel rules", "rules", "this channel rules"):
        if not ctx.guild:
            await ctx.send("Channel rules are available in the server.")
            return
        topic = getattr(ctx.channel, "topic", None)
        if topic:
            await ctx.send(f"**{ctx.channel.mention} description:**\n{topic}",
                           allowed_mentions=nextcord.AllowedMentions.none())
        else:
            await ctx.send(f"No channel-specific rules are set for {ctx.channel.mention}. Follow the server rules.")
        return

    first = re.fullmatch(r"(?:calculator|calculate|calc)\s+(.+)", request)
    last = re.fullmatch(r"(.+?)\s+(?:calculator|calculate|calc)", request)
    expression = first.group(1) if first else last.group(1) if last else None
    if expression is not None:
        try:
            value = safe_calculator_expression(expression)
            output = f"{value:g}" if isinstance(value, float) else str(value)
            await ctx.send(f"🧮 **{expression} = {output}**")
        except (SyntaxError, ValueError, ZeroDivisionError, OverflowError):
            await ctx.send("Invalid calculation. Try: 509 what calculator 2+2")
        return
    if question.strip():
        # "what is the best formation?" is a question, not a lookup.
        await answer_with_ai(ctx.message, f"what {question}")
        return
    await ctx.send(
        "**What commands:**\n"
        "509 what calculator 2+2\n"
        "509 what 2+2 calculator\n"
        "509 what time is it?\n"
        "509 what day is it?\n"
        "509 what @member nickname | socials | tiktok | rank\n"
        "509 what channel rules"
    )

@bot.command(name="use")
async def bot_use_manual(ctx, page: int = 1):
    """A numbered instruction manual for using SideBot."""
    pages = [
        ("01 | START HERE", "GOAL: Get SideBot responding.\n1. Open #bot-commands.\n2. Type `bot ping` to check connectivity.\n3. Type `bot list` to see available commands.\n4. Continue with `bot use 2`.\nTIP: Most commands also accept `509` instead of `bot`."),
        ("02 | SET UP YOUR PROFILE", "GOAL: Complete onboarding and check your rank.\n1. Check your DMs for SideBot's welcome.\n2. Enter your nickname when asked.\n3. Choose why you joined: 1 Gaming, 2 Just chatting, 3 Both, 4 Other.\n4. To restart, DM SideBot `509 onboarding`.\n5. In the server, try `bot rank` or `bot leaderboard`.\nTIP: Enable server-member DMs if you don't see the welcome."),
        ("03 | CONNECT SOCIAL ACCOUNTS", "GOAL: Let members find your streams.\n1. Open #self-promote.\n2. Post your public TikTok, Twitch or YouTube profile URL.\n3. Look for SideBot's confirmation reply.\n4. SideBot checks saved profiles approximately every 10 minutes.\n5. Confirmed live alerts appear in #live-notifications.\nEXAMPLE: `https://www.tiktok.com/@venloud`\nCAUTION: Website checks sometimes return UNKNOWN and may miss streams."),
        ("04 | EVERYDAY COMMANDS", "GOAL: Explore useful features.\n1. `bot rank`, see your current XP rank.\n2. `bot leaderboard`, view the server leaderboard.\n3. `bot badges`, check earned badges.\n4. `bot links`, open the resource directory.\n5. `509 what calculator 2+2`, calculate an expression.\n6. Mention SideBot with a question to chat.\nTIP: Return to `bot list` for all available commands."),
        ("05 | MODERATOR TOOLS", "GOAL: Organize the server, if you have permissions.\n1. `bot create poll Messi | Ronaldo | X`, make a poll.\n2. `bot clean 10`, delete recent messages.\n3. `bot create`, get channel/thread/role/event syntax.\n4. `bot roleperms`, inspect permissions (admin only).\nWARNING: Moderation and role commands require the relevant permissions."),
        ("06 | TROUBLESHOOTING", "NO RESPONSE? Try `bot ping` and check SideBot is online.\nNO WELCOME DM? Enable DMs, then DM `509 onboarding`.\nNO STREAM ALERT? Verify your profile was saved in #self-promote; live detection may return UNKNOWN.\nNEED A COMMAND? Type `bot list`.\nNEED PRIVATE VAULT ACCESS? Type `509vault` to receive a DM code, then send those six digits in the server.\nASSEMBLY COMPLETE: You're ready!"),
    ]
    if not 1 <= page <= len(pages):
        await ctx.send(f"Choose a page from 1 to {len(pages)}. Example: `bot use 2`.")
        return
    heading, instructions = pages[page - 1]
    message = (
        f"📘 **THE 509 | SIDEBOT USER MANUAL**\n"
        f"**{heading}**  •  Page {page}/{len(pages)}\n\n"
        f"{instructions}\n\n"
        + (f"**Next page:** `bot use {page + 1}`" if page < len(pages) else "**END OF MANUAL**")
    )
    await ctx.send(message, allowed_mentions=nextcord.AllowedMentions.none())


@bot.command(name="list", aliases=["help", "commands"])
async def list_commands(ctx):
    """Show SideBot's commands."""
    await ctx.send(embed=build_help_embed(dm=ctx.guild is None))


@bot.command(name="unlink")
async def unlink_command(ctx, platform: str = "all"):
    """Let members remove their own saved social links."""
    if not ctx.guild:
        return
    platform = {"yt": "youtube", "insta": "instagram"}.get(platform.casefold(), platform.casefold())
    record = social_links.get(str(ctx.guild.id), {}).get(str(ctx.author.id), {})
    if platform != "all" and platform not in SOCIAL_HOSTS:
        await ctx.send("Choose youtube, tiktok, twitch, instagram or all.")
        return
    removed = sorted(record) if platform == "all" else [platform] if platform in record else []
    for name in removed:
        record.pop(name, None)
    if removed:
        save_social_links()
    await ctx.send(f"Removed: {', '.join(removed)}." if removed else "You have no saved link for that.")


@bot.command(name="roleperms", aliases=["rolepermissions"])
@commands.has_permissions(administrator=True)
async def role_permissions_command(ctx, *, role_name: str = ""):
    """Show role permissions. Server administrators only."""
    if ctx.guild is None:
        return
    if role_name:
        role = next((r for r in ctx.guild.roles if r.name.casefold() == role_name.casefold()), None)
        if role is None:
            await ctx.send("Role not found. Use `bot roleperms` to see available roles.")
            return
        roles = [role]
    else:
        roles = sorted(ctx.guild.roles, key=lambda role: role.position, reverse=True)

    for role in roles:
        allowed = [name.replace("_", " ").title() for name, enabled in role.permissions if enabled]
        perms = ", ".join(allowed) if allowed else "No server-wide permissions"
        if role.permissions.administrator:
            perms = "**Administrator: bypasses channel restrictions**. " + perms
        heading = f"**{nextcord.utils.escape_markdown(role.name)}**"
        body = f"{heading}\n{perms}"
        if len(body) > 1900:
            body = body[:1890] + "..."
        await ctx.send(body, allowed_mentions=nextcord.AllowedMentions.none())


def draw_rank_card(display_name, avatar_bytes, xp, placement, message_count=0, joined_label="Unknown", equipped_number=None):
    """Render a personalized card inspired by the blue, red and silver 509 crest."""
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont, ImageFilter

    # Prefer the modular rank artwork when PNG assets are installed; retain
    # the legacy renderer as a safe fallback on Actions runners without assets.
    try:
        from rank_card_assets import render_asset_rank_card
        new_card = render_asset_rank_card(
            display_name, avatar_bytes, xp, placement, message_count, joined_label,
            equipped_rank_number=equipped_number,
            ranks=XP_RANKS,
        )
        if new_card is not None:
            return new_card
    except (ImportError, OSError, ValueError, TypeError) as exc:
        print(f"[rank-assets] fallback to legacy renderer: {exc}")

    W, H = 1050, 350
    img = Image.new("RGB", (W, H), (2, 8, 22))
    d = ImageDraw.Draw(img)
    name, floor, _ = rank_for_xp(xp)
    number = next(i for i, entry in enumerate(XP_RANKS, 1) if entry[0] == name)
    equipped_number = int(equipped_number or number)
    if not 1 <= equipped_number <= number:
        equipped_number = number
    following = next((r for r in XP_RANKS if r[1] > xp), None)
    blue, red, white = (0, 112, 255), (248, 34, 61), (241, 247, 255)
    regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    heavy = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

    def font(size, bold=False):
        try:
            return ImageFont.truetype(heavy if bold else regular, size)
        except OSError:
            return ImageFont.load_default(size=size)

    # Dramatic split lighting and subtle digital streaks, matching the 509 artwork.
    for x in range(W):
        t = x / (W - 1)
        d.line((x, 0, x, H), fill=(int(4 + 17*t), int(10 + 2*(1-t)), int(28 - 14*t)))
    glow = Image.new("RGBA", (W, H))
    gd = ImageDraw.Draw(glow)
    for i in range(16):
        gd.line((-40, 310-i*16, 510, 110-i*7), fill=(10, 86+i*6, 255, 25), width=5)
        gd.line((570, 95-i*7, 1100, 310-i*16), fill=(255, 22+i*3, 48, 25), width=5)
    glow = glow.filter(ImageFilter.GaussianBlur(9))
    img = Image.alpha_composite(img.convert("RGBA"), glow)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((12, 12, W-13, H-13), radius=19, outline=(56, 83, 133), width=3)
    d.line((20, 19, 490, 19), fill=blue, width=5)
    d.line((565, 19, W-20, 19), fill=red, width=5)
    d.line((20, H-18, 490, H-18), fill=blue, width=4)
    d.line((565, H-18, W-20, H-18), fill=red, width=4)
    # Decorative fortress and palms as subtle silhouettes above the stats area.
    for px in (610, 665, 810, 865):
        d.line((px, 119, px, 43), fill=(12, 33, 66), width=7)
        for delta in (-42, -25, 25, 42):
            d.arc((px+delta-42, 38, px+delta+42, 106), 200, 320, fill=(14, 36, 72), width=3)
    d.polygon([(690, 110), (690, 53), (728, 53), (728, 36), (760, 36),
               (760, 53), (801, 53), (801, 108)], fill=(16, 32, 56))
    # Haitian flag motif and section header.
    d.rectangle((790, 35, 826, 46), fill=(20, 73, 228))
    d.rectangle((790, 46, 826, 57), fill=(213, 27, 54))
    d.rectangle((801, 41, 814, 50), fill=white)
    d.text((843, 34), "THE 509", font=font(18, True), fill=(171, 191, 221))

    # Avatar with a neon bevel border.
    d.rounded_rectangle((32, 63, 223, 254), radius=20, fill=(2, 25, 65), outline=blue, width=5)
    try:
        ava = Image.open(BytesIO(avatar_bytes)).convert("RGB").resize((175, 175))
        mask = Image.new("L", (175, 175), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 174, 174), radius=16, fill=255)
        img.paste(ava, (40, 71), mask)
    except (OSError, ValueError, TypeError):
        d.text((107, 131), "?", fill=white, font=font(51, True))
    d = ImageDraw.Draw(img)
    display = display_name[:23]
    name_font = font(31, True)
    d.text((252, 49), display, fill=white, font=name_font)
    d.text((967, 51), f"#{placement}", fill=white, font=font(32, True), anchor="ra")

    def load_rank_badge_asset(rank_number, size):
        """Load an exact asset when present; otherwise draw the 509-style badge."""
        path = os.path.join(RANK_BADGE_ASSET_DIR, f"rank_{rank_number}.png")
        try:
            badge = Image.open(path).convert("RGBA")
            badge.thumbnail((size, size), Image.Resampling.LANCZOS)
            return badge
        except (OSError, ValueError):
            pass

        palette = [
            ((207, 111, 59), (248, 53, 48)),
            ((210, 229, 255), (18, 116, 255)),
            ((158, 214, 255), (10, 128, 255)),
            ((222, 235, 255), (33, 120, 255)),
            ((190, 85, 255), (255, 46, 150)),
            ((255, 191, 76), (255, 87, 33)),
            ((126, 213, 255), (31, 111, 255)),
            ((255, 189, 71), (255, 43, 47)),
        ]
        primary, secondary = palette[rank_number - 1]
        S = 180
        badge = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        glow_layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        gd2 = ImageDraw.Draw(glow_layer)
        gd2.ellipse((21, 31, 159, 169), fill=primary + (75,))
        gd2.ellipse((52, 50, 174, 157), fill=secondary + (55,))
        glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(20))
        badge = Image.alpha_composite(badge, glow_layer)
        bd = ImageDraw.Draw(badge)

        # Crown silhouette.
        crown = [(49, 48), (59, 31), (73, 43), (89, 20), (102, 43),
                 (119, 31), (129, 48), (118, 57), (60, 57)]
        bd.polygon(crown, fill=(246, 250, 255, 255))
        bd.line(crown + [crown[0]], fill=primary + (255,), width=4, joint="curve")
        for cx, cy in ((59,31),(89,20),(119,31)):
            bd.ellipse((cx-4, cy-4, cx+4, cy+4), fill=secondary + (255,))

        # Multi-layer metallic shield.
        outer = [(90, 48), (145, 69), (139, 132), (90, 165), (41, 132), (35, 69)]
        middle = [(90, 57), (135, 75), (130, 124), (90, 151), (50, 124), (45, 75)]
        inner = [(90, 67), (124, 81), (120, 116), (90, 138), (60, 116), (56, 81)]
        bd.polygon(outer, fill=(5, 10, 25, 255))
        bd.line(outer + [outer[0]], fill=secondary + (255,), width=8, joint="curve")
        bd.line([(38, 72), (90, 51), (142, 72)], fill=primary + (255,), width=5)
        bd.polygon(middle, fill=(24, 31, 52, 255))
        bd.line(middle + [middle[0]], fill=primary + (255,), width=6, joint="curve")
        bd.polygon(inner, fill=(12, 16, 29, 255))
        bd.line(inner + [inner[0]], fill=(230, 239, 255, 255), width=4, joint="curve")

        # Blue-left / red-right 509 accent shards.
        bd.polygon([(35, 78), (55, 69), (51, 119), (38, 129)], fill=(10, 105, 255, 230))
        bd.polygon([(145, 78), (125, 69), (129, 119), (142, 129)], fill=(255, 35, 54, 230))

        # Rank number with dark stroke for the game-badge look.
        num_font = font(61, True)
        text_value = str(rank_number)
        tb = bd.textbbox((0, 0), text_value, font=num_font, stroke_width=3)
        tw, th = tb[2]-tb[0], tb[3]-tb[1]
        bd.text((90 - tw/2, 96 - th/2), text_value, font=num_font,
                fill=(245, 248, 255, 255), stroke_width=5,
                stroke_fill=(0, 0, 0, 255))

        badge.thumbnail((size, size), Image.Resampling.LANCZOS)
        return badge

    # Large badge = actual XP rank.
    current_badge = load_rank_badge_asset(number, 132)
    if current_badge:
        img.alpha_composite(current_badge, (235, 104))
        d = ImageDraw.Draw(img)
    else:
        # Safe fallback if an image asset is missing.
        bx, by = 301, 174
        shade = [
            (184, 101, 55), (180, 205, 235), (88, 181, 255), (57, 137, 255),
            (176, 82, 255), (247, 180, 64), (83, 190, 255), (255, 62, 74)
        ][number - 1]
        outline = [(bx, by-56), (bx+48, by-32), (bx+43, by+23),
                   (bx, by+55), (bx-43, by+23), (bx-48, by-32)]
        d.polygon(outline, fill=(8, 16, 37))
        d.line(outline + [outline[0]], fill=shade, width=7, joint="curve")
        d.text((bx, by-16), str(number), font=font(38, True), fill=white, anchor="mm")

    # Small badge = the unlocked rank badge the member chose to equip.
    equipped_badge = load_rank_badge_asset(equipped_number, 58)
    if equipped_badge:
        name_box = d.textbbox((252, 49), display, font=name_font)
        equip_x = min(name_box[2] + 14, 625)
        img.alpha_composite(equipped_badge, (equip_x, 35))
        d = ImageDraw.Draw(img)
        d.text((equip_x + 29, 91), "EQUIPPED", font=font(9, True),
               fill=(160, 180, 215), anchor="ma")
    d.text((370, 119), "RANK", fill=(151, 168, 199), font=font(20, True))
    d.text((370, 149), name.upper(), fill=white, font=font(29 if len(name)<14 else 23, True))

    # XP bar and numerical progression.
    d.text((710, 119), "XP", fill=(79, 165, 255), font=font(19, True))
    denom = following[1] if following else xp
    d.text((710, 146), f"{xp:,} / {denom:,}" if following else f"{xp:,} / MAX",
           fill=white, font=font(19, True))
    left, top, right, bottom = 710, 186, 988, 211
    d.rounded_rectangle((left, top, right, bottom), radius=12, fill=(44, 56, 81))
    ratio = min(1, max(0, (xp-floor)/(following[1]-floor))) if following else 1
    filled = int((right-left)*ratio)
    if filled:
        d.rounded_rectangle((left, top, left+filled, bottom), radius=min(12,filled//2), fill=red if number==8 else blue)
    d.text((988, 220), f"{ratio*100:.0f}%", fill=(221, 229, 243), font=font(15, True), anchor="ra")

    # Footer metadata mirrors the intended 509 rank-card layout.
    d.line((33, 282, W-33, 282), fill=(53, 67, 98), width=2)
    d.text((44, 297), f"{message_count:,} MESSAGES", fill=white, font=font(18, True))
    d.text((365, 297), f"SERVER RANK  #{placement}", fill=(154, 181, 225), font=font(18, True))
    d.text((700, 297), f"JOINED {joined_label.upper()}", fill=(221, 229, 243), font=font(17, True))
    output = BytesIO()
    img.convert("RGB").save(output, format="PNG")
    output.seek(0)
    return output


@bot.command(name="rank")
@commands.cooldown(1, 5, per_user)
async def rank_command(ctx, member: nextcord.Member = None):
    if not ctx.guild:
        return
    member = member or ctx.author
    scores = xp_scores.get(str(ctx.guild.id), {})
    xp = max(0, int(scores.get(str(member.id), 0)))
    placement = 1 + sum(int(score) > xp for score in scores.values())
    try:
        avatar_bytes = await member.display_avatar.read()
        count = int(message_counts.get(str(ctx.guild.id), {}).get(str(member.id), 0))
        joined_label = member.joined_at.strftime("%b %Y") if member.joined_at else "Unknown"
        equipped = equipped_rank_number(ctx.guild.id, member.id, xp)
        card = await asyncio.to_thread(
            draw_rank_card, member.display_name, avatar_bytes, xp, placement, count, joined_label, equipped
        )
        await ctx.send(
            content=f"**Badges:** {format_badges(ctx.guild.id, member.id)}",
            file=nextcord.File(card, filename="sidebot-rank.png"),
            allowed_mentions=nextcord.AllowedMentions.none(),
        )
    except (nextcord.DiscordException, OSError, ValueError) as exc:
        print(f"[rank card] Failed: {exc}")
        name, _, _ = rank_for_xp(xp)
        await ctx.send(f"**{member.display_name}** | {name} | {xp:,} XP | Server rank #{placement}",
                       allowed_mentions=nextcord.AllowedMentions.none())


@bot.command(name="leaderboard", aliases=["top"])
async def leaderboard_command(ctx):
    if not ctx.guild:
        return
    scores = xp_scores.get(str(ctx.guild.id), {})
    top = sorted(((uid, int(xp)) for uid, xp in scores.items()), key=lambda x: x[1], reverse=True)[:10]
    if not top:
        await ctx.send("No points earned in this server yet.")
        return
    lines = []
    for position, (uid, xp) in enumerate(top, 1):
        member = ctx.guild.get_member(int(uid))
        label = member.display_name if member else f"Member {uid}"
        lines.append(f"{position}. {nextcord.utils.escape_markdown(label)}: {xp} XP ({rank_for_xp(xp)[0]})")
    await ctx.send("**SideBot Leaderboard**\n" + "\n".join(lines), allowed_mentions=nextcord.AllowedMentions.none())


@bot.command(name="ranks")
async def ranks_command(ctx):
    if not ctx.guild:
        return
    await ctx.send("**SideBot Ranks**\n" + "\n".join(f"**{name}**: {xp} XP" for name, xp, _ in XP_RANKS))


@tasks.loop(minutes=15)
@resilient
async def rank_role_monitor():
    """Reconcile XP rank roles, including after manual role edits or restarts."""
    for guild in bot.guilds:
        if not guild.me.guild_permissions.manage_roles:
            continue
        try:
            roles = await ensure_rank_roles(guild)
            if len(roles) != len(XP_RANKS):
                continue
            badge_roles = existing_rank_badge_roles(guild)
            for user_id, earned in list(xp_scores.get(str(guild.id), {}).items()):
                member = guild.get_member(int(user_id))
                if member and not member.bot:
                    earned_xp = max(0, int(earned))
                    expected = roles.get(rank_for_xp(earned_xp)[0])
                    existing = [role for role in member.roles if role in roles.values()]
                    if expected and (expected not in existing or len(existing) != 1):
                        await apply_rank_role(member, earned_xp)
                    elif badge_roles:
                        await sync_member_rank_badge_role(member, earned_xp, badge_roles)
        except (nextcord.DiscordException, ValueError, TypeError) as exc:
            print(f"Rank role monitor error in {guild.name}: {exc}")


@rank_role_monitor.before_loop
async def wait_for_rank_role_monitor():
    await bot.wait_until_ready()


@bot.command(name="setupranks")
@commands.has_permissions(manage_roles=True)
async def setup_ranks_command(ctx):
    if not ctx.guild:
        return
    roles = await ensure_rank_roles(ctx.guild)
    # Existing members may have XP from before role creation.
    await ctx.send(f"Configured {len(roles)}/{len(XP_RANKS)} rank roles. Use `bot rank` to view progress.")


@bot.group(name="rankicons", invoke_without_command=True)
async def rank_icons_group(ctx):
    """Show native Discord rank-icon status."""
    if not ctx.guild:
        return
    roles = existing_rank_badge_roles(ctx.guild)
    enabled = guild_supports_role_icons(ctx.guild)
    icon_count = sum(1 for role in roles.values() if role.icon)
    await ctx.send(
        "**509 Native Rank Icons**\n"
        f"Discord role-icon support: **{'Yes' if enabled else 'No'}**\n"
        f"Boost tier: **{getattr(ctx.guild, 'premium_tier', 0)}**\n"
        f"Badge roles: **{len(roles)}/8** | icons set: **{icon_count}/8**\n"
        "Members use `/equipbadge` or `509 equipbadge NUMBER`.\n"
        "Admins: `509 rankicons setup` to create/refresh the 8 native icon roles.\n"
        "Discord only shows one role icon beside a username: the highest role that has an icon."
    )


@rank_icons_group.command(name="setup", aliases=["sync", "refresh"])
@commands.has_permissions(manage_roles=True)
@commands.bot_has_permissions(manage_roles=True)
async def rank_icons_setup(ctx):
    """Create/refresh the exact 509 badge roles and sync member selections."""
    if not ctx.guild:
        return
    if not guild_supports_role_icons(ctx.guild):
        await ctx.send(
            "❌ This server does not currently have Discord role icons. "
            "Discord requires **Server Boost Level 2** for custom role icons. "
            "Your SideBot profile-card badges still work without boosts."
        )
        return
    roles, error = await ensure_rank_badge_roles(ctx.guild, refresh_icons=True)
    synced = await sync_all_rank_badge_roles(ctx.guild, roles)
    message = (
        f"✅ Native 509 rank icons configured: **{len(roles)}/8** badge roles.\n"
        f"Synced equipped badges for **{synced}** members.\n"
        "Members can now use `/equipbadge` and their selected unlocked badge can appear "
        "beside their Discord username in this server."
    )
    if error:
        message += f"\n⚠️ Some icons could not be configured: {error}"
    message += (
        "\n\nIf a member sees a different icon, another higher Discord role with an icon "
        "is overriding the SideBot badge."
    )
    await ctx.send(message)


def contains_discord_server_invite(text):
    """Recognize Discord server invitation URLs, not OAuth application URLs."""
    return bool(re.search(
        r"https?://(?:www\.)?(?:discord\.gg/|discord(?:app)?\.com/invite/)[A-Za-z0-9-]+",
        text, flags=re.IGNORECASE,
    ))



# Original 509 resource shortcuts. Keep the supplied copy and remove command
# triggers; {silent} means no extra Dyno/internal acknowledgment.
RESOURCE_SHORTCUT_TEXT = {
    "anime": """🇭🇹 **THE 509 — ANIME**
🍥 Looking for anime?
▶️ Watch here:
https://fmhy.net/video#anime-streaming
📺 Drop recommendations in #anime-movies

1. Open the **Anime** section on FMHY.
2. Scroll through the available anime website options.
3. Choose whichever site you prefer.
4. Search for the anime you want to watch on that site.
5. If one option is unavailable, go back and try another listed source.

⚠️ **Stick to legal services available in your region, and avoid suspicious pop-ups, downloads, or requests for personal information.**""",
    "movie": """🇭🇹 **THE 509 — MOVIES**
🍥 Looking for movies?
▶️ Watch here:
https://fmhy.net/video#stream-aggregators
📺 Drop recommendations in #anime-movies

1. Open the **Stream Aggregators** section.
2. Scroll through the available movie and TV website options.
3. Choose whichever service you prefer.
4. Search for the movie or show you want.
5. If one option is unavailable, go back and try another listed source.

⚠️ **Use legal services available in your region, and avoid suspicious pop-ups, downloads, or requests for personal information.**""",
    "football": """🇭🇹 **THE 509 — FOOTBALL**
⚽ Game day?
▶️ Watch here:
https://fmhy.net/video#live-sports
🗣️ Talk about the match in #Lakay

1. Open the **Live Sports** page.
2. Scroll through the available website options.
3. Choose whichever service or link you prefer.
4. If one option does not work, go back and try another listed option.
5. Use the search feature on the site if you're looking for a specific sport or event.

⚠️ **Only use services that are legal in your location, and be careful with unfamiliar ads, pop-ups, downloads, or requests for personal information.**""",
    "website": """🌐 **How to Use FMHY**

1. Go to **fmhy.net**
2. Use the 🔎 **Search** button at the top if you already know what you're looking for.
3. Otherwise, scroll through the categories:
   - 🎬 **Streaming** — movies, shows and other video resources
   - 🍥 **Anime** — search “anime” to find anime-related resources
   - ⚽ **Sports** — search “sports” or the sport you're looking for
   - 🎮 **Gaming** — gaming-related resources
   - 📚 **Reading** — manga, comics, books and more
4. Open the section you want and choose one of the listed resources.
5. If you're confused, open the **Beginners Guide** on the homepage.

⚠️ **Use trusted/legal sources and be careful with unfamiliar links, pop-ups, downloads, and ads.**""",
}

async def handle_509_resource_shortcut(message):
    if not message.guild:
        return False
    match = re.fullmatch(r"509\s*(anime|movie|movies|website|football)", message.content.strip(), flags=re.I)
    if not match:
        return False
    category = match.group(1).casefold()
    if category == "movies":
        category = "movie"
    try:
        await message.delete()
    except nextcord.DiscordException:
        pass
    await message.channel.send(
        RESOURCE_SHORTCUT_TEXT[category],
        allowed_mentions=nextcord.AllowedMentions.none(),
    )
    return True

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # One-time Vault access: request a random code in DM or the server.
    vault_text = message.content.strip()
    if vault_text.casefold() == "509vault":
        if message.guild:
            try:
                await message.delete()
            except nextcord.DiscordException:
                pass
            ok, result = await issue_vault_code(message.author, message.guild)
            if not ok:
                try:
                    await message.author.send(result)
                except nextcord.DiscordException:
                    await message.channel.send(result, delete_after=5)
            return
        eligible = []
        for guild in bot.guilds:
            if not _vault_channel_ready(guild):
                continue
            member = guild.get_member(message.author.id)
            if member is None:
                try:
                    member = await guild.fetch_member(message.author.id)
                except nextcord.DiscordException:
                    continue
            if member:
                eligible.append(guild)
        if len(eligible) != 1:
            await message.channel.send(
                "Vault server unavailable or ambiguous. Type 509vault in the server channel to choose it."
            )
            return
        _, result = await issue_vault_code(message.author, eligible[0])
        if result.startswith("I couldn't"):
            await message.channel.send(result)
        return

    # Recognize a 6-digit access code only when issued to this member in this server.
    if message.guild and re.fullmatch(r"\d{6}", vault_text):
        from time import monotonic
        key = (message.guild.id, message.author.id)
        issued = vault_one_time_codes.get(key)
        if issued and issued[0] == vault_text:
            # A match is consumed immediately; other people's digits are not Vault commands.
            vault_one_time_codes.pop(key, None)
            try:
                await message.delete()
            except nextcord.DiscordException:
                try:
                    await message.author.send("SideBot needs Manage Messages to clear Vault codes safely. Access was not granted.")
                except nextcord.DiscordException:
                    pass
                return
            if issued[1] < monotonic():
                confirmation = "⌛ Vault code expired. Send 509vault to request another."
            else:
                member = message.guild.get_member(message.author.id)
                entry = vault_data.get(str(message.guild.id), {})
                role = message.guild.get_role(int(entry.get("role_id", 0))) if entry else None
                channel = message.guild.get_channel(int(entry.get("channel_id", 0))) if entry else None
                if not member or not role or not isinstance(channel, nextcord.VoiceChannel) or role >= message.guild.me.top_role:
                    confirmation = "Vault setup is invalid. Contact a server administrator."
                else:
                    try:
                        await member.add_roles(role, reason="Single-use Vault access code")
                        previous = vault_pending.pop(key, None)
                        if previous and previous.get("task") and not previous["task"].done():
                            previous["task"].cancel()
                        vault_pending[key] = {"joined": False, "task": asyncio.create_task(
                            _vault_expire_if_unused(message.guild.id, message.author.id)
                        )}
                        confirmation = f"🔓 {member.mention}, access granted to **{channel.name}**. Join within 5 minutes."
                    except nextcord.DiscordException as exc:
                        confirmation = f"Couldn't grant Vault access: {exc}"
            await message.channel.send(confirmation, delete_after=5)
            return

    if await handle_509_resource_shortcut(message):
        return

    if message.guild and await handle_custom_trigger(message):
        return

    if message.content.strip().casefold() in (
        "bot kreyol pale", "sidebot kreyol pale", "bobot kreyol pale", "side bot kreyol pale"
    ):
        await message.reply("kreyol konprann")
        return

    if message.guild:
        record_message_count(message)
        await grant_message_xp(message)
        if (channel_key(message.channel.name) in SOCIAL_CHANNEL_KEYS
                and strip_text_prefix(message.content) is None):
            explicit = bool(extract_social_links(message.content))
            links = store_social_links(message.guild.id, message.author.id,
                                       discover_social_profiles(message.content), explicit)
            if links:
                add_event(f"Saved social profiles for {message.author.display_name}: {', '.join(links)}")
                # A link guessed from a bare handle is a candidate, not a verified account.
                heading = ("**Saved your profile link(s):**" if explicit else
                           "**Saved possible links for that username (not verified):**")
                lines = [f"**{p.title()}:** {url}" for p, url in links.items()]
                await message.reply(
                    heading + "\n" + "\n".join(lines) +
                    "\nI'll alert the server when you go live on YouTube, Twitch or TikTok. "
                    "Wrong account? Post the full link, or use `bot unlink PLATFORM`.",
                    allowed_mentions=nextcord.AllowedMentions.none(),
                )
                return
        answer = social_query(message)
        if answer is not None:
            await message.reply(answer, allowed_mentions=nextcord.AllowedMentions.none())
            return

    if not message.guild:
        await handle_direct_message(message)
        return

    text = message.content.strip()
    mentioned = bot.user in message.mentions and not message.mention_everyone
    if mentioned:
        text = re.sub(rf"<@!?{bot.user.id}>", "", text).strip()
        prompt = strip_text_prefix(text) or text
    else:
        wake = re.match(r"^(?:509|side bot|sidebot|bobot|bot)(?:\s+(.*))?$", text, flags=re.I | re.S)
        if wake is None:
            if text.startswith("!"):
                await bot.process_commands(message)
            else:
                await greet_unprompted(message, text)
            return
        prompt = (wake.group(1) or "").strip()

    if not prompt:
        await message.reply("I'm here! Ask me something, or try `bot help`.")
        return
    if prompt.casefold().startswith("kiye la"):
        await send_online_members(message)
        return
    if normalize_text(prompt).startswith(CREOLE_HELP_TRIGGERS):
        await message.channel.send(CREOLE_HELP)
        return

    # 1. commands   2. canned casual replies   3. AI
    ctx = await bot.get_context(message)
    if is_real_command(ctx):
        await bot.invoke(ctx)
        return
    casual = casual_match(prompt)
    if casual:
        await send_casual(message, casual)
        return
    await answer_with_ai(message, prompt)


async def greet_unprompted(message, text):
    """Answer "sak pase" and "gg" without a mention, at most once per 10 s per channel."""
    norm = normalize_text(text)
    if norm not in UNPROMPTED_CASUAL:
        return
    now = time.monotonic()
    if now - _unprompted_last.get(message.channel.id, float("-inf")) < UNPROMPTED_COOLDOWN_SECONDS:
        return
    _unprompted_last[message.channel.id] = now
    await message.reply(random.choice(casual_responses[norm]), mention_author=False)


async def send_online_members(message):
    """List who is online. Rendered as mentions, but nobody gets pinged."""
    # Threads have no member permissions list, so use their parent channel.
    channel = getattr(message.channel, "parent", None) or message.channel
    online = [m.mention for m in channel.members
              if m.status != nextcord.Status.offline and not m.bot]
    if not online:
        await message.channel.send("Nobody else looks online right now.")
        return
    more = f" and {len(online) - 50} more" if len(online) > 50 else ""
    await message.channel.send(
        f"🟢 **Online ({len(online)}):** " + " ".join(online[:50]) + more,
        allowed_mentions=nextcord.AllowedMentions.none(),
    )


async def handle_direct_message(message):
    """DM order: commands, onboarding, invite, canned replies, then AI."""
    text = message.content.strip()
    if not text:
        return
    if text.casefold() in ("509 onboarding", "509 start onboarding", "restart onboarding"):
        guild = next((g for g in sorted(bot.guilds, key=lambda g: not is_home_guild(g))
                      if g.get_member(message.author.id)), None)
        if guild is None:
            await message.channel.send("I couldn't find your server membership.")
            return
        onboarding_state[message.author.id] = {
            "step": "nickname", "data": {}, "guild_id": guild.id, "started": time.time(),
        }
        save_onboarding_state()
        await message.channel.send("What's your nickname? / Kijan w vle nou rele w nan server a?")
        return

    # Commands come before onboarding. Otherwise a password command sent during
    # onboarding would be stored as a nickname and posted to #member-info.
    ctx = await bot.get_context(message)
    if is_real_command(ctx):
        root = ctx.command.root_parent or ctx.command
        if root.name in DM_COMMANDS:
            await bot.invoke(ctx)
        else:
            await message.channel.send(f"`{root.name}` only works in the server, not in DMs. 🎮")
        return
    if onboarding_active(message.author.id):
        await handle_onboarding(message)
        return
    if contains_discord_server_invite(text):
        await message.channel.send("I can't join through a server invite.\n" + invite_text())
        return
    prompt = strip_text_prefix(text) or text
    casual = casual_match(prompt)
    if casual:
        await send_casual(message, casual)
        return
    await answer_with_ai(message, prompt)


CREOLE_HELP_TRIGGERS = tuple(
    f"{start} {who} {verb}"
    for start in ("saw", "sa", "kisa", "ki sa") for who in ("w", "ou")
    for verb in ("itil", "util", "fe", "ka fe")
) + ("saw util", "saw itil", "saw ka fe")
CREOLE_HELP = (
    "**Kijan pou itilize SideBot**\n"
    "`bot rank`: wè nivo ak XP ou\n"
    "`bot leaderboard`: 10 premye manm yo\n"
    "`bot kiye la`: ki moun ki sou liy\n"
    "`bot whoslive`: ki moun ki ap fè live\n"
    "`bot links`: anime, fim, foutbòl ak lòt lyen\n"
    "`bot create poll A | B | C`: fè yon sondaj\n"
    "`@SideBot kesyon ou`: pale avè m, an kreyòl si w vle\n"
    "`bot help`: tout kòmand yo"
)


class QuietLogger:
    """yt-dlp prints every offline channel as an error otherwise."""
    def debug(self, _message): pass
    def info(self, _message): pass
    def warning(self, _message): pass
    def error(self, _message): pass


# yt-dlp reports an offline channel by raising. Treating that as "unknown" kept
# the first alert marked active forever, so later streams were never announced.
OFFLINE_ERRORS = re.compile(
    r"not currently live|is offline|does not exist|HTTP Error 404|will begin in|premieres in", re.I)


def check_public_live_page(platform, profile_url):
    """Check a public broadcaster page without API credentials.

    yt-dlp extracts website metadata without downloading the video. An error
    means UNKNOWN, not offline; only positive live_status triggers an alert.
    """
    from urllib.parse import urlsplit, urlunsplit
    import yt_dlp
    parsed = urlsplit(profile_url)
    if parsed.scheme not in ("http", "https"):
        return None
    path = parsed.path.rstrip("/")
    if platform == "youtube":
        if "/watch" in path or path.startswith("/live/"):
            target = profile_url
        else:
            target = urlunsplit((parsed.scheme, parsed.netloc, path + "/live", "", ""))
    elif platform == "twitch":
        target = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    elif platform == "tiktok":
        target = urlunsplit(("https", "www.tiktok.com", path if path.endswith("/live") else path + "/live", "", ""))
    else:
        return None
    try:
        with yt_dlp.YoutubeDL({
            "quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": False, "ignoreerrors": False,
            "socket_timeout": 12, "retries": 0, "playlistend": 1,
            "logger": QuietLogger(),
        }) as extractor:
            info = extractor.extract_info(target, download=False)
        if not isinstance(info, dict):
            return None
        if info.get("_type") == "playlist":
            entries = info.get("entries") or []
            info = next((entry for entry in entries if isinstance(entry, dict) and entry.get("live_status") == "is_live"), {})
        if info.get("live_status") == "is_live" or info.get("is_live") is True:
            link = info.get("webpage_url") or target
            return (True, link)
        if info.get("live_status") in ("not_live", "was_live", "post_live", "is_upcoming"):
            return (False, None)
        return None
    except Exception as exc:
        if OFFLINE_ERRORS.search(str(exc)):
            return (False, None)
        print(f"[live] {platform} check unavailable: {type(exc).__name__}")
        return None


def profile_username(platform, url):
    from urllib.parse import urlsplit
    parts = urlsplit(url).path.strip("/").split("/")
    if not parts:
        return None
    if platform == "tiktok":
        return parts[0].lstrip("@")
    if platform == "twitch":
        return parts[0]
    return None


LIVE_CHANNEL_NAMES = ("live-notifications", "live-notification", "notifications", "notification",
                      "live-alerts", "live")
_live_channel_warned = set()


def live_channel(guild):
    channel = find_text_channel(guild, *LIVE_CHANNEL_NAMES)
    return channel if channel and channel.permissions_for(guild.me).send_messages else None


async def notify_live(guild, name, platform, link):
    channel = live_channel(guild)
    if not channel:
        return False
    try:
        await channel.send(
            f"🔴 Hey, **{nextcord.utils.escape_markdown(name)}** is live on **{platform.title()}**!\n{link}",
            allowed_mentions=nextcord.AllowedMentions.none(),
        )
        return True
    except nextcord.DiscordException as exc:
        print(f"Could not notify {guild.name}: {exc}")
        return False


def live_targets(guild):
    """(identity, display name, platform, url) for every account tracked in a server."""
    targets = []
    if is_home_guild(guild):
        # tiktok_users.txt and twitch_users.txt belong to The 509.
        targets += [(f"twitch:{u.lower()}", u, "twitch", f"https://www.twitch.tv/{u}")
                    for u in sorted(bot.twitch_usernames)]
        targets += [(f"tiktok:{u.lower()}", u, "tiktok", f"https://www.tiktok.com/@{u}/live")
                    for u in sorted(bot.tiktok_usernames)]
    for user_id, links in social_links.get(str(guild.id), {}).items():
        member = guild.get_member(int(user_id))
        if member is None:
            continue  # left the server
        for platform in ("twitch", "tiktok", "youtube"):
            if links.get(platform):
                targets.append((f"{platform}:member:{user_id}", member.display_name, platform, links[platform]))
    return targets


def check_live(platform, url):
    """(True, link) live, (False, None) offline, None unknown. Blocking."""
    if platform == "tiktok":
        username = profile_username("tiktok", url)
        return check_tiktok_live(username) if username else None
    return check_public_live_page(platform, url)


async def check_targets(targets):
    """Check accounts a few at a time without blocking Discord."""
    gate = asyncio.Semaphore(3)

    async def one(target):
        async with gate:
            return target, await asyncio.to_thread(check_live, target[2], target[3])
    return await asyncio.gather(*(one(target) for target in targets))


_offline_streak = {}
OFFLINE_CHECKS_TO_CLEAR = 2  # one failed read must not cause a duplicate alert


@tasks.loop(minutes=10)
@resilient
async def check_live_status():
    global last_check_time
    counts = {"live": 0, "offline": 0, "unknown": 0}
    seen = set()
    for guild in bot.guilds:
        targets = live_targets(guild)
        if targets and not live_channel(guild):
            if guild.id not in _live_channel_warned:
                _live_channel_warned.add(guild.id)
                print(f"[live] {guild.name}: create a #live-notifications channel to get alerts")
        for (identity, name, platform, _), result in await check_targets(targets):
            key = f"{guild.id}:{identity}"
            seen.add(key)
            if result is None:
                counts["unknown"] += 1
                continue
            is_live, link = result
            if not is_live:
                counts["offline"] += 1
                _offline_streak[key] = _offline_streak.get(key, 0) + 1
                if key in announced_live_sessions and _offline_streak[key] >= OFFLINE_CHECKS_TO_CLEAR:
                    announced_live_sessions.discard(key)
                    save_announced_sessions()
                    add_event(f"{name} went offline on {platform}")
                continue
            counts["live"] += 1
            _offline_streak.pop(key, None)
            if key not in announced_live_sessions and await notify_live(guild, name, platform, link):
                announced_live_sessions.add(key)
                save_announced_sessions()
                add_event(f"{name} live on {platform} in {guild.name}")
    # Forget accounts nobody tracks anymore, only for servers we can see.
    connected = {str(guild.id) for guild in bot.guilds}
    stale = {key for key in announced_live_sessions - seen if key.split(":", 1)[0] in connected}
    if stale:
        announced_live_sessions.difference_update(stale)
        save_announced_sessions()
    last_check_time = datetime.now().strftime("%H:%M:%S")
    print(f"[live] checked {sum(counts.values())}: {counts}")


@check_live_status.before_loop
async def check_live_status_ready():
    await bot.wait_until_ready()


def check_tiktok_live(username):
    """
    Detect TikTok live status via SSR content markers.
    TikTok does NOT redirect /live when offline — the URL and HTTP status are
    identical whether the user is streaming or not. The only reliable signal is
    the server-rendered JSON embedded in the page, which only contains live-room
    data when an actual stream is running.
    """
    url = f"https://www.tiktok.com/@{username}/live"
    try:
        response = requests.get(
            url,
            timeout=10,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            },
            allow_redirects=True,
        )
        if response.status_code != 200:
            return None

        text = response.text
        # TikTok embeds liveRoomStatus in the SSR JSON on every /live page.
        # 0 = not streaming. Any non-zero value means the room is active.
        # TikTok uses both plain and JSON-escaped status markers depending on the page.
        match = re.search(r'(?:\\"|")liveRoomStatus(?:\\"|")\s*:\s*(\d+)', text)
        if not match:
            return check_public_live_page("tiktok", url)
        status = int(match.group(1))
        is_live = status not in (0, 4)  # 4 = the stream has finished
        return (True, url) if is_live else (False, None)
    except Exception as e:
        print(f"[live] tiktok check unavailable: {type(e).__name__}")
        return None

@bot.command(name="ping")
@commands.cooldown(1, 10, per_user)
async def ping(ctx):
    """Check Discord gateway latency and monitoring status."""
    latency = round(bot.latency * 1000)
    monitor = "active" if check_live_status.is_running() else "inactive"
    note = "" if not ctx.guild or live_channel(ctx.guild) else " (no #live-notifications channel here, so no alerts)"
    await ctx.send(f"🏓 Pong! {latency} ms | Live monitor: {monitor}{note}")


@bot.command(name="clean", aliases=["clear"])
@commands.has_permissions(manage_messages=True)
@commands.bot_has_permissions(manage_messages=True, read_message_history=True)
async def clean(ctx, amount: int = 50):
    """Delete N preceding non-pinned messages plus the invocation and notice."""
    if not 1 <= amount <= 100:
        await ctx.send("Choose a number between 1 and 100.", delete_after=5)
        return
    if not ctx.guild:
        await ctx.send("Use this command in a server channel.", delete_after=5)
        return

    try:
        # Fetch before deleting the invocation. Pinned messages never count.
        previous = []
        async for message in ctx.channel.history(limit=None, before=ctx.message):
            if message.pinned:
                continue
            previous.append(message)
            if len(previous) == amount:
                break

        deleted = 0
        if len(previous) == 1:
            await previous[0].delete()
            deleted = 1
        elif previous:
            try:
                # Discord bulk deletion supports only messages newer than 14 days.
                await ctx.channel.delete_messages(previous)
                deleted = len(previous)
            except nextcord.DiscordException as bulk_error:
                print(f"[clear] Bulk delete failed, retrying individually: {bulk_error}")
                for target in previous:
                    try:
                        await target.delete()
                        deleted += 1
                    except nextcord.NotFound:
                        deleted += 1  # Already removed by concurrent moderation.
                    except nextcord.DiscordException as exc:
                        print(f"[clear] Could not delete message {target.id}: {exc}")

        # Delete the command only after the cleanup attempt.
        try:
            await ctx.message.delete()
        except nextcord.DiscordException as exc:
            print(f"[clear] Could not delete invocation: {exc}")

        print(f"[clear] {ctx.guild.id}/{ctx.channel.id}: requested={amount}, deleted={deleted}")
        if deleted < len(previous):
            await ctx.send(
                f"⚠️ Cleared {deleted}/{len(previous)} selected messages. Check SideBot's Manage Messages permission.",
                delete_after=10,
            )
        else:
            await ctx.send(f"✅ Cleared {deleted} previous messages.", delete_after=3)
    except nextcord.DiscordException as exc:
        print(f"[clear] Discord error: {type(exc).__name__}: {exc}")
        await ctx.send(
            "⚠️ Couldn't clear messages. Give SideBot Manage Messages and Read Message History in this channel.",
            delete_after=10,
        )
    except Exception as exc:
        print(f"[clear] Unexpected error: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        await ctx.send("⚠️ Clear failed. Check the SideBot workflow logs.", delete_after=10)


@clean.error
async def clean_error(ctx, error):
    """Do not silently swallow cleanup permission/argument failures."""
    if isinstance(error, commands.MissingPermissions):
        detail = "You need Manage Messages to use this command."
    elif isinstance(error, commands.BotMissingPermissions):
        detail = "SideBot needs Manage Messages and Read Message History in this channel."
    elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
        detail = "Use `bot clear 5` with a number between 1 and 100."
    else:
        print(f"[clear] Command error: {type(error).__name__}: {error}")
        detail = "Clear failed. Check the SideBot workflow logs."
    await ctx.send(f"⚠️ {detail}", delete_after=10)


# Day-one vault. Secrets are salted hashes; never print plaintext passwords.
DAYONE_FILE = os.path.join(os.path.dirname(__file__), "dayone_access.json")
DAYONE_ROLE = "day-one"
DAYONE_DAY = 86400

def dayone_load():
    try:
        with open(DAYONE_FILE, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return {}

dayone_data = dayone_load()

def dayone_save():
    path = DAYONE_FILE + ".tmp"
    with open(path, "w", encoding="utf-8") as file:
        json.dump(dayone_data, file)
    os.replace(path, DAYONE_FILE)

def dayone_digest(secret, salt):
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", secret.encode(), bytes.fromhex(salt), 260000).hex()

def dayone_entry(guild_id):
    return dayone_data.setdefault(str(guild_id), {"codes": {}, "expires": {}})


@bot.group(name="dayone", invoke_without_command=True)
async def dayone_group(ctx):
    await ctx.send(
        "**day-one access**\n"
        "DM me: `bot dayone verify SERVER_ID PASSWORD`\n"
        "Admins DM me: `bot dayone set SERVER_ID permanent PASSWORD` or "
        "`bot dayone set SERVER_ID temporary PASSWORD`.\n"
        "Admins in the server: `bot dayone setup #secret-channel`."
    )


@dayone_group.command(name="setup")
@commands.has_permissions(manage_roles=True, manage_channels=True)
@commands.bot_has_permissions(manage_roles=True, manage_channels=True)
async def dayone_setup(ctx, channel: nextcord.TextChannel):
    if not ctx.guild:
        return
    role = nextcord.utils.get(ctx.guild.roles, name=DAYONE_ROLE)
    try:
        if role is None:
            role = await ctx.guild.create_role(
                name=DAYONE_ROLE, permissions=nextcord.Permissions.none(),
                reason="Day-one verified access")
        await channel.set_permissions(ctx.guild.default_role, view_channel=False,
                                      reason="Day-one private channel")
        await channel.set_permissions(role, view_channel=True, read_message_history=True,
                                      reason="Day-one verified access")
        await ctx.send(f"Secured {channel.mention} for **day-one** members. Set a code via DM.")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Setup failed: {exc}")


@dayone_group.command(name="set")
async def dayone_set(ctx, guild_id: int, kind: str, *, password: str):
    if ctx.guild:
        # prepare_command_output already deleted the public message.
        try:
            await ctx.author.send("For security, set passwords only in my DMs.")
        except nextcord.DiscordException:
            pass
        return
    guild = bot.get_guild(guild_id)
    if not guild:
        await ctx.send("I am not connected to that server.")
        return
    member = guild.get_member(ctx.author.id)
    if not member or not member.guild_permissions.administrator:
        await ctx.send("Server Administrator permission required.")
        return
    kind = kind.lower()
    if kind not in ("permanent", "temporary") or not 8 <= len(password) <= 128:
        await ctx.send("Use permanent or temporary, with a password between 8 and 128 characters.")
        return
    import secrets
    salt = secrets.token_hex(16)
    entry = dayone_entry(guild.id)
    entry["codes"][kind] = {
        "salt": salt,
        "digest": dayone_digest(password, salt),
        "until": time.time() + DAYONE_DAY if kind == "temporary" else None,
    }
    dayone_save()
    await ctx.send(f"Set **{kind}** code for {guild.name}. "
                   + ("Expires in 24 hours." if kind == "temporary" else "Valid until replaced."))


@dayone_group.command(name="verify")
@commands.cooldown(4, 600, per_user)
async def dayone_verify(ctx, guild_id: int, *, password: str):
    if ctx.guild:
        try:
            await ctx.message.delete()
        except nextcord.DiscordException:
            pass
        try:
            await ctx.author.send("Please verify privately using `bot dayone verify SERVER_ID PASSWORD`.")
        except nextcord.DiscordException:
            pass
        return
    guild = bot.get_guild(guild_id)
    member = guild.get_member(ctx.author.id) if guild else None
    entry = dayone_data.get(str(guild_id))
    if not member or not entry:
        await ctx.send("Server or access code not found.")
        return
    matched = None
    for kind, code in entry.get("codes", {}).items():
        if kind == "temporary" and time.time() > code.get("until", 0):
            continue
        if hmac.compare_digest(dayone_digest(password, code["salt"]), code["digest"]):
            matched = kind
            break
    if matched is None:
        await ctx.send("Invalid or expired password.")
        return
    role = nextcord.utils.get(guild.roles, name=DAYONE_ROLE)
    if not role or role >= guild.me.top_role:
        await ctx.send("Access role is missing or too high in role hierarchy. Ask an admin.")
        return
    try:
        await member.add_roles(role, reason=f"Day-one {matched} code verified")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't grant access: {exc}")
        return
    if matched == "permanent":
        entry.setdefault("expires", {}).pop(str(member.id), None)
        await ctx.send(f"Verified! **day-one** access granted in {guild.name}.")
    else:
        # A previously permanent grant must not be downgraded by a temporary code.
        if str(member.id) not in entry.setdefault("permanent_users", []):
            entry.setdefault("expires", {})[str(member.id)] = time.time() + DAYONE_DAY
        await ctx.send(f"Verified! **day-one** access granted in {guild.name} for 24 hours.")
    if matched == "permanent" and str(member.id) not in entry.setdefault("permanent_users", []):
        entry["permanent_users"].append(str(member.id))
    dayone_save()


@tasks.loop(minutes=5)
@resilient
async def dayone_expiry_check():
    dirty = False
    now = time.time()
    for guild_id, entry in list(dayone_data.items()):
        guild = bot.get_guild(int(guild_id))
        if not guild:
            continue
        role = nextcord.utils.get(guild.roles, name=DAYONE_ROLE)
        for user_id, deadline in list(entry.get("expires", {}).items()):
            if deadline > now:
                continue
            member = guild.get_member(int(user_id))
            if role and member and role in member.roles:
                try:
                    await member.remove_roles(role, reason="24-hour day-one access expired")
                except nextcord.DiscordException as exc:
                    print(f"day-one expiry failed for {user_id}: {exc}")
                    continue
            del entry["expires"][user_id]
            dirty = True
    if dirty:
        dayone_save()


@bot.command(name="badges")
async def badges_command(ctx, member: nextcord.Member = None):
    """Show a member's rank-badge collection and special accolades."""
    if not ctx.guild:
        return
    member = member or ctx.author
    xp = max(0, int(xp_scores.get(str(ctx.guild.id), {}).get(str(member.id), 0)))
    equipped = equipped_rank_number(ctx.guild.id, member.id, xp)
    await ctx.send(
        f"**{nextcord.utils.escape_markdown(member.display_name)} — Badges**\n"
        f"**Equipped rank badge:** {equipped} — {rank_badge_name(equipped)}\n"
        f"**Unlocked rank badges:** {unlocked_rank_badges_text(xp)}\n"
        f"**Special:** {format_badges(ctx.guild.id, member.id)}\n"
        "Use 509 equipbadge NUMBER to equip any rank badge you have unlocked.",
        allowed_mentions=nextcord.AllowedMentions.none(),
    )

@bot.command(name="equipbadge", aliases=["equiprankbadge"])
async def equip_rank_badge_command(ctx, number: int = None):
    """Equip any rank badge the member has already unlocked."""
    if not ctx.guild:
        return
    xp = max(0, int(xp_scores.get(str(ctx.guild.id), {}).get(str(ctx.author.id), 0)))
    current = equipped_rank_number(ctx.guild.id, ctx.author.id, xp)
    if number is None:
        await ctx.send(
            f"Currently equipped: **{current} — {rank_badge_name(current)}**\n"
            f"Unlocked: {unlocked_rank_badges_text(xp)}\n"
            "Usage: 509 equipbadge NUMBER"
        )
        return
    ok, earned = set_equipped_rank_number(ctx.guild.id, ctx.author.id, number, xp)
    if not ok:
        await ctx.send(
            f"🔒 Badge {number} is not unlocked yet. Your highest unlocked badge is "
            f"**{earned} — {rank_badge_name(earned)}**."
        )
        return
    native_synced = await sync_member_rank_badge_role(ctx.author, xp)
    native_note = (
        " It is also synced to your native Discord role icon."
        if native_synced else
        " Your SideBot card is updated. Native Discord display requires an admin to run "
        "`509 rankicons setup` on a Boost Level 2 server."
    )
    await ctx.send(
        f"✅ Equipped rank badge **{number} — {rank_badge_name(number)}**. "
        "It will appear next to your name on your SideBot profile/rank card."
        + native_note
    )

@bot.group(name="badge", invoke_without_command=True)
async def badge_group(ctx):
    if not ctx.guild:
        return
    available = "\n".join(
        f"`{code}` — {emoji} {name}" for code, (emoji, name) in SPECIAL_BADGES.items()
    )
    await ctx.send("**Special 509 badges**\n" + available + "\nAdmins: `509 badge grant @member CODE`")

@badge_group.command(name="grant")
@commands.has_permissions(manage_roles=True)
async def badge_grant(ctx, member: nextcord.Member, code: str):
    code = code.casefold()
    if code not in SPECIAL_BADGES:
        await ctx.send("Unknown badge code. Use `509 badge`.")
        return
    guild_badges = badge_data.setdefault(str(ctx.guild.id), {})
    owned = guild_badges.setdefault(str(member.id), [])
    if code not in owned:
        owned.append(code)
        save_badges()
    emoji, name = SPECIAL_BADGES[code]
    await ctx.send(f"Granted {emoji} **{name}** to {member.display_name}.")

@badge_group.command(name="remove")
@commands.has_permissions(manage_roles=True)
async def badge_remove(ctx, member: nextcord.Member, code: str):
    code = code.casefold()
    owned = badge_data.setdefault(str(ctx.guild.id), {}).setdefault(str(member.id), [])
    if code in owned:
        owned.remove(code)
        save_badges()
    await ctx.send(f"Removed badge `{code}` from {member.display_name} if they had it.")

@bot.group(name="vault", invoke_without_command=True)
async def vault_group(ctx):
    await ctx.send(
        "**The 509 Vault**\n"
        "Admins in server: `509 vault setup #voice-channel`\n"
        "Admins in my DMs: `509 vault set SERVER_ID YOUR_SECRET_CODE`\n"
        "Members send **509vault** in the server or my DMs to receive a six-digit code. Send the code in any server channel within 5 minutes; it works once."
    )

@vault_group.command(name="setup")
@commands.has_permissions(manage_roles=True, manage_channels=True)
@commands.bot_has_permissions(manage_roles=True, manage_channels=True)
async def vault_setup(ctx, channel: nextcord.VoiceChannel):
    if not ctx.guild:
        return
    role = nextcord.utils.get(ctx.guild.roles, name=VAULT_ROLE_NAME)
    if role is None:
        role = await ctx.guild.create_role(
            name=VAULT_ROLE_NAME,
            permissions=nextcord.Permissions.none(),
            reason="SideBot one-time Vault access",
        )
    if role >= ctx.guild.me.top_role:
        await ctx.send("Move SideBot's role above **Secret Access**, then run setup again.")
        return
    await channel.set_permissions(
        ctx.guild.default_role, view_channel=False, connect=False,
        reason="Hide The 509 Vault from unverified members",
    )
    await channel.set_permissions(
        role, view_channel=True, connect=True,
        reason="Allow one-time Vault access",
    )
    entry = _vault_entry(ctx.guild.id)
    entry["channel_id"] = channel.id
    entry["role_id"] = role.id
    save_vault()
    await ctx.send(
        f"🔒 {channel.mention} is linked to **{VAULT_ROLE_NAME}**. "
        f"Set the code privately with `509 vault set {ctx.guild.id} YOUR_CODE` in my DMs."
    )

@vault_group.command(name="enter")
@commands.cooldown(4, 600, per_user)
async def vault_enter(ctx, guild_id: int, *, code: str):
    """Private code entry: DM SideBot '509 vault enter SERVER_ID CODE'."""
    if ctx.guild:
        await ctx.send("Never post Vault codes in public. DM me: 509 vault enter SERVER_ID CODE", delete_after=15)
        return
    guild = bot.get_guild(guild_id)
    member = guild.get_member(ctx.author.id) if guild else None
    if not member:
        await ctx.send("You must be a member of that server.")
        return
    ok, result = await _vault_grant(member, code)
    await ctx.send(result if ok else f"❌ {result}")

@vault_group.command(name="set")
async def vault_set(ctx, guild_id: int, *, password: str):
    if ctx.guild:
        try:
            if ctx.channel.permissions_for(ctx.guild.me).manage_messages:
                await ctx.message.delete()
        except nextcord.DiscordException:
            pass
        try:
            await ctx.author.send("For security, set the Vault code only in my DMs.")
        except nextcord.DiscordException:
            pass
        return
    guild = bot.get_guild(guild_id)
    member = guild.get_member(ctx.author.id) if guild else None
    if not member or not member.guild_permissions.administrator:
        await ctx.send("Server Administrator permission required.")
        return
    if not 8 <= len(password) <= 128:
        await ctx.send("Use a Vault code between 8 and 128 characters.")
        return
    import secrets
    salt = secrets.token_hex(16)
    entry = _vault_entry(guild_id)
    entry["salt"] = salt
    entry["digest"] = _vault_digest(password, salt)
    save_vault()
    await ctx.send(f"Vault code updated for **{guild.name}**. I only stored a salted hash.")

@bot.event
async def on_voice_state_update(member, before, after):
    entry = vault_data.get(str(member.guild.id), {})
    channel_id = int(entry.get("channel_id", 0)) if entry else 0
    role_id = int(entry.get("role_id", 0)) if entry else 0
    if not channel_id or not role_id:
        return
    role = member.guild.get_role(role_id)
    if not role or role not in member.roles:
        return
    key = (member.guild.id, member.id)
    if after.channel and after.channel.id == channel_id:
        state = vault_pending.get(key)
        if state:
            state["joined"] = True
            task = state.get("task")
            if task and not task.done():
                task.cancel()
        return
    if before.channel and before.channel.id == channel_id and (not after.channel or after.channel.id != channel_id):
        await _vault_remove_access(member, "One-time Vault session ended")

# Slash-command-first interface for member-facing SideBot features.
@bot.slash_command(name="help", description="Show SideBot's commands")
async def help_slash(interaction: nextcord.Interaction):
    await interaction.response.send_message(embed=build_help_embed(dm=interaction.guild is None), ephemeral=True)


@bot.slash_command(name="rank", description="Show your SideBot rank card")
async def rank_slash(
    interaction: nextcord.Interaction,
    member: nextcord.Member = nextcord.SlashOption(description="Member to inspect", required=False),
):
    if not interaction.guild:
        await interaction.response.send_message("Use this in a server.", ephemeral=True)
        return
    member = member or interaction.user
    await interaction.response.defer()
    scores = xp_scores.get(str(interaction.guild.id), {})
    xp = max(0, int(scores.get(str(member.id), 0)))
    placement = 1 + sum(int(score) > xp for score in scores.values())
    count = int(message_counts.get(str(interaction.guild.id), {}).get(str(member.id), 0))
    joined_label = member.joined_at.strftime("%b %Y") if member.joined_at else "Unknown"
    try:
        avatar_bytes = await member.display_avatar.read()
        equipped = equipped_rank_number(interaction.guild.id, member.id, xp)
        card = await asyncio.to_thread(
            draw_rank_card, member.display_name, avatar_bytes, xp, placement, count, joined_label, equipped
        )
        await interaction.followup.send(
            content=f"**Badges:** {format_badges(interaction.guild.id, member.id)}",
            file=nextcord.File(card, filename="sidebot-rank.png"),
            allowed_mentions=nextcord.AllowedMentions.none(),
        )
    except (nextcord.DiscordException, OSError, ValueError) as exc:
        print(f"[rank slash] Failed: {exc}")
        await interaction.followup.send(
            f"{member.display_name} | {rank_for_xp(xp)[0]} | {xp:,} XP | #{placement}"
        )

@bot.slash_command(name="profile", description="Show your SideBot profile/rank card")
async def profile_slash(
    interaction: nextcord.Interaction,
    member: nextcord.Member = nextcord.SlashOption(description="Member to inspect", required=False),
):
    if not interaction.guild:
        await interaction.response.send_message("Use this in a server.", ephemeral=True)
        return
    member = member or interaction.user
    await interaction.response.defer()
    scores = xp_scores.get(str(interaction.guild.id), {})
    xp = max(0, int(scores.get(str(member.id), 0)))
    placement = 1 + sum(int(score) > xp for score in scores.values())
    count = int(message_counts.get(str(interaction.guild.id), {}).get(str(member.id), 0))
    joined_label = member.joined_at.strftime("%b %Y") if member.joined_at else "Unknown"
    try:
        avatar_bytes = await member.display_avatar.read()
        equipped = equipped_rank_number(interaction.guild.id, member.id, xp)
        card = await asyncio.to_thread(
            draw_rank_card, member.display_name, avatar_bytes, xp, placement, count, joined_label, equipped
        )
        await interaction.followup.send(
            content=f"**Badges:** {format_badges(interaction.guild.id, member.id)}",
            file=nextcord.File(card, filename="sidebot-profile.png"),
            allowed_mentions=nextcord.AllowedMentions.none(),
        )
    except (nextcord.DiscordException, OSError, ValueError) as exc:
        print(f"[profile slash] Failed: {exc}")
        await interaction.followup.send(
            f"{member.display_name} | {rank_for_xp(xp)[0]} | #{placement}"
        )

@bot.slash_command(name="leaderboard", description="Show The 509 XP leaderboard")
async def leaderboard_slash(interaction: nextcord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("Use this in a server.", ephemeral=True)
        return
    scores = xp_scores.get(str(interaction.guild.id), {})
    top = sorted(((uid, int(xp)) for uid, xp in scores.items()), key=lambda x: x[1], reverse=True)[:10]
    if not top:
        await interaction.response.send_message("No points earned yet.")
        return
    rows = []
    for position, (uid, xp) in enumerate(top, 1):
        member = interaction.guild.get_member(int(uid))
        label = member.display_name if member else f"Member {uid}"
        rows.append(f"{position}. {nextcord.utils.escape_markdown(label)} — {xp:,} XP ({rank_for_xp(xp)[0]})")
    await interaction.response.send_message("**SideBot Leaderboard**\n" + "\n".join(rows))

@bot.slash_command(name="freegames", description="Show currently active free-game offers")
async def freegames_slash(interaction: nextcord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        offers = await asyncio.to_thread(fetch_free_game_offers)
    except (requests.RequestException, ValueError) as exc:
        print(f"[free games slash] API error: {exc}")
        await interaction.followup.send("I couldn't fetch free-game offers right now.", ephemeral=True)
        return
    active = [
        item for item in offers
        if isinstance(item, dict) and item.get("status", "Active").lower() == "active"
    ][:8]
    if not active:
        await interaction.followup.send("No active full-game giveaways found right now.", ephemeral=True)
        return
    rows = []
    for item in active:
        title = nextcord.utils.escape_markdown(str(item.get("title", "Free game"))[:100])
        platforms = nextcord.utils.escape_markdown(str(item.get("platforms", "Various"))[:80])
        link = str(item.get("gamerpower_url", ""))
        if not link.startswith("https://www.gamerpower.com/"):
            link = "https://www.gamerpower.com/"
        rows.append(f"**{title}** — {platforms}\n{link}")
    message = "🎮 **ACTIVE FREE GAMES**"
    for row in rows:
        if len(message) + len(row) > 1900:
            break
        message += "\n\n" + row
    await interaction.followup.send(message, ephemeral=True)

@bot.slash_command(name="links", description="Show The 509 resource directory")
async def links_slash(interaction: nextcord.Interaction):
    status = resource_status_lines()
    await interaction.response.send_message("🇭🇹 **THE 509 — USEFUL LINKS**\n" + status, ephemeral=True)

def _resource_slash_factory(category):
    async def slash_resource(interaction: nextcord.Interaction):
        await interaction.response.send_message(resource_reply(category), ephemeral=True)
    slash_resource.__name__ = f"slash_resource_{category}"
    return slash_resource

def _register_resource_slash_commands():
    for category in RESOURCE_CATEGORIES:
        handler = _resource_slash_factory(category)
        bot.slash_command(
            name=category,
            description=f"Show The 509 {category} resource",
        )(handler)

_register_resource_slash_commands()

@bot.slash_command(name="badges", description="Show unlocked and equipped 509 badges")
async def badges_slash(
    interaction: nextcord.Interaction,
    member: nextcord.Member = nextcord.SlashOption(description="Member to inspect", required=False),
):
    if not interaction.guild:
        await interaction.response.send_message("Use this in a server.", ephemeral=True)
        return
    member = member or interaction.user
    xp = max(0, int(xp_scores.get(str(interaction.guild.id), {}).get(str(member.id), 0)))
    equipped = equipped_rank_number(interaction.guild.id, member.id, xp)
    await interaction.response.send_message(
        f"**{nextcord.utils.escape_markdown(member.display_name)} — Badges**\n"
        f"**Equipped rank badge:** {equipped} — {rank_badge_name(equipped)}\n"
        f"**Unlocked rank badges:** {unlocked_rank_badges_text(xp)}\n"
        f"**Special:** {format_badges(interaction.guild.id, member.id)}",
        ephemeral=True,
    )

@bot.slash_command(name="equipbadge", description="Equip an unlocked 509 rank badge")
async def equip_rank_badge_slash(
    interaction: nextcord.Interaction,
    badge: int = nextcord.SlashOption(description="Rank badge number from 1 to 8", required=True),
):
    if not interaction.guild or not isinstance(interaction.user, nextcord.Member):
        await interaction.response.send_message("Use this in a server.", ephemeral=True)
        return
    xp = max(0, int(xp_scores.get(str(interaction.guild.id), {}).get(str(interaction.user.id), 0)))
    if badge < 1 or badge > 8:
        await interaction.response.send_message("Choose a badge number from 1 to 8.", ephemeral=True)
        return
    ok, earned = set_equipped_rank_number(interaction.guild.id, interaction.user.id, badge, xp)
    if not ok:
        await interaction.response.send_message(
            f"🔒 Badge {badge} is not unlocked yet. Your highest unlocked badge is "
            f"**{earned} — {rank_badge_name(earned)}**.",
            ephemeral=True,
        )
        return
    native_synced = await sync_member_rank_badge_role(interaction.user, xp)
    native_note = (
        " It is also synced to your native Discord role icon."
        if native_synced else
        " Your SideBot card is updated. Native Discord display requires `509 rankicons setup` "
        "on a Boost Level 2 server."
    )
    await interaction.response.send_message(
        f"✅ Equipped **{badge} — {rank_badge_name(badge)}**. "
        "It now appears next to your name on your SideBot profile/rank card."
        + native_note,
        ephemeral=True,
    )

@bot.group(name="create", invoke_without_command=True)
async def create_group(ctx):
    """Show creation options without creating anything."""
    await ctx.send(
        "**SideBot Create Commands**\n"
        "`bot create channel CHANNEL_NAME`  Create a text channel\n"
        "`bot create thread THREAD_NAME`  Start a thread in this channel\n"
        "`bot create role ROLE_NAME`  Create a permission-free role\n"
        "`bot create poll Messi | Ronaldo | X`  Create a multi-choice poll\n"
        "`bot create event TITLE | 2026-10-20 19:00 | 60 | #voice-channel`  Schedule a voice event\n"
        "Event time must use UTC, duration is minutes. Only moderators can create resources."
    )


@create_group.command(name="channel")
@commands.has_permissions(manage_channels=True)
@commands.bot_has_permissions(manage_channels=True)
async def create_channel_sub(ctx, *, name: str):
    name = name.strip()
    if not 1 <= len(name) <= 90:
        await ctx.send("Channel name must be between 1 and 90 characters.")
        return
    if nextcord.utils.get(ctx.guild.text_channels, name=name):
        await ctx.send("That channel already exists.")
        return
    try:
        channel = await ctx.guild.create_text_channel(name, reason=f"Requested by {ctx.author}")
        await ctx.send(f"Created {channel.mention}")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't create channel: {exc}")


@create_group.command(name="thread")
@commands.has_permissions(create_public_threads=True)
@commands.bot_has_permissions(create_public_threads=True, send_messages_in_threads=True)
async def create_thread_sub(ctx, *, name: str):
    name = name.strip()
    if not isinstance(ctx.channel, nextcord.TextChannel):
        await ctx.send("Use this command inside a text channel.")
        return
    if not 1 <= len(name) <= 100:
        await ctx.send("Thread name must be between 1 and 100 characters.")
        return
    try:
        message = await ctx.send(f"Thread topic: **{nextcord.utils.escape_markdown(name)}**")
        thread = await message.create_thread(name=name)
        await ctx.send(f"Created thread {thread.mention}")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't create thread: {exc}")


# Permission flags supported for newly created roles. Dangerous moderation
# and administration permissions are intentionally excluded.
CREATABLE_ROLE_PERMISSIONS = {
    "view_channel", "send_messages", "read_message_history", "embed_links",
    "attach_files", "add_reactions", "use_external_emojis",
    "connect", "speak", "stream", "use_voice_activation",
    "create_public_threads", "send_messages_in_threads",
}


@create_group.command(name="role")
@commands.has_permissions(manage_roles=True)
@commands.bot_has_permissions(manage_roles=True)
async def create_role_sub(ctx, *, details: str):
    """bot create role VIP | view_channel, send_messages, connect"""
    fields = [item.strip() for item in details.split("|")]
    if len(fields) > 2 or not fields[0]:
        await ctx.send("Usage: `bot create role VIP | view_channel, send_messages, connect`")
        return
    name = fields[0]
    if not 1 <= len(name) <= 90:
        await ctx.send("Role name must be between 1 and 90 characters.")
        return
    if nextcord.utils.get(ctx.guild.roles, name=name):
        await ctx.send("That role already exists.")
        return
    requested = [value.strip().lower().replace(" ", "_") for value in fields[1].split(",")] if len(fields) == 2 else []
    if any(not value or value not in CREATABLE_ROLE_PERMISSIONS for value in requested):
        await ctx.send("Unsupported permission. Allowed: " + ", ".join(sorted(CREATABLE_ROLE_PERMISSIONS)))
        return
    permissions = nextcord.Permissions.none()
    for flag in requested:
        if not getattr(ctx.author.guild_permissions, flag, False):
            await ctx.send(f"You do not have permission to grant `{flag}`.")
            return
        setattr(permissions, flag, True)
    try:
        role = await ctx.guild.create_role(
            name=name, permissions=permissions,
            reason=f"Requested by {ctx.author}",
        )
        selected = ", ".join(sorted(set(requested))) if requested else "none"
        await ctx.send(
            f"Created role **{nextcord.utils.escape_markdown(role.name)}**. Permissions: {selected}.",
            allowed_mentions=nextcord.AllowedMentions.none(),
        )
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't create role: {exc}")


@create_group.command(name="poll")
@commands.cooldown(1, 30, per_user)
@commands.bot_has_permissions(send_messages=True, add_reactions=True)
async def create_poll_sub(ctx, *, options: str):
    """Example: bot create poll Messi | Ronaldo | X"""
    names = [item.strip() for item in re.split(r"[|,]", options)]
    if not 2 <= len(names) <= 9 or any(not n or len(n) > 90 for n in names):
        await ctx.send("Enter 2 to 9 options separated by `|`. Example: `bot create poll Messi | Ronaldo | X`")
        return
    marks = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]
    body = "**Vote for your choice**\n" + "\n".join(
        f"{marks[i]} {nextcord.utils.escape_markdown(name)}"
        for i, name in enumerate(names)
    )
    try:
        poll = await ctx.send(body, allowed_mentions=nextcord.AllowedMentions.none())
        for mark in marks[:len(names)]:
            await poll.add_reaction(mark)
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't create poll: {exc}")


@create_group.command(name="event")
@commands.has_permissions(manage_events=True)
@commands.bot_has_permissions(manage_events=True)
async def create_event_sub(ctx, *, details: str):
    """TITLE | YYYY-MM-DD HH:MM UTC | MINUTES | #voice-channel"""
    fields = [x.strip() for x in details.split("|")]
    if len(fields) != 4 or not fields[0] or len(fields[0]) > 100:
        await ctx.send(
            "Usage: `bot create event Game Night | 2026-10-20 19:00 | 60 | #voice-channel` (UTC)"
        )
        return
    try:
        start = datetime.strptime(fields[1], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        duration = int(fields[2])
        if not 15 <= duration <= 1440 or start <= datetime.now(timezone.utc):
            raise ValueError("Event must be in the future, duration 15 to 1440 minutes.")
        match = re.fullmatch(r"<#(\d+)>", fields[3])
        channel = ctx.guild.get_channel(int(match.group(1))) if match else None
        if not isinstance(channel, (nextcord.VoiceChannel, nextcord.StageChannel)):
            raise ValueError("Mention an existing voice or stage channel.")
    except ValueError as exc:
        await ctx.send(f"Invalid event details: {exc}")
        return
    try:
        event = await ctx.guild.create_scheduled_event(
            name=fields[0],
            entity_type=nextcord.ScheduledEventEntityType.voice if isinstance(channel, nextcord.VoiceChannel)
                        else nextcord.ScheduledEventEntityType.stage_instance,
            start_time=start,
            end_time=start + timedelta(minutes=duration),
            channel=channel,
            description=f"Created by {ctx.author}",
            reason=f"Requested by {ctx.author}",
        )
        await ctx.send(f"Scheduled **{nextcord.utils.escape_markdown(event.name)}** for {fields[1]} UTC.")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't create event: {exc}")


def role_assignment_problem(ctx, role):
    """Explain why this role can't be handed out by this member, or None."""
    if role.is_default() or role.managed:
        return "That role is managed by Discord or an integration."
    if role.permissions.administrator:
        return "I don't hand out Administrator roles."
    if role >= ctx.guild.me.top_role:
        return "Move my role above that role first."
    if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
        return "That role is equal to or above yours."
    return None


@bot.command(name="create_role")
@commands.has_permissions(manage_roles=True)
@commands.bot_has_permissions(manage_roles=True)
async def create_role(ctx, *, role_name: str):
    role_name = role_name.strip().strip('"')
    if not 1 <= len(role_name) <= 90:
        await ctx.send("Role names must be 1 to 90 characters.")
        return
    if nextcord.utils.get(ctx.guild.roles, name=role_name):
        await ctx.send(f"The role **{nextcord.utils.escape_markdown(role_name)}** already exists.")
        return
    await ctx.guild.create_role(
        name=role_name, permissions=nextcord.Permissions.none(),
        color=nextcord.Color(random.randint(0, 0xFFFFFF)), reason=f"Requested by {ctx.author}",
    )
    await ctx.send(f"Created the role **{nextcord.utils.escape_markdown(role_name)}**.")


@bot.command(name="assign_role")
@commands.has_permissions(administrator=True)
@commands.bot_has_permissions(manage_roles=True)
async def assign_role(ctx, member: nextcord.Member, *, role_name: str):
    role = nextcord.utils.get(ctx.guild.roles, name=role_name)
    if not role:
        await ctx.send(f"I can't find a role named **{nextcord.utils.escape_markdown(role_name)}**.")
        return
    problem = role_assignment_problem(ctx, role)
    if problem:
        await ctx.send(problem)
        return
    await member.add_roles(role, reason=f"Requested by {ctx.author}")
    await ctx.send(f"Gave **{nextcord.utils.escape_markdown(role.name)}** to {member.mention}.")


def can_moderate_target(ctx, member):
    """Protect owner, administrators, equal hierarchy, and the caller."""
    bot_member = ctx.guild.me
    if member.id == ctx.guild.owner_id or member.id == ctx.author.id or member.id == bot_member.id:
        return False
    if member.guild_permissions.administrator:
        return False
    if member.top_role >= bot_member.top_role:
        return False
    if ctx.author.id != ctx.guild.owner_id and member.top_role >= ctx.author.top_role:
        return False
    return True


@bot.command(name="delete_role")
@commands.has_permissions(manage_roles=True)
@commands.bot_has_permissions(manage_roles=True)
async def delete_role_command(ctx, *, role_name: str):
    role = nextcord.utils.get(ctx.guild.roles, name=role_name)
    if not role:
        await ctx.send("Role not found.")
        return
    if role.is_default() or role.managed or role.permissions.administrator:
        await ctx.send("Cannot delete default, integration-managed, or Administrator roles.")
        return
    if role >= ctx.guild.me.top_role or (
        ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role
    ):
        await ctx.send("Role hierarchy prevents deletion.")
        return
    if role.name.startswith(("Rank | ", RANK_BADGE_ROLE_PREFIX)):
        await ctx.send("Rank roles are managed by SideBot. They cannot be deleted here.")
        return
    try:
        await role.delete(reason=f"Deleted by {ctx.author} with SideBot")
        await ctx.send(f"Deleted role: {nextcord.utils.escape_markdown(role_name)}")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Unable to delete role: {exc}")


@bot.command(name="create_access_role")
@commands.has_permissions(manage_roles=True, manage_channels=True)
@commands.bot_has_permissions(manage_roles=True, manage_channels=True)
async def create_access_role(ctx, role_name: str, channel: nextcord.TextChannel):
    """Create a role that grants visibility to an existing private channel."""
    if nextcord.utils.get(ctx.guild.roles, name=role_name):
        await ctx.send("A role with that name already exists.")
        return
    role = None
    try:
        role = await ctx.guild.create_role(
            name=role_name, permissions=nextcord.Permissions.none(),
            reason=f"Access role requested by {ctx.author}"
        )
        # Grant access without changing other role permissions on this channel.
        await channel.set_permissions(role, view_channel=True, read_message_history=True,
                                      reason=f"Access role configured by {ctx.author}")
        await ctx.send(f"Created **{nextcord.utils.escape_markdown(role_name)}** for {channel.mention}.")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Couldn't configure access role: {exc}")


@bot.command(name="kick")
@commands.has_permissions(kick_members=True)
@commands.bot_has_permissions(kick_members=True)
async def kick_member_command(ctx, member: nextcord.Member, *, reason: str = "No reason provided"):
    if not can_moderate_target(ctx, member):
        await ctx.send("Cannot kick this member due to permissions or role hierarchy.")
        return
    try:
        await member.kick(reason=f"{ctx.author}: {reason[:350]}")
        await ctx.send(f"Kicked **{nextcord.utils.escape_markdown(str(member))}**. Reason: {reason[:300]}")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Kick failed: {exc}")


@bot.command(name="ban")
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def ban_member_command(ctx, member: nextcord.Member, *, reason: str = "No reason provided"):
    if not can_moderate_target(ctx, member):
        await ctx.send("Cannot ban this member due to permissions or role hierarchy.")
        return
    try:
        await member.ban(reason=f"{ctx.author}: {reason[:350]}", delete_message_days=0)
        await ctx.send(f"Banned **{nextcord.utils.escape_markdown(str(member))}**. Reason: {reason[:300]}")
    except nextcord.DiscordException as exc:
        await ctx.send(f"Ban failed: {exc}")


@bot.command(name="unban")
@commands.has_permissions(ban_members=True)
@commands.bot_has_permissions(ban_members=True)
async def unban_member_command(ctx, user_id: int):
    try:
        user = await bot.fetch_user(user_id)
        await ctx.guild.unban(user, reason=f"Unbanned by {ctx.author}")
        await ctx.send(f"Unbanned user ID `{user_id}`.")
    except (nextcord.DiscordException, ValueError) as exc:
        await ctx.send(f"Unban failed: {exc}")


@bot.command(name="whoslive")
@commands.cooldown(1, 30, per_guild)
async def whoslive(ctx):
    """Check every tracked account in this server right now."""
    if not ctx.guild:
        return
    targets = live_targets(ctx.guild)
    if not targets:
        await ctx.send("No accounts tracked yet. Post your channel link in #self-promote.")
        return
    async with ctx.typing():
        results = await check_targets(targets)
    live = [f"🔴 **{nextcord.utils.escape_markdown(name)}** on {platform.title()}: {result[1]}"
            for (_, name, platform, _), result in results if result and result[0]]
    unknown = sum(result is None for _, result in results)
    text = "\n".join(live) if live else "Nobody is live right now."
    if unknown:
        text += f"\n-# Couldn't check {unknown} of {len(results)} accounts."
    for part in split_message(text):
        await ctx.send(part)


# Last yes/no poll per server, saved so it survives restarts.
POLLS_FILE = os.path.join(os.path.dirname(__file__), "polls.json")
role_polls = _load_json_dict(POLLS_FILE)


@bot.command(name="create_poll")
@commands.has_permissions(manage_roles=True)
async def create_poll(ctx, channel: nextcord.TextChannel, role_name: str, *, question: str):
    """Yes/no poll that can grant a role. Example: bot create_poll group-chat FIFA Do you play FIFA?"""
    role = nextcord.utils.get(ctx.guild.roles, name=role_name)
    problem = role_assignment_problem(ctx, role) if role else "Create that role first with `bot create_role`."
    if problem:
        await ctx.send(problem)
        return
    author_perms = channel.permissions_for(ctx.author)
    if not (author_perms.view_channel and author_perms.send_messages):
        await ctx.send("You can't post in that channel.")
        return
    poll = await channel.send(f"📊 **Poll:** {question[:1800]}\nReact with ✅ for Yes or ❌ for No.")
    for mark in ("✅", "❌"):
        await poll.add_reaction(mark)
    role_polls[str(ctx.guild.id)] = {"message_id": poll.id, "channel_id": channel.id, "role_id": role.id}
    _atomic_json_save(POLLS_FILE, role_polls)
    await ctx.send(f"Poll posted in {channel.mention}. Later, `bot assign_poll_role` gives the role to ✅ voters.")


@bot.command(name="assign_poll_role")
@commands.has_permissions(manage_roles=True)
@commands.bot_has_permissions(manage_roles=True)
async def assign_poll_role(ctx):
    """Give the poll's role to everyone who reacted ✅ (read from Discord, not memory)."""
    saved = role_polls.get(str(ctx.guild.id))
    channel = ctx.guild.get_channel(saved["channel_id"]) if saved else None
    role = ctx.guild.get_role(saved["role_id"]) if saved else None
    if not channel or not role:
        await ctx.send("No poll to use. Start one with `bot create_poll CHANNEL ROLE QUESTION`.")
        return
    # Without this, Manage Roles alone could hand out a role above the caller's own.
    problem = role_assignment_problem(ctx, role)
    if problem:
        await ctx.send(problem)
        return
    try:
        poll = await channel.fetch_message(saved["message_id"])
    except nextcord.NotFound:
        await ctx.send("That poll was deleted.")
        return
    given = 0
    for reaction in poll.reactions:
        if str(reaction.emoji) != "✅":
            continue
        async for user in reaction.users():
            member = ctx.guild.get_member(user.id)
            if member and not member.bot and role not in member.roles:
                await member.add_roles(role, reason=f"Poll role, requested by {ctx.author}")
                given += 1
    await ctx.send(f"Gave **{nextcord.utils.escape_markdown(role.name)}** to {given} member(s).")


@bot.command(name="invite")
async def invite_cmd(ctx):
    """Invite link in DMs only."""
    await ctx.send(SERVER_INVITE_REPLY if ctx.guild else invite_text())


def parse_send(text):
    """Split 'hello everyone on general' into message and channel name."""
    match = re.fullmatch(r"(.+)\s+(?:on|to)\s+(?:<#(\d+)>|#?(\S+))", text.strip(), flags=re.I | re.S)
    if not match:
        return None
    message = match.group(1).strip()
    if len(message) > 1 and message[0] == message[-1] == '"':
        message = message[1:-1]
    return message, match.group(2) or match.group(3)


@bot.command(name="send")
@commands.has_permissions(manage_messages=True)
async def send(ctx, *, text: str):
    """bot send Stream starting now! on announcements"""
    parsed = parse_send(text)
    if not parsed:
        await ctx.send("Usage: `bot send Hello everyone on general`")
        return
    body, name = parsed
    target = ctx.guild.get_channel(int(name)) if name.isdigit() else None
    target = target or find_text_channel(ctx.guild, name)
    if not isinstance(target, nextcord.TextChannel):
        await ctx.send("I can't find that text channel.")
        return
    perms = target.permissions_for(ctx.author)
    if not (perms.view_channel and perms.send_messages):
        await ctx.send("You can't post in that channel, so I won't either.")
        return
    await target.send(body[:2000])
    await ctx.send(f"Sent to {target.mention}.")


@bot.command(name="join")
async def join_voice(ctx, *, channel_name: str = ""):
    """Join a voice channel by name. Usage: bot join general  /  bot join party"""
    if not ctx.guild:
        return
    # No name given: join the caller's channel, or explain. An empty name would
    # otherwise match the first voice channel in the server.
    if not channel_name:
        channel = ctx.author.voice.channel if ctx.author.voice else None
    else:
        # Search voice channels (case-insensitive, partial match)
        channel = nextcord.utils.find(
            lambda c: isinstance(c, nextcord.VoiceChannel)
                      and channel_name.lower() in c.name.lower(),
            ctx.guild.channels,
        )

    if not channel:
        if channel_name:
            await ctx.send(f"I can't find a voice channel named **{nextcord.utils.escape_markdown(channel_name)}**. 🔇")
        else:
            await ctx.send("Join a voice channel first, or tell me which one: `bot join general`.")
        return

    # Leave current channel first if already connected in this guild
    if ctx.voice_client:
        await ctx.voice_client.disconnect()

    try:
        await channel.connect()
        add_event(f"🎙️ Joined voice: #{channel.name} (req by {ctx.author.display_name})")
        await ctx.send(f"Joined 🔊 **{channel.name}**! 🎙️")
    except Exception as e:
        # Some voice errors have no message, which used to print a bare "Erè:".
        print(f"[voice] join failed: {type(e).__name__}: {e}")
        await ctx.send(f"I couldn't stay in that voice channel ({type(e).__name__}).")


@bot.command(name="leave")
async def leave_voice(ctx):
    """Leave the current voice channel. Usage: bot leave"""
    if not ctx.voice_client:
        await ctx.send("I'm not in a voice channel. 🔇")
        return

    channel_name = ctx.voice_client.channel.name
    await ctx.voice_client.disconnect()
    add_event(f"🔇 Left voice: #{channel_name} (req by {ctx.author.display_name})")
    await ctx.send(f"Left 🔊 **{channel_name}**. 👋")


def main():
    if not DISCORD_TOKEN:
        print("ERROR: DISCORD_TOKEN is missing. Set it in GitHub Actions secrets.")
        return 1
    print("Starting bot...")
    try:
        bot.run(DISCORD_TOKEN)
    except Exception as exc:
        # Exit non-zero so the supervisor knows this was a crash.
        print(f"ERROR: bot stopped: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
