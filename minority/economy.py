"""Admission and payout records share RPSArena's guild lock and pool commit."""
import logging
import secrets
from types import SimpleNamespace

from redbot.core import bank

log = logging.getLogger("red.minority")
ENTRY = 20
KEY = "minority_tables"


def currency_label(name):
    # Leave room for the full 20-seat leaderboard even with non-BMP characters.
    return name if len(name) <= 100 else name[:99] + "…"


def prize_total(count):
    return ENTRY * count * 90 // 100


def split_prize(count, winners):
    prize = prize_total(count)
    share, extra = divmod(prize, len(winners))
    lucky = secrets.SystemRandom().sample(winners, extra)
    return {uid: share + int(uid in lucky) for uid in winners}, ENTRY * count - prize


class Rejected(ValueError):
    """A normal player error, before any bank mutation."""


class Pending(Exception):
    """Money is still owed or the bank balance needs reconciliation."""


class TablePayments:
    def __init__(self, arena, guild, channel_id):
        self.arena = arena
        self.guild = guild
        self.cfg = arena.config.guild(guild)
        self.key = str(channel_id)
        self.lock = arena._lock(guild)

    def member(self, uid):
        return self.guild.get_member(uid) or SimpleNamespace(
            guild=self.guild, id=uid, display_name=str(uid)
        )

    async def read(self):
        return await self.cfg.get_raw(KEY, self.key, default=None)

    async def save(self, record):
        await self.cfg.set_raw(KEY, self.key, value=record)

    async def transfer(self, record, uid, delta):
        # Red bank has no transaction IDs. Persist a receipt request *before*
        # touching the balance. Only a successful return can acknowledge it.
        async with self.arena.account(uid):
            member = self.member(uid)
            before = await bank.get_balance(member)
            if before + delta < 0:
                currency = currency_label(await bank.get_currency_name(self.guild))
                raise Rejected(f"余额不足，入场需要 {ENTRY} {currency}。")
            limit = await bank.get_max_balance(self.guild)
            if limit and before + delta > limit:
                raise Pending(f"<@{uid}> 的余额已接近上限，暂时无法到账。")
            key = str(uid)
            receipt = {"id": secrets.token_hex(8), "before": before, "delta": delta}
            record.setdefault("uncertain", {})[key] = receipt
            await self.save(record)
            if delta < 0:
                await bank.withdraw_credits(member, -delta)
            else:
                await bank.deposit_credits(member, delta)
            self.confirm(record, key, True)
            await self.save(record)

    @staticmethod
    def confirm(record, key, executed):
        delta = record["uncertain"].pop(key)["delta"]
        if executed:
            if delta < 0:
                record["due"][key] = -delta
            else:
                del record["due"][key]

    async def resolve_locked(self, token, executed):
        record = await self.read()
        for key, item in (record or {}).get("uncertain", {}).items():
            if item["id"] == token:
                self.confirm(record, key, executed)
                await self.save(record)
                return
        raise Rejected("找不到这笔待核对的转账，请重新查询。")

    async def can_pay_prize(self, players):
        async with self.lock:
            limit = await bank.get_max_balance(self.guild)
            prize = prize_total(len(players))
            for uid in players:
                if limit and await bank.get_balance(self.member(uid)) + prize > limit:
                    return False
            return True

    async def enter(self, uid, *, host=False, panel_id=None):
        async with self.lock:
            bot = self.arena.bot
            cog = bot.get_cog("Minority")
            if (not cog or cog.unloaded or self.arena._unloaded
                    or await bot.cog_disabled_in_guild(cog, self.guild)
                    or await bot.cog_disabled_in_guild(self.arena, self.guild)):
                raise Rejected("游戏已禁用或正在重载，本次未扣款。")
            data = await self.cfg.all()
            if not data["message_id"] or (panel_id and panel_id != data["message_id"]):
                raise Rejected("请从最新的猜拳天梯面板开桌或加入。")
            if data["payouts"] or self.arena._bridge_season_over(data):
                raise Rejected("赛季结算中，请稍后再试。")
            if self.arena.minority_busy(self.guild, data, uid):
                raise Rejected("你已有对局、挑战或复仇申请，请先处理。")
            record = data[KEY].get(self.key)
            if host:
                if record is not None:
                    raise Pending("上一桌还有账款待核对。")
                record = {"due": {}}
            if not self.open(record):
                raise Pending("这桌的账款正在核对。")
            await self.transfer(record, uid, -ENTRY)

    @staticmethod
    def open(record):
        return (record is not None and not record.get("decided") and not record.get("cancelled")
                and not record.get("uncertain") and "transfer" not in record)

    async def leave(self, uid):
        async with self.lock:
            record = await self.read()
            if not self.open(record):
                raise Pending("这桌的账款正在核对。")
            if str(uid) not in record["due"]:
                raise Rejected("你还没有入座。")
            await self.transfer(record, uid, ENTRY)

    async def settle(self, players, awards, fee):
        async with self.lock:
            data = await self.cfg.all()
            record = data[KEY][self.key]
            if (not self.open(record)
                    or record["due"] != {str(uid): ENTRY for uid in players}
                    or sum(awards.values()) + fee != ENTRY * len(players)):
                raise Pending("本桌入场费和奖金未能对上。")
            # Switch from refunds to prizes in the same write that credits the fee.
            data[KEY][self.key] = {"decided": True, "due": {str(k): v for k, v in awards.items()}}
            data["pool"] += fee
            await self.cfg.set(data)
            await self.finish_locked()

    async def finish(self):
        async with self.lock:
            await self.finish_locked()

    async def finish_locked(self):
        # Before a verdict, every paid seat is owed a refund. Afterwards, only
        # unpaid champions are owed money. Completed entries disappear immediately.
        record = await self.read()
        if record is None:
            return
        if not record.get("decided") and not record.get("cancelled"):
            record["cancelled"] = True
            await self.save(record)
        if "transfer" in record:
            # Upgrade interrupted writes from the original preview without
            # inferring their outcome from an unrelated change in balance.
            uid, before, delta = record.pop("transfer")
            record.setdefault("uncertain", {})[str(uid)] = {
                "before": before, "delta": delta, "id": secrets.token_hex(8)
            }
            await self.save(record)
        blocked = []
        for key, amount in list(record["due"].items()):
            if key in record.get("uncertain", {}):
                continue
            try:
                await self.transfer(record, int(key), amount)
            except Pending as exc:
                blocked.append(str(exc))
            except Exception:
                # A failed write can leave our local receipt ahead of storage.
                # Only continue from a fresh, authoritative ledger. If even
                # that read fails, abort without writing stale state back.
                log.exception("Payment interrupted in channel %s", self.key)
                record = await self.read()
                if not record:
                    raise
                if key in record["due"] and key not in record.get("uncertain", {}):
                    blocked.append(f"<@{key}> 的款项待发。")
        if record.get("uncertain"):
            names = "、".join(f"<@{uid}>" for uid in record["uncertain"])
            blocked.append(f"{names} 的转账结果待核对。")
        if blocked:
            raise Pending(" ".join(blocked))
        await self.cfg.clear_raw(KEY, self.key)
