# 二桃杀三士押注、连胜彩头与排行榜 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 给二桃杀三士加上每人 50 桃贝押注（10% 进奖池）、连胜连败彩头（n≥3，10×n，输家付）和独立排行榜，同时保证扣款、退款、发奖和连胜记录在重启、存储失败与银行失败下不重复、不丢失。

**Architecture:** 押注记账跟着二桃桌记录走：在 `witch_table` 里保存 `stake/before/taking/charged/refunding` 和结算 `verdict`，用和断桥一样的“先写意图再动钱”方式扣款、退款、发奖；纯规则（分账、彩头、连胜推进、榜单排序）放进 `rpsarena/witch.py`；成员连胜数据存在成员配置里；排行榜入口放在 `/黑暗决斗` 的二桃页和现有排行榜文字里。

**Tech Stack:** Python 3.11、Red-DiscordBot 3.5.26、discord.py 2.7.1、真实 Red Config/bank 的断言式测试（`tests/test_witch.py`、`tests/test_rpsarena.py`、`tests/test_bridge.py`）。

**Spec:** `docs/superpowers/specs/2026-12-17-witch-stakes-streaks-leaderboard.md`

## Global Constraints

- 只改二桃杀三士；猜拳、断桥、赛季、救济金、天梯积分的规则和数值不动。
- 固定每人押 50 桃贝；押金合计 100；赢家基础奖金 90；进奖池 10。
- 彩头只在 n ≥ 3 时触发：输家此前 n 连胜被终结，输家额外付 10×n；赢家此前 n 连败后获胜，从输家额外拿 10×n；同局都满足则叠加；输家余额不够时扣到 0 为止。
- 彩头不抽成、不经过奖池；10% 只按押金 100 计算。
- 连胜连败与榜单按服务器、按人、历史累计，不随每日赛季清零。
- 对局进行中不把毒药和吃桃记录写入存储；结束后的揭晓信息和结果只在记录清理前保留。
- 测试一律用 `.venv/Scripts/python.exe tests/<文件>.py` 跑，不用系统 Python 3.12。
- 按当前约定，不提交、不推送，除非用户明确点名要求。

## Review Focus

1. **输家余额不足以付彩头**：押完 50 后余额只剩 10 或 0，扣款必须封顶到 0，不出现负余额，赢家只拿实扣部分，卡面写明差额；由 `test_witch_streak_bonus_clamped_by_balance` 钉住。
2. **押注后没打完就取消或重启**：撤席、无人赴宴、下毒消息发送失败、重载、关闭天梯、结算前写入存储失败，双方已扣的 50 必须各退一次，不重复、不漏退；由 `test_witch_open_join_charge_and_cancel_refunds`、`test_witch_insufficient_balance_rejects_open_and_join`、`test_witch_finished_storage_failure_refunds_once_across_reload` 和原有重载/关闭用例钉住。
3. **结算中银行或存储失败后重试**：赢家奖金、奖池 10、连胜计数只能记一次；由 `test_witch_payout_retry_after_bank_failure` 和更新后的结果发布重试用例钉住。
4. **同局两种彩头叠加**：输家同时是连胜被终结者、赢家同时是连败翻身者时，两笔 10×n 都从输家扣；由 `test_witch_both_streak_bonuses_stack` 钉住。
5. **排行榜边界**：胜场相同按胜率、最高连胜排序；查看者不在前 10 时底部单独列出；没打过显示“你还没有二桃战绩”；由 `test_witch_leaderboard_page_and_order` 和 `test_witch_leaderboard_appears_in_main_board` 钉住。

---

## File Structure

- `rpsarena/__init__.py`：经济常量、成员配置、二桃桌子的扣款/退款/结算/恢复、排行榜文字与大厅页面。
- `rpsarena/witch.py`：二桃纯规则（分账、彩头、连胜推进、榜单排序）和卡面渲染（押注一栏）。
- `tests/test_witch.py`：二桃规则、押注、退款、彩头、排行榜的用例；更新原有余额断言。
- `tests/test_rpsarena.py`：`reset()` 清理新增成员字段；必要时补通用辅助。
- `tests/test_bridge.py`：不改逻辑，只作为回归套件跑。
- `README.md`、`UPDATE.md`、`DEPLOY.md`、`info.json`、`rpsarena/info.json`：规则、清单和隐私声明。

---

### Task 1: 经济常量与纯规则函数

**Files:**
- Modify: `rpsarena/__init__.py:19-78`（常量区，`WITCH_*` 附近）
- Modify: `rpsarena/witch.py:1-101`
- Test: `tests/test_witch.py`（规则测试区，约 181-193 行；测试列表 `TESTS` 约 1326 行）

**Interfaces:**
- Consumes: 现有 `rpsarena.WITCH_PLAYERS`、`rpsarena.WITCH_PEACHES` 的“调用时读取模块常量”约定。
- Produces:
  - `rpsarena.WITCH_STAKE: int = 50`、`rpsarena.WITCH_FEE_PERCENT: int = 10`、`rpsarena.WITCH_STREAK_MIN: int = 3`、`rpsarena.WITCH_STREAK_UNIT: int = 10`
  - `witch.pot_split(stake: int, players: int) -> Tuple[int, int]` 返回 `(赢家基础奖金, 奖池手续费)`
  - `witch.streak_bonus(loser_win_streak: int, winner_loss_streak: int) -> Tuple[int, int]` 返回 `(终结连胜彩头, 连败翻身彩头)`，金额单位是桃贝
  - `witch.next_streak(win_streak: int, loss_streak: int, best_win_streak: int, won: bool) -> Tuple[int, int, int]` 返回新的 `(连胜, 连败, 最高连胜)`
  - `witch.leaderboard_rows(members: dict, limit: Optional[int] = None) -> List[dict]`，每行键为 `id/wins/losses/games/rate/win_streak/loss_streak/best`，`rate` 是向下取整的整数百分比

- [ ] **Step 1: 写失败测试**

在 `tests/test_witch.py` 规则区加入：

```python
async def test_economy_rule_helpers():
    await reset()
    assert rules.pot_split(rpsarena.WITCH_STAKE, rpsarena.WITCH_PLAYERS) == (90, 10)
    assert rules.streak_bonus(3, 0) == (30, 0)
    assert rules.streak_bonus(2, 2) == (0, 0)
    assert rules.streak_bonus(4, 5) == (40, 50)
    assert rules.next_streak(2, 0, 2, True) == (3, 0, 3)
    assert rules.next_streak(3, 0, 3, False) == (0, 1, 3)
    assert rules.next_streak(0, 2, 0, False) == (0, 3, 0)
    members_data = {
        ALICE: {"witch_wins": 2, "witch_losses": 1, "witch_win_streak": 2, "witch_loss_streak": 0, "witch_best_win_streak": 2},
        BOB: {"witch_wins": 2, "witch_losses": 0, "witch_win_streak": 2, "witch_loss_streak": 0, "witch_best_win_streak": 2},
        CAROL: {"witch_wins": 1, "witch_losses": 0, "witch_win_streak": 1, "witch_loss_streak": 0, "witch_best_win_streak": 1},
        DAVE: {},
    }
    rows = rules.leaderboard_rows(members_data)
    assert [row["id"] for row in rows] == [BOB, ALICE, CAROL]
    assert rows[0]["rate"] == 100 and rows[1]["rate"] == 66
    assert rules.leaderboard_rows({str(ALICE): {"witch_wins": 1, "witch_losses": 1}}) == [
        {"id": ALICE, "wins": 1, "losses": 1, "games": 2, "rate": 50,
         "win_streak": 0, "loss_streak": 0, "best": 0}
    ]
```

把 `test_economy_rule_helpers` 加进 `tests/test_witch.py` 的 `TESTS` 元组。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -20`
Expected: `FAIL test_economy_rule_helpers`（`AttributeError: module 'rpsarena.witch' has no attribute 'pot_split'`），其余原有用例保持 PASS。

- [ ] **Step 3: 写常量与纯函数**

在 `rpsarena/__init__.py` 的 `WITCH_*` 常量附近加：

```python
WITCH_STAKE = 50
WITCH_FEE_PERCENT = 10
WITCH_STREAK_MIN = 3
WITCH_STREAK_UNIT = 10
```

在 `rpsarena/witch.py` 顶部 `import` 之后加：

```python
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
```

注意 `witch.py` 顶部需要 `Optional` 已从 `typing` 导入（当前已有 `Any, Dict, List, Sequence`，需要补 `Optional`，也可以把 `limit` 写成 `Optional[int]` 并导入）。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -5`
Expected: `40 passed, 0 failed`。

---

### Task 2: 押注收取、退款、基础发奖与重启恢复

**Files:**
- Modify: `rpsarena/__init__.py`：
  - `_witch_stored`（约 5028-5041 行）
  - 新增扣款/退款/结算辅助函数（放在 `_witch_stored` 附近）
  - `_witch_open`（约 5467-5615 行）
  - `_witch_join`（约 5617-5794 行）
  - `_witch_abort_locked`（约 5426-5441 行）
  - `_witch_retire_unloaded_card`（约 5276-5297 行）
  - `_witch_retry_orphan_locked`（约 5245-5274 行）、`_witch_recover_guild`（约 6251-6308 行）
  - `_witch_advance_locked` 的吃毒分支（约 6129-6185 行）
  - `_witch_publish_pending_result_locked`（约 5127-5200 行）
  - `witch.table_embed` 的所有调用点（约 5115、5167、5183、5390、5418 行）
- Modify: `rpsarena/witch.py:73-100`（`table_embed` 增加押注栏）
- Test: `tests/test_witch.py`

**Interfaces:**
- Consumes: Task 1 的 `WITCH_STAKE`、`pot_split`。
- Produces:
  - `witch.table_embed(record: dict, text: str, currency: str) -> discord.Embed`（新增 `currency` 必填参数和“押注”字段）
  - `RPSArena._witch_charge_seat_locked(self, guild, table, index, user_id) -> str`：`""` 成功、`"store"` 写意图失败且未动钱、`"bank"` 扣款失败
  - `RPSArena._witch_refund_locked(self, guild, record, only=None) -> bool`：按记录里的 `before/taking/charged/refunding` 退款；调用方持有服务器锁
  - `RPSArena._witch_verdict_locked(self, guild, table, loser, number, *, timeout) -> dict`：基础结算数据（Task 3 再补彩头和统计）
  - `RPSArena._witch_settle_locked(self, guild, record) -> bool`：保证奖池费用只加一次、赢家奖金只发一次
  - `RPSArena._witch_reconcile_stored_locked(self, guild, record) -> bool`：重启/清理重试时完成未结清的结算或退款并处理卡片

**记录字段约定：**
- `table` 新增：`stake: int`，`before/taking/charged/refunding: list`（每名已入座玩家一项，按 `players` 顺序）。
- 持久化 `_witch_stored(record)` 的键加上：`stake`、`before`、`taking`、`charged`、`refunding`、`text`、`verdict`；当 `record["state"] == "finished"` 时再加 `eaten`、`reveal`。
- `verdict` 基础字段（Task 2）：`winner`、`loser`、`prize`、`fee`、`committed`、`paying`、`paid`、`winner_before`、`unpaid`、`text`、`eaten`、`reveal`。

- [ ] **Step 1: 写失败测试并更新旧断言**

在 `tests/test_witch.py` 新增：

```python
async def test_witch_open_join_charge_and_cancel_refunds():
    await reset()
    await open_table(ALICE)
    assert await base.balance(ALICE) == 950
    token, table = next(iter(cog._witch_tables.items()))
    stored = (await base.state())["witch_table"]
    assert stored["stake"] == 50
    assert stored["charged"] == [True]
    assert "poisons" not in stored and "eaten" not in stored
    host = interaction(ALICE)
    await cog._witch_cancel(host, token)
    assert any("毒桃宴已撤席" in text for text in base.texts(host))
    assert await base.balance(ALICE) == 1000
    assert (await base.state())["witch_table"] == {}

    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 950
    # 两人已入座后不能撤席，用关闭天梯的退款路径。
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    await cog._close(ctx)
    assert cog._witch_tables == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert (await base.state())["pool"] == 0
    assert (await base.state())["witch_table"] == {}


async def test_witch_insufficient_balance_rejects_open_and_join():
    await reset(balances={ALICE: 49, BOB: 49})
    rejected = await open_table(ALICE)
    assert any("余额不足" in text for text in base.texts(rejected))
    assert cog._witch_tables == {}
    await base.bank.set_balance(members[ALICE], 1000)
    await open_table(ALICE)
    assert await base.balance(ALICE) == 950
    token, _table = next(iter(cog._witch_tables.items()))
    refused = await join_table(BOB)
    assert any("余额不足" in text for text in base.texts(refused))
    assert cog._witch_tables[token]["state"] == "waiting"
    assert await base.balance(BOB) == 49
    await cog._witch_cancel(interaction(ALICE), token)
    assert await base.balance(ALICE) == 1000


async def test_witch_winner_payout_pool_and_text():
    await reset()
    _, _, _table, card = await start_game(ALICE, BOB, poison1=2, poison2=7, first=ALICE)
    loser = await eat(card, ALICE, 2)
    assert any("自罚一杯" in text for text in base.texts(loser))
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 1040
    assert (await base.state())["pool"] == 10
    description = card.embed.description or ""
    assert "胜者获得 90 credits" in description
    assert "10 credits 进入奖池" in description
    assert field(card.embed, "押注").startswith("每人 50 credits")


async def test_witch_payout_retry_after_bank_failure():
    await reset()
    _, _, table, card = await start_game(ALICE, BOB, poison1=2, poison2=7, first=ALICE)
    real_deposit = base.bank.deposit_credits
    failed = {"done": False}

    async def flaky(member, amount):
        if member.id == BOB and not failed["done"]:
            failed["done"] = True
            raise RuntimeError("bank down")
        return await real_deposit(member, amount)

    base.bank.deposit_credits = flaky
    try:
        await eat(card, ALICE, 2)
    finally:
        base.bank.deposit_credits = real_deposit
    assert (await base.state())["witch_table"]["state"] == "finished"
    assert await base.balance(BOB) == 950
    assert table["token"] in cog._witch_pending_results
    async with cog._lock(guild):
        assert await cog._witch_retry_pending_results_locked(guild)
    assert await base.balance(BOB) == 1040
    assert await base.balance(ALICE) == 950
    assert (await base.state())["pool"] == 10
    assert (await base.state())["witch_table"] == {}


async def test_witch_finished_storage_failure_refunds_once_across_reload():
    await reset()
    _, _, table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    original = cog._witch_persist

    async def fail(_guild, _table):
        return False

    cog._witch_persist = fail
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._witch_persist = original
    cog.cog_unload()
    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        assert (await base.state())["witch_table"] == {}
    finally:
        base.unpatch_guild_lookup()
        fresh.cog_unload()
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert (await base.state())["pool"] == 0
```

把五个新用例加进 `TESTS` 元组；其中 `test_witch_finished_storage_failure_refunds_once_across_reload` 直接替掉原有的 `test_recovery_preserves_published_result_when_storage_still_playing`（删掉旧函数，旧条目换成这个新名字，不要重复挂两次）。同时修改原有的余额断言：

- `test_open_posts_invitation_and_persists_metadata`：`ALICE` 余额改成 `950`；`stored` 加 `stake == 50`、`charged == [True]`。
- `test_join_sends_private_poison_pickers`：`ALICE` 和 `BOB` 余额都改成 `950`。
- `test_distinct_poisons_and_own_poison_loss`：`ALICE` 改成 `950`、`BOB` 改成 `1040`，补 `(await base.state())["pool"] == 10` 和结果卡包含 `"胜者获得 90 credits"`。
- `test_cancel_host_only_and_before_start`：撤席后补 `await base.balance(ALICE) == 1000`。
- `test_invitation_expiry`、`test_join_after_deadline_is_refused_and_cancels_table`、`test_failed_poison_picker_cancels_table`、`test_close_cancels_witch_table`：补余额回到 `1000` 的断言。
- `test_reload_recovery_cancels_witch_and_clears_config`：卸载前补 `ALICE == 950`、`BOB == 950`，重载后仍为 `1000`。
- `test_finished_result_survives_restart_cleanup_retry`：补重载前后 `ALICE == 950`、`BOB == 1040`、`pool == 10`，证明没有再次发奖或退款。
- `test_failed_result_publication_is_retried_before_new_hosting`：把存储状态断言改成 `state == "finished"`，并补 `ALICE == 950`、`BOB == 1040`，重试发布后仍不变（新设宴的 `CAROL == 950`）。
- `test_recovery_preserves_published_result_when_storage_still_playing` 替换成上面的 `test_witch_finished_storage_failure_refunds_once_across_reload`（行为改为：结算前存不进记录就退款取消，而不是把结果卡当成已结清）。
- `test_recovery_keeps_record_when_card_fetch_fails`：重载后补 `ALICE == 1000`（新流程在卡片取不到时也先退押注，记录因卡片清理失败保留）。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -30`
Expected: 新用例失败（余额仍为 1000、没有 `押注` 字段、没有退款/发奖），旧用例中带余额断言的失败。

- [ ] **Step 3: 给卡面加押注栏**

修改 `rpsarena/witch.py` 的 `table_embed(record, text, currency)`：

```python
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
        value=f"每人 {stake} {currency} · 赢家 {prize} {currency}，{fee} {currency} 进奖池",
        inline=True,
    )
    ...
```

其余字段保持原样。所有 `witch.table_embed(...)` 调用点都先 `currency = await bank.get_currency_name(guild)` 再传入：`_post_witch_card`、`_edit_witch_card`、`_witch_retire_stored_card`、`_witch_publish_pending_result_locked`。

- [ ] **Step 4: 写持久化、扣款与退款辅助函数**

在 `rpsarena/__init__.py` 的 `_witch_stored` 附近实现：

1. `_witch_stored(record)`：
   - 原键加 `stake/before/taking/charged/refunding/text/verdict`。
   - 当 `record.get("state") == "finished"` 时再加 `eaten/reveal`。
   - 对 `before` 等列表做 `list(...)` 复制，避免存引用。

2. `_witch_charge_seat_locked(guild, table, index, user_id) -> str`：
   - `before = await bank.get_balance(_bank_member(guild, user_id))`。
   - 确保 `before/taking/charged/refunding` 长度覆盖 `index`，写入 `before[index] = int(before)`、`taking[index] = True`、`charged[index] = False`、`refunding[index] = False`。
   - `if not await self._witch_persist(guild, table): table["taking"][index] = False; return "store"`。
   - `try: await bank.withdraw_credits(_bank_member(guild, user_id), int(table.get("stake") or WITCH_STAKE))`；异常时记日志、`taking[index] = False`、`await self._witch_persist(guild, table)`、返回 `"bank"`。
   - 成功后 `charged[index] = True`、`taking[index] = False`；`if not await self._witch_persist(guild, table): log.warning(...)`，返回 `""`。

3. `_witch_refund_locked(guild, record, only=None) -> bool`：
   - 做法照 `_refund_charged`（1472-1596 行）：读存储里的同 token 记录（取不到就用传入的 `record`），按 `players` 下标逐个座位处理。
   - 需要退的条件：`charged[index] or taking[index]`；`only` 给定时只处理这些下标。
   - `refunding[index]` 为真时：对比当前余额和 `before[index]`，等于 `before - stake` 就完成退款，等于 `before` 就清标记；其他情况记错误日志并清标记不付款。
   - 只有 `taking` 没有 `charged` 时：当前余额等于 `before - stake` 才认定已扣；等于 `before` 则清意图跳过；其他情况记错误并清意图。
   - 真正要退时先写 `refunding[index] = True` 并 `_witch_persist`；**写失败就直接返回 `False`，不调用 `deposit_credits`**（避免崩溃后重复退款）。
   - 然后 `await bank.deposit_credits(_bank_member(guild, player_id), stake)`；失败记日志、保留 `refunding` 标记、继续处理其他座位并最终返回 `False`；成功清掉 `charged/taking/refunding` 并保存。
   - 任何保存失败都返回 `False`。

- [ ] **Step 5: 把扣款和退款接进开桌、赴宴、取消、重载、关闭**

1. `_witch_open`：
   - 在设宴校验链的 `elif self._revenge_busy(guild.id, user_id): ...` 之后新增：取 `currency = await bank.get_currency_name(guild)`；`elif not await bank.can_spend(interaction.user, WITCH_STAKE): reply = f"你的余额不足，需要 {WITCH_STAKE} {currency}。"`。
   - 新桌子加字段：`"stake": int(WITCH_STAKE), "before": [], "taking": [], "charged": [], "refunding": []`。
   - 卡片发出并设置好 `view.message` 之后，原 `persisted = await self._witch_persist(guild, table)` 改为先准备长度为 1 的数组，再调用 `error = await self._witch_charge_seat_locked(guild, table, 0, user_id)`：
     - `"store"`：走原有的“毒桃宴发布失败，请稍后重试。”卡片修改和清理路径。
     - `"bank"`：调用 `await self._witch_abort_locked(guild, token, "扣款失败，毒桃宴已取消。")`，回复 `"扣款失败，毒桃宴未摆下。"`，不保留桌子。
     - `""`：按原成功路径保留 `expire_task` 并回复 `"毒桃宴已摆下，等待另一位客人赴宴。"`。
   - 原来 `_unloaded` 分支里调用 `_witch_retire_unloaded_card` 时，若已扣款必须退款（由 Step 5 第 4 条的改写实现）。

2. `_witch_join`：
   - 在 `_witch_revenge_busy` 检查后、进入 `else` 前加余额检查：`currency = await bank.get_currency_name(guild)`，`if not await bank.can_spend(interaction.user, WITCH_STAKE): reply = f"你的余额不足，需要 {WITCH_STAKE} {currency}。"`。
   - `else` 分支里：取消 `expire_task`；`table["players"] = [int(table["host_id"]), user_id]`；把 `before/taking/charged/refunding` 补到长度 2（新位置先放 `0/False/False/False`；主机位置沿用已有 `charged[0]`）；`state = "choosing"`；先 `persisted = await self._witch_persist(guild, table)`；失败走原“毒桃宴开启失败，请稍后重试。”中止路径。
   - 持久化成功后调用 `error = await self._witch_charge_seat_locked(guild, table, 1, user_id)`；若 `error` 非空：`await self._witch_abort_locked(guild, found_token, "扣款失败，毒桃宴已取消，押注已退回。")`，`reply = "扣款失败，毒桃宴已取消，押注已退回。"`，不设置 `reserved`。
   - 收费成功后保留原 `reserved = True` 和私密下毒消息流程。

3. `_witch_abort_locked(guild, token, text) -> bool`：
   - 保持返回 `bool`（是否已退清）；调用方可以不接返回值。
   - 弹出内存桌子、停表、禁用私密面板、弹 `_witch_interactions`。
   - 用内存桌子和存储里同 token 的记录合并出 `record`（以内存最新标志为准），设 `state="cancelled"`、`text=text`，先 `_witch_persist`。
   - 调 `refunded = await self._witch_refund_locked(guild, record)`。
   - 编辑卡片为 `text`；卡片编辑成功且 `refunded` 为真才 `_witch_clear_token`；否则保留已取消记录给重试清理。
   - 返回 `refunded`。

4. `_witch_retire_unloaded_card(guild, token, table, message)`：
   - 先写取消记录并 `await self._witch_refund_locked(guild, {**table, "state": "cancelled"})`；卡片能删则删。
   - 只有退款成功且卡片清理成功（删除成功或 NotFound）时才 `_witch_clear_token`；否则保留记录让下次加载恢复。

5. `_witch_retry_orphan_locked`、`_witch_recover_guild`：
   - 新增 `_witch_reconcile_stored_locked(guild, record) -> bool`：
     - 有 `verdict`：补全 `final`（含 `state="finished"`、`text`、`verdict`、`eaten`、`reveal`），调 `_witch_settle_locked`；成功后用 `_witch_publish_pending_result_locked(guild, token, {"guild_id": guild.id, "final": final, "text": text, "view": None})` 重发/重写结果卡；再返回结果。
     - 没有 `verdict`：若状态不是 `cancelled` 则设 `state="cancelled"`、`text="毒桃宴因重启取消。"` 并持久化；调 `_witch_refund_locked`；再调 `_witch_retire_stored_card` 处理卡；都成功返回 `True`。
   - `_witch_retry_orphan_locked`：先处理内存里的 pending 结果（原有逻辑，但 `_witch_publish_pending_result_locked` 内部会先结算）；否则调 `_witch_reconcile_stored_locked`；成功才清 token 并清空 `data["witch_table"]`。
   - `_witch_recover_guild`：保留对 token、另一桌占用、pending 结果的检查；没有 pending 时调 `_witch_reconcile_stored_locked`；失败保留记录（`keep_record = True`）；成功清记录。

- [ ] **Step 6: 在吃毒分支做基础结算与发奖**

新增 `_witch_verdict_locked(guild, table, loser, number, *, timeout) -> dict`：
- 取 `players`、`winner = witch.winner_of(players, loser)`、`stake = int(table.get("stake") or WITCH_STAKE)`、`prize, fee = witch.pot_split(stake, len(players))`、`currency = await bank.get_currency_name(guild)`。
- `reveal = witch.poison_reveal(table.get("poisons") or {}, players)`，`eaten = list(table.get("eaten") or [])`。
- 文本：
  ```python
  prefix = f"时间到，{number} 号桃被塞进了 <@{loser}> 的嘴里。\n" if timeout else ""
  text = (
      f"{prefix}毒桃宴散场 · 胜者 <@{winner}> ／ 中毒者 <@{loser}> · 请自罚一杯。\n"
      f"胜者获得 {prize} {currency}，{fee} {currency} 进入奖池。"
  )
  ```
- 返回 `verdict`：`winner`、`loser`、`prize`、`fee`、`committed=False`、`paying=False`、`paid=False`、`winner_before=0`、`unpaid=False`、`text`、`eaten`、`reveal`。

新增 `_witch_settle_locked(guild, record) -> bool`：
1. `verdict = record.get("verdict") or {}`；为空直接 `True`。
2. 未 `committed`：读 `fresh = await cfg.all()`；构造 `next_verdict = {**verdict, "committed": True}`；一次 `cfg.set({**fresh, "pool": int(fresh.get("pool") or 0) + int(verdict.get("fee") or 0), "witch_table": self._witch_stored({**record, "verdict": next_verdict})})`；成功后把 `verdict["committed"] = True`。失败记日志返回 `False`。
3. 未 `paid`：
   - 未 `paying`：读 `winner_before = await bank.get_balance(winner_member)`；置 `verdict["winner_before"]`、`verdict["paying"] = True`；`await self._witch_persist(guild, record)` 失败则恢复 `paying = False` 并返回 `False`。
   - 读当前余额 `now`：等于 `winner_before + prize` → 视为已发；等于 `winner_before` → `await bank.deposit_credits(winner_member, prize)`，异常记日志返回 `False`；其他值 → 记错误日志，置 `verdict["paid"] = True`、`verdict["unpaid"] = True`，并在 `verdict["text"]` 末尾加 `"\n奖励发放失败，请联系管理员。"`。
   - 成功后 `verdict["paid"] = True` 并 `_witch_persist`；失败返回 `False`。
4. `record["text"] = verdict["text"]`；返回 `True`。

改造 `_witch_advance_locked` 的吃毒分支：
- 补完 `table["eaten"]` 后调用 `verdict = await self._witch_verdict_locked(guild, table, loser, number, timeout=timeout)`；构造：
  ```python
  final = {
      **table,
      "state": "finished",
      "turn_id": 0,
      "eaten": list(table.get("eaten") or []),
      "reveal": verdict["reveal"],
      "text": verdict["text"],
      "verdict": verdict,
  }
  ```
- 在停表、弹桌之前尝试 `persisted = await self._witch_persist(guild, final)`；失败则调用 `await self._witch_abort_locked(guild, token, "毒桃宴结算失败，押注已退回。")`，返回 `{"reply": "毒桃宴结算失败，押注已退回。", "finished": True}`（不创建结果视图，不发奖，不写胜负统计）。
- 持久化成功后继续现有停表、创建 `WitchAgainView`、编辑卡片的流程；在编辑卡片前调用 `settled = await self._witch_settle_locked(guild, final)`。
- 卡片编辑成功且 `settled` 为真：`await self._witch_persist(guild, final)` 后 `_witch_clear_token`（保持原流程）。
- 卡片编辑失败，或 `settled` 为假：把 `{"guild_id": guild.id, "final": final, "text": verdict["text"], "view": result_view}` 放进 `_witch_pending_results`，保留存储记录并调度重试（原逻辑加 `settled` 条件）。
- 返回的 `reply` 保持原样（`"你吃到了毒桃，自罚一杯。"`，超时带前缀）。

更新 `_witch_publish_pending_result_locked`：开头取出 `final` 后先 `if not await self._witch_settle_locked(guild, final): return False`；用 `final["verdict"]["text"]` 作为 `text`；卡片渲染传 `currency`。

- [ ] **Step 7: 跑测试确认通过**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -8`
Expected: `44 passed, 0 failed`。

Run: `.venv/Scripts/python.exe tests/test_rpsarena.py 2>&1 | tail -5`
Expected: `230 passed, 0 failed`（如只有既有的偶发时间用例失败，重跑一次确认）。

---

### Task 3: 连胜连败统计与彩头转账

**Files:**
- Modify: `rpsarena/__init__.py`：
  - `RPSArena.__init__` 的 `register_member`（约 676-678 行）
  - `_witch_verdict_locked`、`_witch_settle_locked`
- Modify: `tests/test_rpsarena.py:512-519`（`reset()` 清理新成员字段）
- Test: `tests/test_witch.py`

**Interfaces:**
- Consumes: Task 1 的 `streak_bonus`、`next_streak`；Task 2 的 `verdict`/`_witch_settle_locked`。
- Produces: 结果 `verdict` 追加字段 `loser_win_streak`、`winner_loss_streak`、`bonus_end`、`bonus_comeback`、`bonus_due`、`bonus_actual`、`bonus_taking`、`bonus_taken`、`loser_before`、`stats`。

**成员配置字段：**

```python
self.config.register_member(
    rating=START_RATING, wins=0, losses=0, season=0, claim_day=0, games=0,
    witch_wins=0, witch_losses=0, witch_win_streak=0, witch_loss_streak=0,
    witch_best_win_streak=0,
)
```

- [ ] **Step 1: 写失败测试并让 `reset()` 清理新字段**

在 `tests/test_rpsarena.py:512-519` 的循环里补：

```python
        await mcfg.witch_wins.set(0)
        await mcfg.witch_losses.set(0)
        await mcfg.witch_win_streak.set(0)
        await mcfg.witch_loss_streak.set(0)
        await mcfg.witch_best_win_streak.set(0)
```

在 `tests/test_witch.py` 新增：

```python
async def test_witch_ending_win_streak_pays_bonus_from_loser():
    await reset()
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_wins.set(3)
    await alice_cfg.witch_win_streak.set(3)
    await alice_cfg.witch_best_win_streak.set(3)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    await eat(card, ALICE, 1)
    assert await base.balance(ALICE) == 920
    assert await base.balance(BOB) == 1070
    assert (await base.state())["pool"] == 10
    description = card.embed.description or ""
    assert "终结了 <@%s> 的 3 连胜" % ALICE in description
    assert "30 credits" in description
    loser_data = await alice_cfg.all()
    assert loser_data["witch_loss_streak"] == 1
    assert loser_data["witch_win_streak"] == 0
    assert loser_data["witch_losses"] == 1
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    winner_data = await bob_cfg.all()
    assert winner_data["witch_win_streak"] == 1
    assert winner_data["witch_best_win_streak"] == 1


async def test_witch_comeback_bonus_taken_from_loser():
    await reset()
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    await bob_cfg.witch_losses.set(3)
    await bob_cfg.witch_loss_streak.set(3)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    await eat(card, ALICE, 1)
    assert await base.balance(ALICE) == 920
    assert await base.balance(BOB) == 1070
    description = card.embed.description or ""
    assert "结束 3 连败" in description
    assert "30 credits" in description
    winner_data = await bob_cfg.all()
    assert winner_data["witch_win_streak"] == 1
    assert winner_data["witch_loss_streak"] == 0


async def test_witch_both_streak_bonuses_stack():
    await reset()
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    await alice_cfg.witch_win_streak.set(3)
    await bob_cfg.witch_loss_streak.set(4)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    await eat(card, ALICE, 1)
    assert await base.balance(ALICE) == 880
    assert await base.balance(BOB) == 1110
    description = card.embed.description or ""
    assert "3 连胜" in description and "4 连败" in description
    assert "30 credits" in description and "40 credits" in description


async def test_witch_streak_bonus_clamped_by_balance():
    await reset(balances={ALICE: 60})
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_win_streak.set(3)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    await eat(card, ALICE, 1)
    assert await base.balance(ALICE) == 0
    assert await base.balance(BOB) == 1050
    assert "只付了 10/30" in (card.embed.description or "")

    await reset(balances={ALICE: 50})
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_win_streak.set(3)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    await eat(card, ALICE, 1)
    assert await base.balance(ALICE) == 0
    assert await base.balance(BOB) == 1040
    assert "只付了 0/30" in (card.embed.description or "")


async def test_witch_cancelled_game_leaves_streaks_unchanged():
    await reset()
    await open_table(ALICE)
    token, _table = next(iter(cog._witch_tables.items()))
    await cog._witch_cancel(interaction(ALICE), token)
    for player_id in (ALICE, BOB):
        data = await cog.config.member_from_ids(guild.id, player_id).all()
        assert data["witch_wins"] == 0 and data["witch_losses"] == 0
        assert data["witch_win_streak"] == 0 and data["witch_loss_streak"] == 0
        assert data["witch_best_win_streak"] == 0
```

把五个新用例加进 `TESTS` 元组。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -30`
Expected: 新用例失败（彩头未扣、计数未更新）。

- [ ] **Step 3: 在结算数据里加入彩头与统计**

修改 `_witch_verdict_locked(guild, table, loser, number, *, timeout)`：

1. 取 `winner_data = await self.config.member_from_ids(guild.id, winner).all()`、`loser_data = await self.config.member_from_ids(guild.id, loser).all()`。
2. `loser_win_streak = int(loser_data.get("witch_win_streak") or 0)`、`winner_loss_streak = int(winner_data.get("witch_loss_streak") or 0)`。
3. `ended, comeback = witch.streak_bonus(loser_win_streak, winner_loss_streak)`；`due = ended + comeback`。
4. `loser_balance = int(await bank.get_balance(_bank_member(guild, loser)))`；`actual = min(due, max(0, loser_balance))`。
5. 用 `witch.next_streak` 计算两人的新 `(连胜, 连败, 最高连胜)`，再组装绝对统计：
   ```python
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
   ```
6. 基础文本后追加彩头行：
   ```python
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
   ```
7. `verdict` 加上：`loser_win_streak`、`winner_loss_streak`、`bonus_end=ended`、`bonus_comeback=comeback`、`bonus_due=due`、`bonus_actual=actual`、`bonus_taking=False`、`bonus_taken=False`、`loser_before=loser_balance`、`stats`，并让 `verdict["text"] = text`。

- [ ] **Step 4: 在结算里回写统计、扣彩头、合并发奖**

修改 `_witch_settle_locked(guild, record)`：

1. 开头（`committed` 之前）用 `for member_id, row in (verdict.get("stats") or {}).items():` 把 5 个成员字段写成绝对数值（`witch_wins/witch_losses/witch_win_streak/witch_loss_streak/witch_best_win_streak`）；任一 `set` 异常记日志返回 `False`（绝对写可安全重试）。
2. 在发奖之前处理彩头：
   ```python
   due = int(verdict.get("bonus_due") or 0)
   if due > 0 and not verdict.get("bonus_taken"):
       actual = int(verdict.get("bonus_actual") or 0)
       if actual <= 0:
           verdict["bonus_taken"] = True
           if not await self._witch_persist(guild, record):
               return False
       else:
           member = _bank_member(guild, int(verdict["loser"]))
           before = int(verdict.get("loser_before") or 0)
           if not verdict.get("bonus_taking"):
               verdict["bonus_taking"] = True
               if not await self._witch_persist(guild, record):
                   verdict["bonus_taking"] = False
                   return False
           try:
               now = int(await bank.get_balance(member))
           except Exception:
               log.exception("rpsarena: could not read the witch loser balance")
               return False
           if now == before - actual:
               verdict["bonus_taken"] = True
               verdict["bonus_taking"] = False
           elif now == before:
               try:
                   await bank.withdraw_credits(member, actual)
               except Exception:
                   log.exception("rpsarena: could not withdraw the witch streak bonus")
                   return False
               verdict["bonus_taken"] = True
               verdict["bonus_taking"] = False
           else:
               log.error(
                   "rpsarena: loser balance moved during the witch bonus (before %s, now %s)",
                   before,
                   now,
               )
               verdict["bonus_actual"] = 0
               verdict["bonus_taken"] = True
               verdict["bonus_taking"] = False
           if not await self._witch_persist(guild, record):
               return False
   ```
3. 发奖金额改成 `amount = int(verdict.get("prize") or 0) + int(verdict.get("bonus_actual") or 0)`；其余 `committed/paying/paid` 流程照 Task 2。
4. 奖金发放失败/余额变动分支保留 `unpaid` 逻辑并更新 `verdict["text"]`。

- [ ] **Step 5: 跑测试确认通过**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -8`
Expected: `49 passed, 0 failed`。

---

### Task 4: 二桃排行榜与入口

**Files:**
- Modify: `rpsarena/__init__.py`：
  - `HubWitchView`（约 636-651 行）
  - 新增 `HubWitchLeaderboardView`（放在 `HubWitchView` 后面）
  - `_hub_page`（约 1965-2017 行）新增 `"witch_leaderboard"` 页面
  - 新增 `_witch_leaderboard_text`（放在 `_leaderboard_text` 约 2595 行附近）
  - `_leaderboard_text` 末尾追加二桃榜
- Test: `tests/test_witch.py`

**Interfaces:**
- Consumes: Task 1 的 `witch.leaderboard_rows`；Task 3 的成员字段。
- Produces:
  - `RPSArena._witch_leaderboard_text(guild, user_id) -> str`
  - `HubWitchView` 增加「二桃榜」按钮（label `"二桃榜"`，custom_id `"rpsarena_hub_witch_rank"`），回调 `self.cog._hub_page(interaction, self, "witch_leaderboard")`
  - `HubWitchLeaderboardView(HubView)`，按钮「返回」`custom_id="rpsarena_hub_back_witch_rank"`，回调 `self.cog._hub_page(interaction, self, "witch")`
  - `_hub_page` 的 `"witch_leaderboard"`：embed 标题 `"黑暗决斗 · 二桃杀三士榜"`，描述 `await self._witch_leaderboard_text(interaction.guild, user_id)`，视图 `HubWitchLeaderboardView`

- [ ] **Step 1: 写失败测试**

在 `tests/test_witch.py` 新增：

```python
async def test_witch_leaderboard_page_and_order():
    await reset()
    for member_id, values in (
        (ALICE, (5, 1, 2, 0, 3)),
        (BOB, (3, 3, 0, 2, 3)),
        (CAROL, (1, 0, 1, 0, 1)),
    ):
        cfg_ = cog.config.member_from_ids(guild.id, member_id)
        wins, losses, win_streak, loss_streak, best = values
        await cfg_.witch_wins.set(wins)
        await cfg_.witch_losses.set(losses)
        await cfg_.witch_win_streak.set(win_streak)
        await cfg_.witch_loss_streak.set(loss_streak)
        await cfg_.witch_best_win_streak.set(best)
    _, view = await base.open_hub(ALICE)
    _, games = await base.press_hub(view, "游戏", ALICE)
    _, witch_page = await base.press_hub(games, "二桃", ALICE)
    assert [button.label for button in witch_page.children] == [
        "设宴", "赴宴", "撤宴", "二桃榜", "返回",
    ]
    board_inter, board_view = await base.press_hub(witch_page, "二桃榜", ALICE)
    entry = board_inter.outbox[-1]
    assert entry["embed"].title == "黑暗决斗 · 二桃杀三士榜"
    description = entry["embed"].description
    assert f"1. <@{ALICE}> — 5 胜 1 负（83%）· 当前 2 连胜 · 最高 3 连胜" in description
    assert f"2. <@{BOB}> — 3 胜 3 负（50%）· 当前 2 连败 · 最高 3 连胜" in description
    assert f"3. <@{CAROL}> — 1 胜 0 负（100%）· 当前 1 连胜 · 最高 1 连胜" in description
    assert "你的排名：1. <@" in description
    assert [button.label for button in board_view.children] == ["返回"]
    back_inter, _ = await base.press_hub(board_view, "返回", ALICE)
    assert back_inter.outbox[-1]["embed"].title == "黑暗决斗 · 二桃杀三士"

    _, view = await base.open_hub(DAVE)
    _, games = await base.press_hub(view, "游戏", DAVE)
    _, witch_page = await base.press_hub(games, "二桃", DAVE)
    dave_inter, _ = await base.press_hub(witch_page, "二桃榜", DAVE)
    assert "你还没有二桃战绩" in dave_inter.outbox[-1]["embed"].description


async def test_witch_leaderboard_appears_in_main_board():
    await reset()
    carol = cog.config.member_from_ids(guild.id, CAROL)
    await carol.witch_wins.set(2)
    await carol.witch_losses.set(1)
    await carol.witch_win_streak.set(2)
    await carol.witch_best_win_streak.set(2)
    inter = interaction(ALICE)
    await base.press(base.panel_view(), "排行榜", inter)
    content = base.texts(inter)[-1]
    assert "二桃杀三士榜（按胜场）" in content
    assert f"<@{CAROL}> — 2 胜 1 负（66%）" in content
    assert "你还没有二桃战绩" in content
```

把两个新用例加入 `TESTS`；并把原 `test_duel_hub_witch_page` 里的按钮列表断言改成 `["设宴", "赴宴", "撤宴", "二桃榜", "返回"]`。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -20`
Expected: 新用例失败（找不到“二桃榜”按钮/文字）。

- [ ] **Step 3: 实现榜单文字与页面**

1. 在 `rpsarena/__init__.py` 加 `_witch_leaderboard_text(guild, user_id) -> str`：
   ```python
   async def _witch_leaderboard_text(self, guild: discord.Guild, user_id: int) -> str:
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
   ```
2. 修改 `_leaderboard_text`：保留原天梯行和“你的排名/你还没有战绩”，末尾加：
   ```python
   lines.append("")
   lines.append(await self._witch_leaderboard_text(guild, user_id))
   ```
3. 在 `HubWitchView` 里加：
   ```python
   @discord.ui.button(label="二桃榜", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_witch_rank")
   async def leaderboard(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
       await self.cog._hub_page(interaction, self, "witch_leaderboard")
   ```
   并新增：
   ```python
   class HubWitchLeaderboardView(HubView):
       @discord.ui.button(label="返回", style=discord.ButtonStyle.gray, custom_id="rpsarena_hub_back_witch_rank")
       async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
           await self.cog._hub_page(interaction, self, "witch")
   ```
4. 修改 `_hub_page`：在 `elif page == "witch":` 之后加：
   ```python
   elif page == "witch_leaderboard":
       embed = _hub_embed(
           await self._witch_leaderboard_text(interaction.guild, user_id),
           "黑暗决斗 · 二桃杀三士榜",
       )
       view = HubWitchLeaderboardView(self, user_id, panel_id)
   ```
   同时把 `page == "witch"` 的简介文字更新为包含押注：`"两人一桌，每人押 50 桃贝；9 颗编号桃子；各自私密下毒，轮流吃桃，吃到毒桃的人输；赢家拿 90，10 进奖池。"`（用 `WITCH_STAKE` 拼出 50 也行）。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -8`
Expected: `51 passed, 0 failed`。

Run: `.venv/Scripts/python.exe tests/test_rpsarena.py 2>&1 | tail -5`
Expected: `230 passed, 0 failed`（新增的二桃榜段落不会破坏原排行榜断言）。

---

### Task 5: 文档、部署清单与隐私声明

**Files:**
- Modify: `README.md`（第 3、9、123-129、141、155、262-283、289-302 行附近）
- Modify: `UPDATE.md`（第 21、29、71-80、86、115-131 行附近）
- Modify: `DEPLOY.md`（第 286-288 行附近，必要时补二桃榜入口）
- Modify: `info.json`（description 字段）
- Modify: `rpsarena/info.json`（end_user_data_statement 字段）

**Interfaces:**
- Consumes: 前四个任务定下的常量名、文案和入口。
- Produces: 与实际行为一致的文档。

- [ ] **Step 1: 更新 README**

- 开头简介与功能列表：把“二桃不押桃贝、纯娱乐”改成“每人押 50 桃贝，赢家拿 90，10 进奖池；连胜连败有彩头；有独立二桃榜；不计天梯积分”。
- “二桃杀三士”小节：
  - 设宴扣 50、赴宴扣 50、余额不足拒绝。
  - 胜负结算：赢家 90、奖池 10；彩头规则（n≥3，终结连胜输家付 10×n，连败翻身从输家拿 10×n，叠加、余额不足扣到 0、卡面写明差额）。
  - 哪些情况退款（撤席、无人赴宴、重载/重启、关闭天梯、扣款或面板失败）。
  - 连胜连败按服务器累计、不随每日赛季清零；排行榜规则与入口（二桃页“二桃榜”按钮，主排行榜追加二桃榜）。
  - 再来一局：点按钮的人先扣 50 设宴。
  - 数据说明：对局中仍不存毒药和吃桃；结束后揭晓信息与结算只保留到卡片清理。
- 面板/`/黑暗决斗` 按钮表：二桃页按钮改成“设宴、赴宴、撤宴、二桃榜、返回”；排行榜说明提到追加二桃榜。
- “想改规则”常量表加：
  - `WITCH_STAKE` | `50` | 二桃每人押注
  - `WITCH_FEE_PERCENT` | `10` | 二桃押金进奖池的百分比
  - `WITCH_STREAK_MIN` | `3` | 连胜/连败彩头的最低场数 n
  - `WITCH_STREAK_UNIT` | `10` | 彩头每 1 场连胜/连败的桃贝数（10×n）
- “保存的数据”和“测试”段落更新新增字段、押注/退款/彩头/榜单覆盖描述。

- [ ] **Step 2: 更新 UPDATE.md 和 DEPLOY.md**

- `UPDATE.md`：把二桃相关“纯娱乐、不押桃贝、不进奖池”的描述改成新规则；补押注/退款、彩头、二桃榜和重启/关闭退款说明；更新“更新后检查一遍”里二桃条目，加入“设宴/赴宴各扣 50、取消退回 50；连胜/连败彩头；二桃榜可见”。
- `DEPLOY.md`：把二桃验证清单里“余额不变”改成“设宴人和赴宴人各扣 50，取消后各退回 50”；补一条二桃榜/彩头检查；若清单里有按钮列表，补“二桃榜”。

- [ ] **Step 3: 更新两个 info.json**

- `info.json` 的 `description`：二桃描述改为“押 50 桃贝、赢家 90、10 进奖池，带连胜连败彩头与排行榜”。
- `rpsarena/info.json` 的 `end_user_data_statement`：
  - 服务器级 `witch_table` 说明补充：押注金额、扣款/退款标记、结算结果与文本；对局中不存毒药与吃桃记录，结束后揭晓的毒药位置和吃桃记录只在结果清理前保存。
  - 成员级新增：二桃胜负场数、当前连胜/连败、最高连胜。
  - 说明用途：结算二桃押注与彩头、重试退款/发奖、显示二桃榜和连胜。

- [ ] **Step 4: 自查文档与代码一致**

Run: `grep -rn "不押桃贝\|纯娱乐\|不进奖池" README.md UPDATE.md DEPLOY.md info.json rpsarena/info.json`
Expected: 除历史版本对比表的“原来”列外，不再出现描述当前二桃为免费的句子（历史对比行可保留“没有/不押”的旧版本描述，需人工确认语义）。

---

### Task 6: 全量验证

**Files:**
- 无新改动；跑全部测试并核对回归。

- [ ] **Step 1: 跑三套测试**

Run: `.venv/Scripts/python.exe tests/test_witch.py 2>&1 | tail -5`
Expected: `51 passed, 0 failed`。

Run: `.venv/Scripts/python.exe tests/test_rpsarena.py 2>&1 | tail -5`
Expected: `230 passed, 0 failed`（如只有既有时间敏感用例偶发失败，重跑一次）。

Run: `.venv/Scripts/python.exe tests/test_bridge.py 2>&1 | tail -5`
Expected: `63 passed, 0 failed`。

- [ ] **Step 2: 核对所有验收点**

- [ ] 二桃只有一名玩家时也能设宴，余额 ≥50 才扣款；不足 50 拒绝。
- [ ] 赴宴扣除 50；取消、超时、重载、关闭天梯后双方回到原余额。
- [ ] 赢家得到 90 + 应得彩头（受输家余额封顶）；奖池只加 10；输家不被扣成负数。
- [ ] n≥3 连胜被终结、n≥3 连败后获胜各自触发；同局叠加；取消局不改连胜连败。
- [ ] 结果卡文案包含基础结算、彩头明细和余额不足差额。
- [ ] `/黑暗决斗` → 游戏 → 二桃页有“二桃榜”按钮，打开后按胜场/胜率/最高连胜排序，显示前 10 与自己的排名；没打过显示“你还没有二桃战绩”。
- [ ] 主面板「排行榜」与 `/黑暗决斗` 排行榜页继续显示天梯榜，并追加二桃榜。
- [ ] 文档与两个 info.json 同步完成，文档中不再把当前二桃写成“不押桃贝、纯娱乐”。

- [ ] **Step 3: 汇总改动与测试结果**

向用户汇报：改了哪些文件、三套测试数字、已知取舍（余额不足封顶、同局叠加、榜首规则），不提交、不推送。
