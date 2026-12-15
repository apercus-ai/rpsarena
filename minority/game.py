"""Five rounds of public claims and secret ballots. Scores never enter Red bank."""
from collections import Counter
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

SIDES = {"peach": "蜜桃派", "lime": "青柠派"}
ROUNDS = 5


@dataclass(frozen=True)
class Result:
    round: int
    pot: int
    claims: Dict[int, str]
    votes: Dict[int, Tuple[str, int]]
    counts: Dict[str, int]
    winner: Optional[str]
    awards: Dict[int, int]
    carry: int


class Game:
    def __init__(self, players):
        self.players = tuple(players)
        if not 3 <= len(self.players) <= 20 or len(set(self.players)) != len(self.players):
            raise ValueError("需要 3–20 名不同的玩家。")
        self.scores = dict.fromkeys(self.players, 0)
        self.used_double = set()
        self.history = []
        self.round = 1
        self.pot = len(self.players) * 10
        self.phase = "claim"
        self.claims = {}
        self.votes = {}

    def _check(self, player, phase, side):
        if player not in self.scores:
            raise ValueError("你没有加入这桌。")
        if phase != self.phase:
            raise ValueError("这个阶段已结束。")
        if side not in SIDES:
            raise ValueError("请选择蜜桃派或青柠派。")

    def claim(self, player, side):
        self._check(player, "claim", side)
        if player in self.claims:
            raise ValueError("你已经放过话了。")
        self.claims[player] = side

    def begin_vote(self):
        if self.phase != "claim":
            raise ValueError("放话阶段已结束。")
        self.phase = "vote"

    def vote(self, player, side, double=False):
        self._check(player, "vote", side)
        if player in self.votes:
            raise ValueError("你已经投过票了。")
        if double:
            if player in self.used_double:
                raise ValueError("这场的双倍票已用完。")
            self.used_double.add(player)
        self.votes[player] = (side, 2 if double else 1)

    def reveal(self):
        if self.phase != "vote":
            raise ValueError("当前无法揭晓。")
        counts = dict.fromkeys(SIDES, 0)
        for side, weight in self.votes.values():
            counts[side] += weight
        # Both sides must have voters. A double counts for both the tally and the payout.
        winner = None
        if min(counts.values()) and counts["peach"] != counts["lime"]:
            winner = min(counts, key=counts.get)
        awards = dict.fromkeys(self.players, 0)
        if winner:
            share = self.pot // counts[winner]
            for player, (side, weight) in self.votes.items():
                if side == winner:
                    awards[player] = weight * share
                    self.scores[player] += awards[player]
        result = Result(self.round, self.pot, self.claims, self.votes, counts, winner,
                        awards, self.pot - sum(awards.values()))
        self.history.append(result)
        self.phase = "finished" if self.round == ROUNDS else "reveal"
        return result

    def advance(self):
        if self.phase != "reveal":
            raise ValueError("当前无法开启下一轮。")
        self.round += 1
        self.pot = self.history[-1].carry + 10 * len(self.players)
        self.phase = "claim"
        self.claims = {}
        self.votes = {}

    def bluffs(self):
        return Counter(player for result in self.history
                       for player, (side, _) in result.votes.items()
                       if player in result.claims and result.claims[player] != side)
