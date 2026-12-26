"""Offline fakes: no Discord connection, no AI or web requests."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nextcord
import pytest
from nextcord.ext import commands

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "SideBot"), str(ROOT / "scripts")]
os.environ["GROQ_API_KEY"] = "test-key"

import bot as sidebot  # noqa: E402

BOT_ID = 999


class Typing:
    async def __aenter__(self): return self
    async def __aexit__(self, *_): return False


def make_channel(name, channel_id):
    channel = MagicMock(spec=nextcord.TextChannel)
    channel.name, channel.id, channel.mention, channel.parent = name, channel_id, f"<#{channel_id}>", None
    channel.send = AsyncMock()
    channel.typing = lambda: Typing()
    channel.permissions_for.return_value = nextcord.Permissions.all()
    channel.members = []
    return channel


def make_guild(name="The 509", channels=("509-chat",), guild_id=1):
    guild = MagicMock(spec=nextcord.Guild)
    guild.name, guild.id, guild.owner_id = name, guild_id, 1
    guild.text_channels = [make_channel(c, i) for i, c in enumerate(channels, 100)]
    guild.members, guild.roles = [], []
    guild.get_member.return_value = None
    return guild


def make_message(text, guild=None, channel=None, user_id=5, mentions=()):
    author = MagicMock(spec=nextcord.Member if guild else nextcord.User)
    author.id, author.bot, author.name, author.display_name = user_id, False, "tester", "tester"
    author.mention = f"<@{user_id}>"
    author.guild_permissions = nextcord.Permissions.none()
    author.send = AsyncMock()
    message = MagicMock(spec=nextcord.Message)
    message.content, message.author, message.guild = text, author, guild
    message.channel = channel or (guild.text_channels[0] if guild else make_channel("dm", 1))
    message.mentions, message.mention_everyone = list(mentions), False
    message.reply, message.delete = AsyncMock(), AsyncMock()
    message.edited_at, message.created_at = None, nextcord.utils.utcnow()
    message.attachments, message.stickers = [], []
    message.channel.permissions_for.return_value = nextcord.Permissions.all()
    return message


@pytest.fixture
def b(monkeypatch, tmp_path):
    """The bot module with empty in-memory state and every file redirected to a temp folder."""
    monkeypatch.setattr(sidebot.bot._connection, "user", SimpleNamespace(id=BOT_ID, bot=True, name="SideBot"))
    for name in dir(sidebot):
        value = getattr(sidebot, name)
        if name.endswith("_FILE") and isinstance(value, str):
            monkeypatch.setattr(sidebot, name, str(tmp_path / os.path.basename(value)))
    for name in ("onboarding_state", "ai_conversations", "social_links", "xp_scores", "message_counts",
                 "role_polls", "_ai_last_request", "_unprompted_last", "_offline_streak", "xp_last_award"):
        monkeypatch.setattr(sidebot, name, {})
    monkeypatch.setattr(sidebot, "announced_live_sessions", set())
    monkeypatch.setattr(sidebot, "silent_command_users", set())
    monkeypatch.setattr(sidebot, "apply_rank_role", AsyncMock())

    async def send(ctx, *args, **kwargs):
        return await ctx.channel.send(*args, **kwargs)
    monkeypatch.setattr(commands.Context, "send", send)
    sidebot.ai_calls = []

    def fake_ai(conversation, text):
        sidebot.ai_calls.append((conversation, text))
        return "AI ANSWER"
    monkeypatch.setattr(sidebot, "get_ai_response", fake_ai)
    for command in sidebot.bot.walk_commands():
        if command._buckets._cooldown:
            command._buckets._cache.clear()
    return sidebot
