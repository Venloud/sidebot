import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nextcord
import openai
import pytest

from conftest import BOT_ID, make_guild, make_message, sidebot

REAL_AI = sidebot.get_ai_response


def run(coroutine):
    return asyncio.run(coroutine)


def sent(*mocks):
    out = []
    for mock in mocks:
        for call in mock.call_args_list:
            out.append(str(call.args[0]) if call.args else "")
    return "\n".join(out)


def everything(message):
    return sent(message.reply, message.channel.send, message.author.send)


# ── Routing ───────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "ki ekip w renmen", "can you help me with my fifa tactics", "hi what is the weather in miami",
    "f1 or football tonight", "non mwen pa dakò paske li pa bon",
])
def test_real_questions_reach_ai(b, text):
    message = make_message(text)
    run(b.on_message(message))
    assert [t for _, t in b.ai_calls] == [text]


@pytest.mark.parametrize("text", ["sak pase", "Sak Pase???", "sakpase", "gg"])
def test_casual_needs_no_ai(b, text):
    message = make_message(text)
    run(b.on_message(message))
    assert not b.ai_calls and message.channel.send.await_count == 1


def test_unprompted_greeting_in_server_has_cooldown(b):
    guild = make_guild()
    first, second, chat = (make_message(t, guild) for t in ("sak pase", "gg", "nice game last night"))
    for message in (first, second, chat):
        run(b.on_message(message))
    assert first.reply.await_count == 1 and not second.reply.called and not chat.reply.called


@pytest.mark.parametrize("text", ["bot top 5 players ever", "bot what is the best formation", "bot create a poem about haiti",
                                  "bot give me a good youtube"])
def test_sentences_starting_with_command_words_reach_ai(b, text):
    message = make_message(text, make_guild())
    run(b.on_message(message))
    assert len(b.ai_calls) == 1, everything(message)


def test_mention_reaches_ai_and_channels_are_isolated(b):
    guild = make_guild(channels=("one", "two"))
    for channel in guild.text_channels:
        run(b.on_message(make_message(f"<@{BOT_ID}> who are you", guild, channel, mentions=[b.bot.user])))
        b._ai_last_request.clear()
    run(b.on_message(make_message("who are you")))
    assert len({key for key, _ in b.ai_calls}) == 3


def test_invite_not_posted_in_server(b):
    message = make_message("bot invite", make_guild())
    run(b.on_message(message))
    assert "oauth2" not in everything(message)
    dm = make_message("how do i add you to my server")
    run(b.on_message(dm))
    assert "oauth2/authorize" in everything(dm)


def test_server_only_command_in_dm_is_explained(b):
    message = make_message("bot rank")
    run(b.on_message(message))
    assert "only works in the server" in everything(message)


def test_manual_last_page_keeps_its_text(b):
    message = make_message("bot use 6")
    run(b.on_message(message))
    assert "TROUBLESHOOTING" in everything(message)


# ── Private data ──────────────────────────────────────────────

@pytest.mark.parametrize("prefix", ["bot", "509", "sidebot"])
def test_dayone_verify_works_in_dm(b, prefix):
    message = make_message(f"{prefix} dayone verify 42 hunter2hunter2")
    run(b.on_message(message))
    assert "Server or access code not found" in everything(message)


def test_password_during_onboarding_is_not_saved_as_nickname(b):
    b.onboarding_state[5] = {"step": "nickname", "data": {}, "guild_id": 1, "started": time.time()}
    run(b.on_message(make_message("bot dayone verify 42 hunter2hunter2")))
    assert b.onboarding_state[5]["data"] == {}


def test_onboarding_flow_skip_and_expiry(b):
    b.onboarding_state[5] = {"step": "nickname", "data": {}, "guild_id": 1, "started": time.time()}
    run(b.on_message(make_message("Van")))
    assert b.onboarding_state[5]["step"] == "reason"
    run(b.on_message(make_message("skip")))
    assert 5 not in b.onboarding_state
    b.onboarding_state[5] = {"step": "nickname", "data": {}, "guild_id": 1, "started": time.time() - 9 * 86400}
    run(b.on_message(make_message("what should i play tonight")))
    assert len(b.ai_calls) == 1


def test_mistyped_password_command_is_deleted_and_never_sent_to_ai(b):
    message = make_message("bot vault set mypassword", make_guild())
    run(b.on_message(message))
    assert message.delete.called and not b.ai_calls


# ── Command output ────────────────────────────────────────────

def test_leaderboard_is_routed_even_to_decorated_channel(b):
    guild = make_guild(channels=("509-chat", "🏆・leaderboard"))
    b.xp_scores["1"] = {"7": 500}
    message = make_message("bot leaderboard", guild)
    run(b.on_message(message))
    assert "Leaderboard" in sent(guild.text_channels[1].send)
    assert "Leaderboard" not in sent(guild.text_channels[0].send)


def test_leaderboard_works_without_dedicated_channel(b):
    b.xp_scores["1"] = {"7": 500}
    message = make_message("bot leaderboard", make_guild())
    run(b.on_message(message))
    assert "Leaderboard" in everything(message)


def test_silent_mode_deletes_replies(b):
    b.silent_command_users.add(5)
    message = make_message("bot ranks", make_guild())
    run(b.on_message(message))
    assert message.channel.send.call_args.kwargs.get("delete_after") is None  # rank output is kept
    message = make_message("bot links", make_guild())
    run(b.on_message(message))
    assert message.channel.send.call_args.kwargs["delete_after"] == 10


@pytest.mark.parametrize("text", ["bot rank", "bot ping", "bot what time is it", "bot create poll A | B"])
def test_cooldown_commands_work_then_cool_down(b, text):
    guild = make_guild()
    first, second = make_message(text, guild), make_message(text, guild)
    for message in (first, second):
        message.author.display_avatar.read = AsyncMock(return_value=b"")
        message.author.joined_at = None
    run(b.on_message(first))
    assert guild.text_channels[0].send.called and "Slow down" not in everything(first)
    run(b.on_message(second))
    assert "Slow down" in everything(second)


@pytest.mark.parametrize("text,expected", [
    ("bot clean 5", "Manage Messages"), ("bot kick", "Kick Members"), ("bot equipbadge abc", "Usage"),
])
def test_failures_are_explained(b, text, expected):
    message = make_message(text, make_guild())
    message.channel.permissions_for.return_value = nextcord.Permissions.none()
    run(b.on_message(message))
    assert expected in everything(message)


def test_help_fits_and_lists_every_command(b):
    embed = b.build_help_embed(dm=True)
    assert len(embed) <= 6000 and all(len(f.value) <= 1024 for f in embed.fields)
    words = set(" ".join(u for _, rows in b.HELP_SECTIONS for u, _ in rows).split())
    missing = {c.name for c in b.bot.commands} - words - {"list"}
    assert not missing


def test_slash_commands_registered(b):
    names = {c.name for c in b.bot.get_all_application_commands()} or \
            {c.name for c in b.bot._application_commands_to_add}
    assert {"help", "rank", "profile", "leaderboard", "freegames", "links", "badges", "equipbadge"} <= names


@pytest.mark.parametrize("text,expected", [
    ("Hello everyone on general", ("Hello everyone", "general")),
    ('"Going live on Twitch!" on announcements', ("Going live on Twitch!", "announcements")),
    ("hi to <#123>", ("hi", "123")), ("hello", None),
])
def test_parse_send(b, text, expected):
    assert b.parse_send(text) == expected


# ── Permissions and server scope ──────────────────────────────

def test_other_servers_are_never_modified(b):
    other = make_guild("Some Clan", channels=("welcome", "clips"), guild_id=2)
    run(b.ensure_welcome_guide(other))
    run(b.ensure_channel_topics(other))
    assert not other.text_channels[0].send.called and not other.text_channels[1].edit.called
    assert b.is_home_guild(make_guild()) and not b.is_home_guild(make_guild("Clan 15099"))


def test_other_servers_cannot_change_shared_links(b, monkeypatch):
    monkeypatch.setattr(b, "resource_links", {})
    message = make_message("bot links set anime https://evil.example", make_guild("Some Clan", guild_id=2))
    message.author.guild_permissions = nextcord.Permissions.all()
    run(b.on_message(message))
    assert b.resource_links == {}


def test_role_cannot_be_granted_above_caller(b):
    def role(position, admin=False):
        r = MagicMock(spec=nextcord.Role)
        r.position, r.managed = position, False
        r.is_default.return_value = False
        r.permissions = nextcord.Permissions(administrator=admin)
        r.__ge__ = lambda self, other: self.position >= other.position
        return r
    ctx = SimpleNamespace(guild=SimpleNamespace(me=SimpleNamespace(top_role=role(10)), owner_id=1),
                          author=SimpleNamespace(id=5, top_role=role(5)))
    assert b.role_assignment_problem(ctx, role(3)) is None
    assert b.role_assignment_problem(ctx, role(6))
    assert b.role_assignment_problem(ctx, role(3, admin=True))


# ── Live alerts ───────────────────────────────────────────────

def test_offline_error_means_offline_not_unknown(b, monkeypatch):
    import yt_dlp
    def fail(text):
        def extract(self, *a, **k): raise yt_dlp.utils.DownloadError(text)
        monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract)
        return b.check_public_live_page("youtube", "https://www.youtube.com/@x")
    assert fail("ERROR: [youtube:tab] @x: The channel is not currently live") == (False, None)
    assert fail("ERROR: HTTP Error 429: Too Many Requests") is None


def test_second_stream_is_announced_again(b, monkeypatch):
    guild = make_guild(channels=("🔴│live-notifications",))
    member = make_message("x", guild).author
    guild.get_member.return_value = member
    monkeypatch.setattr(type(b.bot), "guilds", property(lambda self: [guild]))
    b.social_links["1"] = {"5": {"youtube": "https://www.youtube.com/@x"}}
    live, off = (True, "https://youtu.be/1"), (False, None)
    for result in (live, live, off, live, off, off, live):  # one blip, then a real end
        monkeypatch.setattr(b, "check_live", lambda *a, r=result: r)
        run(b.check_live_status.coro())
    assert guild.text_channels[0].send.await_count == 2


def test_guessed_handle_never_overwrites_real_link(b):
    b.store_social_links(1, 5, {"youtube": "https://www.youtube.com/@real"}, explicit=True)
    b.store_social_links(1, 5, b.discover_social_profiles("banger"), explicit=False)
    assert b.social_links["1"]["5"]["youtube"].endswith("@real")
    assert "twitch" not in b.discover_social_profiles("itz.name")
    assert b.discover_social_profiles("nice") == {}


# ── AI ────────────────────────────────────────────────────────

def completion(content=None, tool=None):
    calls = [SimpleNamespace(id="1", function=SimpleNamespace(name=tool[0], arguments=tool[1]))] if tool else None
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=calls))])


def api_error(kind, status):
    response = SimpleNamespace(status_code=status, headers={}, history=[], next_request=None,
                               request=SimpleNamespace(headers={}))
    return kind("secret member text", response=response, body=None)


def fake_client(monkeypatch, b, results):
    create = MagicMock(side_effect=results)
    monkeypatch.setattr(b, "groq_client", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    return create


def test_ai_uses_tool_then_answers(b, monkeypatch):
    monkeypatch.setattr(b, "get_weather", lambda place: f"{place}: 30C")
    create = fake_client(monkeypatch, b, [completion(tool=("get_weather", '{"location":"Miami"}')), completion("Hot!")])
    assert REAL_AI("dm_1", "weather in miami") == "Hot!"
    assert create.call_args.kwargs["messages"][-1]["content"] == "Miami: 30C"
    assert create.call_args.kwargs["max_completion_tokens"] >= 1000
    assert [m["role"] for m in b.ai_conversations["dm_1"]] == ["user", "assistant"]


def test_ai_recovers_from_tool_error_and_rate_limit(b, monkeypatch, capsys):
    create = fake_client(monkeypatch, b, [api_error(openai.BadRequestError, 400), completion("ok")])
    assert REAL_AI("dm_1", "hi") == "ok" and "tools" not in create.call_args.kwargs
    create = fake_client(monkeypatch, b, [api_error(openai.RateLimitError, 429), completion("ok")])
    assert REAL_AI("dm_1", "hi") == "ok" and create.call_args.kwargs["model"].endswith("20b")
    assert "secret member text" not in capsys.readouterr().out


def test_ai_failure_leaves_history_clean(b, monkeypatch):
    fake_client(monkeypatch, b, [completion("")] * 4)
    with pytest.raises(RuntimeError):
        REAL_AI("dm_1", "hi")
    assert "dm_1" not in b.ai_conversations


def test_long_ai_reply_is_split(b, monkeypatch):
    monkeypatch.setattr(b, "get_ai_response", lambda *a: "word " * 900)
    message = make_message("tell me a story")
    run(b.on_message(message))
    parts = [c.args[0] for c in message.channel.send.call_args_list]
    assert len(parts) == 3 and max(map(len, parts)) <= 1900


def espn(home, away, state, date="2026-08-16T19:00Z"):
    return {"date": date, "status": {"type": {"state": state, "description": "Full Time"}},
            "competitions": [{"competitors": [{"team": {"displayName": home}, "score": "2"},
                                              {"team": {"displayName": away}, "score": "1"}]}]}


def test_sports_matching(b):
    events = [espn("Real Madrid", "Barcelona", "post"), espn("Real Sociedad", "Getafe", "post"),
              espn("Liverpool", "Arsenal", "pre")]
    def find(q): return [t for _, t in b.match_sports_events("L", events, b.sports_sides(q))]
    assert len(find("Real Madrid")) == 1 and "2-1" in find("Real Madrid vs barca")[0]
    assert "scheduled Sun Aug 16, 03:00 PM ET" in find("liverpool schedule")[0]
    assert not find("Chelsea")


# ── Misc ──────────────────────────────────────────────────────

def test_commands_with_any_prefix_earn_no_xp(b):
    for text in ("509 leaderboard", "bot leaderboard", "!leaderboard"):
        run(b.grant_message_xp(make_message(text, make_guild())))
    assert b.xp_scores == {}
    run(b.grant_message_xp(make_message("games are fun today", make_guild())))
    assert b.xp_scores == {"1": {"5": 10}}


def test_online_list_pings_nobody(b):
    message = make_message("bot kiye la", make_guild())
    member = make_message("x", message.guild).author
    member.status = nextcord.Status.online
    message.channel.members = [member]
    run(b.on_message(message))
    assert message.channel.send.call_args.kwargs["allowed_mentions"].users is False


def test_dashboard_login_and_escaping(b, monkeypatch):
    monkeypatch.setattr(b, "DASHBOARD_PASSWORD", "pässword")
    monkeypatch.setattr(b.web_app, "secret_key", "k")
    monkeypatch.setattr(b.time, "sleep", lambda _: None)
    client = b.web_app.test_client()
    assert client.get("/api/status").status_code == 401
    assert client.post("/login", data={"password": "nö"}).status_code == 200
    assert client.post("/login", data={"password": "pässword"}).status_code == 302
    assert "${e.msg}" not in b.DASHBOARD_HTML


def test_rank_card_renders(b):
    from io import BytesIO
    from PIL import Image
    avatar = BytesIO()
    Image.new("RGB", (64, 64), "red").save(avatar, "PNG")
    card = b.draw_rank_card("Venloud", avatar.getvalue(), 1700, 1, 42, "Jul 2025", 2)
    assert Image.open(card).size == (1086, 362)


def test_rank_card_large_badge_is_the_real_rank(b):
    """AGENTS.md: the equipped badge must never replace the real rank badge."""
    from PIL import Image, ImageChops
    slot = (240, 116, 341, 218)
    def crop(equipped): return Image.open(b.draw_rank_card("V", b"", 1700, 1, 1, "x", equipped)).crop(slot)
    assert ImageChops.difference(crop(5), crop(2)).getbbox() is None
