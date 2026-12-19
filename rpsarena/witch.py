"""二桃杀三士 rules, table cards and private poison picker.

Pure helpers plus the Discord views. The package constants are read through the
``rpsarena`` module at call time, so a test may patch them and the rules follow.
"""
from __future__ import annotations

import random
import re
from typing import Any, Dict, List, Optional, Sequence

import discord

import rpsarena


def remaining(eaten: Sequence[int]) -> List[int]:
    """The peach numbers still on the table, in order."""
    eaten_set = {int(number) for number in eaten}
    return [
        number
        for number in range(1, int(rpsarena.WITCH_PEACHES) + 1)
        if number not in eaten_set
    ]


def auto_choice(options: Sequence[int]) -> int:
    """Pick one of the given numbers, used when a player times out."""
    return int(random.choice(list(options)))


def pot_split(stake: int, players: int) -> Tuple[int, int]:
    """Return (winner prize, pool fee) for a pot of stake * players."""
    pot = int(stake) * int(players)
    fee = pot * int(rpsarena.WITCH_FEE_PERCENT) // 100
    return pot - fee, fee


def streak_bonus(loser_win_streak: int, winner_loss_streak: int) -> Tuple[int, int]:
    """Extra chips from the loser: ending a win run and ending a losing run."""
    minimum = int(rpsarena.WITCH_STREAK_MIN)
    unit = int(rpsarena.WITCH_STREAK_UNIT)
    ended = int(loser_win_streak) * unit if int(loser_win_streak) >= minimum else 0
    comeback = (
        int(winner_loss_streak) * unit
        if int(winner_loss_streak) >= minimum
        else 0
    )
    return ended, comeback


def next_streak(
    win_streak: int, loss_streak: int, best_win_streak: int, won: bool
) -> Tuple[int, int, int]:
    """Return (win_streak, loss_streak, best_win_streak) after one result."""
    if won:
        new_win = int(win_streak) + 1
        return new_win, 0, max(int(best_win_streak), new_win)
    return 0, int(loss_streak) + 1, int(best_win_streak)


def leaderboard_rows(members: dict, limit: Optional[int] = None) -> List[dict]:
    """二桃榜 rows: wins first, then win rate, then best streak, then id."""
    rows = []
    for member_id, data in (members or {}).items():
        data = data or {}
        wins = int(data.get("witch_wins") or 0)
        losses = int(data.get("witch_losses") or 0)
        games = wins + losses
        if games <= 0:
            continue
        rows.append(
            {
                "id": int(member_id),
                "wins": wins,
                "losses": losses,
                "games": games,
                "rate": wins * 100 // games,
                "win_streak": int(data.get("witch_win_streak") or 0),
                "loss_streak": int(data.get("witch_loss_streak") or 0),
                "best": int(data.get("witch_best_win_streak") or 0),
            }
        )
    rows.sort(
        key=lambda row: (
            -row["wins"],
            -row["wins"] / row["games"],
            -row["best"],
            row["id"],
        )
    )
    return rows if limit is None else rows[: int(limit)]


def first_player(players: Sequence[int]) -> int:
    """Randomly decide which of the two guests eats first."""
    return int(random.choice(list(players)))


def poison_reveal(poisons: Dict[int, int], players: Sequence[int]) -> str:
    """Describe where each poison was placed, merging a collision into one line."""
    grouped: Dict[int, List[int]] = {}
    for player_id in players:
        number = int(poisons.get(int(player_id), 0))
        if number <= 0:
            continue
        grouped.setdefault(number, []).append(int(player_id))
    lines = []
    for number in sorted(grouped):
        owners = grouped[number]
        if len(owners) > 1:
            lines.append(f"{number} 号 · 两人都下了毒")
        else:
            lines.append(f"{number} 号 · <@{owners[0]}> 下的毒")
    return "\n".join(lines) or "无人下毒"


def winner_of(players: Sequence[int], eater_id: int) -> int:
    """The other guest wins when ``eater_id`` bites a poisoned peach."""
    for player_id in players:
        if int(player_id) != int(eater_id):
            return int(player_id)
    return int(eater_id)


def peach_grid(eaten: Sequence[int]) -> str:
    """Nine numbered peaches in three rows; eaten numbers are marked."""
    eaten_set = {int(number) for number in eaten}
    cells = [
        f"{number} ❌" if number in eaten_set else f"{number} 🍑"
        for number in range(1, int(rpsarena.WITCH_PEACHES) + 1)
    ]
    rows = ["　".join(cells[index : index + 3]) for index in range(0, len(cells), 3)]
    return "\n".join(rows)


def table_embed(record: dict, text: str, currency: str) -> discord.Embed:
    """The public card for a table, from waiting through the final reveal."""
    embed = discord.Embed(
        title="二桃杀三士 · 毒桃宴", description=text, color=discord.Color.gold()
    )
    players = [int(player_id or 0) for player_id in (record.get("players") or [])]
    count = len(players)
    stake = int(record.get("stake") or int(rpsarena.WITCH_STAKE))
    prize, fee = pot_split(stake, int(rpsarena.WITCH_PLAYERS))
    embed.add_field(
        name="人数",
        value=f"{count}/{int(rpsarena.WITCH_PLAYERS)} 人",
        inline=True,
    )
    embed.add_field(
        name="押注",
        value=(
            f"每人 {stake} {currency} · 赢家 {prize} {currency}，"
            f"{fee} {currency} 进奖池"
        ),
        inline=True,
    )
    embed.add_field(
        name="桃子",
        value=peach_grid(record.get("eaten") or []),
        inline=False,
    )
    if record.get("reveal"):
        embed.add_field(
            name="毒药位置", value=str(record.get("reveal")), inline=False
        )
    if record.get("state") == "playing" and int(record.get("turn_id") or 0):
        embed.add_field(
            name="轮到",
            value=f"<@{int(record.get('turn_id') or 0)}>",
            inline=True,
        )
    return embed


class WitchInviteView(discord.ui.View):
    """The waiting card's buttons. The token is bound here; the cog re-checks
    the table state and the actor under the guild lock."""

    def __init__(self, cog: Any, token: str) -> None:
        super().__init__(timeout=float(rpsarena.WITCH_WAIT) + 5.0)
        self.cog = cog
        self.token = str(token)

    @discord.ui.button(label="赴宴", style=discord.ButtonStyle.green)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.cog._witch_join(interaction, self.token)

    @discord.ui.button(label="撤宴", style=discord.ButtonStyle.gray)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.cog._witch_cancel(interaction, self.token)


class WitchCardView(discord.ui.View):
    """The eating buttons on the public card. The turn number is bound into each
    button, so a click from an older card cannot act on a newer turn."""

    def __init__(self, cog: Any, token: str, turn_seq: int = 0) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.token = str(token)
        self.turn_seq = int(turn_seq)
        for number in range(1, int(rpsarena.WITCH_PEACHES) + 1):
            button = discord.ui.Button(
                label=str(number),
                style=discord.ButtonStyle.blurple,
                custom_id=(
                    f"rpsarena_witch_{self.token}_{self.turn_seq}_{number}"
                ),
                row=(number - 1) // 5,
            )
            button.callback = self._callback(number, self.turn_seq)
            self.add_item(button)

    def sync(self, eaten: Sequence[int]) -> None:
        """Disable every number that has already been eaten."""
        eaten_set = {int(number) for number in eaten}
        for child in self.children:
            try:
                number = int(getattr(child, "label", ""))
            except (TypeError, ValueError):
                continue
            child.disabled = number in eaten_set

    def _callback(self, number: int, turn_seq: int):
        async def callback(interaction: discord.Interaction) -> None:
            # thinking=True creates a separate ephemeral response; without it a
            # component defer is a message update whose original response is the
            # public table card, and deleting it would remove the card.
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.cog._witch_bite(
                interaction, self.token, number, turn_seq
            )

        return callback


class WitchPoisonView(discord.ui.View):
    """One guest's private poison picker. Only that guest may press it."""

    def __init__(self, cog: Any, token: str, player_id: int) -> None:
        super().__init__(timeout=float(rpsarena.WITCH_POISON_TIMEOUT) + 5.0)
        self.cog = cog
        self.token = str(token)
        self.player_id = int(player_id)
        self.message = None
        for number in range(1, int(rpsarena.WITCH_PEACHES) + 1):
            button = discord.ui.Button(
                label=str(number),
                style=discord.ButtonStyle.blurple,
                custom_id=f"rpsarena_witch_poison_{self.token}_{number}",
                row=(number - 1) // 5,
            )
            button.callback = self._callback(number)
            self.add_item(button)

    def disable_all(self) -> None:
        for child in self.children:
            child.disabled = True

    async def _pick(self, interaction: discord.Interaction, number: int) -> None:
        if int(interaction.user.id) != self.player_id:
            await interaction.response.send_message(
                "这不是你的毒药消息。", ephemeral=True
            )
            await self.cog._ttl_ephemeral(
                interaction, ttl=rpsarena.WITCH_HINT_TTL
            )
            return
        await interaction.response.defer(ephemeral=True)
        error = await self.cog._witch_poison_pick(
            interaction, self.token, self.player_id, number
        )
        if error:
            handle = await interaction.followup.send(error, ephemeral=True)
            await self.cog._ttl_ephemeral(
                interaction, handle, ttl=rpsarena.WITCH_HINT_TTL
            )
            return
        self.disable_all()
        self.stop()
        # 念念 is the witch hosting the table; this message stays private so the
        # other guest never learns which peach was poisoned. Drop the 1-9
        # buttons and let the confirmation clear itself after 30 seconds.
        await interaction.edit_original_response(
            content=f"念念给 {number} 号桃下了毒，别让对家看见。",
            view=None,
        )
        if self.message is not None:
            await self.cog._ttl_ephemeral(
                interaction, self.message, ttl=rpsarena.WITCH_CONFIRM_TTL
            )

    def _callback(self, number: int):
        async def callback(interaction: discord.Interaction) -> None:
            await self._pick(interaction, number)

        return callback


def again_players(message: Any) -> frozenset:
    """Read the two guests from a result card embed so the persistent fallback
    can check membership after the per-message view expired or the bot reloaded."""
    if message is None:
        return frozenset()
    embeds = getattr(message, "embeds", None)
    if not embeds:
        embed = getattr(message, "embed", None)
        embeds = [embed] if embed is not None else []
    players = set()
    for embed in embeds:
        texts = [getattr(embed, "description", "") or ""]
        for field in getattr(embed, "fields", None) or []:
            texts.append(getattr(field, "value", "") or "")
        for text in texts:
            players.update(
                int(match) for match in re.findall(r"<@!?(\d+)>", str(text))
            )
    return frozenset(players)


_DEFAULT_TIMEOUT = object()


class WitchAgainView(discord.ui.View):
    """The 再来一局 button on the result card. Only the two guests may press it;
    pressing it opens a fresh invitation with the presser as host. The
    per-message view carries the player set; the persistent no-player fallback
    reads it from the result embed."""

    def __init__(
        self,
        cog: Any,
        players: Sequence[int] = (),
        *,
        timeout: Any = _DEFAULT_TIMEOUT,
    ) -> None:
        if timeout is _DEFAULT_TIMEOUT:
            timeout = float(rpsarena.REVENGE_TIMEOUT)
        super().__init__(timeout=timeout)
        self.cog = cog
        self.players = frozenset(int(player_id) for player_id in players)
        self.message = None
        self._busy = False

    @discord.ui.button(
        label="再来一局",
        style=discord.ButtonStyle.green,
        custom_id="rpsarena_witch_again",
    )
    async def again(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        players = self.players or again_players(interaction.message)
        if int(interaction.user.id) not in players:
            await interaction.response.send_message(
                "这一局不是你参加的。", ephemeral=True
            )
            await self.cog._ttl_ephemeral(
                interaction, ttl=rpsarena.WITCH_HINT_TTL
            )
            return
        if self._busy:
            await interaction.response.send_message(
                "正在摆下一桌，请稍候。", ephemeral=True
            )
            await self.cog._ttl_ephemeral(
                interaction, ttl=rpsarena.WITCH_HINT_TTL
            )
            return
        self._busy = True
        try:
            await interaction.response.defer(ephemeral=True)
            opened = await self.cog._witch_open(interaction, command=True)
        finally:
            self._busy = False
        if not opened or not self.players:
            return
        button.disabled = True
        self.stop()
        self.cog._temp_views.discard(self)
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass
