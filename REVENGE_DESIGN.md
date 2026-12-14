# 复仇快捷开局与并发上限 · 设计提案

> 状态：提案（待评审） · 基线：main @ `832b25d` · 关联：PR #1（`feat/public-challenge-invites`）
>
> 本提案与 PR #1 **功能正交、无相互依赖**，可以以任意顺序合并；同文件的两处交叉点见第 10 节的合并策略。

## 0. 范围边界：本方案不做什么

本方案刻意与 PR #1 划清边界，避免两套赛后流程重复：

| | PR #1 负责（本方案不碰） | 本方案负责（PR #1 不涉及） |
|---|---|---|
| 公共消息 | 挑战邀请卡、对阵卡自动刷新（重发+删旧）、"本场赛果"播报、赛后 [发起挑战] 按钮 | **不新增任何公共消息** |
| 挑战流 | 公开邀请、一键应战、取消、过期关闭 | 不改挑战 / 邀请 / 对阵卡 / 赛果的任何逻辑 |
| 赛后入口 | 公共赛果下的 [发起挑战]（手动再来一局） | **私密结果弹窗 + 复仇协商 + 接受后立即开局**（快捷版再来一局） |
| 资金 | — | 不改扣款与结算算法，全部复用现有 `_accept` 扣款段与 `_reconcile` 恢复逻辑 |
| 并发 | — | 每服务器同时进行对局数上限 `MAX_CONCURRENT_MATCHES` |

为什么复仇按钮必须放在私密（ephemeral）弹窗而不是 PR #1 的公共赛果卡：公共消息的按钮无法按观看者区分状态，而本需求要求"败方高亮可点、胜方灰暗不可点"。两者的受众也不同——公共赛果面向全频道，结果弹窗只发给对局双方，不重复。

## 1. 目标交互（需求转译）

1. 猜拳结束后，**立即**给双方各弹一条私密结果消息：结果概要 + 小字（双方当前排名、剩余桃币、积分）+ 复仇按钮（败方高亮可点，胜方灰暗不可点）。
2. 败方点击复仇后，胜方收到一条私密消息：是否接受复仇申请，附 [接受] [拒绝] 两个高亮按钮。
3. 胜方选择"接受"：败方结果界面提示"对方已接受复仇"，随即跳入正常猜拳对局流程（同押注）。
4. 胜方选择"拒绝"：败方结果界面显示"对方拒绝了您的复仇申请"。

## 2. 总体流程（状态机）

```
对局结算（_settle_match 成功且产生胜者；双方超时/三连平退款局不弹）
   │  （在公共赛果 _post_result 之后追加，锁外）
   ├─ 双方各收 ephemeral 结果弹窗 [ResultView]，60 秒有效
   │     - 生成时预判：败方余额 < 原局押注 → 双方按钮直接置灰并注明"余额不足"
   │
   败方点 [复仇] ──→ 锁内校验（见第 6 节）
   │        ├─ 任一失败 → 败方收到原因提示，按钮置灰
   │        └─ 通过 → 登记 offer（仅内存）→ 败方弹窗按钮置灰 + "复仇申请已发送"
   │                  → 胜方收 ephemeral 确认弹窗 [RevengeResponseView]：[接受][拒绝]，60 秒有效
   │
   ├─ 接受 → 锁内二次校验 → 抽款（复用 _accept 扣款段）
   │          → 败方收到 "对方已接受复仇，新的对局开始！"
   │          → _play(guild, match, 败方点击交互, 胜方接受交互)   ← 正常猜拳流程
   ├─ 拒绝 → 败方收到 "对方拒绝了您的复仇申请。" 清理 offer
   └─ 60 秒未响应 → 败方收到 "对方未回应，复仇申请已过期。" 清理 offer
```

offer 生命周期内的防叠加规则：任一方存在未决 offer 时，不能再发起挑战 / 应战（`_on_stake`、`_on_accept` 锁内检查 `_revenges`）；反之点复仇要求无对局、无挂出挑战、无其他未决 offer。

## 3. 消息设计

### 3.1 结果弹窗（ephemeral，双方各一条，内容相同、按钮状态不同）

```
⚔️ 对局结束
<@胜者> 以 2:1 战胜 <@败者>

┌─ 小字区（embed footer / 窄 field，Discord footer 天生小号灰字）
│ <@胜者>  排名 #2 · 余额 86 桃贝 · 52 分（白银）
│ <@败者>  排名 #5 · 余额 3 桃贝 · 16 分（青铜）
└ 60 秒内败方可发起复仇

[复仇]  败方消息：ButtonStyle.success，enabled
        胜方消息：ButtonStyle.gray，disabled=True
```

- 排名/余额/积分在**结算完成后**实时读取（`_standings` + `bank.get_balance`），是结算后的最新值。
- 结果概要只保留一句（比分与胜负），奖励、奖池、积分变化等公共信息不在此重复——那是 PR #1 公共赛果的职责。

### 3.2 胜方确认弹窗（ephemeral）

```
<@败者> 向你发起复仇！（押注 20 桃贝）
60 秒内有效，接受后立即开始新的对局。

[接受 ButtonStyle.success]  [拒绝 ButtonStyle.danger]
```

## 4. 数据结构与常量

```python
# 常量区新增
REVENGE_TIMEOUT = 60          # offer 与确认弹窗的有效秒数
REVENGE_CHAIN_MAX = 3         # 同一对玩家连续复仇次数上限（防拉扯刷屏；可选）
MAX_CONCURRENT_MATCHES = 10   # 每服务器同时进行的对局上限（见第 8 节）

# cog __init__ 新增（仅内存，不落盘：offer 阶段未扣款，无资金风险）
self._revenges: Dict[Tuple[int, str], dict] = {}
# key: (guild_id, 原局 token)；value: {
#   "loser_id", "winner_id", "stake", "at", "chain",
#   "loser_interaction",        # 败方点复仇的 interaction（供后续 followup）
#   "status": "offered" | "accepted" | "declined" | "expired",
# }
```

重启/重载后内存 offer 自然消失——尚未扣款，无需持久化与恢复；接受后才走正式对局流程，具备现有的完整持久化 + 崩溃恢复保障。

## 5. 代码改动点（全部增量式）

| # | 位置 | 改动 | 说明 |
|---|---|---|---|
| 1 | 常量区 | +3 个常量 | 第 4 节 |
| 2 | 模块级 | 新增 `ResultView`、`RevengeResponseView` 两个 `discord.ui.View` | `interaction_check` 分别限定败方/胜方；`timeout=REVENGE_TIMEOUT`；登记进 `self._revenge_views` 集合供清理 |
| 3 | `RPSArena.__init__` | +`self._revenges`、+`self._revenge_views` | — |
| 4 | `_settle_match` 末尾（锁外） | **追加一行** `asyncio.create_task(self._send_result_popups(guild, verdict, data))` | 追加在现有代码之后，不移动现有行；退款局（`_cancel_match` 路径）不弹 |
| 5 | `_play` 首个 defer | `await accept_interaction.response.defer()` → `if not accept_interaction.response.is_done(): await ...` | **唯一必要的函数体内改动，仅一行**；复仇传入的胜方接受交互已 defer 过，不改动这行主流程会误判失败 |
| 6 | 新方法 `_send_result_popups` / `_handle_revenge` / `_handle_revenge_reply` / `_charge_and_start` | 纯新增 | `_charge_and_start` 是把 `_accept` 里扣款+崩溃恢复段（`__init__.py:1131-1220`）原样抽出，`_accept` 与复仇接受共用，**算法零改动** |
| 7 | 复仇开局 | `_play(guild, match, loser_interaction, winner_interaction)` 直接传入 | `_play` 对这两个参数的全部用法都是 `followup.send`，新鲜交互（<60 秒）直接可用，**不需要重构 `_play` 签名** |
| 8 | `_on_stake` / `_on_accept` | 锁内 busy 检查后 +3 行：offer 存在则拒绝、`len(matches) >= MAX_CONCURRENT_MATCHES` 则拒绝 | — |
| 9 | 清理点 | `_settle_season`（新加 `_end_invites` 旁）、`_close`、`cog_unload` 各 +1 行清 `self._revenges` | — |

## 6. 锁内校验清单（点击复仇时 / 胜方接受时各跑一遍）

1. 天梯面板仍开启且消息有效（复用 `_on_current_panel`）；
2. `self._unloaded` 为 False；
3. 双方 `_player_busy` 均为 False（60 秒窗口内任何一方都可能开局）；
4. offer 未过期：`time.time() < offer_at + REVENGE_TIMEOUT`（与 PR #1 给 `_accept` 加的挑战过期复核同一模式）；
5. 赛季未到结算点：`season_end > now`（复用 `_accept` 现有检查）；
6. `bank.can_spend` 双方通过；胜方 `max_balance` 检查通过（刚赢完钱，这条真实存在）；
7. 双方无未决 offer；连胜计数未超 `REVENGE_CHAIN_MAX`。

任何一项失败即拒绝，并按状态通知双方；**全部通过后才动钱**，动钱路径 100% 复用现有扣款段。

## 7. 边界情况

| 场景 | 处理 |
|---|---|
| 败方余额 < 原局押注 | 生成弹窗时预判置灰并注明；点击时校验兜底 |
| 胜方在窗口内开局/挂挑战 | busy 拦截，败方收到"对方无法应战" |
| 败方连点复仇 | 首次点击即置灰按钮；状态机二次点击忽略 |
| 同一胜方收到多个败方 offer | 允许并存、各自独立；接受任一后其余在各自接受时被 busy 拦截 |
| 窗口跨北京时间 00:00 | 校验 5 拦截："赛季结算中" |
| 私信关闭导致弹窗发不出 | 捕获 HTTPException，只提示败方"无法联系对方"，不影响资金 |
| 连续复仇链 | `chain` 计数随 offer 传递，超上限后按钮置灰并注明；拒绝/超时即清零 |
| 重启/重载 | 内存 offer 丢失（无资金风险）；已扣款的复仇对局走正式持久化恢复 |

## 8. 并发上限分析与推荐值

频道公共消息共享约 5 次/5 秒的桶（ephemeral 走 interaction webhook 独立桶，不受限，这是本方案高并发可用性的根基）：

| | 仅 main（现状） | main + PR #1 |
|---|---|---|
| 每局生命周期频道桶调用 | 约 8~12 次 | 约 10~13 次（邀请卡 + 埋卡重发"发新+删旧" + 赛果帖） |
| 持续并发贴桶点 | 8~9 局 | 7~8 局 |
| 推荐 `MAX_CONCURRENT_MATCHES` | **10** | **8** |

超限退化形式：公共卡/赛果延迟数秒（discord.py 自动 429 退避），出拳与复仇弹窗不受影响，**判分与资金永不因此出错**。默认 10；若 PR #1 合并，把常量改 8（一行）。另建议把挂出挑战数也 cap 在 25（与应战下拉列表的显示上限一致；PR #1 后每条挑战多一张公共卡，无上限的代价更高）。

## 9. 测试计划（在现有 tests/test_rpsarena.py 框架上追加）

1. 结算后双方收到结果弹窗，按钮状态正确（败方可点/胜方置灰）；
2. 退款局（双方超时/三连平）不弹窗；
3. 败方点复仇 → 胜方收到确认弹窗；接受后败方收到"对方已接受"、新对局开始、双方扣款正确；
4. 拒绝 → 败方收到"对方拒绝了您的复仇申请"；60 秒超时 → "对方未回应"；
5. 窗口内胜方已开局/败方已挂挑战 → 拦截文案正确，资金未动；
6. offer 窗口跨赛季边界 → 拦截；
7. offer 存在时 `_on_stake` / `_on_accept` 被拒；
8. `MAX_CONCURRENT_MATCHES`：第 N+1 场挑战与应战均被拒，N 场全部结束后恢复；
9. 重启后 offer 消失、无资金异常；连续复仇链达到上限后置灰；
10. 弹窗发送失败（HTTPException）不影响结算与资金。

## 10. 与 PR #1 的合并策略

本提案按 main（`832b25d`）实现，**不依赖、不等待 PR #1**。同文件 `__init__.py` 的交叉点仅两处，均可平凡解决：

1. `_play` 首个 defer 行：本提案的改法与 PR #1 的改法**内容完全一致**（条件式 defer）。两侧相同改动，git 自动合并或零成本手工解决。
2. `_settle_match` 末尾：PR #1 重写了函数尾部（`_post_result` + 编辑对阵卡 + `_refresh` 后移），本提案在其后追加一行挂钩。相邻行冲突，机械解决。

其余全部为纯新增（新类、新方法、常量、清理行）。无论哪个 PR 先合并，另一个 rebase 即可；功能运行时无任何耦合。
