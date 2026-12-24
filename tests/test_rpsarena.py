"""Assert-based tests for rpsarena on real Red Config + bank, temp JSON storage.

Run from the workspace root:
    .venv/Scripts/python.exe tests/test_rpsarena.py
"""
from __future__ import annotations

import asyncio
import calendar
import importlib.util
import logging
import sys
import tempfile
import time
import traceback
from pathlib import Path

import discord
from redbot.core import _drivers, bank, commands, data_manager
from redbot.core._cli import parse_cli_flags
from redbot.core.bot import Red

WORKSPACE = Path(__file__).resolve().parent.parent
TMP_ROOT = Path(tempfile.gettempdir()) / "rpsarena-tests"
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))

GUILD_ID = 424242424242424242
CHANNEL_ID = 424242424242424243
MESSAGE_ID = 424242424242424244
GUILD2_ID = 424242424242424245
CHANNEL2_ID = 424242424242424246
MESSAGE2_ID = 424242424242424247

ALICE = 515151515151515101
BOB = 515151515151515102
CAROL = 515151515151515103
DAVE = 515151515151515104

STORY = (
    "你来到桃桃市，身上只有 {amount} {currency}。\n"
    "巷子深处有家地下赌场。\n"
    "你决定进去一展身手。今天的黑暗决斗王者，会是你吗？"
)

bot = None
cog = None
guild = None
channel = None
panel_message = None
members = {}
default_max_balance = None


def load_temp_storage(data_dir: Path) -> None:
    data_manager.basic_config = {
        "DATA_PATH": str(data_dir),
        "COG_PATH_APPEND": "cogs",
        "CORE_PATH_APPEND": "core",
        "STORAGE_TYPE": "JSON",
        "STORAGE_DETAILS": {},
    }
    data_manager._instance_name = "smoke"


def make_red() -> Red:
    """Build a Red instance with no token and no network connection."""
    cli_flags = parse_cli_flags(["smoke_offline_instance"])
    return Red(cli_flags=cli_flags, intents=discord.Intents.default())


class FakeGuild:
    def __init__(self, guild_id):
        self.id = guild_id
        self.owner = None
        self._members = {}
        self._channels = {}

    def add_member(self, member):
        self._members[member.id] = member
        return member

    def add_channel(self, chan):
        self._channels[chan.id] = chan
        return chan

    def get_member(self, member_id):
        return self._members.get(member_id)

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)


class FakeMember:
    bot = False

    def __init__(self, member_id, fake_guild, name):
        self.id = member_id
        self.guild = fake_guild
        self.name = name
        self.display_name = name
        self.mention = f"<@{member_id}>"
        self.dms = []
        self.send_error = None
        self.guild_permissions = discord.Permissions.none()
        self.roles = []
        self.voice = None

    async def send(self, content=None, **kw):
        if self.send_error is not None:
            raise self.send_error
        self.dms.append(content)
        return FakeMessage(0)

    def __str__(self):
        return self.display_name


class FakeMessage:
    def __init__(self, message_id):
        self.id = message_id
        self.content = None
        self.embed = None
        self.view = None
        self.deleted = False
        self.edits = 0
        self.history = []
        self.attachments = []

    @property
    def embeds(self):
        return [self.embed] if self.embed is not None else []

    async def edit(self, *, content=None, embed=None, view=None, allowed_mentions=None):
        await asyncio.sleep(0)  # a real yield: cancellation must be able to land here
        if content is not None:
            self.content = content
        # discord.py leaves the embed alone when the argument is omitted.
        if embed is not None:
            self.embed = embed
        self.view = view
        self.edits += 1
        self.history.append(embed)
        return self

    async def delete(self):
        self.deleted = True


class FakeChannel:
    next_message_id = 950000

    def __init__(self, channel_id, fake_guild):
        self.id = channel_id
        self.guild = fake_guild
        self.messages = {}
        self.sent = []
        self.category = None

    def permissions_for(self, member):
        return member.guild_permissions

    @property
    def last_message_id(self):
        return next(reversed(self.messages), None)

    async def fetch_message(self, message_id):
        return self.messages[message_id]

    async def send(self, content=None, *, embed=None, view=None, **kw):
        FakeChannel.next_message_id += 1
        message = FakeMessage(FakeChannel.next_message_id)
        message.channel = self
        message.content = content
        message.embed = embed
        message.view = view
        self.messages[message.id] = message
        self.sent.append({"content": content, "embed": embed, "view": view})
        return message


class FakeResponse:
    def __init__(self, outbox):
        self.outbox = outbox
        self._done = False
        self.deferred = False
        self.thinking = None

    def is_done(self):
        return self._done

    async def send_message(self, content=None, *, embed=None, view=None, ephemeral=False, **kw):
        self._done = True
        self.outbox.append(
            {
                "via": "response",
                "content": content,
                "embed": embed,
                "view": view,
                "ephemeral": ephemeral,
            }
        )
        return FakeMessage(0)

    async def defer(self, *, ephemeral=False, thinking=False):
        self._done = True
        self.deferred = True
        self.thinking = thinking
        self.outbox.append(
            {
                "via": "response_defer",
                "content": "",
                "embed": None,
                "view": None,
                "ephemeral": ephemeral,
                "thinking": thinking,
            }
        )
        return None

    async def send_modal(self, modal):
        self._done = True
        self.outbox.append(
            {
                "via": "response_modal",
                "modal": modal,
                "content": None,
                "embed": None,
                "view": None,
                "ephemeral": False,
            }
        )
        return None

    async def delete_original_response(self):
        self._done = True
        self.outbox.append(
            {
                "via": "delete_original",
                "content": None,
                "embed": None,
                "view": None,
                "ephemeral": True,
            }
        )

    async def edit_message(self, *, content=None, embed=None, view=None, **kw):
        self._done = True
        self.outbox.append(
            {
                "via": "response_edit",
                "content": content,
                "embed": embed,
                "view": view,
                "ephemeral": True,
            }
        )
        return FakeMessage(0)


class FakeFollowup:
    def __init__(self, outbox):
        self.outbox = outbox
        self.sent_handles = []

    async def send(self, content=None, *, embed=None, view=None, ephemeral=False, **kw):
        self.outbox.append(
            {
                "via": "followup",
                "content": content,
                "embed": embed,
                "view": view,
                "ephemeral": ephemeral,
            }
        )
        handle = FakeMessage(0)
        self.sent_handles.append(handle)
        return handle


class FakeInteraction:
    def __init__(self, member):
        self.user = member
        self.guild = member.guild
        self.channel = channel
        self.message = panel_message
        self.outbox = []
        self.response = FakeResponse(self.outbox)
        self.followup = FakeFollowup(self.outbox)

    async def edit_original_response(self, *, content=None, embed=None, view=None, **kw):
        self.outbox.append(
            {
                "via": "edit_original",
                "content": content,
                "embed": embed,
                "view": view,
                "ephemeral": True,
            }
        )
        return FakeMessage(0)

    async def delete_original_response(self):
        # A component defer without thinking is a message update whose original
        # response is the public message itself; deleting it removes that card.
        if (
            self.response.deferred
            and self.response.thinking is False
            and self.message is not None
        ):
            await self.message.delete()
        self.outbox.append(
            {
                "via": "delete_original",
                "content": None,
                "embed": None,
                "view": None,
                "ephemeral": True,
            }
        )


class FakeCtx:
    next_message_id = 900000

    def __init__(self, fake_guild, fake_channel, member=None, interaction=None):
        self.guild = fake_guild
        self.channel = fake_channel
        self.author = member
        self.interaction = interaction
        self.current_parameter = None
        self.current_argument = None
        self.sent = []

    async def send(self, content=None, *, embed=None, view=None, **kw):
        FakeCtx.next_message_id += 1
        message = FakeMessage(FakeCtx.next_message_id)
        message.content = content
        message.embed = embed
        message.view = view
        self.sent.append(message)
        channel.messages[message.id] = message
        return message

    async def defer(self, *, ephemeral=False):
        if self.interaction is not None:
            await self.interaction.response.defer(ephemeral=ephemeral)


def panel_view():
    import rpsarena

    return rpsarena.ArenaView(cog)


async def press(view, label, interaction):
    item = next((i for i in view.children if getattr(i, "label", None) == label), None)
    assert item is not None, f"button {label!r} not found"
    if not await view.interaction_check(interaction):
        return False
    await item.callback(interaction)
    return True


async def choose(inter, label, view=None):
    """Press 选择游戏 and pick one option of the game menu."""
    import rpsarena

    view = view or panel_view()
    await press(view, "选择游戏", inter)
    menu = next(
        (
            entry["view"]
            for entry in reversed(inter.outbox)
            if isinstance(entry.get("view"), rpsarena.GameMenuView)
        ),
        None,
    )
    assert menu is not None, f"no game menu; outbox={inter.outbox!r}"
    select = menu.children[0]
    option = next((item for item in select.options if item.label == label), None)
    assert option is not None, f"menu option {label!r} not found"
    select._values = [option.value]
    await select.callback(inter)
    return menu


async def open_hub(member_id):
    """Run /黑暗决斗 and return the interaction plus the ephemeral hub view."""
    ctx, inter = slash_ctx(member_id)
    await bot.get_command("黑暗决斗").callback(cog, ctx)
    view = next(
        entry["view"]
        for entry in inter.outbox
        if entry.get("via") == "response" and entry.get("view") is not None
    )
    return inter, view


async def press_hub(view, label, member_id):
    """Press a hub button as member_id; returns the interaction and the edited view."""
    inter = FakeInteraction(members[member_id])
    inter.message = None
    await press(view, label, inter)
    edited = next(
        (entry for entry in reversed(inter.outbox) if entry.get("via") == "response_edit"),
        None,
    )
    return inter, (edited or {}).get("view")


def texts(interaction):
    return [entry.get("content") or "" for entry in interaction.outbox]


def field_value(name):
    return next(field.value for field in panel_message.embed.fields if field.name == name)


def pending_field():
    return next(
        (field for field in panel_message.embed.fields if field.name == "等待应战"),
        None,
    )


def pending_labels():
    """The player-and-stake part of each pending line, without its timestamp."""
    return [line.split("，")[0] for line in pending_field().value.splitlines()]


def pending_line(member_id, stake, at, wait=60):
    return f"<@{member_id}> 押注 {stake}，<t:{int(at) + int(wait)}:R>截止"


def panel_description(*, running=0, amount=100, currency="credits"):
    text = STORY.format(amount=amount, currency=currency)
    if running:
        text += f"\n\n进行中 {running} 局"
    return text


def code_dm(code):
    return (
        "恭喜你成为今日黑暗决斗的王者！这是网关邀请码："
        + code
        + "\n注册网址 https://gateway.apercus.ai"
    )


async def wait_throw_view(interaction, player_id, timeout=5.0):
    import rpsarena

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        for entry in reversed(interaction.outbox):
            view = entry.get("view")
            if (
                isinstance(view, rpsarena.ThrowView)
                and view.player_id == player_id
                and not view.is_finished()
            ):
                return view
        await asyncio.sleep(0.005)
    raise AssertionError(f"no throw view for {player_id}; outbox={texts(interaction)!r}")


def accept_view(interaction):
    import rpsarena

    for entry in reversed(interaction.outbox):
        view = entry.get("view")
        if isinstance(view, rpsarena.AcceptView):
            return view
    raise AssertionError(f"no accept view; outbox={interaction.outbox!r}")


async def reset(*, balances=None, **overrides):
    for task in list(cog._expiry.values()):
        task.cancel()
    cog._expiry.clear()
    cog._challenges.clear()
    cog._round_views.clear()
    cog._accept_views.clear()
    cog._temp_views.clear()
    cog._match_messages.clear()
    cog._forget_revenges_all()
    for task in list(cog._ttl_tasks.values()):
        task.cancel()
    cog._ttl_tasks.clear()
    for task in list(cog._ttl_ephemeral_tasks.values()):
        task.cancel()
    cog._ttl_ephemeral_tasks.clear()
    cog._ttl_followups.clear()
    cog._unloaded = False
    await asyncio.sleep(0)
    for member in members.values():
        guild.add_member(member)
        member.dms.clear()
        member.send_error = None

    values = {
        "channel_id": CHANNEL_ID,
        "message_id": MESSAGE_ID,
        "pending": {},
        "matches": {},
        "pool": 0,
        "season": 0,
        "season_end": 0,
        "season_final": {},
        "payouts": [],
        "codes": {},
        "bridge_tables": {},
        "witch_table": {},
        "message_ttl": 60,
    }
    values.update(overrides)
    cfg = cog.config.guild(guild)
    for key, value in values.items():
        await getattr(cfg, key).set(value)

    amounts = {ALICE: 1000, BOB: 1000, CAROL: 1000, DAVE: 1000}
    amounts.update(balances or {})
    for member_id, amount in amounts.items():
        await bank.set_balance(members[member_id], amount)

    for member_id in members:
        mcfg = member_conf(member_id)
        await mcfg.rating.set(0)
        await mcfg.wins.set(0)
        await mcfg.losses.set(0)
        await mcfg.season.set(0)
        await mcfg.claim_day.set(0)
        await mcfg.games.set(0)
        await mcfg.witch_wins.set(0)
        await mcfg.witch_losses.set(0)
        await mcfg.witch_win_streak.set(0)
        await mcfg.witch_loss_streak.set(0)
        await mcfg.witch_best_win_streak.set(0)
        await mcfg.stat_day.set(0)

    await bank.set_currency_name("credits", guild)
    if default_max_balance is not None:
        await bank.set_max_balance(default_max_balance, guild)

    panel_message.deleted = False
    panel_message.content = None
    panel_message.embed = None
    panel_message.view = None
    panel_message.edits = 0
    panel_message.history.clear()
    channel.sent.clear()
    channel.messages.clear()
    channel.messages[MESSAGE_ID] = panel_message
    import rpsarena

    rpsarena.ACCEPT_TIMEOUT = 60
    rpsarena.WAIT_UNIT = 60
    rpsarena.THROW_TIMEOUT = 20.0
    rpsarena.REVENGE_TIMEOUT = 60.0
    rpsarena.REVENGE_NOTICE_TTL = 15
    rpsarena.REVENGE_POPUP_TTL = int(rpsarena.REVENGE_TIMEOUT) * 2 + 1
    rpsarena.MIN_TTL = 60


def member_conf(member_id):
    return cog.config.member_from_ids(GUILD_ID, member_id)


def balance(member_id):
    return bank.get_balance(members[member_id])


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def capture_logs():
    handler = ListHandler()
    logging.getLogger("red.rpsarena").addHandler(handler)
    return handler


def release_logs(handler):
    logging.getLogger("red.rpsarena").removeHandler(handler)


class GatedMemberGroup:
    """Holds a settlement between reading the member record and writing it."""

    def __init__(self, group, reached, gate):
        self._group = group
        self._reached = reached
        self._gate = gate

    def __getattr__(self, name):
        return getattr(self._group, name)

    async def all(self):
        data = await self._group.all()
        self._reached.set()
        await self._gate.wait()
        return data


def patch_guild_lookup():
    bot.get_guild = lambda guild_id: guild if guild_id == GUILD_ID else None


def unpatch_guild_lookup():
    del bot.get_guild


async def press_challenge(player_id):
    inter = FakeInteraction(members[player_id])
    await choose(inter, "猜拳挑战")
    return inter


async def challenge_modal(player_id):
    inter = await press_challenge(player_id)
    modal = next((entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"), None)
    assert modal is not None, f"no stake modal; outbox={inter.outbox!r}"
    return modal


async def submit_stake(player_id, raw, modal=None, wait=None):
    modal = modal or await challenge_modal(player_id)
    modal.stake._value = str(raw)
    modal.wait_minutes._value = None if wait is None else str(wait)
    inter = FakeInteraction(members[player_id])
    inter.message = None  # a modal-submit interaction carries no message
    await modal.on_submit(inter)
    return inter


async def challenge(player_id, stake=10, wait=None):
    return await submit_stake(player_id, stake, wait=wait)


async def claim(player_id):
    inter = FakeInteraction(members[player_id])
    await press(panel_view(), "每日领取", inter)
    return inter


async def press_accept(player_id):
    inter = FakeInteraction(members[player_id])
    await choose(inter, "猜拳应战")
    return inter


async def accept_start(player_id, token=None):
    """Press 应战, pick the first (or given) option, and return the running accept task."""
    inter = await press_accept(player_id)
    view = accept_view(inter)
    select = view.children[0]
    select._values = [token if token is not None else select.options[0].value]
    accept_inter = FakeInteraction(members[player_id])
    accept_inter.message = None  # a component interaction is answered via followups
    task = asyncio.create_task(select.callback(accept_inter))
    return task, accept_inter


async def throw(interaction, player_id, choice):
    view = await wait_throw_view(interaction, player_id)
    await press(view, choice, FakeInteraction(members[player_id]))


async def play_rounds(challenge_inter, accept_inter, challenger_id, acceptor_id, rounds):
    """Play (challenger pick, acceptor pick) rounds; a missing pick waits out the round."""
    for challenger_pick, acceptor_pick in rounds:
        if challenger_pick:
            await throw(challenge_inter, challenger_id, challenger_pick)
        if acceptor_pick:
            await throw(accept_inter, acceptor_id, acceptor_pick)
        if not challenger_pick or not acceptor_pick:
            return


async def start_match(challenger_id, accepter_id, stake=10):
    """Open a challenge, accept it by token and wait until the first throw views exist."""
    challenge_inter = await challenge(challenger_id, stake)
    pending = (await state())["pending"]
    token = next(
        token
        for token, record in pending.items()
        if record["challenger_id"] == challenger_id
    )
    task, accept_inter = await accept_start(accepter_id, token)
    await wait_throw_view(accept_inter, accepter_id)
    record = next(
        record
        for record in (await match_records()).values()
        if record["p1"] == challenger_id
    )
    return challenge_inter, accept_inter, task, record


def dispatch_interaction(member_id, select, token, message_id=0):
    """A component interaction shaped the way discord.py hands it to a select item."""
    inter = FakeInteraction(members[member_id])
    inter.message = FakeMessage(message_id)
    inter.data = {
        "component_type": 3,
        "custom_id": select.custom_id,
        "values": [token],
    }
    return inter


async def state():
    return await cog.config.guild(guild).all()


async def match_records():
    return (await state())["matches"]


async def single_match():
    matches = await match_records()
    assert len(matches) == 1, matches
    return next(iter(matches.values()))


def one(data):
    matches = data["matches"]
    assert len(matches) == 1, matches
    return next(iter(matches.values()))


async def single_pending():
    pending = (await state())["pending"]
    assert len(pending) == 1, pending
    return next(iter(pending.items()))


async def live_match_message():
    return match_message(await single_match())


def match_message(record):
    return channel.messages[record["message_id"]]


async def wait_description(message, expected, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if message.embed is not None and message.embed.description == expected:
            return
        await asyncio.sleep(0.005)
    current = None if message.embed is None else message.embed.description
    raise AssertionError(f"match message still says {current!r}, expected {expected!r}")


async def drain():
    """Flush pending task steps: message edits now yield, so a panel refresh
    may sit one tick behind when a test asserts on the panel."""
    for _ in range(4):
        await asyncio.sleep(0)


async def wait_matches_empty(timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if not (await state())["matches"]:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"matches still recorded: {(await state())['matches']!r}")


async def test_load_and_admin_checks():
    assert "rpsarena" in bot.extensions
    assert bot.get_cog("RPSArena") is cog
    member_cmd = bot.get_command("黑暗决斗")
    balance_cmd = bot.get_command("桃桃币")
    admin_group = bot.get_command("rpsarena")
    assert isinstance(admin_group, commands.HybridGroup)
    assert member_cmd is not None and admin_group is not None
    assert member_cmd.name == "黑暗决斗"
    assert member_cmd.app_command.guild_only is True
    assert balance_cmd is not None
    assert balance_cmd.name == "桃桃币"
    assert balance_cmd.app_command.guild_only is True
    assert bot.get_command("猜拳天梯") is None
    assert bot.get_command("断桥") is None
    admin_cmds = [
        admin_group.get_command(name)
        for name in ("开启", "关闭", "结算赛季", "兑换码")
    ]
    assert all(cmd is not None for cmd in admin_cmds)
    for cmd in admin_cmds:
        assert cmd.requires is not None
        assert cmd.requires.privilege_level is commands.PrivilegeLevel.ADMIN
        assert cmd.requires.user_perms.manage_guild is True
        assert cmd.requires.bot_perms.value == 0


async def test_two_zero_sweep_settles_once():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    message = await live_match_message()
    assert message.embed.title == "对阵"
    assert message.embed.description == "第 1 局进行中"
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    await drain()
    assert panel_message.embed.description == panel_description(running=1)
    await wait_description(
        message, "第 1 局：<@%d> 胜，比分 0:1。第 2 局进行中。" % BOB
    )
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    data = await state()
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 16
    assert await member_conf(ALICE).losses() == 1
    assert await member_conf(BOB).wins() == 1
    assert data["matches"] == {}
    assert data["pending"] == {}
    assert data["pool"] == 2
    assert field_value("奖池") == "2 credits"
    await drain()
    assert panel_message.embed.description == panel_description()
    final = message.embed.description
    assert "以 2:0 战胜" in final
    assert f"<@{BOB}> +16 分，<@{ALICE}> 0 分" in final
    assert f"赢得 18 credits，2 进入奖池" in final


async def test_strong_win_gains_less_than_upset():
    await reset()
    await member_conf(BOB).rating.set(400)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert await member_conf(BOB).rating() == 403
    assert await member_conf(ALICE).rating() == 0
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008

    await reset()
    await member_conf(BOB).rating.set(400)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await member_conf(ALICE).rating() == 29
    assert await member_conf(BOB).rating() == 371
    # The pot pays the same either way; only the Elo delta depends on the rating gap, so the
    # upset moves the ladder far more than the favourite's win did.
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(BOB).losses() == 1


async def test_two_one_settles_once_and_withdraws_one_stake():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    message = await live_match_message()
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(BOB).losses() == 1
    assert (await state())["matches"] == {}
    assert "以 2:1 战胜" in message.embed.description


async def test_tie_does_not_count_and_match_continues():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "石头")])
    data = await state()
    assert data["matches"] != {}
    message = await live_match_message()
    await wait_description(message, "第 1 局平局，重新出拳。比分 0:0。")
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 0
    await play_rounds(
        challenge_inter,
        accept_inter,
        ALICE,
        BOB,
        [("石头", "剪刀"), ("剪刀", "石头"), ("石头", "剪刀")],
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(BOB).losses() == 1
    assert "以 2:1 战胜" in message.embed.description


async def test_three_ties_refund_and_change_no_rating():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "石头")] * 3
    )
    await asyncio.wait_for(task, 5)
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(ALICE).losses() == 0
    assert await member_conf(BOB).wins() == 0
    assert data["matches"] == {}
    assert data["pool"] == 0
    assert message.embed.description == "连续平局，押注已退还。"


async def test_decided_round_resets_tie_counter():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter,
        accept_inter,
        ALICE,
        BOB,
        [("石头", "石头"), ("石头", "石头"), ("石头", "剪刀")],
    )
    assert (await state())["matches"] != {}
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "石头"), ("石头", "石头")]
    )
    data = await state()
    assert data["matches"] != {}
    message = await live_match_message()
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert (await state())["matches"] == {}
    assert "以 2:0 战胜" in message.embed.description


async def test_timeout_win_settles_and_refund_changes_nothing():
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    message = await live_match_message()
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 16
    assert await member_conf(ALICE).losses() == 1
    assert await member_conf(BOB).wins() == 1
    assert (await state())["matches"] == {}
    final = message.embed.description
    assert "的对手超时" in final
    assert f"<@{BOB}> +16 分，<@{ALICE}> 0 分" in final
    assert "赢得 18 credits，2 进入奖池" in final

    await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 16
    assert (await state())["matches"] == {}
    assert message.embed.description == "双方超时，押注已退还。"


async def test_timeout_in_later_round_ends_match():
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await throw(accept_inter, BOB, "布")
    message = await live_match_message()
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 16
    assert "的对手超时" in message.embed.description

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("剪刀", "石头")]
    )
    await throw(challenge_inter, ALICE, "石头")
    message = await live_match_message()
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert "的对手超时" in message.embed.description


async def test_replay_immediately_and_loser_can_play():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008

    inter = await challenge(ALICE)
    token, record = await single_pending()
    assert record["challenger_id"] == ALICE
    assert "挑战已发起" in texts(inter)[-1]
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 998
    assert await balance(BOB) == 998
    assert (await state())["matches"] == {}

    inter = await challenge(CAROL)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        inter, accept_inter, CAROL, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(CAROL) == 1008
    assert await balance(BOB) == 988
    assert (await state())["matches"] == {}


async def test_leaderboard_order_and_own_line():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    challenge_inter = await challenge(CAROL)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, CAROL, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)

    inter = FakeInteraction(members[ALICE])
    await press(panel_view(), "排行榜", inter)
    content = texts(inter)[-1]
    assert f"1. <@{CAROL}> — 17 分 青铜（1 局 1 胜 0 负）" in content
    assert f"2. <@{ALICE}> — 0 分 青铜（1 局 0 胜 1 负）" in content
    assert f"3. <@{BOB}> — 0 分 青铜（2 局 1 胜 1 负）" in content
    assert content.index(f"<@{CAROL}>") < content.index(f"<@{ALICE}>") < content.index(
        f"<@{BOB}>"
    )
    assert f"你的排名：2. <@{ALICE}> — 0 分 青铜（1 局 0 胜 1 负）" in content
    assert inter.outbox[-1]["ephemeral"] is True

    inter = FakeInteraction(members[DAVE])
    await press(panel_view(), "排行榜", inter)
    content = texts(inter)[-1]
    assert "你还没有战绩" in content
    assert f"<@{DAVE}>" not in content


async def test_panel_shows_vacant_then_leader():
    await reset()
    await cog._refresh(guild)
    assert panel_message.embed.title == "桃桃市 · 地下赌场"
    assert field_value("奖池") == "0 credits"
    assert field_value("救济金") == (
        "余额低于 5 credits 时可领 200 credits（每天 00:00 北京时间刷新）"
    )
    assert field_value("榜首") == "虚位以待"
    assert field_value("规则") == (
        "三局两胜，每局 20 秒内出拳；双方押相同赌注，"
        "胜者拿走 90%，另外 10% 进入奖池；每天 00:00（北京时间）按排名发放；"
        "余额低于 5 credits 时可领取 200 credits。"
    )
    assert panel_message.embed.description == panel_description()
    labels = [getattr(button, "label", None) for button in panel_message.view.children]
    assert labels == ["选择游戏", "排行榜", "每日领取"]

    challenge_inter = await challenge(ALICE)
    assert panel_message.embed.description == panel_description()
    assert pending_field().value.startswith(f"<@{ALICE}> 押注 10，")
    assert pending_field().value.endswith(":R>截止")
    assert field_value("榜首") == "虚位以待"

    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert field_value("榜首") == f"<@{BOB}> 16 分 青铜"
    assert field_value("奖池") == "2 credits"
    assert panel_message.embed.title == "桃桃市 · 地下赌场"
    assert panel_message.embed.description == panel_description()
    assert pending_field() is None


async def test_day_rollover_cuts_display_and_next_match():
    # 赛季结算被拖延时赛季号不动，昨天的记录仍属于当前赛季；日切改由 stat_day
    # 承担：00:00 一过，展示立即归零，下一局写入时把昨日计数器清零再累加。
    import rpsarena

    yesterday = rpsarena._beijing_day(time.time()) - 1
    await reset(season=1)
    for member_id, (rating, games, wins, losses) in {
        ALICE: (120, 11, 8, 3),
        BOB: (16, 1, 1, 0),
    }.items():
        mcfg = member_conf(member_id)
        await mcfg.rating.set(rating)
        await mcfg.games.set(games)
        await mcfg.wins.set(wins)
        await mcfg.losses.set(losses)
        await mcfg.season.set(1)
        await mcfg.stat_day.set(yesterday)

    await cog._refresh(guild)
    assert field_value("榜首") == "虚位以待"
    content = await cog._leaderboard_text(guild, ALICE)
    assert "你还没有战绩" in content
    assert f"<@{ALICE}>" not in content and f"<@{BOB}>" not in content
    text = await cog._record_text(guild, members[ALICE])
    assert "本赛季积分 120 分（黄金），0 局 0 胜 0 负。" in text

    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    today = rpsarena._beijing_day(time.time())
    # 胜者 BOB、败者 ALICE：计数器都从昨日的记录清零后重新累加。
    assert await member_conf(BOB).games() == 1
    assert await member_conf(BOB).wins() == 1
    assert await member_conf(BOB).losses() == 0
    assert await member_conf(BOB).stat_day() == today
    assert await member_conf(ALICE).games() == 1
    assert await member_conf(ALICE).wins() == 0
    assert await member_conf(ALICE).losses() == 1
    assert await member_conf(ALICE).stat_day() == today
    # 积分沿用昨日赛内值再按本局增减，并未被重置为初始分。
    assert await member_conf(ALICE).rating() > 50
    assert "1 局 0 胜 1 负" in await cog._leaderboard_text(guild, ALICE)
    assert "1 局 1 胜 0 负" in await cog._leaderboard_text(guild, BOB)
    assert field_value("榜首").startswith(f"<@{ALICE}>")


async def test_both_timeout_refunds():
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.1
    await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    await asyncio.wait_for(task, 5)
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert data["matches"] == {}
    assert data["pool"] == 0
    assert message.embed.description == "双方超时，押注已退还。"


async def test_insufficient_balance_refused():
    await reset(balances={ALICE: 4})
    challenge_inter = await challenge(ALICE)
    data = await state()
    assert data["pending"] == {}
    assert data["matches"] == {}
    assert await balance(ALICE) == 4
    assert await balance(BOB) == 1000
    assert any("余额不足" in text for text in texts(challenge_inter))
    assert any("需要 10 credits" in text for text in texts(challenge_inter))

    await reset(balances={ALICE: 1000})
    await challenge(ALICE)
    await bank.set_balance(members[ALICE], 4)
    task, accept_inter = await accept_start(BOB)
    await asyncio.wait_for(task, 5)
    data = await state()
    token, record = await single_pending()
    assert record["challenger_id"] == ALICE
    assert data["matches"] == {}
    assert await balance(ALICE) == 4
    assert await balance(BOB) == 1000
    assert any("余额不足" in text for text in texts(accept_inter))


async def test_self_accept_refused():
    await reset()
    await challenge(ALICE)
    inter = FakeInteraction(members[ALICE])
    await choose(inter, "猜拳应战")
    data = await state()
    token, record = await single_pending()
    assert record["challenger_id"] == ALICE
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert any("不能应战自己的挑战" in text for text in texts(inter))


async def test_expired_challenge_clears_and_refreshes():
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 0.03
    await challenge(ALICE)
    assert pending_field().value.startswith(f"<@{ALICE}> 押注 10，")
    await asyncio.sleep(0.15)
    data = await state()
    assert data["pending"] == {}
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert panel_message.embed.description == panel_description()
    assert pending_field() is None


async def test_stale_expiry_keeps_newer_challenge():
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 0.05
    await challenge(ALICE)
    cfg = cog.config.guild(guild)
    await cfg.pending.set(
        {"newer-token": {"challenger_id": CAROL, "stake": 10, "at": time.time()}}
    )
    await asyncio.sleep(0.15)
    data = await state()
    assert list(data["pending"]) == ["newer-token"]
    assert data["pending"]["newer-token"]["challenger_id"] == CAROL


async def test_close_during_match_does_not_double_pay():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    message = await live_match_message()
    await cog._close(type("Ctx", (), {"guild": guild})())
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert message.embed.description == "对局因关闭天梯取消，押注已退回。"
    edits = message.edits
    out_before = len(challenge_inter.outbox)
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert (await state())["matches"] == {}
    assert message.edits == edits
    assert len(challenge_inter.outbox) == out_before


async def test_restart_recovery_refunds_match():
    await reset(
        matches={
            "crash": {
                "p1": ALICE,
                "p2": BOB,
                "stake": 10,
                "token": "crash",
                "before": [1000, 1000],
                "charged": [True, True],
                "message_id": 777001,
            }
        },
        balances={ALICE: 990, BOB: 990},
    )
    public = FakeMessage(777001)
    channel.messages[777001] = public
    patch_guild_lookup()
    try:
        await cog.cog_load()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert data["matches"] == {}
    assert public.embed.description == "对局因重启取消，押注已退回。"
    assert any(view is cog._views[GUILD_ID] for view in bot.persistent_views)


async def test_uncached_players_can_play():
    # Bots without the server members intent do not cache members who only click buttons.
    await reset()
    guild._members.clear()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    data = await state()
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert data["matches"] == {}


async def test_refund_reaches_player_who_left():
    await reset(
        matches={
            "crash": {
                "p1": ALICE,
                "p2": CAROL,
                "stake": 10,
                "token": "crash",
                "before": [1000, 1000],
                "charged": [True, True],
            }
        },
        balances={ALICE: 990, CAROL: 990},
    )
    guild._members.pop(CAROL)
    await cog._recover_guild(guild)
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(CAROL) == 1000
    assert data["matches"] == {}


async def test_stale_panel_refused():
    import rpsarena

    await reset()
    inter = FakeInteraction(members[ALICE])
    inter.message = FakeMessage(MESSAGE_ID + 1)
    await press(panel_view(), "选择游戏", inter)
    assert (await state())["pending"] == {}
    assert any("已失效" in text for text in texts(inter))
    assert not any(
        isinstance(entry.get("view"), rpsarena.GameMenuView) for entry in inter.outbox
    )
    assert not any(entry["via"] == "response_modal" for entry in inter.outbox)


async def test_game_menu_opens_ephemeral_with_options():
    import rpsarena

    await reset()
    inter = FakeInteraction(members[ALICE])
    await press(panel_view(), "选择游戏", inter)
    entry = next(entry for entry in inter.outbox if entry.get("view") is not None)
    assert entry["via"] == "response"
    assert entry["ephemeral"] is True
    view = entry["view"]
    assert isinstance(view, rpsarena.GameMenuView)
    assert view.panel_id == MESSAGE_ID
    select = view.children[0]
    assert [option.label for option in select.options] == [
        "猜拳挑战",
        "猜拳应战",
        "断桥开桌",
        "断桥加入",
        "断桥离桌",
        "断桥开始",
        "断桥取消",
        "二桃设宴",
        "二桃赴宴",
        "二桃撤宴",
    ]
    assert view in cog._temp_views


async def test_stale_game_menu_refused():
    import rpsarena

    await reset()
    inter = FakeInteraction(members[ALICE])
    await press(panel_view(), "选择游戏", inter)
    menu = next(
        entry["view"]
        for entry in inter.outbox
        if isinstance(entry.get("view"), rpsarena.GameMenuView)
    )
    await cog.config.guild(guild).message_id.set(MESSAGE_ID + 1)
    select = menu.children[0]
    select._values = ["rps_challenge"]
    await select.callback(inter)
    assert (await state())["pending"] == {}
    assert await balance(ALICE) == 1000
    assert any("已失效" in text for text in texts(inter))
    assert not any(entry["via"] == "response_modal" for entry in inter.outbox)


async def test_crashed_match_refunds():
    await reset()
    challenge_inter = await challenge(ALICE)

    async def explode(*args, **kw):
        raise RuntimeError("followup failed")

    challenge_inter.followup.send = explode
    task, accept_inter = await accept_start(BOB)
    await asyncio.wait_for(task, 5)
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert data["matches"] == {}


async def confirm_transfer(uid, executed=False, target=None):
    """Supply the outcome known by the fault injector, never by the balance."""
    target = target or guild
    lines, _ = await cog._review_transfer(target, "查询", "")
    matches = [line for line in lines if line.startswith(f"<@{uid}> ")]
    assert len(matches) == 1, lines
    receipt = matches[0].split()[-1]
    action = "已执行" if executed else "未执行"
    _, token = await cog._review_transfer(target, action, receipt)
    assert token is not None
    assert (await cog._review_transfer(target, action, receipt))[1] is None


async def test_failed_second_withdrawal_never_credits_accepter():
    await reset()
    await challenge(ALICE)
    real_withdraw, real_deposit = bank.withdraw_credits, bank.deposit_credits
    calls = []

    async def withdraw(member, amount):
        calls.append(member.id)
        if len(calls) == 2:
            raise ValueError("Insufficient funds")
        return await real_withdraw(member, amount)

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.withdraw_credits, bank.deposit_credits = withdraw, deposit
    try:
        task, _ = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        bank.withdraw_credits, bank.deposit_credits = real_withdraw, real_deposit
    # The challenger was charged and the refund failed, so the record has to survive.
    assert (await single_match())["p1"] == ALICE
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1000
    await confirm_transfer(ALICE)
    await confirm_transfer(BOB)
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


CRASHED = {
    "p1": ALICE,
    "p2": BOB,
    "stake": 10,
    "token": "crash",
    "before": [1000, 1000],
    "charged": [True, True],
}


async def test_restart_clears_pending_challenge():
    # A challenge left waiting by a restart would otherwise block every new challenge.
    await reset(
        pending={"old": {"challenger_id": ALICE, "stake": 10, "at": time.time()}}
    )
    patch_guild_lookup()
    try:
        await cog.cog_load()
    finally:
        unpatch_guild_lookup()
    assert (await state())["pending"] == {}
    await challenge(BOB)
    token, record = await single_pending()
    assert record["challenger_id"] == BOB


async def test_crash_before_withdrawal_creates_nothing():
    # The record exists, but the process died before either stake was taken.
    await reset(matches={"crash": {**CRASHED, "charged": [False, False]}})
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert (await state())["matches"] == {}


async def test_crash_after_payout_never_pays_twice():
    recorded = {**CRASHED, "winner": ALICE, "prize": 18, "fee": 2, "paid": True}
    await reset(matches={"crash": recorded}, balances={ALICE: 1008, BOB: 990})
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}


async def test_crash_between_verdict_and_payout_pays_winner_once():
    recorded = {**CRASHED, "winner": ALICE, "prize": 18, "fee": 2}
    await reset(matches={"crash": recorded}, balances={ALICE: 990, BOB: 990})
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}


async def test_moved_winner_balance_still_gets_prize():
    # F1: a charged winner is paid whatever else happened to the balance.
    recorded = {**CRASHED, "winner": ALICE, "prize": 18, "fee": 2}
    await reset(matches={"crash": recorded}, balances={ALICE: 950, BOB: 990})
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 968
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}


async def test_failed_refund_retries_only_the_unpaid_player():
    # A: the refund flags make a retry pay each player exactly once.
    recorded = dict(CRASHED)
    await reset(matches={"crash": recorded}, balances={ALICE: 990, BOB: 990})
    real_deposit = bank.deposit_credits
    paid = []

    async def deposit(member, amount):
        if member.id == BOB:
            raise RuntimeError("storage down")
        paid.append(member.id)
        return await real_deposit(member, amount)

    bank.deposit_credits = deposit
    try:
        await cog._cancel_match(guild, recorded, "对局异常")
    finally:
        bank.deposit_credits = real_deposit
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 990
    assert one(data)["cancelled"] is True
    assert one(data)["charged"] == [False, True]
    assert paid == [ALICE]
    await confirm_transfer(BOB)
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert (await state())["matches"] == {}


async def test_decided_match_is_never_refunded():
    # A failure right after the payout must not let the catch-all refund the same match.
    recorded = {**CRASHED, "winner": ALICE, "prize": 18, "fee": 2, "paid": True}
    await reset(matches={"crash": recorded}, balances={ALICE: 1008, BOB: 990})
    await cog._cancel_match(guild, recorded, "对局异常")
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await single_match())["winner"] == ALICE


async def test_payout_failure_pays_after_confirmation():
    # R3: the ladder is written before the pot, so a payout failure leaves it consistent.
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    data = await state()
    assert one(data)["winner"] == ALICE
    assert one(data)["prize"] == 18
    assert data["pool"] == 2
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(BOB).losses() == 1
    assert "奖励发放失败" in message.embed.description
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}
    assert (await state())["pool"] == 2


async def test_close_refunds_live_match_whose_balance_moved():
    # Another feature paid ALICE mid-match; closing must still give her the stake back.
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    await challenge(ALICE)
    task, _ = await accept_start(BOB)
    await bank.deposit_credits(members[ALICE], 200)
    await cog._close(type("Ctx", (), {"guild": guild})())
    assert await balance(ALICE) == 1200
    assert await balance(BOB) == 1000
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1200
    assert await balance(BOB) == 1000


async def test_unload_disables_panel_buttons():
    # An unloaded cog must not keep settling matches from a panel that is still on screen.
    view = cog._view(guild)
    bot.add_view(view, message_id=MESSAGE_ID)
    assert view in bot.persistent_views
    cog.cog_unload()
    assert view not in bot.persistent_views
    assert view.is_finished()


async def test_challenge_opens_stake_modal():
    await reset()
    modal = await challenge_modal(ALICE)
    assert isinstance(modal, discord.ui.Modal)
    assert modal.title == "发起挑战"
    assert len(modal.children) == 2
    assert all(isinstance(child, discord.ui.TextInput) for child in modal.children)
    assert modal.wait_minutes.label == "等待时间（分钟）"
    assert modal.wait_minutes.placeholder == "1 - 5，留空为 1"
    assert modal.wait_minutes.max_length == 1
    assert modal.wait_minutes.required is False
    assert (await state())["pending"] == {}


async def test_modal_rejects_bad_stakes():
    await reset()
    for raw in ("0", "-5", "abc", "4", "21"):
        inter = await submit_stake(ALICE, raw)
        assert any(
            "押注必须是" in text and "5 到 20" in text for text in texts(inter)
        ), (raw, texts(inter))
        data = await state()
        assert data["pending"] == {}
        assert data["matches"] == {}
        assert await balance(ALICE) == 1000

    inter = await challenge(ALICE, 5)
    token, record = await single_pending()
    assert record["stake"] == 5
    assert any("挑战已发起" in text for text in texts(inter))
    await cog.config.guild(guild).pending.set({})
    inter = await challenge(ALICE, 20)
    token, record = await single_pending()
    assert record["stake"] == 20
    assert any("挑战已发起" in text for text in texts(inter))
    assert await balance(ALICE) == 1000


async def test_out_of_range_pending_cannot_be_accepted():
    await reset()
    for bad in (4, 21):
        await cog.config.guild(guild).pending.set(
            {"bad": {"challenger_id": ALICE, "stake": bad, "at": time.time()}}
        )
        task, accept_inter = await accept_start(BOB, "bad")
        await asyncio.wait_for(task, 5)
        data = await state()
        assert data["pending"] == {}
        assert data["matches"] == {}
        assert await balance(ALICE) == 1000
        assert await balance(BOB) == 1000
        assert any("已失效" in text for text in texts(accept_inter))


async def test_acceptor_cannot_afford_same_stake():
    await reset()
    await challenge(ALICE, 20)
    await bank.set_balance(members[BOB], 10)
    task, accept_inter = await accept_start(BOB)
    await asyncio.wait_for(task, 5)
    data = await state()
    assert data["matches"] == {}
    token, record = await single_pending()
    assert record["stake"] == 20
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 10
    assert any("余额不足" in text and "20 credits" in text for text in texts(accept_inter))


async def test_r1_deadline_starts_before_first_view():
    # R1: the round ends at the cog deadline captured before the first view was sent.
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.5
    loop = asyncio.get_running_loop()
    started = loop.time()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    original = accept_inter.followup.send
    calls = []

    async def slow_send(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(0.4)
        return await original(*args, **kwargs)

    accept_inter.followup.send = slow_send
    await throw(accept_inter, BOB, "石头")
    message = await live_match_message()
    await asyncio.wait_for(task, 3)
    elapsed = loop.time() - started
    assert calls
    assert elapsed < 0.75, elapsed
    assert await balance(BOB) == 1008
    assert "的对手超时" in message.embed.description


async def test_r2_throw_views_only_via_followup():
    import rpsarena

    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "石头")])
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    for interaction in (challenge_inter, accept_inter):
        for entry in interaction.outbox:
            if isinstance(entry.get("view"), rpsarena.ThrowView):
                assert entry["via"] == "followup", entry
    assert any(entry["via"] == "response_defer" for entry in accept_inter.outbox)
    assert not any(
        entry["via"] == "response" and isinstance(entry.get("view"), rpsarena.ThrowView)
        for entry in challenge_inter.outbox + accept_inter.outbox
    )
    assert await balance(ALICE) == 1008


async def test_r4_failed_refund_says_so_and_refreshes():
    await reset()
    await challenge(ALICE)
    real_withdraw, real_deposit = bank.withdraw_credits, bank.deposit_credits
    calls = []

    async def withdraw(member, amount):
        calls.append(member.id)
        if len(calls) == 2:
            raise ValueError("Insufficient funds")
        return await real_withdraw(member, amount)

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.withdraw_credits, bank.deposit_credits = withdraw, deposit
    panel_message.edits = 0
    try:
        task, accept_inter = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        bank.withdraw_credits, bank.deposit_credits = real_withdraw, real_deposit
    messages = texts(accept_inter)
    assert any("暂时无法退还" in text and "联系管理员" in text for text in messages)
    assert not any("押注已退还" in text for text in messages)
    assert panel_message.edits > 0
    assert (await single_match())["p1"] == ALICE
    assert await balance(ALICE) == 990


async def test_challenge_and_accept_guards_during_match():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    assert (await state())["matches"] != {}

    inter = await press_challenge(ALICE)
    assert any("你已有对局正在进行" in text for text in texts(inter))
    assert not any(entry["via"] == "response_modal" for entry in inter.outbox)

    inter = FakeInteraction(members[BOB])
    await choose(inter, "猜拳应战")
    assert any("你已有对局正在进行" in text for text in texts(inter))
    assert (await state())["matches"] != {}

    # A third player is free to open a challenge while that match runs.
    inter = await challenge(CAROL)
    assert any("挑战已发起" in text for text in texts(inter))
    token, record = await single_pending()
    assert record["challenger_id"] == CAROL

    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(BOB) == 1008
    assert (await state())["matches"] == {}


async def test_challenge_twice_refused():
    await reset()
    challenge_inter = await challenge(ALICE)
    inter = await press_challenge(ALICE)
    assert any("已有挑战正在等待应战" in text for text in texts(inter))
    assert not any(entry["via"] == "response_modal" for entry in inter.outbox)
    data = await state()
    token, record = await single_pending()
    assert record["challenger_id"] == ALICE
    assert record["stake"] == 10

    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008


async def test_throw_view_rejects_non_player():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    view = await wait_throw_view(accept_inter, BOB)
    inter = FakeInteraction(members[CAROL])
    assert await view.interaction_check(inter) is False
    await press(view, "石头", inter)
    assert view.round.choices == {}
    await throw(accept_inter, BOB, "石头")
    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(BOB) == 1008


async def test_picked_prompt_drops_button_row():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    view = await wait_throw_view(accept_inter, BOB)
    pick_inter = FakeInteraction(members[BOB])
    await press(view, "石头", pick_inter)
    # The picked prompt re-renders as plain text: a stripped view cannot be
    # mis-measured into "…" by narrow-phone button layouts.
    edit = pick_inter.outbox[-1]
    assert edit["via"] == "response_edit"
    assert edit["content"] == "你选择了：石头"
    assert edit["view"] is None
    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")])
    await asyncio.wait_for(task, 5)
    assert await balance(BOB) == 1008


async def test_open_creates_panel_and_refuses_while_unsettled():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    try:
        await cog._open(FakeCtx(guild, channel))
    except commands.UserFeedbackCheckFailure as exc:
        assert "未结算" in str(exc)
    else:
        raise AssertionError("open must refuse a live match")
    assert (await state())["message_id"] == MESSAGE_ID
    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)

    await reset()
    await cog.config.guild(guild).season_end.set(0)
    ctx = FakeCtx(guild, channel)
    await cog._open(ctx)
    data = await state()
    assert data["channel_id"] == CHANNEL_ID
    assert data["message_id"] == ctx.sent[0].id
    assert ctx.sent[0].embed.title == "桃桃市 · 地下赌场"
    assert ctx.sent[0].view is not None
    assert data["season_end"] > time.time()

    old_id = data["message_id"]
    ctx2 = FakeCtx(guild, channel)
    await cog._open(ctx2)
    data = await state()
    assert data["message_id"] == ctx2.sent[0].id != old_id
    assert channel.messages[old_id].deleted is True


async def test_cog_load_sets_season_end_for_old_panel():
    await reset(message_id=MESSAGE_ID)
    assert (await state())["season_end"] == 0
    patch_guild_lookup()
    try:
        await cog.cog_load()
    finally:
        unpatch_guild_lookup()
    assert (await state())["season_end"] > time.time()


async def test_ready_refresh_switches_panel_to_three_buttons():
    # A clean panel in a guild that is not cached yet is refreshed once the
    # gateway is ready, so the old four-button layout is replaced.
    import rpsarena

    await reset()
    panel_message.view = None
    fresh = rpsarena.RPSArena(bot)
    bot.get_guild = lambda guild_id: None

    async def ready_now():
        return None

    bot.wait_until_ready = ready_now
    try:
        await fresh.cog_load()
        assert panel_message.view is None
        patch_guild_lookup()
        await asyncio.wait_for(fresh._recovery_task, 5)
    finally:
        unpatch_guild_lookup()
        del bot.wait_until_ready
        fresh.cog_unload()
    labels = [getattr(button, "label", None) for button in panel_message.view.children]
    assert labels == ["选择游戏", "排行榜", "每日领取"]


async def test_stake_of_6_gives_prize_10_and_fee_2():
    await reset()
    challenge_inter = await challenge(ALICE, 6)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    assert await balance(ALICE) == 994
    assert await balance(BOB) == 994
    message = await live_match_message()
    assert next(f.value for f in message.embed.fields if f.name == "押注") == "6 credits"
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    data = await state()
    assert await balance(ALICE) == 1004
    assert await balance(BOB) == 994
    assert data["pool"] == 2
    assert "赢得 10 credits，2 进入奖池" in message.embed.description


async def test_crash_after_verdict_pays_prize_without_second_fee():
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 6,
        "token": "crash",
        "before": [1000, 1000],
        "charged": [True, True],
        "winner": ALICE,
        "prize": 10,
        "fee": 2,
    }
    await reset(matches={"crash": recorded}, balances={ALICE: 994, BOB: 994}, pool=2)
    await cog._recover_guild(guild)
    data = await state()
    assert await balance(ALICE) == 1004
    assert await balance(BOB) == 994
    assert data["pool"] == 2
    assert data["matches"] == {}


async def test_currency_name_appears_in_texts():
    await reset()
    await bank.set_currency_name("桃贝", guild)
    challenge_inter = await challenge(ALICE, 10)
    assert pending_field().value.startswith(f"<@{ALICE}> 押注 10，")
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    assert next(f.value for f in message.embed.fields if f.name == "押注") == "10 桃贝"
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert "赢得 18 桃贝，2 进入奖池" in message.embed.description
    assert field_value("奖池") == "2 桃贝"

    await reset(balances={ALICE: 4})
    await bank.set_currency_name("桃贝", guild)
    inter = await challenge(ALICE)
    assert any("需要 10 桃贝" in text for text in texts(inter))


def set_ranking(rating, wins):
    async def apply(member_id):
        cfg = member_conf(member_id)
        await cfg.rating.set(rating)
        await cfg.wins.set(wins)
        await cfg.losses.set(1)
        await cfg.season.set(0)

    return apply


async def test_season_pays_prizes_in_rank_order_and_carries_pool():
    await reset(balances={ALICE: 1000, BOB: 1000, CAROL: 1000, DAVE: 1000})
    await set_ranking(240, 3)(ALICE)
    await set_ranking(200, 2)(BOB)
    await set_ranking(170, 1)(CAROL)
    await set_ranking(160, 1)(DAVE)
    await cog.config.guild(guild).pool.set(1000)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 1
    assert data["payouts"] == []
    assert data["pool"] == 320
    assert await balance(ALICE) == 1250
    assert await balance(BOB) == 1180
    assert await balance(CAROL) == 1140
    assert await balance(DAVE) == 1110
    summary = channel.sent[-1]["content"]
    assert summary.splitlines() == [
        f"1. <@{ALICE}> — 250 credits",
        f"2. <@{BOB}> — 180 credits",
        f"3. <@{CAROL}> — 140 credits",
        f"4. <@{DAVE}> — 110 credits",
        "新赛季开始，积分已重置",
    ]
    assert field_value("奖池") == "320 credits"
    assert field_value("榜首") == "虚位以待"


async def test_season_with_fewer_players_pays_existing_ranks():
    await reset(balances={ALICE: 1000, BOB: 1000})
    await set_ranking(240, 2)(ALICE)
    await set_ranking(200, 1)(BOB)
    await cog.config.guild(guild).pool.set(1000)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 1
    assert data["pool"] == 570
    assert await balance(ALICE) == 1250
    assert await balance(BOB) == 1180
    lines = channel.sent[-1]["content"].splitlines()
    assert lines == [
        f"1. <@{ALICE}> — 250 credits",
        f"2. <@{BOB}> — 180 credits",
        "新赛季开始，积分已重置",
    ]


async def test_season_crash_mid_payout_retries_only_unpaid():
    await reset(balances={ALICE: 1000, BOB: 1000})
    await set_ranking(240, 2)(ALICE)
    await set_ranking(200, 1)(BOB)
    await cog.config.guild(guild).pool.set(1000)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    real_deposit = bank.deposit_credits
    calls = []

    async def deposit(member, amount):
        calls.append((member.id, amount))
        if len(calls) == 2:
            raise RuntimeError("storage down")
        return await real_deposit(member, amount)

    bank.deposit_credits = deposit
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        bank.deposit_credits = real_deposit
    data = await state()
    assert await balance(ALICE) == 1250
    assert await balance(BOB) == 1000
    assert data["season"] == 1
    assert data["pool"] == 570
    assert len(data["payouts"]) == 1
    assert data["payouts"][0]["id"] == BOB
    assert data["payouts"][0]["rank"] == 2

    await confirm_transfer(BOB)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert await balance(ALICE) == 1250
    assert await balance(BOB) == 1180
    assert data["season"] == 1
    assert data["pool"] == 570
    assert data["payouts"] == []
    assert f"2. <@{BOB}> — 180 credits" in channel.sent[-1]["content"]
    assert "新赛季开始" not in channel.sent[-1]["content"]


async def test_season_does_not_pay_a_moved_balance():
    # Neither pay nor release reserved funds without a confirmed result.
    await reset(
        balances={ALICE: 1200},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[
            {
                "id": ALICE,
                "rank": 1,
                "amount": 250,
                "code": "",
                "before": 1000,
                "paying": True,
            }
        ],
    )
    real_deposit = bank.deposit_credits
    calls = []

    async def deposit(member, amount):
        calls.append((member.id, amount))
        return await real_deposit(member, amount)

    bank.deposit_credits = deposit
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        bank.deposit_credits = real_deposit
    data = await state()
    assert calls == []
    assert await balance(ALICE) == 1200
    assert data["payouts"][0]["paying"]
    assert data["season"] == 1 and data["pool"] == 750


async def test_old_season_ratings_do_not_count():
    import rpsarena

    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    assert (await state())["season"] == 1
    assert rpsarena._standings(await cog.config.all_members(guild), 1) == []
    assert field_value("榜首") == "虚位以待"
    inter = FakeInteraction(members[ALICE])
    await press(panel_view(), "排行榜", inter)
    assert "你还没有战绩" in texts(inter)[-1]

    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await member_conf(ALICE).season() == 1
    assert await member_conf(BOB).season() == 1
    rows = rpsarena._standings(await cog.config.all_members(guild), 1)
    assert [row[0] for row in rows] == [ALICE, BOB]
    assert [row[4] for row in rows] == [1, 1]
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(ALICE).losses() == 0
    assert await member_conf(BOB).wins() == 0
    assert await member_conf(BOB).losses() == 1


async def test_season_code_is_dmed_to_the_right_player():
    await reset(balances={ALICE: 1000, BOB: 1000})
    await set_ranking(200, 1)(ALICE)
    await set_ranking(200, 1)(BOB)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": "CODE-ONE"})
    await cfg.season_end.set(int(time.time()) - 1)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == ["恭喜你成为今日黑暗决斗的王者！这是网关邀请码：CODE-ONE\n注册网址 https://gateway.apercus.ai"]
    assert members[BOB].dms == []
    assert await balance(ALICE) == 1025
    assert await balance(BOB) == 1018
    summary = channel.sent[-1]["content"]
    assert f"1. <@{ALICE}> — 25 credits" in summary
    assert "CODE-ONE" not in summary
    assert (await state())["pool"] == 57


async def test_season_failed_dm_posts_notice_without_code():
    await reset(balances={ALICE: 1000})
    await set_ranking(200, 1)(ALICE)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": ["CODE-ONE", "CODE-TWO"]})
    await cfg.season_end.set(int(time.time()) - 1)
    members[ALICE].send_error = RuntimeError("cannot DM")
    bot.get_user = lambda user_id: members.get(user_id)
    handler = capture_logs()
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        release_logs(handler)
        del bot.get_user
        members[ALICE].send_error = None
    assert await balance(ALICE) == 1025
    summary = channel.sent[-1]["content"]
    assert (
        f"<@{ALICE}> 的兑换码因无法私信而未送达，请管理员对照日志手动补发"
        in summary.splitlines()
    )
    assert "CODE-ONE" not in summary
    warnings = [
        record.getMessage()
        for record in handler.records
        if record.levelno == logging.WARNING and "CODE-ONE" in record.getMessage()
    ]
    assert len(warnings) == 1, warnings
    assert "CODE-ONE" in warnings[0]
    assert "rank 1" in warnings[0]
    assert str(ALICE) in warnings[0]
    assert (await state())["payouts"] == []
    assert (await state())["codes"] == {"1": ["CODE-TWO"]}


async def test_match_in_progress_delays_settlement():
    await reset()
    await set_ranking(200, 1)(ALICE)
    await set_ranking(200, 1)(BOB)
    await cog.config.guild(guild).pool.set(100)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    message = await live_match_message()
    timer = cog._ttl_tasks.get(message.id)
    assert timer is not None
    # The boundary passes while the match is live (one started after the boundary is refused).
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 0
    assert data["pool"] == 100
    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert (await state())["pool"] == 102
    # The card shows the final text. The boundary snapshot is taken in the same
    # settlement and must never stand in for it.
    assert message.embed.description == (
        f"<@{BOB}> 以 2:0 战胜 <@{ALICE}>，赢得 18 credits，2 进入奖池。 "
        f"<@{BOB}> +16 分，<@{ALICE}> 0 分"
    )
    # The final edit re-armed the card's deletion timer.
    assert cog._ttl_tasks.get(message.id) is not timer
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 1
    assert data["payouts"] == []


async def test_cross_midnight_match_payout_failure_still_closes():
    # 跨零点对局遇上奖金入账失败：失败提示接在最终文案后面，结算弹窗、赛果公告、
    # 面板刷新与卡片编辑都不能被跳过，待补发的奖金留给下次启动补发。
    import rpsarena

    await reset()
    await set_ranking(200, 1)(ALICE)
    await set_ranking(200, 1)(BOB)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    message = await live_match_message()
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    try:
        await throw(challenge_inter, ALICE, "剪刀")
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    final = (
        f"<@{BOB}> 以 2:0 战胜 <@{ALICE}>，赢得 18 credits，2 进入奖池。 "
        f"<@{BOB}> +16 分，<@{ALICE}> 0 分"
    )
    assert message.embed.description == final + " 奖励发放失败或结果待核对，请联系管理员。"
    # Everything after the card edit ran as well.
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    assert f"<@{BOB}>  排名 #1" in loser_view.embed.fields[0].value
    assert any(
        sent["embed"] is not None and sent["embed"].title == "本场赛果"
        for sent in channel.sent
    )
    # The unpaid verdict stays stored for the retry on the next load.
    owed = one(await state())
    assert (owed["winner"], owed["prize"]) == (BOB, 18)
    assert not owed.get("paid")
    assert not cog._match_messages
    assert await balance(BOB) == 990
    await confirm_transfer(BOB, False)
    await cog._recover_guild(guild)
    assert await balance(BOB) == 1008
    assert (await state())["matches"] == {}
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    assert (await state())["season"] == 1


async def test_cross_midnight_result_belongs_to_the_new_season():
    # 跨零点才收尾的对局算新赛季的成绩：积分从 0 分起算并盖上新赛季的赛季号，
    # 收尾赛季按零点前的快照排名发奖；结算落地后个人页、排行榜与下一局都保留它。
    import rpsarena

    await reset()
    await set_ranking(200, 1)(ALICE)
    await set_ranking(150, 1)(BOB)
    await cog.config.guild(guild).pool.set(100)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "剪刀")
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    await throw(challenge_inter, ALICE, "石头")
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    # The season number waits for the settlement, the result does not: both
    # records are already the next season's, rated from the starting ratings.
    for member_id in (ALICE, BOB):
        assert await member_conf(member_id).season() == 1
        assert await member_conf(member_id).games() == 1
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(ALICE).losses() == 0
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(BOB).losses() == 1
    # The closing season keeps what the records held before the boundary.
    final = (await state())["season_final"]
    assert final[str(ALICE)]["rating"] == 200
    assert final[str(ALICE)]["games"] == 2
    assert final[str(BOB)]["rating"] == 150
    # The popup sent right after the match already reads the next season.
    winner_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    status = winner_view.embed.fields[0].value
    assert f"<@{ALICE}>  排名 #1 · 剩余 1008 credits · 积分 16（青铜）" in status
    assert f"<@{BOB}>  排名 #2 · 剩余 990 credits · 积分 0（青铜）" in status

    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 1
    assert data["season_final"] == {}
    # Rank 1 was paid on the snapshot (200), not on the 16 the match wrote.
    assert await balance(ALICE) == 1000 - 10 + 18 + 25
    assert await balance(BOB) == 1000 - 10 + 18
    # The new season keeps the cross-midnight result.
    text = await cog._record_text(guild, members[ALICE])
    assert "本赛季积分 16 分（青铜），1 局 1 胜 0 负。" in text
    rows = rpsarena._standings(await cog.config.all_members(guild), 1)
    assert [(row[0], row[1], row[4]) for row in rows] == [(ALICE, 16, 1), (BOB, 0, 1)]
    board = await cog._leaderboard_text(guild, ALICE)
    assert f"1. <@{ALICE}> — 16 分 青铜（1 局 1 胜 0 负）" in board
    assert f"2. <@{BOB}> — 0 分 青铜（1 局 0 胜 1 负）" in board

    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    # The next match of the new season continues from it instead of starting over.
    assert await member_conf(ALICE).rating() == 31
    assert await member_conf(ALICE).games() == 2
    assert await member_conf(ALICE).wins() == 2
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(BOB).games() == 2
    assert await member_conf(BOB).losses() == 2


async def test_settle_command_refuses_live_match():
    await reset()
    cmd = bot.get_command("猜拳天梯管理").get_command("结算赛季")
    assert cmd.requires.privilege_level is commands.PrivilegeLevel.ADMIN
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    ctx = FakeCtx(guild, channel)
    try:
        await cmd.callback(cog, ctx)
    except commands.UserFeedbackCheckFailure as exc:
        assert "对局进行中" in str(exc)
    else:
        raise AssertionError("settle must refuse a live match")
    assert (await state())["season"] == 0
    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    await cmd.callback(cog, ctx)
    assert (await state())["season"] == 1
    assert ctx.sent[-1].content == "本赛季已结算。"


async def test_code_command_appends_duplicates_and_clears():
    await reset()
    cmd = bot.get_command("猜拳天梯管理").get_command("兑换码")
    assert cmd.requires.privilege_level is commands.PrivilegeLevel.ADMIN
    ctx = FakeCtx(guild, channel)
    await cmd.callback(cog, ctx, 1, "AAA")
    assert await cog.config.guild(guild).codes() == {"1": ["AAA"]}
    assert ctx.sent[-1].content == "已加入第 1 名的兑换码，当前存有 1 个"
    assert "AAA" not in ctx.sent[-1].content
    await cmd.callback(cog, ctx, 1, "BBB")
    assert await cog.config.guild(guild).codes() == {"1": ["AAA", "BBB"]}
    assert ctx.sent[-1].content == "已加入第 1 名的兑换码，当前存有 2 个"
    await cmd.callback(cog, ctx, 1, "CCC")
    assert await cog.config.guild(guild).codes() == {"1": ["AAA", "BBB", "CCC"]}
    assert ctx.sent[-1].content == "已加入第 1 名的兑换码，当前存有 3 个"
    assert "CCC" not in ctx.sent[-1].content
    await cmd.callback(cog, ctx, 2, "TWO")
    assert await cog.config.guild(guild).codes() == {
        "1": ["AAA", "BBB", "CCC"],
        "2": ["TWO"],
    }

    await cmd.callback(cog, ctx, 1, "AAA")  # duplicate in the same rank
    assert ctx.sent[-1].content == "该兑换码已在队列中。"
    await cmd.callback(cog, ctx, 2, "BBB")  # duplicate in another rank
    assert ctx.sent[-1].content == "该兑换码已在队列中。"
    assert await cog.config.guild(guild).codes() == {
        "1": ["AAA", "BBB", "CCC"],
        "2": ["TWO"],
    }

    await cmd.callback(cog, ctx, 1, None)
    assert await cog.config.guild(guild).codes() == {"2": ["TWO"]}
    assert "已清除第 1 名" in ctx.sent[-1].content
    try:
        await cmd.callback(cog, ctx, 11, "BAD")
    except commands.UserFeedbackCheckFailure as exc:
        assert "1 到 10" in str(exc)
    else:
        raise AssertionError("rank 11 must be refused")
    assert await cog.config.guild(guild).codes() == {"2": ["TWO"]}


async def test_second_match_failed_withdrawal_refunds_only_challenger():
    # F1: a balance equal to before - stake is not proof that this match charged it.
    await reset()
    guild2 = FakeGuild(GUILD2_ID)
    channel2 = guild2.add_channel(FakeChannel(CHANNEL2_ID, guild2))
    panel2 = FakeMessage(MESSAGE2_ID)
    channel2.messages[MESSAGE2_ID] = panel2
    carol2 = guild2.add_member(FakeMember(CAROL, guild2, "carol"))
    bob2 = guild2.add_member(FakeMember(BOB, guild2, "bob"))
    cfg2 = cog.config.guild(guild2)
    for key, value in {
        "channel_id": CHANNEL2_ID,
        "message_id": MESSAGE2_ID,
        "pending": {},
        "matches": {},
        "pool": 0,
        "season": 0,
        "season_end": 0,
        "payouts": [],
        "codes": {},
    }.items():
        await getattr(cfg2, key).set(value)

    press_inter = FakeInteraction(carol2)
    press_inter.channel = channel2
    press_inter.message = panel2
    await choose(press_inter, "猜拳挑战")
    modal = next(
        entry["modal"] for entry in press_inter.outbox if entry["via"] == "response_modal"
    )
    modal.stake._value = "10"
    challenge_inter = FakeInteraction(carol2)
    challenge_inter.channel = channel2
    challenge_inter.message = None
    await modal.on_submit(challenge_inter)
    pending2 = (await cfg2.all())["pending"]
    assert len(pending2) == 1
    token = next(iter(pending2))
    assert pending2[token]["stake"] == 10
    cog._challenges[(GUILD2_ID, token)] = challenge_inter

    accept_inter = FakeInteraction(bob2)
    accept_inter.channel = channel2
    accept_inter.message = panel2
    real_withdraw = bank.withdraw_credits

    async def withdraw(member, amount):
        if member.id == BOB:
            await bank.set_balance(member, 0)  # the other match took it first
            raise ValueError("Insufficient funds")
        return await real_withdraw(member, amount)

    await bank.set_global(True)
    try:
        await bank.set_balance(members[CAROL], 1000)
        await bank.set_balance(members[BOB], 10)
        bank.withdraw_credits = withdraw
        try:
            await cog._accept(accept_inter, token)
        finally:
            bank.withdraw_credits = real_withdraw
        await confirm_transfer(BOB, target=guild2)
        await cog._recover_guild(guild2)
        data = await cfg2.all()
        assert data["matches"] == {}
        assert data["pending"] == {}
        assert await balance(CAROL) == 1000
        assert await balance(BOB) == 0
        assert any("扣款失败" in text for text in texts(accept_inter))
    finally:
        await bank.set_global(False)


async def test_cog_instances_share_guild_lock():
    import rpsarena

    await reset()
    other = rpsarena.RPSArena(bot)
    assert cog._lock(guild) is other._lock(guild)
    lock = cog._lock(guild)
    async with lock:
        assert other._lock(guild).locked()


async def test_two_instances_serialize_settlement():
    import rpsarena

    await reset()
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "slow",
        "before": [1000, 1000],
        "charged": [True, True],
    }
    await cog.config.guild(guild).matches.set({"slow": recorded})
    await bank.set_balance(members[ALICE], 990)
    await bank.set_balance(members[BOB], 990)
    real_deposit = bank.deposit_credits
    gate = asyncio.Event()

    async def slow_deposit(member, amount):
        if member.id == ALICE and amount == 18:
            gate.set()
            await asyncio.sleep(0.15)
        return await real_deposit(member, amount)

    other = rpsarena.RPSArena(bot)
    bank.deposit_credits = slow_deposit
    try:
        settle = asyncio.create_task(cog._settle_match(guild, recorded, ALICE, 10, ""))
        await asyncio.wait_for(gate.wait(), 2)
        recover = asyncio.create_task(other._recover_guild(guild))
        await asyncio.sleep(0.05)
        assert not recover.done()  # the shared guild lock is held by _settle_match
        await asyncio.wait_for(settle, 5)
        await asyncio.wait_for(recover, 5)
    finally:
        bank.deposit_credits = real_deposit
    data = await state()
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert data["pool"] == 2
    assert data["matches"] == {}


async def test_unload_leaves_inflight_match_for_recovery():
    import rpsarena

    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    assert (await state())["matches"] != {}
    cog.cog_unload()
    await asyncio.wait_for(task, 5)
    data = await state()
    assert data["matches"] != {}
    assert one(data)["charged"] == [True, True]
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    fresh = rpsarena.RPSArena(bot)
    await fresh._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert (await state())["matches"] == {}
    cog._unloaded = False
    cog._round_views.clear()


async def test_close_cancelled_match_settles_nothing():
    # B: a close with an unfinished refund cancels the match for good.
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        if member.id == BOB:
            raise RuntimeError("storage down")
        return await real_deposit(member, amount)

    bank.deposit_credits = deposit
    try:
        try:
            await cog._close(type("Ctx", (), {"guild": guild})())
        except commands.UserFeedbackCheckFailure as exc:
            assert "无法结清" in str(exc)
        else:
            raise AssertionError("close must refuse an unfinished refund")
    finally:
        bank.deposit_credits = real_deposit
    data = await state()
    assert one(data)["cancelled"] is True
    assert one(data)["charged"] == [False, True]
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 990

    # The cancelled match must stop before its next user-visible action, so the late
    # pick cannot revive it or settle it as a win.
    message = match_message(one(data))
    edits = message.edits
    out_before = len(challenge_inter.outbox)
    await throw(challenge_inter, ALICE, "剪刀")
    await asyncio.wait_for(task, 5)
    data = await state()
    assert one(data)["cancelled"] is True
    assert data["pool"] == 0
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 990
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert message.edits == edits
    assert len(challenge_inter.outbox) == out_before

    await confirm_transfer(BOB)
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert (await state())["matches"] == {}


async def test_modal_submit_without_message_uses_captured_panel():
    # F3: a modal submit has no message; the panel id captured on press is used instead.
    await reset()
    modal = await challenge_modal(ALICE)
    inter = await submit_stake(ALICE, 10, modal)
    assert inter.message is None
    token, record = await single_pending()
    assert record["stake"] == 10

    await cog.config.guild(guild).pending.set({})
    modal = await challenge_modal(ALICE)
    await cog.config.guild(guild).message_id.set(MESSAGE_ID + 1)
    inter = await submit_stake(ALICE, 10, modal)
    assert (await state())["pending"] == {}
    assert any("已失效" in text for text in texts(inter))
    assert await balance(ALICE) == 1000


async def test_daily_claim_once_per_beijing_day():
    import rpsarena

    await reset(balances={ALICE: 0})
    late = calendar.timegm((2026, 1, 1, 15, 59, 59))  # 23:59:59 Beijing
    midnight = calendar.timegm((2026, 1, 1, 16, 0, 0))  # 00:00:00 Beijing next day
    # The claim day rolls over at Beijing midnight, one second after the last second.
    assert rpsarena._beijing_day(late) + 1 == rpsarena._beijing_day(midnight)
    assert rpsarena._next_boundary(late) == midnight
    assert rpsarena._next_boundary(midnight) == midnight + 86400

    import time as time_module

    real_time = time_module.time
    try:
        time_module.time = lambda: late
        inter = await claim(ALICE)
        assert await balance(ALICE) == 200
        assert any(
            "领取成功：+200 credits，当前余额 200。" in text for text in texts(inter)
        )
        inter = await claim(ALICE)
        assert await balance(ALICE) == 200
        assert any("今天已经领过了" in text for text in texts(inter))
        await bank.set_balance(members[ALICE], 0)
        time_module.time = lambda: midnight
        inter = await claim(ALICE)
        assert await balance(ALICE) == 200
        assert any("当前余额 200。" in text for text in texts(inter))
    finally:
        time_module.time = real_time

    await set_ranking(200, 1)(ALICE)
    await cog.config.guild(guild).pool.set(100)
    await cog.config.guild(guild).season_end.set(late)
    patch_guild_lookup()
    try:
        await cog._season_tick(now=late)
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 1
    assert data["season_end"] == midnight
    patch_guild_lookup()
    try:
        await cog._season_tick(now=midnight)
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 2
    assert data["season_end"] == midnight + 86400


async def test_daily_claim_stale_panel_and_cap():
    await reset()
    inter = FakeInteraction(members[ALICE])
    inter.message = FakeMessage(MESSAGE_ID + 1)
    await press(panel_view(), "每日领取", inter)
    assert await balance(ALICE) == 1000
    assert any("已失效" in text for text in texts(inter))

    await bank.set_balance(members[ALICE], 0)
    await bank.set_max_balance(100, guild)
    inter = await claim(ALICE)
    assert await balance(ALICE) == 0
    assert any("上限" in text for text in texts(inter))
    await bank.set_max_balance(default_max_balance, guild)


async def test_daily_claim_deposit_failure_keeps_the_day():
    import rpsarena

    await reset(balances={ALICE: 0})
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    try:
        inter = await claim(ALICE)
    finally:
        bank.deposit_credits = real_deposit
    assert await balance(ALICE) == 0
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    assert any("领取未成功" in text for text in texts(inter))
    inter = await claim(ALICE)
    assert await balance(ALICE) == 0
    assert any("今天已经领过了" in text for text in texts(inter))


async def test_daily_claim_uses_currency_name():
    await reset(balances={ALICE: 0})
    await bank.set_currency_name("桃贝", guild)
    await cog._refresh(guild)
    assert field_value("救济金") == (
        "余额低于 5 桃贝 时可领 200 桃贝（每天 00:00 北京时间刷新）"
    )
    labels = [getattr(button, "label", None) for button in panel_message.view.children]
    assert "每日领取" in labels
    inter = await claim(ALICE)
    assert await balance(ALICE) == 200
    assert any(
        "领取成功：+200 桃贝，当前余额 200。" in text for text in texts(inter)
    )


async def test_daily_claim_takes_one_allowance_under_contention():
    import rpsarena

    await reset(balances={ALICE: 4})
    driver = cog.config._driver
    real_save = driver._save
    writing = asyncio.Event()
    release = asyncio.Event()

    async def slow_save():
        writing.set()
        await release.wait()
        await real_save()

    # Another write of this cog's config holds the JSON driver lock, so every press gets
    # past the claim_day read before any press can write the new day.
    driver._save = slow_save
    try:
        writer = asyncio.create_task(cog.config.guild(guild).season_end.set(0))
        await asyncio.wait_for(writing.wait(), 2)
        tasks = []
        for _ in range(8):
            tasks.append(asyncio.create_task(claim(ALICE)))
        for _ in range(10):
            await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(writer, 2)
        inters = await asyncio.gather(*tasks)
    finally:
        driver._save = real_save
    assert await balance(ALICE) == 204
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    assert sum(1 for inter in inters if any("领取成功" in text for text in texts(inter))) == 1


async def test_daily_claim_survives_match_settlement():
    import rpsarena

    await reset(balances={ALICE: 4})
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "slow",
        "before": [1000, 1000],
        "charged": [True, True],
    }
    await cog.config.guild(guild).matches.set({"slow": recorded})
    await bank.set_balance(members[ALICE], 4)
    await bank.set_balance(members[BOB], 990)
    reached = asyncio.Event()
    gate = asyncio.Event()
    real_member_from_ids = cog.config.member_from_ids

    def gated(guild_id, member_id):
        return GatedMemberGroup(real_member_from_ids(guild_id, member_id), reached, gate)

    cog.config.member_from_ids = gated
    settle = asyncio.create_task(cog._settle_match(guild, recorded, BOB, 10, ""))
    try:
        await asyncio.wait_for(reached.wait(), 2)
        press = asyncio.create_task(claim(ALICE))
        await asyncio.sleep(0.05)
        assert not press.done()  # the claim waits for the guild lock
        gate.set()
        await asyncio.wait_for(settle, 5)
        inter = await asyncio.wait_for(press, 5)
    finally:
        cog.config.member_from_ids = real_member_from_ids
    assert await balance(ALICE) == 204
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    assert any("领取成功" in text for text in texts(inter))


async def test_daily_claim_global_bank_pays_a_user_once():
    await reset()
    guild2 = FakeGuild(GUILD2_ID)
    channel2 = guild2.add_channel(FakeChannel(CHANNEL2_ID, guild2))
    panel2 = FakeMessage(MESSAGE2_ID)
    channel2.messages[MESSAGE2_ID] = panel2
    alice2 = guild2.add_member(FakeMember(ALICE, guild2, "alice"))
    cfg2 = cog.config.guild(guild2)
    for key, value in {
        "channel_id": CHANNEL2_ID,
        "message_id": MESSAGE2_ID,
        "pending": {},
        "matches": {},
        "pool": 0,
        "season": 0,
        "season_end": 0,
        "payouts": [],
        "codes": {},
    }.items():
        await getattr(cfg2, key).set(value)

    await bank.set_global(True)
    try:
        await bank.set_balance(members[ALICE], 0)
        inter = await claim(ALICE)
        assert await balance(ALICE) == 200
        assert any("领取成功" in text for text in texts(inter))

        inter2 = FakeInteraction(alice2)
        inter2.channel = channel2
        inter2.message = panel2
        await press(panel_view(), "每日领取", inter2)
        assert await balance(ALICE) == 200
        assert any("今天已经领过了" in text for text in texts(inter2))
    finally:
        await bank.set_global(False)


async def test_accept_refused_after_season_end():
    await reset(season_end=int(time.time()) - 1)
    challenge_inter = await challenge(ALICE)
    inter = await press_accept(BOB)
    select = accept_view(inter).children[0]
    select._values = [select.options[0].value]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    await select.callback(accept_inter)
    data = await state()
    token, record = await single_pending()
    assert record["challenger_id"] == ALICE
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert any("赛季结算中" in text for text in texts(accept_inter))

    assert await cog._settle_season(guild) is True
    assert (await state())["season"] == 1
    assert (await state())["pending"] == {}
    # The challenge cleared by the settlement cannot be accepted any more.
    stale = FakeInteraction(members[BOB])
    stale.message = None
    select._values = [token]
    await select.callback(stale)
    assert any("已失效" in text for text in texts(stale))
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert (await state())["matches"] == {}


async def test_refund_intent_pays_once_after_crash():
    recorded = dict(CRASHED)
    await reset(matches={"crash": recorded}, balances={ALICE: 990, BOB: 990})
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        result = await real_deposit(member, amount)
        if member.id == ALICE:
            raise RuntimeError("crash after the refund")
        return result

    bank.deposit_credits = deposit
    try:
        await cog._cancel_match(guild, recorded, "对局异常")
    finally:
        bank.deposit_credits = real_deposit
    data = await state()
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert one(data)["charged"] == [True, False]
    assert one(data)["refunding"] == [True, False]
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    await confirm_transfer(ALICE, True)
    await cog._recover_guild(guild)
    assert (await state())["matches"] == {}


async def test_refund_moved_balance_pays_nothing_and_logs():
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "crash",
        "before": [1000, 1000],
        "charged": [True, True],
        "refunding": [True, False],
    }
    await reset(matches={"crash": recorded}, balances={ALICE: 1050, BOB: 990})
    handler = capture_logs()
    try:
        await cog._cancel_match(guild, recorded, "对局异常")
    finally:
        release_logs(handler)
    assert await balance(ALICE) == 1050
    assert await balance(BOB) == 1000
    assert (await single_match())["refunding"] == [True, False]
    assert any("unresolved" in record.getMessage() for record in handler.records)


async def test_prize_intent_pays_once_after_crash():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        result = await real_deposit(member, amount)
        if member.id == ALICE and amount == 18:
            raise RuntimeError("crash after the prize")
        return result

    bank.deposit_credits = deposit
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    assert await balance(ALICE) == 1008
    assert (await single_match())["paying"] is True
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1008
    await confirm_transfer(ALICE, True)
    await cog._recover_guild(guild)
    assert (await state())["matches"] == {}


async def test_prize_moved_balance_pays_nothing_and_logs():
    recorded = {**CRASHED, "winner": ALICE, "prize": 18, "fee": 2, "paying": True}
    await reset(matches={"crash": recorded}, balances={ALICE: 950, BOB: 990})
    handler = capture_logs()
    try:
        await cog._recover_guild(guild)
    finally:
        release_logs(handler)
    assert await balance(ALICE) == 950
    assert (await single_match())["paying"]
    assert any("unresolved" in record.getMessage() for record in handler.records)


async def test_season_payout_intent_pays_once_after_crash():
    await reset(
        balances={ALICE: 1000},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[{"id": ALICE, "rank": 1, "amount": 250, "code": "", "before": 1000}],
    )
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        result = await real_deposit(member, amount)
        raise RuntimeError("crash after the payout")

    bank.deposit_credits = deposit
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        bank.deposit_credits = real_deposit
    assert await balance(ALICE) == 1250
    data = await state()
    assert len(data["payouts"]) == 1
    assert data["payouts"][0]["paying"] is True

    await confirm_transfer(ALICE, True)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    assert await balance(ALICE) == 1250
    assert (await state())["payouts"] == []
    assert f"1. <@{ALICE}> — 250 credits" in channel.sent[-1]["content"]


async def test_payout_blocked_by_cap_returns_to_pool():
    await reset(
        balances={ALICE: 1000},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[{"id": ALICE, "rank": 1, "amount": 250, "code": "", "before": 1000}],
    )
    await bank.set_max_balance(1100, guild)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        await bank.set_max_balance(default_max_balance, guild)
    data = await state()
    assert await balance(ALICE) == 1000
    assert data["payouts"] == []
    assert data["pool"] == 1000
    summary = channel.sent[-1]["content"]
    assert f"1. <@{ALICE}> — " in summary
    assert "退回奖池" in summary


async def test_already_paid_payout_still_dms_its_code():
    await reset(
        balances={ALICE: 1250},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[
            {
                "id": ALICE,
                "rank": 1,
                "amount": 250,
                "code": "CODE-ONE",
                "before": 1000,
                "paying": True,
            }
        ],
    )
    await confirm_transfer(ALICE, True)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == ["恭喜你成为今日黑暗决斗的王者！这是网关邀请码：CODE-ONE\n注册网址 https://gateway.apercus.ai"]
    assert await balance(ALICE) == 1250
    data = await state()
    assert data["payouts"] == []
    assert f"1. <@{ALICE}> — 250 credits" in channel.sent[-1]["content"]
    assert data["codes"] == {}


async def test_accept_unload_abort_refunds_the_stakes():
    await reset()
    await challenge(ALICE)
    real_withdraw = bank.withdraw_credits

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        cog._unloaded = True  # the reload happens between the withdrawal and _play
        return result

    bank.withdraw_credits = withdraw
    try:
        task, accept_inter = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        bank.withdraw_credits = real_withdraw
    data = await state()
    assert data["matches"] == {}
    assert data["pending"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    cog._unloaded = False


async def test_old_season_rating_starts_from_zero():
    await reset(season=1)
    await member_conf(ALICE).rating.set(1400)
    await member_conf(ALICE).wins.set(5)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(ALICE).season() == 1
    assert await member_conf(BOB).season() == 1


async def test_modal_rejects_superscript_digit():
    await reset()
    inter = await submit_stake(ALICE, "²")
    assert any("押注必须是" in text for text in texts(inter))
    assert (await state())["pending"] == {}
    assert await balance(ALICE) == 1000


async def test_delivered_code_is_single_use():
    await reset(balances={ALICE: 1000})
    await set_ranking(200, 1)(ALICE)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": "CODE-ONE"})
    await cfg.season_end.set(int(time.time()) - 1)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == ["恭喜你成为今日黑暗决斗的王者！这是网关邀请码：CODE-ONE\n注册网址 https://gateway.apercus.ai"]
    assert await cfg.codes() == {}

    members[ALICE].dms.clear()
    await member_conf(ALICE).rating.set(200)
    await member_conf(ALICE).wins.set(1)
    await member_conf(ALICE).season.set(1)
    await cfg.pool.set(100)
    await cfg.season_end.set(int(time.time()) - 1)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == []
    assert await cfg.codes() == {}
    assert (await state())["season"] == 2


async def test_public_result_hides_throws():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    final = message.embed.description
    assert final.startswith(
        f"<@{ALICE}> 以 2:0 战胜 <@{BOB}>，赢得 18 credits，2 进入奖池"
    )
    await set_ranking(200, 1)(ALICE)
    await cog.config.guild(guild).pool.set(100)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    summary = channel.sent[-1]["content"]
    assert f"<@{ALICE}>" in summary
    public = [panel_message.embed.title, panel_message.embed.description or ""]
    public += [f"{field.name} {field.value}" for field in panel_message.embed.fields]
    public += [message.embed.title, final]
    public += [f"{field.name} {field.value}" for field in message.embed.fields]
    public += [summary]
    for text in public:
        for word in ("石头", "剪刀", "布"):
            assert word not in text, (word, text)
    private = "\n".join(
        entry["content"] or ""
        for entry in challenge_inter.outbox + accept_inter.outbox
        if entry.get("ephemeral")
    )
    assert "石头" in private and "剪刀" in private


async def test_two_matches_run_and_settle_independently():
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 2.0
    challenge_a = await challenge(ALICE)
    pending = (await state())["pending"]
    token_a = next(
        token for token, record in pending.items() if record["challenger_id"] == ALICE
    )
    task_a, accept_a = await accept_start(BOB, token_a)
    challenge_b = await challenge(CAROL)
    pending = (await state())["pending"]
    token_b = next(
        token for token, record in pending.items() if record["challenger_id"] == CAROL
    )
    task_b, accept_b = await accept_start(DAVE, token_b)
    await wait_throw_view(accept_a, BOB)
    await wait_throw_view(accept_b, DAVE)
    records = await match_records()
    assert len(records) == 2
    assert panel_message.embed.description == panel_description(running=2)

    async def current_cards():
        # Each game's update can push the other card up in the shared channel.
        await wait_throw_view(accept_a, BOB)
        await wait_throw_view(accept_b, DAVE)
        active = {r["p1"]: match_message(r) for r in (await match_records()).values()}
        return active[ALICE], active[CAROL]

    # Both matches play their three rounds inside the same round windows.
    await play_rounds(challenge_a, accept_a, ALICE, BOB, [("石头", "剪刀")])
    await play_rounds(challenge_b, accept_b, CAROL, DAVE, [("石头", "剪刀")])
    message_a, message_b = await current_cards()
    await wait_description(
        message_a, f"第 1 局：<@{ALICE}> 胜，比分 1:0。第 2 局进行中。"
    )
    await wait_description(
        message_b, f"第 1 局：<@{CAROL}> 胜，比分 1:0。第 2 局进行中。"
    )

    await play_rounds(challenge_a, accept_a, ALICE, BOB, [("剪刀", "石头")])
    await play_rounds(challenge_b, accept_b, CAROL, DAVE, [("剪刀", "石头")])
    message_a, message_b = await current_cards()
    await wait_description(
        message_a, f"第 2 局：<@{BOB}> 胜，比分 1:1。第 3 局进行中。"
    )
    await wait_description(
        message_b, f"第 2 局：<@{DAVE}> 胜，比分 1:1。第 3 局进行中。"
    )

    await play_rounds(challenge_a, accept_a, ALICE, BOB, [("石头", "剪刀")])
    await play_rounds(challenge_b, accept_b, CAROL, DAVE, [("石头", "剪刀")])
    await asyncio.wait_for(task_a, 5)
    await asyncio.wait_for(task_b, 5)

    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert await balance(CAROL) == 1008
    assert await balance(DAVE) == 990
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert await member_conf(CAROL).rating() == 16
    assert await member_conf(DAVE).rating() == 0
    assert await match_records() == {}
    assert (await state())["pool"] == 4
    assert panel_message.embed.description == panel_description()
    assert "以 2:1 战胜" in message_a.embed.description
    assert "以 2:1 战胜" in message_b.embed.description


async def test_one_challenge_and_one_match_per_player():
    await reset()
    challenge_inter = await challenge(ALICE)
    inter = await press_challenge(ALICE)
    assert any("你已有挑战正在等待应战" in text for text in texts(inter))
    assert not any(entry["via"] == "response_modal" for entry in inter.outbox)
    assert len((await state())["pending"]) == 1

    task, accept_inter = await accept_start(BOB)
    await throw(accept_inter, BOB, "石头")
    await challenge(CAROL)  # a third player may open one while the match runs
    for player_id in (ALICE, BOB):
        inter = await press_challenge(player_id)
        assert any("你已有对局正在进行" in text for text in texts(inter))
        assert not any(entry["via"] == "response_modal" for entry in inter.outbox)

    # BOB cannot join a second match through CAROL's challenge.
    inter = FakeInteraction(members[BOB])
    await choose(inter, "猜拳应战")
    assert any("你已有对局正在进行" in text for text in texts(inter))
    assert len(await match_records()) == 1

    await throw(challenge_inter, ALICE, "剪刀")
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")])
    await asyncio.wait_for(task, 5)
    assert (await state())["matches"] == {}

    dave_challenge = await challenge(DAVE)
    pending = (await state())["pending"]
    assert len(pending) == 2
    by_player = {record["challenger_id"]: token for token, record in pending.items()}

    inter = await press_accept(CAROL)
    select = accept_view(inter).children[0]
    assert [option.value for option in select.options] == [by_player[DAVE]]
    select._values = [by_player[DAVE]]
    carol_accept = FakeInteraction(members[CAROL])
    carol_accept.message = None
    accept_task = asyncio.create_task(select.callback(carol_accept))
    await play_rounds(
        dave_challenge, carol_accept, DAVE, CAROL, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(accept_task, 5)
    # DAVE's challenge was taken and CAROL's own one was dropped.
    assert (await state())["pending"] == {}
    assert (await state())["matches"] == {}
    assert await balance(CAROL) == 990
    assert await balance(DAVE) == 1008


async def test_accept_select_lists_other_challenges():
    await reset()
    await challenge(ALICE, 10)
    bob_challenge = await challenge(BOB, 5)
    await challenge(CAROL, 20)
    pending = (await state())["pending"]
    by_player = {record["challenger_id"]: token for token, record in pending.items()}

    inter = await press_accept(ALICE)
    view = accept_view(inter)
    select = view.children[0]
    assert view.presser_id == ALICE
    assert view.timeout == 60
    assert [option.label for option in select.options] == [
        "bob 押注 5",
        "carol 押注 20",
    ]
    assert [option.value for option in select.options] == [
        by_player[BOB],
        by_player[CAROL],
    ]
    assert all(
        option.description.startswith("发出于 ") and option.description.endswith(" 秒前")
        for option in select.options
    )
    assert await view.interaction_check(FakeInteraction(members[ALICE])) is True
    assert await view.interaction_check(FakeInteraction(members[BOB])) is False

    # Taken in the meantime: another player accepts BOB's challenge first.
    dave_task, dave_accept = await accept_start(DAVE, by_player[BOB])
    await wait_throw_view(dave_accept, DAVE)

    stale_inter = FakeInteraction(members[ALICE])
    stale_inter.message = None
    select._values = [by_player[BOB]]
    await select.callback(stale_inter)
    assert any("挑战已失效" in text for text in texts(stale_inter))
    assert await balance(ALICE) == 1000
    records = await match_records()
    players = {record["p1"] for record in records.values()}
    players |= {record["p2"] for record in records.values()}
    assert ALICE not in players

    # Expired in the meantime: the token is gone from pending.
    expiring = await press_accept(ALICE)
    expiring_select = accept_view(expiring).children[0]
    assert [option.value for option in expiring_select.options] == [by_player[CAROL]]
    pending = dict((await state())["pending"])
    pending.pop(by_player[CAROL])
    await cog.config.guild(guild).pending.set(pending)
    expired_inter = FakeInteraction(members[ALICE])
    expired_inter.message = None
    expiring_select._values = [by_player[CAROL]]
    await expiring_select.callback(expired_inter)
    assert any("挑战已失效" in text for text in texts(expired_inter))
    assert await balance(ALICE) == 1000
    assert by_player[ALICE] in (await state())["pending"]

    await play_rounds(
        bob_challenge, dave_accept, BOB, DAVE, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(dave_task, 5)

    # At most the 25 oldest challenges are offered.
    await cog.config.guild(guild).pending.set(
        {
            "t%02d" % index: {
                "challenger_id": 9000 + index,
                "stake": 5,
                "at": 1000 + index,
            }
            for index in range(26)
        }
    )
    inter = await press_accept(DAVE)
    options = accept_view(inter).children[0].options
    assert len(options) == 25
    assert [option.value for option in options] == ["t%02d" % index for index in range(25)]


async def test_public_match_message_updates_per_round():
    import rpsarena

    await reset()
    challenge_inter = await challenge(ALICE)
    assert len(channel.sent) == 1
    invite = channel.messages[channel.last_message_id]
    assert invite.embed.title == "猜拳挑战"
    assert invite.edits == 0
    assert isinstance(invite.view, rpsarena.InvitationView)

    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    assert len(channel.sent) == 1
    message = await live_match_message()
    assert message.id == invite.id
    assert message.view is None
    posted = message.embed
    assert posted.title == "对阵"
    assert [(field.name, field.value) for field in posted.fields] == [
        ("挑战方", f"<@{ALICE}>"),
        ("应战方", f"<@{BOB}>"),
        ("押注", "10 credits"),
    ]
    assert posted.description == "第 1 局进行中"
    assert message.edits == 1

    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await wait_description(
        message, f"第 1 局：<@{ALICE}> 胜，比分 1:0。第 2 局进行中。"
    )
    assert len(channel.sent) == 1
    assert message.edits == 2
    assert message.view is None

    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "石头")])
    await wait_description(message, "第 2 局平局，重新出拳。比分 1:0。")
    assert len(channel.sent) == 1
    assert message.edits == 3
    assert message.view is None

    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头")])
    await wait_description(
        message, f"第 2 局：<@{BOB}> 胜，比分 1:1。第 3 局进行中。"
    )
    assert len(channel.sent) == 1
    assert message.edits == 4
    assert message.view is None

    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await asyncio.wait_for(task, 5)
    final = message.embed.description
    assert final.startswith(
        f"<@{ALICE}> 以 2:1 战胜 <@{BOB}>，赢得 18 credits，2 进入奖池"
    )
    assert f"<@{ALICE}> +16 分，<@{BOB}> 0 分" in final
    assert message.edits == 5
    assert message.view is None
    assert len(channel.sent) == 2
    result_msg = channel.messages[channel.last_message_id]
    result = result_msg.embed
    assert result.title == "本场赛果"
    assert isinstance(result_msg.view, rpsarena.NextChallengeView)
    assert f"<@{ALICE}> 以 2:1 战胜 <@{BOB}>" in result.description
    assert "胜者获得 18 credits" in result.description
    assert f"<@{ALICE}> +16 分，<@{BOB}> 0 分" in result.description

    public = [posted.title, posted.description or "", result.description]
    public += [f"{field.name} {field.value}" for field in posted.fields]
    public += [embed.description or "" for embed in message.history if embed is not None]
    public += [panel_message.embed.description or ""]
    for text in public:
        for word in ("石头", "剪刀", "布"):
            assert word not in text, (word, text)


async def test_public_message_failure_does_not_affect_stakes():
    await reset()
    real_send = channel.send

    async def failing_send(*args, **kwargs):
        raise RuntimeError("network down")

    channel.send = failing_send
    try:
        challenge_inter = await challenge(ALICE)
        task, accept_inter = await accept_start(BOB)
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        channel.send = real_send
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}
    assert (await state())["pool"] == 2

    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()

    async def failing_edit(*args, **kwargs):
        raise RuntimeError("network down")

    message.edit = failing_edit
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}
    assert (await state())["pool"] == 2


async def test_close_two_matches_refunds_each_once():
    await reset()
    challenge_a, accept_a, task_a, record_a = await start_match(ALICE, BOB)
    challenge_b, accept_b, task_b, record_b = await start_match(CAROL, DAVE)
    assert len(await match_records()) == 2
    message_a = match_message(record_a)
    message_b = match_message(record_b)
    assert message_a.embed.description == "第 1 局进行中"
    assert message_b.embed.description == "第 1 局进行中"

    await cog._close(type("Ctx", (), {"guild": guild})())
    data = await state()
    assert data["matches"] == {}
    assert data["pending"] == {}
    for member_id in (ALICE, BOB, CAROL, DAVE):
        assert await balance(member_id) == 1000
    assert message_a.embed.description == "对局因关闭天梯取消，押注已退回。"
    assert message_b.embed.description == "对局因关闭天梯取消，押注已退回。"

    # The close stopped the throw views, so no later pick can restart either match.
    edits_a, edits_b = message_a.edits, message_b.edits
    out_a, out_b = len(accept_a.outbox), len(accept_b.outbox)
    await asyncio.wait_for(task_a, 5)
    await asyncio.wait_for(task_b, 5)
    for member_id in (ALICE, BOB, CAROL, DAVE):
        assert await balance(member_id) == 1000
    assert await match_records() == {}
    assert message_a.edits == edits_a
    assert message_b.edits == edits_b
    assert len(accept_a.outbox) == out_a
    assert len(accept_b.outbox) == out_b


async def test_reload_mid_two_matches_recovers_both():
    import rpsarena

    await reset()
    await challenge(ALICE)
    task_a, accept_a = await accept_start(BOB)
    await wait_throw_view(accept_a, BOB)
    await challenge(CAROL)
    task_b, accept_b = await accept_start(DAVE)
    await wait_throw_view(accept_b, DAVE)
    records = await match_records()
    assert len(records) == 2
    messages = [match_message(record) for record in records.values()]

    cog.cog_unload()
    await asyncio.wait_for(task_a, 5)
    await asyncio.wait_for(task_b, 5)
    data = await state()
    assert len(data["matches"]) == 2
    assert all(record["charged"] == [True, True] for record in data["matches"].values())

    fresh = rpsarena.RPSArena(bot)
    await fresh._recover_guild(guild)
    assert (await state())["matches"] == {}
    for member_id in (ALICE, BOB, CAROL, DAVE):
        assert await balance(member_id) == 1000
    for message in messages:
        assert message.embed.description == "对局因重启取消，押注已退回。"
    cog._unloaded = False
    cog._round_views.clear()


async def test_panel_description_counts():
    import rpsarena

    await reset()
    await cog._refresh(guild)
    await drain()
    assert panel_message.embed.description == panel_description()
    assert pending_field() is None

    alice_challenge = await challenge(ALICE)
    assert pending_labels() == [f"<@{ALICE}> 押注 10"]
    await challenge(DAVE)
    assert pending_labels() == [f"<@{DAVE}> 押注 10", f"<@{ALICE}> 押注 10"]

    rpsarena.WAIT_UNIT = 0.03
    await challenge(BOB)
    assert pending_labels() == [
        f"<@{BOB}> 押注 10",
        f"<@{DAVE}> 押注 10",
        f"<@{ALICE}> 押注 10",
    ]
    await asyncio.sleep(0.15)
    assert pending_labels() == [f"<@{DAVE}> 押注 10", f"<@{ALICE}> 押注 10"]

    task, accept = await accept_start(CAROL)
    await wait_throw_view(accept, CAROL)
    await drain()
    assert panel_message.embed.description == panel_description(running=1)
    assert pending_labels() == [f"<@{DAVE}> 押注 10"]
    await play_rounds(
        alice_challenge, accept, ALICE, CAROL, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    await drain()
    assert panel_message.embed.description == panel_description()
    assert pending_labels() == [f"<@{DAVE}> 押注 10"]


async def test_settlement_is_idempotent_per_match_token():
    await reset()
    alice_challenge = await challenge(ALICE)
    task_a, accept_a = await accept_start(BOB)
    await wait_throw_view(accept_a, BOB)
    carol_challenge = await challenge(CAROL)
    task_b, accept_b = await accept_start(DAVE)
    await wait_throw_view(accept_b, DAVE)
    records = await match_records()
    assert len(records) == 2
    record_a = next(record for record in records.values() if record["p1"] == ALICE)

    await play_rounds(
        alice_challenge, accept_a, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task_a, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["pool"] == 2

    # Settling the same token again must do nothing while the other match is live.
    await cog._settle_match(guild, record_a, ALICE, 10, "重复结算")
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["pool"] == 2
    records = await match_records()
    assert len(records) == 1
    record_b = next(iter(records.values()))
    assert {record_b["p1"], record_b["p2"]} == {CAROL, DAVE}

    await play_rounds(
        carol_challenge, accept_b, CAROL, DAVE, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task_b, 5)
    assert await balance(CAROL) == 1008
    assert await balance(DAVE) == 990
    assert (await state())["pool"] == 4
    assert await match_records() == {}


async def test_failed_payout_recovery_rewrites_public_message():
    # F1: the next load pays the prize and rewrites the message with the final result.
    await reset()
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    message = match_message(record)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    expected = (
        f"<@{ALICE}> 以 2:0 战胜 <@{BOB}>，赢得 18 credits，2 进入奖池。"
        f" <@{ALICE}> +16 分，<@{BOB}> 0 分"
    )
    bank.deposit_credits = deposit
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    assert message.embed.description == expected + " 奖励发放失败或结果待核对，请联系管理员。"
    stored = await single_match()
    assert stored["winner"] == ALICE
    assert stored["paying"] is True
    assert stored.get("text") == expected
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert message.embed.description == expected


async def test_verdict_crash_recovery_rewrites_public_message():
    # F1: a record carrying a verdict is paid and its message shows the final result.
    expected = (
        f"<@{ALICE}> 以 2:0 战胜 <@{BOB}>，赢得 18 credits，2 进入奖池。"
        f" <@{ALICE}> +16 分，<@{BOB}> 0 分"
    )
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "crash",
        "before": [1000, 1000],
        "charged": [True, True],
        "winner": ALICE,
        "prize": 18,
        "fee": 2,
        "paying": True,
        "message_id": 777002,
        "text": expected,
    }
    await reset(matches={"crash": recorded}, balances={ALICE: 990, BOB: 990}, pool=2)
    public = FakeMessage(777002)
    channel.messages[777002] = public
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert public.embed.description == expected


async def test_load_clears_pending_and_refreshes_panel():
    # F2: a restart with waiting challenges must show the cleared count on the panel.
    await reset(
        pending={
            "a": {"challenger_id": ALICE, "stake": 10, "at": 1000},
            "b": {"challenger_id": BOB, "stake": 10, "at": 1001},
        }
    )
    await cog._refresh(guild)
    assert pending_labels() == [f"<@{BOB}> 押注 10", f"<@{ALICE}> 押注 10"]
    patch_guild_lookup()
    try:
        await cog.cog_load()
    finally:
        unpatch_guild_lookup()
    assert (await state())["pending"] == {}
    assert panel_message.embed.description == panel_description()
    assert pending_field() is None


async def test_refused_close_refreshes_panel():
    # F2/F4: a close that refuses on an unsettled refund refreshes the counts it changed.
    await reset()
    challenge_a, accept_a, task_a, record_a = await start_match(ALICE, BOB)
    challenge_b, accept_b, task_b, record_b = await start_match(CAROL, DAVE)
    await drain()
    assert panel_message.embed.description == panel_description(running=2)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        if member.id == DAVE:
            raise RuntimeError("storage down")
        return await real_deposit(member, amount)

    bank.deposit_credits = deposit
    try:
        try:
            await cog._close(type("Ctx", (), {"guild": guild})())
        except commands.UserFeedbackCheckFailure as exc:
            assert "无法结清" in str(exc)
        else:
            raise AssertionError("close must refuse an unfinished refund")
    finally:
        bank.deposit_credits = real_deposit
    await drain()
    assert panel_message.embed.description == panel_description(running=1)
    assert match_message(record_a).embed.description == "对局因关闭天梯取消，押注已退回。"
    for view in list(cog._round_views):
        view.stop()
        for event in view.round.events.values():
            event.set()
    await asyncio.wait_for(task_a, 5)
    await asyncio.wait_for(task_b, 5)
    data = await state()
    assert len(data["matches"]) == 1
    assert one(data)["cancelled"] is True
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await balance(CAROL) == 1000
    assert await balance(DAVE) == 990


async def test_unload_during_defer_posts_no_match_message():
    # F3: a reload before the match message is updated leaves no stale active match message.
    import rpsarena

    await reset()
    await challenge(ALICE)
    pending = (await state())["pending"]
    token, record = next(iter(pending.items()))
    inv = channel.messages[record["message_id"]]
    sent_before = len(channel.sent)
    assert inv.edits == 0

    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    real_defer = accept_inter.response.defer

    async def defer_then_reload(**kwargs):
        result = await real_defer(**kwargs)
        cog.cog_unload()
        fresh = rpsarena.RPSArena(bot)
        await fresh._recover_guild(guild)
        return result

    accept_inter.response.defer = defer_then_reload
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(task, 5)
    finally:
        accept_inter.response.defer = real_defer
    assert len(channel.sent) == sent_before
    assert inv.edits == 1
    assert inv.embed.title == "对阵"
    assert inv.embed.description == "对局因重启取消，押注已退回。"
    assert not any(embed and "进行中" in (embed.description or "") for embed in inv.history)
    assert not any(
        isinstance(entry.get("view"), rpsarena.ThrowView)
        for entry in accept_inter.outbox + press_inter.outbox
    )
    assert not any("请选择你的出拳" in text for text in texts(accept_inter))
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    cog._unloaded = False
    cog._round_views.clear()


async def test_unload_before_throw_prompts_stops_match():
    # F3: after the public message exists, a reload before the first throw prompt must
    # send no prompts, and recovery must cancel the message.
    import rpsarena

    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    real_remember = cog._remember_message

    async def remember_then_reload(guild_, match, message_id):
        await real_remember(guild_, match, message_id)
        cog.cog_unload()
        fresh = rpsarena.RPSArena(bot)
        await fresh._recover_guild(guild_)

    cog._remember_message = remember_then_reload
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(task, 5)
    finally:
        cog._remember_message = real_remember
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].title == "猜拳挑战"
    public = next(message for message in channel.messages.values() if message.id != MESSAGE_ID)
    assert public.embed.description == "对局因重启取消，押注已退回。"
    assert not any(
        isinstance(entry.get("view"), rpsarena.ThrowView)
        for entry in accept_inter.outbox + press_inter.outbox
    )
    assert not any("请选择你的出拳" in text for text in texts(accept_inter))
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    cog._unloaded = False
    cog._round_views.clear()


async def test_reload_during_locked_accept_leaves_no_stale_challenge():
    # F5: the load-time clear and the old accept's snapshot are serialized by the guild
    # lock, so no pre-reload challenge comes back without an expiry task behind it.
    import rpsarena

    await reset()
    await challenge(ALICE)
    await challenge(CAROL)
    pending = (await state())["pending"]
    alice_token = next(
        token for token, record in pending.items() if record["challenger_id"] == ALICE
    )
    real_name = bank.get_currency_name
    gate = asyncio.Event()
    reached = asyncio.Event()

    async def gated_name(guild_):
        reached.set()
        await gate.wait()
        return await real_name(guild_)

    bank.get_currency_name = gated_name
    try:
        task, accept_inter = await accept_start(BOB, alice_token)
        await asyncio.wait_for(reached.wait(), 5)
        cog.cog_unload()
        fresh = rpsarena.RPSArena(bot)
        patch_guild_lookup()
        try:
            load_task = asyncio.create_task(fresh.cog_load())
            blocked = False
            deadline = asyncio.get_running_loop().time() + 0.2
            while not load_task.done() and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            if not load_task.done():
                blocked = True
            gate.set()
            await asyncio.wait_for(task, 5)
            await asyncio.wait_for(load_task, 5)
        finally:
            unpatch_guild_lookup()
        assert blocked  # the load-time clear waited for the accept's guild lock
    finally:
        bank.get_currency_name = real_name
    data = await state()
    assert data["pending"] == {}
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert any("重启" in text for text in texts(accept_inter))

    # CAROL is not told she already has a waiting challenge on the new instance.
    press_inter = FakeInteraction(members[CAROL])
    await choose(press_inter, "猜拳挑战", view=rpsarena.ArenaView(fresh))
    modal = next(
        (entry["modal"] for entry in press_inter.outbox if entry["via"] == "response_modal"),
        None,
    )
    assert modal is not None, press_inter.outbox
    modal.stake._value = "10"
    submit = FakeInteraction(members[CAROL])
    submit.message = None
    await modal.on_submit(submit)
    assert any("挑战已发起" in text for text in texts(submit))
    fresh.cog_unload()
    cog._unloaded = False
    cog._round_views.clear()


async def test_challenge_after_unload_adds_nothing():
    # F5: an old instance must not add a challenge once it has been unloaded.
    await reset()
    modal = await challenge_modal(ALICE)
    cog.cog_unload()
    inter = await submit_stake(ALICE, 10, modal)
    data = await state()
    assert data["pending"] == {}
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert any("重启" in text for text in texts(inter))
    cog._unloaded = False


async def test_expiry_of_removed_challenge_drops_its_interaction():
    # F6: an expiry task whose token was removed elsewhere still drops its interaction.
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 0.05
    await challenge(BOB)
    token = next(iter((await state())["pending"]))
    pending = dict((await state())["pending"])
    pending.pop(token)
    await cog.config.guild(guild).pending.set(pending)
    await asyncio.sleep(0.15)
    assert (GUILD_ID, token) not in cog._challenges
    assert (GUILD_ID, token) not in cog._expiry


async def test_out_of_range_accept_drops_its_interaction():
    # F6: the accept exit that deletes the challenge also forgets its interaction.
    await reset()
    await challenge(ALICE, 10)
    token = next(iter((await state())["pending"]))
    pending = dict((await state())["pending"])
    pending[token] = {**pending[token], "stake": 4}
    await cog.config.guild(guild).pending.set(pending)
    task, accept_inter = await accept_start(BOB, token)
    await asyncio.wait_for(task, 5)
    assert (await state())["pending"] == {}
    assert (GUILD_ID, token) not in cog._challenges
    assert any("已失效" in text for text in texts(accept_inter))


async def test_accepter_own_challenge_is_forgotten_when_match_starts():
    # F6: the accepter's own challenge leaves pending with the match, so its interaction
    # must leave the in-memory challenge map too.
    await reset()
    alice_challenge = await challenge(ALICE)
    await challenge(BOB)
    pending = (await state())["pending"]
    alice_token = next(
        token for token, record in pending.items() if record["challenger_id"] == ALICE
    )
    bob_token = next(
        token for token, record in pending.items() if record["challenger_id"] == BOB
    )
    task, accept_inter = await accept_start(BOB, alice_token)
    await wait_throw_view(accept_inter, BOB)
    assert (GUILD_ID, bob_token) not in cog._challenges
    await play_rounds(
        alice_challenge, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert (await state())["pending"] == {}
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990


async def test_select_after_unload_changes_nothing():
    # F7: the accept views are stopped on unload and a late selection refuses untouched.
    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    view = accept_view(press_inter)
    select = view.children[0]
    cog.cog_unload()
    assert view.is_finished()
    inter = dispatch_interaction(BOB, select, token)
    real_withdraw, real_deposit = bank.withdraw_credits, bank.deposit_credits
    calls = []

    async def withdraw(member, amount):
        calls.append(("withdraw", member.id))
        return await real_withdraw(member, amount)

    async def deposit(member, amount):
        calls.append(("deposit", member.id))
        return await real_deposit(member, amount)

    bank.withdraw_credits, bank.deposit_credits = withdraw, deposit
    try:
        await asyncio.wait_for(view._scheduled_task(select, inter), 5)
    finally:
        bank.withdraw_credits, bank.deposit_credits = real_withdraw, real_deposit
    data = await state()
    assert calls == []
    assert list(data["pending"]) == [token]
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert any("重启" in text for text in texts(inter))
    cog._unloaded = False


async def test_failed_message_id_write_still_edits_final_text():
    # F8: the final edit uses the in-memory message even when the id never reached storage.
    await reset()
    challenge_inter = await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    # Simulate a challenge without a public invitation, so the match needs a new post.
    pending = (await state())["pending"]
    channel.messages.pop(pending[token].pop("message_id"))
    await cog.config.guild(guild).pending.set(pending)
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    driver = cog.config._driver
    real_set = driver.set
    armed = {"on": False}

    async def set_with_hiccup(identifier_data, value=None):
        if armed["on"] and "matches" in tuple(identifier_data.identifiers):
            armed["on"] = False
            raise RuntimeError("storage down")
        return await real_set(identifier_data, value=value)

    real_send = channel.send

    async def send_then_arm(*args, **kwargs):
        message = await real_send(*args, **kwargs)
        armed["on"] = True
        return message

    driver.set = set_with_hiccup
    channel.send = send_then_arm
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await wait_throw_view(accept_inter, BOB)
        records = await match_records()
        assert "message_id" not in next(iter(records.values()))
        message = next(m for m in channel.messages.values() if m.id != MESSAGE_ID)
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        driver.set = real_set
        channel.send = real_send
    assert message.embed.description.startswith(
        f"<@{ALICE}> 以 2:0 战胜 <@{BOB}>，赢得 18 credits，2 进入奖池"
    )
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["matches"] == {}


async def test_max_balance_refusal_keeps_both_challenges():
    # F9: a check that refuses must run before anything leaves pending.
    await reset()
    await bank.set_max_balance(1005, guild)
    await challenge(ALICE, 10)
    await challenge(BOB, 10)
    pending = (await state())["pending"]
    tokens = list(pending)
    assert len(tokens) == 2
    alice_token = next(
        token for token, record in pending.items() if record["challenger_id"] == ALICE
    )
    task, accept_inter = await accept_start(BOB, alice_token)
    await asyncio.wait_for(task, 5)
    data = await state()
    assert set(data["pending"]) == set(tokens)
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert any("上限" in text for text in texts(accept_inter))


async def test_second_settle_call_moves_no_fee():
    # F10: a second _settle_match for a record that still has a verdict does nothing.
    await reset()
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    stored = await single_match()
    assert stored["winner"] == ALICE
    assert (await state())["pool"] == 2
    await cog._settle_match(guild, stored, ALICE, 10, "重复结算")
    data = await state()
    assert data["pool"] == 2
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    assert one(data)["winner"] == ALICE
    assert one(data)["fee"] == 2
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1008


async def test_accept_select_presser_via_scheduled_task():
    # The select callback through discord.py's own state refresh and checks.
    await reset()
    challenge_inter = await challenge(ALICE, 10)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    view = accept_view(press_inter)
    select = view.children[0]
    accept_inter = dispatch_interaction(BOB, select, token)
    task = asyncio.create_task(view._scheduled_task(select, accept_inter))
    await wait_throw_view(accept_inter, BOB)
    assert select.values == [token]
    assert len(await match_records()) == 1
    assert token not in (await state())["pending"]
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    view.stop()


async def test_accept_select_non_presser_refused():
    # discord.py runs the view-level presser check before the select callback.
    await reset()
    await challenge(ALICE, 10)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    view = accept_view(press_inter)
    select = view.children[0]
    inter = dispatch_interaction(CAROL, select, token)
    await view._scheduled_task(select, inter)
    assert inter.outbox == []
    assert len((await state())["pending"]) == 1
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(CAROL) == 1000


async def test_accept_select_via_view_store():
    # ViewStore.dispatch_view routes a component to the select registered for the message.
    from discord.ui.view import ViewStore

    await reset()
    challenge_inter = await challenge(ALICE, 10)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    view = accept_view(press_inter)
    select = view.children[0]
    store = ViewStore(state=None)
    store.add_view(view, message_id=777777)
    wrong = dispatch_interaction(BOB, select, token, message_id=777778)
    store.dispatch_view(3, select.custom_id, wrong)
    await asyncio.sleep(0)
    assert wrong.outbox == []
    assert len((await state())["pending"]) == 1
    accept_inter = dispatch_interaction(BOB, select, token, message_id=777777)
    store.dispatch_view(3, select.custom_id, accept_inter)
    await wait_throw_view(accept_inter, BOB)
    assert len(await match_records()) == 1
    assert token not in (await state())["pending"]
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await wait_matches_empty()
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    view.stop()


async def test_accept_view_opened_before_match_refuses_busy_player():
    # An accept view opened while free still refuses once its presser is in a match.
    await reset()
    alice_challenge = await challenge(ALICE)
    await challenge(CAROL)
    pending = (await state())["pending"]
    alice_token = next(
        token for token, record in pending.items() if record["challenger_id"] == ALICE
    )
    carol_token = next(
        token for token, record in pending.items() if record["challenger_id"] == CAROL
    )
    press_inter = await press_accept(BOB)
    view = accept_view(press_inter)
    select = view.children[0]
    assert {option.value for option in select.options} == {alice_token, carol_token}
    task, accept_inter = await accept_start(BOB, alice_token)
    await wait_throw_view(accept_inter, BOB)
    assert len(await match_records()) == 1
    stale = dispatch_interaction(BOB, select, carol_token)
    await view._scheduled_task(select, stale)
    data = await state()
    assert any("你已有对局正在进行" in text for text in texts(stale))
    assert carol_token in data["pending"]
    assert len(data["matches"]) == 1
    assert await balance(BOB) == 990
    assert await balance(CAROL) == 1000
    await play_rounds(
        alice_challenge, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert (await state())["matches"] == {}


async def test_reload_during_record_write_leaves_no_orphan():
    # N1: the load must read the guild after taking its lock, and an instance that
    # notices the unload right after the record write must remove that record itself.
    import rpsarena

    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    driver = cog.config._driver
    real_set = driver.set
    gated = asyncio.Event()
    release = asyncio.Event()
    armed = {"on": True}

    async def gated_set(identifier_data, value=None):
        if (
            armed["on"]
            and "matches" in tuple(identifier_data.identifiers)
            and isinstance(value, dict)
            and any(record.get("charged") == [False, False] for record in value.values())
        ):
            armed["on"] = False
            gated.set()
            await release.wait()
        return await real_set(identifier_data, value=value)

    fresh = rpsarena.RPSArena(bot)
    patch_guild_lookup()
    driver.set = gated_set
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(gated.wait(), 5)
        cog.cog_unload()
        load_task = asyncio.create_task(fresh.cog_load())
        await asyncio.sleep(0.1)
        release.set()
        await asyncio.wait_for(task, 5)
        await asyncio.wait_for(load_task, 5)
    finally:
        release.set()
        driver.set = real_set
        unpatch_guild_lookup()
    data = await state()
    assert data["matches"] == {}
    assert data["pending"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    # Both players are free again on the reloaded instance.
    inter = FakeInteraction(members[ALICE])
    await choose(inter, "猜拳挑战", view=rpsarena.ArenaView(fresh))
    modal = next(
        (entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"),
        None,
    )
    assert modal is not None, inter.outbox
    modal.stake._value = "10"
    submit = FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)
    assert any("挑战已发起" in text for text in texts(submit))
    fresh.cog_unload()
    cog._unloaded = False
    cog._round_views.clear()


async def test_load_recovery_sees_record_written_after_snapshot():
    # N1: a record written after the load's snapshot but before it takes the lock is
    # still recovered; one charged stake is refunded exactly once.
    import rpsarena

    await reset(balances={ALICE: 990})
    record = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "late",
        "before": [1000, 1000],
        "charged": [True, False],
    }
    lock = cog._lock(guild)
    reached = asyncio.Event()
    release = asyncio.Event()

    async def writer():
        async with lock:
            reached.set()
            await release.wait()
            await cog.config.guild(guild).matches.set({"late": record})

    fresh = rpsarena.RPSArena(bot)
    patch_guild_lookup()
    writer_task = asyncio.create_task(writer())
    try:
        await asyncio.wait_for(reached.wait(), 5)
        load_task = asyncio.create_task(fresh.cog_load())
        await asyncio.sleep(0.1)
        release.set()
        await asyncio.wait_for(writer_task, 5)
        await asyncio.wait_for(load_task, 5)
    finally:
        release.set()
        unpatch_guild_lookup()
        fresh.cog_unload()
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_unpaid_verdict_keeps_failure_note():
    # N2: a verdict whose prize was never paid must not show the success text.
    await reset()
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    message = match_message(record)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    assert "奖励发放失败" in message.embed.description
    # The winner claims the daily allowance, so recovery cannot tell whether the prize
    # landed and refuses to pay it.
    await bank.deposit_credits(members[ALICE], 200)
    await cog._recover_guild(guild)
    data = await state()
    assert one(data)["paying"] and not one(data).get("paid")
    assert await balance(ALICE) == 1190
    assert await balance(BOB) == 990
    assert "奖励发放失败" in message.embed.description

    # Only an explicit negative acknowledgement permits another attempt.
    await reset()
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    message = match_message(record)
    bank.deposit_credits = deposit
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        bank.deposit_credits = real_deposit
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1008
    assert "奖励发放失败" not in message.embed.description
    assert "以 2:0 战胜" in message.embed.description


async def test_post_after_reload_gets_restart_text():
    # N3: a reload during the post leaves a message that must end on the restart text.
    import rpsarena

    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    invitation = channel.messages[(await state())["pending"][token]["message_id"]]
    real_edit = invitation.edit

    async def edit_after_reload(*args, **kwargs):
        invitation.edit = real_edit
        cog.cog_unload()
        fresh = rpsarena.RPSArena(bot)
        await fresh._recover_guild(guild)
        return await real_edit(*args, **kwargs)

    invitation.edit = edit_after_reload
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(task, 5)
    finally:
        invitation.edit = real_edit
    public = [m for m in channel.messages.values() if m.id != MESSAGE_ID]
    assert len(public) == 1
    assert public[0].embed.description == "对局因重启取消，押注已退回。"
    assert cog._match_messages == {}
    assert not any(
        isinstance(entry.get("view"), rpsarena.ThrowView)
        for entry in accept_inter.outbox
    )
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    cog._unloaded = False
    cog._round_views.clear()


async def test_post_after_close_gets_cancel_text():
    # N3: a close during the post leaves a message that must end on the cancel text.
    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    invitation = channel.messages[(await state())["pending"][token]["message_id"]]
    real_edit = invitation.edit

    async def edit_after_close(*args, **kwargs):
        invitation.edit = real_edit
        await cog._close(type("Ctx", (), {"guild": guild})())
        return await real_edit(*args, **kwargs)

    invitation.edit = edit_after_close
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(task, 5)
    finally:
        invitation.edit = real_edit
    public = [m for m in channel.messages.values() if m.id != MESSAGE_ID]
    assert len(public) == 1
    assert public[0].embed.description == "对局因关闭天梯取消，押注已退回。"
    assert cog._match_messages == {}
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_failed_accept_list_send_drops_view_and_handles():
    # N4: a list that never opened is not tracked, and early returns drop stale handles.
    import rpsarena

    await reset()
    await challenge(ALICE)
    before = len(cog._accept_views)
    inter = FakeInteraction(members[BOB])
    await press(panel_view(), "选择游戏", inter)
    menu = next(
        entry["view"]
        for entry in inter.outbox
        if isinstance(entry.get("view"), rpsarena.GameMenuView)
    )
    select = menu.children[0]
    select._values = ["rps_accept"]

    class FakeHTTP(discord.HTTPException):
        def __init__(self):
            discord.DiscordException.__init__(self, "network down")

    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    real_send_message = accept_inter.response.send_message
    calls = []

    async def boom(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise FakeHTTP()
        return await real_send_message(*args, **kwargs)

    accept_inter.response.send_message = boom
    await select.callback(accept_inter)
    assert len(cog._accept_views) == before
    assert any("无法打开应战列表" in text for text in texts(accept_inter))

    cog._match_messages["gone"] = FakeMessage(1)
    await cog._cancel_match(guild, {"token": "gone"}, "对局异常")
    assert "gone" not in cog._match_messages
    cog._match_messages["settled"] = FakeMessage(2)
    await cog._settle_match(
        guild,
        {"p1": ALICE, "p2": BOB, "stake": 10, "token": "settled"},
        ALICE,
        10,
        "",
    )
    assert "settled" not in cog._match_messages


async def test_close_stops_live_throw_views():
    # N5: close stops the throw buttons of the matches it cancels.
    await reset()
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    view = await wait_throw_view(accept_inter, BOB)
    assert not view.is_finished()
    await cog._close(type("Ctx", (), {"guild": guild})())
    assert view.is_finished()
    button = next(item for item in view.children if getattr(item, "label", None) == "石头")
    inter = FakeInteraction(members[BOB])
    inter.message = FakeMessage(0)
    inter.data = {"component_type": 2, "custom_id": button.custom_id}
    dispatched = view._dispatch_item(button, inter)
    if dispatched is not None:
        await asyncio.wait_for(dispatched, 5)
    assert inter.outbox == []
    assert view.round.choices == {}
    await asyncio.wait_for(task, 5)


async def test_unload_between_deciding_throws_still_pays():
    # N6: a match decided on the board settles even if the unload lands before settling.
    await reset()
    challenge_inter = await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    task, accept_inter = await accept_start(BOB, token)
    await wait_throw_view(accept_inter, BOB)
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    record = await single_match()
    message = match_message(record)
    # Settle round 1 before patching: the patched wait must only see round 2.
    await wait_description(
        message, "第 1 局：<@%d> 胜，比分 1:0。第 2 局进行中。" % ALICE
    )
    # Arm the hook on the round-2 throw object: the in-flight _wait_round call
    # was already started, so patching the method cannot intercept it.
    import rpsarena

    round2_view = await wait_throw_view(challenge_inter, ALICE)
    target_round = round2_view.round
    real_pick = rpsarena.ThrowRound.pick
    fired = False

    def pick_then_unload(round_, player_id, choice):
        nonlocal fired
        went_in = real_pick(round_, player_id, choice)
        if went_in and not fired and len(target_round.choices) == 2:
            fired = True
            # Both deciding picks are in; the unload lands before the settlement.
            cog.cog_unload()
        return went_in

    rpsarena.ThrowRound.pick = pick_then_unload
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
    finally:
        rpsarena.ThrowRound.pick = real_pick
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert data["pool"] == 2
    assert await member_conf(ALICE).rating() == 16
    assert await member_conf(BOB).rating() == 0
    assert "以 2:0 战胜" in message.embed.description
    cog._unloaded = False
    cog._round_views.clear()


async def test_recovery_before_settlement_refunds_and_pays_nothing():
    # N6: when recovery takes the lock first, the late settlement must refuse.
    import rpsarena

    await reset()
    challenge_inter = await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    task, accept_inter = await accept_start(BOB, token)
    await wait_throw_view(accept_inter, BOB)
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    record = await single_match()
    message = match_message(record)
    # Settle round 1 before patching: the patched wait must only see round 2.
    await wait_description(
        message, "第 1 局：<@%d> 胜，比分 1:0。第 2 局进行中。" % ALICE
    )
    # Arm the hook on the round-2 throw object: the in-flight _wait_round call
    # was already started, so patching the method cannot intercept it.
    round2_view = await wait_throw_view(challenge_inter, ALICE)
    target_round = round2_view.round
    real_pick = rpsarena.ThrowRound.pick
    fired = False

    def pick_then_recover(round_, player_id, choice):
        nonlocal fired
        if (
            not fired
            and player_id not in target_round.choices
            and len(target_round.choices) == 1
        ):
            # Second deciding pick: hold it back until recovery has refunded, then
            # release the round waiter so the old settle sees the match cancelled.
            fired = True

            async def recover_then_release():
                cog.cog_unload()
                fresh = rpsarena.RPSArena(bot)
                await fresh._recover_guild(guild)
                real_pick(round_, player_id, choice)

            asyncio.create_task(recover_then_release())
            return True
        return real_pick(round_, player_id, choice)

    rpsarena.ThrowRound.pick = pick_then_recover
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
    finally:
        rpsarena.ThrowRound.pick = real_pick
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert data["pool"] == 0
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert message.embed.description == "对局因重启取消，押注已退回。"
    cog._unloaded = False
    cog._round_views.clear()


async def test_close_during_post_with_failed_refund_keeps_record():
    # A: the post-return text comes from the record, so a failed refund is not called
    # a refund.
    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    invitation = channel.messages[(await state())["pending"][token]["message_id"]]
    real_edit = invitation.edit
    real_deposit = bank.deposit_credits

    async def edit_after_failed_close(*args, **kwargs):
        invitation.edit = real_edit
        async def deposit(member, amount):
            if member.id == BOB:
                raise RuntimeError("storage down")
            return await real_deposit(member, amount)

        bank.deposit_credits = deposit
        try:
            try:
                await cog._close(type("Ctx", (), {"guild": guild})())
            except commands.UserFeedbackCheckFailure:
                pass
        finally:
            bank.deposit_credits = real_deposit
        return await real_edit(*args, **kwargs)

    invitation.edit = edit_after_failed_close
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(task, 5)
    finally:
        invitation.edit = real_edit
    public = [m for m in channel.messages.values() if m.id != MESSAGE_ID]
    assert len(public) == 1
    assert "押注已退回" not in public[0].embed.description
    assert "退还押注" in public[0].embed.description
    data = await state()
    assert len(data["matches"]) == 1
    record = one(data)
    assert record["cancelled"] is True
    assert record["charged"] == [False, True]
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 990

    # Confirm the failed deposit before allowing a new refund.
    await confirm_transfer(BOB)
    await cog._close(type("Ctx", (), {"guild": guild})())
    assert (await state())["matches"] == {}
    assert await balance(BOB) == 1000
    assert public[0].embed.description == "对局因关闭天梯取消，押注已退回。"


async def test_unload_after_timeout_win_still_pays():
    # B: a round decided by a real timeout settles even if the unload lands before the
    # picks are read.
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    task, accept_inter = await accept_start(BOB, token)
    await wait_throw_view(accept_inter, BOB)
    record = await single_match()
    message = match_message(record)
    real_live = cog._match_live
    armed = {"on": True}

    async def live_then_unload(guild_, match_, **kwargs):
        if armed["on"]:
            armed["on"] = False
            cog.cog_unload()
        return await real_live(guild_, match_, **kwargs)

    cog._match_live = live_then_unload
    try:
        await throw(accept_inter, BOB, "石头")
        await asyncio.wait_for(task, 5)
    finally:
        cog._match_live = real_live
        rpsarena.THROW_TIMEOUT = 20.0
    data = await state()
    assert data["matches"] == {}
    assert await balance(BOB) == 1008
    assert await balance(ALICE) == 990
    assert data["pool"] == 2
    assert await member_conf(BOB).rating() == 16
    assert await member_conf(ALICE).rating() == 0
    assert "的对手超时" in message.embed.description
    cog._unloaded = False
    cog._round_views.clear()


async def test_recovery_before_timeout_settlement_refunds_and_pays_nothing():
    # B: when recovery gets the lock first, a timeout-decided match is refunded once.
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    task, accept_inter = await accept_start(BOB, token)
    await wait_throw_view(accept_inter, BOB)
    record = await single_match()
    message = match_message(record)
    real_live = cog._match_live
    armed = {"on": True}

    async def live_then_recover(guild_, match_, **kwargs):
        if armed["on"]:
            armed["on"] = False
            cog.cog_unload()
            fresh = rpsarena.RPSArena(bot)
            await fresh._recover_guild(guild_)
        return await real_live(guild_, match_, **kwargs)

    cog._match_live = live_then_recover
    try:
        await throw(accept_inter, BOB, "石头")
        await asyncio.wait_for(task, 5)
    finally:
        cog._match_live = real_live
        rpsarena.THROW_TIMEOUT = 20.0
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert data["pool"] == 0
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 0
    assert message.embed.description == "对局因重启取消，押注已退回。"
    cog._unloaded = False
    cog._round_views.clear()


async def test_early_deadline_timer_still_pays_timeout_win():
    # D: a timer that fires before the clock reaches the deadline still decides the
    # round, because the decision comes from how the wait returned.
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.2
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    real_wait_fn = asyncio.wait
    real_live = cog._match_live
    armed = {"on": False}

    async def early_wait(tasks, timeout=None):
        # Return as soon as the first throw lands, with every task still pending: the
        # Windows deadline timer can fire one clock resolution before loop.time()
        # reaches the deadline.
        while not any(task.done() for task in tasks):
            await asyncio.sleep(0.001)
        armed["on"] = True
        return set(), set(tasks)

    async def live_then_unload(guild_, match_, **kwargs):
        if armed["on"]:
            armed["on"] = False
            cog.cog_unload()
        return await real_live(guild_, match_, **kwargs)

    asyncio.wait = early_wait
    cog._match_live = live_then_unload
    try:
        task, accept_inter = await accept_start(BOB, token)
        await wait_throw_view(accept_inter, BOB)
        record = await single_match()
        message = match_message(record)
        await throw(accept_inter, BOB, "石头")
        await asyncio.wait_for(task, 5)
    finally:
        asyncio.wait = real_wait_fn
        cog._match_live = real_live
        rpsarena.THROW_TIMEOUT = 20.0
    data = await state()
    assert data["matches"] == {}
    assert await balance(BOB) == 1008
    assert await balance(ALICE) == 990
    assert data["pool"] == 2
    assert "的对手超时" in message.embed.description
    cog._unloaded = False
    cog._round_views.clear()


async def test_late_post_exit_stops_unsent_views():
    # E: the late-post exit stops the two views it never sent.
    await reset()
    await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    press_inter = await press_accept(BOB)
    select = accept_view(press_inter).children[0]
    select._values = [token]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    invitation = channel.messages[(await state())["pending"][token]["message_id"]]
    real_edit = invitation.edit
    real_deposit = bank.deposit_credits

    async def edit_after_failed_close(*args, **kwargs):
        invitation.edit = real_edit
        async def deposit(member, amount):
            if member.id == BOB:
                raise RuntimeError("storage down")
            return await real_deposit(member, amount)

        bank.deposit_credits = deposit
        try:
            try:
                await cog._close(type("Ctx", (), {"guild": guild})())
            except commands.UserFeedbackCheckFailure:
                pass
        finally:
            bank.deposit_credits = real_deposit
        return await real_edit(*args, **kwargs)

    invitation.edit = edit_after_failed_close
    try:
        task = asyncio.create_task(select.callback(accept_inter))
        await asyncio.wait_for(task, 5)
    finally:
        invitation.edit = real_edit
    assert cog._round_views == set()


class Crash(BaseException):
    pass


async def crash_accept_after(withdrawal, *, close=False):
    """Start an accept and crash right after the n-th successful withdrawal."""
    await reset()
    await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    real_withdraw = bank.withdraw_credits
    calls = []

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        calls.append(member.id)
        if len(calls) == withdrawal:
            raise Crash()
        return result

    bank.withdraw_credits = withdraw
    try:
        try:
            await asyncio.wait_for(task, 5)
        except Crash:
            pass
    finally:
        bank.withdraw_credits = real_withdraw
    if close:
        await confirm_transfer(ALICE if withdrawal == 1 else BOB, True)
        await cog._close(type("Ctx", (), {"guild": guild})())
    return accept_inter


async def test_crash_after_first_withdrawal_refunds_once():
    await crash_accept_after(1)
    data = await state()
    record = one(data)
    assert record["taking"] == [True, False]
    assert record["charged"] == [False, False]
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1000
    await cog._recover_guild(guild)
    await confirm_transfer(ALICE, True)
    await cog._recover_guild(guild)
    data = await state()
    assert data["matches"] == {}
    assert data["pool"] == 0
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_crash_after_second_withdrawal_refunds_both_once():
    await crash_accept_after(2)
    data = await state()
    record = one(data)
    assert record["taking"] == [False, True]
    assert record["charged"] == [True, False]
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 990
    await cog._recover_guild(guild)
    await confirm_transfer(BOB, True)
    await cog._recover_guild(guild)
    data = await state()
    assert data["matches"] == {}
    assert data["pool"] == 0
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_close_after_first_withdrawal_refunds_once():
    await crash_accept_after(1, close=True)
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_close_after_second_withdrawal_refunds_both_once():
    await crash_accept_after(2, close=True)
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_failed_intent_write_after_withdrawal_refunds_and_replies():
    await reset()
    await challenge(ALICE)
    driver = cog.config._driver
    real_set = driver.set
    real_withdraw = bank.withdraw_credits
    gate = {"armed": False}

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        gate["armed"] = True
        return result

    async def failing_set(identifier_data, value=None):
        if gate["armed"] and "matches" in tuple(identifier_data.identifiers):
            gate["armed"] = False
            raise RuntimeError("storage down")
        return await real_set(identifier_data, value=value)

    driver.set = failing_set
    bank.withdraw_credits = withdraw
    try:
        task, accept_inter = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        driver.set = real_set
        bank.withdraw_credits = real_withdraw
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert any("押注已退还" in text for text in texts(accept_inter))
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_intent_without_withdrawal_refunds_nothing():
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "intent",
        "before": [1000, 1000],
        "charged": [False, False],
        "taking": [True, False],
    }
    await reset(matches={"intent": recorded}, balances={ALICE: 1000, BOB: 1000})
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    data = await state()
    assert data["matches"] == {}
    assert data["pool"] == 0
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_failed_withdrawal_and_reset_refunds_nothing():
    await reset()
    await challenge(ALICE)
    driver = cog.config._driver
    real_set = driver.set
    real_withdraw = bank.withdraw_credits
    gate = {"armed": False}

    async def withdraw(member, amount):
        gate["armed"] = True
        raise ValueError("Insufficient funds")

    async def failing_set(identifier_data, value=None):
        if gate["armed"] and "matches" in tuple(identifier_data.identifiers):
            gate["armed"] = False
            raise RuntimeError("storage down")
        return await real_set(identifier_data, value=value)

    driver.set = failing_set
    bank.withdraw_credits = withdraw
    try:
        task, accept_inter = await accept_start(BOB)
        try:
            await asyncio.wait_for(task, 5)
        except RuntimeError:
            pass
    finally:
        driver.set = real_set
        bank.withdraw_credits = real_withdraw
    data = await state()
    assert one(data)["taking"][0]
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert any("扣款失败" in text for text in texts(accept_inter))
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_moved_balance_refund_still_works():
    recorded = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "moved",
        "before": [1000, 1000],
        "charged": [True, False],
    }
    await reset(matches={"moved": recorded}, balances={ALICE: 990, BOB: 1000})
    await bank.deposit_credits(members[ALICE], 200)
    assert await balance(ALICE) == 1190
    await cog._recover_guild(guild)
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1200
    assert await balance(BOB) == 1000


def matches_write_state(value):
    """(charged, taking, refunding) of a single-record matches write, or None."""
    if isinstance(value, dict) and len(value) == 1:
        record = next(iter(value.values()))
        if isinstance(record, dict) and "charged" in record:
            return (
                tuple(bool(flag) for flag in record["charged"]),
                tuple(bool(flag) for flag in (record.get("taking") or [])),
                tuple(bool(flag) for flag in (record.get("refunding") or [])),
            )
    return None


async def test_crash_before_withdrawal_intent_only():
    # 4: the intent is stored, the withdrawal never ran, so recovery refunds nothing.
    await reset()
    await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    real_withdraw = bank.withdraw_credits

    async def withdraw(member, amount):
        raise Crash()

    bank.withdraw_credits = withdraw
    try:
        try:
            await asyncio.wait_for(task, 5)
        except Crash:
            pass
    finally:
        bank.withdraw_credits = real_withdraw
    data = await state()
    record = one(data)
    assert record["taking"] == [True, False]
    assert record["charged"] == [False, False]
    assert await balance(ALICE) == 1000
    await confirm_transfer(ALICE)
    await cog._recover_guild(guild)
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_mint_replay_refused():
    # 6: a lone intent plus any balance that is neither `before` nor `before - stake`
    # is never refunded; one error names the player and both balances.
    for stage, credit, expected in (
        ("before", 1, 1001),
        ("after", 200, 1190),
    ):
        await reset()
        await challenge(ALICE)
        task, accept_inter = await accept_start(BOB)
        real_withdraw = bank.withdraw_credits

        async def withdraw(member, amount, stage=stage):
            if stage == "before":
                raise Crash()
            result = await real_withdraw(member, amount)
            raise Crash()

        bank.withdraw_credits = withdraw
        try:
            try:
                await asyncio.wait_for(task, 5)
            except Crash:
                pass
        finally:
            bank.withdraw_credits = real_withdraw
        await bank.deposit_credits(members[ALICE], credit)
        handler = capture_logs()
        try:
            await cog._recover_guild(guild)
        finally:
            release_logs(handler)
        data = await state()
        assert one(data)["taking"][0]
        assert await balance(ALICE) == expected
        assert await balance(BOB) == 1000
        assert sum(1 for r in handler.records if "unresolved" in r.getMessage()) == 1


async def test_failed_outcome_write_refunds_and_replies():
    # 3: the outcome write raises; the local note refunds even though the balance moved.
    await reset()
    await challenge(ALICE)
    driver = cog.config._driver
    real_set = driver.set
    real_withdraw = bank.withdraw_credits
    gate = {"armed": False}

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        gate["armed"] = True
        return result

    async def failing_set(identifier_data, value=None):
        if gate["armed"] and "matches" in tuple(identifier_data.identifiers):
            gate["armed"] = False
            # An unrelated credit lands before the outcome write does.
            await bank.deposit_credits(members[ALICE], 5)
            raise RuntimeError("storage down")
        return await real_set(identifier_data, value=value)

    driver.set = failing_set
    bank.withdraw_credits = withdraw
    try:
        task, accept_inter = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        driver.set = real_set
        bank.withdraw_credits = real_withdraw
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1005
    assert await balance(BOB) == 1000
    assert any("押注已退还" in text for text in texts(accept_inter))
    await cog._recover_guild(guild)
    assert await balance(ALICE) == 1005
    assert await balance(BOB) == 1000


async def test_reconcile_save_failure_still_replies_and_refunds_once():
    # 9: a save inside the reconcile raises; the reply is still sent, recovery refunds once.
    await reset()
    await challenge(ALICE)
    driver = cog.config._driver
    real_set = driver.set
    real_withdraw = bank.withdraw_credits
    real_deposit = bank.deposit_credits
    gate = {"armed": False, "failed_outcome": False, "failed_refund": False}
    deposits = []

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        gate["armed"] = True
        return result

    async def deposit(member, amount):
        deposits.append((member.id, amount))
        return await real_deposit(member, amount)

    async def failing_set(identifier_data, value=None):
        if "matches" in tuple(identifier_data.identifiers):
            state = matches_write_state(value)
            if gate["armed"] and state == ((True, False), (False, False), ()):
                gate["armed"] = False
                gate["failed_outcome"] = True
                raise RuntimeError("storage down")
            if (
                gate["failed_outcome"]
                and not gate["failed_refund"]
                and state == ((True, False), (False, False), (True, False))
            ):
                gate["failed_refund"] = True
                raise RuntimeError("storage down")
        return await real_set(identifier_data, value=value)

    driver.set = failing_set
    bank.withdraw_credits = withdraw
    bank.deposit_credits = deposit
    try:
        task, accept_inter = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        driver.set = real_set
        bank.withdraw_credits = real_withdraw
        bank.deposit_credits = real_deposit
    assert any("暂时无法退还" in text for text in texts(accept_inter))
    data = await state()
    assert len(data["matches"]) == 1
    assert await balance(ALICE) == 990
    bank.deposit_credits = deposit
    try:
        await cog._recover_guild(guild)
        assert (await state())["matches"] == {}
        assert await balance(ALICE) == 1000
        assert await balance(BOB) == 1000
        assert deposits == [(ALICE, 10)]
        await cog._recover_guild(guild)
        assert deposits == [(ALICE, 10)]
    finally:
        bank.deposit_credits = real_deposit


async def test_record_removal_failure_still_replies_and_refunds_once():
    # 9: a failed record removal still replies; the refunded record is later dropped.
    await reset()
    await challenge(ALICE)
    driver = cog.config._driver
    real_set = driver.set
    real_withdraw = bank.withdraw_credits
    real_deposit = bank.deposit_credits
    gate = {"armed": False, "failed_outcome": False, "failed_pop": False}
    deposits = []

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        gate["armed"] = True
        return result

    async def deposit(member, amount):
        deposits.append((member.id, amount))
        return await real_deposit(member, amount)

    async def failing_set(identifier_data, value=None):
        if "matches" in tuple(identifier_data.identifiers):
            state = matches_write_state(value)
            if gate["armed"] and state == ((True, False), (False, False), ()):
                gate["armed"] = False
                gate["failed_outcome"] = True
                raise RuntimeError("storage down")
            if gate["failed_outcome"] and not gate["failed_pop"] and value == {}:
                gate["failed_pop"] = True
                raise RuntimeError("storage down")
        return await real_set(identifier_data, value=value)

    driver.set = failing_set
    bank.withdraw_credits = withdraw
    bank.deposit_credits = deposit
    try:
        task, accept_inter = await accept_start(BOB)
        await asyncio.wait_for(task, 5)
    finally:
        driver.set = real_set
        bank.withdraw_credits = real_withdraw
        bank.deposit_credits = real_deposit
    assert any("暂时无法退还" in text for text in texts(accept_inter))
    data = await state()
    assert len(data["matches"]) == 1
    assert await balance(ALICE) == 1000
    assert deposits == [(ALICE, 10)]
    bank.deposit_credits = deposit
    try:
        await cog._recover_guild(guild)
        assert (await state())["matches"] == {}
        await cog._recover_guild(guild)
        assert deposits == [(ALICE, 10)]
    finally:
        bank.deposit_credits = real_deposit


async def reload_in_outcome_window(which):
    import rpsarena

    await reset()
    await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    driver = cog.config._driver
    real_set = driver.set
    real_withdraw = bank.withdraw_credits
    gate = asyncio.Event()
    reached = asyncio.Event()
    armed = {"on": False, "count": 0}

    async def withdraw(member, amount):
        result = await real_withdraw(member, amount)
        armed["count"] += 1
        if armed["count"] == which:
            armed["on"] = True
        return result

    async def gated_set(identifier_data, value=None):
        if armed["on"] and "matches" in tuple(identifier_data.identifiers):
            armed["on"] = False
            reached.set()
            await gate.wait()
        return await real_set(identifier_data, value=value)

    driver.set = gated_set
    bank.withdraw_credits = withdraw
    fresh = rpsarena.RPSArena(bot)
    try:
        await asyncio.wait_for(reached.wait(), 5)
        cog.cog_unload()
        patch_guild_lookup()
        try:
            load_task = asyncio.create_task(fresh.cog_load())
            await asyncio.sleep(0.05)
            gate.set()
            await asyncio.wait_for(task, 5)
            await asyncio.wait_for(load_task, 5)
        finally:
            unpatch_guild_lookup()
    finally:
        gate.set()
        driver.set = real_set
        bank.withdraw_credits = real_withdraw
        fresh.cog_unload()
    data = await state()
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    cog._unloaded = False
    cog._round_views.clear()


async def test_reload_in_first_outcome_window():
    await reload_in_outcome_window(1)


async def test_reload_in_second_outcome_window():
    await reload_in_outcome_window(2)


async def test_confirmed_stakes_refund_whatever_the_balance():
    # 7: charged stakes are refunded whatever unrelated credits arrived mid-match.
    import rpsarena

    cases = (
        ("timeout", "stake", 1010),
        ("timeout", "payday", 1200),
        ("close", "stake", 1010),
        ("reload", "stake", 1010),
    )
    for mode, credit, expected in cases:
        await reset()
        rpsarena.THROW_TIMEOUT = 0.3 if mode == "timeout" else 20.0
        await challenge(ALICE, 10)
        token = next(iter((await state())["pending"]))
        task, accept_inter = await accept_start(BOB, token)
        await wait_throw_view(accept_inter, BOB)
        record = await single_match()
        message = match_message(record)
        if credit == "stake":
            await bank.deposit_credits(members[ALICE], 10)
        else:
            await bank.deposit_credits(members[ALICE], rpsarena.DAILY_CREDITS)
        if mode == "timeout":
            await asyncio.wait_for(task, 5)
        elif mode == "close":
            await cog._close(type("Ctx", (), {"guild": guild})())
            await asyncio.wait_for(task, 5)
        else:
            cog.cog_unload()
            fresh = rpsarena.RPSArena(bot)
            await fresh._recover_guild(guild)
            await asyncio.wait_for(task, 5)
        rpsarena.THROW_TIMEOUT = 20.0
        assert await balance(ALICE) == expected
        assert await balance(BOB) == 1000
        assert (await state())["matches"] == {}
        expected_text = {
            "timeout": "双方超时，押注已退还。",
            "close": "对局因关闭天梯取消，押注已退回。",
            "reload": "对局因重启取消，押注已退回。",
        }[mode]
        assert message.embed.description == expected_text
        cog._unloaded = False
        cog._round_views.clear()


async def test_bridge_refund_only_selected_seat():
    # A bridge seat refund touches only the requested seat and leaves matches alone.
    import rpsarena

    await reset(balances={ALICE: 980, BOB: 980, CAROL: 980})
    record = {
        "token": "bridge-seat",
        "stake": rpsarena.BRIDGE_TICKET,
        "players": [ALICE, BOB, CAROL],
        "before": [980, 980, 980],
        "charged": [True, True, True],
        "taking": [False, False, False],
    }
    cfg = cog.config.guild(guild)
    await cfg.bridge_tables.set({record["token"]: record})
    async with cog._lock(guild):
        assert await cog._refund_charged(
            guild, record, store="bridge_tables", only=[1]
        ) is True
    assert await balance(ALICE) == 980
    assert await balance(BOB) == 1000
    assert await balance(CAROL) == 980
    stored = (await state())["bridge_tables"][record["token"]]
    assert stored["charged"] == [True, False, True]
    assert stored["taking"] == [False, False, False]
    assert stored["refunding"] == [False, False, False]
    assert (await state())["matches"] == {}


async def test_floored_loser_stays_at_zero():
    # A first loss at 0 leaves the loser there; the winner gains 16 and the text says 0.
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 16
    assert await member_conf(ALICE).losses() == 1
    assert await member_conf(BOB).wins() == 1
    assert f"<@{BOB}> +16 分，<@{ALICE}> 0 分" in message.embed.description


async def test_new_member_starts_at_zero():
    import rpsarena

    assert rpsarena.START_RATING == 0
    assert await cog.config.member_from_ids(GUILD_ID, 999999).rating() == 0


async def test_tier_boundaries():
    import rpsarena

    assert rpsarena._tier(49) == "青铜"
    assert rpsarena._tier(50) == "白银"
    assert rpsarena._tier(99) == "白银"
    assert rpsarena._tier(100) == "黄金"
    assert rpsarena._tier(149) == "黄金"
    assert rpsarena._tier(150) == "铂金"
    assert rpsarena._tier(199) == "铂金"
    assert rpsarena._tier(200) == "钻石"
    assert rpsarena._tier(249) == "钻石"
    assert rpsarena._tier(250) == "大师"


async def test_standings_tiebreak_by_losses():
    import rpsarena

    data = {
        str(ALICE): {"rating": 0, "wins": 2, "losses": 1, "season": 0, "games": 4},
        str(BOB): {"rating": 0, "wins": 2, "losses": 3, "season": 0, "games": 4},
        str(CAROL): {"rating": 0, "wins": 2, "losses": 1, "season": 0, "games": 4},
    }
    rows = rpsarena._standings(data, 0)
    assert [row[0] for row in rows] == [ALICE, CAROL, BOB]


async def test_panel_lists_open_challenges():
    await reset()
    await cog.config.guild(guild).pending.set(
        {
            "c%02d" % index: {
                "challenger_id": 9000 + index,
                "stake": 5 + index,
                "at": 1000 + index,
            }
            for index in range(12)
        }
    )
    await cog._refresh(guild)
    field = pending_field()
    assert field is not None
    lines = field.value.splitlines()
    assert len(lines) == 11
    assert lines[:10] == [
        pending_line(9000 + index, 5 + index, 1000 + index)
        for index in range(11, 1, -1)
    ]
    assert lines[-1] == "共 12 人"
    for word in ("石头", "剪刀", "布"):
        assert word not in field.value
        assert word not in (panel_message.embed.description or "")


async def test_panel_field_disappears_when_last_taken():
    await reset()
    challenge_inter = await challenge(ALICE)
    assert pending_field() is not None
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    await drain()
    assert pending_field() is None
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert pending_field() is None


async def test_relief_only_below_minimum_once_per_day():
    await reset(balances={ALICE: 12})
    await bank.set_currency_name("桃贝", guild)
    await cog._refresh(guild)
    inter = await claim(ALICE)
    assert await balance(ALICE) == 12
    assert [entry["via"] for entry in inter.outbox] == ["response_defer", "followup"]
    assert all(entry["ephemeral"] for entry in inter.outbox)
    assert texts(inter) == [
        "",
        "救济金只在余额低于 5 桃贝 时可领，你当前的余额是 12 桃贝。"
    ]
    names = [field.name for field in panel_message.embed.fields]
    assert "救济金" in names and "每日领取" not in names
    assert field_value("救济金") == (
        "余额低于 5 桃贝 时可领 200 桃贝（每天 00:00 北京时间刷新）"
    )

    await reset(balances={ALICE: 4})
    inter = await claim(ALICE)
    assert await balance(ALICE) == 204
    assert any("领取成功：+200 credits，当前余额 204。" in text for text in texts(inter))

    await reset(balances={ALICE: 5})
    inter = await claim(ALICE)
    assert await balance(ALICE) == 5
    assert await member_conf(ALICE).claim_day() == 0
    assert any("余额低于 5 credits 时可领" in text for text in texts(inter))
    assert (await state())["pending"] == {}
    assert (await state())["matches"] == {}
    await bank.set_balance(members[ALICE], 0)
    inter = await claim(ALICE)
    assert await balance(ALICE) == 200
    assert any("领取成功" in text for text in texts(inter))
    await bank.set_balance(members[ALICE], 0)
    inter = await claim(ALICE)
    assert await balance(ALICE) == 0
    assert any("今天已经领过了" in text for text in texts(inter))


async def test_relief_two_presses_at_once_pay_once():
    await reset(balances={ALICE: 4})
    real_get_balance = bank.get_balance
    reached = asyncio.Event()
    release = asyncio.Event()
    gate = {"first": True}

    async def paused_get_balance(user):
        if gate["first"]:
            gate["first"] = False
            reached.set()
            await release.wait()
        return await real_get_balance(user)

    bank.get_balance = paused_get_balance
    try:
        first = asyncio.create_task(claim(ALICE))
        await asyncio.wait_for(reached.wait(), 5)
        second = asyncio.create_task(claim(ALICE))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while not cog._lock(guild)._waiters:
            assert loop.time() < deadline, "the second press never reached the lock"
            await asyncio.sleep(0.001)
        assert not second.done()
        release.set()
        inters = await asyncio.wait_for(asyncio.gather(first, second), 5)
    finally:
        bank.get_balance = real_get_balance
    assert await balance(ALICE) == 204
    assert (
        sum(1 for inter in inters if any("领取成功" in text for text in texts(inter)))
        == 1
    )
    assert (
        sum(1 for inter in inters if any("今天已经领过了" in text for text in texts(inter)))
        == 1
    )


async def test_panel_story_register_amount_and_currency():
    await reset()
    await bank.set_default_balance(777, guild)
    await bank.set_currency_name("月石", guild)
    await cog._refresh(guild)
    assert panel_message.embed.title == "桃桃市 · 地下赌场"
    await drain()
    assert panel_message.embed.description == STORY.format(amount=777, currency="月石")

    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    await drain()
    assert panel_message.embed.description == (
        STORY.format(amount=777, currency="月石") + "\n\n进行中 1 局"
    )
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    await drain()
    assert panel_message.embed.description == STORY.format(amount=777, currency="月石")

    await bank.set_default_balance(100, guild)
    await bank.set_currency_name("credits", guild)
    await bank.set_global(True)
    try:
        await bank.set_default_balance(555)
        await bank.set_currency_name("星砂")
        await cog._refresh(guild)
        await drain()
        assert panel_message.embed.description == STORY.format(
            amount=555, currency="星砂"
        )
    finally:
        await bank.set_default_balance(100)
        await bank.set_currency_name("credits")
        await bank.set_global(False)


async def test_wait_default_expires_after_one_unit():
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 0.1
    await challenge(ALICE)
    token, record = await single_pending()
    assert record["wait"] == rpsarena.WAIT_UNIT
    await asyncio.sleep(0.2)
    assert (await state())["pending"] == {}
    assert pending_field() is None


async def test_wait_three_units_survives_two_and_expires_after_third():
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 0.1
    await challenge(ALICE, wait=3)
    token, record = await single_pending()
    assert abs(record["wait"] - 0.3) < 1e-9
    await asyncio.sleep(0.15)
    assert list((await state())["pending"]) == [token]
    await asyncio.sleep(0.25)
    assert (await state())["pending"] == {}


async def test_modal_rejects_bad_waits():
    await reset()
    for raw in ("0", "6", "x", "²"):
        inter = await submit_stake(ALICE, 10, wait=raw)
        assert any("等待时间必须是 1 到 5" in text for text in texts(inter)), (
            raw,
            texts(inter),
        )
        data = await state()
        assert data["pending"] == {}
        assert data["matches"] == {}
        assert await balance(ALICE) == 1000


async def test_panel_line_carries_the_wait_end_time():
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 2
    await challenge(ALICE, 10, wait=3)
    token, record = await single_pending()
    assert record["wait"] == 6
    assert pending_field().value == pending_line(ALICE, 10, record["at"], 6)


async def test_long_wait_can_be_accepted_and_view_timeout_is_unchanged():
    import rpsarena

    await reset()
    rpsarena.WAIT_UNIT = 0.1
    challenge_inter = await challenge(ALICE, wait=5)
    token, record = await single_pending()
    assert record["wait"] == 0.5
    await asyncio.sleep(0.2)
    assert token in (await state())["pending"]
    inter = await press_accept(BOB)
    view = accept_view(inter)
    assert view.timeout == 60
    select = view.children[0]
    select._values = [select.options[0].value]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    task = asyncio.create_task(select.callback(accept_inter))
    await wait_throw_view(accept_inter, BOB)
    assert (await state())["pending"] == {}
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008


async def test_season_settlement_clears_waiting_challenges():
    await reset(balances={ALICE: 1000, BOB: 1000})
    await set_ranking(200, 1)(ALICE)
    await set_ranking(200, 1)(BOB)
    await challenge(ALICE)
    await challenge(BOB)
    await cog.config.guild(guild).pool.set(100)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
    data = await state()
    assert data["season"] == 1
    assert data["pending"] == {}
    assert pending_field() is None
    assert not any(key[0] == GUILD_ID for key in cog._challenges)
    inter = await press_accept(DAVE)
    assert any("当前没有待应战的挑战" in text for text in texts(inter))


async def test_season_code_queue_hands_out_and_keeps_rest():
    await reset(balances={ALICE: 1000})
    await set_ranking(200, 1)(ALICE)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": ["CODE-A", "CODE-B", "CODE-C"]})
    await cfg.season_end.set(int(time.time()) - 1)
    real_dm = cog._dm_code

    async def dm_then_append(user_id, code):
        codes = dict(await cfg.codes())
        queue = list(codes["1"])
        queue.append("CODE-LATE")
        codes["1"] = queue
        await cfg.codes.set(codes)
        return await real_dm(user_id, code)

    cog._dm_code = dm_then_append
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        cog._dm_code = real_dm
        del bot.get_user
    assert members[ALICE].dms == [
        "恭喜你成为今日黑暗决斗的王者！这是网关邀请码：CODE-A\n"
        "注册网址 https://gateway.apercus.ai"
    ]
    assert (await state())["codes"] == {"1": ["CODE-B", "CODE-C", "CODE-LATE"]}
    public = channel.sent[-1]["content"]
    for line in public.splitlines():
        assert "CODE-" not in line

    await cfg.season_end.set(int(time.time()) - 1)
    await cfg.pool.set(100)
    await member_conf(ALICE).season.set(1)
    members[ALICE].dms.clear()
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [
        "恭喜你成为今日黑暗决斗的王者！这是网关邀请码：CODE-B\n"
        "注册网址 https://gateway.apercus.ai"
    ]
    assert (await state())["codes"] == {"1": ["CODE-C", "CODE-LATE"]}


async def test_code_removed_by_value_not_head():
    # A legacy code under two ranks leaves both when it is delivered; the paid entry
    # holds the season back until its DM has been attempted.
    await reset(balances={ALICE: 1250, BOB: 1000})
    await set_ranking(200, 1)(ALICE)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": ["SHARED", "FRESH"], "2": ["SHARED"]})
    await cfg.payouts.set(
        [{"id": BOB, "rank": 2, "amount": 0, "code": "SHARED", "before": 0}]
    )
    await cfg.season_end.set(int(time.time()) - 1)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[BOB].dms == [
        "恭喜你成为今日黑暗决斗的王者！这是网关邀请码：SHARED\n"
        "注册网址 https://gateway.apercus.ai"
    ]
    assert members[ALICE].dms == []
    assert (await state())["codes"] == {"1": ["FRESH"]}
    assert (await state())["payouts"] == []
    assert (await state())["season"] == 0

    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [
        "恭喜你成为今日黑暗决斗的王者！这是网关邀请码：FRESH\n"
        "注册网址 https://gateway.apercus.ai"
    ]
    assert (await state())["codes"] == {}
    assert (await state())["season"] == 1


async def test_season_dm_recovery_sends_the_same_code_once():
    await reset(
        balances={ALICE: 1250, BOB: 1000},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[
            {
                "id": ALICE,
                "rank": 1,
                "amount": 250,
                "code": "CODE-ONE",
                "before": 1000,
                "paying": True,
            }
        ],
        codes={"1": ["CODE-ONE", "CODE-TWO"]},
    )
    await confirm_transfer(ALICE, True)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [
        "恭喜你成为今日黑暗决斗的王者！这是网关邀请码：CODE-ONE\n"
        "注册网址 https://gateway.apercus.ai"
    ]
    assert members[BOB].dms == []
    assert (await state())["codes"] == {"1": ["CODE-TWO"]}
    assert (await state())["payouts"] == []
    assert "CODE-ONE" not in channel.sent[-1]["content"]


async def test_loser_below_delta_loses_only_its_rating():
    await reset()
    await member_conf(ALICE).rating.set(10)
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    message = match_message(record)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    assert await member_conf(ALICE).rating() == 0
    assert await member_conf(BOB).rating() == 16
    assert f"<@{BOB}> +16 分，<@{ALICE}> -10 分" in message.embed.description
    assert "-16 分" not in message.embed.description
    assert (await state())["matches"] == {}


async def test_panel_pending_list_built_from_real_challenges():
    await reset()
    await challenge(ALICE, 10)
    await asyncio.sleep(0.01)
    await challenge(BOB, 5)
    await asyncio.sleep(0.01)
    await challenge(CAROL, 20)
    assert pending_labels() == [
        f"<@{CAROL}> 押注 20",
        f"<@{BOB}> 押注 5",
        f"<@{ALICE}> 押注 10",
    ]

    extra_ids = [515151515151515200 + index for index in range(7)]
    extras = []
    try:
        for index, member_id in enumerate(extra_ids):
            extra = FakeMember(member_id, guild, f"extra{index}")
            guild.add_member(extra)
            members[member_id] = extra
            extras.append(extra)
            await bank.set_balance(extra, 1000)
        await asyncio.sleep(0.01)
        await challenge(DAVE, 10)
        for index, member_id in enumerate(extra_ids[:6]):
            await asyncio.sleep(0.01)
            await challenge(member_id, 5 + index)
        assert len(pending_labels()) == 10
        lines = pending_field().value.splitlines()
        assert len(lines) == 10
        assert not any(line.startswith("共 ") for line in lines)
        assert pending_labels()[-1] == f"<@{ALICE}> 押注 10"

        await asyncio.sleep(0.01)
        await challenge(extra_ids[6], 15)
        lines = pending_field().value.splitlines()
        assert len(lines) == 11
        assert lines[-1] == "共 11 人"
        assert pending_labels()[0] == f"<@{extra_ids[6]}> 押注 15"
    finally:
        for member_id in extra_ids:
            members.pop(member_id, None)
            guild._members.pop(member_id, None)


def slash_ctx(member_id):
    member = members[member_id]
    interaction = FakeInteraction(member)
    interaction.message = None
    return FakeCtx(guild, channel, member=member, interaction=interaction), interaction


def prefix_ctx(member_id):
    return FakeCtx(guild, channel, member=members[member_id])


def followup_slash_ctx(member_id):
    ctx, inter = slash_ctx(member_id)

    async def send(content=None, *, embed=None, view=None, **kwargs):
        if inter.response.is_done():
            inter.outbox.append(
                {
                    "via": "followup",
                    "content": content,
                    "embed": embed,
                    "view": view,
                    "ephemeral": kwargs.get("ephemeral", False),
                }
            )
            return FakeMessage(900000 + len(inter.outbox))
        return await inter.response.send_message(
            content, embed=embed, view=view, ephemeral=kwargs.get("ephemeral", False)
        )

    ctx.send = send
    return ctx, inter


def pipeline_ctx(member, command, text):
    from discord.ext.commands.view import StringView

    ctx = FakeCtx(guild, channel, member=member)
    ctx.bot = bot
    ctx.cog = cog
    ctx.command = command
    ctx.invoked_with = command.name
    ctx.invoked_subcommand = None
    ctx.subcommand_passed = None
    ctx.invoked_parents = []
    ctx.prefix = "!"
    ctx.permission_state = commands.PermState.NORMAL
    ctx.permissions = member.guild_permissions
    ctx.bot_permissions = discord.Permissions.all()
    ctx.message = FakeMessage(MESSAGE_ID + 1000)
    ctx.view = StringView(text)
    return ctx


async def test_command_registration_and_options():
    member_cmd = bot.get_command("黑暗决斗")
    balance_cmd = bot.get_command("桃桃币")
    admin_group = bot.get_command("rpsarena")
    assert isinstance(admin_group, commands.HybridGroup)
    assert member_cmd is not None
    assert balance_cmd is not None
    assert member_cmd.name == "黑暗决斗"
    assert balance_cmd.name == "桃桃币"
    assert admin_group.name == "猜拳天梯管理"
    assert member_cmd.app_command.guild_only is True
    assert balance_cmd.app_command.guild_only is True
    assert admin_group.app_command.guild_only is True
    assert admin_group.app_command.default_permissions.manage_guild is True
    assert bot.get_command("猜拳天梯") is None
    assert bot.get_command("断桥") is None
    for name in ("开启", "关闭", "结算赛季", "兑换码"):
        cmd = admin_group.get_command(name)
        assert cmd is not None, name
        assert cmd.app_command.name == name
        assert cmd.app_command.description.endswith("（管理员）。")
        assert cmd.requires.privilege_level is commands.PrivilegeLevel.ADMIN
    for cmd in [member_cmd, balance_cmd, admin_group] + list(admin_group.commands):
        assert not any("A" <= char <= "Z" for char in cmd.name), cmd.name
    assert member_cmd.app_command.description != "…"
    assert balance_cmd.app_command.description != "…"
    code_cmd = admin_group.get_command("兑换码")
    params = {param.name: param for param in code_cmd.app_command.parameters}
    assert params["rank"].display_name == "名次"
    assert params["code"].display_name == "兑换码"
    assert params["rank"].description == "名次（1 到 10）"
    assert params["code"].description == "兑换码；省略则清空该名次"
    assert bot.get_command("猜拳天梯管理") is admin_group
    assert bot.get_command("rpsarena") is admin_group
    assert bot.get_command("猜拳天梯管理 开启") is not None
    assert bot.get_command("rpsarena 开启") is bot.get_command("猜拳天梯管理 开启")


async def test_group_alone_prefix_hint():
    await reset()
    ctx = prefix_ctx(ALICE)
    await bot.get_command("黑暗决斗").callback(cog, ctx)
    assert len(ctx.sent) == 1
    assert "/黑暗决斗" in ctx.sent[0].content
    ctx = prefix_ctx(ALICE)
    await bot.get_command("rpsarena").callback(cog, ctx)
    assert len(ctx.sent) == 1
    assert "开启" in ctx.sent[0].content
    assert "兑换码" in ctx.sent[0].content


async def test_slash_leaderboard_and_claim():
    await reset()
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)

    inter, view = await open_hub(ALICE)
    entry = inter.outbox[-1]
    assert entry["via"] == "response"
    assert entry["ephemeral"] is True
    assert [button.label for button in view.children] == ["个人", "排行榜", "游戏"]

    board_inter, board_view = await press_hub(view, "排行榜", ALICE)
    assert board_inter.outbox[-1]["via"] == "response_edit"
    description = board_inter.outbox[-1]["embed"].description
    assert "16 分" in description
    assert "青铜" in description
    assert [button.label for button in board_view.children] == ["返回"]

    back_inter, home = await press_hub(board_view, "返回", ALICE)
    assert back_inter.outbox[-1]["via"] == "response_edit"
    assert [button.label for button in home.children] == ["个人", "排行榜", "游戏"]

    profile_inter, profile_view = await press_hub(home, "个人", ALICE)
    assert profile_inter.outbox[-1]["via"] == "response_edit"
    assert "本赛季积分" in profile_inter.outbox[-1]["embed"].description
    assert [button.label for button in profile_view.children] == [
        "每日",
        "取消",
        "返回",
    ]

    await bank.set_balance(members[ALICE], 4)
    claim_inter, _ = await press_hub(profile_view, "每日", ALICE)
    assert claim_inter.outbox[0]["via"] == "response_edit"
    assert "今日救济金：已领取" in claim_inter.outbox[0]["embed"].description
    assert any(
        "领取成功" in (entry["content"] or "")
        for entry in claim_inter.outbox
        if entry["via"] == "followup"
    )
    assert await balance(ALICE) == 204
    claim_inter, _ = await press_hub(profile_view, "每日", ALICE)
    assert claim_inter.outbox[0]["via"] == "response_edit"
    assert "今日救济金：已领取" in claim_inter.outbox[0]["embed"].description
    assert any(
        "今天已经领过了" in (entry["content"] or "")
        for entry in claim_inter.outbox
        if entry["via"] == "followup"
    )
    assert await balance(ALICE) == 204


async def test_slash_challenge_accept_and_cancel():
    import rpsarena

    await reset()
    inter, view = await open_hub(ALICE)
    _, games = await press_hub(view, "游戏", ALICE)
    assert [button.label for button in games.children] == [
        "猜拳",
        "断桥",
        "二桃",
        "返回",
    ]
    _, rps = await press_hub(games, "猜拳", ALICE)
    assert [button.label for button in rps.children] == [
        "发起挑战",
        "应战",
        "取消挑战",
        "返回",
    ]
    inter, _ = await press_hub(rps, "发起挑战", ALICE)
    assert not any(entry["via"] == "response_defer" for entry in inter.outbox)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )
    assert modal.panel_id == (await state())["message_id"]
    modal.stake._value = "10"
    submit = FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)
    token, record = await single_pending()
    assert record["challenger_id"] == ALICE

    inter, _ = await press_hub(rps, "取消挑战", ALICE)
    assert any("已取消你的挑战" in text for text in texts(inter))
    assert inter.outbox[-1]["ephemeral"] is True
    assert (await state())["pending"] == {}
    assert pending_field() is None
    inter, _ = await press_hub(rps, "取消挑战", ALICE)
    assert any("你没有等待应战的挑战" in text for text in texts(inter))

    inter, _ = await press_hub(rps, "发起挑战", ALICE)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )
    modal.stake._value = "10"
    submit = FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)

    bob_inter, bob_view = await open_hub(BOB)
    _, bob_games = await press_hub(bob_view, "游戏", BOB)
    _, bob_rps = await press_hub(bob_games, "猜拳", BOB)
    inter, _ = await press_hub(bob_rps, "应战", BOB)
    assert not any(entry["via"] == "response_defer" for entry in inter.outbox)
    view = next(entry["view"] for entry in inter.outbox if entry["via"] == "response")
    assert isinstance(view, rpsarena.AcceptView)
    assert view.presser_id == BOB
    assert len(view.children[0].options) == 1
    assert inter.outbox[-1]["ephemeral"] is True


async def test_slash_record_command():
    import rpsarena

    await reset(season=1)
    await member_conf(ALICE).rating.set(500)
    await member_conf(ALICE).wins.set(9)
    await member_conf(ALICE).losses.set(1)
    await member_conf(ALICE).season.set(0)
    _, view = await open_hub(ALICE)
    inter, _ = await press_hub(view, "个人", ALICE)
    text = inter.outbox[-1]["embed"].description
    assert "本赛季积分 0 分（青铜），0 局 0 胜 0 负。" in text
    assert "今日救济金：未领取。" in text
    assert inter.outbox[-1]["ephemeral"] is True

    await member_conf(ALICE).rating.set(120)
    await member_conf(ALICE).wins.set(8)
    await member_conf(ALICE).losses.set(3)
    await member_conf(ALICE).season.set(1)
    # The counters only display for a record written today.
    await member_conf(ALICE).stat_day.set(rpsarena._beijing_day(time.time()))
    await member_conf(ALICE).claim_day.set(rpsarena._beijing_day(time.time()))
    _, view = await open_hub(ALICE)
    inter, _ = await press_hub(view, "个人", ALICE)
    text = inter.outbox[-1]["embed"].description
    assert "本赛季积分 120 分（黄金），11 局 8 胜 3 负。" in text
    assert "今日救济金：已领取。" in text


async def test_admin_commands_slash_and_prefix():
    await reset()
    admin = bot.get_command("rpsarena")
    ctx, inter = slash_ctx(ALICE)
    await admin.get_command("开启").callback(cog, ctx)
    data = await state()
    assert data["message_id"] != 0
    assert ctx.sent and ctx.sent[-1].embed is not None

    panel = ctx.sent[-1]
    challenge_inter = FakeInteraction(members[ALICE])
    challenge_inter.message = panel
    await choose(challenge_inter, "猜拳挑战")
    modal = next(
        entry["modal"] for entry in challenge_inter.outbox if entry["via"] == "response_modal"
    )
    modal.stake._value = "10"
    submit = FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)
    accept_press = FakeInteraction(members[BOB])
    accept_press.message = panel
    await choose(accept_press, "猜拳应战")
    select = accept_view(accept_press).children[0]
    select._values = [next(iter((await state())["pending"]))]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = None
    task = asyncio.create_task(select.callback(accept_inter))
    await wait_throw_view(accept_inter, BOB)
    ctx = prefix_ctx(ALICE)
    await bot.get_command("猜拳天梯管理 关闭").callback(cog, ctx)
    await asyncio.wait_for(task, 5)
    assert (await state())["message_id"] == 0
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000

    ctx = prefix_ctx(ALICE)
    await bot.get_command("rpsarena 开启").callback(cog, ctx)
    assert (await state())["message_id"] != 0

    ctx, inter = slash_ctx(ALICE)
    await admin.get_command("兑换码").callback(cog, ctx, 1, "CODE-ONE")
    assert await cog.config.guild(guild).codes() == {"1": ["CODE-ONE"]}
    assert "CODE-ONE" not in ctx.sent[-1].content

    await set_ranking(200, 1)(ALICE)
    await cog.config.guild(guild).pool.set(100)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    ctx, inter = slash_ctx(ALICE)
    await admin.get_command("结算赛季").callback(cog, ctx)
    assert (await state())["season"] == 1
    assert any("本赛季已结算" in (message.content or "") for message in ctx.sent)


async def test_prefix_member_commands_only_hint():
    await reset()
    ctx = prefix_ctx(ALICE)
    await bot.get_command("黑暗决斗").callback(cog, ctx)
    assert [message.content for message in ctx.sent] == [
        "请使用斜杠命令 /黑暗决斗。"
    ]
    ctx = prefix_ctx(ALICE)
    await bot.get_command("桃桃币").callback(cog, ctx)
    assert [message.content for message in ctx.sent] == [
        "请使用斜杠命令 /桃桃币。"
    ]
    data = await state()
    assert data["pending"] == {}
    assert data["matches"] == {}
    assert await balance(ALICE) == 1000


async def test_balance_command_shows_own_currency():
    await reset(balances={ALICE: 1234, BOB: 99})
    await bank.set_currency_name("桃桃币", guild)
    cmd = bot.get_command("桃桃币")
    calls = []
    original_ttl = cog._ttl_ephemeral

    async def capture(interaction, handle=None, *, ttl=None):
        calls.append((handle, ttl))
        await original_ttl(interaction, handle, ttl=ttl)

    cog._ttl_ephemeral = capture
    try:
        ctx, inter = slash_ctx(ALICE)
        await cmd.callback(cog, ctx)
        assert calls == [(None, None)]
    finally:
        cog._ttl_ephemeral = original_ttl
    entry = inter.outbox[-1]
    assert entry["via"] == "response"
    assert entry["content"] == "你现在有 1234 桃桃币。"
    assert entry["ephemeral"] is True

    real_balance = bank.get_balance

    async def fail_balance(member):
        raise RuntimeError("bank down")

    bank.get_balance = fail_balance
    try:
        ctx, inter = slash_ctx(ALICE)
        await cmd.callback(cog, ctx)
    finally:
        bank.get_balance = real_balance
    assert inter.outbox[-1]["content"] == "暂时无法读取余额，请稍后再试。"
    assert inter.outbox[-1]["ephemeral"] is True

    await reset(balances={ALICE: 1234}, message_ttl=0)
    await bank.set_currency_name("桃桃币", guild)
    ctx, inter = slash_ctx(ALICE)
    await cmd.callback(cog, ctx)
    assert inter.outbox[-1]["content"] == "你现在有 1234 桃桃币。"
    assert inter.outbox[-1]["ephemeral"] is True
    assert cog._ttl_followups == set()


async def test_admin_gate_and_pipeline():
    await reset()
    admin = bot.get_command("rpsarena")
    member = members[CAROL]
    for name in ("开启", "关闭", "结算赛季", "兑换码"):
        cmd = admin.get_command(name)
        member.guild_permissions = discord.Permissions.none()
        ctx = pipeline_ctx(member, cmd, name)
        ctx.permissions = discord.Permissions.none()
        assert await cmd.can_run(ctx) is False, name
        member.guild_permissions = discord.Permissions(manage_guild=True)
        ctx = pipeline_ctx(member, cmd, name)
        ctx.permissions = member.guild_permissions
        assert await cmd.can_run(ctx) is True, name

    member.guild_permissions = discord.Permissions.none()
    before = (await state())["message_id"]
    ctx = pipeline_ctx(member, admin, "开启")
    try:
        await admin.invoke(ctx)
    except commands.CheckFailure:
        pass
    else:
        raise AssertionError("a member without manage_guild must be refused")
    assert (await state())["message_id"] == before
    assert ctx.sent == []


async def test_stale_stake_modal_after_reopen():
    await reset()
    _, view = await open_hub(ALICE)
    _, games = await press_hub(view, "游戏", ALICE)
    _, rps = await press_hub(games, "猜拳", ALICE)
    inter, _ = await press_hub(rps, "发起挑战", ALICE)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )
    await cog._close(type("Ctx", (), {"guild": guild})())
    await cog._open(FakeCtx(guild, channel))
    modal.stake._value = "10"
    submit = FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)
    assert any("已失效" in text for text in texts(submit))
    assert (await state())["pending"] == {}
    assert await balance(ALICE) == 1000


async def test_closed_ladder_refuses_member_commands():
    await reset()
    await cog.config.guild(guild).message_id.set(0)
    ctx, inter = slash_ctx(ALICE)
    await bot.get_command("黑暗决斗").callback(cog, ctx)
    assert any("天梯尚未开启" in text for text in texts(inter))
    assert (await state())["pending"] == {}
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1000


async def test_stale_duel_hub_refused():
    await reset()
    _, view = await open_hub(ALICE)
    await cog.config.guild(guild).message_id.set(MESSAGE_ID + 1)
    for label in ("个人", "排行榜", "游戏"):
        inter, _ = await press_hub(view, label, ALICE)
        assert any("已失效" in text for text in texts(inter)), label
        assert not any(entry["via"] == "response_edit" for entry in inter.outbox), label


async def test_duel_hub_rejects_other_members():
    await reset()
    _, view = await open_hub(ALICE)
    inter = FakeInteraction(members[BOB])
    assert await view.interaction_check(inter) is False
    assert await press(view, "个人", inter) is False
    assert inter.outbox == []


async def test_relief_deposit_after_credit_keeps_the_day():
    import rpsarena

    await reset(balances={ALICE: 4})
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        await real_deposit(member, amount)
        raise RuntimeError("save failed after the credit")

    bank.deposit_credits = deposit
    try:
        inter = await claim(ALICE)
    finally:
        bank.deposit_credits = real_deposit
    assert await balance(ALICE) == 204
    assert any("领取成功" in text for text in texts(inter))
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    inter = await claim(ALICE)
    assert any("今天已经领过了" in text for text in texts(inter))
    assert await balance(ALICE) == 204


async def test_relief_deposit_before_credit_keeps_the_day():
    import rpsarena

    await reset(balances={ALICE: 4})
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    try:
        inter = await claim(ALICE)
    finally:
        bank.deposit_credits = real_deposit
    assert await balance(ALICE) == 4
    assert any("领取未成功" in text for text in texts(inter))
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    inter = await claim(ALICE)
    assert any("今天已经领过了" in text for text in texts(inter))
    assert await balance(ALICE) == 4


async def test_relief_transfer_after_failed_save_keeps_the_day():
    import rpsarena

    await reset(balances={ALICE: 4})
    real_deposit = bank.deposit_credits
    deposits = []

    async def deposit(member, amount):
        deposits.append((member.id, amount))
        await real_deposit(member, amount)
        # The member moves the allowance away before the handler reads the balance.
        await bank.set_balance(member, 4)
        raise RuntimeError("save failed")

    bank.deposit_credits = deposit
    try:
        inter = await claim(ALICE)
    finally:
        bank.deposit_credits = real_deposit
    assert deposits == [(ALICE, rpsarena.DAILY_CREDITS)]
    assert await balance(ALICE) == 4
    assert any("领取未成功" in text for text in texts(inter))
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    inter = await claim(ALICE)
    assert any("今天已经领过了" in text for text in texts(inter))
    assert await balance(ALICE) == 4


async def test_relief_unconfirmed_result_keeps_the_day():
    import rpsarena

    await reset(balances={ALICE: 4})
    real_deposit = bank.deposit_credits
    real_balance = bank.get_balance

    async def deposit(member, amount):
        await bank.set_balance(member, 100)
        raise RuntimeError("storage down")

    bank.deposit_credits = deposit
    handler = capture_logs()
    try:
        inter = await claim(ALICE)
    finally:
        bank.deposit_credits = real_deposit
        release_logs(handler)
    assert any("领取未成功" in text for text in texts(inter))
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    assert sum(
        1 for record in handler.records if "keeping the day marked" in record.getMessage()
    ) == 1
    inter = await claim(ALICE)
    assert any("今天已经领过了" in text for text in texts(inter))

    await reset(balances={ALICE: 4})
    failed = {"on": False}

    async def failing_balance(member):
        if failed["on"]:
            raise RuntimeError("storage down")
        return await real_balance(member)

    async def failing_deposit(member, amount):
        failed["on"] = True
        raise RuntimeError("storage down")

    bank.deposit_credits = failing_deposit
    bank.get_balance = failing_balance
    handler = capture_logs()
    try:
        inter = await claim(ALICE)
    finally:
        bank.deposit_credits = real_deposit
        bank.get_balance = real_balance
        release_logs(handler)
    assert any("领取未成功" in text for text in texts(inter))
    assert await member_conf(ALICE).claim_day() == rpsarena._beijing_day(time.time())
    assert sum(
        1 for record in handler.records if "keeping the day marked" in record.getMessage()
    ) == 1



async def test_code_crash_after_deposit_before_dm():
    import rpsarena

    class Crash(BaseException):
        pass

    await reset(
        balances={ALICE: 1000},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[
            {"id": ALICE, "rank": 1, "amount": 250, "code": "CODE-ONE", "before": 1000}
        ],
        codes={"1": ["CODE-ONE"]},
    )
    real_dm = cog._dm_code

    async def crash_dm(user_id, code):
        raise Crash()

    cog._dm_code = crash_dm
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        try:
            await cog._season_tick()
        except Crash:
            pass
    finally:
        unpatch_guild_lookup()
        cog._dm_code = real_dm
    data = await state()
    assert len(data["payouts"]) == 1
    assert data["payouts"][0]["paid"] is True
    assert data["codes"] == {"1": ["CODE-ONE"]}
    assert members[ALICE].dms == []

    fresh = rpsarena.RPSArena(bot)
    patch_guild_lookup()
    try:
        await fresh._settle_season(guild)
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [code_dm("CODE-ONE")]
    data = await state()
    assert data["payouts"] == []
    assert data["codes"] == {}
    assert members[BOB].dms == []
    await fresh._settle_season(guild)
    assert members[ALICE].dms == [code_dm("CODE-ONE")]


async def test_code_crash_after_dm_before_bookkeeping():
    import rpsarena

    class Crash(BaseException):
        pass

    await reset(
        balances={ALICE: 1000},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[
            {"id": ALICE, "rank": 1, "amount": 250, "code": "CODE-ONE", "before": 1000}
        ],
        codes={"1": ["CODE-ONE"]},
    )
    real_drop = cog._drop_delivery

    async def crash_drop(guild_, entry, code):
        raise Crash()

    cog._drop_delivery = crash_drop
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        try:
            await cog._season_tick()
        except Crash:
            pass
    finally:
        unpatch_guild_lookup()
        cog._drop_delivery = real_drop
    assert members[ALICE].dms == [code_dm("CODE-ONE")]
    data = await state()
    assert len(data["payouts"]) == 1
    assert data["payouts"][0]["paid"] is True
    assert data["codes"] == {"1": ["CODE-ONE"]}

    fresh = rpsarena.RPSArena(bot)
    patch_guild_lookup()
    try:
        await fresh._settle_season(guild)
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [code_dm("CODE-ONE"), code_dm("CODE-ONE")]
    data = await state()
    assert data["payouts"] == []
    assert data["codes"] == {}
    assert members[BOB].dms == []
    await fresh._settle_season(guild)
    assert len(members[ALICE].dms) == 2


async def test_settlement_while_delivering_is_refused():
    await reset(balances={ALICE: 1000, BOB: 1000})
    await set_ranking(200, 1)(ALICE)
    await set_ranking(180, 1)(BOB)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": ["CODE-A"], "2": ["CODE-B"]})
    await cfg.season_end.set(int(time.time()) - 1)
    real_dm = cog._dm_code
    reached = asyncio.Event()
    release = asyncio.Event()
    gate = {"first": True}

    async def paused_dm(user_id, code):
        if gate["first"]:
            gate["first"] = False
            reached.set()
            await release.wait()
        return await real_dm(user_id, code)

    cog._dm_code = paused_dm
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    first = asyncio.create_task(cog._settle_season(guild))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        cmd = bot.get_command("rpsarena").get_command("结算赛季")
        ctx = prefix_ctx(ALICE)
        try:
            await cmd.callback(cog, ctx)
        except commands.UserFeedbackCheckFailure as exc:
            refusal = str(exc)
        else:
            raise AssertionError("a settlement while delivering must be refused")
        assert "上赛季奖励还在发放" in refusal
        assert await cog._settle_season(guild) is False
        release.set()
        await asyncio.wait_for(first, 5)
    finally:
        unpatch_guild_lookup()
        cog._dm_code = real_dm
    data = await state()
    assert data["season"] == 1
    assert data["payouts"] == []
    assert data["codes"] == {}
    assert members[ALICE].dms == [code_dm("CODE-A")]
    assert members[BOB].dms == [code_dm("CODE-B")]
    assert len(channel.sent) == 1
    assert "CODE-A" not in channel.sent[0]["content"]


async def test_settlement_started_while_locked_sends_no_second_dm():
    # A settlement that passes the delivering check before the first one sets the flag
    # must still be refused once it gets the lock: the paid entries are kept for their
    # DMs, so a second delivery would message every winner twice.
    await reset(balances={ALICE: 100, BOB: 100})
    await set_ranking(200, 1)(ALICE)
    await set_ranking(180, 1)(BOB)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": ["CODE-A"], "2": ["CODE-B"]})
    await cfg.season_end.set(int(time.time()) - 1)
    real_dm = cog._dm_code
    real_deposit = bank.deposit_credits
    holding_lock = asyncio.Event()
    release_lock = asyncio.Event()
    dm_reached = asyncio.Event()
    release_dm = asyncio.Event()
    deposit_gate = {"first": True}
    dm_gate = {"first": True}

    async def paused_deposit(member, amount):
        if deposit_gate["first"]:
            deposit_gate["first"] = False
            holding_lock.set()
            await release_lock.wait()
        return await real_deposit(member, amount)

    async def paused_dm(user_id, code):
        if dm_gate["first"]:
            dm_gate["first"] = False
            dm_reached.set()
            await release_dm.wait()
        return await real_dm(user_id, code)

    bank.deposit_credits = paused_deposit
    cog._dm_code = paused_dm
    bot.get_user = lambda user_id: members.get(user_id)
    try:
        first = asyncio.create_task(cog._settle_season(guild))
        await asyncio.wait_for(holding_lock.wait(), 5)
        forced = asyncio.create_task(cog._settle_season(guild, force=True))
        await asyncio.sleep(0)  # passes the delivering check, then waits for the lock
        assert not forced.done()
        release_lock.set()
        await asyncio.wait_for(dm_reached.wait(), 5)
        assert await asyncio.wait_for(forced, 5) is False
        assert not first.done()
        release_dm.set()
        assert await asyncio.wait_for(first, 5) is True
    finally:
        bank.deposit_credits = real_deposit
        cog._dm_code = real_dm
        del bot.get_user
    data = await state()
    assert data["season"] == 1
    assert data["payouts"] == []
    assert data["codes"] == {}
    assert members[ALICE].dms == [code_dm("CODE-A")]
    assert members[BOB].dms == [code_dm("CODE-B")]


async def test_code_failed_bookkeeping_write_continues():
    import rpsarena

    await reset(balances={ALICE: 1000, BOB: 1000})
    await set_ranking(200, 1)(ALICE)
    await set_ranking(180, 1)(BOB)
    cfg = cog.config.guild(guild)
    await cfg.pool.set(100)
    await cfg.codes.set({"1": ["CODE-A"], "2": ["CODE-B"]})
    await cfg.season_end.set(int(time.time()) - 1)
    real_drop = cog._drop_delivery
    calls = []

    async def failing_drop(guild_, entry, code):
        calls.append(code)
        if code == "CODE-A":
            raise RuntimeError("storage down")
        return await real_drop(guild_, entry, code)

    cog._drop_delivery = failing_drop
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        cog._drop_delivery = real_drop
        del bot.get_user
    assert calls == ["CODE-A", "CODE-B"]
    assert members[ALICE].dms == [code_dm("CODE-A")]
    assert members[BOB].dms == [code_dm("CODE-B")]
    data = await state()
    assert data["season"] == 1
    assert data["codes"] == {"1": ["CODE-A"]}
    assert len(data["payouts"]) == 1
    assert data["payouts"][0]["paid"] is True
    assert channel.sent

    fresh = rpsarena.RPSArena(bot)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await fresh._settle_season(guild)
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [code_dm("CODE-A"), code_dm("CODE-A")]
    data = await state()
    assert data["payouts"] == []
    assert data["codes"] == {}


async def test_paid_entry_is_not_deposited_again():
    await reset(
        balances={ALICE: 1250},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=750,
        payouts=[
            {
                "id": ALICE,
                "rank": 1,
                "amount": 250,
                "code": "",
                "before": 1000,
                "paid": True,
            }
        ],
    )
    await cog._settle_season(guild)
    assert await balance(ALICE) == 1250
    assert (await state())["payouts"] == []
    assert (await state())["season"] == 1



async def test_slash_close_answers_and_refunds():
    await reset()
    challenge_a, accept_a, task_a, record_a = await start_match(ALICE, BOB)
    challenge_b, accept_b, task_b, record_b = await start_match(CAROL, DAVE)
    assert len(await match_records()) == 2
    ctx, inter = followup_slash_ctx(ALICE)
    await bot.get_command("rpsarena").get_command("关闭").callback(cog, ctx)
    data = await state()
    assert data["matches"] == {}
    for member_id in (ALICE, BOB, CAROL, DAVE):
        assert await balance(member_id) == 1000
    defers = [entry for entry in inter.outbox if entry["via"] == "response_defer"]
    assert len(defers) == 1 and defers[0]["ephemeral"] is True
    answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
    assert [entry["content"] for entry in answers] == ["天梯已关闭，未结算的押注已退回。"]
    await asyncio.wait_for(task_a, 5)
    await asyncio.wait_for(task_b, 5)


async def test_slash_close_refusal_answers_once():
    await reset()
    challenge_inter, accept_inter, task, record = await start_match(ALICE, BOB)
    real_deposit = bank.deposit_credits

    async def deposit(member, amount):
        if member.id == BOB:
            raise RuntimeError("storage down")
        return await real_deposit(member, amount)

    bank.deposit_credits = deposit
    ctx, inter = followup_slash_ctx(ALICE)
    cmd = bot.get_command("rpsarena").get_command("关闭")
    ctx.command = cmd
    ctx.bot = bot
    ctx.message = FakeMessage(MESSAGE_ID + 1000)
    exc = None
    try:
        try:
            await cmd.callback(cog, ctx)
        except commands.UserFeedbackCheckFailure as error:
            exc = error
    finally:
        bank.deposit_credits = real_deposit
    assert exc is not None
    defers = [entry for entry in inter.outbox if entry["via"] == "response_defer"]
    assert len(defers) == 1 and defers[0]["ephemeral"] is True
    from redbot.core._events import init_events

    init_events(bot, bot._cli_flags)
    ctx.cog = cog
    await bot.on_command_error(ctx, exc)
    answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
    assert [entry["content"] for entry in answers] == [str(exc)]
    for view in list(cog._round_views):
        view.stop()
        for event in view.round.events.values():
            event.set()
    await asyncio.wait_for(task, 5)


async def test_slash_commands_defer_once():
    admin = bot.get_command("rpsarena")
    cases = (
        ("关闭", admin, {}, "天梯已关闭"),
        ("结算赛季", admin, {"season_end": int(time.time()) - 1}, "本赛季已结算"),
        ("兑换码", admin, {}, "已加入第 1 名"),
    )
    for name, owner, overrides, expected in cases:
        await reset(**overrides)
        ctx, inter = followup_slash_ctx(ALICE)
        cmd = owner.get_command(name)
        if name == "兑换码":
            await cmd.callback(cog, ctx, 1, "CODE-X")
        else:
            await cmd.callback(cog, ctx)
        defers = [entry for entry in inter.outbox if entry["via"] == "response_defer"]
        assert len(defers) == 1, name
        assert defers[0]["ephemeral"] is True, name
        answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
        assert len(answers) == 1, (name, answers)
        assert expected in (answers[0]["content"] or ""), (name, answers)


async def test_slash_open_defers_public_and_posts_panel():
    await reset()
    ctx, inter = followup_slash_ctx(ALICE)
    await bot.get_command("rpsarena").get_command("开启").callback(cog, ctx)
    defers = [entry for entry in inter.outbox if entry["via"] == "response_defer"]
    assert len(defers) == 1
    assert defers[0]["ephemeral"] is False
    answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
    assert len(answers) == 1
    entry = answers[0]
    assert entry["embed"] is not None
    assert entry["view"] is not None
    labels = [getattr(button, "label", None) for button in entry["view"].children]
    assert labels == ["选择游戏", "排行榜", "每日领取"]
    assert entry["ephemeral"] is False


async def test_slash_challenge_modal_and_accept_defer_behavior():
    import rpsarena

    await reset()
    _, view = await open_hub(ALICE)
    _, games = await press_hub(view, "游戏", ALICE)
    _, rps = await press_hub(games, "猜拳", ALICE)
    inter, _ = await press_hub(rps, "发起挑战", ALICE)
    assert not any(entry["via"] == "response_defer" for entry in inter.outbox)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )

    # Invalid stake fails before deferring.
    bad_submit = FakeInteraction(members[ALICE])
    bad_submit.message = None
    modal.stake._value = "99"
    modal.wait_minutes._value = None
    await modal.on_submit(bad_submit)
    assert not any(entry["via"] == "response_defer" for entry in bad_submit.outbox)
    assert [entry["via"] for entry in bad_submit.outbox] == ["response"]

    # Valid submission defers with thinking=True and resolves via edit_original_response.
    valid_submit = FakeInteraction(members[ALICE])
    valid_submit.message = None
    modal.stake._value = "10"
    modal.wait_minutes._value = None
    await modal.on_submit(valid_submit)
    assert [entry["via"] for entry in valid_submit.outbox] == ["response_defer", "edit_original"]
    assert valid_submit.outbox[0]["ephemeral"] is True
    assert valid_submit.outbox[0]["thinking"] is True
    assert "挑战已发起" in valid_submit.outbox[1]["content"]

    # Duplicate submission after defer also resolves via edit_original_response (no followup).
    dup_submit = FakeInteraction(members[ALICE])
    dup_submit.message = None
    modal.stake._value = "10"
    modal.wait_minutes._value = None
    await modal.on_submit(dup_submit)
    assert [entry["via"] for entry in dup_submit.outbox] == ["response_defer", "edit_original"]
    assert "你已有挑战正在等待应战" in dup_submit.outbox[1]["content"]

    bob_inter, bob_view = await open_hub(BOB)
    _, bob_games = await press_hub(bob_view, "游戏", BOB)
    _, bob_rps = await press_hub(bob_games, "猜拳", BOB)
    inter, _ = await press_hub(bob_rps, "应战", BOB)
    assert not any(entry["via"] == "response_defer" for entry in inter.outbox)
    views = [
        entry["view"]
        for entry in inter.outbox
        if entry["via"] == "response" and isinstance(entry.get("view"), rpsarena.AcceptView)
    ]
    assert len(views) == 1
    assert views[0].presser_id == BOB


async def test_hub_actions_defer_once():
    await reset(balances={ALICE: 4})
    _, view = await open_hub(ALICE)
    inter, _ = await press_hub(view, "个人", ALICE)
    assert inter.outbox[-1]["via"] == "response_edit"
    profile = inter.outbox[-1]["view"]
    inter, _ = await press_hub(profile, "每日", ALICE)
    edits = [entry for entry in inter.outbox if entry["via"] == "response_edit"]
    assert len(edits) == 1 and "今日救济金：已领取" in edits[0]["embed"].description
    answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
    assert len(answers) == 1 and "领取成功" in (answers[0]["content"] or "")
    inter, _ = await press_hub(profile, "取消", ALICE)
    defers = [entry for entry in inter.outbox if entry["via"] == "response_defer"]
    assert len(defers) == 1 and defers[0]["ephemeral"] is True
    answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
    assert len(answers) == 1 and "你没有等待应战的挑战" in (answers[0]["content"] or "")

    await reset()
    _, view = await open_hub(ALICE)
    _, games = await press_hub(view, "游戏", ALICE)
    _, bridge = await press_hub(games, "断桥", ALICE)
    for label, expected in (
        ("加入", "当前没有断桥桌"),
        ("离桌", "断桥桌已失效"),
        ("开始", "断桥桌已失效"),
        ("取消", "断桥桌已失效"),
    ):
        inter, _ = await press_hub(bridge, label, ALICE)
        defers = [entry for entry in inter.outbox if entry["via"] == "response_defer"]
        assert len(defers) == 1, label
        assert defers[0]["ephemeral"] is True, label
        answers = [entry for entry in inter.outbox if entry["via"] == "followup"]
        assert len(answers) == 1, (label, answers)
        assert expected in (answers[0]["content"] or ""), (label, answers)


async def test_prefix_commands_never_defer():
    admin = bot.get_command("rpsarena")
    cases = (
        ("开启", admin, "panel"),
        ("关闭", admin, "天梯已关闭"),
        ("结算赛季", admin, "本赛季已结算"),
        ("兑换码", admin, "已加入第 1 名"),
    )
    for name, owner, expected in cases:
        await reset()
        ctx = prefix_ctx(ALICE)
        cmd = owner.get_command(name)
        if name == "兑换码":
            await cmd.callback(cog, ctx, 1, "CODE-P")
        elif name == "结算赛季":
            await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
            await cmd.callback(cog, ctx)
        else:
            await cmd.callback(cog, ctx)
        assert ctx.interaction is None
        assert len(ctx.sent) == 1, (name, [message.content for message in ctx.sent])
        if expected == "panel":
            assert ctx.sent[0].embed is not None
        else:
            assert expected in (ctx.sent[0].content or ""), (name, ctx.sent[0].content)

    await reset()
    ctx = prefix_ctx(ALICE)
    await bot.get_command("黑暗决斗").callback(cog, ctx)
    assert ctx.interaction is None
    assert len(ctx.sent) == 1
    assert "请使用斜杠命令 /黑暗决斗。" in ctx.sent[0].content


async def test_command_pipeline():
    await reset()
    admin = bot.get_command("rpsarena")
    member_cmd = bot.get_command("黑暗决斗")
    admin_member = members[ALICE]
    admin_member.guild_permissions = discord.Permissions(manage_guild=True)
    normal_member = members[CAROL]
    normal_member.guild_permissions = discord.Permissions.none()

    # Command.invoke runs the before-invoke hooks, which wait for Red to be ready.
    bot._red_ready.set()
    try:
        ctx = pipeline_ctx(admin_member, admin.get_command("兑换码"), "1 CODE-PIPE")
        ctx.permissions = admin_member.guild_permissions
        await admin.get_command("兑换码").invoke(ctx)
        assert await cog.config.guild(guild).codes() == {"1": ["CODE-PIPE"]}
        assert any("已加入第 1 名" in (message.content or "") for message in ctx.sent)

        ctx = pipeline_ctx(normal_member, member_cmd, "")
        ctx.permissions = discord.Permissions.none()
        await member_cmd.invoke(ctx)
        assert any("请使用斜杠命令" in (message.content or "") for message in ctx.sent)

        await cog.config.guild(guild).codes.set({})
        ctx = pipeline_ctx(normal_member, admin.get_command("兑换码"), "1 CODE-NO")
        ctx.permissions = discord.Permissions.none()
        try:
            await admin.get_command("兑换码").invoke(ctx)
        except commands.CheckFailure:
            pass
        else:
            raise AssertionError("a member without manage_guild must be refused")
        assert await cog.config.guild(guild).codes() == {}
        assert ctx.sent == []

        for group in (member_cmd, admin):
            dm_ctx = pipeline_ctx(normal_member, group, "")
            dm_ctx.guild = None
            try:
                await group.invoke(dm_ctx)
            except commands.NoPrivateMessage:
                pass
            else:
                raise AssertionError("a DM context must be refused")
    finally:
        bot._red_ready.clear()


async def test_accept_command_view_store_start():
    import rpsarena
    from discord.ui.view import ViewStore

    await reset()
    challenge_inter = await challenge(ALICE)
    token = next(iter((await state())["pending"]))
    bob_inter, bob_view = await open_hub(BOB)
    _, bob_games = await press_hub(bob_view, "游戏", BOB)
    _, bob_rps = await press_hub(bob_games, "猜拳", BOB)
    inter, _ = await press_hub(bob_rps, "应战", BOB)
    view = next(entry["view"] for entry in inter.outbox if entry["via"] == "response")
    assert isinstance(view, rpsarena.AcceptView)
    select = view.children[0]
    store = ViewStore(state=None)
    store.add_view(view, message_id=777777)
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = FakeMessage(777777)
    accept_inter.data = {
        "component_type": 3,
        "custom_id": select.custom_id,
        "values": [token],
    }
    store.dispatch_view(3, select.custom_id, accept_inter)
    await wait_throw_view(accept_inter, BOB)
    assert len(await match_records()) == 1
    assert (await state())["pending"] == {}
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await wait_matches_empty()
    assert await balance(ALICE) == 1008
    view.stop()


async def test_coded_entry_waits_for_confirmation():
    await reset(
        balances={ALICE: 1100},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=100,
        payouts=[
            {
                "id": ALICE,
                "rank": 1,
                "amount": 250,
                "code": "CODE-ONE",
                "before": 1000,
                "paying": True,
            }
        ],
        codes={"1": ["CODE-ONE"]},
    )
    await cog._settle_season(guild)
    data = await state()
    assert data["payouts"][0]["paying"]
    assert data["codes"] == {"1": ["CODE-ONE"]}
    assert data["pool"] == 100
    assert await balance(ALICE) == 1100

    await confirm_transfer(ALICE, True)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert not members[BOB].dms and members[ALICE].dms == [code_dm("CODE-ONE")]
    assert (await state())["codes"] == {}


async def test_coded_entry_cap_returns_to_pool():
    await reset(
        balances={ALICE: 1000},
        season=1,
        season_end=int(time.time()) + 3600,
        pool=100,
        payouts=[
            {"id": ALICE, "rank": 1, "amount": 250, "code": "CODE-ONE", "before": 1000}
        ],
        codes={"1": ["CODE-ONE"]},
    )
    await bank.set_max_balance(1100, guild)
    await cog._settle_season(guild)
    data = await state()
    assert data["payouts"] == []
    assert data["codes"] == {"1": ["CODE-ONE"]}
    assert data["pool"] == 350
    assert await balance(ALICE) == 1000
    await bank.set_max_balance(default_max_balance, guild)

    await set_ranking(200, 1)(BOB)
    await member_conf(BOB).season.set(1)
    await cog.config.guild(guild).pool.set(100)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        unpatch_guild_lookup()
        del bot.get_user
    assert members[BOB].dms == [code_dm("CODE-ONE")]
    assert (await state())["codes"] == {}



async def wait_for_view(interaction, view_type, timeout=5.0):
    import rpsarena

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        for entry in reversed(interaction.outbox):
            view = entry.get("view")
            if isinstance(view, view_type) and not view.is_finished():
                return view
        await asyncio.sleep(0.005)
    raise AssertionError(f"no {view_type.__name__}; outbox={texts(interaction)!r}")


async def settle_simple_match(winner="accepter", stake=10):
    """ALICE challenges, BOB accepts; the accepter wins 2:0 by default."""
    challenge_inter = await challenge(ALICE, stake)
    task, accept_inter = await accept_start(BOB)
    picks = [("剪刀", "石头"), ("剪刀", "石头")]
    if winner == "challenger":
        picks = [("石头", "剪刀"), ("石头", "剪刀")]
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, picks)
    await asyncio.wait_for(task, 5)
    return challenge_inter, accept_inter


async def test_revenge_popups_and_accept_starts_new_match():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    # BOB (the accepter) won: ALICE's popup rides the challenger interaction.
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    winner_view = await wait_for_view(accept_inter, rpsarena.ResultView)
    assert loser_view.revenge.disabled is False
    assert loser_view.revenge.style == discord.ButtonStyle.success
    assert winner_view.revenge.disabled is True
    assert winner_view.revenge.style == discord.ButtonStyle.gray
    embed = loser_view.embed
    assert embed.title == "对局结束"
    status = embed.fields[0].value
    assert "排名" in status and "剩余" in status and "积分" in status
    # Real values, not just keywords: BOB won and sits at 16 (青铜), ALICE at 0.
    assert f"<@{BOB}>  排名 #1 · 剩余 1008 credits · 积分 16（青铜）" in status
    assert f"<@{ALICE}>  排名 #2 · 剩余 990 credits · 积分 0（青铜）" in status

    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    # While the request pends the button flips into its cancel form.
    assert loser_view.revenge.label == "取消复仇"
    assert loser_view.revenge.disabled is False
    assert loser_view.revenge.style == discord.ButtonStyle.danger
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    assert len(cog._revenges) == 1
    offer = next(iter(cog._revenges.values()))
    assert offer["winner_id"] == BOB and offer["stake"] == 10
    assert "已向对方发送复仇申请" in loser_view.embed.description

    winner_click = FakeInteraction(members[BOB])
    accept_task = asyncio.create_task(press(dialog, "接受", winner_click))
    await wait_throw_view(loser_click, ALICE)
    await wait_throw_view(winner_click, BOB)
    assert cog._revenges == {}
    # The loser's popup says the revenge was accepted.
    assert "对方已接受复仇" in loser_view.embed.description
    # The new match runs on the two fresh interactions with the same stake.
    assert len(await match_records()) == 1
    record = await single_match()
    assert record["p1"] == ALICE and record["p2"] == BOB and record["stake"] == 10
    assert await balance(ALICE) == 980
    assert await balance(BOB) == 998
    await play_rounds(
        loser_click, winner_click, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(accept_task, 5)
    await wait_matches_empty()
    assert await balance(ALICE) == 998
    assert await balance(BOB) == 998
    assert await member_conf(ALICE).wins() == 1
    assert await member_conf(BOB).losses() == 1


async def test_revenge_decline_notifies_loser():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    rpsarena.REVENGE_NOTICE_TTL = 0.2
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "拒绝", winner_click)
    assert cog._revenges == {}
    assert "对方拒绝了您的复仇申请" in loser_view.embed.description
    # The rejection also reaches the loser as a direct ephemeral prompt: popup
    # line plus exactly one ephemeral copy, never two.
    assert sum("对方拒绝了您的复仇申请" in text for text in texts(loser_click)) == 1
    assert loser_view.message.view is None
    # The direct prompt is transient: it self-deletes after REVENGE_NOTICE_TTL.
    prompt = loser_click.followup.sent_handles[-1]
    assert prompt.deleted is False
    await asyncio.sleep(0.5)
    assert prompt.deleted is True
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008


async def test_revenge_timeout_notifies_loser():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 0.2
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    await asyncio.sleep(0.5)
    assert cog._revenges == {}
    assert "对方未回应，复仇申请已过期" in loser_view.embed.description
    assert (await state())["matches"] == {}


async def test_revenge_cancel_notifies_winner():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    rpsarena.REVENGE_NOTICE_TTL = 0.2
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    assert loser_view.revenge.label == "取消复仇"
    assert len(cog._revenges) == 1
    # The loser takes the request back; the winner's dialog greys out with a note.
    await press(loser_view, "取消复仇", loser_click)
    assert cog._revenges == {}
    assert dialog.is_finished() is True
    assert all(child.disabled for child in dialog.children)
    assert "败方已取消复仇申请" in dialog.message.embed.description
    assert "已取消复仇申请" in loser_view.embed.description
    assert loser_view.message.view is None
    # The winner's answered dialog (notice included) is transient now.
    await asyncio.sleep(0.5)
    assert dialog.message.deleted is True
    # Nothing started and no money moved.
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008


async def test_revenge_cancel_reaches_winner_without_dialog():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    rpsarena.REVENGE_NOTICE_TTL = 0.2
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    # The winner's dialog message is gone; the cancellation becomes a fresh
    # transient followup on the winner's original interaction.
    dialog.message = None
    await press(loser_view, "取消复仇", loser_click)
    assert cog._revenges == {}
    assert any("败方已取消复仇申请" in text for text in texts(accept_inter))
    notice = accept_inter.followup.sent_handles[-1]
    await asyncio.sleep(0.5)
    assert notice.deleted is True


async def test_revenge_double_press_sends_one_offer():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    # Two clicks race the edit; the guard reuses the live offer, so exactly one
    # request goes out and the button still ends up in its cancel form.
    click_a = FakeInteraction(members[ALICE])
    click_b = FakeInteraction(members[ALICE])
    await asyncio.gather(
        press(loser_view, "复仇", click_a),
        press(loser_view, "复仇", click_b),
    )
    assert len(cog._revenges) == 1
    assert loser_view.offer_id == next(iter(cog._revenges.values()))["id"]
    assert loser_view.revenge.label == "取消复仇"
    assert loser_view.revenge.disabled is False
    dialogs = [
        entry["view"]
        for entry in accept_inter.outbox
        if isinstance(entry.get("view"), rpsarena.RevengeResponseView)
    ]
    assert len(dialogs) == 1
    # Cleanup: cancel so later tests start clean.
    await press(loser_view, "取消复仇", click_a)
    assert cog._revenges == {}


async def test_revenge_expire_backs_off_after_accept_claims():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    key, offer = next(iter(cog._revenges.items()))
    winner_click = FakeInteraction(members[BOB])
    accept_task = asyncio.create_task(press(dialog, "接受", winner_click))
    # The accept path claims the offer synchronously (status flips before its
    # first await), so a late expiry run must see the claim and stay a no-op.
    # This pins the expiry guard, not the await-free claim itself: the claim's
    # sync flip is a comment contract at _revenge_responded, and an inserted
    # await there would not be caught here.
    while offer.get("status") == "offered":
        await asyncio.sleep(0.005)
    rpsarena.REVENGE_TIMEOUT = 0.2
    await cog._revenge_expire(guild, key)
    await wait_throw_view(loser_click, ALICE)
    await wait_throw_view(winner_click, BOB)
    assert cog._revenges == {}
    assert len(await match_records()) == 1
    await play_rounds(
        loser_click, winner_click, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(accept_task, 5)
    await wait_matches_empty()
    assert await balance(ALICE) == 998
    assert await balance(BOB) == 998


async def test_revenge_decline_reaches_loser_without_popup():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    # The result popup is gone (TTL-deleted) before the winner answers.
    loser_view.message = None
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "拒绝", winner_click)
    assert cog._revenges == {}
    # The rejection still reaches the loser through a fresh followup — and the
    # note's own fallback is skipped, so exactly one ephemeral copy arrives.
    assert sum("对方拒绝了您的复仇申请" in text for text in texts(loser_click)) == 1
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008


async def test_revenge_decline_stale_popup_single_notice():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    rpsarena.REVENGE_NOTICE_TTL = 0.2
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)

    class StalePopup:
        async def edit(self, **kw):
            raise RuntimeError("message gone")

    # The popup handle looks alive but every edit fails (message already gone):
    # the loser must still get exactly one rejection prompt, and a transient one.
    loser_view.message = StalePopup()
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "拒绝", winner_click)
    assert cog._revenges == {}
    assert sum("对方拒绝了您的复仇申请" in text for text in texts(loser_click)) == 1
    prompt = loser_click.followup.sent_handles[-1]
    await asyncio.sleep(0.5)
    assert prompt.deleted is True


async def test_result_view_timeout_greys():
    import rpsarena

    await reset()
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    assert loser_view.revenge.disabled is False
    cog._discard_view(loser_view)
    await loser_view.on_timeout()
    assert all(child.disabled for child in loser_view.children)
    assert loser_view.message.view is loser_view


async def test_revenge_button_needs_loser_balance():
    import rpsarena

    await reset(balances={ALICE: 25})
    challenge_inter, accept_inter = await settle_simple_match(
        winner="accepter", stake=20
    )
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    winner_view = await wait_for_view(accept_inter, rpsarena.ResultView)
    assert loser_view.revenge.disabled is True
    assert winner_view.revenge.disabled is True
    assert "余额不足" in loser_view.embed.footer.text


async def test_revenge_offer_freezes_normal_play_until_resolved():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    # While the offer pends the winner is frozen out of a normal challenge...
    # CAROL is not a party to the offer, so the freeze does not block her.
    other = await challenge(CAROL)
    pending = (await state())["pending"]
    token = next(
        key for key, record in pending.items() if record["challenger_id"] == CAROL
    )
    other_task, other_accept = await accept_start(BOB, token)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2
    while loop.time() < deadline:
        if any("复仇申请正在等待回应" in text for text in texts(other_accept)):
            break
        await asyncio.sleep(0.01)
    assert any("复仇申请正在等待回应" in text for text in texts(other_accept))
    # ...and so is the loser.
    loser_inter = await challenge(ALICE)
    assert any("复仇申请正在等待回应" in text for text in texts(loser_inter))
    assert await balance(ALICE) == 990  # freezing moved no money
    # The winner declines: the freeze lifts and normal play resumes.
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "拒绝", winner_click)
    assert cog._revenges == {}
    assert "对方拒绝了您的复仇申请" in loser_view.embed.description
    other_task, other_accept = await accept_start(BOB, token)
    await wait_throw_view(other_accept, BOB)
    await play_rounds(
        other, other_accept, CAROL, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(other_task, 5)


async def test_match_and_pending_caps_refuse():
    import rpsarena

    await reset()
    stuffed = {}
    for index in range(rpsarena.MAX_CONCURRENT_MATCHES):
        token = f"m{index}"
        stuffed[token] = {
            "p1": 100000 + 2 * index,
            "p2": 100001 + 2 * index,
            "stake": 5,
            "token": token,
            "before": [0, 0],
            "charged": [False, False],
            "taking": [False, False],
        }
    await cog.config.guild(guild).matches.set(stuffed)
    inter = await challenge(ALICE)
    assert any("对局数已达上限" in text for text in texts(inter))
    # The accept path is capped too: the check fires before the challenge is read.
    await cog.config.guild(guild).pending.set(
        {"free": {"challenger_id": CAROL, "stake": 5, "wait": 60, "at": time.time()}}
    )
    task, accept_inter = await accept_start(BOB, "free")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2
    while loop.time() < deadline:
        if any("对局数已达上限" in text for text in texts(accept_inter)):
            break
        await asyncio.sleep(0.01)
    assert any("对局数已达上限" in text for text in texts(accept_inter))
    await asyncio.wait_for(task, 5)

    await reset()
    pending = {
        f"p{index}": {
            "challenger_id": 200000 + index,
            "stake": 5,
            "wait": 60,
            "at": time.time(),
        }
        for index in range(rpsarena.PENDING_CAP)
    }
    await cog.config.guild(guild).pending.set(pending)
    inter = await challenge(ALICE)
    assert any("挑战已达上限" in text for text in texts(inter))


async def test_revenge_accept_refuses_at_match_cap():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    # Stuff the ladder to the cap with matches that do not involve the parties.
    stuffed = {}
    for index in range(rpsarena.MAX_CONCURRENT_MATCHES):
        token = f"cap{index}"
        stuffed[token] = {
            "p1": 100000 + 2 * index,
            "p2": 100001 + 2 * index,
            "stake": 5,
            "token": token,
            "before": [0, 0],
            "charged": [False, False],
            "taking": [False, False],
        }
    await cog.config.guild(guild).matches.set(stuffed)
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "接受", winner_click)
    assert any("对局数已达上限" in text for text in texts(winner_click))
    # The offer is torn down and nothing started: no money moved.
    assert cog._revenges == {}
    assert "复仇申请失效" in loser_view.embed.description
    assert len(await match_records()) == rpsarena.MAX_CONCURRENT_MATCHES
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008


async def test_ttl_deletes_cards_and_ephemerals_but_not_panel():
    import rpsarena

    await reset()
    rpsarena.MIN_TTL = 0  # tests need sub-minute TTLs; the command itself enforces the floor
    await cog.config.guild(guild).message_ttl.set(1)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    # While the match is live the card survives past the TTL: the timer re-arms.
    await asyncio.sleep(1.15)
    assert message.deleted is False
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    loser_popup = (await wait_for_view(challenge_inter, rpsarena.ResultView)).message
    winner_popup = (await wait_for_view(accept_inter, rpsarena.ResultView)).message
    result_message = next(
        msg
        for msg in channel.messages.values()
        if msg.embed is not None and msg.embed.title == "本场赛果"
    )
    assert result_message.deleted is False
    await asyncio.sleep(1.3)
    assert message.deleted is True
    assert result_message.deleted is True
    assert panel_message.deleted is False
    # The ephemeral prompts still follow the guild policy…
    assert any(handle.deleted for handle in accept_inter.followup.sent_handles)
    assert any(handle.deleted for handle in challenge_inter.followup.sent_handles)
    # …but the result popups are floored at REVENGE_POPUP_TTL: a one-second
    # policy must not sweep a popup that may still carry a pending offer.
    assert loser_popup.deleted is False
    assert winner_popup.deleted is False


async def test_ttl_zero_keeps_everything():
    await reset()
    await cog.config.guild(guild).message_ttl.set(0)
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    message = await live_match_message()
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(task, 5)
    await asyncio.sleep(1.3)
    assert message.deleted is False
    assert not any(handle.deleted for handle in accept_inter.followup.sent_handles)
    assert panel_message.deleted is False


async def test_ttl_command_sets_and_reports():
    cmd = bot.get_command("猜拳天梯管理").get_command("消息清除")
    assert cmd is not None
    await reset()
    ctx = prefix_ctx(ALICE)
    await cmd.callback(cog, ctx)
    assert "60 秒后自动清除" in ctx.sent[-1].content
    ctx = prefix_ctx(ALICE)
    await cmd.callback(cog, ctx, 60)
    assert await cog.config.guild(guild).message_ttl() == 60
    assert "60 秒后自动清除" in ctx.sent[-1].content
    ctx = prefix_ctx(ALICE)
    try:
        await cmd.callback(cog, ctx, 30)
        raise AssertionError("below-floor seconds were accepted")
    except commands.UserFeedbackCheckFailure:
        pass
    assert await cog.config.guild(guild).message_ttl() == 60
    ctx = prefix_ctx(ALICE)
    await cmd.callback(cog, ctx, 0)
    assert await cog.config.guild(guild).message_ttl() == 0
    assert "已关闭" in ctx.sent[-1].content
    ctx = prefix_ctx(ALICE)
    try:
        await cmd.callback(cog, ctx, 9999)
        raise AssertionError("out-of-range seconds were accepted")
    except commands.UserFeedbackCheckFailure:
        pass
    assert await cog.config.guild(guild).message_ttl() == 0
async def test_public_invite_lifecycle_accept_and_cancel():
    import rpsarena

    await reset()
    assert await cog._cancel_pending(None, ALICE) == "只能在服务器中使用。"
    challenge_inter = await challenge(ALICE, stake=10, wait=2)
    pending = (await state())["pending"]
    token, record = next(iter(pending.items()))
    invite = channel.messages[record["message_id"]]
    deadline = int(record["at"] + record["wait"])
    assert invite.embed.title == "猜拳挑战"
    assert f"<@{ALICE}>" in invite.embed.description
    assert [(f.name, f.value) for f in invite.embed.fields] == [
        ("双方各押", "10 credits"),
        ("胜者获得", "18 credits"),
        ("截止时间", f"<t:{deadline}:R>"),
    ]
    view = invite.view
    assert isinstance(view, rpsarena.InvitationView)
    links = [c for c in view.children if getattr(c, "url", None)]
    assert len(links) == 1
    assert links[0].label == "返回大厅"
    assert links[0].url == f"https://discord.com/channels/{GUILD_ID}/{CHANNEL_ID}/{MESSAGE_ID}"

    # Non-challenger cannot cancel via the public invitation button.
    bob_cancel = FakeInteraction(members[BOB])
    bob_cancel.message = invite
    await press(view, "取消", bob_cancel)
    assert any("只有发起者可以取消这条挑战" in t for t in texts(bob_cancel))
    assert token in (await state())["pending"]
    assert invite.edits == 0

    # Challenger cancels via the public invitation button.
    alice_cancel = FakeInteraction(members[ALICE])
    alice_cancel.message = invite
    await press(view, "取消", alice_cancel)
    assert any("已取消你的挑战" in t for t in texts(alice_cancel))
    assert (await state())["pending"] == {}
    assert invite.embed.title == "挑战已取消"
    assert f"<t:{deadline}:R>" in invite.embed.description
    assert isinstance(invite.view, rpsarena.NextChallengeView)

    # Clicking accept on the cancelled invitation is refused.
    bob_late = FakeInteraction(members[BOB])
    bob_late.message = invite
    await press(view, "接受", bob_late)
    assert any("挑战已失效" in t for t in texts(bob_late))

    # One-click accept starts and settles a match cleanly.
    challenge_inter = await challenge(ALICE, stake=10)
    pending = (await state())["pending"]
    token, record = next(iter(pending.items()))
    invite = channel.messages[record["message_id"]]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = invite
    task = asyncio.create_task(press(invite.view, "接受", accept_inter))
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert invite.embed.title == "对阵"
    assert invite.view is None
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["pool"] == 2
    assert channel.messages[channel.last_message_id].embed.title == "本场赛果"


async def test_public_invite_lifecycle_expire_reopen_close_season_reload():
    import rpsarena

    # 1. Expiry
    await reset()
    rpsarena.WAIT_UNIT = 0.05
    await challenge(ALICE, stake=10, wait=1)
    record = next(iter((await state())["pending"].values()))
    inv = channel.messages[record["message_id"]]
    await asyncio.sleep(0.15)
    assert (await state())["pending"] == {}
    assert inv.embed.title == "挑战已过期"
    assert f"<t:{int(record['at'] + record['wait'])}:R>" in inv.embed.description
    assert isinstance(inv.view, rpsarena.NextChallengeView)

    # 2. Reopen (_open)
    await reset()
    await challenge(ALICE, stake=10)
    inv_reopen = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    await cog._open(FakeCtx(guild, channel, members[ALICE]))
    assert (await state())["pending"] == {}
    assert inv_reopen.embed.title == "大厅已重开"
    assert inv_reopen.view is None

    # 3. Close (_close)
    await reset()
    await challenge(ALICE, stake=10)
    inv_close = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    await cog._close(type("Ctx", (), {"guild": guild})())
    assert (await state())["pending"] == {}
    assert inv_close.embed.title == "天梯已关闭"
    assert inv_close.view is None

    # 4. Season settlement
    await reset(season=1, season_end=int(time.time()) - 1)
    await challenge(ALICE, stake=10)
    inv_season = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    await cog._settle_season(guild, force=True)
    assert (await state())["pending"] == {}
    assert inv_season.embed.title == "赛季已结束"
    assert isinstance(inv_season.view, rpsarena.NextChallengeView)

    # 5. Reload (cached guild) and deferred _recover_when_ready (uncached guild)
    await reset()
    await challenge(ALICE, stake=10)
    inv_reload = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    fresh = rpsarena.RPSArena(bot)
    patch_guild_lookup()
    try:
        await fresh.cog_load()
    finally:
        unpatch_guild_lookup()
        fresh.cog_unload()
    assert (await state())["pending"] == {}
    assert inv_reload.embed.title == "重启后挑战已失效"
    assert isinstance(inv_reload.view, rpsarena.NextChallengeView)

    await reset()
    await challenge(ALICE, stake=10)
    inv_deferred = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    fresh2 = rpsarena.RPSArena(bot)
    bot.get_guild = lambda gid: None

    async def ready_now():
        return None

    bot.wait_until_ready = ready_now
    try:
        await fresh2.cog_load()
        assert inv_deferred.edits == 0
        patch_guild_lookup()
        await asyncio.wait_for(fresh2._recovery_task, 5)
    finally:
        unpatch_guild_lookup()
        del bot.wait_until_ready
        fresh2.cog_unload()
    assert inv_deferred.embed.title == "重启后挑战已失效"
    assert isinstance(inv_deferred.view, rpsarena.NextChallengeView)


async def test_invite_accept_money_refund_and_concurrency():
    import rpsarena

    # Self-accept on public invitation refused.
    await reset()
    await challenge(ALICE, stake=10)
    inv = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    self_inter = FakeInteraction(members[ALICE])
    self_inter.message = inv
    await press(inv.view, "接受", self_inter)
    assert any("不能应战自己的挑战" in t for t in texts(self_inter))
    assert len((await state())["pending"]) == 1

    # Concurrent one-click accepts: only one match starts, stakes withdrawn once.
    bob_inter = FakeInteraction(members[BOB])
    bob_inter.message = inv
    carol_inter = FakeInteraction(members[CAROL])
    carol_inter.message = inv
    t_bob = asyncio.create_task(press(inv.view, "接受", bob_inter))
    t_carol = asyncio.create_task(press(inv.view, "接受", carol_inter))
    await asyncio.sleep(0.05)
    records = await match_records()
    assert len(records) == 1
    match = next(iter(records.values()))
    winner_inter = bob_inter if match["p2"] == BOB else carol_inter
    loser_inter = carol_inter if match["p2"] == BOB else bob_inter
    assert any("挑战已失效" in t for t in texts(loser_inter))
    assert await balance(ALICE) == 990
    assert await balance(match["p2"]) == 990
    assert await balance(CAROL if match["p2"] == BOB else BOB) == 1000
    # Cleanly finish via timeout or throw: cancel via close so balances restore.
    await cog._close(type("Ctx", (), {"guild": guild})())
    await asyncio.gather(t_bob, t_carol)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await balance(CAROL) == 1000

    # Concurrent invite button accept + panel select accept.
    await reset()
    challenge_inter = await challenge(ALICE, stake=10)
    token = next(iter((await state())["pending"]))
    inv = channel.messages[(await state())["pending"][token]["message_id"]]
    panel_press = await press_accept(CAROL)
    select = accept_view(panel_press).children[0]
    select._values = [token]
    carol_panel_inter = FakeInteraction(members[CAROL])
    carol_panel_inter.message = None
    bob_btn_inter = FakeInteraction(members[BOB])
    bob_btn_inter.message = inv
    t1 = asyncio.create_task(press(inv.view, "接受", bob_btn_inter))
    t2 = asyncio.create_task(select.callback(carol_panel_inter))
    await asyncio.sleep(0.05)
    assert len(await match_records()) == 1
    await cog._close(type("Ctx", (), {"guild": guild})())
    await asyncio.gather(t1, t2)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert await balance(CAROL) == 1000

    # Withdrawal failure during one-click accept refunds first player and closes both invites.
    await reset()
    await challenge(ALICE, stake=10)
    await challenge(BOB, stake=10)
    pending = (await state())["pending"]
    alice_tok = next(k for k, v in pending.items() if v["challenger_id"] == ALICE)
    bob_tok = next(k for k, v in pending.items() if v["challenger_id"] == BOB)
    alice_inv = channel.messages[pending[alice_tok]["message_id"]]
    bob_inv = channel.messages[pending[bob_tok]["message_id"]]
    real_withdraw = bank.withdraw_credits

    async def fail_second(member, amount):
        if member.id == BOB:
            raise RuntimeError("bank down")
        return await real_withdraw(member, amount)

    bank.withdraw_credits = fail_second
    fail_inter = FakeInteraction(members[BOB])
    fail_inter.message = alice_inv
    try:
        await press(alice_inv.view, "接受", fail_inter)
    finally:
        bank.withdraw_credits = real_withdraw
    assert any("扣款失败" in t for t in texts(fail_inter))
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert (await state())["pending"] == {}
    assert bob_inv.embed.title == "挑战已取消"
    assert alice_inv.embed.title == "扣款失败，挑战已取消"
    await confirm_transfer(BOB)
    await cog._recover_guild(guild)
    assert (await state())["matches"] == {}

    # 3-tie refund via one-click accept.
    await reset()
    challenge_inter = await challenge(ALICE, stake=10)
    inv = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = inv
    t = asyncio.create_task(press(inv.view, "接受", accept_inter))
    await play_rounds(
        challenge_inter,
        accept_inter,
        ALICE,
        BOB,
        [("石头", "石头"), ("剪刀", "剪刀"), ("布", "布")],
    )
    await asyncio.wait_for(t, 5)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000
    assert (await state())["pool"] == 0
    assert "连续平局，押注已退还。" in channel.messages[channel.last_message_id].embed.description


async def test_accept_invite_edit_failure_does_not_strand_match():
    await reset()
    challenge_inter = await challenge(ALICE, stake=10)
    await challenge(BOB, stake=10)
    pending = (await state())["pending"]
    alice_tok = next(k for k, v in pending.items() if v["challenger_id"] == ALICE)
    bob_tok = next(k for k, v in pending.items() if v["challenger_id"] == BOB)
    alice_inv = channel.messages[pending[alice_tok]["message_id"]]
    bob_inv = channel.messages[pending[bob_tok]["message_id"]]

    async def boom_edit(*args, **kwargs):
        assert not cog._lock(guild).locked()
        raise RuntimeError("discord edit failed")

    bob_inv.edit = boom_edit
    accept_inter = FakeInteraction(members[BOB])
    accept_inter.message = alice_inv
    task = asyncio.create_task(press(alice_inv.view, "接受", accept_inter))
    await play_rounds(
        challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(task, 5)
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990

    # Stale challenge whose _end_invites edit raises RuntimeError still cleans pending and replies.
    await reset()
    await challenge(ALICE, stake=10)
    pending = (await state())["pending"]
    tok = next(iter(pending))
    inv = channel.messages[pending[tok]["message_id"]]
    cog._challenges.pop((GUILD_ID, tok), None)
    inv.edit = boom_edit
    bob_inter = FakeInteraction(members[BOB])
    bob_inter.message = inv
    await press(inv.view, "接受", bob_inter)
    assert any("挑战已失效" in t for t in texts(bob_inter))
    assert (await state())["pending"] == {}
    assert not cog._lock(guild).locked()


async def test_round_repost_after_50_messages_and_failure_paths():
    # 1. Buried card reposts after 50 chat messages (win + tie) and deletes old card.
    await reset()
    challenge_inter = await challenge(ALICE, stake=10)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    m1 = await live_match_message()

    for i in range(50):
        await channel.send(f"chat-{i}")
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await wait_throw_view(accept_inter, BOB)
    m2 = await live_match_message()
    assert m2.id != m1.id
    assert m2.id == channel.last_message_id
    assert m1.deleted is True
    assert "比分 1:0" in m2.embed.description

    for i in range(50):
        await channel.send(f"chat-tie-{i}")
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "石头")])
    await wait_throw_view(accept_inter, BOB)
    m3 = await live_match_message()
    assert m3.id != m2.id
    assert m3.id == channel.last_message_id
    assert m2.deleted is True
    assert "第 2 局平局，重新出拳。比分 1:0。" in m3.embed.description

    for i in range(50):
        await channel.send(f"chat-end-{i}")
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await asyncio.wait_for(task, 5)
    assert channel.messages[channel.last_message_id].embed.title == "本场赛果"
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990

    # 2. channel.send raising RuntimeError / OSError or bank.get_currency_name raising RuntimeError
    # during buried round repost does NOT cancel the match.
    for exc in (RuntimeError("send down"), OSError("socket reset"), "currency"):
        await reset()
        challenge_inter = await challenge(ALICE, stake=10)
        task, accept_inter = await accept_start(BOB)
        await wait_throw_view(accept_inter, BOB)
        m_old = await live_match_message()
        await channel.send("bury card")

        real_send = channel.send
        real_currency = bank.get_currency_name

        if exc == "currency":
            async def fail_currency(g):
                raise RuntimeError("currency down")
            bank.get_currency_name = fail_currency
        else:
            async def fail_send(*args, **kwargs):
                raise exc
            channel.send = fail_send

        try:
            await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
            await wait_throw_view(accept_inter, BOB)
        finally:
            channel.send = real_send
            bank.get_currency_name = real_currency

        assert (await state())["matches"] != {}
        if exc != "currency":
            assert "比分 1:0" in m_old.embed.description
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
        assert await balance(ALICE) == 1008
        assert await balance(BOB) == 990

    # 3. _remember_message returning False deletes the newly posted card and keeps old card.
    await reset()
    challenge_inter = await challenge(ALICE, stake=10)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    m_old = await live_match_message()
    await channel.send("bury card")
    before_count = len(channel.sent)
    real_remember = cog._remember_message

    async def fake_remember(g, m, mid):
        return False

    cog._remember_message = fake_remember
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await wait_throw_view(accept_inter, BOB)
    finally:
        cog._remember_message = real_remember
    assert len(channel.sent) == before_count + 1
    new_card = channel.messages[channel.last_message_id]
    assert new_card.deleted is True
    assert m_old.deleted is False
    assert "比分 1:0" in m_old.embed.description
    await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
    await asyncio.wait_for(task, 5)
    assert await balance(ALICE) == 1008

    # 4. old_card.delete raising RuntimeError / OSError does NOT cancel the match.
    for exc in (RuntimeError("delete down"), OSError("delete io")):
        await reset()
        challenge_inter = await challenge(ALICE, stake=10)
        task, accept_inter = await accept_start(BOB)
        await wait_throw_view(accept_inter, BOB)
        m_old = await live_match_message()

        async def fail_delete():
            raise exc

        m_old.delete = fail_delete
        await channel.send("bury card")
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await wait_throw_view(accept_inter, BOB)
        m_new = await live_match_message()
        assert m_new.id != m_old.id
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
        assert await balance(ALICE) == 1008
        assert await balance(BOB) == 990


async def test_post_result_failure_falls_back_to_match_card():
    import rpsarena

    # 1. Win settlement fallback when _post_result fails.
    await reset()
    challenge_inter = await challenge(ALICE, stake=10)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    card = await live_match_message()
    real_send = channel.send

    async def fail_send(*args, **kwargs):
        raise RuntimeError("cannot post result")

    channel.send = fail_send
    try:
        await play_rounds(
            challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
        )
        await asyncio.wait_for(task, 5)
    finally:
        channel.send = real_send
    assert isinstance(card.view, rpsarena.NextChallengeView)
    assert f"<@{ALICE}> 以 2:0 战胜 <@{BOB}>" in card.embed.description
    await drain()
    assert panel_message.embed.description == panel_description(running=0)
    assert await balance(ALICE) == 1008
    assert await balance(BOB) == 990
    assert (await state())["pool"] == 2

    # 2. Timeout refund cancel fallback when _post_result fails with OSError.
    await reset()
    rpsarena.THROW_TIMEOUT = 0.1
    await challenge(ALICE, stake=10)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    card = await live_match_message()
    real_send = channel.send

    async def fail_os(*args, **kwargs):
        raise OSError("network error")

    channel.send = fail_os
    try:
        await asyncio.wait_for(task, 5)
    finally:
        channel.send = real_send
        rpsarena.THROW_TIMEOUT = 20.0
    assert isinstance(card.view, rpsarena.NextChallengeView)
    assert card.embed.description == "双方超时，押注已退还。"
    await drain()
    assert panel_message.embed.description == panel_description(running=0)
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_season_settlement_delivers_codes_when_end_invites_fails():
    await reset(
        season=1,
        season_end=int(time.time()) - 1,
        pool=100,
        codes={"1": ["CODE-FAIL-INV"]},
    )
    await set_ranking(200, 1)(ALICE)
    await member_conf(ALICE).season.set(1)
    await challenge(BOB, stake=10)
    real_end = cog._end_invites

    async def fail_end(*args, **kwargs):
        raise RuntimeError("edit failed")

    cog._end_invites = fail_end
    bot.get_user = lambda user_id: members.get(user_id)
    patch_guild_lookup()
    try:
        await cog._settle_season(guild, force=True)
    finally:
        cog._end_invites = real_end
        unpatch_guild_lookup()
        del bot.get_user
    assert members[ALICE].dms == [code_dm("CODE-FAIL-INV")]
    assert (await state())["codes"] == {}
    assert any(
        "新赛季开始，积分已重置" in (post["content"] or "") for post in channel.sent
    )
    assert await balance(ALICE) == 1025


async def test_next_challenge_button_refused_when_closed_or_reloaded():
    import rpsarena

    # Closed ladder: both persistent cog._again and temporary NextChallengeView refuse.
    await reset(channel_id=0, message_id=0)
    temp_view = cog._track_view(
        rpsarena.NextChallengeView(cog, rpsarena._lobby_link(GUILD_ID, {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID}))
    )
    for view in (cog._again, temp_view):
        inter = FakeInteraction(members[ALICE])
        inter.message = FakeMessage(999999)
        await press(view, "发起挑战", inter)
        assert any("天梯尚未开启" in t for t in texts(inter))
        assert not any(entry["via"] == "response_modal" for entry in inter.outbox)

    # Unloaded cog stops tracked InvitationView and NextChallengeView and refuses before StakeModal.
    await reset()
    await challenge(ALICE, stake=10)
    inv_msg = channel.messages[next(iter((await state())["pending"].values()))["message_id"]]
    inv_view = inv_msg.view
    temp_view = cog._track_view(
        rpsarena.NextChallengeView(cog, rpsarena._lobby_link(GUILD_ID, {"channel_id": CHANNEL_ID, "message_id": MESSAGE_ID}))
    )
    cog.cog_unload()
    try:
        assert cog._again.is_finished() is True
        assert inv_view.is_finished() is True
        assert temp_view.is_finished() is True
        posted = await cog._post_result(guild, await state(), "赛果")
        assert posted is True
        post_result_msg = channel.messages[channel.last_message_id]
        assert isinstance(post_result_msg.view, rpsarena.NextChallengeView)
        assert post_result_msg.view.is_finished() is True
        for view in (cog._again, temp_view):
            inter = FakeInteraction(members[BOB])
            inter.message = FakeMessage(999998)
            await press(view, "发起挑战", inter)
            assert any("天梯正在重启" in t for t in texts(inter))
            assert not any(entry["via"] == "response_modal" for entry in inter.outbox)
    finally:
        cog._unloaded = False
        cog._again = rpsarena.NextChallengeView(cog)


async def test_on_stake_modal_edits_original_response_no_thinking_ghost():
    import rpsarena

    await reset()
    # 1. Valid submission -> defer(ephemeral=True, thinking=True) + edit_original_response, 0 followups.
    dup_modal = await challenge_modal(ALICE)
    ok_inter = await challenge(ALICE, stake=10)
    assert [e["via"] for e in ok_inter.outbox] == ["response_defer", "edit_original"]
    assert ok_inter.outbox[0]["thinking"] is True
    assert ok_inter.outbox[0]["ephemeral"] is True
    assert "挑战已发起" in ok_inter.outbox[1]["content"]

    # 2. Duplicate challenge -> edit_original, 0 followups.
    dup_inter = await submit_stake(ALICE, 10, modal=dup_modal)
    assert [e["via"] for e in dup_inter.outbox] == ["response_defer", "edit_original"]
    assert "你已有挑战正在等待应战" in dup_inter.outbox[1]["content"]

    # 3. Insufficient balance -> edit_original, 0 followups.
    await bank.set_balance(members[CAROL], 2)
    poor_inter = await challenge(CAROL, stake=10)
    assert [e["via"] for e in poor_inter.outbox] == ["response_defer", "edit_original"]
    assert "你的余额不足" in poor_inter.outbox[1]["content"]

    # 4. Busy player -> edit_original, 0 followups.
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    busy_modal = rpsarena.StakeModal(cog, guild, MESSAGE_ID)
    busy_inter = await submit_stake(ALICE, 10, modal=busy_modal)
    assert [e["via"] for e in busy_inter.outbox] == ["response_defer", "edit_original"]
    assert "你已有对局正在进行" in busy_inter.outbox[1]["content"]

    # 5. Stale / closed panel -> edit_original, 0 followups.
    stale_modal = rpsarena.StakeModal(cog, guild, MESSAGE_ID + 777)
    stale_inter = await submit_stake(DAVE, 10, modal=stale_modal)
    assert [e["via"] for e in stale_inter.outbox] == ["response_defer", "edit_original"]
    assert "这个面板已失效" in stale_inter.outbox[1]["content"]

    # 6. Unloaded cog -> edit_original, 0 followups.
    cog._unloaded = True
    try:
        unloaded_modal = rpsarena.StakeModal(cog, guild, MESSAGE_ID)
        unloaded_inter = await submit_stake(DAVE, 10, modal=unloaded_modal)
        assert [e["via"] for e in unloaded_inter.outbox] == ["response_defer", "edit_original"]
        assert "天梯正在重启" in unloaded_inter.outbox[1]["content"]
    finally:
        cog._unloaded = False

    # 7. ThrowView prompts for the live match still arrive via followup.
    await play_rounds(ok_inter, accept_inter, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")])
    await asyncio.wait_for(task, 5)
    assert any(
        e["via"] == "followup" and isinstance(e.get("view"), rpsarena.ThrowView)
        for e in ok_inter.outbox
    )

    # 8. Unload during _post_invite does not persist pending/expiry and resolves via edit_original.
    await reset()
    real_post_invite = cog._post_invite

    async def post_then_unload(*args, **kwargs):
        msg = await real_post_invite(*args, **kwargs)
        cog.cog_unload()
        return msg

    cog._post_invite = post_then_unload
    unload_post_inter = None
    try:
        unload_post_inter = await challenge(ALICE, stake=10)
    finally:
        cog._post_invite = real_post_invite
        cog._unloaded = False
        cog._again = rpsarena.NextChallengeView(cog)
    assert (await state())["pending"] == {}
    assert cog._expiry == {}
    inv_msg = channel.messages[channel.last_message_id]
    assert inv_msg.embed.title == "重启后挑战已失效"
    assert inv_msg.view.is_finished() is True
    assert [e["via"] for e in unload_post_inter.outbox] == ["response_defer", "edit_original"]
    assert "天梯正在重启" in unload_post_inter.outbox[1]["content"]

    # 9. cfg.pending.set failure during _on_stake closes invite and resolves thinking via edit_original.
    await reset()
    driver = cog.config._driver
    real_driver_set = driver.set

    async def fail_pending_set(identifier_data, value=None):
        if "pending" in tuple(identifier_data.identifiers):
            raise RuntimeError("disk full")
        return await real_driver_set(identifier_data, value=value)

    fail_modal = await challenge_modal(ALICE)
    driver.set = fail_pending_set
    fail_inter = FakeInteraction(members[ALICE])
    fail_inter.message = None
    fail_modal.stake._value = "10"
    fail_modal.wait_minutes._value = None
    raised = False
    try:
        await fail_modal.on_submit(fail_inter)
    except RuntimeError as exc:
        assert str(exc) == "disk full"
        raised = True
    finally:
        driver.set = real_driver_set
    assert raised is True
    inv_msg = channel.messages[channel.last_message_id]
    assert inv_msg.embed.title == "挑战发布失败"
    assert [e["via"] for e in fail_inter.outbox] == ["response_defer", "edit_original"]
    assert "挑战发布失败" in fail_inter.outbox[1]["content"]


async def open_revenge_offer():
    """M1: ALICE loses to BOB, the loser presses 复仇.
    Returns (loser_view, dialog, offer, challenge_inter, accept_inter, loser_click)."""
    import rpsarena

    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    offer = next(iter(cog._revenges.values()))
    return loser_view, dialog, offer, challenge_inter, accept_inter, loser_click


async def test_retired_revenge_dialog_is_greyed_out():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    # Season-style cleanup retires the offer before anyone presses a button.
    loser_view, dialog, _, _, _, _ = await open_revenge_offer()
    assert dialog.is_finished() is False
    assert dialog.message is not None
    assert dialog.message.edits == 0
    assert all(child.disabled is False for child in dialog.children)
    assert loser_view.is_finished() is False
    assert all(child.disabled is False for child in loser_view.children)
    grey_edits_before = loser_view.message.edits
    await cog._forget_revenges(guild.id)
    assert cog._revenges == {}
    # Retirement must disable the buttons and edit the message before stopping.
    # A still-clickable button on a dead view is exactly Discord's
    # "This interaction failed" after expiry, settlement or close.
    assert dialog.is_finished() is True
    assert all(child.disabled for child in dialog.children)
    assert dialog.message.edits == 1
    assert dialog.message.view is dialog
    # The loser's popup (with the 取消复仇 button) is greyed the same way; the
    # flip already edited it, so count relative to the pre-retirement state.
    assert loser_view.is_finished() is True
    assert all(child.disabled for child in loser_view.children)
    assert loser_view.message.edits == grey_edits_before + 1
    assert loser_view.message.view is loser_view


async def test_stale_dialog_cannot_touch_new_offer():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    # O1: ALICE loses to BOB, revenge offered, BOB holds dialog V1.
    loser_view1, dialog1, offer1, _, _, _ = await open_revenge_offer()
    # Season-style cleanup retires O1 and kills V1.
    await cog._forget_revenges(guild.id)
    assert cog._revenges == {}
    assert dialog1.is_finished() is True
    # O2: the same loser loses to CAROL; the key is reused but the id differs.
    c2 = await challenge(CAROL)
    pending = (await state())["pending"]
    token2 = next(key for key, r in pending.items() if r["challenger_id"] == CAROL)
    t2, a2 = await accept_start(ALICE, token2)
    await wait_throw_view(a2, ALICE)
    await play_rounds(c2, a2, CAROL, ALICE, [("石头", "剪刀"), ("石头", "剪刀")])
    await asyncio.wait_for(t2, 5)
    loser_view2 = await wait_for_view(a2, rpsarena.ResultView)
    loser_click2 = FakeInteraction(members[ALICE])
    await press(loser_view2, "复仇", loser_click2)
    dialog2 = await wait_for_view(c2, rpsarena.RevengeResponseView)
    offer2 = next(iter(cog._revenges.values()))
    assert offer2["id"] != offer1["id"]
    assert offer2["winner_id"] == CAROL
    balances_before = (await balance(ALICE), await balance(CAROL))
    # BOB's stale V1 presses accept: refused by id mismatch, O2 untouched.
    bob_press = FakeInteraction(members[BOB])
    await press(dialog1, "接受", bob_press)
    assert any("已失效" in text for text in texts(bob_press))
    assert len(cog._revenges) == 1
    assert next(iter(cog._revenges.values()))["id"] == offer2["id"]
    assert (await balance(ALICE), await balance(CAROL)) == balances_before
    # BOB's stale V1 cannot decline O2 either.
    bob_press2 = FakeInteraction(members[BOB])
    await press(dialog1, "拒绝", bob_press2)
    assert any("已失效" in text for text in texts(bob_press2))
    assert len(cog._revenges) == 1
    # The real winner still controls O2.
    carol_press = FakeInteraction(members[CAROL])
    await press(dialog2, "拒绝", carol_press)
    assert cog._revenges == {}
    assert "对方拒绝了您的复仇申请" in loser_view2.embed.description


async def test_revenge_click_refusals():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    # Ladder closed: the click is refused before anything else.
    await cog.config.guild(guild).message_id.set(0)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    assert any("天梯尚未开启" in text for text in texts(loser_click))
    assert cog._revenges == {}
    # Someone already in a match.
    await cog.config.guild(guild).message_id.set(MESSAGE_ID)
    other = await challenge(CAROL)
    pending = (await state())["pending"]
    token = next(key for key, r in pending.items() if r["challenger_id"] == CAROL)
    other_task, other_accept = await accept_start(BOB, token)
    await wait_throw_view(other_accept, BOB)
    loser_click2 = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click2)
    assert any("双方中已有人进入对局" in text for text in texts(loser_click2))
    assert cog._revenges == {}
    # Play the ordinary match out, then have the loser hang a challenge.
    await play_rounds(
        other, other_accept, CAROL, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(other_task, 5)
    await challenge(ALICE)
    loser_click3 = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click3)
    assert any("双方中已有人挂出了挑战" in text for text in texts(loser_click3))
    assert cog._revenges == {}


async def test_revenge_busy_guild_scope_and_normal_paths():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    # An offer in another server must not block this guild.
    cog._revenges[(GUILD2_ID, ALICE)] = {
        "id": "elsewhere",
        "loser_id": ALICE,
        "winner_id": BOB,
        "stake": 10,
        "at": time.time(),
        "status": "offered",
    }
    inter = await challenge(ALICE)
    assert not any("复仇申请正在等待回应" in text for text in texts(inter))
    await reset()
    # Same-guild offer: the winner cannot open a normal challenge...
    _, dialog, offer, _, _, _ = await open_revenge_offer()
    assert offer["winner_id"] == BOB
    winner_inter = await challenge(BOB)
    assert any("复仇申请正在等待回应" in text for text in texts(winner_inter))
    # ...nor accept a normal challenge...
    other = await challenge(CAROL)
    pending = (await state())["pending"]
    token = next(key for key, r in pending.items() if r["challenger_id"] == CAROL)
    other_task, other_accept = await accept_start(BOB, token)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2
    while loop.time() < deadline:
        if any("复仇申请正在等待回应" in text for text in texts(other_accept)):
            break
        await asyncio.sleep(0.01)
    assert any("复仇申请正在等待回应" in text for text in texts(other_accept))
    await asyncio.wait_for(other_task, 5)
    # ...and the loser cannot open one either.
    loser_inter = await challenge(ALICE)
    assert any("复仇申请正在等待回应" in text for text in texts(loser_inter))
    # Cleanup: the winner declines so later tests start clean.
    bob_press = FakeInteraction(members[BOB])
    await press(dialog, "拒绝", bob_press)
    assert cog._revenges == {}


async def test_popup_send_failure_degrades():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    real_send = accept_inter.followup.send

    async def explode(*args, **kwargs):
        raise RuntimeError("webhook down")

    accept_inter.followup.send = explode
    try:
        loser_click = FakeInteraction(members[ALICE])
        await press(loser_view, "复仇", loser_click)
    finally:
        accept_inter.followup.send = real_send
    # The offer is rolled back and the loser is told the request never arrived.
    assert cog._revenges == {}
    assert "无法联系对方" in loser_view.embed.description
    assert not any(
        isinstance(entry.get("view"), rpsarena.RevengeResponseView)
        for entry in accept_inter.outbox
    )


async def test_refund_match_sends_no_popups():
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.3
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    await asyncio.wait_for(task, 5)
    # Both players timed out: a refund, no winner, no popups.
    assert not any(
        isinstance(entry.get("view"), rpsarena.ResultView)
        for entry in challenge_inter.outbox + accept_inter.outbox
    )
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_close_clears_offers_and_dialog():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    _, dialog, _, _, _, _ = await open_revenge_offer()
    await cog._close(type("Ctx", (), {"guild": guild})())
    assert cog._revenges == {}
    assert dialog.is_finished() is True
    assert not any(
        isinstance(view, rpsarena.RevengeResponseView) for view in cog._revenge_views
    )


async def test_double_accept_is_refused():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    loser_view, dialog, offer, _, _, loser_click = await open_revenge_offer()
    offer_id = offer["id"]
    winner_click = FakeInteraction(members[BOB])
    accept_task = asyncio.create_task(press(dialog, "接受", winner_click))
    await wait_throw_view(loser_click, ALICE)
    await wait_throw_view(winner_click, BOB)
    assert cog._revenges == {}
    # A second accept on the same dialog finds no offer: refused, nothing re-charged.
    await cog._revenge_responded(winner_click, dialog.key, offer_id, True)
    assert any("已失效" in text for text in texts(winner_click))
    assert len(await match_records()) == 1
    await play_rounds(
        loser_click, winner_click, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(accept_task, 5)
    assert (await state())["matches"] == {}


async def test_zombie_offer_cleared_when_storage_fails():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    loser_view, dialog, _, _, _, _ = await open_revenge_offer()
    driver = cog.config._driver
    real_set = driver.set

    async def fail_match_set(identifier_data, value=None):
        if "matches" in tuple(identifier_data.identifiers):
            raise RuntimeError("disk full")
        return await real_set(identifier_data, value=value)

    driver.set = fail_match_set
    try:
        winner_click = FakeInteraction(members[BOB])
        await press(dialog, "接受", winner_click)
    finally:
        driver.set = real_set
    # The offer is retired even though storage exploded mid-acceptance.
    assert cog._revenges == {}
    assert any("开启失败" in text for text in texts(winner_click))
    assert "复仇申请失效" in loser_view.embed.description
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008


async def test_ttl_floor_and_clamp():
    cmd = bot.get_command("猜拳天梯管理").get_command("消息清除")
    await reset()
    ctx = prefix_ctx(ALICE)
    try:
        await cmd.callback(cog, ctx, 30)
        raise AssertionError("below-floor seconds were accepted")
    except commands.UserFeedbackCheckFailure:
        pass
    assert await cog.config.guild(guild).message_ttl() == 60
    # Reads clamp a hand-edited config value into the playable range.
    await cog.config.guild(guild).message_ttl.set(10)
    assert await cog._guild_ttl(guild) == 60
    import rpsarena

    await cog.config.guild(guild).message_ttl.set(rpsarena.MAX_TTL + 5000)
    assert await cog._guild_ttl(guild) == rpsarena.MAX_TTL
    await cog.config.guild(guild).message_ttl.set(0)
    assert await cog._guild_ttl(guild) == 0


async def test_result_popup_survives_both_revenge_windows():
    import rpsarena

    await reset()
    # The popup must outlive two back-to-back windows: the loser can start a
    # revenge as late as REVENGE_TIMEOUT after the popup was sent, and that
    # offer lives another REVENGE_TIMEOUT. A clearing policy shorter than both
    # must never sweep the cancel button mid-offer; 0 still means never delete.
    rpsarena.MIN_TTL = 0
    rpsarena.REVENGE_TIMEOUT = 2.0
    rpsarena.REVENGE_POPUP_TTL = int(rpsarena.REVENGE_TIMEOUT) * 2 + 1
    assert cog._popup_ttl(0) == 0
    assert cog._popup_ttl(600) == 600
    assert cog._popup_ttl(4) == rpsarena.REVENGE_POPUP_TTL
    # A one-second clearing policy is the trap: without the floor it would
    # delete the popup before the offer could even expire.
    await cog.config.guild(guild).message_ttl.set(1)
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    popup = loser_view.message
    await asyncio.sleep(1.3)
    assert popup.deleted is False  # the floor outlived the 1s guild policy
    # Flip into the cancel form while the popup is still up.
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    assert loser_view.revenge.label == "取消复仇"
    await asyncio.sleep(1.3)
    assert popup.deleted is False  # offer still pending, popup must be around
    # The offer expires unanswered; the popup follows at send + popup TTL.
    await asyncio.sleep(3.3)
    assert "对方未回应，复仇申请已过期" in loser_view.embed.description
    assert popup.deleted is True


async def test_invite_survives_pending_then_ttl():
    import rpsarena

    await reset()
    rpsarena.MIN_TTL = 0
    await cog.config.guild(guild).message_ttl.set(1)
    inter = await challenge(ALICE)
    pending = (await state())["pending"]
    token = next(iter(pending))
    invite = channel.messages[pending[token]["message_id"]]
    # A pending invitation is a live affordance: never TTL-deleted mid-wait.
    await asyncio.sleep(1.15)
    assert invite.deleted is False
    # Cancelling closes it with a final edit, and only then does the TTL apply.
    reply = await cog._cancel_pending(guild, ALICE, token)
    assert "已取消" in reply
    await asyncio.sleep(1.3)
    assert invite.deleted is True


async def test_popup_buttons_grey_after_reload():
    import rpsarena

    await reset()
    challenge_inter = FakeInteraction(members[ALICE])
    accept_inter = FakeInteraction(members[BOB])
    cog._unloaded = True
    match = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "probe",
        "before": [1000, 1000],
        "charged": [False, False],
        "taking": [False, False],
    }
    await cog._send_result_popups(guild, match, BOB, challenge_inter, accept_inter, "测试文本")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    winner_view = await wait_for_view(accept_inter, rpsarena.ResultView)
    assert loser_view.revenge.disabled is True
    assert winner_view.revenge.disabled is True
    assert "复仇暂不可用" in loser_view.embed.footer.text
    cog._unloaded = False

async def test_review_command_is_scoped_and_receipts_are_single_use():
    uncertain = dict(CRASHED, winner=ALICE, prize=18, paying=True)
    live = dict(CRASHED, token="live", p1=CAROL, p2=DAVE)
    await reset(matches={"crash": uncertain, "live": live}, balances={ALICE: 970})
    ctx = FakeCtx(guild, channel, members[BOB])

    async def review(*args):
        await cog.review_transfer.callback(cog, ctx, *args)
        return ctx.sent[-1].content

    result = await review()
    assert f"<@{ALICE}> +18" in result
    receipt = result.split()[-1]
    assert receipt in await review("查询")
    confirmed = await review("未执行", receipt)
    assert "已记录" in confirmed
    assert "恢复或结算检查" in confirmed
    assert "没有匹配" in await review("未执行", receipt)
    assert (await state())["matches"] == {"live": live}
    assert await balance(ALICE) == 988


async def test_ambiguous_season_payout_does_not_release_prize_or_code():
    for value in (1000, 1250, 980):
        row = dict(id=ALICE, rank=1, amount=250, code="CODE", paying=True, before=1000)
        await reset(balances={ALICE: value}, pool=750, payouts=[row])
        await cog._settle_season(guild)
        data = await state()
        assert data["payouts"] == [row] and data["pool"] == 750
        assert await balance(ALICE) == value and not members[ALICE].dms


TESTS = (
    test_review_command_is_scoped_and_receipts_are_single_use,
    test_ambiguous_season_payout_does_not_release_prize_or_code,
    test_load_and_admin_checks,
    test_two_zero_sweep_settles_once,
    test_strong_win_gains_less_than_upset,
    test_two_one_settles_once_and_withdraws_one_stake,
    test_tie_does_not_count_and_match_continues,
    test_three_ties_refund_and_change_no_rating,
    test_decided_round_resets_tie_counter,
    test_timeout_win_settles_and_refund_changes_nothing,
    test_timeout_in_later_round_ends_match,
    test_replay_immediately_and_loser_can_play,
    test_leaderboard_order_and_own_line,
    test_panel_shows_vacant_then_leader,
    test_day_rollover_cuts_display_and_next_match,
    test_both_timeout_refunds,
    test_insufficient_balance_refused,
    test_self_accept_refused,
    test_expired_challenge_clears_and_refreshes,
    test_stale_expiry_keeps_newer_challenge,
    test_close_during_match_does_not_double_pay,
    test_restart_recovery_refunds_match,
    test_uncached_players_can_play,
    test_refund_reaches_player_who_left,
    test_stale_panel_refused,
    test_game_menu_opens_ephemeral_with_options,
    test_stale_game_menu_refused,
    test_crashed_match_refunds,
    test_failed_second_withdrawal_never_credits_accepter,
    test_restart_clears_pending_challenge,
    test_crash_before_withdrawal_creates_nothing,
    test_crash_after_payout_never_pays_twice,
    test_crash_between_verdict_and_payout_pays_winner_once,
    test_moved_winner_balance_still_gets_prize,
    test_failed_refund_retries_only_the_unpaid_player,
    test_decided_match_is_never_refunded,
    test_payout_failure_pays_after_confirmation,
    test_close_refunds_live_match_whose_balance_moved,
    test_unload_disables_panel_buttons,
    test_challenge_opens_stake_modal,
    test_modal_rejects_bad_stakes,
    test_out_of_range_pending_cannot_be_accepted,
    test_acceptor_cannot_afford_same_stake,
    test_r1_deadline_starts_before_first_view,
    test_r2_throw_views_only_via_followup,
    test_r4_failed_refund_says_so_and_refreshes,
    test_challenge_and_accept_guards_during_match,
    test_challenge_twice_refused,
    test_throw_view_rejects_non_player,
    test_picked_prompt_drops_button_row,
    test_open_creates_panel_and_refuses_while_unsettled,
    test_cog_load_sets_season_end_for_old_panel,
    test_ready_refresh_switches_panel_to_three_buttons,
    test_stake_of_6_gives_prize_10_and_fee_2,
    test_crash_after_verdict_pays_prize_without_second_fee,
    test_currency_name_appears_in_texts,
    test_season_pays_prizes_in_rank_order_and_carries_pool,
    test_season_with_fewer_players_pays_existing_ranks,
    test_season_crash_mid_payout_retries_only_unpaid,
    test_season_does_not_pay_a_moved_balance,
    test_old_season_ratings_do_not_count,
    test_season_code_is_dmed_to_the_right_player,
    test_season_failed_dm_posts_notice_without_code,
    test_match_in_progress_delays_settlement,
    test_cross_midnight_match_payout_failure_still_closes,
    test_cross_midnight_result_belongs_to_the_new_season,
    test_settle_command_refuses_live_match,
    test_code_command_appends_duplicates_and_clears,
    test_second_match_failed_withdrawal_refunds_only_challenger,
    test_cog_instances_share_guild_lock,
    test_two_instances_serialize_settlement,
    test_unload_leaves_inflight_match_for_recovery,
    test_close_cancelled_match_settles_nothing,
    test_modal_submit_without_message_uses_captured_panel,
    test_daily_claim_once_per_beijing_day,
    test_daily_claim_stale_panel_and_cap,
    test_daily_claim_deposit_failure_keeps_the_day,
    test_daily_claim_uses_currency_name,
    test_daily_claim_takes_one_allowance_under_contention,
    test_daily_claim_survives_match_settlement,
    test_daily_claim_global_bank_pays_a_user_once,
    test_accept_refused_after_season_end,
    test_refund_intent_pays_once_after_crash,
    test_refund_moved_balance_pays_nothing_and_logs,
    test_prize_intent_pays_once_after_crash,
    test_prize_moved_balance_pays_nothing_and_logs,
    test_season_payout_intent_pays_once_after_crash,
    test_payout_blocked_by_cap_returns_to_pool,
    test_already_paid_payout_still_dms_its_code,
    test_accept_unload_abort_refunds_the_stakes,
    test_old_season_rating_starts_from_zero,
    test_modal_rejects_superscript_digit,
    test_delivered_code_is_single_use,
    test_public_result_hides_throws,
    test_two_matches_run_and_settle_independently,
    test_one_challenge_and_one_match_per_player,
    test_accept_select_lists_other_challenges,
    test_public_match_message_updates_per_round,
    test_public_message_failure_does_not_affect_stakes,
    test_close_two_matches_refunds_each_once,
    test_reload_mid_two_matches_recovers_both,
    test_panel_description_counts,
    test_settlement_is_idempotent_per_match_token,
    test_failed_payout_recovery_rewrites_public_message,
    test_verdict_crash_recovery_rewrites_public_message,
    test_load_clears_pending_and_refreshes_panel,
    test_refused_close_refreshes_panel,
    test_unload_during_defer_posts_no_match_message,
    test_unload_before_throw_prompts_stops_match,
    test_reload_during_locked_accept_leaves_no_stale_challenge,
    test_challenge_after_unload_adds_nothing,
    test_expiry_of_removed_challenge_drops_its_interaction,
    test_out_of_range_accept_drops_its_interaction,
    test_accepter_own_challenge_is_forgotten_when_match_starts,
    test_select_after_unload_changes_nothing,
    test_failed_message_id_write_still_edits_final_text,
    test_max_balance_refusal_keeps_both_challenges,
    test_second_settle_call_moves_no_fee,
    test_accept_select_presser_via_scheduled_task,
    test_accept_select_non_presser_refused,
    test_accept_select_via_view_store,
    test_accept_view_opened_before_match_refuses_busy_player,
    test_reload_during_record_write_leaves_no_orphan,
    test_load_recovery_sees_record_written_after_snapshot,
    test_unpaid_verdict_keeps_failure_note,
    test_post_after_reload_gets_restart_text,
    test_post_after_close_gets_cancel_text,
    test_failed_accept_list_send_drops_view_and_handles,
    test_close_stops_live_throw_views,
    test_unload_between_deciding_throws_still_pays,
    test_recovery_before_settlement_refunds_and_pays_nothing,
    test_close_during_post_with_failed_refund_keeps_record,
    test_unload_after_timeout_win_still_pays,
    test_recovery_before_timeout_settlement_refunds_and_pays_nothing,
    test_early_deadline_timer_still_pays_timeout_win,
    test_late_post_exit_stops_unsent_views,
    test_crash_after_first_withdrawal_refunds_once,
    test_crash_after_second_withdrawal_refunds_both_once,
    test_close_after_first_withdrawal_refunds_once,
    test_close_after_second_withdrawal_refunds_both_once,
    test_failed_intent_write_after_withdrawal_refunds_and_replies,
    test_intent_without_withdrawal_refunds_nothing,
    test_failed_withdrawal_and_reset_refunds_nothing,
    test_moved_balance_refund_still_works,
    test_crash_before_withdrawal_intent_only,
    test_mint_replay_refused,
    test_failed_outcome_write_refunds_and_replies,
    test_reconcile_save_failure_still_replies_and_refunds_once,
    test_record_removal_failure_still_replies_and_refunds_once,
    test_reload_in_first_outcome_window,
    test_reload_in_second_outcome_window,
    test_confirmed_stakes_refund_whatever_the_balance,
    test_bridge_refund_only_selected_seat,
    test_floored_loser_stays_at_zero,
    test_new_member_starts_at_zero,
    test_tier_boundaries,
    test_standings_tiebreak_by_losses,
    test_panel_lists_open_challenges,
    test_panel_field_disappears_when_last_taken,
    test_relief_only_below_minimum_once_per_day,
    test_relief_two_presses_at_once_pay_once,
    test_panel_story_register_amount_and_currency,
    test_wait_default_expires_after_one_unit,
    test_wait_three_units_survives_two_and_expires_after_third,
    test_modal_rejects_bad_waits,
    test_panel_line_carries_the_wait_end_time,
    test_long_wait_can_be_accepted_and_view_timeout_is_unchanged,
    test_season_settlement_clears_waiting_challenges,
    test_season_code_queue_hands_out_and_keeps_rest,
    test_code_removed_by_value_not_head,
    test_season_dm_recovery_sends_the_same_code_once,
    test_loser_below_delta_loses_only_its_rating,
    test_panel_pending_list_built_from_real_challenges,
    test_command_registration_and_options,
    test_group_alone_prefix_hint,
    test_slash_leaderboard_and_claim,
    test_slash_challenge_accept_and_cancel,
    test_slash_record_command,
    test_admin_commands_slash_and_prefix,
    test_prefix_member_commands_only_hint,
    test_balance_command_shows_own_currency,
    test_admin_gate_and_pipeline,
    test_stale_stake_modal_after_reopen,
    test_closed_ladder_refuses_member_commands,
    test_stale_duel_hub_refused,
    test_duel_hub_rejects_other_members,
    test_relief_deposit_after_credit_keeps_the_day,
    test_relief_deposit_before_credit_keeps_the_day,
    test_relief_transfer_after_failed_save_keeps_the_day,
    test_relief_unconfirmed_result_keeps_the_day,
    test_code_crash_after_deposit_before_dm,
    test_code_crash_after_dm_before_bookkeeping,
    test_settlement_while_delivering_is_refused,
    test_settlement_started_while_locked_sends_no_second_dm,
    test_code_failed_bookkeeping_write_continues,
    test_paid_entry_is_not_deposited_again,
    test_slash_close_answers_and_refunds,
    test_slash_close_refusal_answers_once,
    test_slash_commands_defer_once,
    test_hub_actions_defer_once,
    test_slash_open_defers_public_and_posts_panel,
    test_slash_challenge_modal_and_accept_defer_behavior,
    test_prefix_commands_never_defer,
    test_command_pipeline,
    test_accept_command_view_store_start,
    test_coded_entry_waits_for_confirmation,
    test_coded_entry_cap_returns_to_pool,
    test_revenge_popups_and_accept_starts_new_match,
    test_revenge_decline_notifies_loser,
    test_revenge_timeout_notifies_loser,
    test_revenge_cancel_notifies_winner,
    test_revenge_cancel_reaches_winner_without_dialog,
    test_revenge_double_press_sends_one_offer,
    test_revenge_expire_backs_off_after_accept_claims,
    test_revenge_decline_reaches_loser_without_popup,
    test_revenge_decline_stale_popup_single_notice,
    test_result_view_timeout_greys,
    test_revenge_button_needs_loser_balance,
    test_revenge_offer_freezes_normal_play_until_resolved,
    test_match_and_pending_caps_refuse,
    test_revenge_accept_refuses_at_match_cap,
    test_ttl_deletes_cards_and_ephemerals_but_not_panel,
    test_ttl_zero_keeps_everything,
    test_ttl_command_sets_and_reports,
    test_public_invite_lifecycle_accept_and_cancel,
    test_public_invite_lifecycle_expire_reopen_close_season_reload,
    test_invite_accept_money_refund_and_concurrency,
    test_accept_invite_edit_failure_does_not_strand_match,
    test_round_repost_after_50_messages_and_failure_paths,
    test_post_result_failure_falls_back_to_match_card,
    test_season_settlement_delivers_codes_when_end_invites_fails,
    test_next_challenge_button_refused_when_closed_or_reloaded,
    test_on_stake_modal_edits_original_response_no_thinking_ghost,
    test_stale_dialog_cannot_touch_new_offer,
    test_retired_revenge_dialog_is_greyed_out,
    test_revenge_click_refusals,
    test_revenge_busy_guild_scope_and_normal_paths,
    test_popup_send_failure_degrades,
    test_refund_match_sends_no_popups,
    test_close_clears_offers_and_dialog,
    test_double_accept_is_refused,
    test_zombie_offer_cleared_when_storage_fails,
    test_ttl_floor_and_clamp,
    test_result_popup_survives_both_revenge_windows,
    test_invite_survives_pending_then_ttl,
    test_popup_buttons_grey_after_reload,
)


async def setup():
    global bot, cog, guild, channel, panel_message, default_max_balance

    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    data_dir = Path(tempfile.mkdtemp(prefix="rpsarena-test-", dir=str(TMP_ROOT)))
    load_temp_storage(data_dir)
    driver_cls = _drivers.get_driver_class()
    await driver_cls.initialize(**data_manager.storage_details())
    bot = make_red()
    await bank._init()

    spec = importlib.util.find_spec("rpsarena")
    assert spec is not None
    await bot.load_extension(spec)
    cog = bot.get_cog("RPSArena")
    assert cog is not None

    guild = FakeGuild(GUILD_ID)
    for member_id, name in ((ALICE, "alice"), (BOB, "bob"), (CAROL, "carol"), (DAVE, "dave")):
        members[member_id] = guild.add_member(FakeMember(member_id, guild, name))
    channel = guild.add_channel(FakeChannel(CHANNEL_ID, guild))
    panel_message = FakeMessage(MESSAGE_ID)
    channel.messages[MESSAGE_ID] = panel_message
    default_max_balance = await bank.get_max_balance(guild)


async def main():
    await setup()
    failures = []
    for test in TESTS:
        try:
            await test()
        except Exception:
            failures.append(test.__name__)
            print(f"FAIL {test.__name__}")
            traceback.print_exc()
        else:
            print(f"PASS {test.__name__}")
    print(f"\n{len(TESTS) - len(failures)} passed, {len(failures)} failed")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
