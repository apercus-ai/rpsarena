"""断桥 rules, the private bridge-pick view and the basic table card.

This module holds pure helpers only: no cog framework, no mixin, no state
machine class. The package constants are read through the ``rpsarena``
module at call time, so a test may patch them and the rules follow.
"""
from __future__ import annotations

import random
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import discord

import rpsarena


def table_size(players: int) -> int:
    """The number of bridges for a table of n players: min(n + 1, 8)."""
    return min(int(players) + 1, int(rpsarena.BRIDGE_MAX_PLAYERS))


def rounds_for(players: int) -> int:
    """The number of rounds a table of n players plays."""
    return int(rpsarena.BRIDGE_ROUNDS.get(int(players), 3))


def shuffled_values(bridges: int) -> List[int]:
    """The value of each bridge this round: the fixed set, shuffled."""
    values = list(rpsarena.BRIDGE_VALUES.get(int(bridges), ()))
    random.shuffle(values)
    return values


def round_points(picks: Dict[int, int], values: Sequence[int]) -> Dict[int, int]:
    """Score one round. ``picks`` maps a player id to a 1-based bridge number.
    Two or more pickers on one bridge collapse it; a solo picker scores that
    bridge's value; a missing pick scores nothing."""
    counts: Dict[int, int] = {}
    for bridge_no in picks.values():
        counts[bridge_no] = counts.get(bridge_no, 0) + 1
    points: Dict[int, int] = {}
    for player_id, bridge_no in picks.items():
        if counts[bridge_no] == 1 and 1 <= bridge_no <= len(values):
            points[int(player_id)] = int(values[bridge_no - 1])
    return points


def settle_amounts(
    total: int, scores: Sequence[int]
) -> Tuple[List[int], int, int]:
    """Split the prize pool of a table by score. Returns the amount per seat,
    the 10% fee, and the floor-division leftover that stays in the pool.

    A tie merges the shares of the ranks it occupies and splits them evenly.
    The caller refunds an all-zero table before reaching this helper."""
    count = len(scores)
    fee = int(total) * 10 // 100
    prize = int(total) - fee
    splits = list(rpsarena.BRIDGE_SPLITS.get(count, ()))
    amounts = [0] * count
    order = sorted(range(count), key=lambda seat: (-int(scores[seat]), seat))
    position = 0
    while position < count:
        end = position
        while end + 1 < count and int(scores[order[end + 1]]) == int(scores[order[position]]):
            end += 1
        share = sum(
            int(splits[rank])
            for rank in range(position, min(end + 1, len(splits)))
        )
        merged = prize * share // 100
        each = merged // (end - position + 1)
        for rank in range(position, end + 1):
            amounts[order[rank]] = each
        position = end + 1
    leftover = prize - sum(amounts)
    return amounts, fee, leftover


def payout_entries(
    players: Sequence[int],
    scores: Sequence[int],
    total: int,
    before: Sequence[int],
) -> Tuple[List[dict], int, int]:
    """The stored payout rows, the fee and the leftover. A zero amount or a
    missing balance history is not turned into a payout row."""
    amounts, fee, leftover = settle_amounts(total, scores)
    order = sorted(range(len(players)), key=lambda seat: (-int(scores[seat]), seat))
    ranks: Dict[int, int] = {}
    position = 0
    while position < len(order):
        end = position
        while (
            end + 1 < len(order)
            and int(scores[order[end + 1]]) == int(scores[order[position]])
        ):
            end += 1
        for rank in range(position, end + 1):
            ranks[order[rank]] = position + 1
        position = end + 1
    entries: List[dict] = []
    for seat, player_id in enumerate(players):
        amount = int(amounts[seat])
        if amount <= 0:
            continue
        entries.append(
            {
                "id": int(player_id),
                "rank": int(ranks.get(seat, seat + 1)),
                "amount": amount,
                "before": int(before[seat]) if seat < len(before) else 0,
                "code": "",
            }
        )
    return entries, fee, leftover


def elo_ratings(ratings: Sequence[int], scores: Sequence[int]) -> List[int]:
    """New absolute ratings: K = 24 + 4*(N-3), each pair contributes its
    standard expected score, a tie is 0.5, the pairwise average is rounded,
    and the floor is 0."""
    count = len(ratings)
    if count < 2:
        return [max(0, int(rating)) for rating in ratings]
    factor = 24 + 4 * (count - 3)
    new_ratings: List[int] = []
    for seat in range(count):
        accumulated = 0.0
        for other in range(count):
            if other == seat:
                continue
            expected = 1 / (1 + 10 ** ((int(ratings[other]) - int(ratings[seat])) / 400))
            if int(scores[seat]) > int(scores[other]):
                actual = 1.0
            elif int(scores[seat]) == int(scores[other]):
                actual = 0.5
            else:
                actual = 0.0
            accumulated += actual - expected
        delta = round(factor * accumulated / (count - 1))
        new_ratings.append(max(0, int(ratings[seat]) + delta))
    return new_ratings


def table_embed(record: dict, text: str, currency: str) -> discord.Embed:
    """The basic public card for a bridge table."""
    embed = discord.Embed(title="断桥", description=text, color=discord.Color.gold())
    players = [int(player_id or 0) for player_id in (record.get("players") or [])]
    embed.add_field(
        name="房主", value=f"<@{int(record.get('host_id') or 0)}>", inline=True
    )
    embed.add_field(name="人数", value=f"{len(players)} 人", inline=True)
    embed.add_field(
        name="门票",
        value=f"{int(record.get('stake') or 0)} {currency}",
        inline=True,
    )
    if record.get("state") in ("playing", "settled"):
        embed.add_field(
            name="轮数", value=f"{rounds_for(len(players))} 轮", inline=True
        )
        embed.add_field(
            name="桥数", value=f"{table_size(len(players))} 座", inline=True
        )
    embed.add_field(
        name="玩家",
        value="、".join(f"<@{player_id}>" for player_id in players) or "—",
        inline=False,
    )
    return embed


class BridgeTableView(discord.ui.View):
    """The action buttons on a waiting table card. The token is bound here; the
    cog re-checks the table state and the actor under the guild lock."""

    def __init__(self, cog: Any, token: str) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.token = str(token)

    async def _act(self, interaction: discord.Interaction, handler) -> None:
        await interaction.response.defer(ephemeral=True)
        await handler(interaction, self.token)

    @discord.ui.button(label="加入", style=discord.ButtonStyle.green)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._act(interaction, self.cog._bridge_join)

    @discord.ui.button(label="开始", style=discord.ButtonStyle.blurple)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._act(interaction, self.cog._bridge_start)

    @discord.ui.button(label="离桌", style=discord.ButtonStyle.gray)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._act(interaction, self.cog._bridge_leave)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.red)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._act(interaction, self.cog._bridge_cancel)


def _rematch_players(message: Any) -> frozenset:
    """Read the original table players from the settlement panel embed so the
    persistent fallback can check membership after the per-message view stopped,
    a cog reload, or a bot restart."""
    if message is None:
        return frozenset()
    embeds = getattr(message, "embeds", None)
    if not embeds:
        embed = getattr(message, "embed", None)
        embeds = [embed] if embed is not None else []
    for embed in embeds:
        for field in getattr(embed, "fields", None) or []:
            if getattr(field, "name", None) != "原桌玩家":
                continue
            return frozenset(
                int(match)
                for match in re.findall(r"<@!?(\d+)>", str(getattr(field, "value", "") or ""))
            )
    return frozenset()


class BridgeRematchView(discord.ui.View):
    """The 再来一局 button on the final settlement panel. It opens a fresh
    waiting table for the presser; the rest of the old table can join from the
    new table card, so nobody is charged without pressing. A short-lived
    per-message view carries the player set; the persistent no-player fallback
    reads it from the panel embed."""

    def __init__(
        self,
        cog: Any,
        players: Sequence[int] = (),
        *,
        timeout: Optional[float] = 300,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.players = frozenset(int(player_id) for player_id in players)

    @discord.ui.button(
        label="再来一局",
        style=discord.ButtonStyle.green,
        custom_id="rpsarena_bridge_rematch",
    )
    async def rematch(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        players = self.players or _rematch_players(interaction.message)
        if int(interaction.user.id) not in players:
            await interaction.response.send_message(
                "只有这一桌的玩家可以再来一局。", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        await self.cog._bridge_rematch(interaction)


class BridgePickSelect(discord.ui.Select):
    def __init__(self, view: "BridgePickView", options: List[discord.SelectOption]):
        super().__init__(
            placeholder="选择你的桥",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.owner = view

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.owner.pick(interaction, int(self.values[0]))


class BridgePickView(discord.ui.View):
    """One player's private bridge select. It binds the token, the round number
    and the player id; the cog re-checks all three under the guild lock."""

    def __init__(
        self, cog: Any, token: str, round_no: int, player_id: int, values: Sequence[int]
    ) -> None:
        super().__init__(timeout=float(rpsarena.BRIDGE_ROUND_TIMEOUT) + 5.0)
        self.cog = cog
        self.token = str(token)
        self.round_no = int(round_no)
        self.player_id = int(player_id)
        self.values = [int(value) for value in values]
        self.round = None  # set by the cog so unload and close can wake it
        self.add_item(
            BridgePickSelect(
                self,
                [
                    discord.SelectOption(
                        label=f"{index + 1} 号桥 · {value} 分",
                        value=str(index + 1),
                    )
                    for index, value in enumerate(self.values)
                ],
            )
        )

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self.player_id

    async def pick(self, interaction: discord.Interaction, bridge_no: int) -> None:
        error = await self.cog._bridge_picked(
            interaction, self.token, self.round_no, self.player_id, bridge_no
        )
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        for child in self.children:
            child.disabled = True
        self.stop()
        value = self.values[bridge_no - 1] if 1 <= bridge_no <= len(self.values) else 0
        await interaction.response.edit_message(
            content=f"你选择了 {bridge_no} 号桥（{value} 分）。", view=self
        )
