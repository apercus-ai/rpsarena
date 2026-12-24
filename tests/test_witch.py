"""Assert-based tests for 二桃杀三士.

Run from the workspace root:

    .venv/Scripts/python.exe tests/test_witch.py
"""
from __future__ import annotations

import asyncio
import inspect
import time
import traceback
from contextlib import contextmanager

import test_rpsarena as base

import rpsarena
import rpsarena.witch as rules

ALICE = base.ALICE
BOB = base.BOB
CAROL = base.CAROL
DAVE = base.DAVE
ALL = (ALICE, BOB, CAROL, DAVE)

cog = None
guild = None
channel = None
panel = None
members = None


async def setup():
    global cog, guild, channel, panel, members

    await base.setup()
    cog = base.cog
    guild = base.guild
    channel = base.channel
    panel = base.panel_message
    members = base.members


async def reset(**overrides):
    if cog._witch_again.is_finished():
        cog._witch_again = rules.WitchAgainView(cog, timeout=None)
    for token, table in list(cog._witch_tables.items()):
        cog._witch_stop_locked(token, table)
    for task in list(cog._witch_retry_tasks):
        task.cancel()
    cog._witch_retry_tasks.clear()
    for task in list(cog._witch_retire_tasks):
        task.cancel()
    cog._witch_retire_tasks.clear()
    cog._witch_tables.clear()
    cog._witch_messages.clear()
    cog._witch_views.clear()
    cog._witch_interactions.clear()
    cog._witch_pending_results.clear()
    for view in list(cog._temp_views):
        view.stop()
    for task in list(cog._ttl_followups):
        task.cancel()
    cog._ttl_followups.clear()
    await base.reset(**overrides)
    rpsarena.WITCH_WAIT = 300
    rpsarena.WITCH_POISON_TIMEOUT = 60.0
    rpsarena.WITCH_TURN_TIMEOUT = 60.0
    rpsarena.WITCH_HINT_TTL = 8
    rpsarena.WITCH_CONFIRM_TTL = 30
    rpsarena.REVENGE_TIMEOUT = 60.0


def interaction(member_id):
    return base.FakeInteraction(members[member_id])


@contextmanager
def rule(name, value):
    old = getattr(rules, name)
    setattr(rules, name, value)
    try:
        yield
    finally:
        setattr(rules, name, old)


async def wait_until(predicate, timeout=3.0, label="condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        value = predicate()
        if inspect.isawaitable(value):
            value = await value
        if value:
            return value
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {label}")


async def open_table(host=ALICE):
    inter = interaction(host)
    await cog._witch_open(inter, command=True)
    return inter


async def join_table(member_id):
    inter = interaction(member_id)
    await cog._witch_join(inter)
    return inter


async def current_table():
    tables = list(cog._witch_tables.values())
    assert len(tables) == 1, tables
    return tables[0]


def current_card():
    tables = list(cog._witch_tables.values())
    assert len(tables) == 1, tables
    return cog._witch_messages[tables[0]["token"]]


def poison_view(inter, player_id):
    for entry in reversed(inter.outbox):
        view = entry.get("view")
        if (
            isinstance(view, rules.WitchPoisonView)
            and view.player_id == player_id
            and not view.is_finished()
        ):
            return view
    raise AssertionError(
        f"no poison view for {player_id}; outbox={base.texts(inter)!r}"
    )


async def pick_poison(inter, player_id, number):
    view = poison_view(inter, player_id)
    await base.press(view, str(number), interaction(player_id))
    return view


async def eat(card, player_id, number):
    assert isinstance(card.view, rules.WitchCardView), type(card.view)
    inter = interaction(player_id)
    await base.press(card.view, str(number), inter)
    return inter


def field(embed, name):
    return next(item.value for item in embed.fields if item.name == name)


def field_names(embed):
    return [item.name for item in embed.fields]


async def start_game(
    p1=ALICE,
    p2=BOB,
    poison1=2,
    poison2=7,
    *,
    first=ALICE,
):
    host_inter = await open_table(p1)
    join_inter = await join_table(p2)
    with rule("first_player", lambda players: first):
        await pick_poison(host_inter, p1, poison1)
        await pick_poison(join_inter, p2, poison2)
    table = await current_table()
    card = current_card()
    assert table["state"] == "playing"
    assert isinstance(card.view, rules.WitchCardView)
    return host_inter, join_inter, table, card


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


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


async def test_rules_collision_and_reveal():
    await reset()
    assert rules.remaining([1, 3]) == [2, 4, 5, 6, 7, 8, 9]
    assert rules.poison_reveal({ALICE: 3, BOB: 3}, [ALICE, BOB]) == (
        "3 号 · 两人都下了毒"
    )
    split = rules.poison_reveal({ALICE: 3, BOB: 7}, [ALICE, BOB])
    assert f"3 号 · <@{ALICE}> 下的毒" in split
    assert f"7 号 · <@{BOB}> 下的毒" in split
    assert rules.winner_of([ALICE, BOB], ALICE) == BOB
    grid = rules.peach_grid([3, 9])
    assert "3 ❌" in grid and "9 ❌" in grid and "1 🍑" in grid


# ---------------------------------------------------------------------------
# Opening, joining, cancelling
# ---------------------------------------------------------------------------


async def test_open_posts_invitation_and_persists_metadata():
    await reset()
    inter = await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    assert table["state"] == "waiting"
    assert table["host_id"] == ALICE
    assert table["players"] == [ALICE]
    assert isinstance(card.view, rules.WitchInviteView)
    assert card.view.token == token
    assert [getattr(child, "label", None) for child in card.view.children] == [
        "赴宴",
        "撤宴",
    ]
    stored = (await base.state())["witch_table"]
    assert stored["token"] == token
    assert stored["host_id"] == ALICE
    assert stored["stake"] == 50
    assert stored["charged"] == [True]
    assert "poisons" not in stored
    assert "eaten" not in stored
    assert abs((table["expires_at"] - table["created_at"]) - rpsarena.WITCH_WAIT) < 1
    assert await base.balance(ALICE) == 950
    assert any("毒桃宴已摆下" in text for text in base.texts(inter))
    assert cog._witch_busy(guild.id, ALICE) is True
    assert cog._witch_busy(guild.id, BOB) is False
    assert table.get("expire_task") is not None

    second = await open_table(BOB)
    assert any("已有毒桃宴" in text for text in base.texts(second))
    assert len(cog._witch_tables) == 1


async def test_menu_and_slash_commands():
    await reset()
    menu_inter = interaction(ALICE)
    await base.choose(menu_inter, "二桃设宴")
    token, table = next(iter(cog._witch_tables.items()))
    assert table["host_id"] == ALICE
    join_inter = interaction(BOB)
    await base.choose(join_inter, "二桃赴宴")
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]

    group = base.bot.get_command("二桃杀三士")
    assert isinstance(group, base.commands.HybridGroup)
    for name in ("设宴", "赴宴", "撤宴"):
        assert group.get_command(name) is not None

    await reset()
    ctx, inter = base.slash_ctx(ALICE)
    await group.get_command("设宴").callback(cog, ctx)
    assert len(cog._witch_tables) == 1
    assert any("毒桃宴已摆下" in text for text in base.texts(inter))
    ctx, inter = base.slash_ctx(ALICE)
    await group.get_command("撤宴").callback(cog, ctx)
    assert cog._witch_tables == {}
    assert any("毒桃宴已撤席" in text for text in base.texts(inter))

    await reset()
    ctx = base.prefix_ctx(ALICE)
    await group.get_command("设宴").callback(cog, ctx)
    assert cog._witch_tables == {}
    assert any("请使用斜杠命令" in (message.content or "") for message in ctx.sent)


async def test_duel_hub_witch_page():
    await reset()
    _, view = await base.open_hub(ALICE)
    _, games = await base.press_hub(view, "游戏", ALICE)
    assert [button.label for button in games.children] == [
        "猜拳",
        "断桥",
        "二桃",
        "返回",
    ]
    witch_inter, witch_page = await base.press_hub(games, "二桃", ALICE)
    assert witch_inter.outbox[-1]["embed"].title == "黑暗决斗 · 二桃杀三士"
    assert [button.label for button in witch_page.children] == [
        "设宴",
        "赴宴",
        "撤宴",
        "二桃榜",
        "返回",
    ]

    back_inter, back_page = await base.press_hub(witch_page, "返回", ALICE)
    assert back_inter.outbox[-1]["embed"].title == "黑暗决斗 · 选择游戏"
    assert back_page is not None
    _, witch_page = await base.press_hub(back_page, "二桃", ALICE)

    open_inter, _ = await base.press_hub(witch_page, "设宴", ALICE)
    assert any("毒桃宴已摆下" in text for text in base.texts(open_inter))
    token, table = next(iter(cog._witch_tables.items()))
    assert table["host_id"] == ALICE
    assert table["state"] == "waiting"

    cancel_inter, _ = await base.press_hub(witch_page, "撤宴", ALICE)
    assert any("毒桃宴已撤席" in text for text in base.texts(cancel_inter))
    assert cog._witch_tables == {}

    await base.press_hub(witch_page, "设宴", ALICE)
    _, bob_view = await base.open_hub(BOB)
    _, bob_games = await base.press_hub(bob_view, "游戏", BOB)
    _, bob_witch = await base.press_hub(bob_games, "二桃", BOB)
    join_inter, _ = await base.press_hub(bob_witch, "赴宴", BOB)
    token, table = next(iter(cog._witch_tables.items()))
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]
    assert poison_view(join_inter, BOB) is not None


async def test_join_sends_private_poison_pickers():
    await reset()
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]
    assert card.view is None
    assert "念念正在下毒" in (card.embed.description or "")
    alice_view = poison_view(host_inter, ALICE)
    bob_view = poison_view(join_inter, BOB)
    assert alice_view is not bob_view
    for inter, view in ((host_inter, alice_view), (join_inter, bob_view)):
        entry = next(
            entry for entry in reversed(inter.outbox) if entry.get("view") is view
        )
        assert entry["ephemeral"] is True
        assert "念念端上 9 颗桃子" in (entry.get("content") or "")
    assert table["poisons"] == {}
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 950


async def test_poison_confirmation_uses_witch_name():
    await reset()
    host_inter = await open_table(ALICE)
    await join_table(BOB)
    picker = poison_view(host_inter, ALICE)
    table = await current_table()
    picker_handle = table["picker_handles"][ALICE]
    picker_key = cog._ttl_handle_key(picker_handle)
    old_task = cog._ttl_ephemeral_tasks.get(picker_key)
    assert old_task is not None
    inter = interaction(ALICE)
    calls = []
    original = cog._ttl_ephemeral

    async def capture(interaction, handle=None, *, ttl=None):
        calls.append(ttl)
        await original(interaction, handle, ttl=ttl)

    cog._ttl_ephemeral = capture
    try:
        await base.press(picker, "3", inter)
    finally:
        cog._ttl_ephemeral = original
    edits = [
        entry for entry in inter.outbox if entry.get("via") == "edit_original"
    ]
    assert edits and edits[-1]["content"] == "念念给 3 号桃下了毒，别让对家看见。"
    assert edits[-1]["view"] is None
    assert rpsarena.WITCH_CONFIRM_TTL == 30
    assert calls == [30]
    await wait_until(old_task.cancelled, label="old picker cleanup cancelled")
    new_task = cog._ttl_ephemeral_tasks.get(picker_key)
    assert new_task is not None and new_task is not old_task
    assert not new_task.done()


async def test_picker_delivery_does_not_hold_the_guild_lock():
    await reset()
    host_inter = await open_table(ALICE)
    bob_inter = interaction(BOB)
    original_send = bob_inter.followup.send
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow_send(*args, **kwargs):
        entered.set()
        await gate.wait()
        return await original_send(*args, **kwargs)

    bob_inter.followup.send = slow_send
    join_task = asyncio.create_task(cog._witch_join(bob_inter))
    try:
        await wait_until(entered.is_set, label="bob picker send started")
        token, table = next(iter(cog._witch_tables.items()))
        alice_picker = poison_view(host_inter, ALICE)
        await base.press(alice_picker, "4", interaction(ALICE))
        assert table["poisons"] == {ALICE: 4}
        assert table["state"] == "choosing"

        carol = interaction(CAROL)
        await asyncio.wait_for(cog._witch_join(carol), timeout=1.0)
        assert any("已经开席" in text for text in base.texts(carol))
        gate.set()
        await asyncio.wait_for(join_task, timeout=2.0)
        assert table["poisons"] == {ALICE: 4}
        bob_picker = poison_view(bob_inter, BOB)
        with rule("first_player", lambda players: ALICE):
            await base.press(bob_picker, "7", interaction(BOB))
        assert table["state"] == "playing"
        assert table["poisons"] == {ALICE: 4, BOB: 7}
    finally:
        gate.set()
        if not join_task.done():
            join_task.cancel()


async def test_join_rejections_and_private_picker_binding():
    await reset()
    empty = await join_table(BOB)
    assert any("当前没有毒桃宴" in text for text in base.texts(empty))

    host_inter = await open_table(ALICE)
    self_join = await join_table(ALICE)
    assert any("不能赴自己的宴" in text for text in base.texts(self_join))

    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    late = await join_table(CAROL)
    assert any("已经开席" in text for text in base.texts(late))

    bob_view = poison_view(join_inter, BOB)
    wrong = interaction(ALICE)
    await base.press(bob_view, "4", wrong)
    assert any("这不是你的毒药消息" in text for text in base.texts(wrong))
    assert table["poisons"] == {}

    alice_view = poison_view(host_inter, ALICE)
    await base.press(alice_view, "4", interaction(ALICE))
    assert table["poisons"] == {ALICE: 4}
    again = interaction(ALICE)
    await base.press(alice_view, "5", again)
    assert any("已经下过毒" in text for text in base.texts(again))
    assert table["poisons"] == {ALICE: 4}


async def test_cancel_host_only_and_before_start():
    await reset()
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]

    non_host = interaction(BOB)
    await base.press(card.view, "撤宴", non_host)
    assert any("只有设宴的人能撤席" in text for text in base.texts(non_host))
    assert token in cog._witch_tables

    host = interaction(ALICE)
    await base.press(card.view, "撤宴", host)
    assert any("毒桃宴已撤席" in text for text in base.texts(host))
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    assert await base.balance(ALICE) == 1000
    assert "毒桃宴已撤席" in (card.embed.description or "")
    assert card.view is None
    assert card.id in cog._ttl_tasks

    await reset()
    host_inter = await open_table(ALICE)
    await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    started = interaction(ALICE)
    await cog._witch_cancel(started, token)
    assert any("已经开席" in text for text in base.texts(started))
    assert token in cog._witch_tables


async def test_invitation_expiry():
    await reset()
    rpsarena.WITCH_WAIT = 0.05
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]

    async def expired():
        return not cog._witch_tables and (await base.state())["witch_table"] == {}

    await wait_until(expired, label="invitation expiry")
    assert await base.balance(ALICE) == 1000
    assert "无人赴宴" in (card.embed.description or "")
    assert card.view is None
    assert card.id in cog._ttl_tasks


async def test_join_after_deadline_is_refused_and_cancels_table():
    await reset()
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    expire_task = table.pop("expire_task", None)
    if expire_task is not None:
        expire_task.cancel()
    table["expires_at"] = time.time() - 1
    table["expires_monotonic"] = time.monotonic() - 1
    card = cog._witch_messages[token]
    joined = await join_table(BOB)
    assert any("无人赴宴" in text for text in base.texts(joined))
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    assert await base.balance(ALICE) == 1000
    assert "无人赴宴" in (card.embed.description or "")


async def test_failed_poison_picker_disables_delivered_picker():
    await reset()
    host_inter = await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    bob_inter = interaction(BOB)

    async def broken(*args, **kwargs):
        raise RuntimeError("picker down")

    bob_inter.followup.send = broken
    await cog._witch_join(bob_inter)
    assert cog._witch_tables == {}
    alice_view = next(
        entry["view"]
        for entry in reversed(host_inter.outbox)
        if isinstance(entry.get("view"), rules.WitchPoisonView)
        and entry["view"].player_id == ALICE
    )
    handle = host_inter.followup.sent_handles[-1]
    assert all(child.disabled for child in alice_view.children)
    assert handle.view is alice_view
    assert "毒桃宴" in (handle.content or "")


async def test_card_edit_failure_cancels_instead_of_arming_timer():
    await reset()
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]

    async def fail_edit(*args, **kwargs):
        raise RuntimeError("edit down")

    card.edit = fail_edit
    with rule("first_player", lambda players: ALICE):
        await pick_poison(host_inter, ALICE, 2)
        last = interaction(BOB)
        await base.press(poison_view(join_inter, BOB), "7", last)
    assert any("本局取消" in text for text in base.texts(last))
    assert cog._witch_tables == {}
    assert table.get("turn_task") is None
    stored = (await base.state())["witch_table"]
    assert stored["token"] == token
    assert stored["state"] == "cancelled"

    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=8, poison2=9, first=ALICE
    )
    card.edit = fail_edit
    bitten = await eat(card, ALICE, 1)
    assert any("本局取消" in text for text in base.texts(bitten))
    assert cog._witch_tables == {}
    assert table.get("turn_task") is None
    assert (await base.state())["witch_table"]["state"] == "cancelled"


async def test_failed_poison_picker_cancels_table():
    await reset()
    host_inter = await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]

    async def broken(*args, **kwargs):
        raise RuntimeError("picker down")

    host_inter.followup.send = broken
    joined = await join_table(BOB)
    assert any("无法发送私密下毒消息" in text for text in base.texts(joined))
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert "毒桃宴取消" in (card.embed.description or "")
    assert card.view is None


async def test_invitation_button_joins_the_card_table_only():
    await reset()
    host_inter = await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    joined = interaction(BOB)
    await base.press(card.view, "赴宴", joined)
    assert poison_view(joined, BOB) is not None
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]

    await reset()
    await open_table(ALICE)
    old_token, _old_table = next(iter(cog._witch_tables.items()))
    old_card = cog._witch_messages[old_token]
    old_view = old_card.view
    host = interaction(ALICE)
    await base.press(old_view, "撤宴", host)
    await open_table(BOB)
    new_token, new_table = next(iter(cog._witch_tables.items()))
    assert new_token != old_token
    stale = interaction(CAROL)
    await base.press(old_view, "赴宴", stale)
    assert any("已经结束了" in text for text in base.texts(stale))
    assert new_table["state"] == "waiting"
    assert new_table["players"] == [BOB]


async def test_panel_moves_reject_witch_actions():
    await reset()
    stale_open = interaction(ALICE)
    await cog._witch_open(
        stale_open, command=True, panel_id=base.MESSAGE_ID - 1
    )
    assert any("面板已失效" in text for text in base.texts(stale_open))
    assert cog._witch_tables == {}

    await cog._witch_open(
        interaction(ALICE), command=True, panel_id=base.MESSAGE_ID
    )
    token, table = next(iter(cog._witch_tables.items()))
    stale_join = interaction(BOB)
    await cog._witch_join(stale_join, panel_id=base.MESSAGE_ID - 1)
    assert any("面板已失效" in text for text in base.texts(stale_join))
    assert table["state"] == "waiting"

    stale_cancel = interaction(ALICE)
    await cog._witch_cancel(stale_cancel, panel_id=base.MESSAGE_ID - 1)
    assert any("面板已失效" in text for text in base.texts(stale_cancel))
    assert token in cog._witch_tables


async def test_persist_failure_does_not_leave_transitions_stuck():
    await reset()

    async def fail(_guild, _table):
        return False

    original = cog._witch_persist
    cog._witch_persist = fail
    try:
        failed_open = interaction(ALICE)
        await cog._witch_open(failed_open, command=True)
        assert any("发布失败" in text for text in base.texts(failed_open))
        assert cog._witch_tables == {}
        assert (await base.state())["witch_table"] == {}
        cards = [
            message
            for message in channel.messages.values()
            if getattr(getattr(message, "embed", None), "title", "")
            == "二桃杀三士 · 毒桃宴"
        ]
        assert cards
        assert "发布失败" in (cards[-1].embed.description or "")
        assert cards[-1].view is None
    finally:
        cog._witch_persist = original

    await reset()
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    cog._witch_persist = fail
    try:
        joined = interaction(BOB)
        await cog._witch_join(joined)
        assert any("开启失败" in text for text in base.texts(joined))
        assert cog._witch_tables == {}
        assert (await base.state())["witch_table"] == {}
        assert "开启失败" in (card.embed.description or "")
        assert card.view is None
    finally:
        cog._witch_persist = original

    await reset()
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    card = current_card()
    cog._witch_persist = fail
    try:
        with rule("first_player", lambda players: ALICE):
            await pick_poison(host_inter, ALICE, 2)
            await pick_poison(join_inter, BOB, 7)
        table = await current_table()
        assert table["state"] == "playing"
        assert isinstance(card.view, rules.WitchCardView)
        assert table.get("turn_task") is not None
        bitten = await eat(card, ALICE, 1)
        assert not any("吃掉了 1 号桃" in text for text in base.texts(bitten))
        assert table["turn_id"] == BOB
        assert table.get("turn_task") is not None
    finally:
        cog._witch_persist = original


async def test_orphan_witch_record_is_retried_before_hosting():
    await reset()
    stored = {
        "token": "orphan-token",
        "host_id": ALICE,
        "players": [ALICE, BOB],
        "state": "finished",
        "channel_id": base.CHANNEL_ID,
        "message_id": base.MESSAGE_ID,
        "created_at": time.time(),
        "expires_at": time.time(),
    }
    await cog.config.guild(guild).witch_table.set(stored)
    original = cog._witch_clear_token
    calls = {"count": 0}

    async def flaky(guild_obj, token):
        calls["count"] += 1
        if calls["count"] == 1:
            return False
        return await original(guild_obj, token)

    cog._witch_clear_token = flaky
    try:
        first = interaction(ALICE)
        await cog._witch_open(first, command=True)
        assert any("清理不掉" in text for text in base.texts(first))
        assert cog._witch_tables == {}
        assert (await base.state())["witch_table"]["token"] == "orphan-token"

        second = interaction(ALICE)
        await cog._witch_open(second, command=True)
        assert any("毒桃宴已摆下" in text for text in base.texts(second))
        assert len(cog._witch_tables) == 1
        new_token = next(iter(cog._witch_tables))
        assert new_token != "orphan-token"
        assert (await base.state())["witch_table"]["token"] == new_token
    finally:
        cog._witch_clear_token = original


async def test_close_clears_orphan_witch_record_and_retries_failure():
    await reset()
    stored = {
        "token": "orphan-token",
        "host_id": ALICE,
        "players": [ALICE, BOB],
        "state": "cancelled",
        "channel_id": base.CHANNEL_ID,
        "message_id": base.MESSAGE_ID,
        "created_at": time.time(),
        "expires_at": time.time(),
    }
    await cog.config.guild(guild).witch_table.set(stored)
    original = cog._witch_clear_token

    async def fail(_guild, _token):
        return False

    cog._witch_clear_token = fail
    try:
        refused = base.FakeCtx(guild, channel, members[ALICE])
        try:
            await cog._close(refused)
        except base.commands.UserFeedbackCheckFailure as error:
            assert "天梯未关闭" in str(error)
            assert "毒桃宴记录暂时无法清理" in str(error)
        else:
            raise AssertionError("close should refuse while witch cleanup fails")
        assert (await base.state())["witch_table"]["token"] == "orphan-token"
        assert panel.deleted is False
    finally:
        cog._witch_clear_token = original

    await cog._close(base.FakeCtx(guild, channel, members[ALICE]))
    assert (await base.state())["witch_table"] == {}
    assert panel.deleted is True


async def test_unloaded_cog_refuses_new_work_and_timers():
    await reset()
    cog._unloaded = True
    blocked = interaction(ALICE)
    await cog._witch_open(blocked, command=True)
    assert any("正在重启" in text for text in base.texts(blocked))
    assert cog._witch_tables == {}
    cog._unloaded = False

    await reset()
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    expire_task = table.pop("expire_task", None)
    if expire_task is not None:
        expire_task.cancel()
    table["expires_monotonic"] = time.monotonic() - 1
    cog._unloaded = True
    try:
        await cog._witch_expire(guild, token)
        assert token in cog._witch_tables
        assert (await base.state())["witch_table"]["token"] == token
    finally:
        cog._unloaded = False

    await reset()
    rpsarena.WITCH_POISON_TIMEOUT = 0.0
    rpsarena.WITCH_TURN_TIMEOUT = 0.0
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    cog._unloaded = True
    try:
        await cog._witch_poison_timeout(guild, token, ALICE)
        assert table["poisons"] == {}
        assert table["state"] == "choosing"
    finally:
        cog._unloaded = False


# ---------------------------------------------------------------------------
# Poison choices, turns and results
# ---------------------------------------------------------------------------


async def test_distinct_poisons_and_own_poison_loss():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    assert not any(name == "毒药位置" for name in field_names(card.embed))
    assert "下的毒" not in (card.embed.description or "")
    assert field(card.embed, "轮到") == f"<@{ALICE}>"
    stored = (await base.state())["witch_table"]
    assert stored["state"] == "playing"
    assert "poisons" not in stored and "eaten" not in stored

    wrong = await eat(card, BOB, 5)
    assert any("还没轮到你" in text for text in base.texts(wrong))
    assert table["eaten"] == []

    loser = await eat(card, ALICE, 2)
    assert any("自罚一杯" in text for text in base.texts(loser))
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    assert isinstance(card.view, rules.WitchAgainView)
    assert "胜者 <@" in (card.embed.description or "")
    assert f"胜者 <@{BOB}>" in (card.embed.description or "")
    assert f"中毒者 <@{ALICE}>" in (card.embed.description or "")
    reveal = field(card.embed, "毒药位置")
    assert f"2 号 · <@{ALICE}> 下的毒" in reveal
    assert f"7 号 · <@{BOB}> 下的毒" in reveal
    assert card.id in cog._ttl_tasks
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 1040
    assert (await base.state())["pool"] == 10
    description = card.embed.description or ""
    assert "胜者获得 90 credits" in description
    assert "10 credits 进入奖池" in description
    assert field(card.embed, "押注").startswith("每人 50 credits")
    assert await base.member_conf(ALICE).rating() == 0
    assert await base.member_conf(ALICE).losses() == 1
    assert await base.member_conf(BOB).rating() == 16
    assert await base.member_conf(BOB).wins() == 1
    assert await base.member_conf(BOB).games() == 1


async def test_collision_and_forced_last_peach():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=9, poison2=9, first=ALICE
    )
    for player_id, number in (
        (ALICE, 1),
        (BOB, 2),
    ):
        await eat(card, player_id, number)
    repeated = await eat(card, ALICE, 1)
    assert any("已经吃掉了" in text for text in base.texts(repeated))
    assert table["eaten"] == [1, 2]

    for player_id, number in (
        (ALICE, 3),
        (BOB, 4),
        (ALICE, 5),
        (BOB, 6),
        (ALICE, 7),
        (BOB, 8),
    ):
        await eat(card, player_id, number)
    assert table["eaten"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert field(card.embed, "轮到") == f"<@{ALICE}>"

    loser = await eat(card, ALICE, 9)
    assert any("自罚一杯" in text for text in base.texts(loser))
    assert cog._witch_tables == {}
    assert f"胜者 <@{BOB}>" in (card.embed.description or "")
    assert f"中毒者 <@{ALICE}>" in (card.embed.description or "")
    assert field(card.embed, "毒药位置") == "9 号 · 两人都下了毒"


async def test_poison_timeout_random():
    await reset()
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    bob_handle = table["picker_handles"][BOB]
    bob_key = cog._ttl_handle_key(bob_handle)
    old_task = cog._ttl_ephemeral_tasks.get(bob_key)
    assert old_task is not None
    bob_task = table["poison_tasks"].pop(BOB, None)
    if bob_task is not None:
        bob_task.cancel()

    await pick_poison(host_inter, ALICE, 4)
    calls = []
    original = cog._ttl_ephemeral

    async def capture(interaction, handle=None, *, ttl=None):
        calls.append(ttl)
        await original(interaction, handle, ttl=ttl)

    cog._ttl_ephemeral = capture
    try:
        with rule("auto_choice", lambda options: 6):
            await cog._witch_poison_timeout(guild, token, BOB, time.monotonic() - 1)
    finally:
        cog._ttl_ephemeral = original
    playing = cog._witch_tables[token]
    assert playing["poisons"] == {ALICE: 4, BOB: 6}
    assert "时间到，念念替你选了 6 号。" in (bob_handle.content or "")
    assert calls == [30]
    await wait_until(old_task.cancelled, label="old timeout cleanup cancelled")
    new_task = cog._ttl_ephemeral_tasks.get(bob_key)
    assert new_task is not None and new_task is not old_task
    assert not new_task.done()
    assert isinstance(card.view, rules.WitchCardView)


async def test_poison_deadline_is_per_picker():
    await reset()
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    task = table["poison_tasks"].pop(ALICE, None)
    if task is not None:
        task.cancel()
    table["poison_deadlines"][ALICE] = time.monotonic() - 1
    late = interaction(ALICE)
    await base.press(poison_view(host_inter, ALICE), "4", late)
    assert any("下毒时间已到" in text for text in base.texts(late))
    assert table["poisons"] == {}

    valid = interaction(ALICE)
    table["poison_deadlines"][ALICE] = time.monotonic() + 30
    await base.press(poison_view(host_inter, ALICE), "4", valid)
    assert table["poisons"] == {ALICE: 4}


async def test_stale_turn_card_is_rejected():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=8, poison2=9, first=ALICE
    )
    old_view = card.view
    await eat(card, ALICE, 1)
    assert table["turn_seq"] == 2
    assert table["turn_id"] == BOB
    stale = interaction(BOB)
    await base.press(old_view, "2", stale)
    assert any("过期" in text for text in base.texts(stale))
    assert table["eaten"] == [1]
    assert table["turn_id"] == BOB
    await eat(card, BOB, 2)
    assert table["eaten"] == [1, 2]


async def test_late_manual_bite_is_left_to_timeout():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=8, poison2=9, first=ALICE
    )
    task = table.pop("turn_task", None)
    if task is not None:
        task.cancel()
    table["turn_deadline"] = time.monotonic() - 1
    late = await eat(card, ALICE, 1)
    assert any("时间已到" in text for text in base.texts(late))
    assert table["eaten"] == []
    with rule("auto_choice", lambda options: options[0]):
        await cog._witch_turn_timeout(
            guild, table["token"], 1, time.monotonic() - 1
        )
    assert table["eaten"] == [1]
    assert table["turn_id"] == BOB


async def test_turn_timeout_eats_until_poison():
    await reset()
    rpsarena.WITCH_TURN_TIMEOUT = 0.05
    with rule("first_player", lambda players: ALICE), rule(
        "auto_choice", lambda options: options[0]
    ):
        host_inter = await open_table(ALICE)
        join_inter = await join_table(BOB)
        await pick_poison(host_inter, ALICE, 8)
        await pick_poison(join_inter, BOB, 9)
        token, _table = next(iter(cog._witch_tables.items()))
        card = cog._witch_messages[token]
        await wait_until(
            lambda: token not in cog._witch_tables
            and isinstance(card.view, rules.WitchAgainView),
            timeout=5.0,
            label="turn timeouts finish the game",
        )
        await wait_until(
            lambda: any("自罚一杯" in text for text in base.texts(join_inter)),
            timeout=5.0,
            label="timeout loss notice",
        )
    assert "时间到，8 号桃被塞进了 <@" in (card.embed.description or "")
    assert f"胜者 <@{ALICE}>" in (card.embed.description or "")
    assert f"中毒者 <@{BOB}>" in (card.embed.description or "")
    assert any("自罚一杯" in text for text in base.texts(join_inter))
    reveal = field(card.embed, "毒药位置")
    assert f"8 号 · <@{ALICE}> 下的毒" in reveal
    assert f"9 号 · <@{BOB}> 下的毒" in reveal


async def test_again_button_opens_new_invitation():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    await eat(card, ALICE, 1)
    result_view = card.view
    assert isinstance(result_view, rules.WitchAgainView)
    assert cog._witch_tables == {}

    stranger = interaction(CAROL)
    await base.press(result_view, "再来一局", stranger)
    assert any("不是你参加" in text for text in base.texts(stranger))
    assert cog._witch_tables == {}

    again = interaction(BOB)
    await base.press(result_view, "再来一局", again)
    assert any("毒桃宴已摆下" in text for text in base.texts(again))
    new_token, new_table = next(iter(cog._witch_tables.items()))
    assert new_table["host_id"] == BOB
    assert new_table["state"] == "waiting"
    assert new_table["players"] == [BOB]
    assert isinstance(cog._witch_messages[new_token].view, rules.WitchInviteView)


async def test_again_button_stays_available_after_refusal():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    await eat(card, ALICE, 1)
    result_view = card.view
    assert isinstance(result_view, rules.WitchAgainView)
    await open_table(CAROL)
    refused = interaction(BOB)
    await base.press(result_view, "再来一局", refused)
    assert any("已有毒桃宴" in text for text in base.texts(refused))
    assert not result_view.is_finished()
    button = next(
        child
        for child in result_view.children
        if getattr(child, "label", None) == "再来一局"
    )
    assert button.disabled is False

    await cog._witch_cancel(interaction(CAROL))
    assert cog._witch_tables == {}
    again = interaction(BOB)
    await base.press(result_view, "再来一局", again)
    assert any("毒桃宴已摆下" in text for text in base.texts(again))
    assert len(cog._witch_tables) == 1
    assert next(iter(cog._witch_tables.values()))["host_id"] == BOB


# ---------------------------------------------------------------------------
# Exclusion, recovery and closing
# ---------------------------------------------------------------------------


async def test_busy_checks_with_other_games():
    await reset()
    await open_table(ALICE)
    challenge = interaction(ALICE)
    await cog._on_challenge(challenge, command=True)
    assert any("毒桃宴上" in text for text in base.texts(challenge))
    assert not any(entry["via"] == "response_modal" for entry in challenge.outbox)

    accept = interaction(ALICE)
    await cog._on_accept(accept, command=True)
    assert any("毒桃宴上" in text for text in base.texts(accept))
    assert not any(
        isinstance(entry.get("view"), rpsarena.AcceptView) for entry in accept.outbox
    )

    bridge = interaction(ALICE)
    await cog._bridge_open(bridge, 2, command=True)
    assert any("毒桃宴上" in text for text in base.texts(bridge))
    assert len(cog._witch_tables) == 1

    await reset()
    await cog.config.guild(guild).pending.set(
        {
            "pending": {
                "challenger_id": BOB,
                "stake": 10,
                "wait": 60,
                "at": time.time(),
            }
        }
    )
    blocked = await open_table(BOB)
    assert any("已有对局正在进行" in text for text in base.texts(blocked))
    assert cog._witch_tables == {}

    await reset()
    await cog._bridge_open(interaction(BOB), 2, command=True)
    blocked = await open_table(BOB)
    assert any("已有对局正在进行" in text for text in base.texts(blocked))
    assert cog._witch_tables == {}

    await reset()
    cog._revenges[(guild.id, BOB)] = {
        "status": "offered",
        "loser_id": BOB,
        "winner_id": CAROL,
    }
    blocked = await open_table(BOB)
    assert any("复仇申请" in text for text in base.texts(blocked))
    assert cog._witch_tables == {}


async def test_finished_result_survives_restart_cleanup_retry():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original = cog._witch_clear_token

    async def fail(_guild, _token):
        return False

    cog._witch_clear_token = fail
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._witch_clear_token = original
    stored = (await base.state())["witch_table"]
    assert stored["state"] == "finished"
    assert "poisons" not in stored
    assert stored["eaten"] == [1]
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 1040
    assert (await base.state())["pool"] == 10
    description = card.embed.description or ""
    cog.cog_unload()
    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        assert (await base.state())["witch_table"] == {}
        assert (card.embed.description or "") == description
        assert "取消" not in (card.embed.description or "")
        assert card.id in fresh._ttl_tasks
        assert await base.balance(ALICE) == 950
        assert await base.balance(BOB) == 1040
        assert (await base.state())["pool"] == 10
    finally:
        base.unpatch_guild_lookup()
        fresh.cog_unload()


async def test_failed_result_publication_is_retried_before_new_hosting():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original_edit = card.edit

    async def fail_edit(*args, **kwargs):
        raise RuntimeError("edit down")

    card.edit = fail_edit
    await eat(card, ALICE, 1)
    assert table["token"] in cog._witch_pending_results
    assert (await base.state())["witch_table"]["state"] == "finished"
    assert "毒桃宴散场" not in (card.embed.description or "")
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 1040
    assert (await base.state())["pool"] == 10
    card.edit = original_edit

    opener = await open_table(CAROL)
    assert any("毒桃宴已摆下" in text for text in base.texts(opener))
    assert "毒桃宴散场" in (card.embed.description or "")
    assert len(cog._witch_tables) == 1
    new_token, new_table = next(iter(cog._witch_tables.items()))
    assert new_table["host_id"] == CAROL
    assert new_token != table["token"]
    assert await base.balance(CAROL) == 950
    assert await base.balance(BOB) == 1040


async def test_queued_result_retries_without_a_new_host():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original_edit = card.edit
    calls = {"count": 0}

    async def flaky_edit(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] <= 3:
            raise RuntimeError("edit down")
        return await original_edit(*args, **kwargs)

    card.edit = flaky_edit
    await eat(card, ALICE, 1)
    assert table["token"] in cog._witch_pending_results
    await wait_until(
        lambda: "毒桃宴散场" in (card.embed.description or "")
        and table["token"] not in cog._witch_pending_results,
        timeout=4.0,
        label="background result retry",
    )


async def test_deleted_pending_result_is_reposted_and_unblocks_hosting():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original_edit = card.edit

    async def fail_edit(*args, **kwargs):
        raise RuntimeError("edit down")

    card.edit = fail_edit
    await eat(card, ALICE, 1)
    card.edit = original_edit
    channel.messages.pop(card.id, None)

    opener = await open_table(CAROL)
    assert any("毒桃宴已摆下" in text for text in base.texts(opener))
    results = [
        message
        for message in channel.messages.values()
        if getattr(getattr(message, "embed", None), "title", "")
        == "二桃杀三士 · 毒桃宴"
        and "毒桃宴散场" in (message.embed.description or "")
    ]
    assert results
    assert len(cog._witch_tables) == 1
    assert next(iter(cog._witch_tables.values()))["host_id"] == CAROL


async def test_unload_keeps_published_rematch_button_working():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    await eat(card, ALICE, 1)
    result_view = card.view
    assert isinstance(result_view, rules.WitchAgainView)
    description = card.embed.description
    result_view.stop()  # the per-message view timed out or was unloaded

    fallback = cog._witch_again
    assert fallback.players == frozenset()
    assert fallback.is_persistent()
    panel_button = next(
        item
        for item in result_view.children
        if getattr(item, "label", None) == "再来一局"
    )
    fallback_button = next(
        item
        for item in fallback.children
        if getattr(item, "label", None) == "再来一局"
    )
    assert (
        panel_button.custom_id
        == fallback_button.custom_id
        == "rpsarena_witch_again"
    )

    outsider = interaction(CAROL)
    outsider.message = card
    await base.press(fallback, "再来一局", outsider)
    assert any("不是你参加" in text for text in base.texts(outsider))
    assert cog._witch_tables == {}

    rematch = interaction(BOB)
    rematch.message = card
    await base.press(fallback, "再来一局", rematch)
    assert any("毒桃宴已摆下" in text for text in base.texts(rematch))
    assert len(cog._witch_tables) == 1
    new_token, new_table = next(iter(cog._witch_tables.items()))
    assert new_table["host_id"] == BOB
    assert new_table["state"] == "waiting"
    assert card.embed.description == description
    assert not fallback.is_finished()
    await cog._witch_cancel(interaction(BOB), new_token)
    assert cog._witch_tables == {}


async def test_recovery_schedules_orphan_retry_after_card_fetch_failure():
    await reset()
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    cog.cog_unload()
    original = channel.fetch_message
    calls = {"count": 0}

    async def flaky(message_id):
        if message_id == card.id and calls["count"] == 0:
            calls["count"] += 1
            raise RuntimeError("discord down")
        return await original(message_id)

    channel.fetch_message = flaky
    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        assert (await base.state())["witch_table"]["token"] == token

        async def cleared():
            return (await base.state())["witch_table"] == {}

        await wait_until(cleared, timeout=4.0, label="orphan rescue retry")
        assert "毒桃宴因重启取消" in (card.embed.description or "")
        assert card.view is None
    finally:
        channel.fetch_message = original
        base.unpatch_guild_lookup()
        fresh.cog_unload()


async def test_cancelled_join_aborts_table_and_retires_pickers():
    await reset()
    host_inter = await open_table(ALICE)
    bob_inter = interaction(BOB)
    original_send = bob_inter.followup.send
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow_send(*args, **kwargs):
        entered.set()
        await gate.wait()
        return await original_send(*args, **kwargs)

    bob_inter.followup.send = slow_send
    join_task = asyncio.create_task(cog._witch_join(bob_inter))
    try:
        await wait_until(entered.is_set, label="bob picker send started")
        token, _table = next(iter(cog._witch_tables.items()))
        card = cog._witch_messages[token]
        join_task.cancel()
        try:
            await asyncio.wait_for(join_task, timeout=1.0)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("join task should be cancelled")
        assert cog._witch_tables == {}
        assert (await base.state())["witch_table"] == {}
        assert "毒桃宴已取消" in (card.embed.description or "")
        assert card.view is None
        alice_view = next(
            entry["view"]
            for entry in reversed(host_inter.outbox)
            if isinstance(entry.get("view"), rules.WitchPoisonView)
        )
        assert all(child.disabled for child in alice_view.children)
    finally:
        gate.set()
        if not join_task.done():
            join_task.cancel()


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
    assert "押注已退回" in (card.embed.description or "") or "取消" in (
        card.embed.description or ""
    )
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert (await base.state())["pool"] == 0


async def test_recovery_keeps_record_when_card_fetch_fails():
    await reset()
    await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    cog.cog_unload()
    original = channel.fetch_message

    async def broken(message_id):
        if message_id == card.id:
            raise RuntimeError("discord down")
        return await original(message_id)

    channel.fetch_message = broken
    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        stored = (await base.state())["witch_table"]
        assert stored["token"] == token
        assert "毒桃宴" in (card.embed.description or "")
        assert await base.balance(ALICE) == 1000
    finally:
        channel.fetch_message = original
        base.unpatch_guild_lookup()
        fresh.cog_unload()

    second = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await second.cog_load()
        assert (await base.state())["witch_table"] == {}
        assert "毒桃宴因重启取消" in (card.embed.description or "")
    finally:
        base.unpatch_guild_lookup()
        second.cog_unload()


async def test_reload_recovery_cancels_witch_and_clears_config():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=3, poison2=7, first=ALICE
    )
    token = table["token"]
    assert await base.balance(ALICE) == 950
    assert await base.balance(BOB) == 950
    cog.cog_unload()
    assert cog._witch_tables == {}
    assert cog._witch_views == {}
    assert cog._witch_interactions == {}

    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        assert (await base.state())["witch_table"] == {}
        assert "毒桃宴因重启取消" in (card.embed.description or "")
        assert card.view is None
        assert card.id in fresh._ttl_tasks
    finally:
        base.unpatch_guild_lookup()
        fresh.cog_unload()
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000


async def test_close_cancels_witch_table():
    await reset()
    host_inter = await open_table(ALICE)
    await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    await cog._close(ctx)
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert "天梯已关闭，毒桃宴散去" in (card.embed.description or "")
    assert card.view is None
    assert panel.deleted is True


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
    assert f"天梯积分：<@{BOB}> +16 分，<@{ALICE}> 0 分。" in description
    assert field(card.embed, "押注").startswith("每人 50 credits")
    assert await cog.config.member_from_ids(guild.id, BOB).rating() == 16
    assert await cog.config.member_from_ids(guild.id, BOB).wins() == 1
    assert await cog.config.member_from_ids(guild.id, BOB).games() == 1
    assert await cog.config.member_from_ids(guild.id, ALICE).rating() == 0
    assert await cog.config.member_from_ids(guild.id, ALICE).losses() == 1
    assert await cog.config.member_from_ids(guild.id, ALICE).games() == 1


async def test_witch_ladder_rating_and_stats():
    await reset()
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    today = rpsarena._beijing_day(time.time())
    await alice_cfg.rating.set(100)
    await alice_cfg.wins.set(2)
    await alice_cfg.losses.set(1)
    await alice_cfg.games.set(3)
    await alice_cfg.stat_day.set(today)
    await bob_cfg.rating.set(0)
    await bob_cfg.wins.set(1)
    await bob_cfg.losses.set(2)
    await bob_cfg.games.set(3)
    await bob_cfg.stat_day.set(today)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    await eat(card, ALICE, 2)
    assert await bob_cfg.rating() == 20
    assert await bob_cfg.wins() == 2
    assert await bob_cfg.losses() == 2
    assert await bob_cfg.games() == 4
    assert await bob_cfg.season() == 0
    assert await bob_cfg.stat_day() == today
    assert await alice_cfg.rating() == 80
    assert await alice_cfg.wins() == 2
    assert await alice_cfg.losses() == 2
    assert await alice_cfg.games() == 4
    assert await alice_cfg.stat_day() == today
    description = card.embed.description or ""
    assert f"天梯积分：<@{BOB}> +20 分，<@{ALICE}> -20 分。" in description
    record = await cog._record_text(guild, members[BOB])
    assert "20 分" in record and "4 局 2 胜 2 负" in record
    board = await cog._leaderboard_text(guild, BOB)
    assert f"<@{BOB}> — 20 分 青铜（4 局 2 胜 2 负）" in board
    assert f"<@{ALICE}> — 80 分 白银（4 局 2 胜 2 负）" in board


async def test_witch_ladder_day_cut_resets_counters_only():
    await reset()
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    today = rpsarena._beijing_day(time.time())
    yesterday = today - 1
    await alice_cfg.rating.set(100)
    await alice_cfg.wins.set(2)
    await alice_cfg.losses.set(1)
    await alice_cfg.games.set(3)
    await alice_cfg.stat_day.set(yesterday)
    await bob_cfg.rating.set(0)
    await bob_cfg.wins.set(1)
    await bob_cfg.losses.set(2)
    await bob_cfg.games.set(3)
    await bob_cfg.stat_day.set(yesterday)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    await eat(card, ALICE, 2)
    # The rating survives a day rollover inside one season; the counters start over.
    assert await bob_cfg.rating() == 20
    assert await bob_cfg.wins() == 1
    assert await bob_cfg.losses() == 0
    assert await bob_cfg.games() == 1
    assert await bob_cfg.stat_day() == today
    assert await alice_cfg.rating() == 80
    assert await alice_cfg.wins() == 0
    assert await alice_cfg.losses() == 1
    assert await alice_cfg.games() == 1
    assert await alice_cfg.stat_day() == today
    record = await cog._record_text(guild, members[BOB])
    assert "20 分" in record and "1 局 1 胜 0 负" in record
    board = await cog._leaderboard_text(guild, BOB)
    assert f"<@{BOB}> — 20 分 青铜（1 局 1 胜 0 负）" in board
    assert f"<@{ALICE}> — 80 分 白银（1 局 0 胜 1 负）" in board


async def test_witch_ladder_cross_midnight_uses_new_season_and_snapshots():
    await reset(pool=100, season=2)
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    today = rpsarena._beijing_day(time.time())
    for cfg, rating, games, wins, losses in (
        (alice_cfg, 120, 5, 3, 2),
        (bob_cfg, 100, 5, 2, 3),
    ):
        await cfg.rating.set(rating)
        await cfg.games.set(games)
        await cfg.wins.set(wins)
        await cfg.losses.set(losses)
        await cfg.season.set(2)
        await cfg.stat_day.set(today)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    await cog.config.guild(guild).season_end.set(int(time.time()) - 30)
    await eat(card, ALICE, 2)
    # The result landed after the boundary: it belongs to season 3 at 0 rating,
    # while season 2 keeps the pre-boundary records for its closing ranking.
    assert await bob_cfg.rating() == 16
    assert await bob_cfg.wins() == 1
    assert await bob_cfg.games() == 1
    assert await bob_cfg.season() == 3
    assert await bob_cfg.stat_day() == today
    assert await alice_cfg.rating() == 0
    assert await alice_cfg.losses() == 1
    assert await alice_cfg.games() == 1
    assert await alice_cfg.season() == 3
    final = (await base.state()).get("season_final") or {}
    assert final[str(ALICE)] == {
        "rating": 120,
        "games": 5,
        "wins": 3,
        "losses": 2,
        "season": 2,
    }
    assert final[str(BOB)] == {
        "rating": 100,
        "games": 5,
        "wins": 2,
        "losses": 3,
        "season": 2,
    }
    # The closing season ranks on the snapshots: Alice 120 beats Bob 100,
    # even though Bob won the new-season game.
    assert await cog._settle_season(guild) is True
    data = await base.state()
    assert data["season"] == 3
    assert data["season_final"] == {}
    assert await base.balance(ALICE) == 950 + 27
    assert await base.balance(BOB) == 1040 + 19


async def test_witch_ladder_resets_old_season_stats():
    await reset(season=1)
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    await alice_cfg.rating.set(1400)
    await alice_cfg.wins.set(5)
    await alice_cfg.losses.set(2)
    await alice_cfg.games.set(7)
    await bob_cfg.rating.set(900)
    await bob_cfg.wins.set(4)
    await bob_cfg.losses.set(4)
    await bob_cfg.games.set(8)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    await eat(card, ALICE, 2)
    assert await bob_cfg.rating() == 16
    assert await bob_cfg.wins() == 1
    assert await bob_cfg.losses() == 0
    assert await bob_cfg.games() == 1
    assert await bob_cfg.season() == 1
    assert await alice_cfg.rating() == 0
    assert await alice_cfg.wins() == 0
    assert await alice_cfg.losses() == 1
    assert await alice_cfg.games() == 1
    assert await alice_cfg.season() == 1
    description = card.embed.description or ""
    assert f"天梯积分：<@{BOB}> +16 分，<@{ALICE}> 0 分。" in description


async def test_witch_season_end_refuses_open_and_join():
    await reset(season_end=int(time.time()) - 1)
    host_inter = interaction(ALICE)
    await cog._witch_open(host_inter, command=True)
    assert any("赛季结算中" in text for text in base.texts(host_inter))
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    assert await base.balance(ALICE) == 1000

    await reset()
    await open_table(ALICE)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    join_inter = interaction(BOB)
    await cog._witch_join(join_inter)
    assert any("赛季结算中" in text for text in base.texts(join_inter))
    assert await base.balance(BOB) == 1000
    assert (await base.state())["witch_table"].get("state") == "waiting"


async def test_witch_blocks_season_settlement_until_finished():
    await reset(pool=100)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    assert await cog._settle_season(guild, force=True) is False
    base.patch_guild_lookup()
    try:
        await cog._season_tick()
        data = await base.state()
        assert data["season"] == 0
        assert data["pool"] == 100
        assert data["witch_table"]["state"] == "playing"
        assert await base.balance(ALICE) == 950
        assert await base.balance(BOB) == 950
        await eat(card, ALICE, 2)
        assert (await base.state())["witch_table"] == {}
        await cog._season_tick()
        data = await base.state()
        assert data["season"] == 1
        assert data["payouts"] == []
        assert data["witch_table"] == {}
    finally:
        base.unpatch_guild_lookup()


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
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    assert await bob_cfg.rating() == 16
    assert await bob_cfg.games() == 1
    await base.confirm_transfer(BOB, False)
    async with cog._lock(guild):
        assert await cog._witch_retry_pending_results_locked(guild)
    assert await base.balance(BOB) == 1040
    assert await base.balance(ALICE) == 950
    assert (await base.state())["pool"] == 10
    assert (await base.state())["witch_table"] == {}
    assert await bob_cfg.rating() == 16
    assert await bob_cfg.games() == 1
    assert await bob_cfg.wins() == 1
    assert await alice_cfg.rating() == 0
    assert await alice_cfg.games() == 1
    assert await alice_cfg.losses() == 1


async def test_witch_ladder_retry_skips_applied_and_blocks_other_games():
    await reset()
    _, _, table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
    token = table["token"]
    original_edit = cog._edit_witch_card

    async def fail_card(*_args, **_kwargs):
        return None

    cog._edit_witch_card = fail_card
    try:
        await eat(card, ALICE, 2)
    finally:
        cog._edit_witch_card = original_edit
    for task in list(cog._witch_retry_tasks):
        task.cancel()
    cog._witch_retry_tasks.clear()
    stored = (await base.state())["witch_table"]
    assert stored["state"] == "finished"
    assert stored["verdict"].get("ladder_applied") is True
    assert token in cog._witch_pending_results
    assert await base.balance(BOB) == 1040
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    assert await bob_cfg.rating() == 16
    assert await bob_cfg.games() == 1

    # Simulate a later RPS result that a publication retry must not overwrite.
    await bob_cfg.rating.set(777)
    await bob_cfg.games.set(9)
    await bob_cfg.wins.set(8)
    await bob_cfg.losses.set(1)
    await alice_cfg.rating.set(123)
    await alice_cfg.games.set(6)
    await alice_cfg.wins.set(1)
    await alice_cfg.losses.set(5)

    blocked = interaction(ALICE)
    await cog._on_challenge(blocked, command=True)
    assert any("已有对局正在进行" in text for text in base.texts(blocked))
    assert not any(entry["via"] == "response_modal" for entry in blocked.outbox)

    async with cog._lock(guild):
        assert await cog._witch_retry_pending_results_locked(guild)
    assert await bob_cfg.rating() == 777
    assert await bob_cfg.games() == 9
    assert await bob_cfg.wins() == 8
    assert await bob_cfg.losses() == 1
    assert await alice_cfg.rating() == 123
    assert await alice_cfg.games() == 6
    assert await alice_cfg.wins() == 1
    assert await alice_cfg.losses() == 5
    assert (await base.state())["witch_table"] == {}
    assert cog._witch_pending_results == {}


async def test_witch_season_tick_recovers_finished_record():
    await reset(pool=100)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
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
    for task in list(cog._witch_retry_tasks):
        task.cancel()
    cog._witch_retry_tasks.clear()
    assert (await base.state())["witch_table"]["state"] == "finished"
    assert await base.balance(BOB) == 950
    await base.confirm_transfer(BOB, False)
    base.patch_guild_lookup()
    try:
        await cog._season_tick()
        data = await base.state()
        assert data["witch_table"] == {}
        assert data["season"] == 0
        assert data["pool"] == 110
        assert cog._witch_pending_results == {}
        assert await base.balance(BOB) == 1040
        assert await cog.config.member_from_ids(guild.id, BOB).rating() == 16
        await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
        await cog._season_tick()
        data = await base.state()
        assert data["season"] == 1
        assert data["pool"] == 64
        assert await base.balance(BOB) == 1067
        assert await base.balance(ALICE) == 969
    finally:
        base.unpatch_guild_lookup()


async def test_witch_settle_season_recovers_finished_record():
    await reset(pool=100)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=7, first=ALICE
    )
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
    for task in list(cog._witch_retry_tasks):
        task.cancel()
    cog._witch_retry_tasks.clear()
    await base.confirm_transfer(BOB, False)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    assert await cog._settle_season(guild, force=True) is True
    data = await base.state()
    assert data["witch_table"] == {}
    assert data["season"] == 1
    assert data["pool"] == 64
    assert await base.balance(BOB) == 1067
    assert await base.balance(ALICE) == 969
    assert cog._witch_pending_results == {}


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


async def test_witch_streak_bonus_limited_by_winner_cap():
    try:
        await reset(balances={ALICE: 1000, BOB: 940})
        await base.bank.set_max_balance(1000, guild)
        alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
        await alice_cfg.witch_win_streak.set(3)
        _, _, _table, card = await start_game(
            ALICE, BOB, poison1=1, poison2=2, first=ALICE
        )
        await eat(card, ALICE, 1)
        assert await base.balance(ALICE) == 930
        assert await base.balance(BOB) == 1000
        assert (await base.state())["pool"] == 10
        description = card.embed.description or ""
        assert "赢家余额上限，彩头只付了 20/30 credits。" in description
        assert "余额不足" not in description

        await reset(balances={ALICE: 1000, BOB: 940})
        await base.bank.set_max_balance(980, guild)
        alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
        await alice_cfg.witch_win_streak.set(3)
        _, _, _table, card = await start_game(
            ALICE, BOB, poison1=1, poison2=2, first=ALICE
        )
        await eat(card, ALICE, 1)
        assert await base.balance(ALICE) == 950
        assert await base.balance(BOB) == 980
        assert (await base.state())["pool"] == 10
        description = card.embed.description or ""
        assert "赢家余额上限，彩头只付了 0/30 credits。" in description
        assert "余额不足" not in description
    finally:
        await base.bank.set_max_balance(base.default_max_balance, guild)


async def test_witch_cancelled_game_leaves_streaks_unchanged():
    await reset()
    seeds = {
        ALICE: (2, 1, 2, 0, 2),
        BOB: (1, 2, 0, 2, 1),
    }
    for player_id, values in seeds.items():
        cfg_ = cog.config.member_from_ids(guild.id, player_id)
        wins, losses, win_streak, loss_streak, best = values
        await cfg_.witch_wins.set(wins)
        await cfg_.witch_losses.set(losses)
        await cfg_.witch_win_streak.set(win_streak)
        await cfg_.witch_loss_streak.set(loss_streak)
        await cfg_.witch_best_win_streak.set(best)
    await open_table(ALICE)
    await join_table(BOB)
    assert len(cog._witch_tables) == 1
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    await cog._close(ctx)
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}
    for player_id, values in seeds.items():
        data = await cog.config.member_from_ids(guild.id, player_id).all()
        wins, losses, win_streak, loss_streak, best = values
        assert data["witch_wins"] == wins
        assert data["witch_losses"] == losses
        assert data["witch_win_streak"] == win_streak
        assert data["witch_loss_streak"] == loss_streak
        assert data["witch_best_win_streak"] == best


async def test_witch_refund_survives_failed_card_edit_without_paying_twice():
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    original = cog._edit_witch_card

    async def fail_edit(*_args, **_kwargs):
        return None

    cog._edit_witch_card = fail_edit
    try:
        ctx = base.FakeCtx(guild, channel, members[ALICE])
        await cog._close(ctx)
    finally:
        cog._edit_witch_card = original
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert (await base.state())["witch_table"] == {}


async def test_witch_charge_failure_after_money_moved_refunds():
    await reset()
    real_withdraw = base.bank.withdraw_credits

    async def move_then_fail(member, amount):
        await real_withdraw(member, amount)
        raise RuntimeError("bank metadata down")

    base.bank.withdraw_credits = move_then_fail
    try:
        inter = await open_table(ALICE)
    finally:
        base.bank.withdraw_credits = real_withdraw
    assert any("扣款失败" in text for text in base.texts(inter))
    assert (await base.state())["witch_table"]["taking"] == [True]
    assert await base.balance(ALICE) == 950
    await base.confirm_transfer(ALICE, True)
    async with cog._lock(guild):
        assert await cog._witch_retry_orphan_locked(guild, await base.state())
    assert await base.balance(ALICE) == 1000
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"] == {}


async def test_witch_refund_retries_after_external_balance_change():
    await reset()
    await open_table(ALICE)
    await base.bank.deposit_credits(members[ALICE], 10)
    real_deposit = base.bank.deposit_credits
    failed = {"done": False}

    async def fail_once(member, amount):
        if member.id == ALICE and not failed["done"]:
            failed["done"] = True
            raise RuntimeError("refund down")
        return await real_deposit(member, amount)

    base.bank.deposit_credits = fail_once
    try:
        ctx = base.FakeCtx(guild, channel, members[ALICE])
        try:
            await cog._close(ctx)
        except base.commands.UserFeedbackCheckFailure:
            pass
        else:
            raise AssertionError("close should refuse while refund is unconfirmed")
    finally:
        base.bank.deposit_credits = real_deposit
    assert failed["done"] is True
    assert (await base.state())["witch_table"]["refunding"] == [True]
    await base.confirm_transfer(ALICE, False)
    async with cog._lock(guild):
        assert await cog._witch_retry_orphan_locked(guild, await base.state())
    assert await base.balance(ALICE) == 1010
    assert (await base.state())["witch_table"] == {}
    await cog._close(base.FakeCtx(guild, channel, members[ALICE]))


async def test_witch_bonus_uses_fresh_balance_after_card_edit():
    await reset()
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_win_streak.set(3)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    original = cog._edit_witch_card
    debited = {"done": False}

    async def edit_and_debit(guild_, record, text, view=None):
        if not debited["done"]:
            debited["done"] = True
            await base.bank.withdraw_credits(members[ALICE], 30)
        return await original(guild_, record, text, view=view)

    cog._edit_witch_card = edit_and_debit
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._edit_witch_card = original
    assert debited["done"] is True
    assert await base.balance(ALICE) == 890
    assert await base.balance(BOB) == 1070
    assert (await base.state())["pool"] == 10


async def test_witch_bonus_not_withdrawn_twice_when_prize_retry():
    await reset()
    bob_cfg = cog.config.member_from_ids(guild.id, BOB)
    await bob_cfg.witch_loss_streak.set(4)
    _, _, table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    real_deposit = base.bank.deposit_credits
    failed = {"done": False}

    async def flaky(member, amount):
        if member.id == BOB and not failed["done"]:
            failed["done"] = True
            raise RuntimeError("bank down")
        return await real_deposit(member, amount)

    base.bank.deposit_credits = flaky
    try:
        await eat(card, ALICE, 1)
    finally:
        base.bank.deposit_credits = real_deposit
    assert table["token"] in cog._witch_pending_results
    assert await base.balance(ALICE) == 910
    await base.confirm_transfer(BOB, False)
    async with cog._lock(guild):
        assert await cog._witch_retry_pending_results_locked(guild)
    assert await base.balance(ALICE) == 910
    assert await base.balance(BOB) == 1080
    assert (await base.state())["pool"] == 10


async def test_witch_verdict_failure_refunds_instead_of_leaving_table():
    await reset()
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    original = cog._witch_verdict_locked

    async def boom(*_args, **_kwargs):
        raise RuntimeError("config down")

    cog._witch_verdict_locked = boom
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._witch_verdict_locked = original
    assert cog._witch_tables == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert (await base.state())["witch_table"] == {}
    assert "押注已退回" in (card.embed.description or "") or "取消" in (
        card.embed.description or ""
    )


async def test_witch_cap_returns_prize_to_pool_and_updates_card():
    await reset()
    await base.bank.set_max_balance(1000, guild)
    try:
        _, _, _table, card = await start_game(
            ALICE, BOB, poison1=1, poison2=2, first=ALICE
        )
        await eat(card, ALICE, 1)
        assert await base.balance(ALICE) == 950
        assert await base.balance(BOB) == 950
        data = await base.state()
        assert data["pool"] == 100
        assert data["witch_table"] == {}
        description = card.embed.description or ""
        assert "赢家余额达到上限" in description
        assert "已退回奖池" in description
        assert "胜者获得 90 credits" not in description
    finally:
        await base.bank.set_max_balance(base.default_max_balance, guild)


async def test_witch_safe_bite_keeps_public_card():
    await reset()
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=2, poison2=3, first=ALICE
    )
    inter = interaction(ALICE)
    inter.message = card
    await base.press(card.view, "1", inter)
    assert not card.deleted
    assert field(card.embed, "轮到") == f"<@{BOB}>"
    assert any(
        entry.get("via") == "response_defer" and entry.get("thinking") is True
        for entry in inter.outbox
    )
    assert any(entry.get("via") == "delete_original" for entry in inter.outbox)


async def test_witch_recovery_does_not_return_already_paid_prize_to_pool():
    await reset(balances={BOB: 900})
    await base.bank.set_max_balance(1000, guild)
    try:
        _, _, _table, card = await start_game(
            ALICE, BOB, poison1=1, poison2=2, first=ALICE
        )
        original = cog._witch_persist

        async def fail_paid(guild_, table):
            if (table.get("verdict") or {}).get("paid"):
                return False
            return await original(guild_, table)

        cog._witch_persist = fail_paid
        try:
            await eat(card, ALICE, 1)
        finally:
            cog._witch_persist = original
        assert await base.balance(BOB) == 940
        assert (await base.state())["pool"] == 10
        cog.cog_unload()
        base.bot.__dict__.pop("_rpsarena_witch_pending_results", None)
        fresh = rpsarena.RPSArena(base.bot)
        base.patch_guild_lookup()
        try:
            await fresh.cog_load()
            assert (await base.state())["witch_table"]["verdict"]["paying"] is True
            assert await base.balance(BOB) == 940
            assert (await base.state())["pool"] == 10
            await base.confirm_transfer(BOB, True)
            async with fresh._lock(guild):
                assert await fresh._witch_retry_orphan_locked(guild, await base.state())
        finally:
            base.unpatch_guild_lookup()
            fresh.cog_unload()
        assert await base.balance(BOB) == 940
        assert (await base.state())["pool"] == 10
        assert (await base.state())["witch_table"] == {}
    finally:
        await base.bank.set_max_balance(base.default_max_balance, guild)


async def test_witch_recovery_keeps_bonus_when_loser_balance_changes():
    await reset(balances={BOB: 900})
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_win_streak.set(3)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original = cog._witch_persist

    async def fail_after_bonus(guild_, table):
        if (table.get("verdict") or {}).get("bonus_taken"):
            return False
        return await original(guild_, table)

    cog._witch_persist = fail_after_bonus
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._witch_persist = original
    assert await base.balance(ALICE) == 920
    assert await base.balance(BOB) == 850
    assert (await base.state())["pool"] == 10
    await base.bank.deposit_credits(members[ALICE], 10)
    cog.cog_unload()
    base.bot.__dict__.pop("_rpsarena_witch_pending_results", None)
    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        assert (await base.state())["witch_table"]["verdict"]["bonus_taking"] is True
        assert await base.balance(ALICE) == 930
        assert await base.balance(BOB) == 850
        await base.confirm_transfer(ALICE, True)
        async with fresh._lock(guild):
            assert await fresh._witch_retry_orphan_locked(guild, await base.state())
    finally:
        base.unpatch_guild_lookup()
        fresh.cog_unload()
    assert await base.balance(ALICE) == 930
    assert await base.balance(BOB) == 970
    assert (await base.state())["pool"] == 10
    assert (await base.state())["witch_table"] == {}
    description = card.embed.description or ""
    assert "只付了 0/30" not in description
    assert "30 credits" in description


async def test_witch_recovery_cap_preserves_collected_bonus():
    await reset(balances={BOB: 900})
    await base.bank.set_max_balance(1000, guild)
    try:
        alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
        await alice_cfg.witch_win_streak.set(3)
        _, _, _table, card = await start_game(
            ALICE, BOB, poison1=1, poison2=2, first=ALICE
        )
        original = cog._witch_persist

        async def fail_paying(guild_, table):
            if (table.get("verdict") or {}).get("paying"):
                return False
            return await original(guild_, table)

        cog._witch_persist = fail_paying
        try:
            await eat(card, ALICE, 1)
        finally:
            cog._witch_persist = original
        assert await base.balance(ALICE) == 920
        assert (await base.state())["pool"] == 10
        await base.bank.deposit_credits(members[BOB], 100)
        cog.cog_unload()
        base.bot.__dict__.pop("_rpsarena_witch_pending_results", None)
        fresh = rpsarena.RPSArena(base.bot)
        base.patch_guild_lookup()
        try:
            await fresh.cog_load()
        finally:
            base.unpatch_guild_lookup()
            fresh.cog_unload()
        assert await base.balance(BOB) == 950
        assert (await base.state())["pool"] == 130
        assert (await base.state())["witch_table"] == {}
        description = card.embed.description or ""
        assert "胜者获得 90 credits" not in description
        assert "已退回奖池" in description
    finally:
        await base.bank.set_max_balance(base.default_max_balance, guild)


async def test_witch_bonus_text_updates_when_late_balance_covers_shortfall():
    await reset(balances={ALICE: 60})
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_win_streak.set(3)
    _, _, _table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original = cog._edit_witch_card
    topped = {"done": False}

    async def edit_and_top(guild_, record, text, view=None):
        if not topped["done"]:
            topped["done"] = True
            await base.bank.deposit_credits(members[ALICE], 20)
        return await original(guild_, record, text, view=view)

    cog._edit_witch_card = edit_and_top
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._edit_witch_card = original
    assert topped["done"] is True
    assert await base.balance(ALICE) == 0
    assert await base.balance(BOB) == 1070
    assert "彩头只付了" not in (card.embed.description or "")


async def test_witch_refund_retry_clears_pending_notice():
    await reset()
    await open_table(ALICE)
    token, _table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    real_deposit = base.bank.deposit_credits
    failed = {"done": False}

    async def fail_once(member, amount):
        if not failed["done"]:
            failed["done"] = True
            raise RuntimeError("refund down")
        return await real_deposit(member, amount)

    base.bank.deposit_credits = fail_once
    try:
        refunded = await cog._witch_abort_locked(
            guild, token, "毒桃宴已撤席，押注已退回。"
        )
    finally:
        base.bank.deposit_credits = real_deposit
    assert refunded is False
    assert "暂未退回" in (card.embed.description or "")
    await base.confirm_transfer(ALICE, False)
    stored = (await base.state())["witch_table"]
    async with cog._lock(guild):
        assert await cog._witch_retry_orphan_locked(
            guild, {"witch_table": stored}
        )
    assert "暂未退回" not in (card.embed.description or "")
    assert "押注已退回" in (card.embed.description or "")
    assert await base.balance(ALICE) == 1000
    assert (await base.state())["witch_table"] == {}


async def test_witch_pool_commit_reads_back_after_save_error():
    await reset()
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)
    driver = cog.config._driver
    real_set = driver.set
    failed = {"done": False}

    async def set_then_fail(identifier_data, value=None):
        result = await real_set(identifier_data, value=value)
        if (
            not failed["done"]
            and isinstance(value, dict)
            and "pool" in value
        ):
            failed["done"] = True
            raise RuntimeError("save reported a failure after committing")
        return result

    driver.set = set_then_fail
    try:
        await eat(card, ALICE, 1)
    finally:
        driver.set = real_set
    assert failed["done"] is True
    assert await base.balance(BOB) == 1040
    assert await base.balance(ALICE) == 950
    assert (await base.state())["pool"] == 10
    assert (await base.state())["witch_table"] == {}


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


async def test_witch_review_transfer_command_end_to_end():
    async def review(*args):
        ctx = base.FakeCtx(guild, channel, members[CAROL])
        await cog.review_transfer.callback(cog, ctx, *args)
        return ctx.sent[-1].content

    # 1. witch_taking confirmed 已执行 -> refund via _witch_tick_recover.
    await reset()
    real_withdraw = base.bank.withdraw_credits

    async def debit_then_fail(member, amount):
        await real_withdraw(member, amount)
        raise RuntimeError("bank down after debit")

    base.bank.withdraw_credits = debit_then_fail
    try:
        await open_table(ALICE)
    finally:
        base.bank.withdraw_credits = real_withdraw
    listed = await review("查询")
    assert f"<@{ALICE}> -50 · " in listed
    token_taking = next(
        line.split()[-1]
        for line in listed.splitlines()
        if line.startswith(f"<@{ALICE}> -50 · ")
    )
    assert "已记录" in await review("已执行", token_taking)
    assert await base.balance(ALICE) == 1000
    assert (await base.state())["witch_table"] == {}

    # 2. witch_refunding confirmed 未执行 -> retried and refunded.
    await reset()
    await open_table(ALICE)
    real_deposit = base.bank.deposit_credits

    async def fail_refund(member, amount):
        raise RuntimeError("refund down")

    base.bank.deposit_credits = fail_refund
    try:
        await cog._witch_cancel(interaction(ALICE))
    finally:
        base.bank.deposit_credits = real_deposit
    listed = await review("查询")
    assert f"<@{ALICE}> +50 · " in listed
    token_refund = next(
        line.split()[-1]
        for line in listed.splitlines()
        if line.startswith(f"<@{ALICE}> +50 · ")
    )
    assert "已记录" in await review("未执行", token_refund)
    assert await base.balance(ALICE) == 1000
    assert (await base.state())["witch_table"] == {}

    # 3. witch_bonus + witch_paying: clearing last receipt must not resurrect it,
    #    and _witch_tick_recover must refresh the panel pool display.
    await reset()
    alice_cfg = cog.config.member_from_ids(guild.id, ALICE)
    await alice_cfg.witch_win_streak.set(3)
    _, _, _table, card = await start_game(ALICE, BOB, poison1=1, poison2=2, first=ALICE)

    async def bonus_debit_then_fail(member, amount):
        await real_withdraw(member, amount)
        if member.id == ALICE and amount == 30:
            raise RuntimeError("bonus ack lost")

    base.bank.withdraw_credits = bonus_debit_then_fail
    try:
        await eat(card, ALICE, 1)
    finally:
        base.bank.withdraw_credits = real_withdraw
    assert await base.balance(ALICE) == 920
    listed = await review("查询")
    assert f"<@{ALICE}> -30 · " in listed
    token_bonus = next(
        line.split()[-1]
        for line in listed.splitlines()
        if line.startswith(f"<@{ALICE}> -30 · ")
    )
    # Prime in-memory pending final["review"] with the stale witch_bonus receipt.
    async with cog._lock(guild):
        assert not await cog._witch_retry_pending_results_locked(guild)
    assert "witch_bonus:None" in (await base.state())["witch_table"]["review"]

    # Confirm witch_bonus while payout fails, so final is persisted back to Config.
    async def fail_prize(member, amount):
        if member.id == BOB:
            raise RuntimeError("prize ack lost")
        return await real_deposit(member, amount)

    base.bank.deposit_credits = fail_prize
    try:
        assert "已记录" in await review("已执行", token_bonus)
    finally:
        base.bank.deposit_credits = real_deposit
    stored_after_bonus = (await base.state())["witch_table"]
    assert "witch_bonus:None" not in (stored_after_bonus.get("review") or {})
    assert stored_after_bonus["verdict"]["paying"] is True

    listed = await review("查询")
    assert f"<@{BOB}> +120 · " in listed
    token_prize = next(
        line.split()[-1]
        for line in listed.splitlines()
        if line.startswith(f"<@{BOB}> +120 · ")
    )
    assert "已记录" in await review("未执行", token_prize)
    assert await base.balance(ALICE) == 920
    assert await base.balance(BOB) == 1070
    assert (await base.state())["pool"] == 10
    assert (await base.state())["witch_table"] == {}
    assert "10 " in base.field_value("奖池")


async def test_witch_cancelled_unconfirmed_blocks_rps_and_bridge():
    await reset()
    real_withdraw = base.bank.withdraw_credits

    async def debit_then_fail(member, amount):
        await real_withdraw(member, amount)
        raise RuntimeError("charge ack lost")

    base.bank.withdraw_credits = debit_then_fail
    try:
        await open_table(ALICE)
    finally:
        base.bank.withdraw_credits = real_withdraw
    assert cog._witch_tables == {}
    assert (await base.state())["witch_table"]["state"] == "cancelled"

    challenge = interaction(ALICE)
    await cog._on_challenge(challenge, command=True)
    assert any("已有对局" in text for text in base.texts(challenge))
    assert not any(entry["via"] == "response_modal" for entry in challenge.outbox)

    bridge = interaction(ALICE)
    await cog._bridge_open(bridge, 2, command=True)
    assert any("已有对局" in text for text in base.texts(bridge))

    ctx = base.FakeCtx(guild, channel, members[CAROL])
    await cog.review_transfer.callback(cog, ctx, "查询")
    token = next(
        line.split()[-1]
        for line in ctx.sent[-1].content.splitlines()
        if line.startswith(f"<@{ALICE}> -50 · ")
    )
    await cog.review_transfer.callback(cog, ctx, "已执行", token)
    assert (await base.state())["witch_table"] == {}

    challenge_ok = interaction(ALICE)
    await cog._on_challenge(challenge_ok, command=True)
    assert any(entry["via"] == "response_modal" for entry in challenge_ok.outbox)


async def test_witch_and_bridge_block_daily_claim():
    # Witch seat blocks daily claim in local bank.
    await reset(balances={ALICE: 50})
    await open_table(ALICE)
    assert await base.balance(ALICE) == 0
    claim_inter = await base.claim(ALICE)
    assert any("未结清" in text for text in base.texts(claim_inter))
    assert await base.balance(ALICE) == 0
    await cog._witch_cancel(interaction(ALICE))
    assert await base.balance(ALICE) == 50

    # Witch seat in guild 1 blocks daily claim in guild 2 under global bank.
    await reset()
    await base.bank.set_global(True)
    try:
        await base.bank.set_balance(members[ALICE], 50)
        g2 = base.FakeGuild(base.GUILD2_ID)
        c2 = g2.add_channel(base.FakeChannel(base.CHANNEL2_ID, g2))
        p2 = base.FakeMessage(base.MESSAGE2_ID)
        c2.messages[base.MESSAGE2_ID] = p2
        alice2 = g2.add_member(base.FakeMember(ALICE, g2, "alice"))
        await cog.config.guild(g2).channel_id.set(base.CHANNEL2_ID)
        await cog.config.guild(g2).message_id.set(base.MESSAGE2_ID)
        await open_table(ALICE)
        assert await base.balance(ALICE) == 0
        other_claim = base.FakeInteraction(alice2)
        other_claim.message = p2
        await cog._on_claim(other_claim)
        assert any("未结清" in text for text in base.texts(other_claim))
        assert await base.balance(ALICE) == 0
        await cog._witch_cancel(interaction(ALICE))
        assert await base.balance(ALICE) == 50
    finally:
        await base.bank.set_global(False)

    # Bridge seat blocks daily claim.
    await reset(balances={ALICE: 20})
    open_inter = interaction(ALICE)
    await cog._bridge_open(open_inter, 2, command=True)
    assert await base.balance(ALICE) == 0
    claim_inter = await base.claim(ALICE)
    assert any("未结清" in text for text in base.texts(claim_inter))
    assert await base.balance(ALICE) == 0
    await cog._bridge_cancel(interaction(ALICE))
    assert await base.balance(ALICE) == 20


TESTS = (
    test_economy_rule_helpers,
    test_rules_collision_and_reveal,
    test_open_posts_invitation_and_persists_metadata,
    test_menu_and_slash_commands,
    test_duel_hub_witch_page,
    test_join_sends_private_poison_pickers,
    test_poison_confirmation_uses_witch_name,
    test_picker_delivery_does_not_hold_the_guild_lock,
    test_join_rejections_and_private_picker_binding,
    test_cancel_host_only_and_before_start,
    test_invitation_expiry,
    test_join_after_deadline_is_refused_and_cancels_table,
    test_failed_poison_picker_disables_delivered_picker,
    test_card_edit_failure_cancels_instead_of_arming_timer,
    test_failed_poison_picker_cancels_table,
    test_invitation_button_joins_the_card_table_only,
    test_panel_moves_reject_witch_actions,
    test_persist_failure_does_not_leave_transitions_stuck,
    test_orphan_witch_record_is_retried_before_hosting,
    test_close_clears_orphan_witch_record_and_retries_failure,
    test_unloaded_cog_refuses_new_work_and_timers,
    test_distinct_poisons_and_own_poison_loss,
    test_collision_and_forced_last_peach,
    test_poison_timeout_random,
    test_poison_deadline_is_per_picker,
    test_stale_turn_card_is_rejected,
    test_late_manual_bite_is_left_to_timeout,
    test_turn_timeout_eats_until_poison,
    test_again_button_opens_new_invitation,
    test_again_button_stays_available_after_refusal,
    test_busy_checks_with_other_games,
    test_finished_result_survives_restart_cleanup_retry,
    test_failed_result_publication_is_retried_before_new_hosting,
    test_queued_result_retries_without_a_new_host,
    test_deleted_pending_result_is_reposted_and_unblocks_hosting,
    test_unload_keeps_published_rematch_button_working,
    test_recovery_schedules_orphan_retry_after_card_fetch_failure,
    test_cancelled_join_aborts_table_and_retires_pickers,
    test_witch_finished_storage_failure_refunds_once_across_reload,
    test_recovery_keeps_record_when_card_fetch_fails,
    test_reload_recovery_cancels_witch_and_clears_config,
    test_close_cancels_witch_table,
    test_witch_open_join_charge_and_cancel_refunds,
    test_witch_insufficient_balance_rejects_open_and_join,
    test_witch_winner_payout_pool_and_text,
    test_witch_ladder_rating_and_stats,
    test_witch_ladder_day_cut_resets_counters_only,
    test_witch_ladder_cross_midnight_uses_new_season_and_snapshots,
    test_witch_ladder_resets_old_season_stats,
    test_witch_season_end_refuses_open_and_join,
    test_witch_blocks_season_settlement_until_finished,
    test_witch_payout_retry_after_bank_failure,
    test_witch_ladder_retry_skips_applied_and_blocks_other_games,
    test_witch_season_tick_recovers_finished_record,
    test_witch_settle_season_recovers_finished_record,
    test_witch_ending_win_streak_pays_bonus_from_loser,
    test_witch_comeback_bonus_taken_from_loser,
    test_witch_both_streak_bonuses_stack,
    test_witch_streak_bonus_clamped_by_balance,
    test_witch_streak_bonus_limited_by_winner_cap,
    test_witch_cancelled_game_leaves_streaks_unchanged,
    test_witch_refund_survives_failed_card_edit_without_paying_twice,
    test_witch_charge_failure_after_money_moved_refunds,
    test_witch_refund_retries_after_external_balance_change,
    test_witch_bonus_uses_fresh_balance_after_card_edit,
    test_witch_bonus_not_withdrawn_twice_when_prize_retry,
    test_witch_verdict_failure_refunds_instead_of_leaving_table,
    test_witch_cap_returns_prize_to_pool_and_updates_card,
    test_witch_safe_bite_keeps_public_card,
    test_witch_recovery_does_not_return_already_paid_prize_to_pool,
    test_witch_recovery_keeps_bonus_when_loser_balance_changes,
    test_witch_recovery_cap_preserves_collected_bonus,
    test_witch_bonus_text_updates_when_late_balance_covers_shortfall,
    test_witch_refund_retry_clears_pending_notice,
    test_witch_pool_commit_reads_back_after_save_error,
    test_witch_leaderboard_page_and_order,
    test_witch_leaderboard_appears_in_main_board,
    test_witch_review_transfer_command_end_to_end,
    test_witch_cancelled_unconfirmed_blocks_rps_and_bridge,
    test_witch_and_bridge_block_daily_claim,
)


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
