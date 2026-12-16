"""Assert-based tests for 一桃杀三士.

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
    rpsarena.WITCH_POISON_TIMEOUT = 30.0
    rpsarena.WITCH_TURN_TIMEOUT = 30.0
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
    assert "poisons" not in stored
    assert "eaten" not in stored
    assert abs((table["expires_at"] - table["created_at"]) - rpsarena.WITCH_WAIT) < 1
    assert await base.balance(ALICE) == 1000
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
    await base.choose(menu_inter, "一桃设宴")
    token, table = next(iter(cog._witch_tables.items()))
    assert table["host_id"] == ALICE
    join_inter = interaction(BOB)
    await base.choose(join_inter, "一桃赴宴")
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]

    group = base.bot.get_command("一桃杀三士")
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
        "一桃",
        "返回",
    ]
    witch_inter, witch_page = await base.press_hub(games, "一桃", ALICE)
    assert witch_inter.outbox[-1]["embed"].title == "黑暗决斗 · 一桃杀三士"
    assert [button.label for button in witch_page.children] == [
        "设宴",
        "赴宴",
        "撤宴",
        "返回",
    ]

    back_inter, back_page = await base.press_hub(witch_page, "返回", ALICE)
    assert back_inter.outbox[-1]["embed"].title == "黑暗决斗 · 选择游戏"
    assert back_page is not None
    _, witch_page = await base.press_hub(back_page, "一桃", ALICE)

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
    _, bob_witch = await base.press_hub(bob_games, "一桃", BOB)
    join_inter, _ = await base.press_hub(bob_witch, "赴宴", BOB)
    token, table = next(iter(cog._witch_tables.items()))
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]
    assert any("已赴宴" in text for text in base.texts(join_inter))


async def test_join_sends_private_poison_pickers():
    await reset()
    host_inter = await open_table(ALICE)
    join_inter = await join_table(BOB)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    assert table["state"] == "choosing"
    assert table["players"] == [ALICE, BOB]
    assert card.view is None
    assert "女巫正在下毒" in (card.embed.description or "")
    alice_view = poison_view(host_inter, ALICE)
    bob_view = poison_view(join_inter, BOB)
    assert alice_view is not bob_view
    for inter, view in ((host_inter, alice_view), (join_inter, bob_view)):
        entry = next(
            entry for entry in reversed(inter.outbox) if entry.get("view") is view
        )
        assert entry["ephemeral"] is True
        assert "女巫端上 9 颗桃子" in (entry.get("content") or "")
    assert table["poisons"] == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000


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
        assert any("已赴宴" in text for text in base.texts(bob_inter))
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
    assert "毒桃宴取消" in (card.embed.description or "")
    assert card.view is None


async def test_invitation_button_joins_the_card_table_only():
    await reset()
    host_inter = await open_table(ALICE)
    token, table = next(iter(cog._witch_tables.items()))
    card = cog._witch_messages[token]
    joined = interaction(BOB)
    await base.press(card.view, "赴宴", joined)
    assert any("已赴宴" in text for text in base.texts(joined))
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
            == "一桃杀三士 · 毒桃宴"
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
        assert any("吃掉了 1 号桃" in text for text in base.texts(bitten))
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
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert await base.member_conf(ALICE).rating() == 0
    assert await base.member_conf(BOB).games() == 0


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
    bob_task = table["poison_tasks"].pop(BOB, None)
    if bob_task is not None:
        bob_task.cancel()

    await pick_poison(host_inter, ALICE, 4)
    with rule("auto_choice", lambda options: 6):
        await cog._witch_poison_timeout(guild, token, BOB, time.monotonic() - 1)
    playing = cog._witch_tables[token]
    assert playing["poisons"] == {ALICE: 4, BOB: 6}
    assert "时间到，女巫替你选了 6 号。" in (bob_handle.content or "")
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
    assert "poisons" not in stored and "eaten" not in stored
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
    assert (await base.state())["witch_table"]["state"] == "playing"
    assert "毒桃宴散场" not in (card.embed.description or "")
    card.edit = original_edit

    opener = await open_table(CAROL)
    assert any("毒桃宴已摆下" in text for text in base.texts(opener))
    assert "毒桃宴散场" in (card.embed.description or "")
    assert len(cog._witch_tables) == 1
    new_token, new_table = next(iter(cog._witch_tables.items()))
    assert new_table["host_id"] == CAROL
    assert new_token != table["token"]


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
        == "一桃杀三士 · 毒桃宴"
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


async def test_recovery_preserves_published_result_when_storage_still_playing():
    await reset()
    host_inter, join_inter, table, card = await start_game(
        ALICE, BOB, poison1=1, poison2=2, first=ALICE
    )
    original_persist = cog._witch_persist
    original_clear = cog._witch_clear_token

    async def fail_persist(_guild, _table):
        return False

    async def fail_clear(_guild, _token):
        return False

    cog._witch_persist = fail_persist
    cog._witch_clear_token = fail_clear
    try:
        await eat(card, ALICE, 1)
    finally:
        cog._witch_persist = original_persist
        cog._witch_clear_token = original_clear
    stored = (await base.state())["witch_table"]
    assert stored["state"] == "playing"
    description = card.embed.description or ""
    cog.cog_unload()
    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
        assert (await base.state())["witch_table"] == {}
        assert (card.embed.description or "") == description
        assert "取消" not in (card.embed.description or "")
    finally:
        base.unpatch_guild_lookup()
        fresh.cog_unload()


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
    assert "天梯已关闭，毒桃宴散去" in (card.embed.description or "")
    assert card.view is None
    assert panel.deleted is True


TESTS = (
    test_rules_collision_and_reveal,
    test_open_posts_invitation_and_persists_metadata,
    test_menu_and_slash_commands,
    test_duel_hub_witch_page,
    test_join_sends_private_poison_pickers,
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
    test_recovery_preserves_published_result_when_storage_still_playing,
    test_recovery_keeps_record_when_card_fetch_fails,
    test_reload_recovery_cancels_witch_and_clears_config,
    test_close_cancels_witch_table,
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
