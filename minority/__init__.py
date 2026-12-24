"""Red cog for a five-round minority game, one table per channel."""
import asyncio
import logging
import time

import discord
from redbot.core import Config, bank, commands
from redbot.core.utils import get_end_user_data_statement
from redbot.core.utils.chat_formatting import pagify

from .economy import ENTRY, KEY, Pending, Rejected, TablePayments, currency_label, prize_total, split_prize
from .game import Game, ROUNDS, SIDES

__red_end_user_data_statement__ = get_end_user_data_statement(__file__)

log = logging.getLogger("red.minority")
ICONS = {"peach": "🍑", "lime": "🍈"}
DURATION = {"join": 90, "claim": 25, "vote": 25}
ROUND_DELAY = 8
NO_PINGS = discord.AllowedMentions.none()


def entry_label(action, currency):
    label = f"{action} · {ENTRY} {currency}"
    return label if len(label.encode("utf-16-le")) <= 160 else f"{action} · {ENTRY}"


def payment_status(record, uid):
    key = str(uid)
    if key in record.get("uncertain", {}):
        return "待核对"
    return "待发" if key in record.get("due", {}) else "到账"


def result_card(game, result, currency, awards=None, fee=0, pending=None):
    currency = currency_label(currency)
    pending = pending or {}
    counts = result.counts
    title = f"第 {game.round} 轮 · 🍑 {counts['peach']} 票  /  🍈 {counts['lime']} 票"
    if result.winner:
        outcome = f"{SIDES[result.winner]}胜出，分得 {result.pot - result.carry} 分。"
    elif not min(counts.values()):
        outcome = "没有形成两个阵营。"
    else:
        outcome = "双方票数相同。"
    if result.carry:
        outcome += (f" {result.carry} 分滚入下轮。" if game.round < ROUNDS
                    else f" 末轮剩余 {result.carry} 分不再分配。")
    rows = []
    last_score = None
    for i, uid in enumerate(sorted(game.players, key=game.scores.get, reverse=True), 1):
        score = game.scores[uid]
        if last_score != score:
            rank = i
            last_score = score
        claimed = result.claims.get(uid)
        line = f"{rank} · <@{uid}>　{ICONS.get(claimed, '沉默')} → "
        if uid in result.votes:
            side, weight = result.votes[uid]
            line += ICONS[side] + (" ×2" if weight == 2 else "")
            if claimed and claimed != side:
                line += " 变卦"
        else:
            line += "弃权"
        rows.append(line + f"　+{result.awards[uid]} · 共 {score} 分")
    embed = discord.Embed(title=title, color=discord.Color.gold())
    if game.phase == "finished":
        if awards:
            title = "🏆 少数派 · 本场赢家" if len(awards) == 1 else "🏆 少数派 · 并列冠军"
            embed.title = title
            groups = {}
            for uid, amount in awards.items():
                groups.setdefault((amount, payment_status(pending, uid)), []).append(f"<@{uid}>")
            payments = []
            for (amount, status), names in groups.items():
                gain = amount - ENTRY
                each = "每人" if len(names) > 1 else ""
                net = f"净赚 {gain}" if gain >= 0 else f"净支出 {-gain}"
                detail = f"（{net}）" if status == "到账" else ""
                payments.append(f"{'、'.join(names)} {each}{status} {amount} {currency}{detail}")
            outcome = ("\n".join(payments) + f"\n公共奖池 +{fee} {currency}（10%）"
                       + f"\n\n第 {game.round} 轮 · 🍑 {counts['peach']} 票 / 🍈 {counts['lime']} 票\n" + outcome)
            bluffs = game.bluffs()
            hits = {uid: sum(r.awards[uid] > 0 for r in game.history) for uid in game.players}
            for name, values, label in (("🎭 变卦王", bluffs, "次说一套投一套"), ("🎯 眼光独到", hits, "次押中少数派")):
                if values:
                    best = max(values.values())
                    leaders = "、".join(f"<@{u}>" for u, v in values.items() if v == best)
                    embed.add_field(name=name, value=f"{leaders} · {best} {label}", inline=False)
        else:
            embed.title = "全桌打平 · 入场费已退回"
            outcome = f"五轮都没人得分，每人退回 {ENTRY} {currency}，不抽成。\n" + outcome
            if pending:
                embed.title = "全桌打平 · 部分退款未结清"
                statuses = [f"<@{uid}> {payment_status(pending, uid)}" for uid in game.players]
                outcome = f"每人应退 {ENTRY} {currency}，不抽成。\n" + "、".join(statuses)
    else:
        embed.set_footer(text="8 秒后开下一轮 · 本场积分不影响猜拳天梯排名")
    embed.description = outcome + "\n\n本场排名 · 放话 → 实投 · 本轮加分与总分\n" + "\n".join(rows)
    return embed


class Table:
    def __init__(self, cog, channel, host, wallet, currency, send):
        self.cog = cog
        self.channel = channel
        self.send = send
        self.host = host
        self.wallet = wallet
        self.currency = currency_label(currency)
        self.players = [self.host]
        self.game = None
        self.view = None
        self.message = None
        self.gate = asyncio.Lock()
        self.finalized = False

    async def post(self, *args, **kwargs):
        message = await self.send(*args, **kwargs, allowed_mentions=NO_PINGS)
        self.cog.schedule_delete(self.wallet.arena, message, self.channel.guild)
        return message

    async def stage(self, phase):
        view = self.view = Stage(self, phase)
        if phase == "join":
            async with self.wallet.lock:
                end = await self.wallet.cfg.season_end()
                if end:
                    view.deadline = min(view.deadline, end)
        try:
            self.message = await self.send(
                embed=view.card(), view=view, allowed_mentions=NO_PINGS
            )
            while not view.complete():
                remaining = view.deadline - time.time()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(view.changed.wait(), remaining)
                except asyncio.TimeoutError:
                    break
                if view.complete():
                    break
                await asyncio.sleep(0.4)
                view.changed.clear()
                if not view.complete():
                    await self.message.edit(embed=view.card(), allowed_mentions=NO_PINGS)
        finally:
            view.stop()
            if self.message is not None:
                self.cog.schedule_delete(self.wallet.arena, self.message, self.channel.guild)
            # A seat that was admitted before the deadline may still be paying.
            async with self.gate:
                problem = view.problem
        if problem:
            await self.message.edit(content=problem, embed=None, view=None, allowed_mentions=NO_PINGS)
            raise Pending(problem)
        text = None
        if phase == "join":
            async with self.wallet.lock:
                expired = self.wallet.arena._bridge_season_over(await self.wallet.cfg.all())
            if expired:
                text = "赛季已结束，本桌取消。"
            elif view.cancelled:
                text = "房主取消了本场。"
            elif len(self.players) < 3:
                text = "报名不足 3 人，已散桌。"
            elif not await self.wallet.can_pay_prize(self.players):
                text = "有人领取冠军奖金后会超过余额上限，本桌取消。"
        if text:
            await self.wallet.finish()
            await self.message.edit(content=text, embed=None, view=None, allowed_mentions=NO_PINGS)
            await self.post(f"{text} 每人已退回 {ENTRY} {self.currency}，不抽成。")
            return False
        await self.message.edit(embed=view.card(closed=True), view=None, allowed_mentions=NO_PINGS)
        return True

    async def run(self):
        if not await self.stage("join"):
            return
        self.game = Game(self.players)
        while True:
            await self.stage("claim")
            self.game.begin_vote()
            await self.stage("vote")
            result = self.game.reveal()
            if self.game.phase == "finished":
                high = max(self.game.scores.values())
                awards, fee = {}, 0
                if high:
                    winners = [uid for uid in self.players if self.game.scores[uid] == high]
                    awards, fee = split_prize(len(self.players), winners)
                pending = None
                try:
                    if awards:
                        await self.wallet.settle(self.players, awards, fee)
                    else:
                        await self.wallet.finish()
                except Exception:
                    # Only report prize obligations once the verdict is durable.
                    pending = await self.wallet.read() or {}
                    if awards and not pending.get("decided"):
                        raise
                    log.exception("Outstanding minority payments in %s", self.channel.id)
                self.finalized = True
                card = result_card(self.game, result, self.currency, awards, fee, pending)
                if pending:
                    card.set_footer(text="部分款项未结清，请管理员在本频道使用少数派对账。")
                await self.post(embed=card, view=None if pending else Replay(self.cog, self.currency))
                if fee:
                    await self.wallet.arena._refresh(self.channel.guild)
                return
            await self.post(embed=result_card(self.game, result, self.currency))
            await asyncio.sleep(ROUND_DELAY)
            self.game.advance()


class Stage(discord.ui.View):
    def __init__(self, table, phase):
        super().__init__(timeout=None)
        self.table = table
        self.phase = phase
        self.changed = asyncio.Event()
        self.deadline = time.time() + DURATION[phase]
        self.cancelled = False
        self.started = False
        self.problem = None
        if phase == "join":
            self.add_action(entry_label("加入", table.currency), "join", discord.ButtonStyle.green)
            self.add_action("退出", "leave")
            self.add_action("开始", "start", discord.ButtonStyle.blurple)
            self.add_action("取消", "cancel")
        else:
            for side, name in SIDES.items():
                self.add_action(f"{ICONS[side]} {name}", side, discord.ButtonStyle.blurple)
            if phase == "vote":
                for side, name in SIDES.items():
                    self.add_action(f"{ICONS[side]} {name} ×2", side, double=True)

    def add_action(self, label, action, style=discord.ButtonStyle.gray, double=False):
        button = discord.ui.Button(label=label, style=style)

        async def press(interaction):
            if self.phase == "join":
                await interaction.response.defer(ephemeral=True, thinking=True)
            await self.respond(interaction, action, double)

        button.callback = press
        self.add_item(button)

    async def respond(self, interaction, action, double=False, panel_id=None):
        async with self.table.gate:
            try:
                reply = await self.choose(interaction.user.id, action, double, panel_id)
            except Rejected as error:
                reply = str(error)
            except (asyncio.CancelledError, Exception) as error:
                if self.phase != "join":
                    raise
                # The bank may have executed a write even if the callback failed.
                self.problem = "入场费操作中断，已停止开局。"
                self.changed.set()
                if isinstance(error, asyncio.CancelledError):
                    raise
                log.exception("Minority admission interrupted in %s", self.table.channel.id)
                reply = self.problem
            else:
                self.changed.set()
        await self.table.wallet.arena._reply(interaction, reply)

    def complete(self):
        if self.problem:
            return True
        if self.phase == "join":
            return self.cancelled or self.started or len(self.table.players) == 20
        game = self.table.game
        entries = game.claims if self.phase == "claim" else game.votes
        return len(entries) == len(game.players)

    async def choose(self, uid, action, double, panel_id=None):
        if self.is_finished() or self.complete() or time.time() >= self.deadline:
            raise Rejected("这个阶段已结束，请看频道里的最新消息。")
        table = self.table
        try:
            if self.phase == "claim":
                table.game.claim(uid, action)
                return f"你公开支持{SIDES[action]}，投票时可以改主意。"
            if self.phase == "vote":
                table.game.vote(uid, action, double)
                return f"已秘密投给{SIDES[action]}，{2 if double else 1} 票。"
        except ValueError as error:
            raise Rejected(str(error)) from error
        if action == "join":
            if uid in table.players:
                raise Rejected("你已经入座了。")
            await table.wallet.enter(uid, panel_id=panel_id)
            table.players.append(uid)
            return f"入座成功，已扣 {ENTRY} {table.currency}。开局前退出可全退。"
        if action == "leave":
            if uid == table.host:
                raise Rejected("房主可以点「取消」散桌。")
            if uid not in table.players:
                raise Rejected("你还没有入座。")
            await table.wallet.leave(uid)
            table.players.remove(uid)
            return f"已退出，退回 {ENTRY} {table.currency}。"
        if uid != table.host:
            raise Rejected("只有房主可以操作。")
        if action == "cancel":
            self.cancelled = True
            return "已取消，正在退还入场费。"
        if len(table.players) < 3:
            raise Rejected("至少需要 3 人。")
        async with table.wallet.lock:
            data = await table.wallet.cfg.all()
            if table.wallet.arena._bridge_season_over(data):
                self.cancelled = True
                return "赛季已结束，正在退还入场费。"
            if self.is_finished() or time.time() >= self.deadline:
                raise Rejected("报名已截止，请看频道里的最新消息。")
            self.started = True
        return "正在开局。"

    def card(self, closed=False):
        players = self.table.players
        if self.phase == "join":
            currency = self.table.currency
            title = f"桃桃市 · 少数派赌局　{len(players)}/20 人"
            total = len(players) * ENTRY
            text = (
                "嘴上说爱蜜桃，手里却投青柠。你信谁？\n\n"
                f"🎟 每人 {ENTRY} {currency}，房主已付。开局前退出全退，开局后挂机不退。\n"
                f"🏆 冠军奖金 {prize_total(len(players))} {currency}　·　公共奖池 {total - prize_total(len(players))} {currency}（10%）\n\n"
                "先公开站队，再偷偷投票。两边都有票，票少的一派按票数分本轮积分。"
                "每轮可分的积分是人数 × 10。平票或全投一边，积分滚入下轮。\n"
                "五轮后本场积分最高的人拿走奖金。并列平分，零头随机分。全场零分全退。\n\n"
                + "、".join(f"<@{uid}>" for uid in players)
                + "\n\n满 3 人房主可开始，满 20 人或到点自动开局。人不够就退款。"
            )
        else:
            game = self.table.game
            title = f"少数派 · 第 {game.round}/{ROUNDS} 轮　本轮可分 {game.pot} 分"
            lines = []
            for side, name in SIDES.items():
                supporters = [f"<@{uid}>" for uid, pick in game.claims.items() if pick == side]
                lines.append(f"{ICONS[side]} {name}（{len(supporters)}） " + "、".join(supporters))
            if self.phase == "claim":
                prompt = "公开放话 · 你准备把大家往哪边引？\n这一票只表态，可以说谎。超时算沉默。"
            else:
                prompt = (f"秘密投票 · 已投 {len(game.votes)}/{len(players)}。超时弃权。\n"
                          "下方是大家的说法。点一下就锁票！\n×2 全场限一次，算两票，赢了分两份积分。")
            text = prompt + "\n\n" + "\n".join(lines)
        text += "\n\n" + ("本阶段已结束" if closed else f"<t:{int(self.deadline)}:R> 截止")
        return discord.Embed(title=title, description=text, color=discord.Color.gold())


class Replay(discord.ui.View):
    def __init__(self, cog, currency):
        super().__init__(timeout=300)
        self.cog = cog
        self.again.label = entry_label("再来一局", currency)

    @discord.ui.button(label="再来一局", style=discord.ButtonStyle.green)
    async def again(self, interaction, button):
        if self.cog.bot.get_cog("Minority") is not self.cog or self.is_finished():
            await interaction.response.send_message("请用 /少数派 重新开桌。", ephemeral=True)
            return
        if await self.cog.bot.cog_disabled_in_guild(self.cog, interaction.guild):
            await interaction.response.send_message("本服务器已禁用少数派。", ephemeral=True)
            return
        if interaction.channel.id in self.cog.tables:
            await interaction.response.send_message("频道里已经有一桌了。", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(view=None)
        await self.cog.play(interaction.channel, interaction.user.id, interaction.channel.send)


class Minority(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.tables = bot.__dict__.setdefault("_minority_active_tables", {})
        self.rooms = {}
        self.unloaded = False
        self.cooldowns = {}
        self.deletions = bot.__dict__.setdefault("_minority_deletions", set())

    def schedule_delete(self, arena, message, guild):
        # Use the arena's TTL policy, but a reload of either cog must not
        # discard the timer. Only closed stages are scheduled.
        if message is not None:
            task = asyncio.create_task(arena._ttl_sweep(message, guild, None))
            self.deletions.add(task)
            task.add_done_callback(self.deletions.discard)

    async def red_delete_data_for_user(self, *, requester, user_id):
        """Remove only this user's seat and receipts, never replay a bank operation."""
        # The ledger must remain accessible even if RPSArena is currently unloaded.
        arena = self.bot.get_cog("RPSArena")
        config = arena.config if arena else Config.get_conf(
            None, identifier=0x525053, cog_name="RPSArena"
        )
        locks = self.bot.__dict__.setdefault("_rpsarena_locks", {})
        key = str(user_id)
        tasks = set()
        for gid in await config.all_guilds():
            async with locks.setdefault(gid, asyncio.Lock()):
                cfg = config.guild_from_id(gid)
                records = await cfg.get_raw(KEY, default={})
                changed = False
                stop = []
                for channel_id, record in list(records.items()):
                    legacy = record.get("transfer")
                    found = record["due"].pop(key, None) is not None
                    receipt = record.get("uncertain", {}).pop(key, None)
                    if legacy and str(legacy[0]) == key:
                        del record["transfer"]
                        found = True
                    if not found and not receipt:
                        continue
                    changed = True
                    if not record.get("decided"):
                        record["cancelled"] = True
                        stop.append(int(channel_id))
                    if not (record["due"] or record.get("uncertain") or record.get("transfer")):
                        del records[channel_id]
                if changed:
                    await cfg.set_raw(KEY, value=records)
                for channel_id in stop:
                    active = self.tables.get(channel_id)
                    if active:
                        _owner, task = active
                        # The table can still be opening before rooms gets its entry.
                        if not task.done():
                            task.cancel()
                            tasks.add(task)
        # Table cleanup refunds remaining participants under the same guild lock.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for seat in list(self.cooldowns):
            if seat[1] == user_id:
                self.cooldowns.pop(seat, None)

    async def cog_load(self):
        if self.bot.is_ready():
            await self.recover()

    @commands.Cog.listener()
    async def on_ready(self):
        await self.recover()

    @commands.Cog.listener()
    async def on_guild_available(self, guild):
        await self.recover(guild)

    @commands.Cog.listener()
    async def on_cog_add(self, cog):
        if cog is self.bot.get_cog("RPSArena") and self.bot.is_ready():
            await self.recover()

    async def recover(self, available=None):
        arena = self.bot.get_cog("RPSArena")
        if not arena or self.unloaded:
            return
        try:
            if available:
                groups = {available.id: await arena.config.guild(available).all()}
            else:
                groups = await arena.config.all_guilds()
        except Exception:
            log.exception("Could not enumerate minority accounts")
            return
        for gid, data in groups.items():
            guild = available or self.bot.get_guild(gid)
            if not guild or getattr(guild, "unavailable", False):
                continue
            for key in data.get(KEY, {}):
                try:
                    wallet = TablePayments(arena, guild, key)
                    async with wallet.lock:
                        # Recheck ownership *after* any old or new instance's write.
                        if self.unloaded or arena._unloaded:
                            return
                        if int(key) not in self.tables:
                            await wallet.finish_locked()
                except Pending as exc:
                    log.warning("Minority payment pending in %s: %s", key, exc)
                except Exception:
                    log.exception("Minority recovery failed for guild %s channel %s", gid, key)

    async def menu(self, interaction, panel_id, action):
        channel = interaction.channel
        arena = self.bot.get_cog("RPSArena")
        if action == "minority_open":
            await self.play(channel, interaction.user.id, channel.send, panel_id)
            return
        room = self.rooms.get(channel.id)
        if not room or not room.view or room.view.phase != "join":
            await arena._reply(interaction, "本频道暂无可加入的少数派桌。")
            return
        await room.view.respond(interaction, "join", panel_id=panel_id)

    @commands.hybrid_command(name="少数派")
    @commands.guild_only()
    async def minority(self, ctx: commands.Context):
        """开桌即扣 20，开局前可取消退款。3–20 人，五轮后冠军拿 90%。"""
        if ctx.interaction:
            await ctx.defer()
        await self.play(ctx.channel, ctx.author.id, ctx.send)

    @commands.command(name="少数派对账")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def reconcile(self, ctx, action: str = "查询", token: str = "", channel_id: str = ""):
        """列表、查询/重试 [频道ID]、已执行/未执行 编号 [频道ID]。默认本频道。"""
        arena = self.bot.get_cog("RPSArena")
        if not arena:
            await ctx.send("请先加载猜拳天梯。")
            return
        try:
            async with arena._lock(ctx.guild):
                reply = await self.review_locked(arena, ctx, action, token, channel_id)
        except (Pending, Rejected) as exc:
            reply = str(exc)
        except Exception:
            log.exception("Minority review interrupted in %s", ctx.guild.id)
            reply = "对账中断，请重新查询未结款项后再操作。"
        for page in pagify(reply):
            message = await ctx.send(page, allowed_mentions=NO_PINGS)
            self.schedule_delete(arena, message, ctx.guild)

    async def review_locked(self, arena, ctx, action, token, channel_id):
        if action == "列表":
            records = await arena.config.guild(ctx.guild).minority_tables()
            ids = [key for key in records if int(key) not in self.tables]
            return "未结桌的频道 ID：\n" + "\n".join(ids) if ids else "本服没有未结桌。"
        if action in ("查询", "重试"):
            if channel_id:
                raise Rejected("查询或重试只需填写一个频道 ID。")
            channel_id = token
        elif action not in ("已执行", "未执行"):
            raise Rejected("可用操作：列表、查询、重试、已执行 编号、未执行 编号。")
        if channel_id and (not channel_id.isdecimal() or len(channel_id) > 20):
            raise Rejected("请填写数字频道 ID。")
        target = int(channel_id or ctx.channel.id)
        wallet = TablePayments(arena, ctx.guild, target)
        record = await wallet.read()
        if not record:
            return "本服该频道没有未结账款。"
        if target in self.tables:
            return "本桌仍在游戏中。"
        if action == "查询":
            lines = [f"<@{uid}> 应付 {amount}" for uid, amount in record.get("due", {}).items()
                     if uid not in record.get("uncertain", {})]
            for uid, item in record.get("uncertain", {}).items():
                lines.append(f"<@{uid}> 待核对 {item['delta']:+d} · {item['id']}")
            if "transfer" in record:
                lines.append("有旧版未确认记录，请先执行重试以生成核对编号。")
            return "\n".join(lines) or "本桌无待付款项，可执行重试清理。"
        if action != "重试":
            await wallet.resolve_locked(token, action == "已执行")
        await wallet.finish_locked()
        return "该频道账款已结清。"

    async def play(self, channel, host, send, panel_id=None):
        arena = self.bot.get_cog("RPSArena")
        if self.unloaded or not arena or not hasattr(arena, "minority_busy"):
            await send("请先更新并加载猜拳天梯，本次未扣款。")
            return
        wallet = TablePayments(arena, channel.guild, channel.id)

        async def notify(text):
            message = await send(text, allowed_mentions=NO_PINGS)
            self.schedule_delete(arena, message, channel.guild)

        if channel.id in self.tables:
            await notify("本频道已有一桌少数派，请等这场结束。")
            return
        key = (channel.guild.id, host)
        now = time.monotonic()
        self.cooldowns = {k: end for k, end in self.cooldowns.items() if end > now}
        if key in self.cooldowns:
            await notify("每人 15 秒内只能开一桌，请稍后再试。")
            return
        # Reserve synchronously, including across reloads, until cleanup finishes.
        self.tables[channel.id] = (self, asyncio.current_task())
        try:
            currency = await bank.get_currency_name(channel.guild)
            table = Table(self, channel, host, wallet, currency, send)
            await wallet.finish()
            self.rooms[channel.id] = table
            try:
                await wallet.enter(host, host=True, panel_id=panel_id)
                self.cooldowns[key] = time.monotonic() + 15
                await table.run()
            finally:
                if not table.finalized:
                    async with table.gate:
                        await wallet.finish()
        except Rejected as exc:
            await notify(str(exc))
        except Pending as exc:
            log.warning("Minority payment pending in %s: %s", channel.id, exc)
            await notify(f"本桌已停止。{exc} 请管理员使用少数派对账。")
        except discord.HTTPException:
            log.exception("Minority channel interrupted: %s", channel.id)
            await channel.send("对局消息发送失败，请管理员查看本频道账款。")
        except Exception:
            log.exception("Minority table failed in %s", channel.id)
            await notify("本桌已停止，请管理员使用少数派对账核实款项。")
        finally:
            self.rooms.pop(channel.id, None)
            self.tables.pop(channel.id, None)

    async def cog_unload(self):
        self.unloaded = True
        tasks = [task for owner, task in self.tables.values() if owner is self]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def setup(bot):
    await bot.add_cog(Minority(bot))
