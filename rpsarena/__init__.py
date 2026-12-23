# Secret-choice interaction flow adapted from YamiCogs/rps
# (https://github.com/yamikaitou/YamiCogs), MIT License, Copyright (c) YamiKaitou.
from __future__ import annotations

import asyncio
import logging
import secrets
import time
import types
from typing import Dict, List, Optional, Tuple

import discord
from discord import app_commands
from redbot.core import Config, bank, checks, commands, errors
from redbot.core.bot import Red

log = logging.getLogger("red.rpsarena")

ACCEPT_TIMEOUT = 60
WAIT_UNIT = 60
THROW_TIMEOUT = 20.0
MAX_TIES = 3
STAKE_MIN = 5
STAKE_MAX = 20
DAILY_CREDITS = 200
START_RATING = 0
K_FACTOR = 32
MAX_CONCURRENT_MATCHES = 10
PENDING_CAP = 25
REVENGE_TIMEOUT = 60.0
# Transient revenge notices (the rejection prompt to the loser and the
# cancellation notice to the winner) self-delete after this many seconds —
# deliberately shorter than the guild-wide TTL floor.
REVENGE_NOTICE_TTL = 15
# Floor lifetime for the post-match result popup: the loser can still start a
# revenge in the last moment of the popup's own REVENGE_TIMEOUT window, and
# that offer lives another one (the cancel button is re-armed into the popup
# at flip time). A shorter TTL would sweep the 取消复仇 button while the
# request is still pending. Only raises shorter settings; 0 (不清除) and any
# longer guild policy keep their meaning.
REVENGE_POPUP_TTL = int(REVENGE_TIMEOUT) * 2 + 1
# The winner's revenge confirm dialog is swept by the plain guild TTL, whose
# read floor is MIN_TTL: keep MIN_TTL >= REVENGE_TIMEOUT, or a short clearing
# policy could delete the accept button while the offer it answers is still
# pending. (The result popup above derives its own floor and does not depend
# on this coupling.)
MIN_TTL = 60
DEFAULT_TTL = 60
MAX_TTL = 600
PRIZES = [25, 18, 14, 11, 9, 8, 6, 4, 3, 2]
CODE_MESSAGE = (
    "恭喜你成为今日黑暗决斗的王者！这是网关邀请码：{code}\n"
    "注册网址 https://gateway.apercus.ai"
)
STORY_MESSAGE = (
    "你来到桃桃市，身上只有 {amount} {currency}。\n"
    "巷子深处有家地下赌场。\n"
    "你决定进去一展身手。今天的黑暗决斗王者，会是你吗？"
)
DAY = 86400
BEIJING_OFFSET = 8 * 3600

BEATS = {"石头": "剪刀", "剪刀": "布", "布": "石头"}

BRIDGE_TICKET = 20
BRIDGE_WAIT_MIN = 1
BRIDGE_WAIT_MAX = 5
BRIDGE_WAIT_DEFAULT = 2
BRIDGE_ROUND_TIMEOUT = 30.0
BRIDGE_MIN_PLAYERS = 3
BRIDGE_MAX_PLAYERS = 8
BRIDGE_ROUNDS = {3: 3, 4: 3, 5: 4, 6: 4, 7: 5, 8: 5}
BRIDGE_VALUES = {
    4: (1, 2, 3, 4),
    5: (1, 2, 3, 4, 5),
    6: (1, 2, 3, 4, 5, 4),
    7: (1, 2, 3, 4, 5, 4, 3),
    8: (1, 2, 3, 4, 5, 4, 3, 2),
}
BRIDGE_SPLITS = {
    3: (60, 40),
    4: (70, 30),
    5: (55, 30, 15),
    6: (55, 30, 15),
    7: (55, 30, 15),
    8: (55, 30, 15),
}

WITCH_PLAYERS = 2
WITCH_PEACHES = 9
WITCH_STAKE = 50
WITCH_FEE_PERCENT = 10
WITCH_STREAK_MIN = 3
WITCH_STREAK_UNIT = 10
WITCH_WAIT = 300
WITCH_POISON_TIMEOUT = 60.0
WITCH_TURN_TIMEOUT = 60.0
WITCH_HINT_TTL = 8
WITCH_CONFIRM_TTL = 30


def _decide(a: str, b: str) -> str:
    if a == b:
        return "tie"
    return "a" if BEATS[a] == b else "b"


def _tier(rating: int) -> str:
    thresholds = ((250, "大师"), (200, "钻石"), (150, "铂金"), (100, "黄金"), (50, "白银"))
    for threshold, name in thresholds:
        if rating >= threshold:
            return name
    return "青铜"


def _elo_pair(winner_rating: int, loser_rating: int) -> Tuple[int, int]:
    """Return (winner, loser) ratings after one 1v1 Elo result."""
    expected = 1 / (1 + 10 ** ((loser_rating - winner_rating) / 400))
    delta = max(1, round(K_FACTOR * (1 - expected)))
    return winner_rating + delta, max(0, loser_rating - delta)


def _beijing_day(ts: float) -> int:
    return (int(ts) + BEIJING_OFFSET) // DAY


def _code_queue(value) -> List[str]:
    """A stored string is the old one-code shape; a stored list is the queue."""
    if isinstance(value, str):
        return [value] if value else []
    return list(value or [])


def _next_boundary(now: Optional[float] = None) -> int:
    """Unix timestamp of the next 00:00 Beijing time (UTC+8, no daylight saving)."""
    now = time.time() if now is None else now
    return (_beijing_day(now) + 1) * DAY - BEIJING_OFFSET


def _games_played(data: dict, season: int) -> int:
    """A neutral game count, or wins+losses for an old record of this season."""
    if int(data.get("season") or 0) != season:
        return 0
    return int(data.get("games") or 0) or (
        int(data.get("wins") or 0) + int(data.get("losses") or 0)
    )


def _live_season(season: int, season_end: int, now: Optional[float] = None) -> int:
    """The season a result landing now belongs to. The stored number only moves
    when the settlement lands, so between the boundary and that landing a
    result already belongs to the next season."""
    if season_end and season_end <= (time.time() if now is None else now):
        return season + 1
    return season


def _standings(members: dict, season: int, stat_day: int = 0):
    # stat_day filters the display: a record last written on an earlier day counts
    # for zero until a match is written again. Prize payouts leave it at 0 so a
    # settlement that lands late still ranks the season it is closing out.
    rows = [
        (
            int(member_id),
            int(data.get("rating") or 0),
            int(data.get("wins") or 0),
            int(data.get("losses") or 0),
            _games_played(data, season),
        )
        for member_id, data in members.items()
        if _games_played(data, season) > 0
        and (not stat_day or int(data.get("stat_day") or 0) == stat_day)
    ]
    rows.sort(key=lambda row: (-row[1], row[4], -row[2], row[3], row[0]))
    return rows


def _rank_line(
    position: int, member_id: int, rating: int, wins: int, losses: int, games: int
) -> str:
    return (
        f"{position}. <@{member_id}> — {rating} 分 {_tier(rating)}"
        f"（{games} 局 {wins} 胜 {losses} 负）"
    )


def _bank_member(guild: discord.Guild, user_id: int):
    # ponytail: bank reads only id, guild and display_name, so this stand-in can refund
    # players who left or are missing from the member cache. A cached Member is preferred.
    return guild.get_member(user_id) or types.SimpleNamespace(
        id=user_id, guild=guild, display_name=str(user_id)
    )


def _player_busy(data: dict, player_id: int) -> bool:
    if any(
        player_id in (int(record.get("p1") or 0), int(record.get("p2") or 0))
        for record in (data.get("matches") or {}).values()
    ):
        return True
    if any(
        player_id in (int(other or 0) for other in (table.get("players") or []))
        for table in (data.get("bridge_tables") or {}).values()
    ):
        return True
    # A finished witch table stays stored until settlement and the result card
    # are done. Keep both guests blocked until then so a retried ladder write
    # cannot overwrite a later RPS or bridge result.
    witch_table = data.get("witch_table") or {}
    return (
        str(witch_table.get("state") or "") == "finished"
        and any(
            int(other or 0) == player_id
            for other in (witch_table.get("players") or [])
        )
    )


def _bridge_busy(data: dict, player_id: int) -> bool:
    """A bridge seat is mutually exclusive with an RPS match, an RPS pending
    challenge and another bridge seat."""
    if _player_busy(data, player_id):
        return True
    return any(
        int(record.get("challenger_id") or 0) == player_id
        for record in (data.get("pending") or {}).values()
    )


def _bridge_seats_paid(record: dict) -> bool:
    """Every seated player must have a proven charge and no in-flight intent.
    A seat without that proof can never join the pot or receive a payout."""
    players = record.get("players") or []
    charged = record.get("charged") or []
    taking = record.get("taking") or []
    refunding = record.get("refunding") or []
    for index in range(len(players)):
        if index >= len(charged) or not bool(charged[index]):
            return False
        if index < len(taking) and bool(taking[index]):
            return False
        if index < len(refunding) and bool(refunding[index]):
            return False
    return True


class ThrowRound:
    def __init__(self, players: Tuple[int, int]) -> None:
        self.choices: Dict[int, str] = {}
        self.events = {pid: asyncio.Event() for pid in players}

    def pick(self, player_id: int, choice: str) -> bool:
        if player_id in self.choices:
            return False
        self.choices[player_id] = choice
        self.events[player_id].set()
        return True


class StakeModal(discord.ui.Modal, title="发起挑战"):
    stake = discord.ui.TextInput(
        label="押注金额",
        placeholder=f"{STAKE_MIN} - {STAKE_MAX}",
        max_length=len(str(STAKE_MAX)),
    )
    wait_minutes = discord.ui.TextInput(
        label="等待时间（分钟）",
        placeholder="1 - 5，留空为 1",
        max_length=1,
        required=False,
    )

    def __init__(self, cog: "RPSArena", guild: discord.Guild, panel_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild
        self.panel_id = panel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # A modal-submit interaction has no message, so the panel id is captured on press.
        await self.cog._on_stake(
            interaction, self.stake.value, self.wait_minutes.value, self.panel_id
        )


class BridgeOpenModal(discord.ui.Modal, title="断桥开桌"):
    wait_minutes = discord.ui.TextInput(
        label="等待分钟数",
        placeholder=f"{BRIDGE_WAIT_MIN} - {BRIDGE_WAIT_MAX}，留空为 {BRIDGE_WAIT_DEFAULT}",
        max_length=1,
        required=False,
    )

    def __init__(
        self, cog: "RPSArena", guild: discord.Guild, panel_id: int
    ) -> None:
        super().__init__()
        self.cog = cog
        self.guild = guild
        self.panel_id = int(panel_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog._on_bridge_wait(
            interaction, self.wait_minutes.value, self.panel_id
        )


class ThrowView(discord.ui.View):
    def __init__(
        self, cog: "RPSArena", round_: ThrowRound, player_id: int, token: str
    ) -> None:
        super().__init__(timeout=THROW_TIMEOUT)
        self.cog = cog
        self.round = round_
        self.player_id = player_id
        self.token = token

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.player_id

    async def _pick(self, interaction: discord.Interaction, choice: str) -> None:
        if not self.round.pick(self.player_id, choice):
            await interaction.response.send_message("你已经出过拳了。", ephemeral=True)
            return
        # Keep nothing clickable on the picked prompt: re-rendering a fully
        # disabled row is exactly what narrow-phone clients mis-measure into
        # "…" truncation. The prompt ends as a single line of text.
        self.stop()
        await interaction.response.edit_message(content=f"你选择了：{choice}", view=None)

    @discord.ui.button(label="石头", style=discord.ButtonStyle.blurple, custom_id="rpsarena_rock")
    async def rock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._pick(interaction, "石头")

    @discord.ui.button(label="剪刀", style=discord.ButtonStyle.blurple, custom_id="rpsarena_scissors")
    async def scissors(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._pick(interaction, "剪刀")

    @discord.ui.button(label="布", style=discord.ButtonStyle.blurple, custom_id="rpsarena_paper")
    async def paper(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._pick(interaction, "布")


class AcceptSelect(discord.ui.Select):
    def __init__(self, cog: "RPSArena", options: List[discord.SelectOption]) -> None:
        super().__init__(placeholder="选择要应战的挑战", options=options)
        self.cog = cog

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog._accept(interaction, self.values[0])


class AcceptView(discord.ui.View):
    def __init__(self, cog: "RPSArena", presser_id: int, options) -> None:
        super().__init__(timeout=ACCEPT_TIMEOUT)
        self.presser_id = presser_id
        self.add_item(AcceptSelect(cog, options))

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.presser_id


class ResultView(discord.ui.View):
    """The post-match popup. The loser's 复仇 button is live and flips into
    取消复仇 while the offer pends; everyone else's is grey."""

    def __init__(
        self,
        cog: "RPSArena",
        key: Tuple[int, int],
        loser_id: int,
        winner_id: int,
        stake: int,
        viewer_id: int,
        can_revenge: bool,
        winner_side: discord.Interaction,
    ) -> None:
        super().__init__(timeout=REVENGE_TIMEOUT)
        self.cog = cog
        self.key = key
        self.loser_id = loser_id
        self.winner_id = winner_id
        self.stake = stake
        self.winner_side = winner_side
        # Set once a 复仇 press actually sent an offer; a second press on the
        # then-flipped button takes that offer back.
        self.offer_id = None
        self.message = None
        self.embed = None
        self.revenge.disabled = viewer_id != loser_id or not can_revenge
        if self.revenge.disabled:
            self.revenge.style = discord.ButtonStyle.gray

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.loser_id

    @discord.ui.button(label="复仇", style=discord.ButtonStyle.success, custom_id="rpsarena_revenge")
    async def revenge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.offer_id is not None:
            # Second press: take the outstanding request back.
            button.disabled = True
            await interaction.response.edit_message(view=self)
            try:
                await self.cog._revenge_cancelled(interaction, self)
            finally:
                # This popup has served its purpose; drop it from the safety net.
                self.cog._discard_view(self)
            return
        # First press: send the offer, then this very button turns into 取消复仇.
        button.disabled = True
        button.style = discord.ButtonStyle.gray
        await interaction.response.edit_message(view=self)
        try:
            self.offer_id = await self.cog._revenge_clicked(interaction, self)
        finally:
            if self.offer_id is None:
                # Nothing went out (or it failed mid-delivery); the popup is done.
                self.cog._discard_view(self)
        if self.offer_id is not None:
            button.disabled = False
            button.label = "取消复仇"
            button.style = discord.ButtonStyle.danger
            # Re-attach the view: the pending note below stripped it from the
            # message a moment ago. A successful re-attach also re-arms the view
            # timeout from flip time; if the edit fails the popup may grey out
            # via on_timeout while the offer is still live — harmless, since the
            # offer itself still expires on schedule.
            try:
                await self.message.edit(view=self)
            except Exception:
                log.debug("rpsarena: could not re-attach the cancel button")

    async def on_timeout(self) -> None:
        self.cog._discard_view(self)
        await self.cog._grey_dialog(self)


class RevengeResponseView(discord.ui.View):
    """The winner's accept/decline dialog. It carries the offer id it was born for:
    a stale dialog must never act on a newer offer that reused the key."""

    def __init__(
        self,
        cog: "RPSArena",
        key: Tuple[int, int],
        offer_id: str,
        winner_id: int,
    ) -> None:
        super().__init__(timeout=REVENGE_TIMEOUT)
        self.cog = cog
        self.key = key
        self.offer_id = offer_id
        self.winner_id = winner_id
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.winner_id

    async def _respond(self, interaction: discord.Interaction, accept: bool) -> None:
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()
        try:
            await self.cog._revenge_responded(interaction, self.key, self.offer_id, accept)
        finally:
            self.cog._discard_view(self)

    @discord.ui.button(label="接受", style=discord.ButtonStyle.success, custom_id="rpsarena_revenge_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._respond(interaction, True)

    @discord.ui.button(label="拒绝", style=discord.ButtonStyle.danger, custom_id="rpsarena_revenge_decline")
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._respond(interaction, False)

    async def on_timeout(self) -> None:
        self.cog._discard_view(self)
        await self.cog._grey_dialog(self)
def _lobby_link(
    guild_id: int, data: dict, *, row: Optional[int] = None
) -> discord.ui.Button:
    return discord.ui.Button(
        label="返回大厅",
        url=f"https://discord.com/channels/{guild_id}/{data['channel_id']}/{data['message_id']}",
        row=row,
    )


class InvitationView(discord.ui.View):
    def __init__(self, cog: "RPSArena", guild_id: int, data: dict, token: str, wait: int):
        super().__init__(timeout=wait + 5)
        self.cog = cog
        self.token = token
        # The link drops to its own row: with the two action buttons above it,
        # the old single row no longer fits recent mobile button metrics.
        self.add_item(_lobby_link(guild_id, data, row=1))

    @discord.ui.button(label="接受", style=discord.ButtonStyle.green)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        await self.cog._accept(interaction, self.token)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.gray)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        reply = await self.cog._cancel_pending(interaction.guild, interaction.user.id, self.token)
        await self.cog._reply(interaction, reply)


class NextChallengeView(discord.ui.View):
    def __init__(self, cog: "RPSArena", link: Optional[discord.ui.Button] = None):
        # One persistent handler serves old results after the per-message view expires.
        super().__init__(timeout=180 if link else None)
        self.cog = cog
        if link:
            self.add_item(link)

    @discord.ui.button(label="发起挑战", style=discord.ButtonStyle.green, custom_id="rpsarena_again")
    async def challenge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_challenge(interaction, command=True)


class ArenaView(discord.ui.View):
    def __init__(self, cog: "RPSArena") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="选择游戏", style=discord.ButtonStyle.green, custom_id="rpsarena_menu")
    async def menu(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_menu(interaction)

    @discord.ui.button(label="排行榜", style=discord.ButtonStyle.gray, custom_id="rpsarena_leaderboard")
    async def leaderboard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_leaderboard(interaction)

    @discord.ui.button(label="每日领取", style=discord.ButtonStyle.green, custom_id="rpsarena_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_claim(interaction)


class GameMenuView(discord.ui.View):
    """The ephemeral game menu under 选择游戏. It binds the panel it was opened
    from, so a menu left open after the panel moved cannot start anything."""

    def __init__(self, cog: "RPSArena", panel_id: int) -> None:
        super().__init__(timeout=ACCEPT_TIMEOUT)
        self.cog = cog
        self.panel_id = int(panel_id)

    @discord.ui.select(
        placeholder="选择要进行的操作",
        options=[
            discord.SelectOption(label="猜拳挑战", value="rps_challenge"),
            discord.SelectOption(label="猜拳应战", value="rps_accept"),
            discord.SelectOption(label="断桥开桌", value="bridge_open"),
            discord.SelectOption(label="断桥加入", value="bridge_join"),
            discord.SelectOption(label="断桥离桌", value="bridge_leave"),
            discord.SelectOption(label="断桥开始", value="bridge_start"),
            discord.SelectOption(label="断桥取消", value="bridge_cancel"),
            discord.SelectOption(label="二桃设宴", value="witch_open"),
            discord.SelectOption(label="二桃赴宴", value="witch_join"),
            discord.SelectOption(label="二桃撤宴", value="witch_cancel"),
        ],
    )
    async def choose(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        guild = interaction.guild
        if guild is None:
            await self.cog._reply(interaction, "只能在服务器中使用。")
            return
        async with self.cog._lock(guild):
            data = await self.cog.config.guild(guild).all()
            if int(data.get("message_id") or 0) != self.panel_id:
                await self.cog._reply(
                    interaction,
                    "天梯尚未开启。"
                    if not int(data.get("message_id") or 0)
                    else "这个面板已失效，请到最新的天梯面板操作。",
                )
                return
        value = select.values[0]
        if value == "rps_challenge":
            await self.cog._on_challenge(interaction, command=True)
            return
        if value == "rps_accept":
            await self.cog._on_accept(interaction, command=True)
            return
        await interaction.response.defer(ephemeral=True)
        if value == "bridge_open":
            await self.cog._bridge_open(interaction, command=True)
        elif value == "bridge_join":
            await self.cog._bridge_join(interaction)
        elif value == "bridge_leave":
            await self.cog._bridge_leave(interaction)
        elif value == "bridge_start":
            await self.cog._bridge_start(interaction)
        elif value == "bridge_cancel":
            await self.cog._bridge_cancel(interaction)
        elif value == "witch_open":
            await self.cog._witch_open(
                interaction, command=True, panel_id=self.panel_id
            )
        elif value == "witch_join":
            await self.cog._witch_join(interaction, panel_id=self.panel_id)
        elif value == "witch_cancel":
            await self.cog._witch_cancel(interaction, panel_id=self.panel_id)


def _hub_embed(description: str, title: str = "桃桃市 · 黑暗决斗") -> discord.Embed:
    return discord.Embed(title=title, description=description, color=discord.Color.gold())


class HubView(discord.ui.View):
    """One ephemeral card that swaps pages in place; only the opener can press it."""

    def __init__(self, cog: "RPSArena", user_id: int, panel_id: int) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = int(user_id)
        self.panel_id = int(panel_id)

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.user_id


class HubHomeView(HubView):
    @discord.ui.button(label="个人", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_profile")
    async def profile(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "profile")

    @discord.ui.button(label="排行榜", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_rank")
    async def leaderboard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "leaderboard")

    @discord.ui.button(label="游戏", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_games")
    async def games(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "games")


class HubProfileView(HubView):
    @discord.ui.button(label="每日", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_claim(interaction, self)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_cancel(interaction, self)

    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_profile")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "home")


class HubLeaderboardView(HubView):
    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_rank")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "home")


class HubGamesView(HubView):
    @discord.ui.button(label="猜拳", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_rps")
    async def rps(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "rps")

    @discord.ui.button(label="断桥", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_bridge")
    async def bridge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "bridge")

    @discord.ui.button(label="二桃", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_witch")
    async def witch(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "witch")

    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_games")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "home")


class HubRpsView(HubView):
    @discord.ui.button(label="发起挑战", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_challenge")
    async def challenge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_rps_action(interaction, self, "challenge")

    @discord.ui.button(label="应战", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_rps_action(interaction, self, "accept")

    @discord.ui.button(label="取消挑战", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_cancel_rps")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_rps_action(interaction, self, "cancel")

    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_rps")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "games")


class HubBridgeView(HubView):
    @discord.ui.button(label="开桌", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_bridge_open", row=0)
    async def open_table(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_bridge_action(interaction, self, "open")

    @discord.ui.button(label="加入", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_bridge_join", row=0)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_bridge_action(interaction, self, "join")

    @discord.ui.button(label="离桌", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_bridge_leave", row=0)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_bridge_action(interaction, self, "leave")

    @discord.ui.button(label="开始", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_bridge_start", row=1)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_bridge_action(interaction, self, "start")

    @discord.ui.button(label="取消", style=discord.ButtonStyle.danger, custom_id="rpsarena_hub_bridge_cancel", row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_bridge_action(interaction, self, "cancel")

    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_bridge", row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "games")


class HubWitchView(HubView):
    @discord.ui.button(label="设宴", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_witch_open")
    async def open_table(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_witch_action(interaction, self, "open")

    @discord.ui.button(label="赴宴", style=discord.ButtonStyle.green, custom_id="rpsarena_hub_witch_join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_witch_action(interaction, self, "join")

    @discord.ui.button(label="撤宴", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_witch_cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_witch_action(interaction, self, "cancel")

    @discord.ui.button(label="二桃榜", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_witch_rank")
    async def leaderboard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "witch_leaderboard")

    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_witch")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "games")


class HubWitchLeaderboardView(HubView):
    @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_witch_rank")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._hub_page(interaction, self, "witch")


class RPSArena(commands.Cog):
    """猜拳天梯：石头剪刀布排位赛。"""

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(
            self, identifier=0x525053, force_registration=True
        )
        self.config.register_guild(
            channel_id=0,
            message_id=0,
            pending={},
            matches={},
            pool=0,
            season=0,
            season_end=0,
            payouts=[],
            codes={},
            bridge_tables={},
            witch_table={},
            message_ttl=DEFAULT_TTL,
            season_final={},
        )
        self.config.register_member(
            rating=START_RATING,
            wins=0,
            losses=0,
            season=0,
            claim_day=0,
            games=0,
            witch_wins=0,
            witch_losses=0,
            witch_win_streak=0,
            witch_loss_streak=0,
            witch_best_win_streak=0,
            stat_day=0,
        )
        # A global bank shares one balance per user, so the allowance is per user too.
        self.config.register_user(claim_day=0)
        # Red re-executes the module on reload, so the locks live on the bot object.
        self._locks = bot.__dict__.setdefault("_rpsarena_locks", {})
        self._views: Dict[int, ArenaView] = {}
        self._again = NextChallengeView(self)
        self._rematch = bridge.BridgeRematchView(self, timeout=None)
        self._witch_again = witch.WitchAgainView(self, timeout=None)
        self._challenges: Dict[Tuple[int, str], discord.Interaction] = {}
        self._expiry: Dict[Tuple[int, str], asyncio.Task] = {}
        self._recovery_task: Optional[asyncio.Task] = None
        self._season_task: Optional[asyncio.Task] = None
        self._round_views = set()
        self._accept_views = set()
        self._temp_views = set()
        # The live message of each match, so an edit never depends on the stored id.
        self._match_messages: Dict[str, discord.Message] = {}
        # Bridge tables live in memory while a table exists: the expiry/play task,
        # each seated player's interaction handle, the current secret round and the
        # live table card. Nothing here is ever persisted except the card id.
        self._bridge_tasks: Dict[str, asyncio.Task] = {}
        self._bridge_interactions: Dict[str, Dict[int, discord.Interaction]] = {}
        self._bridge_rounds: Dict[str, ThrowRound] = {}
        self._bridge_messages: Dict[str, discord.Message] = {}
        self._bridge_card_views: Dict[str, discord.ui.View] = {}
        # A witch table keeps its poisons, eaten peaches and timers in memory only.
        # The stored record carries just enough to cancel the old card after a reload.
        self._witch_tables: Dict[str, dict] = {}
        self._witch_messages: Dict[str, discord.Message] = {}
        self._witch_views: Dict[str, discord.ui.View] = {}
        self._witch_interactions: Dict[str, Dict[int, discord.Interaction]] = {}
        # Decided results waiting for Discord to accept the public card edit.
        # The dict lives on the bot so a cog reload keeps the queued verdict.
        self._witch_pending_results: Dict[str, dict] = bot.__dict__.setdefault(
            "_rpsarena_witch_pending_results", {}
        )
        self._witch_retry_tasks: set = set()
        self._witch_retire_tasks: set = set()
        # Revenge offers live only in memory: no money has moved before acceptance, so a
        # restart simply drops them. Keyed by (guild_id, loser_id).
        self._revenges: Dict[Tuple[int, int], dict] = {}
        self._revenge_views = set()
        # Scheduled deletions for non-panel messages. Keyed by message id so an edit
        # re-arms the timer; followup deletions are fire-and-forget.
        self._ttl_tasks: Dict[int, asyncio.Task] = {}
        self._ttl_followups: set = set()
        # Ephemeral handles are keyed by message id (or object identity when a
        # test handle has no id) so a later TTL replaces the old cleanup timer.
        self._ttl_ephemeral_tasks: Dict[tuple, asyncio.Task] = {}
        self._delivering = False
        self._unloaded = False

    async def cog_load(self) -> None:
        self._unloaded = False
        if self._again.is_finished():
            self._again = NextChallengeView(self)
        self.bot.add_view(self._again)
        if self._rematch.is_finished():
            self._rematch = bridge.BridgeRematchView(self, timeout=None)
        self.bot.add_view(self._rematch)
        if self._witch_again.is_finished():
            self._witch_again = witch.WitchAgainView(self, timeout=None)
        self.bot.add_view(self._witch_again)
        if self._season_task is not None and not self._season_task.done():
            self._season_task.cancel()
        waiting = []
        for guild_id, data in (await self.config.all_guilds()).items():
            message_id = int(data.get("message_id") or 0)
            if message_id:
                view = self._views.get(guild_id)
                if view is None or view.is_finished():
                    view = self._views[guild_id] = ArenaView(self)
                self.bot.add_view(view, message_id=message_id)
                if not int(data.get("season_end") or 0):
                    # A panel from before seasons existed still needs an end date.
                    await self.config.guild_from_id(guild_id).season_end.set(_next_boundary())
            guild = self.bot.get_guild(guild_id)
            # Re-read under the guild lock: an accept in flight on the old instance may
            # still be writing its match record after the snapshot above was taken.
            async with self._locks.setdefault(guild_id, asyncio.Lock()):
                data = await self.config.guild_from_id(guild_id).all()
                stale = data.get("pending") or {}
                if stale:
                    await self.config.guild_from_id(guild_id).pending.set({})
                    self._forget_challenges(guild_id)
            if guild is None:
                if (
                    data.get("matches")
                    or stale
                    or data.get("bridge_tables")
                    or data.get("witch_table")
                    or int(data.get("message_id") or 0)
                ):
                    waiting.append((guild_id, data))
                continue
            if stale:
                await self._end_invites(guild, data, "重启后挑战已失效")
                await self._refresh(guild)
            if data.get("matches"):
                await self._recover_guild(guild)
            if data.get("bridge_tables"):
                await self._bridge_recover_guild(guild)
            if data.get("witch_table"):
                await self._witch_recover_guild(guild, data.get("witch_table") or {})
                if not self._unloaded:
                    try:
                        leftover = bool(await self.config.guild(guild).witch_table())
                    except Exception:
                        leftover = False
                    if leftover and not self._witch_for_guild(guild.id)[0]:
                        self._witch_schedule_orphan_retry(guild)
            # One refresh pass per load moves an existing panel to the current
            # button layout; the recovery above may already have edited it.
            await self._refresh(guild)
        for token, pending in list(self._witch_pending_results.items()):
            guild = self.bot.get_guild(int(pending.get("guild_id") or 0))
            if guild is not None:
                self._witch_schedule_pending_retry(guild, token)
        if waiting:
            # Cogs load before the gateway is connected, so guilds may not be cached yet.
            self._recovery_task = asyncio.create_task(self._recover_when_ready(waiting))
        self._season_task = asyncio.create_task(self._season_loop())

    async def _recover_when_ready(self, waiting) -> None:
        try:
            await self.bot.wait_until_ready()
            for guild_id, data in waiting:
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue
                if data.get("pending"):
                    await self._end_invites(guild, data, "重启后挑战已失效")
                    await self._refresh(guild)
                if data.get("matches"):
                    await self._recover_guild(guild)
                if data.get("bridge_tables"):
                    await self._bridge_recover_guild(guild)
                if data.get("witch_table"):
                    await self._witch_recover_guild(guild, data.get("witch_table") or {})
                    if not self._unloaded:
                        try:
                            leftover = bool(await self.config.guild(guild).witch_table())
                        except Exception:
                            leftover = False
                        if leftover and not self._witch_for_guild(guild.id)[0]:
                            self._witch_schedule_orphan_retry(guild)
                for token, pending in list(self._witch_pending_results.items()):
                    if int(pending.get("guild_id") or 0) == guild_id:
                        self._witch_schedule_pending_retry(guild, token)
                await self._refresh(guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpsarena: restart recovery failed")

    async def _season_loop(self) -> None:
        try:
            await self.bot.wait_until_ready()
        except asyncio.CancelledError:
            raise
        except RuntimeError:
            # No gateway connection (offline instances cannot settle seasons).
            log.debug("rpsarena: season timer has no gateway connection")
            return
        while True:
            try:
                await self._season_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("rpsarena: season timer failed")
            await asyncio.sleep(30)

    def cog_unload(self) -> None:
        self._unloaded = True
        self._again.stop()
        self._rematch.stop()
        self._witch_again.stop()
        for view in list(self._round_views):
            view.stop()
            for event in view.round.events.values():
                event.set()  # wake the still-running _play so it can return
        self._round_views.clear()
        for view in list(self._accept_views):
            view.stop()
        self._accept_views.clear()
        for view in list(self._temp_views):
            view.stop()
        self._temp_views.clear()
        for task in list(self._expiry.values()):
            task.cancel()
        self._expiry.clear()
        for task in list(self._bridge_tasks.values()):
            task.cancel()
        self._bridge_tasks.clear()
        for round_ in list(self._bridge_rounds.values()):
            for event in round_.events.values():
                event.set()
        self._bridge_rounds.clear()
        self._bridge_interactions.clear()
        self._bridge_messages.clear()
        for view in list(self._bridge_card_views.values()):
            view.stop()
        self._bridge_card_views.clear()
        for task in list(self._witch_retry_tasks):
            task.cancel()
        self._witch_retry_tasks.clear()
        for task in list(self._witch_retire_tasks):
            task.cancel()
        self._witch_retire_tasks.clear()
        for token, table in list(self._witch_tables.items()):
            for player_id, view in (table.get("picker_views") or {}).items():
                handle = (table.get("picker_handles") or {}).get(player_id)
                if handle is not None:
                    task = asyncio.create_task(
                        self._witch_retire_handle(
                            handle, view, "毒桃宴因重启取消。"
                        )
                    )
                    self._witch_retire_tasks.add(task)
                    task.add_done_callback(self._witch_retire_tasks.discard)
            self._witch_stop_locked(token, table)
        self._witch_tables.clear()
        self._witch_views.clear()
        self._witch_messages.clear()
        self._witch_interactions.clear()
        self._forget_revenges_all()
        for task in list(self._ttl_tasks.values()):
            task.cancel()
        self._ttl_tasks.clear()
        for task in list(self._ttl_ephemeral_tasks.values()):
            task.cancel()
        self._ttl_ephemeral_tasks.clear()
        if self._recovery_task is not None:
            self._recovery_task.cancel()
        if self._season_task is not None:
            self._season_task.cancel()
        for view in self._views.values():
            view.stop()  # also unregisters it, so the panel buttons stop working

    def _lock(self, guild: discord.Guild) -> asyncio.Lock:
        return self._locks.setdefault(guild.id, asyncio.Lock())

    def _witch_busy(self, guild_id: int, user_id: int) -> bool:
        """A live witch table keeps both guests out of the other games."""
        for table in self._witch_tables.values():
            if int(table.get("guild_id") or 0) != int(guild_id):
                continue
            if int(user_id) in [
                int(player_id or 0) for player_id in (table.get("players") or [])
            ]:
                return True
        return False

    def _stop_views(self, views) -> None:
        for view in views:
            view.stop()
            self._round_views.discard(view)

    async def _match_live(
        self, guild: discord.Guild, match: dict, *, loaded_only: bool = True
    ) -> bool:
        """A live match may act only while its record is still open. The caller does not
        hold the guild lock. loaded_only=False ignores the unload flag, so a decided match
        can still settle after a reload."""
        token = match.get("token")
        async with self._lock(guild):
            if loaded_only and self._unloaded:
                return False
            record = (await self.config.guild(guild).matches() or {}).get(token)
            return (
                record is not None
                and not record.get("winner")
                and not record.get("cancelled")
            )

    def _view(self, guild: discord.Guild) -> ArenaView:
        return self._views.setdefault(guild.id, ArenaView(self))

    def _track_view(self, view: discord.ui.View) -> discord.ui.View:
        if self._unloaded:
            view.stop()
            return view
        for stale in [candidate for candidate in self._temp_views if candidate.is_finished()]:
            self._temp_views.discard(stale)
        self._temp_views.add(view)
        return view

    def _throw_view(self, round_: ThrowRound, player_id: int, token: str) -> ThrowView:
        view = ThrowView(self, round_, player_id, token)
        self._round_views.add(view)
        return view

    def _forget_challenges(self, guild_id: int) -> None:
        for key in [key for key in self._challenges if key[0] == guild_id]:
            self._challenges.pop(key, None)

    def _cancel_expire(self, offer: dict) -> None:
        task = offer.get("expire_task")
        if task is not None:
            task.cancel()

    def _discard_view(self, view) -> None:
        """Retire a revenge view from the unload safety net. Called on every terminal
        path so the set never grows over the process lifetime."""
        if view is None:
            return
        view.stop()
        self._revenge_views.discard(view)

    async def _grey_dialog(self, view) -> None:
        """Disable every button of an answered or retired dialog and push the edit.
        A stopped view's buttons stay clickable on the message, and Discord answers
        those clicks with "This interaction failed"."""
        for child in view.children:
            child.disabled = True
        if view.message is not None:
            try:
                await view.message.edit(view=view)
            except Exception:
                pass

    async def _retire_dialog(self, view) -> None:
        """Grey a dialog before unregistering it. Retirement paths otherwise cancel
        the view's timeout, so on_timeout never runs and the buttons stay live."""
        if view is None:
            return
        if not view.is_finished():
            await self._grey_dialog(view)
        self._discard_view(view)

    async def _retire_offer(self, key: Tuple[int, int], offer: dict) -> None:
        if self._revenges.get(key) is offer:
            self._revenges.pop(key, None)
        self._cancel_expire(offer)
        # A retired offer kills its dialog: a stale button must never answer a
        # newer offer that reused the key.
        await self._retire_dialog(offer.get("response_view"))
        # The loser's 取消复仇 button dies with the offer as well — greyed like
        # the dialog above, so 赛季结算/关闭天梯 leaves no live button behind.
        await self._retire_dialog(offer.get("result_view"))

    async def _forget_revenges(self, guild_id: int) -> None:
        for key in [key for key in self._revenges if key[0] == guild_id]:
            offer = self._revenges.get(key)
            if offer is not None:
                await self._retire_offer(key, offer)

    def _forget_revenges_all(self) -> None:
        for offer in self._revenges.values():
            self._cancel_expire(offer)
        self._revenges.clear()
        for view in list(self._revenge_views):
            view.stop()
        self._revenge_views.clear()

    def _revenge_busy(self, guild_id: int, user_id: int) -> bool:
        """A pending revenge offer freezes both sides out of normal challenges.
        Only offers still awaiting a response count: the accepted offer is
        mid-start under the guild lock and must not refuse itself."""
        for key, offer in self._revenges.items():
            if key[0] != guild_id:
                continue
            if offer.get("status") != "offered":
                continue
            if user_id in (
                int(offer.get("loser_id") or 0),
                int(offer.get("winner_id") or 0),
            ):
                return True
        return False

    @staticmethod
    def _live_match_count(matches: dict) -> int:
        """Only undecided matches count against the cap. Records left behind by a
        failed payout or refund are settled by the recovery pass on the next reload;
        counting them would let ten stuck rows freeze the whole ladder forever."""
        return sum(
            1
            for record in matches.values()
            if not record.get("winner") and not record.get("cancelled")
        )

    async def _guild_ttl(self, guild: Optional[discord.Guild]) -> int:
        if guild is None:
            return 0
        try:
            ttl = int(await self.config.guild(guild).message_ttl() or 0)
        except Exception:
            return 0
        # A TTL below the gameplay windows would delete live throw prompts and
        # revenge dialogs; clamp instead of trusting the stored value. The ceiling
        # matters too: a hand-edited value must not arm hours-long deletion tasks.
        if 0 < ttl < MIN_TTL:
            return MIN_TTL
        if ttl > MAX_TTL:
            return MAX_TTL
        return ttl

    @staticmethod
    def _popup_ttl(guild_ttl: int) -> int:
        """Lifetime for the post-match result popups. Both revenge windows live
        inside it (see REVENGE_POPUP_TTL); the guild policy is respected where
        it can be: 0 still means never auto-delete, anything longer stands."""
        if guild_ttl <= 0:
            return 0
        return max(guild_ttl, REVENGE_POPUP_TTL)

    def _schedule_delete(self, message, guild: discord.Guild, state_key=None) -> None:
        """Arm the TTL timer for a public message. The panel is exempt: nothing
        schedules it. A state_key (match token) defers deletion while the match is live.
        Re-arming cancels the previous timer, so a one-shot arm never outlives the
        card's conversion into a state card."""
        if message is None or guild is None:
            return
        previous = self._ttl_tasks.pop(message.id, None)
        if previous is not None:
            previous.cancel()
        self._ttl_tasks[message.id] = asyncio.create_task(
            self._ttl_sweep(message, guild, state_key)
        )

    async def _ttl_sweep(self, message, guild: discord.Guild, state_key) -> None:
        try:
            ttl = await self._guild_ttl(guild)
            if ttl <= 0:
                return
            await asyncio.sleep(ttl)
            if state_key is not None:
                # A card is live while its RPS match or bridge table is still playing.
                if await self._match_live(guild, {"token": state_key}) or await self._bridge_live(
                    guild, state_key
                ):
                    # Still playing: drop this run and arm a fresh timer from now.
                    self._schedule_delete(message, guild, state_key)
                    return
            await message.delete()
        except Exception:
            log.debug(
                "rpsarena: could not delete message %s", getattr(message, "id", "?")
            )
        finally:
            # Only retire the registration if no newer timer replaced it.
            if self._ttl_tasks.get(message.id) is asyncio.current_task():
                self._ttl_tasks.pop(message.id, None)

    @staticmethod
    def _ttl_handle_key(handle) -> Optional[tuple]:
        if handle is None:
            return None
        message_id = getattr(handle, "id", 0)
        return ("ephemeral", int(message_id) if message_id else id(handle))

    async def _ttl_ephemeral(
        self,
        interaction: discord.Interaction,
        handle=None,
        *,
        ttl: Optional[int] = None,
    ) -> None:
        """Delete an ephemeral message after the TTL. Ephemeral cleanup rides the
        interaction webhook, so it stops working once the token expires; a miss is fine.
        An explicit ttl overrides the guild setting — transient notices use it to
        vanish faster than the guild-wide policy (which also clamps at MIN_TTL,
        far above their short lifetime). Re-arming the same handle replaces its
        previous timer instead of racing it."""
        key = self._ttl_handle_key(handle)
        if key is not None:
            previous = self._ttl_ephemeral_tasks.pop(key, None)
            if previous is not None and previous is not asyncio.current_task():
                previous.cancel()
        guild = getattr(interaction, "guild", None)
        if ttl is None:
            ttl = await self._guild_ttl(guild)
        if ttl <= 0:
            return
        task = asyncio.create_task(
            self._ttl_ephemeral_sweep(interaction, handle, ttl)
        )
        if key is not None:
            self._ttl_ephemeral_tasks[key] = task

            def forget(done, key=key, task=task) -> None:
                if self._ttl_ephemeral_tasks.get(key) is task:
                    self._ttl_ephemeral_tasks.pop(key, None)

            task.add_done_callback(forget)
        self._ttl_followups.add(task)
        task.add_done_callback(self._ttl_followups.discard)

    async def _ttl_ephemeral_sweep(self, interaction, handle, ttl: int) -> None:
        try:
            await asyncio.sleep(ttl)
            if handle is not None:
                await handle.delete()
            else:
                await interaction.delete_original_response()
        except Exception:
            log.debug("rpsarena: ephemeral cleanup skipped")

    async def _revenge_note(
        self, guild: discord.Guild, offer: dict, text: str, *, popup_only: bool = False
    ) -> None:
        """Append a status line to the loser's result popup, falling back to a followup.
        popup_only skips the fallback: the decline path sends its own single direct
        prompt (with REVENGE_NOTICE_TTL), so a failed popup edit cannot make the
        loser see the rejection twice."""
        embed = offer.get("loser_embed")
        handle = offer.get("loser_popup")
        if embed is not None:
            embed.description = (embed.description or "") + f"\n{text}"
        try:
            if handle is not None:
                await handle.edit(embed=embed, view=None)
                return
        except Exception:
            log.debug("rpsarena: could not edit the loser popup")
        if popup_only:
            return
        interaction = offer.get("loser_interaction")
        if interaction is not None:
            try:
                await interaction.followup.send(text, ephemeral=True)
            except Exception:
                log.debug("rpsarena: could not reach the revenge loser")

    async def _winner_note(self, offer: dict, text: str) -> None:
        """Tell the winner something about the offer: append it to their confirm
        dialog (buttons disabled) when that is still around, else a fresh followup.
        Either way the notice is transient and self-deletes after
        REVENGE_NOTICE_TTL seconds."""
        dialog = offer.get("response_view")
        handle = dialog.message if dialog is not None else None
        embed = offer.get("confirm_embed")
        interaction = offer.get("winner_interaction")
        if dialog is not None:
            for child in dialog.children:
                child.disabled = True
        if embed is not None:
            embed.description = (embed.description or "") + f"\n{text}"
        if handle is not None:
            try:
                await handle.edit(embed=embed, view=dialog)
            except Exception:
                log.debug("rpsarena: could not edit the revenge dialog")
            else:
                await self._ttl_ephemeral(interaction, handle, ttl=REVENGE_NOTICE_TTL)
                return
        if interaction is not None:
            try:
                notice = await interaction.followup.send(text, ephemeral=True)
            except Exception:
                log.debug("rpsarena: could not reach the revenge winner")
            else:
                await self._ttl_ephemeral(interaction, notice, ttl=REVENGE_NOTICE_TTL)

    def _panel_channel(self, guild: discord.Guild, data: dict):
        return guild.get_channel(int(data.get("channel_id") or 0))

    async def _reply(
        self,
        interaction: discord.Interaction,
        text: str,
        *,
        edit_original: bool = False,
        ttl: Optional[int] = None,
    ) -> None:
        if interaction.response.is_done():
            if edit_original:
                await interaction.edit_original_response(content=text)
                handle = None
            else:
                handle = await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
            handle = None
        await self._ttl_ephemeral(interaction, handle, ttl=ttl)

    async def _embed(self, guild: discord.Guild, data: dict) -> discord.Embed:
        currency = await bank.get_currency_name(guild)
        embed = discord.Embed(title="桃桃市 · 地下赌场", color=discord.Color.gold())
        rows = _standings(
            await self.config.all_members(guild),
            int(data.get("season") or 0),
            _beijing_day(time.time()),
        )
        top = f"<@{rows[0][0]}> {rows[0][1]} 分 {_tier(rows[0][1])}" if rows else "虚位以待"
        embed.add_field(name="榜首", value=top, inline=True)
        embed.add_field(
            name="奖池", value=f"{int(data.get('pool') or 0)} {currency}", inline=True
        )
        embed.add_field(
            name="救济金",
            value=(
                f"余额低于 {STAKE_MIN} {currency} 时可领 {DAILY_CREDITS} {currency}"
                "（每天 00:00 北京时间刷新）"
            ),
            inline=True,
        )
        embed.add_field(
            name="规则",
            value=(
                "三局两胜，每局 20 秒内出拳；双方押相同赌注，"
                "胜者拿走 90%，另外 10% 进入奖池；每天 00:00（北京时间）按排名发放；"
                f"余额低于 {STAKE_MIN} {currency} 时可领取 {DAILY_CREDITS} {currency}。"
            ),
            inline=False,
        )
        description = STORY_MESSAGE.format(
            amount=await bank.get_default_balance(guild), currency=currency
        )
        if data.get("matches"):
            description += f"\n\n进行中 {len(data['matches'])} 局"
        embed.description = description
        pending = list((data.get("pending") or {}).items())
        if pending:
            pending.sort(key=lambda item: float(item[1].get("at") or 0), reverse=True)
            lines = [
                f"<@{int(record.get('challenger_id') or 0)}> 押注 "
                f"{int(record.get('stake') or 0)}，<t:{int(float(record.get('at') or 0)) + int(record.get('wait') or WAIT_UNIT)}:R>截止"
                for _, record in pending[:10]
            ]
            if len(pending) > 10:
                lines.append(f"共 {len(pending)} 人")
            embed.add_field(name="等待应战", value="\n".join(lines), inline=False)
        return embed

    def _match_embed(self, record: dict, currency: str, text: str) -> discord.Embed:
        embed = discord.Embed(title="对阵", color=discord.Color.gold(), description=text)
        embed.add_field(
            name="挑战方", value=f"<@{int(record.get('p1') or 0)}>", inline=True
        )
        embed.add_field(
            name="应战方", value=f"<@{int(record.get('p2') or 0)}>", inline=True
        )
        embed.add_field(
            name="押注", value=f"{int(record.get('stake') or 0)} {currency}", inline=True
        )
        return embed

    async def _on_current_panel(
        self,
        interaction: discord.Interaction,
        data: dict,
        message_id: Optional[int] = None,
        command: bool = False,
        *,
        edit_original: bool = False,
    ) -> bool:
        """Refuse presses on a panel that was moved or closed but could not be deleted."""
        current = int(data["message_id"] or 0)
        if command:
            if current:
                return True
        else:
            actual = (
                getattr(interaction.message, "id", 0) if message_id is None else message_id
            )
            if current and current == actual:
                return True
        await self._reply(
            interaction,
            "天梯尚未开启。"
            if not current
            else "这个面板已失效，请到最新的天梯面板操作。",
            edit_original=edit_original,
        )
        return False

    async def _refresh(self, guild: discord.Guild) -> None:
        data = await self.config.guild(guild).all()
        channel = self._panel_channel(guild, data)
        message_id = int(data["message_id"] or 0)
        if channel is None or message_id == 0:
            return
        try:
            message = await channel.fetch_message(message_id)
            await message.edit(embed=await self._embed(guild, data), view=self._view(guild))
        except discord.NotFound:
            await self.config.guild(guild).message_id.set(0)
        except discord.HTTPException:
            log.warning("rpsarena: could not edit the panel in guild %s", guild.id)

    async def _delete_panel(self, guild: discord.Guild) -> None:
        data = await self.config.guild(guild).all()
        channel = self._panel_channel(guild, data)
        message_id = int(data["message_id"] or 0)
        if channel is not None and message_id:
            try:
                message = await channel.fetch_message(message_id)
                await message.delete()
            except discord.HTTPException:
                log.warning("rpsarena: could not delete the panel in guild %s", guild.id)

    async def _post_invite(self, guild, data, token, record):
        try:
            channel = self._panel_channel(guild, data)
            if channel is None:
                return None
            stake = record["stake"]
            currency = await bank.get_currency_name(guild)
            deadline = int(record["at"] + record["wait"])
            embed = discord.Embed(
                title="猜拳挑战",
                description=f"<@{record['challenger_id']}> 正在等待对手 · 三局两胜",
                color=discord.Color.gold(),
            )
            embed.add_field(name="双方各押", value=f"{stake} {currency}")
            embed.add_field(name="胜者获得", value=f"{2 * stake * 90 // 100} {currency}")
            embed.add_field(name="截止时间", value=f"<t:{deadline}:R>")
            view = self._track_view(
                InvitationView(self, guild.id, data, token, record["wait"])
            )
            message = await channel.send(embed=embed, view=view)
            # A pending invitation is a live affordance (accept/cancel buttons for a
            # challenge that may wait up to 5 minutes): it is never TTL-deleted. Every
            # lifecycle exit edits it — _end_invites on expiry/cancel/close/season,
            # _post_match on conversion — and those edits arm the timer.
            return message
        except Exception:
            log.exception("rpsarena: could not post invitation in guild %s", guild.id)
            return None

    async def _end_invites(self, guild, data, reason, records=None, *, reopen=True):
        try:
            channel = self._panel_channel(guild, data)
            if channel is None:
                return
            if records is None:
                records = (data.get("pending") or {}).values()
            for record in records:
                if not record.get("message_id"):
                    continue
                description = f"<@{record['challenger_id']}> · 押注 {record['stake']}"
                if record.get("at"):
                    deadline = int(float(record["at"]) + float(record.get("wait") or WAIT_UNIT))
                    description += f" · <t:{deadline}:R>"
                embed = discord.Embed(
                    title=reason,
                    description=description,
                    color=discord.Color.light_grey(),
                )
                view = None
                if reopen and data.get("message_id"):
                    view = self._track_view(
                        NextChallengeView(self, _lobby_link(guild.id, data))
                    )
                message = None
                try:
                    message = await channel.fetch_message(record["message_id"])
                    await message.edit(embed=embed, view=view)
                except discord.NotFound:
                    continue
                except Exception:
                    log.exception("rpsarena: could not close invitation %s", record["message_id"])
                if message is not None:
                    # The closing edit is the invitation's last activity: TTL follows.
                    # Armed even when the edit failed, so the public buttons cannot
                    # stay live forever on a flaky close.
                    self._schedule_delete(message, guild)
        except Exception:
            log.exception("rpsarena: could not close invitations in guild %s", guild.id)

    async def _post_match(
        self, guild: discord.Guild, match: dict
    ) -> Optional[discord.Message]:
        try:
            channel = self._panel_channel(guild, await self.config.guild(guild).all())
            if channel is None:
                return None
            currency = await bank.get_currency_name(guild)
            embed = self._match_embed(match, currency, "第 1 局进行中")
            if match.get("message_id"):
                try:
                    message = await channel.fetch_message(match["message_id"])
                    card = await message.edit(embed=embed, view=None)
                    self._schedule_delete(card, guild, match.get("token"))
                    return card
                except discord.NotFound:
                    pass  # The invitation was deleted. Post the match separately.
            message = await channel.send(embed=embed)
            self._schedule_delete(message, guild, match.get("token"))
            return message
        except Exception:
            log.exception(
                "rpsarena: could not post the match message in guild %s", guild.id
            )
            return None

    async def _remember_message(
        self, guild: discord.Guild, match: dict, message_id: int
    ) -> bool:
        try:
            async with self._lock(guild):
                cfg = self.config.guild(guild)
                matches = dict(await cfg.matches() or {})
                record = matches.get(match.get("token"))
                if self._unloaded or not record or record.get("cancelled") or record.get("winner"):
                    return False
                matches[match["token"]] = {**record, "message_id": int(message_id)}
                await cfg.matches.set(matches)
                match["message_id"] = int(message_id)
                return True
        except Exception:
            log.exception(
                "rpsarena: could not record the match message id in guild %s", guild.id
            )
            return False

    async def _update_round(self, guild: discord.Guild, match: dict, text: str) -> None:
        """Move a buried match to the end of the channel between throws."""
        try:
            token = match["token"]
            previous = self._match_messages.get(token)
            if previous is None or (previous.channel.last_message_id or 0) <= previous.id:
                await self._edit_match_message(guild, match, text, show_actions=False)
                return

            try:
                currency = await bank.get_currency_name(guild)
                latest = await previous.channel.send(
                    embed=self._match_embed(match, currency, text)
                )
                self._schedule_delete(latest, guild, token)
            except Exception:
                log.exception("rpsarena: could not repost the round in guild %s", guild.id)
                await self._edit_match_message(guild, match, text, show_actions=False)
                return

            # A close or reload may have settled this match during the send. Retire
            # the old card only once recovery can find its replacement.
            saved = await self._remember_message(guild, match, latest.id)
            if saved:
                self._match_messages[token] = latest
            obsolete = previous if saved else latest
            try:
                await obsolete.delete()
            except discord.NotFound:
                pass
            except Exception:
                log.exception("rpsarena: could not remove old round message %s", obsolete.id)
            if not saved and await self._match_live(guild, match):
                await self._edit_match_message(guild, match, text, show_actions=False)
        except Exception:
            log.exception("rpsarena: could not update the round message in guild %s", guild.id)

    async def _post_result(self, guild: discord.Guild, data: dict, text: str) -> bool:
        """Announce a live result once. Recovery only updates the original card."""
        try:
            channel = self._panel_channel(guild, data)
            if channel is None or not data.get("message_id"):
                return False
            message = await channel.send(
                embed=discord.Embed(title="本场赛果", description=text, color=discord.Color.gold()),
                view=self._track_view(
                    NextChallengeView(self, _lobby_link(guild.id, data))
                ),
            )
            # A one-shot announcement: deletion follows the TTL from posting.
            self._schedule_delete(message, guild)
            return True
        except Exception:
            log.exception("rpsarena: could not announce the result in guild %s", guild.id)
            return False

    async def _edit_match_message(
        self, guild: discord.Guild, record: dict, text: str, *, show_actions: bool = True
    ) -> None:
        try:
            # The live handle is used first: the stored id is only a recovery aid, and a
            # failed id write must not silence the final edit.
            message = self._match_messages.get(record.get("token"))
            if message is None:
                message_id = int(record.get("message_id") or 0)
                if not message_id:
                    return
                channel = self._panel_channel(guild, await self.config.guild(guild).all())
                if channel is None:
                    return
                message = await channel.fetch_message(message_id)
            currency = await bank.get_currency_name(guild)
            view = None
            if show_actions:
                data = await self.config.guild(guild).all()
                if data.get("message_id"):
                    view = self._track_view(
                        NextChallengeView(self, _lobby_link(guild.id, data))
                    )
            await message.edit(embed=self._match_embed(record, currency, text), view=view)
            token = record.get("token")
            if token:
                # The final edit is the card's last activity: deletion follows the TTL.
                self._schedule_delete(message, guild, token)
        except Exception:
            log.exception(
                "rpsarena: could not edit the match message in guild %s", guild.id
            )

    async def _refund_charged(
        self,
        guild: discord.Guild,
        match: dict,
        taken: Optional[List[bool]] = None,
        *,
        store: str = "matches",
        only: Optional[List[int]] = None,
    ) -> bool:
        """Refund the selected players whose stake is proven taken, clearing their flags.
        A charged flag proves the stake was taken; only a lone taking flag relies on the
        balance. Non-selected seats keep their flags. The caller holds the guild lock.
        Returns False while a refund fails."""
        cfg = self.config.guild(guild)
        table = getattr(cfg, store)
        token = match.get("token")
        record = dict(await table() or {}).get(token) or match
        stake = int(record.get("stake") or 0)
        players = [int(player_id or 0) for player_id in (record.get("players") or [])]
        if not players:
            players = [int(record.get("p1") or 0), int(record.get("p2") or 0)]
        count = len(players)
        selected = (
            range(count)
            if only is None
            else [index for index in only if 0 <= index < count]
        )
        charged = [bool(flag) for flag in (record.get("charged") or [])][:count]
        charged += [False] * (count - len(charged))
        taking = [bool(flag) for flag in (record.get("taking") or [])][:count]
        taking += [False] * (count - len(taking))
        if taken is not None:
            # The caller saw these withdrawals return, so their outcome write may be lost.
            for index in selected:
                if index < len(taken) and bool(taken[index]):
                    charged[index] = True
                    taking[index] = False
        refunding = [bool(flag) for flag in (record.get("refunding") or [])][:count]
        refunding += [False] * (count - len(refunding))
        before = record.get("before") or []
        settled = True

        async def save() -> None:
            records = dict(await table() or {})
            if token not in records:
                return
            records[token] = {
                **record,
                "charged": charged,
                "taking": taking,
                "refunding": refunding,
            }
            await table.set(records)

        for index in selected:
            player_id = players[index]
            if not player_id or not (charged[index] or taking[index]):
                continue
            member = _bank_member(guild, player_id)
            start = int(before[index]) if len(before) > index else None
            if refunding[index]:
                # A refund was started before the crash, so the balance has to say whether
                # the deposit happened; charging twice or paying twice are both wrong.
                now = await bank.get_balance(member)
                if start is not None and now == start - stake:
                    pass  # the stake is still out: finish the refund
                elif start is not None and now == start:
                    # The refund already happened; only the flags are left.
                    charged[index] = False
                    taking[index] = False
                    refunding[index] = False
                    await save()
                    continue
                else:
                    log.error(
                        "rpsarena: balance of %s in guild %s moved while the refund "
                        "was pending; not paying",
                        player_id,
                        guild.id,
                    )
                    charged[index] = False
                    taking[index] = False
                    refunding[index] = False
                    await save()
                    continue
            elif not charged[index]:
                # A lone intent: only the balance can say whether the stake was taken.
                now = await bank.get_balance(member)
                if start is not None and now == start - stake:
                    refunding[index] = True
                    await save()
                elif start is not None and now == start:
                    taking[index] = False
                    await save()
                    continue
                else:
                    log.error(
                        "rpsarena: intent of %s in guild %s is unresolved (stake %s, "
                        "before %s, now %s); not refunding",
                        player_id,
                        guild.id,
                        stake,
                        start,
                        now,
                    )
                    taking[index] = False
                    await save()
                    continue
            else:
                # A charged outcome proves the stake was taken, whatever the balance says.
                refunding[index] = True
                await save()
            try:
                await bank.deposit_credits(member, stake)
            except Exception:
                log.exception(
                    "rpsarena: could not refund %s in guild %s", player_id, guild.id
                )
                settled = False
                continue
            charged[index] = False
            taking[index] = False
            refunding[index] = False
            await save()
        return settled

    async def _reconcile(
        self, guild: discord.Guild, match: dict, taken: Optional[List[bool]] = None
    ) -> bool:
        """Finish a match left behind by a crash. The caller holds the guild lock.
        A charged flag proves the stake was taken; only a lone taking flag relies on the
        balance. Returns False while a refund or prize keeps failing."""
        cfg = self.config.guild(guild)
        token = match.get("token")
        record = dict(await cfg.matches() or {}).get(token)
        if record is None:
            return True
        stake = int(record.get("stake") or 0)
        winner = int(record.get("winner") or 0)
        prize = int(record.get("prize") or (2 * stake * 90 // 100))
        if not winner or record.get("cancelled"):
            return await self._refund_charged(guild, record, taken)
        charged = [bool(flag) for flag in (record.get("charged") or [])][:2]
        charged += [False] * (2 - len(charged))
        winner_index = 0 if int(record.get("p1") or 0) == winner else 1
        if not charged[winner_index] or record.get("paid"):
            return True  # never charged, or the prize is already recorded as paid
        before = record.get("before") or []
        start = int(before[winner_index]) if len(before) > winner_index else None
        member = _bank_member(guild, winner)

        async def save(**changes) -> None:
            matches = dict(await cfg.matches() or {})
            if token not in matches:
                return
            matches[token] = {**matches[token], **changes}
            await cfg.matches.set(matches)

        if record.get("paying"):
            # A prize was started before the crash: the balance decides whether it landed.
            now = await bank.get_balance(member)
            if start is not None and now == start - stake + prize:
                await save(paid=True)
                return True  # the prize is already in the balance
            if start is None or now != start - stake:
                log.error(
                    "rpsarena: balance of %s in guild %s moved while the prize "
                    "was pending; not paying",
                    winner,
                    guild.id,
                )
                # Resolved without a payment: the public text must keep a failure note.
                await save(paid=True, unpaid=True)
                return True
        await save(paying=True)
        try:
            await bank.deposit_credits(member, prize)
        except Exception:
            log.exception("rpsarena: could not pay %s in guild %s", winner, guild.id)
            return False
        await save(paid=True)
        return True

    async def _save_match(self, cfg, match: dict) -> None:
        matches = dict(await cfg.matches() or {})
        matches[match["token"]] = match
        await cfg.matches.set(matches)

    async def _charge_pair(
        self, guild: discord.Guild, match: dict, ia, ib
    ) -> str:
        """Withdraw both stakes for a match that is already recorded. The caller holds
        the guild lock. The intent is saved before the money moves; the outcome follows
        the withdrawal. Only a lone intent needs the balance to decide. Returns an error
        message, or "" when both stakes are taken."""
        cfg = self.config.guild(guild)
        completed = [False, False]
        try:
            match["before"][0] = await bank.get_balance(ia)
            match["taking"][0] = True
            await self._save_match(cfg, match)
            try:
                await bank.withdraw_credits(ia, int(match["stake"]))
            except Exception:
                # Withdrawal failed: take the intent back, best effort.
                match["taking"][0] = False
                await self._save_match(cfg, match)
                raise
            completed[0] = True
            match["charged"][0] = True
            match["taking"][0] = False
            await self._save_match(cfg, match)
            match["before"][1] = await bank.get_balance(ib)
            match["taking"][1] = True
            await self._save_match(cfg, match)
            try:
                await bank.withdraw_credits(ib, int(match["stake"]))
            except Exception:
                match["taking"][1] = False
                await self._save_match(cfg, match)
                raise
            completed[1] = True
            match["charged"][1] = True
            match["taking"][1] = False
            await self._save_match(cfg, match)
        except Exception:
            log.exception("rpsarena: withdrawal failed")
            try:
                # The match never started; mark it cancelled before reconciling so a
                # failed refund cannot count against the live-match cap forever.
                match["cancelled"] = True
                await self._save_match(cfg, match)
            except Exception:
                log.exception("rpsarena: could not mark the failed match cancelled")
            try:
                if await self._reconcile(guild, match, taken=completed):
                    stored_matches = dict(await cfg.matches() or {})
                    stored_matches.pop(match["token"], None)
                    await cfg.matches.set(stored_matches)
                    return "扣款失败，押注已退还，对局取消。"
                return "扣款失败，押注暂时无法退还，请联系管理员。"
            except Exception:
                log.exception("rpsarena: could not settle the failed accept")
                return "扣款失败，押注暂时无法退还，请联系管理员。"
        return ""

    def _decided_text(self, record: dict) -> str:
        """The final public text for a decided record, with a failure note when the prize
        never moved."""
        text = str(record.get("text") or f"<@{int(record.get('winner') or 0)}> 赢得对局")
        if not record.get("paid") or record.get("unpaid"):
            return text + " 奖励发放失败，请联系管理员。"
        return text

    async def _recover_guild(self, guild: discord.Guild) -> None:
        cfg = self.config.guild(guild)
        refunded = []
        decided = []
        async with self._lock(guild):
            data = await cfg.all()
            for token, record in list((data.get("matches") or {}).items()):
                if await self._reconcile(guild, record):
                    matches = dict(await cfg.matches() or {})
                    current = matches.pop(token, record)
                    await cfg.matches.set(matches)
                    if current.get("winner") and not current.get("cancelled"):
                        decided.append(current)
                    else:
                        refunded.append(current)
                else:
                    log.warning(
                        "rpsarena: match %s in guild %s is still unsettled",
                        token,
                        guild.id,
                    )
        for record in refunded:
            await self._edit_match_message(guild, record, "对局因重启取消，押注已退回。")
        for record in decided:
            await self._edit_match_message(guild, record, self._decided_text(record))
        await self._refresh(guild)
        for record in refunded + decided:
            self._match_messages.pop(record.get("token"), None)

    async def _cancel_match(
        self, guild: discord.Guild, match: dict, result: str
    ) -> None:
        """Refund the stakes only if this exact match is still recorded, and never
        let a refunded match settle later."""
        cfg = self.config.guild(guild)
        token = match.get("token")
        failed = False
        recorded = None
        async with self._lock(guild):
            data = await cfg.all()
            current = (data.get("matches") or {}).get(token)
            if current is None or current.get("winner"):
                self._match_messages.pop(token, None)
                return  # a decided match is paid by _settle_match, never refunded
            recorded = {**current, "cancelled": True}
            matches = dict(data["matches"])
            matches[token] = recorded
            await cfg.matches.set(matches)
            if await self._refund_charged(guild, recorded):
                matches = dict(await cfg.matches() or {})
                matches.pop(token, None)
                await cfg.matches.set(matches)
            else:
                failed = True
        text = "退还押注时找不到玩家，请联系管理员。" if failed else result
        summary = f"<@{recorded['p1']}> vs <@{recorded['p2']}> · {text}"
        announced = await self._post_result(guild, data, summary)
        await self._edit_match_message(guild, recorded, text, show_actions=not announced)
        self._match_messages.pop(token, None)
        await self._refresh(guild)

    async def _settle_match(
        self, guild: discord.Guild, match: dict, winner_id: int, stake: int, result: str
    ) -> None:
        cfg = self.config.guild(guild)
        p1 = int(match["p1"])
        p2 = int(match["p2"])
        pot = 2 * stake
        prize = pot * 90 // 100
        fee = pot - prize
        token = match.get("token")
        verdict = None
        final = result
        failed = False
        async with self._lock(guild):
            data = await cfg.all()
            live = (data.get("matches") or {}).get(token)
            if live is None or live.get("cancelled") or live.get("winner"):
                self._match_messages.pop(token, None)
                return  # settled, paid or refunded by another path; never pay twice
            loser_id = p2 if winner_id == p1 else p1
            closing = int(data.get("season") or 0)
            # A match that lands after the boundary but before the settlement
            # already belongs to the next season: it is rated from the starting
            # ratings and stamped for that season, while the closing season
            # ranks on the pre-boundary snapshots taken below.
            season = _live_season(closing, int(data.get("season_end") or 0))
            winner_cfg = self.config.member_from_ids(guild.id, winner_id)
            loser_cfg = self.config.member_from_ids(guild.id, loser_id)
            winner_data = await winner_cfg.all()
            loser_data = await loser_cfg.all()
            winner_games = _games_played(winner_data, season)
            loser_games = _games_played(loser_data, season)
            # A rating left over from an earlier season was already reset in the summary.
            winner_rating = int(winner_data.get("rating") or 0)
            winner_wins = int(winner_data.get("wins") or 0)
            winner_losses = int(winner_data.get("losses") or 0)
            if int(winner_data.get("season") or 0) != season:
                winner_rating = START_RATING
            loser_rating = int(loser_data.get("rating") or 0)
            loser_losses = int(loser_data.get("losses") or 0)
            loser_wins = int(loser_data.get("wins") or 0)
            if int(loser_data.get("season") or 0) != season:
                loser_rating = START_RATING
            # The season number only moves when the settlement lands, so the day
            # mark is what zeroes the counters the moment the day has rolled
            # over: a record last written yesterday starts this day from zero
            # (the stale half of an adopted record is dropped with it).
            today = _beijing_day(time.time())
            if int(winner_data.get("season") or 0) != season or int(
                winner_data.get("stat_day") or 0
            ) != today:
                winner_wins = 0
                winner_losses = 0
                winner_games = 0
            if int(loser_data.get("season") or 0) != season or int(
                loser_data.get("stat_day") or 0
            ) != today:
                loser_losses = 0
                loser_wins = 0
                loser_games = 0
            winner_new, loser_new = _elo_pair(winner_rating, loser_rating)
            delta = winner_new - winner_rating
            currency = await bank.get_currency_name(guild)
            ratings = f"<@{winner_id}> +{delta} 分，<@{loser_id}> {loser_new - loser_rating} 分"
            final = f"{result}，赢得 {prize} {currency}，{fee} 进入奖池。 {ratings}"
            verdict = {
                **live,
                "winner": winner_id,
                "prize": prize,
                "fee": fee,
                # Recorded before the deposit, so a crash can never pay the prize twice.
                "paying": True,
                # The final public text, so recovery can rewrite a message left behind.
                "text": final,
            }
            # Re-read the guild group right before the write: the lock does not
            # cover unlocked writers (e.g. the 消息清除 command), and spreading the
            # snapshot from above would silently revert what they saved mid-settle.
            fresh = await cfg.all()
            matches = dict(fresh["matches"])
            matches[token] = verdict
            # Verdict, text, prize and pool fee are one write, so the fee can never be added
            # twice and _reconcile can tell a prize that is still owed from one already paid.
            await cfg.set(
                {
                    **fresh,
                    "matches": matches,
                    "pool": int(fresh.get("pool") or 0) + fee,
                }
            )
            # The closing season must still rank on the pre-boundary record, so
            # the first post-boundary write of each participant moves that record
            # into the snapshot (this match's Elo delta and counters stay out of
            # the closing ranking). A record already stamped for the next season
            # was written after the boundary and has its snapshot. The row keeps
            # the record's own season stamp: a member whose last write was an
            # earlier season was not a participant before midnight, and this
            # match must not enroll them into the closing ranking either.
            if season != closing:
                boundary_rows = dict(data.get("season_final") or {})
                for member_id, member_data in (
                    (winner_id, winner_data),
                    (loser_id, loser_data),
                ):
                    if (
                        int(member_data.get("season") or 0) != season
                        and str(member_id) not in boundary_rows
                    ):
                        boundary_rows[str(member_id)] = {
                            "rating": int(member_data.get("rating") or 0),
                            "games": _games_played(member_data, closing),
                            "wins": int(member_data.get("wins") or 0),
                            "losses": int(member_data.get("losses") or 0),
                            "season": int(member_data.get("season") or 0),
                        }
                if boundary_rows != (data.get("season_final") or {}):
                    await cfg.season_final.set(boundary_rows)
            # Only the ladder keys are written: a whole-group write from these reads would
            # revert claim_day and anything else written while the match was running.
            # wins/losses/games carry their freshly computed day values, so a day
            # rollover zeroes the stale half in the same writes that add this match.
            await winner_cfg.rating.set(winner_new)
            await winner_cfg.wins.set(winner_wins + 1)
            await winner_cfg.losses.set(winner_losses)
            await winner_cfg.games.set(winner_games + 1)
            await winner_cfg.season.set(season)
            await winner_cfg.stat_day.set(today)
            await loser_cfg.rating.set(loser_new)
            await loser_cfg.losses.set(loser_losses + 1)
            await loser_cfg.wins.set(loser_wins)
            await loser_cfg.games.set(loser_games + 1)
            await loser_cfg.season.set(season)
            await loser_cfg.stat_day.set(today)
            try:
                await bank.deposit_credits(_bank_member(guild, winner_id), prize)
            except Exception:
                log.exception("rpsarena: payout failed")
                failed = True
            else:
                verdict = {**verdict, "paid": True}
                matches = dict(await cfg.matches() or {})
                if token in matches:
                    matches[token] = verdict
                    await cfg.matches.set(matches)
                matches.pop(token, None)
                await cfg.matches.set(matches)
        reward = f"胜者获得 {prize} {currency}"
        if failed:
            reward = f"奖励 {prize} {currency} 发放失败，待核对"
        summary = f"{result}\n{reward} · {fee} 进入奖池\n{ratings}"
        announced = await self._post_result(guild, data, summary)
        await self._edit_match_message(
            guild,
            verdict,
            final + " 奖励发放失败，将在下次启动时补发。" if failed else final,
            show_actions=not announced,
        )
        self._match_messages.pop(token, None)
        await self._refresh(guild)

    async def _expire(self, guild: discord.Guild, token: str, wait: int) -> None:
        guild_id = guild.id
        try:
            await asyncio.sleep(wait)
            cfg = self.config.guild(guild)
            async with self._lock(guild):
                data = await cfg.all()
                pending = dict(data.get("pending") or {})
                if token not in pending:
                    return
                expired = pending.pop(token)
                await cfg.pending.set(pending)
            await self._end_invites(guild, data, "挑战已过期", [expired])
            await self._refresh(guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpsarena: expiry task failed in guild %s", guild_id)
        finally:
            self._expiry.pop((guild_id, token), None)
            self._challenges.pop((guild_id, token), None)

    async def _on_menu(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        panel_id = int(getattr(interaction.message, "id", 0) or 0)
        async with self._lock(guild):
            if self._unloaded:
                await self._reply(interaction, "天梯正在重启，请稍后再试。")
                return
            data = await self.config.guild(guild).all()
            if not await self._on_current_panel(interaction, data, panel_id):
                return
        view = self._track_view(GameMenuView(self, panel_id))
        try:
            await interaction.response.send_message(
                "请选择要进行的操作：", view=view, ephemeral=True
            )
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not open the game menu")
            self._temp_views.discard(view)
            await self._reply(interaction, "无法打开游戏菜单，请重试。")

    async def _hub_guard(self, interaction: discord.Interaction, panel_id: int) -> bool:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return False
        async with self._lock(guild):
            if self._unloaded:
                await self._reply(interaction, "天梯正在重启，请稍后再试。")
                return False
            data = await self.config.guild(guild).all()
            return await self._on_current_panel(interaction, data, int(panel_id))

    async def _hub_show(
        self,
        interaction: discord.Interaction,
        old_view: discord.ui.View,
        embed: discord.Embed,
        new_view: discord.ui.View,
    ) -> None:
        self._track_view(new_view)
        try:
            await interaction.response.edit_message(embed=embed, view=new_view)
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not switch the duel hub page")
            self._temp_views.discard(new_view)
            new_view.stop()
            await self._reply(interaction, "无法切换面板，请重试。")
            return
        self._temp_views.discard(old_view)
        old_view.stop()

    async def _hub_page(
        self, interaction: discord.Interaction, old_view: HubView, page: str
    ) -> None:
        if not await self._hub_guard(interaction, old_view.panel_id):
            return
        user_id = interaction.user.id
        panel_id = old_view.panel_id
        if page == "profile":
            embed = _hub_embed(
                await self._record_text(interaction.guild, interaction.user),
                "黑暗决斗 · 个人",
            )
            view = HubProfileView(self, user_id, panel_id)
        elif page == "leaderboard":
            embed = _hub_embed(
                await self._leaderboard_text(interaction.guild, user_id),
                "黑暗决斗 · 排行榜",
            )
            view = HubLeaderboardView(self, user_id, panel_id)
        elif page == "games":
            embed = _hub_embed("选择要玩的游戏：", "黑暗决斗 · 选择游戏")
            view = HubGamesView(self, user_id, panel_id)
        elif page == "rps":
            embed = _hub_embed(
                "三局两胜，每局 20 秒内出拳；双方押相同赌注，"
                "胜者拿走 90%，另外 10% 进入奖池。",
                "黑暗决斗 · 猜拳",
            )
            view = HubRpsView(self, user_id, panel_id)
        elif page == "bridge":
            currency = await bank.get_currency_name(interaction.guild)
            embed = _hub_embed(
                f"3 到 {BRIDGE_MAX_PLAYERS} 人一桌，每人 {BRIDGE_TICKET} {currency} 门票；"
                "私密选桥，同桥坍塌。",
                "黑暗决斗 · 断桥",
            )
            view = HubBridgeView(self, user_id, panel_id)
        elif page == "witch":
            embed = _hub_embed(
                f"两人一桌，每人押 {WITCH_STAKE} 桃贝；9 颗编号桃子；各自私密下毒，"
                "轮流吃桃，吃到毒桃的人输；赢家拿 90，10 进奖池，胜负计入天梯积分。",
                "黑暗决斗 · 二桃杀三士",
            )
            view = HubWitchView(self, user_id, panel_id)
        elif page == "witch_leaderboard":
            embed = _hub_embed(
                await self._witch_leaderboard_text(interaction.guild, user_id),
                "黑暗决斗 · 二桃杀三士榜",
            )
            view = HubWitchLeaderboardView(self, user_id, panel_id)
        else:
            embed = _hub_embed(
                "选择要前往的入口：\n"
                "个人：赛季战绩与每日救济金\n"
                "排行榜：本赛季积分排名\n"
                "游戏：猜拳、断桥与二桃杀三士"
            )
            view = HubHomeView(self, user_id, panel_id)
        await self._hub_show(interaction, old_view, embed, view)

    async def _hub_claim(
        self, interaction: discord.Interaction, old_view: HubView
    ) -> None:
        if not await self._hub_guard(interaction, old_view.panel_id):
            return
        reply = await self._claim_reply(interaction, panel_id=old_view.panel_id)
        if reply is None:
            return
        embed = _hub_embed(
            await self._record_text(interaction.guild, interaction.user),
            "黑暗决斗 · 个人",
        )
        try:
            await interaction.response.edit_message(embed=embed, view=old_view)
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not refresh the duel hub profile")
            await self._reply(interaction, reply)
            return
        await self._reply(interaction, reply)

    async def _hub_cancel(
        self, interaction: discord.Interaction, old_view: HubView
    ) -> None:
        if not await self._hub_guard(interaction, old_view.panel_id):
            return
        await interaction.response.defer(ephemeral=True)
        reply = await self._cancel_pending(interaction.guild, interaction.user.id)
        await self._reply(interaction, reply)

    async def _hub_rps_action(
        self, interaction: discord.Interaction, old_view: HubView, action: str
    ) -> None:
        if not await self._hub_guard(interaction, old_view.panel_id):
            return
        if action == "challenge":
            await self._on_challenge(interaction, command=True)
        elif action == "accept":
            await self._on_accept(interaction, command=True)
        elif action == "cancel":
            await interaction.response.defer(ephemeral=True)
            reply = await self._cancel_pending(interaction.guild, interaction.user.id)
            await self._reply(interaction, reply)

    async def _hub_bridge_action(
        self, interaction: discord.Interaction, old_view: HubView, action: str
    ) -> None:
        if not await self._hub_guard(interaction, old_view.panel_id):
            return
        if action == "open":
            try:
                await interaction.response.send_modal(
                    BridgeOpenModal(self, interaction.guild, old_view.panel_id)
                )
            except (discord.HTTPException, discord.InteractionResponded):
                log.exception("rpsarena: could not open the bridge modal")
                await self._reply(interaction, "无法打开开桌窗口，请重试。")
            return
        await interaction.response.defer(ephemeral=True)
        if action == "join":
            await self._bridge_join(interaction)
        elif action == "leave":
            await self._bridge_leave(interaction)
        elif action == "start":
            await self._bridge_start(interaction)
        elif action == "cancel":
            await self._bridge_cancel(interaction)

    async def _hub_witch_action(
        self, interaction: discord.Interaction, old_view: HubView, action: str
    ) -> None:
        if not await self._hub_guard(interaction, old_view.panel_id):
            return
        await interaction.response.defer(ephemeral=True)
        if action == "open":
            await self._witch_open(
                interaction, command=True, panel_id=old_view.panel_id
            )
        elif action == "join":
            await self._witch_join(interaction, panel_id=old_view.panel_id)
        elif action == "cancel":
            await self._witch_cancel(interaction, panel_id=old_view.panel_id)

    async def _on_bridge_wait(
        self, interaction: discord.Interaction, raw: Optional[str], panel_id: int
    ) -> None:
        text = (raw or "").strip()
        if not text:
            minutes = BRIDGE_WAIT_DEFAULT
        elif not text.isdecimal() or not BRIDGE_WAIT_MIN <= int(text) <= BRIDGE_WAIT_MAX:
            await self._reply(
                interaction,
                f"等待时间必须是 {BRIDGE_WAIT_MIN} 到 {BRIDGE_WAIT_MAX} 分钟。",
            )
            return
        else:
            minutes = int(text)
        if not await self._hub_guard(interaction, panel_id):
            return
        await interaction.response.defer(ephemeral=True)
        await self._bridge_open(interaction, minutes, command=True)

    async def _on_challenge(
        self, interaction: discord.Interaction, command: bool = False
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        cfg = self.config.guild(guild)
        panel_id = 0
        async with self._lock(guild):
            if self._unloaded:
                await self._reply(interaction, "天梯正在重启，请稍后再试。")
                return
            data = await cfg.all()
            if not await self._on_current_panel(interaction, data, command=command):
                return
            if _player_busy(data, interaction.user.id):
                await self._reply(interaction, "你已有对局正在进行，无法发起挑战。")
                return
            if self._witch_busy(guild.id, interaction.user.id):
                await self._reply(interaction, "你正在毒桃宴上，先等这局结束。")
                return
            if any(
                int(record.get("challenger_id") or 0) == interaction.user.id
                for record in (data.get("pending") or {}).values()
            ):
                await self._reply(interaction, "你已有挑战正在等待应战。")
                return
            panel_id = (
                int(data["message_id"] or 0)
                if command
                else getattr(interaction.message, "id", 0)
            )
        try:
            await interaction.response.send_modal(StakeModal(self, guild, panel_id))
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not open the stake modal")
            await self._reply(interaction, "无法打开押注窗口，请重试。")

    async def _on_stake(
        self, interaction: discord.Interaction, raw: str, raw_wait: str, panel_id: int
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        text = (raw or "").strip()
        if not text.isdecimal() or not STAKE_MIN <= int(text) <= STAKE_MAX:
            await self._reply(
                interaction,
                f"押注必须是 {STAKE_MIN} 到 {STAKE_MAX} 之间的整数。",
            )
            return
        stake = int(text)
        wait_text = (raw_wait or "").strip()
        if wait_text:
            if not wait_text.isdecimal() or not 1 <= int(wait_text) <= 5:
                await self._reply(interaction, "等待时间必须是 1 到 5 之间的整数分钟。")
                return
            wait = int(wait_text) * WAIT_UNIT
        else:
            wait = WAIT_UNIT
        await interaction.response.defer(ephemeral=True, thinking=True)
        cfg = self.config.guild(guild)
        async with self._lock(guild):
            data = await cfg.all()
            if not await self._on_current_panel(
                interaction, data, panel_id, edit_original=True
            ):
                return
            if _player_busy(data, interaction.user.id):
                await self._reply(
                    interaction, "你已有对局正在进行，无法发起挑战。", edit_original=True
                )
                return
            if self._witch_busy(guild.id, interaction.user.id):
                await self._reply(
                    interaction, "你正在毒桃宴上，先等这局结束。", edit_original=True
                )
                return
            if self._live_match_count(data.get("matches") or {}) >= MAX_CONCURRENT_MATCHES:
                # The Discord channel bucket saturates around this many live cards.
                await self._reply(
                    interaction,
                    f"当前对局数已达上限（{MAX_CONCURRENT_MATCHES} 局），请稍后再战。",
                    edit_original=True,
                )
                return
            if self._revenge_busy(guild.id, interaction.user.id):
                await self._reply(
                    interaction,
                    "你有复仇申请正在等待回应，请先处理。",
                    edit_original=True,
                )
                return
            pending = dict(data.get("pending") or {})
            if len(pending) >= PENDING_CAP:
                await self._reply(
                    interaction,
                    f"等待应战的挑战已达上限（{PENDING_CAP} 条），请稍后再试。",
                    edit_original=True,
                )
                return
            if any(
                int(record.get("challenger_id") or 0) == interaction.user.id
                for record in pending.values()
            ):
                await self._reply(
                    interaction, "你已有挑战正在等待应战。", edit_original=True
                )
                return
            if not await bank.can_spend(interaction.user, stake):
                currency = await bank.get_currency_name(guild)
                await self._reply(
                    interaction, f"你的余额不足，需要 {stake} {currency}。", edit_original=True
                )
                return
            if self._unloaded:
                # A reloaded instance owns the ladder; never add a challenge here.
                await self._reply(
                    interaction, "天梯正在重启，请稍后再试。", edit_original=True
                )
                return
            token = secrets.token_hex(8)
            pending[token] = {
                "challenger_id": interaction.user.id,
                "stake": stake,
                "wait": wait,
                "at": time.time(),
            }
            record = pending[token]
            message = await self._post_invite(guild, data, token, record)
            if message is not None:
                record["message_id"] = message.id
            if self._unloaded:
                await self._end_invites(guild, data, "重启后挑战已失效", [record])
                await self._reply(
                    interaction, "天梯正在重启，请稍后再试。", edit_original=True
                )
                return
            try:
                await cfg.pending.set(pending)
            except Exception:
                await self._end_invites(guild, data, "挑战发布失败", [record])
                try:
                    await self._reply(
                        interaction, "挑战发布失败，请稍后重试。", edit_original=True
                    )
                except Exception:
                    log.exception("rpsarena: could not report pending save failure")
                raise
            self._challenges[(guild.id, token)] = interaction
            self._expiry[(guild.id, token)] = asyncio.create_task(
                self._expire(guild, token, max(0, record["at"] + wait - time.time()))
            )
        reply = "挑战已发起，等待对方应战。"
        if message is None:
            reply += "公开邀请发送失败，其他人仍可通过大厅或 /黑暗决斗 应战。"
        await self._reply(interaction, reply, edit_original=True)
        await self._refresh(guild)

    async def _on_accept(
        self, interaction: discord.Interaction, command: bool = False
    ) -> None:
        """The 应战 button lists the other players' open challenges."""
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        user_id = interaction.user.id
        async with self._lock(guild):
            data = await self.config.guild(guild).all()
            if not await self._on_current_panel(interaction, data, command=command):
                return
            if _player_busy(data, user_id):
                await self._reply(interaction, "你已有对局正在进行，无法应战。")
                return
            if self._witch_busy(guild.id, user_id):
                await self._reply(interaction, "你正在毒桃宴上，先等这局结束。")
                return
            pending = data.get("pending") or {}
            own = [
                token
                for token, record in pending.items()
                if int(record.get("challenger_id") or 0) == user_id
            ]
            others = sorted(
                (
                    (token, record)
                    for token, record in pending.items()
                    if token not in own
                ),
                key=lambda item: float(item[1].get("at") or 0),
            )
            if not others:
                await self._reply(
                    interaction,
                    "不能应战自己的挑战。" if own else "当前没有待应战的挑战。",
                )
                return
            now = time.time()
            options = [
                discord.SelectOption(
                    label=(
                        f"{_bank_member(guild, int(record.get('challenger_id') or 0)).display_name}"
                        f" 押注 {int(record.get('stake') or 0)}"
                    ),
                    value=token,
                    description=(
                        f"发出于 {max(0, int(now - float(record.get('at') or 0)))} 秒前"
                    ),
                )
                for token, record in others[:25]
            ]
        view = AcceptView(self, user_id, options)
        for stale in [candidate for candidate in self._accept_views if candidate.is_finished()]:
            self._accept_views.discard(stale)
        self._accept_views.add(view)
        try:
            await interaction.response.send_message(
                "请选择要应战的挑战：",
                view=view,
                ephemeral=True,
            )
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not open the accept list")
            self._accept_views.discard(view)
            await self._reply(interaction, "无法打开应战列表，请重试。")

    async def _accept(self, interaction: discord.Interaction, token: str) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        user_id = interaction.user.id
        cfg = self.config.guild(guild)
        error = ""
        reply = ""
        stored = None
        match = None
        data = {}
        chosen = None
        stale_chosen = None
        withdrawn = []
        unloaded_before_charge = False
        completed = [False, False]
        try:
            async with self._lock(guild):
                if self._unloaded:
                    # A selection may still arrive on a view from before the reload.
                    reply = "天梯正在重启，请稍后再试。"
                    return
                data = await cfg.all()
                matches = dict(data.get("matches") or {})
                if _player_busy(data, user_id):
                    reply = "你已有对局正在进行，无法应战。"
                    return
                if self._witch_busy(guild.id, user_id):
                    reply = "你正在毒桃宴上，先等这局结束。"
                    return
                if self._live_match_count(matches) >= MAX_CONCURRENT_MATCHES:
                    reply = (
                        f"当前对局数已达上限（{MAX_CONCURRENT_MATCHES} 局），请稍后再战。"
                    )
                    return
                if self._revenge_busy(guild.id, user_id):
                    reply = "你有复仇申请正在等待回应，请先处理。"
                    return
                pending = dict(data.get("pending") or {})
                chosen = pending.get(token)
                if chosen is None:
                    reply = "挑战已失效，请对方重新发起。"
                    return
                season_end = int(data.get("season_end") or 0)
                if season_end and season_end <= time.time():
                    # The season is over but the settlement tick has not run yet: a match started
                    # now would land under the old season number. The challenge stays pending.
                    reply = "赛季结算中，请稍后再战。"
                    return
                challenger_id = int(chosen.get("challenger_id") or 0)
                stake = int(chosen.get("stake") or 0)
                if user_id == challenger_id:
                    reply = "不能应战自己的挑战。"
                    return
                stored = self._challenges.get((guild.id, token))
                chosen_at = float(chosen.get("at") or 0)
                chosen_wait = float(chosen.get("wait") or WAIT_UNIT)
                if (
                    not STAKE_MIN <= stake <= STAKE_MAX
                    or stored is None
                    or int(stored.user.id) != challenger_id
                    or (chosen_at and time.time() >= chosen_at + chosen_wait)
                ):
                    stale_chosen = pending.pop(token)
                    await cfg.pending.set(pending)
                    self._challenges.pop((guild.id, token), None)
                    return
                challenger = stored.user
                currency = await bank.get_currency_name(guild)
                if not await bank.can_spend(challenger, stake):
                    reply = f"对方余额不足，需要 {stake} {currency}。"
                    return
                if not await bank.can_spend(interaction.user, stake):
                    reply = f"你的余额不足，需要 {stake} {currency}。"
                    return
                # "before" is each player's balance before the stakes were taken. It is
                # re-read just before each intent write, so a refund can tell whether the
                # withdrawal actually moved money.
                before = [
                    await bank.get_balance(challenger),
                    await bank.get_balance(interaction.user),
                ]
                max_balance = await bank.get_max_balance(guild)
                if max_balance and max(before) + stake > max_balance:
                    # Every refusal runs before the removal, so nothing leaves pending here.
                    reply = f"押注超出了{currency}上限，无法开始对局。"
                    return
                if self._unloaded:
                    reply = "天梯正在重启，请稍后再试。"
                    return
                # Accepting withdraws the accepted challenge and the accepter's own one.
                own_tokens = [
                    other
                    for other, record in pending.items()
                    if int(record.get("challenger_id") or 0) == user_id
                ]
                withdrawn = [pending.pop(own) for own in own_tokens]
                pending.pop(token)
                await cfg.pending.set(pending)
                for own in own_tokens + [token]:
                    self._challenges.pop((guild.id, own), None)
                match = {
                    "p1": challenger_id,
                    "p2": user_id,
                    "stake": stake,
                    "token": secrets.token_hex(8),
                    "before": before,
                    "charged": [False, False],
                    "taking": [False, False],
                }
                if chosen.get("message_id"):
                    match["message_id"] = chosen["message_id"]
                matches[match["token"]] = match
                await cfg.matches.set(matches)
                if self._unloaded:
                    # No stake was taken yet; do not leave an uncharged record behind.
                    matches.pop(match["token"], None)
                    await cfg.matches.set(matches)
                    unloaded_before_charge = True
                    return
                error = await self._charge_pair(guild, match, challenger, interaction.user)
        finally:
            if reply:
                await self._reply(interaction, reply)
            elif stale_chosen is not None:
                await self._reply(interaction, "挑战已失效，请对方重新发起。")
                await self._end_invites(guild, data, "挑战已失效", [stale_chosen])
                await self._refresh(guild)
            elif unloaded_before_charge:
                await self._reply(interaction, "天梯正在重启，请稍后再试。")
                if withdrawn:
                    await self._end_invites(guild, data, "挑战已取消", withdrawn)
                await self._end_invites(guild, data, "重启后挑战已失效", [chosen])
        if error:
            await self._reply(interaction, error)
            if withdrawn:
                await self._end_invites(guild, data, "挑战已取消", withdrawn)
            await self._end_invites(guild, data, "扣款失败，挑战已取消", [chosen])
            await self._refresh(guild)
            return
        if self._unloaded:
            if withdrawn:
                await self._end_invites(guild, data, "挑战已取消", withdrawn)
            # The reloaded instance saw no match to recover, so refund here instead of
            # stranding the stakes until the next load.
            await self._cancel_match(guild, match, "对局异常，押注已退还。")
            return
        if withdrawn:
            await self._end_invites(guild, data, "挑战已取消", withdrawn)
        try:
            await self._play(guild, match, stored, interaction)
        except Exception:
            log.exception("rpsarena: match crashed")
            if not self._unloaded:
                await self._cancel_match(guild, match, "对局异常，押注已退还。")

    async def _on_claim(
        self, interaction: discord.Interaction, command: bool = False
    ) -> None:
        if command:
            await interaction.response.defer(ephemeral=True)
        reply = await self._claim_reply(interaction, command=command)
        if reply is None:
            return
        await self._reply(interaction, reply)

    async def _claim_reply(
        self,
        interaction: discord.Interaction,
        *,
        command: bool = False,
        panel_id: Optional[int] = None,
    ) -> Optional[str]:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return None
        reply = ""
        async with self._lock(guild):
            data = await self.config.guild(guild).all()
            if not await self._on_current_panel(
                interaction, data, panel_id, command=command
            ):
                return None
            # A global bank shares one balance per user, so the allowance is per user too.
            claim_cfg = (
                self.config.user(interaction.user)
                if await bank.is_global()
                else self.config.member(interaction.user)
            )
            today = _beijing_day(time.time())
            last = int(await claim_cfg.claim_day() or 0)
            if last == today:
                reply = "今天已经领过了，北京时间 00:00 后可以再领。"
            else:
                balance = await bank.get_balance(interaction.user)
                currency = await bank.get_currency_name(guild)
                max_balance = await bank.get_max_balance(guild)
                if balance >= STAKE_MIN:
                    # Relief only reaches a member who could not afford the minimum stake.
                    reply = (
                        f"救济金只在余额低于 {STAKE_MIN} {currency} 时可领，"
                        f"你当前的余额是 {balance} {currency}。"
                    )
                elif max_balance and balance + DAILY_CREDITS > max_balance:
                    reply = "余额将超过上限，无法领取。"
                else:
                    # Mark first, so a crash or a failed save can never pay this day twice.
                    await claim_cfg.claim_day.set(today)
                    try:
                        await bank.deposit_credits(interaction.user, DAILY_CREDITS)
                    except Exception:
                        log.exception(
                            "rpsarena: daily claim failed for %s in guild %s",
                            interaction.user.id,
                            guild.id,
                        )
                        try:
                            now = await bank.get_balance(interaction.user)
                        except Exception:
                            now = None
                        if now is not None and now == balance + DAILY_CREDITS:
                            # The credit landed before the save failed: keep the day marked.
                            reply = (
                                f"领取成功：+{DAILY_CREDITS} {currency}，当前余额 {now}。"
                            )
                        else:
                            log.error(
                                "rpsarena: daily claim of %s in guild %s failed; "
                                "keeping the day marked (before %s, now %s)",
                                interaction.user.id,
                                guild.id,
                                balance,
                                now,
                            )
                            reply = (
                                "领取未成功，今天的领取机会已经用掉；如需补发请联系管理员。"
                            )
                    else:
                        new_balance = await bank.get_balance(interaction.user)
                        reply = (
                            f"领取成功：+{DAILY_CREDITS} {currency}，当前余额 {new_balance}。"
                        )
        return reply

    async def _leaderboard_text(
        self, guild: discord.Guild, user_id: int, data: Optional[dict] = None
    ) -> str:
        if data is None:
            data = await self.config.guild(guild).all()
        rows = _standings(
            await self.config.all_members(guild),
            int(data.get("season") or 0),
            _beijing_day(time.time()),
        )
        lines = [_rank_line(index + 1, *row) for index, row in enumerate(rows[:10])]
        own = next((index for index, row in enumerate(rows) if row[0] == user_id), None)
        if own is None:
            lines.append("你还没有战绩")
        else:
            lines.append(f"你的排名：{_rank_line(own + 1, *rows[own])}")
        lines.append("")
        lines.append(await self._witch_leaderboard_text(guild, user_id))
        return "\n".join(lines)

    async def _witch_leaderboard_text(
        self, guild: discord.Guild, user_id: int
    ) -> str:
        members = await self.config.all_members(guild)
        rows = witch.leaderboard_rows(members)
        lines = ["二桃杀三士榜（按胜场）"]

        def rank_line(position: int, row: dict) -> str:
            streak = (
                f"{row['win_streak']} 连胜"
                if row["win_streak"] > 0
                else f"{row['loss_streak']} 连败"
            )
            return (
                f"{position}. <@{row['id']}> — {row['wins']} 胜 {row['losses']} 负"
                f"（{row['rate']}%）· 当前 {streak} · 最高 {row['best']} 连胜"
            )

        for index, row in enumerate(rows[:10]):
            lines.append(rank_line(index + 1, row))
        own = next(
            (index for index, row in enumerate(rows) if row["id"] == int(user_id)),
            None,
        )
        if own is None:
            lines.append("你还没有二桃战绩")
        else:
            lines.append("你的排名：" + rank_line(own + 1, rows[own]))
        return "\n".join(lines)

    async def _on_leaderboard(
        self, interaction: discord.Interaction, command: bool = False
    ) -> None:
        if command:
            await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        data = await self.config.guild(guild).all()
        if not await self._on_current_panel(interaction, data, command=command):
            return
        await self._reply(
            interaction, await self._leaderboard_text(guild, interaction.user.id, data)
        )

    async def _record_text(self, guild: discord.Guild, member) -> str:
        data = await self.config.guild(guild).all()
        season = int(data.get("season") or 0)
        member_cfg = self.config.member_from_ids(guild.id, member.id)
        member_data = await member_cfg.all()
        if int(member_data.get("season") or 0) == season:
            rating = int(member_data.get("rating") or 0)
            if int(member_data.get("stat_day") or 0) == _beijing_day(time.time()):
                wins = int(member_data.get("wins") or 0)
                losses = int(member_data.get("losses") or 0)
                games = _games_played(member_data, season)
            else:
                # The counters belong to an earlier day: the season number only
                # moves when the settlement lands, so the day mark is what
                # zeroes them the moment the day has rolled over.
                wins = 0
                losses = 0
                games = 0
        else:
            rating = START_RATING
            wins = 0
            losses = 0
            games = 0
        claim_cfg = self.config.user(member) if await bank.is_global() else member_cfg
        claimed = int(await claim_cfg.claim_day() or 0) == _beijing_day(time.time())
        return (
            f"本赛季积分 {rating} 分（{_tier(rating)}），{games} 局 {wins} 胜 {losses} 负。"
            f"今日救济金：{'已领取' if claimed else '未领取'}。"
        )

    async def _cancel_pending(self, guild, user_id: int, token: Optional[str] = None) -> str:
        if guild is None:
            return "只能在服务器中使用。"
        async with self._lock(guild):
            if self._unloaded:
                return "天梯正在重启，请稍后再试。"
            cfg = self.config.guild(guild)
            data = await cfg.all()
            pending = dict(data.get("pending") or {})
            if token is None:
                token = next(
                    (key for key, record in pending.items()
                     if int(record.get("challenger_id") or 0) == user_id), None
                )
                if token is None:
                    return "你没有等待应战的挑战。"
            if token not in pending:
                return "挑战已失效。"
            if int(pending[token].get("challenger_id") or 0) != user_id:
                return "只有发起者可以取消这条挑战。"
            record = pending.pop(token)
            await cfg.pending.set(pending)
            self._challenges.pop((guild.id, token), None)
        await self._end_invites(guild, data, "挑战已取消", [record])
        await self._refresh(guild)
        return "已取消你的挑战。"

    async def _wait_round(
        self, round_: ThrowRound, deadline: float
    ) -> Tuple[Dict[int, str], bool]:
        timeout = max(0, deadline - asyncio.get_running_loop().time())
        tasks = [asyncio.create_task(event.wait()) for event in round_.events.values()]
        try:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
        finally:
            for task in tasks:
                task.cancel()
        return dict(round_.choices), bool(pending)

    async def _play(
        self,
        guild: discord.Guild,
        match: dict,
        p1_interaction: discord.Interaction,
        p2_interaction: discord.Interaction,
    ) -> None:
        p1 = int(match["p1"])
        p2 = int(match["p2"])
        stake = int(match["stake"])
        token = match.get("token")
        loop = asyncio.get_running_loop()
        scores = {p1: 0, p2: 0}
        round_no = 1
        ties = 0
        round_ = ThrowRound((p1, p2))
        views = [
            self._throw_view(round_, p1, token),
            self._throw_view(round_, p2, token),
        ]
        try:
            # A select or first-response interaction shares the None message bucket with
            # every other view of its kind, so the accepter is deferred and both views
            # go through followups. A revenge start arrives with both responses done.
            if not p2_interaction.response.is_done():
                await p2_interaction.response.defer()
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not open the match")
            self._stop_views(views)
            if not self._unloaded:
                await self._cancel_match(guild, match, "无法联系双方，押注已退还。")
            return
        if not await self._match_live(guild, match):
            # A reload or a close owns the match now: never post or prompt for it.
            self._stop_views(views)
            return
        message = await self._post_match(guild, match)
        if message is not None:
            # Keep the handle: the stored id is only used when recovery has no live message.
            self._match_messages[token] = message
            await self._remember_message(guild, match, message.id)
            async with self._lock(guild):
                post_record = (await self.config.guild(guild).matches() or {}).get(token)
            if post_record is None or post_record.get("cancelled") or post_record.get("winner"):
                # The post landed after a reload or close: the text follows the record, so
                # a pending or failed refund is never called a refund.
                if post_record is not None and post_record.get("cancelled"):
                    if any(bool(flag) for flag in (post_record.get("charged") or [])):
                        text = "退还押注时找不到玩家，请联系管理员。"
                    else:
                        text = (
                            "对局因重启取消，押注已退回。"
                            if self._unloaded
                            else "对局因关闭天梯取消，押注已退回。"
                        )
                elif post_record is not None:
                    text = self._decided_text(post_record)
                else:
                    text = (
                        "对局因重启取消，押注已退回。"
                        if self._unloaded
                        else "对局因关闭天梯取消，押注已退回。"
                    )
                await self._edit_match_message(guild, post_record or match, text)
                self._match_messages.pop(token, None)
                self._stop_views(views)
                return
        # The deadline is fixed before the first view of the round is sent: Discord starts each
        # view's own timeout when it is stored, so waiting from after the send would end late.
        deadline = loop.time() + THROW_TIMEOUT
        try:
            if not await self._match_live(guild, match):
                self._stop_views(views)
                return
            handle = await p2_interaction.followup.send(
                f"请选择你的出拳（{int(THROW_TIMEOUT)} 秒内）：",
                view=views[1],
                ephemeral=True,
            )
            await self._ttl_ephemeral(p2_interaction, handle)
            if not await self._match_live(guild, match):
                self._stop_views(views)
                return
            handle = await p1_interaction.followup.send(
                f"请选择你的出拳（{int(THROW_TIMEOUT)} 秒内）：",
                view=views[0],
                ephemeral=True,
            )
            await self._ttl_ephemeral(p1_interaction, handle)
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not open the match")
            self._stop_views(views)
            if not self._unloaded:
                await self._cancel_match(guild, match, "无法联系双方，押注已退还。")
            return
        await self._refresh(guild)

        winner_id = 0
        result = ""
        while True:
            picks, timed_out = await self._wait_round(round_, deadline)
            for view in views:
                self._round_views.discard(view)
            if not await self._match_live(guild, match, loaded_only=False):
                self._stop_views(views)
                return
            if len(picks) < 2:
                if self._unloaded and (not picks or not timed_out):
                    # The unload cut the round short, or there is no winner to settle.
                    self._stop_views(views)
                    return
                if picks:
                    winner_id = next(iter(picks))
                    opponent_id = p2 if winner_id == p1 else p1
                    result = (
                        f"<@{winner_id}> 的对手超时，判胜"
                        f"（当时比分 {scores[winner_id]}:{scores[opponent_id]}）"
                    )
                else:
                    result = "双方超时，押注已退还。"
                break
            outcome = _decide(picks[p1], picks[p2])
            if outcome == "tie":
                ties += 1
                if ties >= MAX_TIES:
                    result = "连续平局，押注已退还。"
                    break
                if self._unloaded:
                    self._stop_views(views)
                    return
                await self._update_round(
                    guild, match, f"第 {round_no} 局平局，重新出拳。比分 {scores[p1]}:{scores[p2]}。"
                )
                round_ = ThrowRound((p1, p2))
                views = [
                    self._throw_view(round_, p1, token),
                    self._throw_view(round_, p2, token),
                ]
                deadline = loop.time() + THROW_TIMEOUT
                try:
                    if not await self._match_live(guild, match):
                        self._stop_views(views)
                        return
                    handle = await p2_interaction.followup.send(
                        "平局，重新出拳：", view=views[1], ephemeral=True
                    )
                    await self._ttl_ephemeral(p2_interaction, handle)
                    if not await self._match_live(guild, match):
                        self._stop_views(views)
                        return
                    handle = await p1_interaction.followup.send(
                        "平局，重新出拳：", view=views[0], ephemeral=True
                    )
                    await self._ttl_ephemeral(p1_interaction, handle)
                except discord.HTTPException:
                    log.exception("rpsarena: could not continue the match")
                    self._stop_views(views)
                    result = "无法联系双方，押注已退还。"
                    break
                continue
            ties = 0
            round_winner = p1 if outcome == "a" else p2
            round_loser = p2 if round_winner == p1 else p1
            scores[round_winner] += 1
            if scores[round_winner] >= 2:
                winner_id = round_winner
                result = (
                    f"<@{winner_id}> 以 {scores[winner_id]}:{scores[round_loser]} 战胜 "
                    f"<@{round_loser}>"
                )
                break
            if self._unloaded:
                # Not decided yet: the reloaded instance refunds this match.
                self._stop_views(views)
                return
            round_no += 1
            await self._update_round(
                guild,
                match,
                f"第 {round_no - 1} 局：<@{round_winner}> 胜，比分 "
                f"{scores[p1]}:{scores[p2]}。第 {round_no} 局进行中。",
            )
            round_ = ThrowRound((p1, p2))
            views = [
                self._throw_view(round_, p1, token),
                self._throw_view(round_, p2, token),
            ]
            deadline = loop.time() + THROW_TIMEOUT
            summary = {
                viewer: (
                    f"第 {round_no} 局。上一局你的 {picks[viewer]} "
                    f"{'战胜' if round_winner == viewer else '不敌'} 对方的 {picks[other]}，"
                    f"当前比分 你 {scores[viewer]}:{scores[other]} 对方。"
                )
                for viewer, other in ((p2, p1), (p1, p2))
            }
            try:
                if not await self._match_live(guild, match):
                    self._stop_views(views)
                    return
                handle = await p2_interaction.followup.send(
                    f"{summary[p2]} 请选择你的出拳（{int(THROW_TIMEOUT)} 秒内）：",
                    view=views[1],
                    ephemeral=True,
                )
                await self._ttl_ephemeral(p2_interaction, handle)
                if not await self._match_live(guild, match):
                    self._stop_views(views)
                    return
                handle = await p1_interaction.followup.send(
                    f"{summary[p1]} 请选择你的出拳（{int(THROW_TIMEOUT)} 秒内）：",
                    view=views[0],
                    ephemeral=True,
                )
                await self._ttl_ephemeral(p1_interaction, handle)
            except discord.HTTPException:
                log.exception("rpsarena: could not continue the match")
                self._stop_views(views)
                result = "无法联系双方，押注已退还。"
                break

        if not await self._match_live(guild, match, loaded_only=False):
            # The record was settled, refunded or cancelled by another path; settle nothing.
            self._stop_views(views)
            return
        if winner_id:
            # A decided match settles even after an unload: settlement and recovery share
            # the guild lock, so whichever reads the live record first decides it.
            await self._settle_match(guild, match, winner_id, stake, result)
            try:
                await self._send_result_popups(
                    guild, match, winner_id, p1_interaction, p2_interaction, result
                )
            except Exception:
                log.exception("rpsarena: could not send the result popups")
        elif self._unloaded:
            self._stop_views(views)
        else:
            await self._cancel_match(guild, match, result)

    def _bridge_season_over(self, data: dict) -> bool:
        end = int(data.get("season_end") or 0)
        return bool(end and end <= time.time())

    def _bridge_wait_text(self, record: dict) -> str:
        players = [int(player_id or 0) for player_id in (record.get("players") or [])]
        return (
            f"等待加入（{len(players)}/{BRIDGE_MAX_PLAYERS}）· "
            f"<t:{int(float(record.get('expires_at') or 0))}:R> 截止。"
        )

    def _bridge_abort_text(self, record: Optional[dict], cleared: bool) -> str:
        text = str((record or {}).get("text") or "断桥已取消，押注已退回。")
        if cleared:
            return text
        return text + " 退还押注时遇到问题，请联系管理员。"

    async def _bridge_live(
        self, guild: discord.Guild, token: str, *, loaded_only: bool = True
    ) -> bool:
        """A table may act only while its record is still a live playing table."""
        if loaded_only and self._unloaded:
            return False
        async with self._lock(guild):
            record = (await self.config.guild(guild).bridge_tables() or {}).get(token)
            return (
                record is not None
                and not record.get("cancelled")
                and record.get("state") == "playing"
            )

    def _bridge_quiet(self, token: str) -> None:
        """Stop every round and private pick view of a table that can no longer play."""
        self._bridge_rounds.pop(token, None)
        for view in list(self._round_views):
            if getattr(view, "token", None) != token:
                continue
            view.stop()
            for event in view.round.events.values():
                event.set()
            self._round_views.discard(view)

    def _bridge_forget(self, token: str) -> None:
        self._bridge_quiet(token)
        self._bridge_interactions.pop(token, None)
        self._bridge_messages.pop(token, None)
        view = self._bridge_card_views.pop(token, None)
        if view is not None:
            view.stop()

    def _bridge_card_view(self, record: dict):
        """A waiting card keeps one action view for the life of the table. Reuse
        it across edits so a failed edit cannot stop still-visible buttons, and
        stop it only when the table leaves the waiting state or is forgotten."""
        token = str(record.get("token") or "")
        if record.get("state") == "waiting" and not record.get("cancelled"):
            if token:
                view = self._bridge_card_views.get(token)
                if view is None or view.is_finished():
                    view = bridge.BridgeTableView(self, token)
                    self._bridge_card_views[token] = view
                return view
        previous = self._bridge_card_views.pop(token, None)
        if previous is not None:
            previous.stop()
        return None

    async def _post_bridge_card(
        self, guild: discord.Guild, record: dict, text: str
    ) -> Optional[discord.Message]:
        try:
            channel = self._panel_channel(guild, await self.config.guild(guild).all())
            if channel is None:
                return None
            currency = await bank.get_currency_name(guild)
            message = await channel.send(
                embed=bridge.table_embed(record, text, currency),
                view=self._bridge_card_view(record),
            )
            self._bridge_messages[record["token"]] = message
            if record.get("cancelled") or record.get("state") != "waiting":
                self._schedule_delete(message, guild)
            return message
        except Exception:
            log.exception(
                "rpsarena: could not post the bridge card in guild %s", guild.id
            )
            return None

    async def _edit_bridge_card(self, guild: discord.Guild, record: dict, text: str) -> None:
        try:
            message = self._bridge_messages.get(record.get("token"))
            if message is None:
                message_id = int(record.get("message_id") or 0)
                if not message_id:
                    return
                channel = self._panel_channel(guild, await self.config.guild(guild).all())
                if channel is None:
                    return
                message = await channel.fetch_message(message_id)
            currency = await bank.get_currency_name(guild)
            await message.edit(
                embed=bridge.table_embed(record, text, currency),
                view=self._bridge_card_view(record),
            )
            token = str(record.get("token") or "")
            if token and record.get("state") == "playing" and not record.get("cancelled"):
                # Defer deletion while the table is still playing.
                self._schedule_delete(message, guild, token)
            elif record.get("cancelled") or record.get("state") != "waiting":
                # Final card state: the TTL runs from this last edit.
                self._schedule_delete(message, guild)
        except Exception:
            log.exception(
                "rpsarena: could not edit the bridge card in guild %s", guild.id
            )

    async def _bridge_open(
        self,
        interaction: discord.Interaction,
        wait: int = BRIDGE_WAIT_DEFAULT,
        *,
        command: bool = False,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        minutes = int(wait)
        if not BRIDGE_WAIT_MIN <= minutes <= BRIDGE_WAIT_MAX:
            await self._reply(
                interaction,
                f"等待时间必须是 {BRIDGE_WAIT_MIN} 到 {BRIDGE_WAIT_MAX} 分钟。",
            )
            return
        cfg = self.config.guild(guild)
        reply = ""
        aborted = None
        token = ""
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                panel_id = (
                    int(data.get("message_id") or 0)
                    if command
                    else getattr(interaction.message, "id", 0)
                )
                if not await self._on_current_panel(
                    interaction, data, panel_id, command=command
                ):
                    return
                currency = await bank.get_currency_name(guild)
                if data.get("bridge_tables"):
                    reply = "已有断桥桌，请等待这一桌结束。"
                elif data.get("payouts"):
                    reply = "赛季奖励发放中，请稍后再开断桥桌。"
                elif self._bridge_season_over(data):
                    reply = "赛季结算中，请稍后再开断桥桌。"
                elif _bridge_busy(data, interaction.user.id):
                    reply = "你已有对局正在进行，无法开设断桥桌。"
                elif self._witch_busy(guild.id, interaction.user.id):
                    reply = "你正在毒桃宴上，先等这局结束。"
                elif self._revenge_busy(guild.id, interaction.user.id):
                    reply = "你有复仇申请正在等待回应，请先处理。"
                elif not await bank.can_spend(interaction.user, BRIDGE_TICKET):
                    reply = f"你的余额不足，需要 {BRIDGE_TICKET} {currency}。"
                else:
                    before = await bank.get_balance(interaction.user)
                    max_balance = await bank.get_max_balance(guild)
                    if max_balance and before + BRIDGE_TICKET > max_balance:
                        reply = f"门票超出了{currency}上限，无法开设断桥桌。"
                    elif self._unloaded:
                        reply = "天梯正在重启，请稍后再试。"
                    else:
                        token = secrets.token_hex(8)
                        now = time.time()
                        record = {
                            "token": token,
                            "stake": int(BRIDGE_TICKET),
                            "host_id": int(interaction.user.id),
                            "players": [int(interaction.user.id)],
                            "before": [int(before)],
                            "taking": [True],
                            "charged": [False],
                            "refunding": [False],
                            "created_at": now,
                            "expires_at": now + minutes * WAIT_UNIT,
                            "message_id": 0,
                            "state": "waiting",
                            "verdict": {},
                            "text": "",
                        }
                        tables = dict(data.get("bridge_tables") or {})
                        tables[token] = record
                        await cfg.bridge_tables.set(tables)
                        try:
                            await bank.withdraw_credits(
                                interaction.user, BRIDGE_TICKET
                            )
                        except Exception:
                            log.exception("rpsarena: bridge open withdrawal failed")
                            if await self._refund_charged(
                                guild, record, store="bridge_tables", only=[0]
                            ):
                                tables = dict(await cfg.bridge_tables() or {})
                                tables.pop(token, None)
                                await cfg.bridge_tables.set(tables)
                                reply = "扣款失败，断桥桌未创建。"
                            else:
                                aborted = await self._bridge_abort_locked(
                                    guild,
                                    token,
                                    "扣款失败，断桥桌已取消，押注待退还。",
                                )
                                reply = "扣款失败，断桥桌已取消，押注待退还。"
                        else:
                            tables = dict(await cfg.bridge_tables() or {})
                            current = tables.get(token)
                            if current is not None:
                                current = {
                                    **current,
                                    "charged": [True],
                                    "taking": [False],
                                }
                                tables[token] = current
                                await cfg.bridge_tables.set(tables)
                                record = current
                            self._bridge_interactions[token] = {
                                int(interaction.user.id): interaction
                            }
                            message = await self._post_bridge_card(
                                guild, record, self._bridge_wait_text(record)
                            )
                            if message is not None:
                                tables = dict(await cfg.bridge_tables() or {})
                                if token in tables:
                                    tables[token] = {
                                        **tables[token],
                                        "message_id": int(message.id),
                                    }
                                    await cfg.bridge_tables.set(tables)
                                record = {**record, "message_id": int(message.id)}
                            self._bridge_tasks[token] = asyncio.create_task(
                                self._bridge_expire(guild, token)
                            )
                            reply = "断桥桌已创建，等待其他玩家加入。"
        if aborted is not None:
            await self._edit_bridge_card(
                guild, aborted[0] or {}, self._bridge_abort_text(aborted[0], aborted[1])
            )
            if aborted[1]:
                self._bridge_forget(token)
        await self._reply(interaction, reply)

    async def _bridge_join(
        self, interaction: discord.Interaction, token: Optional[str] = None
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        cfg = self.config.guild(guild)
        reply = ""
        card = None
        cleared = False
        chosen_token = token or ""
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                tables = dict(data.get("bridge_tables") or {})
                if not int(data.get("message_id") or 0):
                    reply = "天梯尚未开启。"
                elif not tables:
                    reply = "当前没有断桥桌。"
                elif data.get("payouts"):
                    reply = "赛季奖励发放中，请稍后再加入。"
                elif self._bridge_season_over(data):
                    reply = "赛季结算中，请稍后再加入。"
                else:
                    chosen = token or next(iter(tables))
                    chosen_token = chosen
                    record = tables.get(chosen)
                    if record is None or record.get("cancelled"):
                        reply = "断桥桌已失效。"
                    elif record.get("state") != "waiting":
                        reply = "对局已开始，无法加入。"
                    elif int(interaction.user.id) in [
                        int(player_id or 0)
                        for player_id in (record.get("players") or [])
                    ]:
                        reply = "你已在这桌。"
                    elif len(record.get("players") or []) >= BRIDGE_MAX_PLAYERS:
                        reply = "断桥桌已满。"
                    elif _bridge_busy(data, interaction.user.id):
                        reply = "你已有对局正在进行，无法加入。"
                    elif self._witch_busy(guild.id, interaction.user.id):
                        reply = "你正在毒桃宴上，先等这局结束。"
                    elif self._revenge_busy(guild.id, interaction.user.id):
                        reply = "你有复仇申请正在等待回应，请先处理。"
                    elif not await bank.can_spend(interaction.user, BRIDGE_TICKET):
                        currency = await bank.get_currency_name(guild)
                        reply = f"你的余额不足，需要 {BRIDGE_TICKET} {currency}。"
                    else:
                        before = await bank.get_balance(interaction.user)
                        max_balance = await bank.get_max_balance(guild)
                        currency = await bank.get_currency_name(guild)
                        if max_balance and before + BRIDGE_TICKET > max_balance:
                            reply = f"门票超出了{currency}上限，无法加入。"
                        elif self._unloaded:
                            reply = "天梯正在重启，请稍后再试。"
                        else:
                            index = len(record.get("players") or [])
                            record = {
                                **record,
                                "players": list(record.get("players") or [])
                                + [int(interaction.user.id)],
                                "before": list(record.get("before") or []) + [int(before)],
                                "taking": list(record.get("taking") or []) + [True],
                                "charged": list(record.get("charged") or []) + [False],
                                "refunding": list(record.get("refunding") or []) + [False],
                            }
                            tables[chosen] = record
                            await cfg.bridge_tables.set(tables)
                            try:
                                await bank.withdraw_credits(
                                    interaction.user, BRIDGE_TICKET
                                )
                            except Exception:
                                log.exception("rpsarena: bridge join withdrawal failed")
                                if await self._refund_charged(
                                    guild,
                                    record,
                                    store="bridge_tables",
                                    only=[index],
                                ):
                                    tables = dict(await cfg.bridge_tables() or {})
                                    current = tables.get(chosen)
                                    if current is not None:
                                        players = list(current.get("players") or [])
                                        if index < len(players):
                                            players.pop(index)
                                        current = {
                                            **current,
                                            "players": players,
                                        }
                                        for key in (
                                            "before",
                                            "taking",
                                            "charged",
                                            "refunding",
                                        ):
                                            values = list(current.get(key) or [])
                                            if index < len(values):
                                                values.pop(index)
                                            current[key] = values
                                        tables[chosen] = current
                                        await cfg.bridge_tables.set(tables)
                                        card = (
                                            current,
                                            self._bridge_wait_text(current),
                                        )
                                    reply = "扣款失败，未能入座。"
                                else:
                                    record, cleared = await self._bridge_abort_locked(
                                        guild,
                                        chosen,
                                        "扣款失败，断桥已取消，押注待退还。",
                                    )
                                    card = (
                                        record or {},
                                        self._bridge_abort_text(record, cleared),
                                    )
                                    reply = (
                                        "扣款失败，断桥已取消，押注待退还。"
                                    )
                            else:
                                tables = dict(await cfg.bridge_tables() or {})
                                current = tables.get(chosen)
                                if current is not None:
                                    charged = list(current.get("charged") or [])
                                    taking = list(current.get("taking") or [])
                                    while len(charged) <= index:
                                        charged.append(False)
                                    while len(taking) <= index:
                                        taking.append(False)
                                    charged[index] = True
                                    taking[index] = False
                                    current = {
                                        **current,
                                        "charged": charged,
                                        "taking": taking,
                                    }
                                    tables[chosen] = current
                                    await cfg.bridge_tables.set(tables)
                                    record = current
                                self._bridge_interactions.setdefault(chosen, {})[
                                    int(interaction.user.id)
                                ] = interaction
                                players = [
                                    int(player_id or 0)
                                    for player_id in (record.get("players") or [])
                                ]
                                if len(players) >= BRIDGE_MAX_PLAYERS and (
                                    await self._bridge_start_locked(guild, chosen)
                                ):
                                    reply = "已加入，断桥对局开始。"
                                    card = (
                                        {**record, "state": "playing"},
                                        "断桥对局开始。",
                                    )
                                elif len(players) >= BRIDGE_MAX_PLAYERS:
                                    # The shared start path already aborted the
                                    # table and updated its card; do not claim a
                                    # refund that may still be retrying.
                                    reply = "断桥未能开始，请查看桌卡。"
                                else:
                                    reply = (
                                        f"已加入断桥桌（{len(players)}/{BRIDGE_MAX_PLAYERS}）。"
                                    )
                                    card = (record, self._bridge_wait_text(record))
        if card is not None:
            await self._edit_bridge_card(guild, card[0], card[1])
        if cleared:
            self._bridge_forget(chosen_token)
        await self._reply(interaction, reply)

    async def _bridge_leave(
        self, interaction: discord.Interaction, token: Optional[str] = None
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        cfg = self.config.guild(guild)
        reply = ""
        card = None
        cleared = False
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                tables = dict(data.get("bridge_tables") or {})
                chosen = token or next(iter(tables), None)
                record = tables.get(chosen) if chosen else None
                if record is None or record.get("cancelled"):
                    reply = "断桥桌已失效。"
                elif record.get("state") != "waiting":
                    reply = "对局已开始，无法离桌。"
                else:
                    players = [
                        int(player_id or 0)
                        for player_id in (record.get("players") or [])
                    ]
                    user_id = int(interaction.user.id)
                    if user_id not in players:
                        reply = "你不在这一桌。"
                    else:
                        index = players.index(user_id)
                        if await self._refund_charged(
                            guild,
                            record,
                            store="bridge_tables",
                            only=[index],
                        ):
                            tables = dict(await cfg.bridge_tables() or {})
                            current = tables.get(chosen)
                            if current is not None:
                                players = list(current.get("players") or [])
                                if index < len(players):
                                    players.pop(index)
                                current = {**current, "players": players}
                                for key in ("before", "taking", "charged", "refunding"):
                                    values = list(current.get(key) or [])
                                    if index < len(values):
                                        values.pop(index)
                                    current[key] = values
                                if players:
                                    if int(current.get("host_id") or 0) == user_id:
                                        current["host_id"] = int(players[0])
                                    tables[chosen] = current
                                    await cfg.bridge_tables.set(tables)
                                    card = (current, self._bridge_wait_text(current))
                                else:
                                    tables.pop(chosen, None)
                                    await cfg.bridge_tables.set(tables)
                                    cleared = True
                                    card = (
                                        {**current, "cancelled": True},
                                        "断桥桌已无玩家，桌已关闭。",
                                    )
                            reply = "已离桌，押注已退回。"
                        else:
                            record, cleared = await self._bridge_abort_locked(
                                guild,
                                chosen,
                                "离桌退款失败，断桥已取消，押注待退还。",
                            )
                            card = (
                                record or {},
                                self._bridge_abort_text(record, cleared),
                            )
                            reply = (
                                "退款失败，断桥已取消，请联系管理员。"
                                if not cleared
                                else "退款失败，断桥已取消，押注已退回。"
                            )
        if card is not None:
            await self._edit_bridge_card(guild, card[0], card[1])
        if cleared:
            self._bridge_forget(token or (card[0].get("token") if card else "") or "")
        await self._reply(interaction, reply)

    async def _bridge_cancel(
        self, interaction: discord.Interaction, token: Optional[str] = None
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        cfg = self.config.guild(guild)
        reply = ""
        card = None
        cleared = False
        chosen = token or ""
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                tables = dict(data.get("bridge_tables") or {})
                chosen = token or next(iter(tables), "")
                record = tables.get(chosen) if chosen else None
                if record is None or record.get("cancelled"):
                    reply = "断桥桌已失效。"
                elif int(record.get("host_id") or 0) != int(interaction.user.id):
                    reply = "只有房主可以取消断桥桌。"
                elif record.get("state") != "waiting":
                    reply = "对局已开始，无法取消。"
                else:
                    record, cleared = await self._bridge_abort_locked(
                        guild, chosen, "房主已取消断桥桌，押注已退回。"
                    )
                    card = (record or {}, self._bridge_abort_text(record, cleared))
                    reply = (
                        "已取消断桥桌，押注已退回。"
                        if cleared
                        else "取消失败，断桥桌已标记取消，押注待退还。"
                    )
        if card is not None:
            await self._edit_bridge_card(guild, card[0], card[1])
        if cleared:
            self._bridge_forget(chosen)
        await self._reply(interaction, reply)

    async def _bridge_start(
        self, interaction: discord.Interaction, token: Optional[str] = None
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        cfg = self.config.guild(guild)
        reply = ""
        card = None
        cleared = False
        chosen = token or ""
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                tables = dict(data.get("bridge_tables") or {})
                chosen = token or next(iter(tables), "")
                record = tables.get(chosen) if chosen else None
                if record is None or record.get("cancelled"):
                    reply = "断桥桌已失效。"
                elif int(record.get("host_id") or 0) != int(interaction.user.id):
                    reply = "只有房主可以开始对局。"
                elif record.get("state") != "waiting":
                    reply = "对局已开始。"
                elif len(record.get("players") or []) < BRIDGE_MIN_PLAYERS:
                    reply = f"至少需要 {BRIDGE_MIN_PLAYERS} 人才能开始。"
                elif await self._bridge_start_locked(guild, chosen):
                    reply = "断桥对局开始。"
                    card = ({**record, "state": "playing"}, "断桥对局开始。")
                else:
                    # Season and uncharged-seat aborts are handled by the
                    # shared start path, including a failed-refund card note.
                    reply = "断桥未能开始，请查看桌卡。"
        if card is not None:
            await self._edit_bridge_card(guild, card[0], card[1])
        if cleared:
            self._bridge_forget(chosen)
        await self._reply(interaction, reply)

    async def _bridge_start_locked(
        self, guild: discord.Guild, token: str
    ) -> bool:
        """The single start path for the eighth join, expiry and the host.
        The caller holds the guild lock. Returns False after aborting the whole
        table at a season boundary or when a seat has no proven charge."""
        cfg = self.config.guild(guild)
        tables = dict(await cfg.bridge_tables() or {})
        current = tables.get(token)
        if current is None or current.get("cancelled") or current.get("state") != "waiting":
            return False
        players = [int(player_id or 0) for player_id in (current.get("players") or [])]
        if len(players) < BRIDGE_MIN_PLAYERS:
            return False
        if not _bridge_seats_paid(current):
            # A seat without a proven charge cannot share a pot sized from the
            # whole table: refund every charged seat and drop the whole table.
            record, cleared = await self._bridge_abort_locked(
                guild, token, "有座位尚未完成扣款，断桥已取消，押注已退回。"
            )
            if record is not None:
                await self._edit_bridge_card(
                    guild, record, self._bridge_abort_text(record, cleared)
                )
            if cleared:
                self._bridge_forget(token)
            return False
        data = await cfg.all()
        if self._bridge_season_over(data):
            record, cleared = await self._bridge_abort_locked(
                guild, token, "赛季结算中，断桥已取消，押注已退回。"
            )
            if record is not None:
                await self._edit_bridge_card(
                    guild, record, self._bridge_abort_text(record, cleared)
                )
            if cleared:
                self._bridge_forget(token)
            return False
        tables[token] = {**current, "state": "playing", "text": "断桥对局进行中。"}
        await cfg.bridge_tables.set(tables)
        self._bridge_tasks[token] = asyncio.create_task(
            self._bridge_play(guild, token)
        )
        return True

    async def _bridge_expire(self, guild: discord.Guild, token: str) -> None:
        guild_id = guild.id
        try:
            cfg = self.config.guild(guild)
            data = await cfg.all()
            record = (data.get("bridge_tables") or {}).get(token)
            if record is None:
                return
            delay = float(record.get("expires_at") or 0) - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            aborted = None
            started = None
            async with self._lock(guild):
                data = await cfg.all()
                record = (data.get("bridge_tables") or {}).get(token)
                if (
                    record is None
                    or record.get("cancelled")
                    or record.get("state") != "waiting"
                ):
                    return
                if len(record.get("players") or []) >= BRIDGE_MIN_PLAYERS:
                    if await self._bridge_start_locked(guild, token):
                        started = record
                    else:
                        # The start path already aborted and edited the card.
                        return
                else:
                    reason = "等待人数不足，断桥已取消，押注已退回。"
                if started is None:
                    record, cleared = await self._bridge_abort_locked(
                        guild, token, reason
                    )
                    aborted = (record, cleared)
            if started is not None:
                # Clear the waiting buttons as soon as the table starts playing.
                await self._edit_bridge_card(
                    guild, {**started, "state": "playing"}, "断桥对局开始。"
                )
            elif aborted is not None:
                await self._edit_bridge_card(
                    guild,
                    aborted[0] or {},
                    self._bridge_abort_text(aborted[0], aborted[1]),
                )
                if aborted[1]:
                    self._bridge_forget(token)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpsarena: bridge expiry failed in guild %s", guild_id)
        finally:
            task = asyncio.current_task()
            if self._bridge_tasks.get(token) is task:
                self._bridge_tasks.pop(token, None)

    async def _bridge_play(self, guild: discord.Guild, token: str) -> None:
        cfg = self.config.guild(guild)
        try:
            async with self._lock(guild):
                data = await cfg.all()
                record = (data.get("bridge_tables") or {}).get(token)
                if (
                    record is None
                    or record.get("cancelled")
                    or record.get("state") != "playing"
                ):
                    return
                players = [
                    int(player_id or 0)
                    for player_id in (record.get("players") or [])
                ]
            if len(players) < BRIDGE_MIN_PLAYERS:
                return
            scores = {player_id: 0 for player_id in players}
            rounds = bridge.rounds_for(len(players))
            loop = asyncio.get_running_loop()
            for round_no in range(1, rounds + 1):
                if self._unloaded:
                    return
                if not await self._bridge_live(guild, token):
                    return
                bridges = bridge.table_size(len(players))
                values = bridge.shuffled_values(bridges)
                round_ = ThrowRound(tuple(players))
                round_.number = round_no
                round_.bridges = bridges
                round_.values = values
                self._bridge_rounds[token] = round_
                deadline = loop.time() + float(BRIDGE_ROUND_TIMEOUT)
                views = []
                timeout = int(BRIDGE_ROUND_TIMEOUT)
                for player_id in players:
                    view = bridge.BridgePickView(
                        self, token, round_no, player_id, values
                    )
                    view.round = round_
                    views.append(view)
                    self._round_views.add(view)
                    handle = self._bridge_interactions.get(token, {}).get(player_id)
                    if handle is None:
                        continue
                    try:
                        sent = await handle.followup.send(
                            f"第 {round_no}/{rounds} 轮选桥（{timeout} 秒内）：",
                            view=view,
                            ephemeral=True,
                        )
                        await self._ttl_ephemeral(handle, sent)
                    except Exception:
                        log.exception(
                            "rpsarena: could not prompt bridge player %s in guild %s",
                            player_id,
                            guild.id,
                        )
                picks, _timed_out = await self._wait_round(round_, deadline)
                self._stop_views(views)
                self._bridge_rounds.pop(token, None)
                if self._unloaded:
                    return
                if not await self._bridge_live(guild, token):
                    return
                points = bridge.round_points(picks, values)
                for player_id in players:
                    scores[player_id] += int(points.get(player_id) or 0)
                text = self._bridge_round_text(
                    round_no, rounds, players, picks, values, scores
                )
                await self._post_bridge_round(guild, round_no, rounds, text)
            if self._unloaded:
                return
            if not await self._bridge_live(guild, token):
                return
            await self._bridge_settle(guild, token, scores)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpsarena: bridge table crashed in guild %s", guild.id)
            if not self._unloaded:
                await self._bridge_abort(guild, token, "断桥异常，押注已退回。")
        finally:
            self._bridge_rounds.pop(token, None)
            task = asyncio.current_task()
            if self._bridge_tasks.get(token) is task:
                self._bridge_tasks.pop(token, None)

    def _bridge_round_text(
        self,
        round_no: int,
        rounds: int,
        players: List[int],
        picks: Dict[int, int],
        values: List[int],
        scores: Dict[int, int],
    ) -> str:
        lines = [f"第 {round_no}/{rounds} 轮揭晓。"]
        for bridge_no in sorted(set(picks.values())):
            pickers = [
                player_id for player_id, own in picks.items() if own == bridge_no
            ]
            if not 1 <= bridge_no <= len(values):
                continue
            value = values[bridge_no - 1]
            if len(pickers) == 1:
                lines.append(
                    f"{bridge_no} 号桥（{value} 分）：<@{pickers[0]}> 独得 {value} 分。"
                )
            else:
                names = "、".join(f"<@{player_id}>" for player_id in pickers)
                lines.append(f"{bridge_no} 号桥：{names} 同桥，全部坍塌。")
        missing = [player_id for player_id in players if player_id not in picks]
        if missing:
            lines.append("未选：" + "、".join(f"<@{player_id}>" for player_id in missing))
        lines.append(
            "积分：" + "，".join(f"<@{player_id}> {scores[player_id]}" for player_id in players)
        )
        return "\n".join(lines)

    async def _post_bridge_round(
        self, guild: discord.Guild, round_no: int, rounds: int, text: str
    ) -> None:
        """A round reveal is its own public message; the opening table card keeps
        only the table state."""
        try:
            channel = self._panel_channel(guild, await self.config.guild(guild).all())
            if channel is None:
                return
            message = await channel.send(
                embed=discord.Embed(
                    title=f"断桥 · 第 {round_no}/{rounds} 轮",
                    description=text,
                    color=discord.Color.gold(),
                )
            )
            # Round cards are one-shot announcements, like the RPS result card.
            self._schedule_delete(message, guild)
        except Exception:
            log.exception(
                "rpsarena: could not post a bridge round in guild %s", guild.id
            )

    async def _post_bridge_final(
        self, guild: discord.Guild, record: dict, text: str
    ) -> bool:
        view = None
        try:
            channel = self._panel_channel(guild, await self.config.guild(guild).all())
            if channel is None:
                return False
            players = [
                int(player_id or 0)
                for player_id in (
                    record.get("players")
                    or (record.get("verdict") or {}).get("players")
                    or []
                )
            ]
            if players:
                view = self._track_view(bridge.BridgeRematchView(self, players))
            embed = discord.Embed(
                title="断桥 · 结算",
                description=text,
                color=discord.Color.gold(),
            )
            if players:
                embed.add_field(
                    name="原桌玩家",
                    value="、".join(f"<@{player_id}>" for player_id in players),
                    inline=False,
                )
            message = await channel.send(embed=embed, view=view)
            self._schedule_delete(message, guild)
            return True
        except Exception:
            if view is not None:
                self._temp_views.discard(view)
                view.stop()
            log.exception(
                "rpsarena: could not post the bridge settlement in guild %s", guild.id
            )
            return False

    async def _bridge_rematch(self, interaction: discord.Interaction) -> None:
        await self._bridge_open(interaction, BRIDGE_WAIT_DEFAULT, command=True)

    async def _bridge_picked(
        self,
        interaction: discord.Interaction,
        token: str,
        round_no: int,
        player_id: int,
        bridge_no: int,
    ) -> str:
        """Validate one secret pick under the guild lock. Returns an error text
        or an empty string. Nothing is persisted."""
        guild = interaction.guild
        if guild is None:
            return "只能在服务器中使用。"
        if int(interaction.user.id) != int(player_id):
            return "这不是你的选桥面板。"
        async with self._lock(guild):
            if self._unloaded:
                return "天梯正在重启，请稍后再试。"
            record = (await self.config.guild(guild).bridge_tables() or {}).get(token)
            if (
                record is None
                or record.get("cancelled")
                or record.get("state") != "playing"
            ):
                return "这桌已结束。"
            players = [
                int(player_id or 0) for player_id in (record.get("players") or [])
            ]
            if int(interaction.user.id) not in players:
                return "你不在这一桌。"
            round_ = self._bridge_rounds.get(token)
            if round_ is None or int(getattr(round_, "number", 0)) != int(round_no):
                return "本轮已结束。"
            bridges = int(getattr(round_, "bridges", 0) or 0)
            if not 1 <= int(bridge_no) <= bridges:
                return "没有这座桥。"
            if not round_.pick(int(interaction.user.id), int(bridge_no)):
                return "你已经选过了。"
            return ""

    async def _bridge_settle(
        self, guild: discord.Guild, token: str, scores: Dict[int, int]
    ) -> None:
        cfg = self.config.guild(guild)
        outcome = None
        async with self._lock(guild):
            data = await cfg.all()
            record = (data.get("bridge_tables") or {}).get(token)
            if (
                record is None
                or record.get("cancelled")
                or record.get("verdict")
                or record.get("state") != "playing"
            ):
                return
            players = [int(player_id or 0) for player_id in (record.get("players") or [])]
            if not players:
                return
            if not _bridge_seats_paid(record):
                # The pot is stake * seats, so an uncharged seat is never paid
                # out of it; refund every charged seat and settle nothing.
                record, cleared = await self._bridge_abort_locked(
                    guild, token, "有座位尚未完成扣款，断桥已取消，押注已退回。"
                )
                outcome = {
                    "token": token,
                    "record": record,
                    "text": str((record or {}).get("text") or ""),
                    "cleared": cleared,
                    "failed": not cleared,
                }
            else:
                score_list = [int(scores.get(player_id) or 0) for player_id in players]
                total = int(record.get("stake") or 0) * len(players)
                if sum(score_list) <= 0:
                    record, cleared = await self._bridge_abort_locked(
                        guild, token, "全场 0 分，押注已退回。"
                    )
                    outcome = {
                        "token": token,
                        "record": record,
                        "text": str((record or {}).get("text") or ""),
                        "cleared": cleared,
                        "failed": not cleared,
                    }
                else:
                    # A table decided after the boundary but before the
                    # settlement already belongs to the next season, exactly
                    # like a match decided there.
                    now = time.time()
                    season = _live_season(
                        int(data.get("season") or 0),
                        int(data.get("season_end") or 0),
                        now,
                    )
                    seats = []
                    base = {}
                    for player_id in players:
                        member_data = await self.config.member_from_ids(
                            guild.id, player_id
                        ).all()
                        # The ladder record as it stands before the table. When
                        # the table was decided after the boundary, the closing
                        # season ranks on this record and not on what the table
                        # writes.
                        base[str(player_id)] = {
                            key: int(member_data.get(key) or 0)
                            for key in ("rating", "games", "wins", "losses", "season")
                        }
                        rating = int(member_data.get("rating") or 0)
                        wins = int(member_data.get("wins") or 0)
                        losses = int(member_data.get("losses") or 0)
                        if int(member_data.get("season") or 0) != season:
                            rating = START_RATING
                            wins = 0
                            losses = 0
                        seats.append(
                            (rating, _games_played(member_data, season), wins, losses)
                        )
                    new_ratings = bridge.elo_ratings(
                        [rating for rating, _games, _wins, _losses in seats], score_list
                    )
                    currency = await bank.get_currency_name(guild)
                    before = [
                        await bank.get_balance(_bank_member(guild, player_id))
                        for player_id in players
                    ]
                    entries, fee, leftover = bridge.payout_entries(
                        players, score_list, total, before
                    )
                    ratings_map = {}
                    for seat, player_id in enumerate(players):
                        ratings_map[str(player_id)] = {
                            "rating": int(new_ratings[seat]),
                            "games": int(seats[seat][1]) + 1,
                            "wins": int(seats[seat][2]),
                            "losses": int(seats[seat][3]),
                        }
                    text = self._bridge_final_text(entries, fee, leftover, currency)
                    verdict = {
                        "players": players,
                        # Where the table belongs was decided the moment the
                        # result came out: the season it was rated for and the
                        # day it landed on. The commit replays these two stamps
                        # without looking at the clock, so a payout retried
                        # after the boundary or the next day leaves the table
                        # where it was decided.
                        "season": season,
                        "day": _beijing_day(now),
                        "ratings": ratings_map,
                        # The pre-table record: the closing season's snapshot
                        # when the table belongs to the next season. Every seat
                        # is photographed from here, so the snapshot is the
                        # same for a seat an interrupted attempt had already
                        # written.
                        "base": base,
                        "payouts": entries,
                        "fee": int(fee),
                        "leftover": int(leftover),
                        "text": text,
                        "at": now,
                    }
                    record = {
                        **record,
                        "state": "settled",
                        "verdict": verdict,
                        "text": text,
                        "committed": False,
                    }
                    tables = dict(data.get("bridge_tables") or {})
                    tables[token] = record
                    await cfg.bridge_tables.set(tables)
                    outcome = await self._bridge_commit_locked(guild, token)
            if outcome is not None:
                await self._finish_bridge_outcome(guild, outcome)

    def _bridge_final_text(
        self, entries: List[dict], fee: int, leftover: int, currency: str
    ) -> str:
        lines = ["断桥结束。"]
        for entry in entries:
            lines.append(
                f"{int(entry.get('rank') or 0)} 名 <@{int(entry.get('id') or 0)}> "
                f"获得 {int(entry.get('amount') or 0)} {currency}"
            )
        if not entries:
            lines.append("无人得分。")
        tail = f"{fee} {currency} 手续费"
        if leftover:
            tail += f"与 {leftover} {currency} 余数"
        lines.append(tail + "进入奖池。")
        return "\n".join(lines)

    async def _finish_bridge_outcome(
        self, guild: discord.Guild, outcome: dict
    ) -> None:
        """Deliver a table's last state once: a settled table gets its own
        settlement panel with 再来一局, while an aborted table just closes its
        waiting card. The caller holds the guild lock so delivery and removing
        the stored table stay atomic."""
        text = str(outcome.get("text") or "")
        token = str(outcome.get("token") or "")
        record = outcome.get("record") or {"token": token}
        if outcome.get("failed"):
            if record.get("verdict"):
                text += " 奖金发放失败，将在下次启动时补发。"
            else:
                text += " 押注暂时无法退还，请联系管理员。"
        settled = bool(record.get("verdict") and outcome.get("cleared"))
        if settled:
            posted = await self._post_bridge_final(guild, record, text)
            await self._edit_bridge_card(
                guild, record, "断桥已结束，结算见下方。" if posted else text
            )
        else:
            await self._edit_bridge_card(guild, record, text)
        if outcome.get("cleared"):
            if settled:
                await self._bridge_drop_verdict(guild, token)
            self._bridge_forget(token)

    async def _bridge_drop_verdict(self, guild: discord.Guild, token: str) -> None:
        """A settled table stays stored until its final panel was attempted;
        dropping it here closes the crash window between payout and delivery."""
        if not token:
            return
        cfg = self.config.guild(guild)
        tables = dict(await cfg.bridge_tables() or {})
        current = tables.get(token)
        if current is not None and current.get("verdict"):
            tables.pop(token, None)
            await cfg.bridge_tables.set(tables)

    async def _bridge_commit_locked(
        self, guild: discord.Guild, token: str
    ) -> dict:
        """Finish a table whose verdict is already written: replay the member
        values exactly where the verdict says the table belongs, commit the fee
        and the payout rows once, and pay them. A committed table only owes its
        payout. A cleared table stays stored until _finish_bridge_outcome
        attempted its settlement panel. The caller holds the guild lock."""
        cfg = self.config.guild(guild)
        tables = dict(await cfg.bridge_tables() or {})
        record = tables.get(token)
        if record is None:
            return {
                "token": token,
                "record": None,
                "text": "",
                "cleared": True,
                "failed": False,
            }
        verdict = record.get("verdict") or {}
        if not verdict:
            return {
                "token": token,
                "record": record,
                "text": str(record.get("text") or ""),
                "cleared": False,
                "failed": True,
            }
        text = str(record.get("text") or verdict.get("text") or "")
        if record.get("committed"):
            # The commit write landed: every member value is final and only the
            # payout can still be owed. A retry replays nothing, whatever the
            # clock says by then.
            return await self._bridge_pay_locked(guild, token, record, text)
        # The season number only moves when the settlement lands, so a table
        # decided after the boundary but before it already belongs to the next
        # season, exactly like a match decided there.
        closing = int(await cfg.season() or 0)
        rewritten = False
        if verdict.get("day"):
            # The verdict carries the season it was rated for and the day it was
            # decided on: the commit lands the table exactly there, whenever it
            # runs. Its rows were rated for that season when the result came out.
            season = int(verdict.get("season") or 0)
            today = int(verdict.get("day") or 0)
        else:
            # A verdict from before these stamps is settled by the clock. When
            # the commit lands in another season than the verdict was rated for
            # (interrupted before the boundary, committed after it), the table
            # lands as the new season's first game on the starting ratings: a
            # verdict that old cannot be rated again, so it counts the games
            # only, and the closing season's counters are dropped.
            today = _beijing_day(time.time())
            season = _live_season(closing, int(await cfg.season_end() or 0))
            if season != closing and int(verdict.get("season") or 0) != season:
                verdict["season"] = season
                for member_id, row in (verdict.get("ratings") or {}).items():
                    verdict["ratings"][member_id] = {
                        **row,
                        "rating": START_RATING,
                        "games": 1 if int(row.get("games") or 0) else 0,
                        "wins": 0,
                        "losses": 0,
                    }
                rewritten = True
        season_due = season != closing
        # Pass 1 computes every member's effective row. The row holds the absolute
        # values as of the verdict, but only a member already written on the day
        # the table was decided may keep them: otherwise the replay would
        # resurface an earlier day's counters, so the stale base is cut and this
        # table lands as the day's first game (a bridge table adds exactly one
        # game and never a win or a loss). The cut values are rewritten into
        # the verdict row itself.
        # No ordering check is needed: while the table stays stored, _player_busy
        # locks every seat out of any other match, and the entry points refuse new
        # games after the boundary, so a retry only sees a record as of the
        # verdict day or older.
        final_map = dict(await cfg.season_final() or {})
        base = verdict.get("base") or {}
        rows = {}
        snapshot = {}
        trimmed = False
        for member_id, row in (verdict.get("ratings") or {}).items():
            member_data = await self.config.member_from_ids(guild.id, int(member_id)).all()
            member_day = int(member_data.get("stat_day") or 0)
            if member_day == today:
                games = int(row.get("games") or 0)
                wins = int(row.get("wins") or 0)
                losses = int(row.get("losses") or 0)
            else:
                games = 1 if int(row.get("games") or 0) else 0
                wins = 0
                losses = 0
                verdict["ratings"][member_id] = {
                    **row,
                    "games": games,
                    "wins": wins,
                    "losses": losses,
                }
                trimmed = True
            rows[member_id] = {
                "games": games,
                "wins": wins,
                "losses": losses,
                "cut": member_day != today,
            }
            if season_due and str(member_id) not in final_map:
                # The pre-boundary record is what the closing season must rank
                # on; this table's own result stays in the new season's data.
                # It is the record the verdict kept from before the table, so
                # every seat is photographed the same way even when an earlier
                # attempt had already written some of them. The snapshot keeps
                # the record's own season stamp, so a member who never played
                # the closing season (an older season's stamp, or a fresh 0) is
                # photographed as the non-participant they were before midnight
                # instead of being enrolled by this table.
                before = base.get(str(member_id))
                if before is None and member_day != today:
                    # A verdict from before the record was kept still finds the
                    # member's record untouched by the table.
                    before = member_data
                if before is not None:
                    snapshot[str(member_id)] = {
                        "rating": int(before.get("rating") or 0),
                        "games": _games_played(before, closing),
                        "wins": int(before.get("wins") or 0),
                        "losses": int(before.get("losses") or 0),
                        "season": int(before.get("season") or 0),
                    }
        # Persist the rewritten rows before any member key is touched: pass 2
        # replays exactly these values, so a commit interrupted anywhere (payout
        # left unpaid, process killed mid-writes) re-reads the same absolute
        # rows on retry and the day cut stays idempotent.
        if trimmed or rewritten:
            tables = dict(await cfg.bridge_tables() or {})
            if tables.get(token) is not None:
                tables[token] = {**tables[token], "verdict": verdict}
                await cfg.bridge_tables.set(tables)
        if snapshot:
            final_map.update(snapshot)
            await cfg.season_final.set(final_map)
        # Pass 2 applies the effective rows computed above.
        for member_id, row in rows.items():
            member_cfg = self.config.member_from_ids(guild.id, int(member_id))
            await member_cfg.rating.set(
                int(verdict["ratings"][member_id].get("rating") or 0)
            )
            await member_cfg.games.set(row["games"])
            await member_cfg.wins.set(row["wins"])
            await member_cfg.losses.set(row["losses"])
            await member_cfg.season.set(season)
            if row["cut"]:
                await member_cfg.stat_day.set(today)
        fresh = await cfg.all()
        current = (fresh.get("bridge_tables") or {}).get(token)
        if current is None:
            return {
                "token": token,
                "record": record,
                "text": text,
                "cleared": True,
                "failed": False,
            }
        fresh_tables = dict(fresh.get("bridge_tables") or {})
        fresh_tables[token] = {**current, "committed": True}
        # One write carries the fee, the payout rows and the committed mark,
        # so a retry can never add the fee or the rows a second time.
        await cfg.set(
            {
                **fresh,
                "pool": int(fresh.get("pool") or 0)
                + int(verdict.get("fee") or 0)
                + int(verdict.get("leftover") or 0),
                "payouts": list(fresh.get("payouts") or [])
                + [dict(entry) for entry in (verdict.get("payouts") or [])],
                "bridge_tables": fresh_tables,
            }
        )
        return await self._bridge_pay_locked(guild, token, record, text)

    async def _bridge_pay_locked(
        self, guild: discord.Guild, token: str, record: dict, text: str
    ) -> dict:
        """Pay the ledger a committed table's rows were appended to, and return
        the table's outcome. The caller holds the guild lock."""
        cfg = self.config.guild(guild)
        fresh = await cfg.all()
        # Always pay the current ledger, never a copy held by this table.
        _paid, _codes, notes, cleared = await self._pay_payouts(
            guild, fresh.get("payouts") or []
        )
        for note in notes:
            if note not in text:
                text += "\n" + note
        if notes:
            fresh_tables = dict(await cfg.bridge_tables() or {})
            current = fresh_tables.get(token)
            if current is not None:
                record = {**current, "text": text}
                fresh_tables[token] = record
                await cfg.bridge_tables.set(fresh_tables)
        if cleared:
            # Keep the paid table until its settlement panel was delivered so a
            # crash right here is finished by recovery instead of losing it.
            fresh_tables = dict(await cfg.bridge_tables() or {})
            current = fresh_tables.get(token)
            if current is not None:
                record = {**current, "text": text}
                fresh_tables[token] = record
                await cfg.bridge_tables.set(fresh_tables)
        return {
            "token": token,
            "record": record,
            "text": text,
            "cleared": bool(cleared),
            "failed": not cleared,
        }

    async def _bridge_abort_locked(
        self, guild: discord.Guild, token: str, reason: str
    ) -> Tuple[Optional[dict], bool]:
        """Mark a not-settled table cancelled, refund every charged seat and only
        pop the record after the refund cleared. A settled table is never
        refunded here; it is left for the payout retry."""
        cfg = self.config.guild(guild)
        tables = dict(await cfg.bridge_tables() or {})
        record = tables.get(token)
        if record is None:
            return None, True
        if record.get("verdict"):
            return record, False
        record = {**record, "cancelled": True, "text": reason}
        tables[token] = record
        await cfg.bridge_tables.set(tables)
        if await self._refund_charged(guild, record, store="bridge_tables"):
            tables = dict(await cfg.bridge_tables() or {})
            tables.pop(token, None)
            await cfg.bridge_tables.set(tables)
            return record, True
        return record, False

    async def _bridge_abort(
        self, guild: discord.Guild, token: str, reason: str
    ) -> bool:
        async with self._lock(guild):
            record, cleared = await self._bridge_abort_locked(guild, token, reason)
        if record is not None:
            if record.get("verdict"):
                # A settlement that failed after its verdict is never refunded;
                # recovery finishes it on the next attempt.
                text = str(record.get("verdict", {}).get("text") or record.get("text") or "")
            else:
                text = self._bridge_abort_text(record, cleared)
            await self._edit_bridge_card(guild, record, text)
        if cleared:
            self._bridge_forget(token)
        return cleared

    async def _bridge_recover_guild(self, guild: discord.Guild) -> None:
        """A verdict table finishes settlement; every other table refunds.
        A refund that fails keeps its record for the next attempt."""
        cfg = self.config.guild(guild)
        outcomes = []
        async with self._lock(guild):
            tables = dict(await cfg.bridge_tables() or {})
            for token, record in list(tables.items()):
                if record.get("verdict"):
                    outcomes.append(await self._bridge_commit_locked(guild, token))
                    continue
                reason = "断桥因重启取消，押注已退回。"
                if record.get("cancelled"):
                    reason = str(record.get("text") or reason)
                record, cleared = await self._bridge_abort_locked(
                    guild, token, reason
                )
                outcomes.append(
                    {
                        "token": token,
                        "record": record,
                        "text": reason,
                        "cleared": bool(cleared),
                        "failed": not cleared,
                    }
                )
            for outcome in outcomes:
                await self._finish_bridge_outcome(guild, outcome)
        await self._refresh(guild)

    async def _bridge_tick_recover(self, guild: discord.Guild) -> None:
        """On the season timer: finish verdict tables and retry an already
        cancelled table's refund. A live waiting/playing table is never
        cancelled by the timer; the season settlement waits for it."""
        cfg = self.config.guild(guild)
        outcomes = []
        async with self._lock(guild):
            for token, record in list((await cfg.bridge_tables() or {}).items()):
                if record.get("verdict"):
                    outcomes.append(await self._bridge_commit_locked(guild, token))
                    continue
                if not record.get("cancelled"):
                    continue
                reason = str(record.get("text") or "断桥已取消，押注已退回。")
                record, cleared = await self._bridge_abort_locked(
                    guild, token, reason
                )
                outcomes.append(
                    {
                        "token": token,
                        "record": record,
                        "text": reason,
                        "cleared": bool(cleared),
                        "failed": not cleared,
                    }
                )
            for outcome in outcomes:
                await self._finish_bridge_outcome(guild, outcome)
        if outcomes:
            await self._refresh(guild)

    async def _send_result_popups(
        self,
        guild: discord.Guild,
        match: dict,
        winner_id: int,
        p1_interaction: discord.Interaction,
        p2_interaction: discord.Interaction,
        result_text: str,
    ) -> None:
        """One ephemeral popup per player right after a decided match. Both show the
        current rank, balance and rating as small text; only the loser's 复仇 button
        is live. Sent from the two live match interactions, which are fresh enough."""
        p1 = int(match["p1"])
        p2 = int(match["p2"])
        loser_id = p2 if winner_id == p1 else p1
        stake = int(match["stake"])
        cfg = self.config.guild(guild)
        # A match that landed after the boundary is already the next season's
        # result: the rank and rating shown are that season's.
        season = _live_season(
            int(await cfg.season() or 0), int(await cfg.season_end() or 0)
        )
        # Normalize at the boundary: the member keys' type depends on the driver.
        raw_members = await self.config.all_members(guild)
        members = {int(member_id): data for member_id, data in raw_members.items()}
        rank = {
            member_id: index + 1
            for index, (member_id, *_rest) in enumerate(_standings(members, season))
        }

        def rating_of(player_id: int) -> int:
            data = members.get(player_id) or {}
            value = int(data.get("rating") or 0)
            return value if int(data.get("season") or 0) == season else START_RATING

        currency = await bank.get_currency_name(guild)
        can_revenge = not self._unloaded and await bank.can_spend(
            _bank_member(guild, loser_id), stake
        )
        lines = []
        for player_id in (winner_id, loser_id):
            value = rating_of(player_id)
            place = rank.get(player_id)
            place_text = f"#{place}" if place else "未上榜"
            balance = await bank.get_balance(_bank_member(guild, player_id))
            lines.append(
                f"<@{player_id}>  排名 {place_text} · 剩余 {balance} {currency}"
                f" · 积分 {value}（{_tier(value)}）"
            )
        embed = discord.Embed(
            title="对局结束", color=discord.Color.gold(), description=result_text
        )
        embed.add_field(name="当前状态", value="\n".join(lines), inline=False)
        if self._unloaded:
            embed.set_footer(text="天梯正在重启，复仇暂不可用。")
        elif can_revenge:
            embed.set_footer(
                text=f"{int(REVENGE_TIMEOUT)} 秒内败方可发起复仇，接受后立即以原押注再战一局。"
            )
        else:
            embed.set_footer(text=f"败方余额不足 {stake} {currency}，无法发起复仇。")
        key = (guild.id, loser_id)
        winner_side = p1_interaction if winner_id == p1 else p2_interaction
        for viewer_id in (winner_id, loser_id):
            side = p1_interaction if viewer_id == p1 else p2_interaction
            # Every popup owns its embed copy: revenge notes mutate view.embed in
            # place, and a shared instance would leak the loser's private notes
            # into the winner's message on any later re-edit.
            viewer_embed = embed.copy()
            view = ResultView(
                self,
                key,
                loser_id,
                winner_id,
                stake,
                viewer_id,
                can_revenge,
                winner_side,
            )
            self._revenge_views.add(view)
            try:
                handle = await side.followup.send(
                    embed=viewer_embed, view=view, ephemeral=True
                )
            except (discord.HTTPException, discord.InteractionResponded):
                log.warning(
                    "rpsarena: could not send the result popup to %s in guild %s",
                    viewer_id,
                    guild.id,
                )
                self._revenge_views.discard(view)
                continue
            view.message = handle
            view.embed = viewer_embed
            # The popup can flip into its cancel form as late as REVENGE_TIMEOUT
            # from now and the offer then lives another one; a clearing policy
            # shorter than both windows must not sweep the button mid-offer.
            await self._ttl_ephemeral(
                side, handle, ttl=self._popup_ttl(await self._guild_ttl(guild))
            )

    async def _revenge_expire(self, guild: discord.Guild, key: Tuple[int, int]) -> None:
        try:
            await asyncio.sleep(REVENGE_TIMEOUT)
            # Contract: this check-and-flip block must stay await-free. The accept
            # path claims an offer synchronously under the guild lock; an await in
            # here would let a late expiry race that claim.
            offer = self._revenges.get(key)
            if offer is None or offer.get("status") != "offered":
                return
            # Settle the state synchronously and detach every reference, but never
            # cancel this task itself: _retire_offer would cancel the very coroutine
            # that is about to notify the loser, and the note would never be sent.
            offer["status"] = "expired"
            if self._revenges.get(key) is offer:
                self._revenges.pop(key, None)
            offer.pop("expire_task", None)
            await self._retire_dialog(offer.get("response_view"))
            self._discard_view(offer.get("result_view"))
            await self._revenge_note(guild, offer, "对方未回应，复仇申请已过期。")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpsarena: revenge expiry failed")

    async def _revenge_clicked(
        self, interaction: discord.Interaction, view: ResultView
    ) -> Optional[str]:
        """The loser pressed 复仇. Register an in-memory offer (no money has moved yet)
        and hand the winner a live accept/decline dialog. Returns the offer id so the
        pressed button can flip into 取消复仇 — or None when nothing went out, in
        which case the popup is spent. A racing double press reuses the live offer's
        id so the button still ends up in its cancel form."""
        guild = interaction.guild
        if guild is None:
            return None
        key = view.key
        offer = self._revenges.get(key)
        if offer is not None:
            # A double press raced the edit; the request is already out. Only the
            # popup that sent the offer may adopt its id: with two matches ending
            # in quick succession, another popup of the same loser must not flip
            # into a cancel button bound to someone else's offer.
            if offer.get("result_view") is view:
                return offer.get("id")
            return None
        cfg = self.config.guild(guild)
        error = ""
        async with self._lock(guild):
            offer = self._revenges.get(key)
            if offer is not None:
                if offer.get("result_view") is view:
                    return offer.get("id")
                return None
            if self._unloaded:
                error = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                if not int(data.get("message_id") or 0):
                    error = "天梯尚未开启。"
                elif _player_busy(
                    data, view.loser_id
                ) or _player_busy(data, view.winner_id):
                    error = "双方中已有人进入对局，无法发起复仇。"
                elif self._witch_busy(
                    guild.id, view.loser_id
                ) or self._witch_busy(guild.id, view.winner_id):
                    error = "双方中已有人正在毒桃宴上，无法发起复仇。"
                elif any(
                    int(record.get("challenger_id") or 0)
                    in (view.loser_id, view.winner_id)
                    for record in (data.get("pending") or {}).values()
                ):
                    error = "双方中已有人挂出了挑战，请先处理。"
                elif self._revenge_busy(guild.id, view.loser_id) or self._revenge_busy(
                    guild.id, view.winner_id
                ):
                    error = "已有复仇申请等待回应。"
                elif int(data.get("season_end") or 0) and int(data["season_end"]) <= time.time():
                    error = "赛季结算中，请稍后再战。"
                elif not await bank.can_spend(
                    _bank_member(guild, view.loser_id), view.stake
                ):
                    currency = await bank.get_currency_name(guild)
                    error = f"你的余额不足，需要 {view.stake} {currency}。"
            if error:
                handle = await interaction.followup.send(error, ephemeral=True)
                await self._ttl_ephemeral(interaction, handle)
                return None
            offer_id = secrets.token_hex(8)
            response_view = RevengeResponseView(self, key, offer_id, view.winner_id)
            offer = {
                "id": offer_id,
                "loser_id": view.loser_id,
                "winner_id": view.winner_id,
                "stake": view.stake,
                "at": time.time(),
                "status": "offered",
                "loser_embed": view.embed,
                "loser_popup": view.message,
                "loser_interaction": interaction,
                "winner_interaction": view.winner_side,
                "response_view": response_view,
                # The popup that sent this offer; its flipped button may take the
                # request back while it pends.
                "result_view": view,
            }
            self._revenges[key] = offer
            offer["expire_task"] = asyncio.create_task(self._revenge_expire(guild, key))
        self._revenge_views.add(response_view)
        await self._revenge_note(guild, offer, "已向对方发送复仇申请，等待回应。")
        currency = await bank.get_currency_name(guild)
        confirm = discord.Embed(
            title="复仇申请",
            description=(
                f"<@{view.loser_id}> 向你发起复仇！（押注 {view.stake} {currency}）\n"
                f"{int(REVENGE_TIMEOUT)} 秒内有效，接受后立即以相同押注开始新的对局。"
            ),
            color=discord.Color.orange(),
        )
        offer["confirm_embed"] = confirm
        try:
            handle = await offer["winner_interaction"].followup.send(
                embed=confirm, view=response_view, ephemeral=True
            )
        except Exception:
            # Any delivery failure must roll the offer back; a bare RuntimeError from
            # a proxied HTTP client is as fatal to this request as a Discord error.
            log.exception(
                "rpsarena: could not deliver the revenge request in guild %s", guild.id
            )
            async with self._lock(guild):
                if self._revenges.get(key) is offer:
                    offer["status"] = "failed"
                    await self._retire_offer(key, offer)
            await self._revenge_note(guild, offer, "无法联系对方，复仇未送达。")
            return None
        response_view.message = handle
        # Plain guild TTL with the MIN_TTL floor: it can fire no earlier than
        # the offer's own expiry (MIN_TTL >= REVENGE_TIMEOUT), and the expiry
        # task — created before this send — greys the buttons first. See the
        # coupling note at MIN_TTL.
        await self._ttl_ephemeral(offer["winner_interaction"], handle)
        return offer_id

    async def _revenge_cancelled(
        self, interaction: discord.Interaction, view: ResultView
    ) -> None:
        """The loser pressed 取消复仇: tear the pending offer down and tell the
        winner their request was withdrawn."""
        guild = interaction.guild
        if guild is None:
            return
        key = view.key
        async with self._lock(guild):
            offer = self._revenges.get(key)
            # Only the offer this popup sent may be cancelled here, and only
            # while it still awaits a response: a concurrent accept wins the race.
            if (
                offer is None
                or offer.get("id") != view.offer_id
                or offer.get("status") != "offered"
                or offer.get("result_view") is not view
            ):
                await self._reply(interaction, "该复仇申请已失效。")
                # The popup was re-attached before the cancel raced and lost;
                # strip the dead button so it cannot linger until the popup TTL.
                # A losing race against accept/expire gets its own note a moment
                # later, which strips the view again either way.
                try:
                    await interaction.edit_original_response(view=None)
                except Exception:
                    log.debug("rpsarena: could not strip the stale popup")
                return
            offer["status"] = "cancelled"
            await self._retire_offer(key, offer)
        await self._revenge_note(guild, offer, "已取消复仇申请。")
        await self._winner_note(offer, "败方已取消复仇申请。")

    async def _revenge_responded(
        self,
        interaction: discord.Interaction,
        key: Tuple[int, int],
        offer_id: str,
        accept: bool,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return
        if not accept:
            declined = None
            offer = self._revenges.get(key)
            # Contract: the check-and-flip part (get → id/status checks → status
            # set) must stay await-free. The accept path claims an offer
            # synchronously under the guild lock; an await before the flip would
            # let decline race that claim. Teardown awaits come after it.
            if (
                offer is not None
                and offer.get("status") == "offered"
                and offer.get("id") == offer_id
                and interaction.user.id == int(offer.get("winner_id") or 0)
            ):
                offer["status"] = "declined"
                declined = offer
                await self._retire_offer(key, offer)
            if declined is not None:
                # Touch the popup only — the direct prompt below is the single
                # ephemeral copy, so a failed popup edit cannot duplicate it.
                await self._revenge_note(
                    guild, declined, "对方拒绝了您的复仇申请。", popup_only=True
                )
                # The rejection always reaches the loser as a direct prompt,
                # whether or not the result popup is still around.
                loser_side = declined.get("loser_interaction")
                if loser_side is not None:
                    try:
                        handle = await loser_side.followup.send(
                            "对方拒绝了您的复仇申请。", ephemeral=True
                        )
                    except Exception:
                        log.debug("rpsarena: could not reach the revenge loser")
                    else:
                        await self._ttl_ephemeral(
                            loser_side, handle, ttl=REVENGE_NOTICE_TTL
                        )
            else:
                await self._reply(interaction, "该复仇申请已失效。")
            return
        cfg = self.config.guild(guild)
        error = ""
        match = None
        offer = None
        async with self._lock(guild):
            offer = self._revenges.get(key)
            # Identity first: a stale dialog must never answer an offer it was not
            # born for, even if a newer offer reused the key.
            if offer is None or offer.get("id") != offer_id:
                error = "该复仇申请已失效。"
            elif interaction.user.id != int(offer.get("winner_id") or 0):
                error = "该复仇申请已失效。"
            elif offer.get("status") != "offered":
                error = "该复仇申请已失效。"
            elif time.time() >= float(offer.get("at") or 0) + REVENGE_TIMEOUT:
                offer["status"] = "expired"
                await self._retire_offer(key, offer)
                error = "该复仇申请已过期。"
            else:
                # Claim the offer synchronously so a racing expiry sees it taken.
                offer["status"] = "accepted"
                self._cancel_expire(offer)
                loser_id = int(offer["loser_id"])
                winner_id = int(offer["winner_id"])
                stake = int(offer["stake"])
                try:
                    data = await cfg.all()
                    matches = dict(data.get("matches") or {})
                    season_end = int(data.get("season_end") or 0)
                    if self._unloaded:
                        error = "天梯正在重启，复仇已取消。"
                    elif not int(data.get("message_id") or 0):
                        error = "天梯尚未开启，复仇已取消。"
                    elif _player_busy(data, loser_id) or _player_busy(data, winner_id):
                        error = "双方中已有人进入对局，复仇已取消。"
                    elif self._witch_busy(
                        guild.id, loser_id
                    ) or self._witch_busy(guild.id, winner_id):
                        error = "双方中已有人正在毒桃宴上，复仇已取消。"
                    elif any(
                        int(record.get("challenger_id") or 0) in (loser_id, winner_id)
                        for record in (data.get("pending") or {}).values()
                    ):
                        error = "双方中已有人挂出了挑战，复仇已取消。"
                    elif self._revenge_busy(guild.id, loser_id) or self._revenge_busy(
                        guild.id, winner_id
                    ):
                        error = "已有其他复仇申请等待回应，复仇已取消。"
                    elif season_end and season_end <= time.time():
                        error = "赛季结算中，无法开始复仇对局。"
                    elif self._live_match_count(matches) >= MAX_CONCURRENT_MATCHES:
                        error = f"当前对局数已达上限（{MAX_CONCURRENT_MATCHES} 局），无法开始复仇。"
                    else:
                        loser_member = _bank_member(guild, loser_id)
                        winner_member = _bank_member(guild, winner_id)
                        currency = await bank.get_currency_name(guild)
                        if not await bank.can_spend(loser_member, stake):
                            error = f"对方余额不足，需要 {stake} {currency}，复仇已取消。"
                        elif not await bank.can_spend(winner_member, stake):
                            error = f"你的余额不足，需要 {stake} {currency}，复仇已取消。"
                        else:
                            before = [
                                await bank.get_balance(loser_member),
                                await bank.get_balance(winner_member),
                            ]
                            max_balance = await bank.get_max_balance(guild)
                            if max_balance and max(before) + stake > max_balance:
                                error = f"押注超出了{currency}上限，无法开始对局。"
                        if not error:
                            match = {
                                "p1": loser_id,
                                "p2": winner_id,
                                "stake": stake,
                                "token": secrets.token_hex(8),
                                "before": before,
                                "charged": [False, False],
                                "taking": [False, False],
                            }
                            matches[match["token"]] = match
                            await cfg.matches.set(matches)
                            if self._unloaded:
                                matches.pop(match["token"], None)
                                await cfg.matches.set(matches)
                                match = None
                                error = "天梯正在重启，复仇已取消。"
                            else:
                                charge_error = await self._charge_pair(
                                    guild, match, loser_member, winner_member
                                )
                                if charge_error:
                                    match = None
                                    error = charge_error
                except Exception:
                    # Anything escaping here (storage down, bank down) must never
                    # leave a mid-flight offer without an expiry: the finally below
                    # plus this catch guarantee the offer is always retired.
                    log.exception("rpsarena: revenge acceptance failed")
                    match = None
                    error = "复仇对局开启失败，请稍后再试。"
                finally:
                    # Guaranteed teardown: the offer never survives the resolution.
                    offer["status"] = "started" if match is not None else "failed"
                    await self._retire_offer(key, offer)
        if error:
            # A stale dialog still deserves an answer, even after the offer it
            # named is long gone (offer is None here).
            handle = await interaction.followup.send(error, ephemeral=True)
            await self._ttl_ephemeral(interaction, handle)
            if offer is not None and error == "该复仇申请已过期。":
                await self._revenge_note(guild, offer, "复仇申请因超过有效时间失效。")
            elif offer is not None and error not in ("该复仇申请已失效。",):
                await self._revenge_note(guild, offer, "复仇申请失效，对局未能开始。")
            return
        await self._revenge_note(guild, offer, "对方已接受复仇，对局开始！")
        try:
            # The loser initiated, so their fresh interaction carries p1's prompts; the
            # winner's fresh accept press carries p2's.
            await self._play(guild, match, offer["loser_interaction"], interaction)
        except Exception:
            log.exception("rpsarena: revenge match crashed")
            if not self._unloaded:
                await self._cancel_match(guild, match, "对局异常，押注已退还。")

    async def _dm_code(self, user_id: int, code: str) -> None:
        user = self.bot.get_user(user_id)
        if user is None:
            user = await self.bot.fetch_user(user_id)
        await user.send(CODE_MESSAGE.format(code=code))

    async def _return_to_pool(self, guild: discord.Guild, amount: int) -> None:
        if amount:
            cfg = self.config.guild(guild)
            await cfg.pool.set(int(await cfg.pool() or 0) + amount)

    async def _pay_payouts(self, guild: discord.Guild, entries):
        """Pay stored payout entries. The caller holds the guild lock.
        An entry with a code stays, marked paid, until its DM is attempted; an entry
        without a code is cleared here. Returns the paid rows, the codes to DM once the
        lock is released, the summary notes, and whether every entry was cleared."""
        cfg = self.config.guild(guild)
        currency = await bank.get_currency_name(guild)
        remaining = [dict(entry) for entry in entries]
        paid = []
        codes = []
        notes = []
        index = 0
        while index < len(remaining):
            entry = remaining[index]
            player_id = int(entry.get("id") or 0)
            rank = int(entry.get("rank") or 0)
            amount = int(entry.get("amount") or 0)
            code = str(entry.get("code") or "")
            before = int(entry.get("before") or 0)
            member = _bank_member(guild, player_id)
            if entry.get("paid"):
                # The prize is already in the balance; only the code is still owed.
                paid.append((rank, player_id, amount))
                if code:
                    codes.append((player_id, rank, code, entry))
                    index += 1
                    continue
                remaining.pop(index)
                await cfg.payouts.set(remaining)
                continue
            if entry.get("paying"):
                now = await bank.get_balance(member)
                if now == before + amount:
                    # Paid before the crash; the row and the code are still owed.
                    paid.append((rank, player_id, amount))
                    if code:
                        entry = {**entry, "paid": True}
                        remaining[index] = entry
                        await cfg.payouts.set(remaining)
                        codes.append((player_id, rank, code, entry))
                        index += 1
                        continue
                    remaining.pop(index)
                    await cfg.payouts.set(remaining)
                    continue
                if now != before:
                    log.error(
                        "rpsarena: payout for %s in guild %s moved mid-payout; "
                        "returning %s to the pool",
                        player_id,
                        guild.id,
                        amount,
                    )
                    await self._return_to_pool(guild, amount)
                    notes.append(
                        f"{rank}. <@{player_id}> — 余额已变动，{amount} {currency} 已退回奖池"
                    )
                    remaining.pop(index)
                    await cfg.payouts.set(remaining)
                    continue
            if amount:
                max_balance = await bank.get_max_balance(guild)
                if max_balance and await bank.get_balance(member) + amount > max_balance:
                    await self._return_to_pool(guild, amount)
                    notes.append(
                        f"{rank}. <@{player_id}> — 余额达到上限，{amount} {currency} 已退回奖池"
                    )
                    remaining.pop(index)
                    await cfg.payouts.set(remaining)
                    continue
                if not entry.get("paying"):
                    entry = {**entry, "paying": True}
                    remaining[index] = entry
                    await cfg.payouts.set(remaining)
                try:
                    await bank.deposit_credits(member, amount)
                except Exception:
                    log.exception(
                        "rpsarena: payout failed for %s in guild %s", player_id, guild.id
                    )
                    index += 1
                    continue  # leave it for the next attempt
            paid.append((rank, player_id, amount))
            if code:
                # Keep the entry until the DM is attempted; the code leaves with it.
                entry = {**entry, "paid": True}
                remaining[index] = entry
                await cfg.payouts.set(remaining)
                codes.append((player_id, rank, code, entry))
                index += 1
                continue
            remaining.pop(index)
            await cfg.payouts.set(remaining)
        return paid, codes, notes, not remaining

    async def _drop_delivery(
        self, guild: discord.Guild, entry: dict, code: str
    ) -> None:
        """Remove one delivered or failed delivery and its code in one write."""
        player_id = int(entry.get("id") or 0)
        rank = int(entry.get("rank") or 0)
        async with self._lock(guild):
            cfg = self.config.guild(guild)
            fresh = await cfg.all()
            payouts = [
                item
                for item in (fresh.get("payouts") or [])
                if not (
                    int(item.get("id") or 0) == player_id
                    and int(item.get("rank") or 0) == rank
                    and str(item.get("code") or "") == code
                )
            ]
            codes = dict(fresh.get("codes") or {})
            for key in list(codes):
                queue = _code_queue(codes.get(key))
                if code in queue:
                    while code in queue:
                        queue.remove(code)
                    if queue:
                        codes[key] = queue
                    else:
                        codes.pop(key, None)
            await cfg.set({**fresh, "payouts": payouts, "codes": codes})

    async def _settle_season(
        self, guild: discord.Guild, *, force: bool = False, now: Optional[float] = None
    ) -> bool:
        """End the current season and pay the promised prizes. Returns False during a live match
        or while another settlement is delivering. Shares nobody claimed, and rounding
        leftovers, stay in the pool."""
        if self._delivering:
            return False
        cfg = self.config.guild(guild)
        current = time.time() if now is None else now
        rows = []
        deliveries = []
        notes = []
        started = False
        async with self._lock(guild):
            # Re-check under the lock: a settlement that passed the check above may have
            # set the flag while this one was waiting, and its paid entries still owe DMs.
            if self._delivering:
                return False
            data = await cfg.all()
            if data.get("witch_table") and not self._witch_for_guild(guild.id)[0]:
                if await self._witch_retry_orphan_locked(guild, data):
                    data = await cfg.all()
            if data.get("matches") or data.get("bridge_tables") or data.get("witch_table"):
                return False
            if data.get("payouts"):
                paid, delivered_codes, failed_notes, _ = await self._pay_payouts(
                    guild, data["payouts"]
                )
                rows.extend(paid)
                deliveries.extend(delivered_codes)
                notes.extend(failed_notes)
                data = await cfg.all()
            if not data.get("payouts") and (
                force
                or (
                    int(data.get("season_end") or 0)
                    and int(data["season_end"]) <= current
                )
            ):
                season = int(data.get("season") or 0)
                pool = int(data.get("pool") or 0)
                codes = data.get("codes") or {}
                scheduled = {code for _, _, code, _ in deliveries}
                payouts = []
                members = await self.config.all_members(guild)
                final_map = data.get("season_final") or {}
                if final_map:
                    # A participant written after the boundary ranks on the
                    # snapshot taken before their first post-boundary write, so
                    # matches that crossed midnight stay out of the closing
                    # season's ranking; their results live in the new season.
                    members = {
                        member_id: final_map.get(str(int(member_id))) or row
                        for member_id, row in members.items()
                    }
                for index, row in enumerate(_standings(members, season)[: len(PRIZES)]):
                    rank = index + 1
                    amount = pool * PRIZES[index] // 100
                    code = next(
                        (
                            candidate
                            for candidate in _code_queue(codes.get(str(rank)))
                            if candidate not in scheduled
                        ),
                        "",
                    )
                    if code:
                        scheduled.add(code)  # never promised twice in one run
                    if amount == 0 and not code:
                        continue
                    before = await bank.get_balance(_bank_member(guild, row[0]))
                    payouts.append(
                        {
                            "id": row[0],
                            "rank": rank,
                            "amount": amount,
                            "code": code,
                            "before": before,
                        }
                    )
                # One write promises every prize and advances the season, so a crash at any
                # later point leaves the unpaid entries in payouts for the next attempt.
                # The group is re-read here so a panel moved by open in the meantime survives.
                fresh = await cfg.all()
                await cfg.set(
                    {
                        **fresh,
                        "pool": int(fresh.get("pool") or 0)
                        - sum(int(entry["amount"]) for entry in payouts),
                        "season": int(fresh.get("season") or 0) + 1,
                        "season_end": _next_boundary(current),
                        "payouts": payouts,
                        # An open challenge belongs to the season it was made in.
                        "pending": {},
                        # The closing ranking is done: the boundary snapshots go
                        # with the season they were taken for.
                        "season_final": {},
                    }
                )
                self._forget_challenges(guild.id)
                await self._forget_revenges(guild.id)
                started = True
                paid, delivered_codes, failed_notes, _ = await self._pay_payouts(
                    guild, payouts
                )
                rows.extend(paid)
                deliveries.extend(delivered_codes)
                notes.extend(failed_notes)
        self._delivering = True
        try:
            if started:
                try:
                    await self._end_invites(guild, fresh, "赛季已结束")
                except Exception:
                    log.exception(
                        "rpsarena: could not close invitations on season end in guild %s",
                        guild.id,
                    )
            for player_id, rank, code, entry in deliveries:
                try:
                    await self._dm_code(player_id, code)
                except Exception as exc:
                    log.warning(
                        "rpsarena: reward code %s for rank %s could not be DM'd to %s "
                        "in guild %s: %s",
                        code,
                        rank,
                        player_id,
                        guild.id,
                        exc,
                    )
                    notes.append(
                        f"<@{player_id}> 的兑换码因无法私信而未送达，请管理员对照日志手动补发"
                    )
                # Single-use either way: a failed one must not go to the next winner.
                # A failed write leaves the entry for the next tick; the loop goes on.
                try:
                    await self._drop_delivery(guild, entry, code)
                except Exception:
                    log.exception(
                        "rpsarena: could not clear the delivered reward code %s in guild %s",
                        code,
                        guild.id,
                    )
        finally:
            self._delivering = False
        currency = await bank.get_currency_name(guild)
        lines = [
            f"{rank}. <@{player_id}> — {amount} {currency}"
            for rank, player_id, amount in rows
        ]
        lines.extend(notes)
        if started:
            lines.append("新赛季开始，积分已重置")
        if lines:
            data = await cfg.all()
            channel = self._panel_channel(guild, data)
            if channel is not None:
                try:
                    message = await channel.send("\n".join(lines))
                    self._schedule_delete(message, guild)
                except discord.HTTPException:
                    log.warning(
                        "rpsarena: could not post the season summary in guild %s", guild.id
                    )
        await self._refresh(guild)
        return True

    async def _season_tick(self, now: Optional[float] = None) -> None:
        current = time.time() if now is None else now
        for guild_id, data in (await self.config.all_guilds()).items():
            if data.get("bridge_tables"):
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue
                # Settled payouts and a cancelled refund are retried first; a
                # live table is never cancelled just because the timer ran.
                await self._bridge_tick_recover(guild)
                data = await self.config.guild_from_id(guild_id).all()
            if data.get("witch_table"):
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue
                # Retry a terminal or orphaned witch record so a long outage does
                # not block the players or the daily season forever; a live table
                # stays protected.
                await self._witch_tick_recover(guild)
                data = await self.config.guild_from_id(guild_id).all()
            if not int(data.get("channel_id") or 0) or not int(data.get("message_id") or 0):
                continue
            if (
                data.get("matches")
                or data.get("bridge_tables")
                or data.get("witch_table")
            ):
                continue  # the settlement happens after every match and table ends
            season_end = int(data.get("season_end") or 0)
            if not data.get("payouts") and not (season_end and season_end <= current):
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            await self._settle_season(guild, now=current)

    async def _open(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            raise commands.UserFeedbackCheckFailure("只能在服务器中使用。")
        cfg = self.config.guild(guild)
        async with self._lock(guild):
            data = await cfg.all()
            if data.get("matches") or data.get("bridge_tables"):
                raise commands.UserFeedbackCheckFailure(
                    "有未结算的对局、断桥桌或毒桃宴，无法重开天梯。"
                )
            if data.get("witch_table") and not self._witch_for_guild(guild.id)[0]:
                await self._witch_retry_orphan_locked(guild, data)
            if data.get("witch_table"):
                raise commands.UserFeedbackCheckFailure(
                    "有未结算的对局、断桥桌或毒桃宴，无法重开天梯。"
                )
            await cfg.pending.set({})
            self._forget_challenges(guild.id)
            await self._end_invites(guild, data, "大厅已重开", reopen=False)
            await self._delete_panel(guild)
            await cfg.channel_id.set(0)
            await cfg.message_id.set(0)
            if not int(data.get("season_end") or 0):
                await cfg.season_end.set(_next_boundary())
            data = await cfg.all()
            # Held across the send and both writes so a settlement cannot interleave and
            # rewrite the group from a read taken before the panel moved.
            embed = await self._embed(guild, data)
            message = await ctx.send(embed=embed, view=self._view(guild))
            await cfg.channel_id.set(ctx.channel.id)
            await cfg.message_id.set(message.id)

    async def _close(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            raise commands.UserFeedbackCheckFailure("只能在服务器中使用。")
        cfg = self.config.guild(guild)
        settled = []
        bridge_outcomes = []
        failed = False
        witch_failed = False
        async with self._lock(guild):
            data = await cfg.all()
            for token, record in list((data.get("matches") or {}).items()):
                if not record.get("winner"):
                    # A cancelled record can never be settled or paid as a win later.
                    record = {**record, "cancelled": True}
                    matches = dict(await cfg.matches() or {})
                    matches[token] = record
                    await cfg.matches.set(matches)
                if not await self._reconcile(guild, record):
                    failed = True
                    continue
                matches = dict(await cfg.matches() or {})
                current = matches.pop(token, record)
                await cfg.matches.set(matches)
                settled.append(current)
            # A cancelled match must stop answering its throw buttons now.
            cancelled_tokens = {
                record.get("token") for record in settled if record.get("cancelled")
            }
            for view in list(self._round_views):
                if view.token in cancelled_tokens:
                    view.stop()
                    for event in view.round.events.values():
                        event.set()
                    self._round_views.discard(view)
            # The channel is still configured here, so a record without a live handle can
            # still find its message.
            for record in settled:
                if record.get("winner") and not record.get("cancelled"):
                    text = self._decided_text(record)
                else:
                    text = "对局因关闭天梯取消，押注已退回。"
                await self._edit_match_message(guild, record, text, show_actions=False)
            for token, record in list((await cfg.bridge_tables() or {}).items()):
                if record.get("verdict"):
                    # A settled table only owes its payouts; never refund it.
                    result = await self._bridge_commit_locked(guild, token)
                    bridge_outcomes.append(result)
                    if result["failed"]:
                        failed = True
                    continue
                record, cleared = await self._bridge_abort_locked(
                    guild, token, "断桥因关闭天梯取消，押注已退回。"
                )
                bridge_outcomes.append(
                    {
                        "token": token,
                        "record": record,
                        "text": str(
                            (record or {}).get("text")
                            or "断桥因关闭天梯取消，押注已退回。"
                        ),
                        "cleared": bool(cleared),
                        "failed": not cleared,
                    }
                )
                if not cleared:
                    failed = True
                self._bridge_quiet(token)
            # Deliver while the panel channel is still configured: a settled
            # table gets its 断桥 · 结算 panel before a successful close wipes
            # channel_id/message_id.
            for result in bridge_outcomes:
                await self._finish_bridge_outcome(guild, result)
            if not failed:
                found_token, witch_table = self._witch_for_guild(guild.id)
                if witch_table is not None:
                    await self._witch_abort_locked(
                        guild, found_token, "天梯已关闭，毒桃宴散去。"
                    )
                stored_witch = await cfg.witch_table()
                if stored_witch and not await self._witch_retry_orphan_locked(
                    guild, {"witch_table": stored_witch}
                ):
                    witch_failed = True
                if not failed and not witch_failed:
                    await self._delete_panel(guild)
                    await cfg.pending.set({})
                    await cfg.channel_id.set(0)
                    await cfg.message_id.set(0)
                    self._forget_challenges(guild.id)
                    await self._forget_revenges(guild.id)
        if not failed and not witch_failed:
            await self._end_invites(guild, data, "天梯已关闭", reopen=False)
        for record in settled:
            self._match_messages.pop(record.get("token"), None)
        if failed or witch_failed:
            # The refunded matches left the counts changed even though the close was refused.
            await self._refresh(guild)
            if failed:
                raise commands.UserFeedbackCheckFailure(
                    "押注暂时无法结清，天梯未关闭，请稍后重试。"
                )
            raise commands.UserFeedbackCheckFailure(
                "毒桃宴记录暂时无法清理，天梯未关闭，请稍后重试。"
            )

    # ------------------------------------------------------------------
    # 二桃杀三士
    # ------------------------------------------------------------------

    @staticmethod
    def _witch_stored(record: dict) -> dict:
        """The part of a table safe to persist: no live poisons or hidden peaches."""
        keys = (
            "token",
            "host_id",
            "players",
            "state",
            "channel_id",
            "message_id",
            "created_at",
            "expires_at",
            "stake",
            "before",
            "taking",
            "charged",
            "refunding",
            "refund_before",
            "base_text",
            "text",
            "verdict",
        )
        if record.get("state") == "finished":
            keys += ("eaten", "reveal")
        stored = {}
        for key in keys:
            value = record.get(key)
            if isinstance(value, list):
                value = list(value)
            elif isinstance(value, dict):
                value = dict(value)
            stored[key] = value
        return stored

    async def _witch_persist(self, guild: discord.Guild, table: dict) -> bool:
        try:
            await self.config.guild(guild).witch_table.set(self._witch_stored(table))
            return True
        except Exception:
            log.exception(
                "rpsarena: could not persist the witch table in guild %s", guild.id
            )
            return False

    async def _witch_clear_token(self, guild: discord.Guild, token: str) -> bool:
        """Clear the stored table only when it still belongs to this token.

        Returns False when storage failed, so a later action can retry.
        """
        cfg = self.config.guild(guild)
        try:
            current = await cfg.witch_table()
            stored_token = str((current or {}).get("token") or "")
            expected_token = str(token or "")
            if stored_token != expected_token:
                return True
            await cfg.witch_table.set({})
            return True
        except Exception:
            log.exception(
                "rpsarena: could not clear the witch table in guild %s", guild.id
            )
            return False

    async def _witch_charge_seat_locked(
        self, guild: discord.Guild, table: dict, index: int, user_id: int
    ) -> str:
        """Withdraw one seat's stake with an intent saved first.

        Returns "" on success, "store" when the intent could not be saved before
        any money moved, or "bank" when the withdrawal failed.
        """
        stake = int(table.get("stake") or WITCH_STAKE)
        for key in ("before", "taking", "charged", "refunding"):
            values = list(table.get(key) or [])
            while len(values) <= index:
                values.append(0 if key == "before" else False)
            table[key] = values
        try:
            before = int(await bank.get_balance(_bank_member(guild, user_id)))
        except Exception:
            log.exception("rpsarena: could not read the balance for %s", user_id)
            return "bank"
        table["before"][index] = before
        table["taking"][index] = True
        table["charged"][index] = False
        table["refunding"][index] = False
        if not await self._witch_persist(guild, table):
            table["taking"][index] = False
            return "store"
        try:
            await bank.withdraw_credits(_bank_member(guild, user_id), stake)
        except Exception:
            log.exception("rpsarena: could not charge the witch stake for %s", user_id)
            # Keep the intent: the bank may have moved the money before raising.
            # The abort/refund path reconciles it against the saved balance.
            await self._witch_persist(guild, table)
            return "bank"
        table["charged"][index] = True
        table["taking"][index] = False
        if not await self._witch_persist(guild, table):
            log.warning(
                "rpsarena: could not save the witch charge outcome in guild %s",
                guild.id,
            )
        return ""

    async def _witch_refund_locked(
        self, guild: discord.Guild, record: dict, only=None
    ) -> bool:
        """Refund the selected seats whose stake was taken, clearing their flags.

        The caller holds the guild lock. A refund is only attempted after its
        ``refunding`` flag is saved, so a crash can never pay the stake twice.
        Returns False while any refund or save is still owed.
        """
        uid = str(record.get("token") or "")
        try:
            stored = await self.config.guild(guild).witch_table()
        except Exception:
            log.exception("rpsarena: could not read the witch refund state")
            return False
        current = (
            dict(stored)
            if str((stored or {}).get("token") or "") == uid
            else dict(record)
        )
        stake = int(current.get("stake") or WITCH_STAKE)
        players = [
            int(player_id or 0)
            for player_id in (current.get("players") or record.get("players") or [])
        ]
        count = len(players)
        charged = [bool(flag) for flag in (current.get("charged") or [])][:count]
        charged += [False] * (count - len(charged))
        taking = [bool(flag) for flag in (current.get("taking") or [])][:count]
        taking += [False] * (count - len(taking))
        refunding = [bool(flag) for flag in (current.get("refunding") or [])][:count]
        refunding += [False] * (count - len(refunding))
        before = list(current.get("before") or [])
        refund_before = list(current.get("refund_before") or [])
        refund_before += [None] * (count - len(refund_before))
        selected = (
            range(count)
            if only is None
            else [index for index in only if 0 <= index < count]
        )

        def sync() -> None:
            record["charged"] = list(charged)
            record["taking"] = list(taking)
            record["refunding"] = list(refunding)
            record["refund_before"] = list(refund_before)

        def clear(index: int) -> None:
            charged[index] = False
            taking[index] = False
            refunding[index] = False
            refund_before[index] = None

        async def save() -> bool:
            nonlocal current
            current = {
                **current,
                "charged": charged,
                "taking": taking,
                "refunding": refunding,
                "refund_before": refund_before,
            }
            sync()
            try:
                await self.config.guild(guild).witch_table.set(
                    self._witch_stored(current)
                )
                return True
            except Exception:
                log.exception(
                    "rpsarena: could not save the witch refund state in guild %s",
                    guild.id,
                )
                return False

        settled = True
        for index in selected:
            player_id = players[index]
            if not player_id or not (charged[index] or taking[index]):
                continue
            member = _bank_member(guild, player_id)
            start = (
                int(before[index])
                if index < len(before) and before[index] is not None
                else None
            )
            if refunding[index]:
                try:
                    now = int(await bank.get_balance(member))
                except Exception:
                    log.exception(
                        "rpsarena: could not read the refund balance for %s",
                        player_id,
                    )
                    settled = False
                    continue
                baseline = refund_before[index]
                if baseline is not None:
                    baseline = int(baseline)
                    if now == baseline + stake:
                        clear(index)
                        if not await save():
                            return False
                        continue
                    if now != baseline:
                        log.error(
                            "rpsarena: balance of %s in guild %s moved while the "
                            "witch refund was pending; keeping it owed",
                            player_id,
                            guild.id,
                        )
                        settled = False
                        continue
                elif start is not None and now == start - stake:
                    pass  # legacy record: the stake is still out
                elif start is not None and now == start:
                    clear(index)
                    if not await save():
                        return False
                    continue
                else:
                    log.error(
                        "rpsarena: balance of %s in guild %s moved while the witch "
                        "refund was pending; keeping it owed",
                        player_id,
                        guild.id,
                    )
                    settled = False
                    continue
            elif not charged[index]:
                try:
                    now = int(await bank.get_balance(member))
                except Exception:
                    log.exception(
                        "rpsarena: could not read the intent balance for %s",
                        player_id,
                    )
                    settled = False
                    continue
                if start is not None and now == start - stake:
                    charged[index] = True
                elif start is not None and now == start:
                    taking[index] = False
                    if not await save():
                        return False
                    continue
                else:
                    log.error(
                        "rpsarena: intent of %s in guild %s is unresolved (stake %s, "
                        "before %s, now %s); keeping it owed",
                        player_id,
                        guild.id,
                        stake,
                        start,
                        now,
                    )
                    settled = False
                    continue
            try:
                baseline = int(await bank.get_balance(member))
            except Exception:
                log.exception(
                    "rpsarena: could not read the refund baseline for %s",
                    player_id,
                )
                settled = False
                continue
            refund_before[index] = baseline
            refunding[index] = True
            if not await save():
                refunding[index] = False
                refund_before[index] = None
                return False
            try:
                await bank.deposit_credits(member, stake)
            except Exception:
                log.exception(
                    "rpsarena: could not refund %s in guild %s",
                    player_id,
                    guild.id,
                )
                settled = False
                continue
            clear(index)
            if not await save():
                return False
        return settled

    async def _witch_verdict_locked(
        self,
        guild: discord.Guild,
        table: dict,
        loser: int,
        number: int,
        *,
        timeout: bool,
    ) -> dict:
        """Build the base settlement a finished witch table owes."""
        players = [int(player_id or 0) for player_id in (table.get("players") or [])]
        winner = witch.winner_of(players, loser)
        stake = int(table.get("stake") or WITCH_STAKE)
        prize, fee = witch.pot_split(stake, len(players))
        currency = await bank.get_currency_name(guild)
        reveal = witch.poison_reveal(table.get("poisons") or {}, players)
        eaten = list(table.get("eaten") or [])
        prefix = (
            f"时间到，{number} 号桃被塞进了 <@{loser}> 的嘴里。\n"
            if timeout
            else ""
        )
        winner_data = await self.config.member_from_ids(guild.id, winner).all()
        loser_data = await self.config.member_from_ids(guild.id, loser).all()
        guild_cfg = self.config.guild(guild)
        closing = int(await guild_cfg.season() or 0)
        season = _live_season(closing, int(await guild_cfg.season_end() or 0))
        today = _beijing_day(time.time())
        loser_win_streak = int(loser_data.get("witch_win_streak") or 0)
        winner_loss_streak = int(winner_data.get("witch_loss_streak") or 0)
        ended, comeback = witch.streak_bonus(loser_win_streak, winner_loss_streak)
        due = ended + comeback
        loser_balance = int(await bank.get_balance(_bank_member(guild, loser)))
        actual = min(due, max(0, loser_balance))
        w_win, w_loss, w_best = witch.next_streak(
            int(winner_data.get("witch_win_streak") or 0),
            int(winner_data.get("witch_loss_streak") or 0),
            int(winner_data.get("witch_best_win_streak") or 0),
            True,
        )
        l_win, l_loss, l_best = witch.next_streak(
            int(loser_data.get("witch_win_streak") or 0),
            int(loser_data.get("witch_loss_streak") or 0),
            int(loser_data.get("witch_best_win_streak") or 0),
            False,
        )
        stats = {
            str(winner): {
                "wins": int(winner_data.get("witch_wins") or 0) + 1,
                "losses": int(winner_data.get("witch_losses") or 0),
                "win_streak": w_win,
                "loss_streak": w_loss,
                "best_win_streak": w_best,
            },
            str(loser): {
                "wins": int(loser_data.get("witch_wins") or 0),
                "losses": int(loser_data.get("witch_losses") or 0) + 1,
                "win_streak": l_win,
                "loss_streak": l_loss,
                "best_win_streak": l_best,
            },
        }
        winner_rating = int(winner_data.get("rating") or 0)
        winner_wins = int(winner_data.get("wins") or 0)
        winner_losses = int(winner_data.get("losses") or 0)
        winner_games = _games_played(winner_data, season)
        if int(winner_data.get("season") or 0) != season:
            winner_rating = START_RATING
            winner_wins = 0
            winner_losses = 0
            winner_games = 0
        elif int(winner_data.get("stat_day") or 0) != today:
            winner_wins = 0
            winner_losses = 0
            winner_games = 0
        loser_rating = int(loser_data.get("rating") or 0)
        loser_wins = int(loser_data.get("wins") or 0)
        loser_losses = int(loser_data.get("losses") or 0)
        loser_games = _games_played(loser_data, season)
        if int(loser_data.get("season") or 0) != season:
            loser_rating = START_RATING
            loser_wins = 0
            loser_losses = 0
            loser_games = 0
        elif int(loser_data.get("stat_day") or 0) != today:
            loser_wins = 0
            loser_losses = 0
            loser_games = 0
        winner_new, loser_new = _elo_pair(winner_rating, loser_rating)
        rating_delta = winner_new - winner_rating
        ratings = {
            str(winner): {
                "rating": winner_new,
                "games": winner_games + 1,
                "wins": winner_wins + 1,
                "losses": winner_losses,
            },
            str(loser): {
                "rating": loser_new,
                "games": loser_games + 1,
                "wins": loser_wins,
                "losses": loser_losses + 1,
            },
        }
        boundary = {}
        if season != closing:
            # A result landing after the boundary belongs to the next season;
            # the closing ranking must still rank each player's record as it
            # stood before this game.
            for member_id, member_data in (
                (winner, winner_data),
                (loser, loser_data),
            ):
                if int(member_data.get("season") or 0) != season:
                    boundary[str(member_id)] = {
                        "rating": int(member_data.get("rating") or 0),
                        "games": _games_played(member_data, closing),
                        "wins": int(member_data.get("wins") or 0),
                        "losses": int(member_data.get("losses") or 0),
                        "season": int(member_data.get("season") or 0),
                    }
        text = (
            f"{prefix}毒桃宴散场 · 胜者 <@{winner}> ／ 中毒者 <@{loser}> · 请自罚一杯。\n"
            f"胜者获得 {prize} {currency}，{fee} {currency} 进入奖池。\n"
            f"天梯积分：<@{winner}> +{rating_delta} 分，"
            f"<@{loser}> {loser_new - loser_rating} 分。"
        )
        if ended:
            text += (
                f"\n🔥 <@{winner}> 终结了 <@{loser}> 的 {loser_win_streak} 连胜，"
                f"<@{loser}> 自掏 {ended} {currency}。"
            )
        if comeback:
            text += (
                f"\n💪 <@{winner}> 结束 {winner_loss_streak} 连败，"
                f"从 <@{loser}> 手里抢到 {comeback} {currency}。"
            )
        if actual < due:
            text += f"\n<@{loser}> 余额不足，彩头只付了 {actual}/{due} {currency}。"
        return {
            "winner": winner,
            "loser": loser,
            "prize": prize,
            "fee": fee,
            "committed": False,
            "paying": False,
            "paid": False,
            "winner_before": 0,
            "unpaid": False,
            "text": text,
            "eaten": eaten,
            "reveal": reveal,
            "loser_win_streak": loser_win_streak,
            "winner_loss_streak": winner_loss_streak,
            "bonus_end": ended,
            "bonus_comeback": comeback,
            "bonus_due": due,
            "bonus_actual": actual,
            "bonus_taking": False,
            "bonus_taken": False,
            "bonus_review": False,
            "bonus_capped": False,
            "loser_before": loser_balance,
            "pool_return": 0,
            "pool_returned": False,
            "season": season,
            "day": today,
            "ratings": ratings,
            "boundary": boundary,
            "ladder_applied": False,
            "stats": stats,
        }

    async def _witch_settle_locked(
        self, guild: discord.Guild, record: dict
    ) -> bool:
        """Commit the pool fee, write stats, move the bonus and pay the winner once."""
        verdict = record.get("verdict") or {}
        if not verdict:
            return True
        cfg = self.config.guild(guild)
        for member_id, row in (verdict.get("stats") or {}).items():
            member_cfg = self.config.member_from_ids(guild.id, int(member_id))
            try:
                await member_cfg.witch_wins.set(int(row.get("wins") or 0))
                await member_cfg.witch_losses.set(int(row.get("losses") or 0))
                await member_cfg.witch_win_streak.set(
                    int(row.get("win_streak") or 0)
                )
                await member_cfg.witch_loss_streak.set(
                    int(row.get("loss_streak") or 0)
                )
                await member_cfg.witch_best_win_streak.set(
                    int(row.get("best_win_streak") or 0)
                )
            except Exception:
                log.exception(
                    "rpsarena: could not save the witch stats for %s in guild %s",
                    member_id,
                    guild.id,
                )
                return False
        if not verdict.get("ladder_applied"):
            season = int(verdict.get("season") or 0)
            day = int(verdict.get("day") or _beijing_day(time.time()))
            boundary = verdict.get("boundary") or {}
            if boundary:
                try:
                    final_map = dict(await cfg.season_final() or {})
                    changed = False
                    for member_id, row in boundary.items():
                        if str(member_id) not in final_map:
                            final_map[str(member_id)] = dict(row)
                            changed = True
                    if changed:
                        await cfg.season_final.set(final_map)
                except Exception:
                    log.exception(
                        "rpsarena: could not save the witch boundary snapshot "
                        "in guild %s",
                        guild.id,
                    )
                    return False
            for member_id, row in (verdict.get("ratings") or {}).items():
                member_cfg = self.config.member_from_ids(guild.id, int(member_id))
                try:
                    await member_cfg.rating.set(int(row.get("rating") or 0))
                    await member_cfg.games.set(int(row.get("games") or 0))
                    await member_cfg.wins.set(int(row.get("wins") or 0))
                    await member_cfg.losses.set(int(row.get("losses") or 0))
                    await member_cfg.season.set(season)
                    await member_cfg.stat_day.set(day)
                except Exception:
                    log.exception(
                        "rpsarena: could not save the witch ladder stats for %s in guild %s",
                        member_id,
                        guild.id,
                    )
                    return False
            verdict["ladder_applied"] = True
            if not await self._witch_persist(guild, record):
                verdict["ladder_applied"] = False
                return False

        async def advance_pool(extra: int, flags: dict) -> bool:
            try:
                fresh = await cfg.all()
            except Exception:
                log.exception(
                    "rpsarena: could not read the guild before witch settlement"
                )
                return False
            expected = int(fresh.get("pool") or 0) + int(extra)
            next_verdict = {**verdict, **flags}
            try:
                await cfg.set(
                    {
                        **fresh,
                        "pool": expected,
                        "witch_table": self._witch_stored(
                            {**record, "verdict": next_verdict}
                        ),
                    }
                )
            except Exception:
                log.exception(
                    "rpsarena: could not commit the witch pool in guild %s", guild.id
                )
                # The JSON driver changes its in-memory tree before saving, so a
                # failed set may already be visible; read it back before retrying.
                try:
                    after = await cfg.all()
                except Exception:
                    return False
                stored = after.get("witch_table") or {}
                stored_verdict = stored.get("verdict") or {}
                if (
                    int(after.get("pool") or 0) == expected
                    and str(stored.get("token") or "")
                    == str(record.get("token") or "")
                    and all(stored_verdict.get(key) == value for key, value in flags.items())
                ):
                    verdict.update(flags)
                    record["verdict"] = verdict
                    return True
                return False
            verdict.update(flags)
            record["verdict"] = verdict
            return True

        winner = int(verdict.get("winner") or 0)
        prize = int(verdict.get("prize") or 0)
        winner_member = _bank_member(guild, winner)
        try:
            winner_balance = int(await bank.get_balance(winner_member))
            max_balance = await bank.get_max_balance(guild)
            currency = await bank.get_currency_name(guild)
        except Exception:
            log.exception("rpsarena: could not read the witch payout capacity")
            return False
        capacity = None
        if max_balance:
            capacity = max(0, int(max_balance) - winner_balance)

        def bonus_available(amount: int, balance: int) -> int:
            available = min(amount, max(0, balance))
            if capacity is not None:
                room = max(0, capacity - prize)
                if room < available:
                    verdict["bonus_capped"] = True
                available = min(available, room)
            return available

        def return_capped_prize(collected: int) -> None:
            verdict["pool_return"] = prize + collected
            verdict["bonus_actual"] = 0
            verdict["bonus_taken"] = True
            verdict["bonus_taking"] = False
            verdict["paid"] = True
            verdict["unpaid"] = True
            if "已退回奖池" in str(verdict.get("text") or ""):
                return
            fee = int(verdict.get("fee") or 0)
            old_line = f"胜者获得 {prize} {currency}，{fee} {currency} 进入奖池。"
            if collected:
                new_line = (
                    f"赢家余额达到上限，{prize} {currency} 和已扣彩头 "
                    f"{collected} {currency} 已退回奖池，{fee} {currency} 进入奖池。"
                )
            else:
                new_line = (
                    f"赢家余额达到上限，{prize} {currency} 已退回奖池，"
                    f"{fee} {currency} 进入奖池。"
                )
            text = str(verdict.get("text") or "")
            if old_line in text:
                text = text.replace(old_line, new_line)
            else:
                text += (
                    f"\n赢家余额达到上限，{prize + collected} {currency} 已退回奖池。"
                )
            lines = [
                line
                for line in text.split("\n")
                if not line.startswith("🔥")
                and not line.startswith("💪")
                and "彩头只付了" not in line
                and "待管理员核对" not in line
            ]
            text = "\n".join(lines)
            if int(verdict.get("bonus_due") or 0) > 0 and not collected:
                text += "\n赢家余额达到上限，本局彩头未收取。"
            verdict["text"] = text

        # Only a fresh settlement checks the cap here. An in-flight payout or
        # bonus must be reconciled first so a prize that already landed is not
        # counted as returned to the pool.
        if (
            not verdict.get("paid")
            and not verdict.get("paying")
            and not verdict.get("bonus_taking")
            and capacity is not None
            and capacity < prize
        ):
            collected = (
                int(verdict.get("bonus_actual") or 0)
                if verdict.get("bonus_taken")
                else 0
            )
            return_capped_prize(collected)
        pool_return = int(verdict.get("pool_return") or 0)
        if not verdict.get("committed"):
            flags = {"committed": True}
            extra = int(verdict.get("fee") or 0)
            if pool_return > 0 and not verdict.get("pool_returned"):
                flags["pool_returned"] = True
                extra += pool_return
            if not await advance_pool(extra, flags):
                return False
        elif pool_return > 0 and not verdict.get("pool_returned"):
            if not await advance_pool(pool_return, {"pool_returned": True}):
                return False
        due = int(verdict.get("bonus_due") or 0)
        if due > 0 and not verdict.get("bonus_taken"):
            member = _bank_member(guild, int(verdict["loser"]))
            if not verdict.get("bonus_taking"):
                # First attempt: compute the bonus from the balance at settlement
                # time, snapshot it and withdraw directly. Comparing to the pre-card
                # balance could mistake someone else's transfer for our withdrawal.
                try:
                    now = int(await bank.get_balance(member))
                except Exception:
                    log.exception("rpsarena: could not read the witch loser balance")
                    return False
                available = bonus_available(due, now)
                verdict["bonus_actual"] = available
                if available <= 0:
                    verdict["bonus_taken"] = True
                    if not await self._witch_persist(guild, record):
                        verdict["bonus_taken"] = False
                        return False
                else:
                    verdict["bonus_before"] = now
                    verdict["bonus_taking"] = True
                    if not await self._witch_persist(guild, record):
                        verdict["bonus_taking"] = False
                        return False
                    try:
                        await bank.withdraw_credits(member, available)
                    except Exception:
                        log.exception(
                            "rpsarena: could not withdraw the witch streak bonus"
                        )
                        return False  # the saved intent lets a retry reconcile
                    verdict["bonus_taken"] = True
                    verdict["bonus_taking"] = False
                    if not await self._witch_persist(guild, record):
                        return False
            else:
                actual = int(verdict.get("bonus_actual") or 0)
                if actual <= 0:
                    verdict["bonus_taken"] = True
                    verdict["bonus_taking"] = False
                    if not await self._witch_persist(guild, record):
                        return False
                else:
                    baseline = verdict.get("bonus_before")
                    if baseline is None:
                        baseline = verdict.get("loser_before")
                    baseline = int(baseline or 0)
                    try:
                        now = int(await bank.get_balance(member))
                    except Exception:
                        log.exception(
                            "rpsarena: could not re-read the witch loser balance"
                        )
                        return False
                    if now == baseline - actual:
                        verdict["bonus_taken"] = True
                        verdict["bonus_taking"] = False
                    elif now == baseline:
                        available = bonus_available(actual, now)
                        if available <= 0:
                            verdict["bonus_actual"] = 0
                            verdict["bonus_taken"] = True
                            verdict["bonus_taking"] = False
                        else:
                            try:
                                await bank.withdraw_credits(member, available)
                            except Exception:
                                log.exception(
                                    "rpsarena: could not withdraw the witch "
                                    "streak bonus"
                                )
                                return False
                            verdict["bonus_actual"] = available
                            verdict["bonus_taken"] = True
                            verdict["bonus_taking"] = False
                    else:
                        # The withdrawal may have landed before the save failed,
                        # and an external balance change hides which happened.
                        # Keep the recorded bonus for payout and flag the
                        # settlement instead of silently zeroing the money.
                        log.error(
                            "rpsarena: loser balance moved during the witch bonus "
                            "(before %s, now %s); keeping %s for review",
                            baseline,
                            now,
                            actual,
                        )
                        verdict["bonus_review"] = True
                        verdict["bonus_taken"] = True
                        verdict["bonus_taking"] = False
                    if not await self._witch_persist(guild, record):
                        return False
        if (
            not verdict.get("paid")
            and not verdict.get("paying")
            and capacity is not None
            and capacity < prize
        ):
            collected = (
                int(verdict.get("bonus_actual") or 0)
                if verdict.get("bonus_taken")
                else 0
            )
            return_capped_prize(collected)
        if due > 0:
            text_now = str(verdict.get("text") or "")
            if "彩头未收取" not in text_now and "已退回奖池" not in text_now:
                lines = [
                    line
                    for line in text_now.split("\n")
                    if "彩头只付了" not in line and "待管理员核对" not in line
                ]
                actual_now = int(verdict.get("bonus_actual") or 0)
                if actual_now < due:
                    if verdict.get("bonus_capped"):
                        lines.append(
                            f"赢家余额上限，彩头只付了 "
                            f"{actual_now}/{due} {currency}。"
                        )
                    else:
                        lines.append(
                            f"<@{int(verdict.get('loser') or 0)}> 余额不足，彩头只付了 "
                            f"{actual_now}/{due} {currency}。"
                        )
                if verdict.get("bonus_review"):
                    lines.append(
                        f"<@{int(verdict.get('loser') or 0)}> 的余额在结算时发生变动，"
                        f"彩头 {actual_now} {currency} 已按已扣记录处理，待管理员核对。"
                    )
                verdict["text"] = "\n".join(lines)
        if not verdict.get("paid"):
            winner = int(verdict.get("winner") or 0)
            amount = int(verdict.get("prize") or 0) + int(
                verdict.get("bonus_actual") or 0
            )
            member = _bank_member(guild, winner)
            if not verdict.get("paying"):
                # First attempt: pay directly. Only a retry compares balances.
                try:
                    verdict["winner_before"] = int(await bank.get_balance(member))
                except Exception:
                    log.exception(
                        "rpsarena: could not read the witch winner balance for %s",
                        winner,
                    )
                    return False
                verdict["paying"] = True
                if not await self._witch_persist(guild, record):
                    verdict["paying"] = False
                    return False
                try:
                    await bank.deposit_credits(member, amount)
                except errors.BalanceTooHigh:
                    log.error(
                        "rpsarena: winner %s in guild %s hit the balance cap; "
                        "returning %s to the pool",
                        winner,
                        guild.id,
                        amount,
                    )
                    verdict["pool_return"] = int(verdict.get("pool_return") or 0) + amount
                    verdict["pool_returned"] = False
                    verdict["paid"] = True
                    verdict["unpaid"] = True
                    verdict["text"] = (
                        str(verdict.get("text") or "")
                        + f"\n赢家余额达到上限，{amount} {currency} 已退回奖池。"
                    )
                except Exception:
                    log.exception(
                        "rpsarena: could not pay %s in guild %s", winner, guild.id
                    )
                    try:
                        now = int(await bank.get_balance(member))
                    except Exception:
                        return False
                    if now != int(verdict.get("winner_before") or 0) + amount:
                        return False
                verdict["paid"] = True
            else:
                try:
                    now = int(await bank.get_balance(member))
                except Exception:
                    log.exception(
                        "rpsarena: could not re-read the witch winner balance for %s",
                        winner,
                    )
                    return False
                before = int(verdict.get("winner_before") or 0)
                if now == before + amount:
                    verdict["paid"] = True
                elif now == before:
                    try:
                        await bank.deposit_credits(member, amount)
                    except errors.BalanceTooHigh:
                        log.error(
                            "rpsarena: winner %s in guild %s hit the balance cap; "
                            "returning %s to the pool",
                            winner,
                            guild.id,
                            amount,
                        )
                        verdict["pool_return"] = (
                            int(verdict.get("pool_return") or 0) + amount
                        )
                        verdict["pool_returned"] = False
                        verdict["paid"] = True
                        verdict["unpaid"] = True
                        verdict["text"] = (
                            str(verdict.get("text") or "")
                            + f"\n赢家余额达到上限，{amount} {currency} 已退回奖池。"
                        )
                    except Exception:
                        log.exception(
                            "rpsarena: could not pay %s in guild %s",
                            winner,
                            guild.id,
                        )
                        return False
                    verdict["paid"] = True
                else:
                    log.error(
                        "rpsarena: balance of %s in guild %s moved while the witch "
                        "prize was pending; not paying",
                        winner,
                        guild.id,
                    )
                    verdict["paid"] = True
                    verdict["unpaid"] = True
                    verdict["text"] = (
                        str(verdict.get("text") or "")
                        + "\n奖励发放失败，请联系管理员。"
                    )
            if not await self._witch_persist(guild, record):
                return False
        if int(verdict.get("pool_return") or 0) > 0 and not verdict.get(
            "pool_returned"
        ):
            if not await advance_pool(
                int(verdict["pool_return"]), {"pool_returned": True}
            ):
                return False
        record["text"] = str(verdict.get("text") or record.get("text") or "")
        return True

    async def _witch_retire_stored_card(
        self, guild: discord.Guild, record: dict, text: str = "毒桃宴已取消。"
    ) -> bool:
        """Finish card cleanup for a stored record without a live table.

        Returns True when the card is retired, already a published result, or gone;
        False when Discord is temporarily unavailable so the record can be retried.
        """
        message_id = int(record.get("message_id") or 0)
        if not message_id:
            return True
        try:
            channel = guild.get_channel(int(record.get("channel_id") or 0))
            if channel is None:
                channel = self._panel_channel(
                    guild, await self.config.guild(guild).all()
                )
        except Exception:
            log.exception(
                "rpsarena: could not find the witch card channel in guild %s",
                guild.id,
            )
            return False
        if channel is None:
            return True
        try:
            message = await channel.fetch_message(message_id)
        except (discord.NotFound, KeyError):
            return True
        except Exception:
            log.exception(
                "rpsarena: could not fetch the witch card in guild %s", guild.id
            )
            return False
        if str(record.get("state") or "") == "finished" or (
            self._witch_card_published(message)
        ):
            self._schedule_delete(message, guild)
            return True
        canceled = {**record, "state": "cancelled"}
        try:
            currency = await bank.get_currency_name(guild)
            await message.edit(
                embed=witch.table_embed(canceled, text, currency), view=None
            )
        except discord.NotFound:
            return True
        except Exception:
            log.exception(
                "rpsarena: could not retire the witch card in guild %s", guild.id
            )
            return False
        self._schedule_delete(message, guild)
        return True

    async def _witch_publish_pending_result_locked(
        self, guild: discord.Guild, token: str, pending: dict
    ) -> bool:
        """Publish a decided result, replacing the card if it was deleted."""
        final = pending.get("final") or {}
        if not await self._witch_settle_locked(guild, final):
            return False
        text = str(final.get("verdict", {}).get("text") or pending.get("text") or "")
        pending["text"] = text
        try:
            currency = await bank.get_currency_name(guild)
        except Exception:
            log.exception("rpsarena: could not read the currency name")
            return False
        view = pending.get("view")
        if view is None or view.is_finished():
            players = final.get("players") or []
            if players:
                view = witch.WitchAgainView(self, players)
                self._track_view(view)
                pending["view"] = view
        try:
            channel = guild.get_channel(int(final.get("channel_id") or 0))
            if channel is None:
                channel = self._panel_channel(
                    guild, await self.config.guild(guild).all()
                )
        except Exception:
            log.exception(
                "rpsarena: could not find the witch result channel in guild %s",
                guild.id,
            )
            return False
        message = self._witch_messages.get(token)
        message_id = int(final.get("message_id") or 0)
        if message is None and channel is not None and message_id:
            try:
                message = await channel.fetch_message(message_id)
            except (discord.NotFound, KeyError):
                message = None
            except Exception:
                log.exception(
                    "rpsarena: could not fetch the witch result in guild %s",
                    guild.id,
                )
                return False
        if message is not None:
            try:
                await message.edit(
                    embed=witch.table_embed(final, text, currency), view=view
                )
            except (discord.NotFound, KeyError):
                message = None
            except Exception:
                log.exception(
                    "rpsarena: could not edit the witch result in guild %s",
                    guild.id,
                )
                return False
        if message is None:
            if channel is None:
                self._witch_pending_results.pop(token, None)
                self._witch_messages.pop(token, None)
                return True
            try:
                message = await channel.send(
                    embed=witch.table_embed(final, text, currency), view=view
                )
            except Exception:
                log.exception(
                    "rpsarena: could not repost the witch result in guild %s",
                    guild.id,
                )
                return False
            final["channel_id"] = int(channel.id)
            final["message_id"] = int(message.id)
        if view is not None:
            view.message = message
        self._witch_messages[token] = message
        self._schedule_delete(message, guild)
        await self._witch_persist(guild, final)
        self._witch_pending_results.pop(token, None)
        self._witch_messages.pop(token, None)
        return True

    async def _witch_retry_pending_results_locked(
        self, guild: discord.Guild
    ) -> bool:
        for token, pending in list(self._witch_pending_results.items()):
            if int(pending.get("guild_id") or 0) != int(guild.id):
                continue
            if not await self._witch_publish_pending_result_locked(
                guild, token, pending
            ):
                return False
            if not await self._witch_clear_token(guild, token):
                return False
        return True

    def _witch_schedule_pending_retry(
        self, guild: discord.Guild, token: str
    ) -> None:
        if self._unloaded:
            return
        task = asyncio.create_task(self._witch_retry_pending_result(guild, token))
        self._witch_retry_tasks.add(task)
        task.add_done_callback(self._witch_retry_tasks.discard)

    async def _witch_retry_pending_result(
        self, guild: discord.Guild, token: str
    ) -> None:
        try:
            for delay in (1.0, 3.0, 10.0):
                await asyncio.sleep(delay)
                if self._unloaded:
                    return
                async with self._lock(guild):
                    if token not in self._witch_pending_results:
                        return
                    if await self._witch_retry_pending_results_locked(guild):
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "rpsarena: could not retry the witch result in guild %s", guild.id
            )

    def _witch_schedule_orphan_retry(self, guild: discord.Guild) -> None:
        if self._unloaded:
            return
        task = asyncio.create_task(self._witch_retry_orphan(guild))
        self._witch_retry_tasks.add(task)
        task.add_done_callback(self._witch_retry_tasks.discard)

    async def _witch_tick_recover(self, guild: discord.Guild) -> None:
        """Retry a stored witch table during each season tick.

        A live in-memory table keeps waiting for its game to finish. A finished
        table whose settlement or card delivery failed is retried here so a long
        bank or Discord outage cannot block both players or the daily season."""
        try:
            async with self._lock(guild):
                if self._unloaded:
                    return
                data = await self.config.guild(guild).all()
                if not data.get("witch_table"):
                    return
                if self._witch_for_guild(guild.id)[0]:
                    return
                await self._witch_retry_orphan_locked(guild, data)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "rpsarena: could not retry the witch table in guild %s", guild.id
            )

    async def _witch_retry_orphan(self, guild: discord.Guild) -> None:
        try:
            for delay in (1.0, 3.0, 10.0):
                await asyncio.sleep(delay)
                if self._unloaded:
                    return
                async with self._lock(guild):
                    data = await self.config.guild(guild).all()
                    if not data.get("witch_table"):
                        return
                    if self._witch_for_guild(guild.id)[0]:
                        return
                    if await self._witch_retry_orphan_locked(
                        guild, data, text="毒桃宴因重启取消。"
                    ):
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "rpsarena: could not retry the orphan witch table in guild %s",
                guild.id,
            )

    async def _witch_reconcile_stored_locked(
        self,
        guild: discord.Guild,
        record: dict,
        *,
        text: str = "毒桃宴因重启取消。",
    ) -> bool:
        """Finish a stored record left behind after a restart or failed cleanup."""
        verdict = record.get("verdict") or {}
        token = str(record.get("token") or "")
        if verdict:
            final = {
                **record,
                "state": "finished",
                "eaten": list(record.get("eaten") or verdict.get("eaten") or []),
                "reveal": str(record.get("reveal") or verdict.get("reveal") or ""),
                "text": str(record.get("text") or verdict.get("text") or ""),
                "verdict": verdict,
            }
            pending = {
                "guild_id": int(guild.id),
                "final": final,
                "text": str(final.get("text") or ""),
                "view": None,
            }
            return await self._witch_publish_pending_result_locked(
                guild, token, pending
            )
        card_text = str(record.get("text") or text)
        pending_notice = "押注暂未退回" in card_text
        base_text = str(record.get("base_text") or text)
        if record.get("state") != "cancelled":
            record = {**record, "state": "cancelled", "text": text}
            card_text = text
            pending_notice = False
            if not await self._witch_persist(guild, record):
                return False
        if not await self._witch_refund_locked(guild, record):
            return False
        if pending_notice:
            record = {**record, "text": base_text, "base_text": ""}
            card_text = base_text
            if not await self._witch_persist(guild, record):
                return False
        return await self._witch_retire_stored_card(guild, record, card_text)

    async def _witch_retry_orphan_locked(
        self, guild: discord.Guild, data: dict, *, text: str = "毒桃宴已取消。"
    ) -> bool:
        """Retry clearing a stored table that no longer has a live in-memory table.

        A failed terminal cleanup leaves the record behind; retry the settlement or
        refund and card edit, and only then clear the record.
        """
        stored = data.get("witch_table") or {}
        if not stored:
            return True
        if self._witch_for_guild(guild.id)[0]:
            return False
        token = str(stored.get("token") or "")
        pending = self._witch_pending_results.get(token)
        if pending is not None:
            if not await self._witch_publish_pending_result_locked(
                guild, token, pending
            ):
                return False
        elif not await self._witch_reconcile_stored_locked(
            guild, stored, text=text
        ):
            return False
        if not await self._witch_clear_token(guild, token):
            return False
        data["witch_table"] = {}
        return True

    async def _witch_retire_unloaded_card(
        self,
        guild: discord.Guild,
        token: str,
        table: dict,
        message: Optional[discord.Message],
    ) -> None:
        """Remove a card that finished posting after the cog unloaded."""
        self._witch_tables.pop(token, None)
        self._witch_interactions.pop(token, None)
        self._witch_stop_locked(token, table)
        self._witch_messages.pop(token, None)
        record = {**table, "state": "cancelled", "text": "毒桃宴因重启取消。"}
        await self._witch_persist(guild, record)
        refunded = await self._witch_refund_locked(guild, record)
        cleaned = False
        if message is not None:
            try:
                await message.delete()
                cleaned = True
            except discord.NotFound:
                cleaned = True
            except Exception:
                log.debug("rpsarena: could not delete the unloaded witch card")
                await self._witch_persist(guild, record)
        else:
            cleaned = True
        if cleaned and refunded:
            await self._witch_clear_token(guild, token)

    def _witch_for_guild(self, guild_id: int):
        for token, table in self._witch_tables.items():
            if int(table.get("guild_id") or 0) == int(guild_id):
                return token, table
        return None, None

    def _witch_stop_locked(self, token: str, table: dict) -> None:
        """Stop every timer and view that belongs to one table."""
        card_view = table.get("card_view")
        if card_view is not None:
            card_view.stop()
        table["card_view"] = None
        for task_key in ("expire_task", "turn_task"):
            task = table.pop(task_key, None)
            if (
                task is not None
                and task is not asyncio.current_task()
                and not task.done()
            ):
                task.cancel()
        for task in (table.get("poison_tasks") or {}).values():
            if (
                task is not None
                and task is not asyncio.current_task()
                and not task.done()
            ):
                task.cancel()
        table["poison_tasks"] = {}
        for view in (table.get("picker_views") or {}).values():
            if view is not None:
                view.stop()
        table["picker_views"] = {}
        table["picker_handles"] = {}
        view = self._witch_views.pop(token, None)
        if view is not None:
            view.stop()

    @staticmethod
    def _witch_disable_view(view) -> None:
        if view is None:
            return
        for child in getattr(view, "children", []):
            child.disabled = True
        view.stop()

    async def _witch_retire_pickers(self, table: dict, text: str) -> None:
        """Disable delivered poison pickers before clearing their handles."""
        views = table.get("picker_views") or {}
        handles = table.get("picker_handles") or {}
        for player_id, view in list(views.items()):
            if view is not None:
                self._witch_disable_view(view)
            handle = handles.get(player_id)
            if handle is not None:
                try:
                    await handle.edit(content=text, view=view)
                except Exception:
                    log.debug("rpsarena: could not retire the poison picker")
        table["picker_views"] = {}
        table["picker_handles"] = {}

    async def _witch_retire_delivered(self, delivered: list, text: str) -> None:
        """Disable pickers delivered outside the guild lock when their table is gone."""
        for _player_id, view, handle in delivered:
            if view is None:
                continue
            children = getattr(view, "children", [])
            disabled = all(getattr(child, "disabled", False) for child in children)
            if view.is_finished() and disabled:
                continue
            self._witch_disable_view(view)
            try:
                await handle.edit(content=text, view=view)
            except Exception:
                log.debug("rpsarena: could not retire the poison picker")

    async def _witch_retire_handle(self, handle, view, text: str) -> None:
        self._witch_disable_view(view)
        try:
            await handle.edit(content=text, view=view)
        except Exception:
            log.debug("rpsarena: could not retire the poison picker")

    async def _post_witch_card(
        self, guild: discord.Guild, table: dict, text: str, view=None
    ) -> Optional[discord.Message]:
        try:
            channel = self._panel_channel(guild, await self.config.guild(guild).all())
            if channel is None:
                return None
            currency = await bank.get_currency_name(guild)
            message = await channel.send(
                embed=witch.table_embed(table, text, currency), view=view
            )
        except Exception:
            log.exception("rpsarena: could not post the witch card in guild %s", guild.id)
            return None
        table["channel_id"] = int(getattr(channel, "id", 0) or 0)
        table["message_id"] = int(getattr(message, "id", 0) or 0)
        self._witch_messages[str(table.get("token") or "")] = message
        return message

    async def _edit_witch_card(
        self, guild: discord.Guild, record: dict, text: str, view=None
    ) -> Optional[discord.Message]:
        token = str(record.get("token") or "")
        message = self._witch_messages.get(token)
        if message is None:
            message_id = int(record.get("message_id") or 0)
            channel = guild.get_channel(int(record.get("channel_id") or 0))
            if channel is None:
                channel = self._panel_channel(guild, await self.config.guild(guild).all())
            if channel is not None and message_id:
                try:
                    message = await channel.fetch_message(message_id)
                except Exception:
                    message = None
        if message is None:
            return None
        try:
            currency = await bank.get_currency_name(guild)
            await message.edit(
                embed=witch.table_embed(record, text, currency), view=view
            )
        except Exception:
            log.exception("rpsarena: could not edit the witch card in guild %s", guild.id)
            return None
        if record.get("state") in ("finished", "cancelled"):
            self._schedule_delete(message, guild)
        return message

    async def _witch_abort_locked(
        self, guild: discord.Guild, token: str, text: str
    ) -> bool:
        table = self._witch_tables.pop(token, None)
        if table is None:
            return True
        await self._witch_retire_pickers(table, text)
        self._witch_stop_locked(token, table)
        self._witch_interactions.pop(token, None)
        try:
            stored = await self.config.guild(guild).witch_table()
        except Exception:
            log.exception("rpsarena: could not read the witch table while aborting")
            stored = {}
        base = (
            {**stored, **table}
            if str((stored or {}).get("token") or "") == str(token)
            else dict(table)
        )
        record = {**base, "state": "cancelled", "text": text, "verdict": {}}
        await self._witch_persist(guild, record)
        refunded = await self._witch_refund_locked(guild, record)
        card_text = text
        if not refunded:
            card_text = (
                text.replace("押注已退回。", "").replace("押注已退回", "").rstrip()
                + "\n押注暂未退回，稍后会自动重试。"
            )
            record["base_text"] = text
            record["text"] = card_text
        message = await self._edit_witch_card(guild, record, card_text, view=None)
        if message is None or not refunded:
            await self._witch_persist(guild, record)
        else:
            await self._witch_clear_token(guild, token)
        self._witch_messages.pop(token, None)
        return refunded

    async def _witch_expire(self, guild: discord.Guild, token: str) -> None:
        try:
            table = self._witch_tables.get(token)
            if table is None:
                return
            delay = max(
                0.0, float(table.get("expires_monotonic") or 0) - time.monotonic()
            )
            await asyncio.sleep(delay)
            async with self._lock(guild):
                if self._unloaded:
                    return
                table = self._witch_tables.get(token)
                if table is None or table.get("state") != "waiting":
                    return
                table.pop("expire_task", None)
                await self._witch_abort_locked(guild, token, "毒桃宴无人赴宴，已撤席。")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "rpsarena: witch expiry failed in guild %s", getattr(guild, "id", "?")
            )

    async def _witch_open(
        self,
        interaction: discord.Interaction,
        *,
        command: bool = False,
        panel_id: Optional[int] = None,
    ) -> bool:
        guild = interaction.guild
        if guild is None:
            await self._reply(
                interaction, "只能在服务器中使用。", ttl=WITCH_HINT_TTL
            )
            return False
        cfg = self.config.guild(guild)
        user_id = int(interaction.user.id)
        reply = ""
        published = False
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                if self._unloaded:
                    reply = "天梯正在重启，请稍后再试。"
                else:
                    target_panel = (
                        int(panel_id)
                        if panel_id is not None
                        else (
                            int(data.get("message_id") or 0)
                            if command
                            else getattr(interaction.message, "id", 0)
                        )
                    )
                    if not await self._on_current_panel(
                        interaction,
                        data,
                        target_panel,
                        command=bool(command and panel_id is None),
                    ):
                        return False
                    live_token = self._witch_for_guild(guild.id)[0]
                    pending_failed = False
                    if not live_token and self._witch_pending_results:
                        if not await self._witch_retry_pending_results_locked(guild):
                            pending_failed = True
                        else:
                            data = await cfg.all()
                    orphan_failed = False
                    if (
                        not pending_failed
                        and data.get("witch_table")
                        and not live_token
                    ):
                        if not await self._witch_retry_orphan_locked(guild, data):
                            orphan_failed = True
                    if pending_failed:
                        reply = "毒桃宴赛果暂时无法发布，请稍后再试。"
                    elif orphan_failed:
                        reply = "毒桃宴记录暂时清理不掉，请稍后再试。"
                    elif data.get("witch_table") or live_token:
                        reply = "已有毒桃宴，请先等它结束。"
                    elif int(data.get("season_end") or 0) and int(
                        data["season_end"]
                    ) <= time.time():
                        reply = "赛季结算中，请稍后再设宴。"
                    elif _bridge_busy(data, user_id):
                        reply = "你已有对局正在进行，无法设宴。"
                    elif self._revenge_busy(guild.id, user_id):
                        reply = "你有复仇申请正在等待回应，请先处理。"
                    elif not await bank.can_spend(interaction.user, WITCH_STAKE):
                        currency = await bank.get_currency_name(guild)
                        reply = f"你的余额不足，需要 {WITCH_STAKE} {currency}。"
                    else:
                        token = secrets.token_hex(8)
                        now = time.time()
                        table = {
                            "token": token,
                            "guild_id": int(guild.id),
                            "host_id": user_id,
                            "players": [user_id],
                            "state": "waiting",
                            "stake": int(WITCH_STAKE),
                            "before": [],
                            "taking": [],
                            "charged": [],
                            "refunding": [],
                            "channel_id": 0,
                            "message_id": 0,
                            "created_at": now,
                            "expires_at": now + float(WITCH_WAIT),
                            "expires_monotonic": time.monotonic() + float(WITCH_WAIT),
                            "poisons": {},
                            "eaten": [],
                            "turn_id": 0,
                            "turn_seq": 0,
                            "first_id": 0,
                            "picker_views": {},
                            "picker_handles": {},
                            "poison_tasks": {},
                            "poison_deadlines": {},
                            "turn_deadline": 0.0,
                        }
                        self._witch_tables[token] = table
                        self._witch_interactions[token] = {user_id: interaction}
                        view = witch.WitchInviteView(self, token)
                        self._witch_views[token] = view
                        message = await self._post_witch_card(
                            guild,
                            table,
                            "念念摆下毒桃宴，等待另一位客人赴宴。",
                            view=view,
                        )
                        if message is None:
                            self._witch_tables.pop(token, None)
                            self._witch_interactions.pop(token, None)
                            self._witch_views.pop(token, None)
                            view.stop()
                            reply = "毒桃宴发布失败，请稍后重试。"
                        elif self._unloaded:
                            await self._witch_retire_unloaded_card(
                                guild, token, table, message
                            )
                            reply = "天梯正在重启，请稍后再试。"
                        else:
                            view.message = message
                            table["before"] = [0]
                            table["taking"] = [False]
                            table["charged"] = [False]
                            table["refunding"] = [False]
                            error = await self._witch_charge_seat_locked(
                                guild, table, 0, user_id
                            )
                            if self._unloaded:
                                await self._witch_retire_unloaded_card(
                                    guild, token, table, message
                                )
                                reply = "天梯正在重启，请稍后再试。"
                            elif error == "store":
                                self._witch_tables.pop(token, None)
                                self._witch_interactions.pop(token, None)
                                self._witch_views.pop(token, None)
                                view.stop()
                                canceled_record = {**table, "state": "cancelled"}
                                card_message = await self._edit_witch_card(
                                    guild,
                                    canceled_record,
                                    "毒桃宴发布失败，请稍后重试。",
                                    view=None,
                                )
                                if card_message is None:
                                    await self._witch_persist(guild, canceled_record)
                                else:
                                    await self._witch_clear_token(guild, token)
                                self._witch_messages.pop(token, None)
                                reply = "毒桃宴发布失败，请稍后重试。"
                            elif error:
                                await self._witch_abort_locked(
                                    guild, token, "扣款失败，毒桃宴已取消。"
                                )
                                reply = "扣款失败，毒桃宴未摆下。"
                            else:
                                table["expire_task"] = asyncio.create_task(
                                    self._witch_expire(guild, token)
                                )
                                reply = "毒桃宴已摆下，等待另一位客人赴宴。"
                                published = True
        try:
            await self._reply(interaction, reply, ttl=WITCH_HINT_TTL)
        except Exception:
            log.exception("rpsarena: could not reply to the witch hosting request")
        return published

    async def _witch_join(
        self,
        interaction: discord.Interaction,
        token: Optional[str] = None,
        *,
        panel_id: Optional[int] = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(
                interaction, "只能在服务器中使用。", ttl=WITCH_HINT_TTL
            )
            return
        cfg = self.config.guild(guild)
        user_id = int(interaction.user.id)
        reply = ""
        found_token = None
        table = None
        picker_targets = []
        reserved = False
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                if self._unloaded:
                    reply = "天梯正在重启，请稍后再试。"
                else:
                    found_token, table = self._witch_for_guild(guild.id)
                    if not int(data.get("message_id") or 0):
                        reply = "天梯尚未开启。"
                    elif panel_id is not None and int(
                        data.get("message_id") or 0
                    ) != int(panel_id):
                        reply = "这个面板已失效，请到最新的天梯面板操作。"
                    elif table is None:
                        reply = "当前没有毒桃宴。"
                    elif token is not None and str(token) != str(found_token):
                        reply = "这桌毒桃宴已经结束了。"
                    elif table.get("state") != "waiting":
                        reply = "毒桃宴已经开席，无法赴宴。"
                    elif float(table.get("expires_monotonic") or 0) <= time.monotonic():
                        await self._witch_abort_locked(
                            guild, found_token, "毒桃宴无人赴宴，已撤席。"
                        )
                        reply = "毒桃宴无人赴宴，已撤席。"
                    elif int(data.get("season_end") or 0) and int(
                        data["season_end"]
                    ) <= time.time():
                        reply = "赛季结算中，请稍后再赴宴。"
                    elif user_id == int(table.get("host_id") or 0):
                        reply = "不能赴自己的宴。"
                    elif user_id in [
                        int(player_id or 0)
                        for player_id in (table.get("players") or [])
                    ]:
                        reply = "你已在这桌。"
                    elif _bridge_busy(data, user_id):
                        reply = "你已有对局正在进行，无法赴宴。"
                    elif self._revenge_busy(guild.id, user_id):
                        reply = "你有复仇申请正在等待回应，请先处理。"
                    elif not await bank.can_spend(interaction.user, WITCH_STAKE):
                        currency = await bank.get_currency_name(guild)
                        reply = f"你的余额不足，需要 {WITCH_STAKE} {currency}。"
                    else:
                        expire_task = table.pop("expire_task", None)
                        if expire_task is not None and not expire_task.done():
                            expire_task.cancel()
                        table["players"] = [int(table["host_id"]), user_id]
                        for key in ("before", "taking", "charged", "refunding"):
                            values = list(table.get(key) or [])
                            while len(values) < 2:
                                values.append(0 if key == "before" else False)
                            table[key] = values[:2]
                        table["state"] = "choosing"
                        try:
                            persisted = await self._witch_persist(guild, table)
                        except BaseException:
                            await self._witch_abort_locked(
                                guild, found_token, "毒桃宴已取消。"
                            )
                            raise
                        if self._unloaded:
                            await self._witch_abort_locked(
                                guild, found_token, "天梯正在重启，请稍后再试。"
                            )
                            reply = "天梯正在重启，请稍后再试。"
                        elif not persisted:
                            await self._witch_abort_locked(
                                guild, found_token, "毒桃宴开启失败，请稍后重试。"
                            )
                            reply = "毒桃宴开启失败，请稍后重试。"
                        else:
                            charge_error = await self._witch_charge_seat_locked(
                                guild, table, 1, user_id
                            )
                            if charge_error:
                                refunded = await self._witch_abort_locked(
                                    guild,
                                    found_token,
                                    "扣款失败，毒桃宴已取消，押注已退回。",
                                )
                                reply = (
                                    "扣款失败，毒桃宴已取消，押注已退回。"
                                    if refunded
                                    else "扣款失败，毒桃宴已取消，押注暂未退回，稍后会自动重试。"
                                )
                            else:
                                self._witch_interactions.setdefault(found_token, {})[
                                    user_id
                                ] = interaction
                                old_view = self._witch_views.pop(found_token, None)
                                if old_view is not None:
                                    old_view.stop()
                                picker_targets = [
                                    (
                                        int(player_id),
                                        self._witch_interactions.get(found_token, {}).get(
                                            int(player_id)
                                        ),
                                    )
                                    for player_id in table["players"]
                                ]
                                reserved = True
        delivered = []
        failed_text = ""
        if reserved:
            try:
                for player_id, picker_interaction in picker_targets:
                    if picker_interaction is None:
                        failed_text = "无法发送私密下毒消息，毒桃宴取消。"
                        break
                    view = witch.WitchPoisonView(self, found_token, player_id)
                    try:
                        handle = await picker_interaction.followup.send(
                            "念念端上 9 颗桃子。悄悄选一颗下毒，别让对家看见。",
                            view=view,
                            ephemeral=True,
                        )
                    except Exception:
                        log.exception(
                            "rpsarena: could not send the poison picker in guild %s",
                            guild.id,
                        )
                        failed_text = "无法发送私密下毒消息，毒桃宴取消。"
                        break
                    view.message = handle
                    delivered.append((player_id, view, handle))
                    alive = False
                    async with self._lock(guild):
                        if (
                            not self._unloaded
                            and self._witch_tables.get(found_token) is table
                        ):
                            if (
                                player_id not in (table.get("poisons") or {})
                                and table.get("state") == "choosing"
                            ):
                                deadline = time.monotonic() + float(
                                    WITCH_POISON_TIMEOUT
                                )
                                table.setdefault("poison_deadlines", {})[player_id] = (
                                    deadline
                                )
                                table["picker_views"][player_id] = view
                                table["picker_handles"][player_id] = handle
                                table.setdefault("poison_tasks", {})[player_id] = (
                                    asyncio.create_task(
                                        self._witch_poison_timeout(
                                            guild, found_token, player_id, deadline
                                        )
                                    )
                                )
                            alive = True
                    if not alive:
                        self._witch_disable_view(view)
                        try:
                            await handle.edit(content="毒桃宴已取消。", view=view)
                        except Exception:
                            log.debug(
                                "rpsarena: could not retire the late poison picker"
                            )
                        failed_text = (
                            "天梯正在重启，请稍后再试。"
                            if self._unloaded
                            else "这桌毒桃宴已经结束了。"
                        )
                        break
                    await self._ttl_ephemeral(picker_interaction, handle)
                async with self._lock(guild):
                    if self._unloaded:
                        await self._witch_abort_locked(
                            guild, found_token, "天梯正在重启，请稍后再试。"
                        )
                        await self._witch_retire_delivered(
                            delivered, "毒桃宴已取消。"
                        )
                        reply = "天梯正在重启，请稍后再试。"
                    elif self._witch_tables.get(found_token) is not table:
                        await self._witch_retire_delivered(
                            delivered, "毒桃宴已取消。"
                        )
                        reply = failed_text or "这桌毒桃宴已经结束了。"
                    elif failed_text:
                        await self._witch_abort_locked(
                            guild, found_token, failed_text
                        )
                        reply = failed_text
                    elif table is not None and table.get("state") == "choosing":
                        await self._edit_witch_card(
                            guild,
                            table,
                            "念念正在下毒，等待两位客人选完。",
                            view=None,
                        )
                        # The joiner already gets the private poison picker; skip a
                        # second confirmation so the chat stays quiet.
                        reply = ""
                    else:
                        reply = "已赴宴，毒桃宴已开席。"
            except BaseException:
                try:
                    async with self._lock(guild):
                        if self._witch_tables.get(found_token) is table:
                            await self._witch_abort_locked(
                                guild, found_token, "毒桃宴已取消。"
                            )
                    await self._witch_retire_delivered(
                        delivered, "毒桃宴已取消。"
                    )
                except Exception:
                    log.exception(
                        "rpsarena: could not abort an interrupted witch join in guild %s",
                        guild.id,
                    )
                raise
        if reply:
            await self._reply(interaction, reply, ttl=WITCH_HINT_TTL)

    async def _witch_cancel(
        self,
        interaction: discord.Interaction,
        token: Optional[str] = None,
        *,
        panel_id: Optional[int] = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(
                interaction, "只能在服务器中使用。", ttl=WITCH_HINT_TTL
            )
            return
        cfg = self.config.guild(guild)
        user_id = int(interaction.user.id)
        reply = ""
        async with self._lock(guild):
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                if self._unloaded:
                    reply = "天梯正在重启，请稍后再试。"
                else:
                    found_token, table = self._witch_for_guild(guild.id)
                    if not int(data.get("message_id") or 0):
                        reply = "天梯尚未开启。"
                    elif panel_id is not None and int(
                        data.get("message_id") or 0
                    ) != int(panel_id):
                        reply = "这个面板已失效，请到最新的天梯面板操作。"
                    elif table is None:
                        reply = "当前没有毒桃宴。"
                    elif token is not None and str(token) != str(found_token):
                        reply = "这桌毒桃宴已经结束了。"
                    elif user_id != int(table.get("host_id") or 0):
                        reply = "只有设宴的人能撤席。"
                    elif table.get("state") != "waiting":
                        reply = "毒桃宴已经开席，不能撤席。"
                    else:
                        await self._witch_abort_locked(
                            guild, found_token, "毒桃宴已撤席。"
                        )
                        reply = "毒桃宴已撤席。"
        await self._reply(interaction, reply, ttl=WITCH_HINT_TTL)

    async def _witch_poison_pick(
        self,
        interaction: discord.Interaction,
        token: str,
        player_id: int,
        number: int,
    ) -> str:
        guild = interaction.guild
        if guild is None:
            return "只能在服务器中使用。"
        if int(interaction.user.id) != int(player_id):
            return "这不是你的毒药消息。"
        if not 1 <= int(number) <= int(WITCH_PEACHES):
            return "桃子编号不对。"
        async with self._lock(guild):
            if self._unloaded:
                return "天梯正在重启，请稍后再试。"
            table = self._witch_tables.get(token)
            if table is None or int(table.get("guild_id") or 0) != int(guild.id):
                return "这桌毒桃宴已经结束了。"
            if table.get("state") != "choosing":
                return "毒药已经选好了。"
            players = [int(player or 0) for player in (table.get("players") or [])]
            if int(player_id) not in players:
                return "你不在这一桌。"
            poisons = table.setdefault("poisons", {})
            if int(player_id) in poisons:
                return "你已经下过毒了。"
            deadline = (table.get("poison_deadlines") or {}).get(int(player_id))
            if deadline is not None and time.monotonic() >= float(deadline):
                return "下毒时间已到。"
            poisons[int(player_id)] = int(number)
            task = (table.get("poison_tasks") or {}).pop(int(player_id), None)
            if task is not None and not task.done():
                task.cancel()
            picker_view = (table.get("picker_views") or {}).pop(
                int(player_id), None
            )
            picker_handle = (table.get("picker_handles") or {}).pop(
                int(player_id), None
            )
            error = await self._witch_maybe_start_locked(guild, token)
            if error:
                self._witch_disable_view(picker_view)
                if picker_handle is not None:
                    try:
                        await picker_handle.edit(
                            content=error, view=picker_view
                        )
                    except Exception:
                        log.debug(
                            "rpsarena: could not retire the final poison picker"
                        )
                return error
        return ""

    async def _witch_poison_timeout(
        self,
        guild: discord.Guild,
        token: str,
        player_id: int,
        deadline: Optional[float] = None,
    ) -> None:
        try:
            if deadline is None:
                deadline = time.monotonic() + float(WITCH_POISON_TIMEOUT)
            while True:
                remaining = float(deadline) - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(remaining)
            async with self._lock(guild):
                if self._unloaded:
                    return
                table = self._witch_tables.get(token)
                if table is None or table.get("state") != "choosing":
                    return
                players = [
                    int(player or 0) for player in (table.get("players") or [])
                ]
                if int(player_id) not in players:
                    return
                poisons = table.setdefault("poisons", {})
                if int(player_id) in poisons:
                    return
                number = witch.auto_choice(range(1, int(WITCH_PEACHES) + 1))
                poisons[int(player_id)] = int(number)
                view = (table.get("picker_views") or {}).pop(int(player_id), None)
                handle = (table.get("picker_handles") or {}).pop(int(player_id), None)
                self._witch_disable_view(view)
                if handle is not None:
                    try:
                        await handle.edit(
                            content=f"时间到，念念替你选了 {number} 号。", view=None
                        )
                    except Exception:
                        log.debug("rpsarena: could not edit the poison picker")
                    picker_interaction = self._witch_interactions.get(token, {}).get(
                        int(player_id)
                    )
                    if picker_interaction is not None:
                        await self._ttl_ephemeral(
                            picker_interaction, handle, ttl=WITCH_CONFIRM_TTL
                        )
                await self._witch_maybe_start_locked(guild, token)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "rpsarena: poison timeout failed in guild %s",
                getattr(guild, "id", "?"),
            )
        finally:
            table = self._witch_tables.get(token)
            if table is not None:
                (table.get("poison_tasks") or {}).pop(int(player_id), None)

    async def _witch_maybe_start_locked(
        self, guild: discord.Guild, token: str
    ) -> str:
        if self._unloaded:
            return ""
        table = self._witch_tables.get(token)
        if table is None or table.get("state") != "choosing":
            return ""
        players = [int(player_id or 0) for player_id in (table.get("players") or [])]
        poisons = table.get("poisons") or {}
        if any(int(player_id) not in poisons for player_id in players):
            return ""
        current_task = asyncio.current_task()
        for task in (table.get("poison_tasks") or {}).values():
            if (
                task is not None
                and task is not current_task
                and not task.done()
            ):
                task.cancel()
        table["poison_tasks"] = {}
        first_id = witch.first_player(players)
        table["state"] = "playing"
        table["first_id"] = first_id
        table["turn_id"] = first_id
        table["turn_seq"] = 1
        table["eaten"] = []
        view = witch.WitchCardView(self, token, 1)
        view.sync([])
        view.message = self._witch_messages.get(token)
        table["card_view"] = view
        self._witch_views[token] = view
        await self._witch_persist(guild, table)
        if self._unloaded:
            return
        message = await self._edit_witch_card(
            guild,
            table,
            f"毒桃宴开席，轮到 <@{first_id}> 先吃，挑一颗。",
            view=view,
        )
        if self._unloaded or self._witch_tables.get(token) is not table:
            return ""
        if message is None:
            await self._witch_abort_locked(
                guild, token, "毒桃宴桌卡无法更新，本局取消。"
            )
            return "毒桃宴桌卡无法更新，本局取消。"
        view.message = message
        deadline = time.monotonic() + float(WITCH_TURN_TIMEOUT)
        table["turn_deadline"] = deadline
        table["turn_task"] = asyncio.create_task(
            self._witch_turn_timeout(guild, token, table["turn_seq"], deadline)
        )
        return ""

    async def _witch_bite(
        self,
        interaction: discord.Interaction,
        token: str,
        number: int,
        turn_seq: Optional[int] = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await self._reply(
                interaction, "只能在服务器中使用。", ttl=WITCH_HINT_TTL
            )
            return
        user_id = int(interaction.user.id)
        reply = ""
        async with self._lock(guild):
            table = self._witch_tables.get(token)
            if self._unloaded:
                reply = "天梯正在重启，请稍后再试。"
            elif table is None or int(table.get("guild_id") or 0) != int(guild.id):
                reply = "这桌毒桃宴已经结束了。"
            elif table.get("state") != "playing":
                reply = "这桌毒桃宴已经结束了。"
            elif turn_seq is not None and int(turn_seq) != int(
                table.get("turn_seq") or 0
            ):
                reply = "这张桌卡已经过期，请看最新桌卡。"
            elif user_id != int(table.get("turn_id") or 0):
                reply = "还没轮到你。"
            elif table.get("turn_deadline") is not None and time.monotonic() >= float(
                table.get("turn_deadline")
            ):
                reply = "这一回合时间已到。"
            elif int(number) < 1 or int(number) > int(WITCH_PEACHES):
                reply = "桃子编号不对。"
            elif int(number) in [
                int(eaten) for eaten in (table.get("eaten") or [])
            ]:
                reply = "这颗桃子已经吃掉了。"
            else:
                result = await self._witch_advance_locked(
                    guild, table, int(number), timeout=False
                )
                reply = str(result.get("reply") or "")
        if reply:
            await self._reply(
                interaction, reply, edit_original=True, ttl=WITCH_HINT_TTL
            )
        else:
            try:
                await interaction.delete_original_response()
            except Exception:
                log.debug("rpsarena: could not clear the witch bite response")

    async def _witch_turn_timeout(
        self,
        guild: discord.Guild,
        token: str,
        seq: int,
        deadline: Optional[float] = None,
    ) -> None:
        try:
            if deadline is None:
                deadline = time.monotonic() + float(WITCH_TURN_TIMEOUT)
            while True:
                remaining = float(deadline) - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(remaining)
            notice = ""
            target = None
            async with self._lock(guild):
                if self._unloaded:
                    return
                table = self._witch_tables.get(token)
                if table is None or table.get("state") != "playing":
                    return
                if int(table.get("turn_seq") or 0) != int(seq):
                    return
                choices = witch.remaining(table.get("eaten") or [])
                if not choices:
                    return
                loser_id = int(table.get("turn_id") or 0)
                target = self._witch_interactions.get(token, {}).get(loser_id)
                number = witch.auto_choice(choices)
                result = await self._witch_advance_locked(
                    guild, table, number, timeout=True
                )
                if result.get("finished"):
                    notice = str(result.get("reply") or "")
            if notice and target is not None and not self._unloaded:
                try:
                    handle = await target.followup.send(notice, ephemeral=True)
                    await self._ttl_ephemeral(target, handle)
                except Exception:
                    log.exception(
                        "rpsarena: could not deliver the witch timeout notice"
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "rpsarena: turn timeout failed in guild %s", getattr(guild, "id", "?")
            )

    async def _witch_advance_locked(
        self, guild: discord.Guild, table: dict, number: int, *, timeout: bool
    ) -> dict:
        """Apply one bite under the guild lock, updating the card and any timers."""
        if self._unloaded:
            return {"reply": "天梯正在重启，请稍后再试。", "finished": False}
        token = str(table.get("token") or "")
        player_id = int(table.get("turn_id") or 0)
        table.setdefault("eaten", []).append(int(number))
        poison = any(
            int(number) == int(pick)
            for pick in (table.get("poisons") or {}).values()
        )
        task = table.pop("turn_task", None)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        if poison:
            players = [int(player or 0) for player in (table.get("players") or [])]
            loser = player_id
            winner = witch.winner_of(players, loser)
            try:
                verdict = await self._witch_verdict_locked(
                    guild, table, loser, number, timeout=timeout
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception(
                    "rpsarena: could not prepare the witch verdict in guild %s",
                    guild.id,
                )
                refunded = await self._witch_abort_locked(
                    guild, token, "毒桃宴结算失败，押注已退回。"
                )
                return {
                    "reply": (
                        "毒桃宴结算失败，押注已退回。"
                        if refunded
                        else "毒桃宴结算失败，押注暂未退回，稍后会自动重试。"
                    ),
                    "finished": True,
                    "winner": winner,
                    "loser": loser,
                }
            final = {
                **table,
                "state": "finished",
                "turn_id": 0,
                "eaten": list(table.get("eaten") or []),
                "reveal": verdict["reveal"],
                "text": verdict["text"],
                "verdict": verdict,
            }
            if not await self._witch_persist(guild, final):
                refunded = await self._witch_abort_locked(
                    guild, token, "毒桃宴结算失败，押注已退回。"
                )
                return {
                    "reply": (
                        "毒桃宴结算失败，押注已退回。"
                        if refunded
                        else "毒桃宴结算失败，押注暂未退回，稍后会自动重试。"
                    ),
                    "finished": True,
                    "winner": winner,
                    "loser": loser,
                }
            self._witch_stop_locked(token, table)
            result_view = witch.WitchAgainView(self, players)
            self._track_view(result_view)
            self._witch_tables.pop(token, None)
            self._witch_interactions.pop(token, None)
            text = verdict["text"]
            message = await self._edit_witch_card(guild, final, text, view=result_view)
            for _ in range(2):
                if message is not None or self._unloaded:
                    break
                await asyncio.sleep(0.1)
                message = await self._edit_witch_card(
                    guild, final, text, view=result_view
                )
            result_view.message = message
            settled = await self._witch_settle_locked(guild, final)
            if message is not None and settled:
                new_text = str(final.get("text") or text)
                if new_text != text:
                    await self._edit_witch_card(
                        guild, final, new_text, view=result_view
                    )
                await self._witch_persist(guild, final)
                await self._witch_clear_token(guild, token)
            else:
                self._witch_pending_results[token] = {
                    "guild_id": int(guild.id),
                    "final": final,
                    "text": text,
                    "view": result_view,
                }
                self._witch_schedule_pending_retry(guild, token)
            self._witch_messages.pop(token, None)
            return {
                "reply": (
                    "时间到，你吃到了毒桃，自罚一杯。"
                    if timeout
                    else "你吃到了毒桃，自罚一杯。"
                ),
                "finished": True,
                "winner": winner,
                "loser": loser,
            }
        players = [int(player or 0) for player in (table.get("players") or [])]
        next_id = next(
            (int(player) for player in players if int(player) != player_id), player_id
        )
        next_seq = int(table.get("turn_seq") or 0) + 1
        table["turn_id"] = next_id
        table["turn_seq"] = next_seq
        old_view = table.get("card_view")
        if old_view is not None:
            old_view.stop()
        view = witch.WitchCardView(self, token, next_seq)
        view.sync(table.get("eaten") or [])
        view.message = self._witch_messages.get(token)
        table["card_view"] = view
        self._witch_views[token] = view
        await self._witch_persist(guild, table)
        if self._unloaded:
            return {"reply": "天梯正在重启，请稍后再试。", "finished": False}
        prefix = (
            f"时间到，{number} 号桃被塞进了 <@{player_id}> 的嘴里。\n"
            if timeout
            else ""
        )
        text = f"{prefix}轮到 <@{next_id}> 吃桃，挑一颗。"
        message = await self._edit_witch_card(guild, table, text, view=view)
        if self._unloaded or self._witch_tables.get(token) is not table:
            return {"reply": "天梯正在重启，请稍后再试。", "finished": False}
        if message is None:
            await self._witch_abort_locked(
                guild, token, "毒桃宴桌卡无法更新，本局取消。"
            )
            return {
                "reply": "毒桃宴桌卡无法更新，本局取消。",
                "finished": False,
            }
        view.message = message
        deadline = time.monotonic() + float(WITCH_TURN_TIMEOUT)
        table["turn_deadline"] = deadline
        table["turn_task"] = asyncio.create_task(
            self._witch_turn_timeout(guild, token, table["turn_seq"], deadline)
        )
        return {"reply": "", "finished": False}

    @staticmethod
    def _witch_card_published(message) -> bool:
        embeds = list(getattr(message, "embeds", None) or [])
        if not embeds:
            embed = getattr(message, "embed", None)
            if embed is not None:
                embeds = [embed]
        for embed in embeds:
            if "毒桃宴散场" in (getattr(embed, "description", "") or ""):
                return True
            if any(
                getattr(field, "name", "") == "毒药位置"
                for field in (getattr(embed, "fields", []) or [])
            ):
                return True
        return False

    async def _witch_recover_guild(
        self, guild: discord.Guild, record: dict
    ) -> None:
        """A table that was live when the cog unloaded is cancelled on load."""
        cfg = self.config.guild(guild)
        token = str((record or {}).get("token") or "")
        keep_record = False
        async with self._lock(guild):
            try:
                if not record:
                    return
                current = await cfg.witch_table()
                if not current or str(current.get("token") or "") != token:
                    keep_record = True
                    return
                if self._witch_for_guild(guild.id)[0]:
                    keep_record = True
                    return
                record = current
                table = self._witch_tables.pop(token, None)
                if table is not None:
                    self._witch_stop_locked(token, table)
                self._witch_interactions.pop(token, None)
                pending = self._witch_pending_results.get(token)
                if pending is not None:
                    if not await self._witch_publish_pending_result_locked(
                        guild, token, pending
                    ):
                        keep_record = True
                    elif not await self._witch_clear_token(guild, token):
                        keep_record = True
                    return
                if not await self._witch_reconcile_stored_locked(guild, record):
                    keep_record = True
            except asyncio.CancelledError:
                keep_record = True
                raise
            except Exception:
                keep_record = True
                log.exception("rpsarena: witch recovery failed in guild %s", guild.id)
            finally:
                if not keep_record:
                    if token:
                        await self._witch_clear_token(guild, token)
                    else:
                        try:
                            await cfg.witch_table.set({})
                        except Exception:
                            log.exception(
                                "rpsarena: could not clear the witch table in guild %s",
                                guild.id,
                            )
                self._witch_messages.pop(token, None)

    @commands.hybrid_command(name="黑暗决斗")
    @commands.guild_only()
    async def 黑暗决斗(self, ctx: commands.Context) -> None:
        """打开黑暗决斗面板（个人、排行榜、猜拳、断桥、二桃杀三士）。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令 /黑暗决斗。")
            return
        interaction = ctx.interaction
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        async with self._lock(guild):
            if self._unloaded:
                await self._reply(interaction, "天梯正在重启，请稍后再试。")
                return
            data = await self.config.guild(guild).all()
            if not await self._on_current_panel(interaction, data, command=True):
                return
            panel_id = int(data.get("message_id") or 0)
        view = self._track_view(HubHomeView(self, interaction.user.id, panel_id))
        embed = _hub_embed(
            "选择要前往的入口：\n"
            "个人：赛季战绩与每日救济金\n"
            "排行榜：本赛季积分排名\n"
            "游戏：猜拳、断桥与二桃杀三士"
        )
        try:
            await interaction.response.send_message(
                embed=embed, view=view, ephemeral=True
            )
        except (discord.HTTPException, discord.InteractionResponded):
            log.exception("rpsarena: could not open the duel hub")
            self._temp_views.discard(view)
            view.stop()
            await self._reply(interaction, "无法打开黑暗决斗面板，请重试。")

    @commands.hybrid_command(name="桃桃币")
    @commands.guild_only()
    async def 桃桃币(self, ctx: commands.Context) -> None:
        """查看自己当前有多少桃桃币。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令 /桃桃币。")
            return
        interaction = ctx.interaction
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        try:
            currency = await bank.get_currency_name(guild)
            balance = int(await bank.get_balance(interaction.user))
        except Exception:
            log.exception(
                "rpsarena: could not read the balance for %s", interaction.user.id
            )
            await self._reply(interaction, "暂时无法读取余额，请稍后再试。")
            return
        text = f"你现在有 {balance} {currency}。"
        await self._reply(interaction, text)

    @commands.hybrid_group(name="二桃杀三士", invoke_without_command=True)
    @commands.guild_only()
    async def 二桃杀三士(self, ctx: commands.Context) -> None:
        """二桃杀三士：两人九颗桃子的毒药对局。"""
        await ctx.send("请使用子命令：设宴、赴宴、撤宴。")

    @二桃杀三士.command(name="设宴")
    async def 二桃设宴(self, ctx: commands.Context) -> None:
        """摆下一桌毒桃宴。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await ctx.defer(ephemeral=True)
        await self._witch_open(ctx.interaction, command=True)

    @二桃杀三士.command(name="赴宴")
    async def 二桃赴宴(self, ctx: commands.Context) -> None:
        """赴当前等待中的毒桃宴。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await ctx.defer(ephemeral=True)
        await self._witch_join(ctx.interaction)

    @二桃杀三士.command(name="撤宴")
    async def 二桃撤宴(self, ctx: commands.Context) -> None:
        """设宴人撤掉等待中的毒桃宴。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await ctx.defer(ephemeral=True)
        await self._witch_cancel(ctx.interaction)

    @commands.hybrid_group(
        name="猜拳天梯管理", invoke_without_command=True, aliases=["rpsarena"]
    )
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def 猜拳天梯管理(self, ctx: commands.Context) -> None:
        """猜拳天梯管理：管理员命令（管理员）。"""
        await ctx.send("请使用子命令：开启、关闭、结算赛季、兑换码、消息清除。")

    @猜拳天梯管理.command(name="开启")
    @checks.admin_or_permissions(manage_guild=True)
    async def 开启(self, ctx: commands.Context) -> None:
        """开启猜拳天梯并发布面板（管理员）。"""
        await ctx.defer()
        await self._open(ctx)

    @猜拳天梯管理.command(name="关闭")
    @checks.admin_or_permissions(manage_guild=True)
    async def 关闭(self, ctx: commands.Context) -> None:
        """关闭猜拳天梯，退还未结算的押注（管理员）。"""
        await ctx.defer(ephemeral=True)
        await self._close(ctx)
        await ctx.send("天梯已关闭，未结算的押注已退回。")

    @猜拳天梯管理.command(name="结算赛季")
    @checks.admin_or_permissions(manage_guild=True)
    async def 结算赛季(self, ctx: commands.Context) -> None:
        """立即结算本赛季（管理员）。"""
        await ctx.defer(ephemeral=True)
        guild = ctx.guild
        if guild is None:
            raise commands.UserFeedbackCheckFailure("只能在服务器中使用。")
        if self._delivering:
            raise commands.UserFeedbackCheckFailure("上赛季奖励还在发放，请稍后再试。")
        if not await self._settle_season(guild, force=True):
            raise commands.UserFeedbackCheckFailure(
                "上赛季奖励还在发放，请稍后再试。"
                if self._delivering
                else "对局进行中，无法结算。"
            )
        await ctx.send("本赛季已结算。")

    @猜拳天梯管理.command(name="兑换码")
    @checks.admin_or_permissions(manage_guild=True)
    @app_commands.rename(rank="名次", code="兑换码")
    @app_commands.describe(rank="名次（1 到 10）", code="兑换码；省略则清空该名次")
    async def 兑换码(
        self, ctx: commands.Context, rank: int, code: Optional[str] = None
    ) -> None:
        """追加或清空某名次的兑换码（管理员）。"""
        await ctx.defer(ephemeral=True)
        guild = ctx.guild
        if guild is None:
            raise commands.UserFeedbackCheckFailure("只能在服务器中使用。")
        if rank < 1 or rank > len(PRIZES):
            raise commands.UserFeedbackCheckFailure(f"名次必须在 1 到 {len(PRIZES)} 之间。")
        cfg = self.config.guild(guild)
        async with self._lock(guild):
            codes = dict(await cfg.codes() or {})
            if code is None:
                codes.pop(str(rank), None)
                await cfg.codes.set(codes)
                reply = f"已清除第 {rank} 名的兑换码。"
            elif any(code in _code_queue(value) for value in codes.values()):
                reply = "该兑换码已在队列中。"
            else:
                queue = _code_queue(codes.get(str(rank)))
                queue.append(code)
                codes[str(rank)] = queue
                await cfg.codes.set(codes)
                reply = f"已加入第 {rank} 名的兑换码，当前存有 {len(queue)} 个"
        await ctx.send(reply)

    @猜拳天梯管理.command(name="消息清除")
    @checks.admin_or_permissions(manage_guild=True)
    @app_commands.rename(seconds="秒数")
    @app_commands.describe(seconds="多少秒后自动清除；0 为不清除，最小 60")
    async def 消息清除(
        self, ctx: commands.Context, seconds: Optional[int] = None
    ) -> None:
        """设置除主面板外消息的自动清除秒数（管理员）。"""
        await ctx.defer(ephemeral=True)
        guild = ctx.guild
        if guild is None:
            raise commands.UserFeedbackCheckFailure("只能在服务器中使用。")
        cfg = self.config.guild(guild)
        if seconds is None:
            current = int(await cfg.message_ttl() or 0)
            await ctx.send(
                "消息自动清除已关闭，消息将一直保留。"
                if current <= 0
                else f"除主面板外，消息会在 {current} 秒后自动清除。"
            )
            return
        if seconds != 0 and seconds < MIN_TTL:
            raise commands.UserFeedbackCheckFailure(
                f"秒数必须为 0（不清除）或 {MIN_TTL} 到 {MAX_TTL} 之间："
                f"低于 {MIN_TTL} 秒会删掉进行中的出拳提示和复仇确认框。"
            )
        if seconds > MAX_TTL:
            raise commands.UserFeedbackCheckFailure(f"秒数不能超过 {MAX_TTL}。")
        await cfg.message_ttl.set(seconds)
        if seconds == 0:
            await ctx.send("已关闭消息自动清除，消息将一直保留。")
        else:
            await ctx.send(f"已设置：除主面板外，消息在 {seconds} 秒后自动清除。")


# Imported after every package definition: bridge.py and witch.py read the
# constants above through the module at call time, so a test may still patch them.
from . import bridge, witch  # noqa: E402


async def setup(bot: Red) -> None:
    await bot.add_cog(RPSArena(bot))
