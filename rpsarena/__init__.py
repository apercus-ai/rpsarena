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
from redbot.core import Config, bank, checks, commands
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


def _standings(members: dict, season: int):
    rows = [
        (
            int(member_id),
            int(data.get("rating") or 0),
            int(data.get("wins") or 0),
            int(data.get("losses") or 0),
        )
        for member_id, data in members.items()
        if int(data.get("season") or 0) == season
        and int(data.get("wins") or 0) + int(data.get("losses") or 0) > 0
    ]
    rows.sort(key=lambda row: (-row[1], -row[2], row[3], row[0]))
    return rows


def _rank_line(position: int, member_id: int, rating: int, wins: int, losses: int) -> str:
    return f"{position}. <@{member_id}> — {rating} 分 {_tier(rating)}（{wins} 胜 {losses} 负）"


def _bank_member(guild: discord.Guild, user_id: int):
    # ponytail: bank reads only id, guild and display_name, so this stand-in can refund
    # players who left or are missing from the member cache. A cached Member is preferred.
    return guild.get_member(user_id) or types.SimpleNamespace(
        id=user_id, guild=guild, display_name=str(user_id)
    )


def _player_busy(matches: dict, player_id: int) -> bool:
    return any(
        player_id in (int(record.get("p1") or 0), int(record.get("p2") or 0))
        for record in matches.values()
    )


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
        for child in self.children:
            child.disabled = True
        self.stop()
        await interaction.response.edit_message(content=f"你选择了：{choice}", view=self)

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
    """The post-match popup. The loser's 复仇 button is live; everyone else's is grey."""

    def __init__(
        self,
        cog: "RPSArena",
        key: Tuple[int, int],
        loser_id: int,
        winner_id: int,
        stake: int,
        viewer_id: int,
        can_revenge: bool,
        loser_side: discord.Interaction,
        winner_side: discord.Interaction,
    ) -> None:
        super().__init__(timeout=REVENGE_TIMEOUT)
        self.cog = cog
        self.key = key
        self.loser_id = loser_id
        self.winner_id = winner_id
        self.stake = stake
        self.loser_side = loser_side
        self.winner_side = winner_side
        self.message = None
        self.embed = None
        self.revenge.disabled = viewer_id != loser_id or not can_revenge
        if self.revenge.disabled:
            self.revenge.style = discord.ButtonStyle.gray

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.loser_id

    @discord.ui.button(label="复仇", style=discord.ButtonStyle.success, custom_id="rpsarena_revenge")
    async def revenge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        button.disabled = True
        button.style = discord.ButtonStyle.gray
        await interaction.response.edit_message(view=self)
        try:
            await self.cog._revenge_clicked(interaction, self)
        finally:
            # This popup has served its purpose; drop it from the safety net.
            self.cog._discard_view(self)

    async def on_timeout(self) -> None:
        self.cog._discard_view(self)
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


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
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass
def _lobby_link(guild_id: int, data: dict) -> discord.ui.Button:
    return discord.ui.Button(
        label="返回大厅",
        url=f"https://discord.com/channels/{guild_id}/{data['channel_id']}/{data['message_id']}",
    )


class InvitationView(discord.ui.View):
    def __init__(self, cog: "RPSArena", guild_id: int, data: dict, token: str, wait: int):
        super().__init__(timeout=wait + 5)
        self.cog = cog
        self.token = token
        self.add_item(_lobby_link(guild_id, data))

    @discord.ui.button(label="接受挑战", style=discord.ButtonStyle.green)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        await self.cog._accept(interaction, self.token)

    @discord.ui.button(label="取消挑战", style=discord.ButtonStyle.gray)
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

    @discord.ui.button(label="挑战", style=discord.ButtonStyle.green, custom_id="rpsarena_challenge")
    async def challenge(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_challenge(interaction)

    @discord.ui.button(label="应战", style=discord.ButtonStyle.blurple, custom_id="rpsarena_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_accept(interaction)

    @discord.ui.button(label="领取", style=discord.ButtonStyle.green, custom_id="rpsarena_claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_claim(interaction)

    @discord.ui.button(label="排行榜", style=discord.ButtonStyle.gray, custom_id="rpsarena_leaderboard")
    async def leaderboard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._on_leaderboard(interaction)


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
            message_ttl=DEFAULT_TTL,
        )
        self.config.register_member(rating=START_RATING, wins=0, losses=0, season=0, claim_day=0)
        # A global bank shares one balance per user, so the allowance is per user too.
        self.config.register_user(claim_day=0)
        # Red re-executes the module on reload, so the locks live on the bot object.
        self._locks = bot.__dict__.setdefault("_rpsarena_locks", {})
        self._views: Dict[int, ArenaView] = {}
        self._again = NextChallengeView(self)
        self._challenges: Dict[Tuple[int, str], discord.Interaction] = {}
        self._expiry: Dict[Tuple[int, str], asyncio.Task] = {}
        self._recovery_task: Optional[asyncio.Task] = None
        self._season_task: Optional[asyncio.Task] = None
        self._round_views = set()
        self._accept_views = set()
        self._temp_views = set()
        # The live message of each match, so an edit never depends on the stored id.
        self._match_messages: Dict[str, discord.Message] = {}
        # Revenge offers live only in memory: no money has moved before acceptance, so a
        # restart simply drops them. Keyed by (guild_id, loser_id).
        self._revenges: Dict[Tuple[int, int], dict] = {}
        self._revenge_views = set()
        # Scheduled deletions for non-panel messages. Keyed by message id so an edit
        # re-arms the timer; followup deletions are fire-and-forget.
        self._ttl_tasks: Dict[int, asyncio.Task] = {}
        self._ttl_followups: set = set()
        self._delivering = False
        self._unloaded = False

    async def cog_load(self) -> None:
        self._unloaded = False
        if self._again.is_finished():
            self._again = NextChallengeView(self)
        self.bot.add_view(self._again)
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
                if data.get("matches") or stale:
                    waiting.append((guild_id, data))
                continue
            if stale:
                await self._end_invites(guild, data, "重启后挑战已失效")
                await self._refresh(guild)
            if data.get("matches"):
                await self._recover_guild(guild)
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
        self._forget_revenges_all()
        for task in list(self._ttl_tasks.values()):
            task.cancel()
        self._ttl_tasks.clear()
        if self._recovery_task is not None:
            self._recovery_task.cancel()
        if self._season_task is not None:
            self._season_task.cancel()
        for view in self._views.values():
            view.stop()  # also unregisters it, so the panel buttons stop working

    def _lock(self, guild: discord.Guild) -> asyncio.Lock:
        return self._locks.setdefault(guild.id, asyncio.Lock())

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

    def _retire_offer(self, key: Tuple[int, int], offer: dict) -> None:
        if self._revenges.get(key) is offer:
            self._revenges.pop(key, None)
        self._cancel_expire(offer)
        # A retired offer kills its dialog: a stale button must never answer a
        # newer offer that reused the key.
        self._discard_view(offer.get("response_view"))

    def _forget_revenges(self, guild_id: int) -> None:
        for key in [key for key in self._revenges if key[0] == guild_id]:
            offer = self._revenges.get(key)
            if offer is not None:
                self._retire_offer(key, offer)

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
        # revenge dialogs; clamp instead of trusting the stored value.
        if 0 < ttl < MIN_TTL:
            return MIN_TTL
        return ttl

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
            if state_key is not None and await self._match_live(guild, {"token": state_key}):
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

    async def _ttl_ephemeral(self, interaction: discord.Interaction, handle=None) -> None:
        """Delete an ephemeral message after the TTL. Ephemeral cleanup rides the
        interaction webhook, so it stops working once the token expires; a miss is fine."""
        guild = getattr(interaction, "guild", None)
        ttl = await self._guild_ttl(guild)
        if ttl <= 0:
            return
        task = asyncio.create_task(
            self._ttl_ephemeral_sweep(interaction, handle, ttl)
        )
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

    async def _revenge_note(self, guild: discord.Guild, offer: dict, text: str) -> None:
        """Append a status line to the loser's result popup, falling back to a followup."""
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
        interaction = offer.get("loser_interaction")
        if interaction is not None:
            try:
                await interaction.followup.send(text, ephemeral=True)
            except Exception:
                log.debug("rpsarena: could not reach the revenge loser")

    def _panel_channel(self, guild: discord.Guild, data: dict):
        return guild.get_channel(int(data.get("channel_id") or 0))

    async def _reply(
        self, interaction: discord.Interaction, text: str, *, edit_original: bool = False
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
        await self._ttl_ephemeral(interaction, handle)

    async def _embed(self, guild: discord.Guild, data: dict) -> discord.Embed:
        currency = await bank.get_currency_name(guild)
        embed = discord.Embed(title="桃桃市 · 地下赌场", color=discord.Color.gold())
        rows = _standings(await self.config.all_members(guild), int(data.get("season") or 0))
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
                try:
                    message = await channel.fetch_message(record["message_id"])
                    await message.edit(embed=embed, view=view)
                    # The closing edit is the invitation's last activity: TTL follows.
                    self._schedule_delete(message, guild)
                except discord.NotFound:
                    continue
                except Exception:
                    log.exception("rpsarena: could not close invitation %s", record["message_id"])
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
        self, guild: discord.Guild, match: dict, taken: Optional[List[bool]] = None
    ) -> bool:
        """Refund each player whose stake is proven taken, clearing the flags afterwards.
        A charged flag proves the stake was taken; only a lone taking flag relies on the
        balance. The caller holds the guild lock. Returns False while a refund fails."""
        cfg = self.config.guild(guild)
        token = match.get("token")
        record = dict(await cfg.matches() or {}).get(token) or match
        stake = int(record.get("stake") or 0)
        charged = [bool(flag) for flag in (record.get("charged") or [])][:2]
        charged += [False] * (2 - len(charged))
        taking = [bool(flag) for flag in (record.get("taking") or [])][:2]
        taking += [False] * (2 - len(taking))
        if taken is not None:
            # The caller saw these withdrawals return, so their outcome write may be lost.
            for index in range(2):
                if bool(taken[index]):
                    charged[index] = True
                    taking[index] = False
        refunding = [bool(flag) for flag in (record.get("refunding") or [])][:2]
        refunding += [False] * (2 - len(refunding))
        before = record.get("before") or []
        settled = True

        async def save() -> None:
            matches = dict(await cfg.matches() or {})
            if token not in matches:
                return
            matches[token] = {
                **record,
                "charged": charged,
                "taking": taking,
                "refunding": refunding,
            }
            await cfg.matches.set(matches)

        for index, key in enumerate(("p1", "p2")):
            player_id = int(record.get(key) or 0)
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
            season = int(data.get("season") or 0)
            winner_cfg = self.config.member_from_ids(guild.id, winner_id)
            loser_cfg = self.config.member_from_ids(guild.id, loser_id)
            winner_data = await winner_cfg.all()
            loser_data = await loser_cfg.all()
            # A rating left over from an earlier season was already reset in the summary.
            winner_rating = int(winner_data.get("rating") or 0)
            if int(winner_data.get("season") or 0) != season:
                winner_rating = START_RATING
            loser_rating = int(loser_data.get("rating") or 0)
            if int(loser_data.get("season") or 0) != season:
                loser_rating = START_RATING
            expected = 1 / (1 + 10 ** ((loser_rating - winner_rating) / 400))
            delta = max(1, round(K_FACTOR * (1 - expected)))
            loser_new = max(0, loser_rating - delta)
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
            matches = dict(data["matches"])
            matches[token] = verdict
            # Verdict, text, prize and pool fee are one write, so the fee can never be added
            # twice and _reconcile can tell a prize that is still owed from one already paid.
            await cfg.set(
                {
                    **data,
                    "matches": matches,
                    "pool": int(data.get("pool") or 0) + fee,
                }
            )
            # Only the ladder keys are written: a whole-group write from these reads would
            # revert claim_day and anything else written while the match was running.
            await winner_cfg.rating.set(winner_rating + delta)
            await winner_cfg.wins.set(int(winner_data.get("wins") or 0) + 1)
            await winner_cfg.season.set(season)
            await loser_cfg.rating.set(loser_new)
            await loser_cfg.losses.set(int(loser_data.get("losses") or 0) + 1)
            await loser_cfg.season.set(season)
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
            if _player_busy(data.get("matches") or {}, interaction.user.id):
                await self._reply(interaction, "你已有对局正在进行，无法发起挑战。")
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
            if _player_busy(data.get("matches") or {}, interaction.user.id):
                await self._reply(
                    interaction, "你已有对局正在进行，无法发起挑战。", edit_original=True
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
            reply += "公开邀请发送失败，其他人仍可通过大厅或 /猜拳天梯 应战。"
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
            if _player_busy(data.get("matches") or {}, user_id):
                await self._reply(interaction, "你已有对局正在进行，无法应战。")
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
                if _player_busy(matches, user_id):
                    reply = "你已有对局正在进行，无法应战。"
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
        guild = interaction.guild
        if guild is None:
            await self._reply(interaction, "只能在服务器中使用。")
            return
        reply = ""
        async with self._lock(guild):
            data = await self.config.guild(guild).all()
            if not await self._on_current_panel(interaction, data, command=command):
                return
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
        await self._reply(interaction, reply)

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
        rows = _standings(
            await self.config.all_members(guild), int(data.get("season") or 0)
        )
        lines = [_rank_line(index + 1, *row) for index, row in enumerate(rows[:10])]
        own = next((index for index, row in enumerate(rows) if row[0] == interaction.user.id), None)
        if own is None:
            lines.append("你还没有战绩")
        else:
            lines.append(f"你的排名：{_rank_line(own + 1, *rows[own])}")
        await self._reply(interaction, "\n".join(lines))

    async def _answer(self, ctx: commands.Context, text: str) -> None:
        if ctx.interaction is None:
            await ctx.send(text)
        elif ctx.interaction.response.is_done():
            await ctx.interaction.followup.send(text, ephemeral=True)
        else:
            await ctx.interaction.response.send_message(text, ephemeral=True)

    async def _on_record(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        data = await self.config.guild(guild).all()
        season = int(data.get("season") or 0)
        member_cfg = self.config.member_from_ids(guild.id, ctx.author.id)
        member_data = await member_cfg.all()
        if int(member_data.get("season") or 0) == season:
            rating = int(member_data.get("rating") or 0)
            wins = int(member_data.get("wins") or 0)
            losses = int(member_data.get("losses") or 0)
        else:
            rating = START_RATING
            wins = 0
            losses = 0
        claim_cfg = (
            self.config.user(ctx.author)
            if await bank.is_global()
            else member_cfg
        )
        claimed = int(await claim_cfg.claim_day() or 0) == _beijing_day(time.time())
        await self._answer(
            ctx,
            f"本赛季积分 {rating} 分（{_tier(rating)}），{wins} 胜 {losses} 负。"
            f"今日救济金：{'已领取' if claimed else '未领取'}。",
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

    async def _cancel_challenge(self, ctx: commands.Context) -> None:
        await self._answer(ctx, await self._cancel_pending(ctx.guild, ctx.author.id))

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
        season = int(await self.config.guild(guild).season() or 0)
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
            view = ResultView(
                self,
                key,
                loser_id,
                winner_id,
                stake,
                viewer_id,
                can_revenge,
                side,
                winner_side,
            )
            self._revenge_views.add(view)
            try:
                handle = await side.followup.send(
                    embed=embed, view=view, ephemeral=True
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
            view.embed = embed
            await self._ttl_ephemeral(side, handle)

    async def _revenge_expire(self, guild: discord.Guild, key: Tuple[int, int]) -> None:
        try:
            await asyncio.sleep(REVENGE_TIMEOUT)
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
            self._discard_view(offer.get("response_view"))
            await self._revenge_note(guild, offer, "对方未回应，复仇申请已过期。")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("rpsarena: revenge expiry failed")

    async def _revenge_clicked(
        self, interaction: discord.Interaction, view: ResultView
    ) -> None:
        """The loser pressed 复仇. Register an in-memory offer (no money has moved yet)
        and hand the winner a live accept/decline dialog."""
        guild = interaction.guild
        if guild is None:
            return
        key = view.key
        if self._revenges.get(key) is not None:
            return  # a double press raced the edit; the request is already out
        cfg = self.config.guild(guild)
        error = ""
        async with self._lock(guild):
            if self._revenges.get(key) is not None:
                return
            if self._unloaded:
                error = "天梯正在重启，请稍后再试。"
            else:
                data = await cfg.all()
                if not int(data.get("message_id") or 0):
                    error = "天梯尚未开启。"
                elif _player_busy(
                    data.get("matches") or {}, view.loser_id
                ) or _player_busy(data.get("matches") or {}, view.winner_id):
                    error = "双方中已有人进入对局，无法发起复仇。"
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
                return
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
                    self._retire_offer(key, offer)
            await self._revenge_note(guild, offer, "无法联系对方，复仇未送达。")
            return
        response_view.message = handle
        await self._ttl_ephemeral(offer["winner_interaction"], handle)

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
            if (
                offer is not None
                and offer.get("status") == "offered"
                and offer.get("id") == offer_id
                and interaction.user.id == int(offer.get("winner_id") or 0)
            ):
                offer["status"] = "declined"
                declined = offer
                self._retire_offer(key, offer)
            if declined is not None:
                await self._revenge_note(guild, declined, "对方拒绝了您的复仇申请。")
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
                self._retire_offer(key, offer)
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
                    elif _player_busy(matches, loser_id) or _player_busy(matches, winner_id):
                        error = "双方中已有人进入对局，复仇已取消。"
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
                    self._retire_offer(key, offer)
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
            if data.get("matches"):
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
                    }
                )
                self._forget_challenges(guild.id)
                self._forget_revenges(guild.id)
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
            if not int(data.get("channel_id") or 0) or not int(data.get("message_id") or 0):
                continue
            if data.get("matches"):
                continue  # the settlement happens after every match finishes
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
            if data.get("matches"):
                raise commands.UserFeedbackCheckFailure("有未结算的对局，无法重开天梯。")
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
        failed = False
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
            if not failed:
                await self._delete_panel(guild)
                await cfg.pending.set({})
                await cfg.channel_id.set(0)
                await cfg.message_id.set(0)
                self._forget_challenges(guild.id)
                self._forget_revenges(guild.id)
        if not failed:
            await self._end_invites(guild, data, "天梯已关闭", reopen=False)
        for record in settled:
            self._match_messages.pop(record.get("token"), None)
        if failed:
            # The refunded matches left the counts changed even though the close was refused.
            await self._refresh(guild)
            raise commands.UserFeedbackCheckFailure(
                "押注暂时无法结清，天梯未关闭，请稍后重试。"
            )

    @commands.hybrid_group(name="猜拳天梯", invoke_without_command=True)
    @commands.guild_only()
    async def 猜拳天梯(self, ctx: commands.Context) -> None:
        """猜拳天梯：石头剪刀布排位赛。"""
        await ctx.send("请使用子命令：排行榜、我的战绩、每日领取、挑战、应战、取消挑战。")

    @猜拳天梯.command(name="排行榜")
    async def 排行榜(self, ctx: commands.Context) -> None:
        """查看排行榜。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await self._on_leaderboard(ctx.interaction, command=True)

    @猜拳天梯.command(name="我的战绩")
    async def 我的战绩(self, ctx: commands.Context) -> None:
        """查看本赛季战绩与今日救济金状态。"""
        await ctx.defer(ephemeral=True)
        await self._on_record(ctx)

    @猜拳天梯.command(name="每日领取")
    async def 每日领取(self, ctx: commands.Context) -> None:
        """领取每日救济金。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await self._on_claim(ctx.interaction, command=True)

    @猜拳天梯.command(name="挑战")
    async def 挑战(self, ctx: commands.Context) -> None:
        """发起挑战。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await self._on_challenge(ctx.interaction, command=True)

    @猜拳天梯.command(name="应战")
    async def 应战(self, ctx: commands.Context) -> None:
        """应战他人的挑战。"""
        if ctx.interaction is None:
            await ctx.send("请使用斜杠命令，或点击面板上的按钮。")
            return
        await self._on_accept(ctx.interaction, command=True)

    @猜拳天梯.command(name="取消挑战")
    async def 取消挑战(self, ctx: commands.Context) -> None:
        """取消自己等待应战的挑战。"""
        await ctx.defer(ephemeral=True)
        await self._cancel_challenge(ctx)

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


async def setup(bot: Red) -> None:
    await bot.add_cog(RPSArena(bot))
