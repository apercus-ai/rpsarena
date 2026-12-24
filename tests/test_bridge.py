"""Assert-based tests for the 断桥 core.

The RPS harness is reused directly: this module imports ``test_rpsarena`` and
drives the same temp Config, bank and fake Discord objects.  Run from the
workspace root:

    .venv/Scripts/python.exe tests/test_bridge.py
"""
from __future__ import annotations

import asyncio
import inspect
import time
import traceback

import test_rpsarena as base

import rpsarena
import rpsarena.bridge as rules

ALICE = base.ALICE
BOB = base.BOB
CAROL = base.CAROL
DAVE = base.DAVE
EVE = 515151515151515105
FRANK = 515151515151515106
GRACE = 515151515151515107
HEIDI = 515151515151515108
ALL = (ALICE, BOB, CAROL, DAVE, EVE, FRANK, GRACE, HEIDI)

cog = None
guild = None
channel = None
panel = None
members = None
real_deposit = base.bank.deposit_credits


async def setup():
    global cog, guild, channel, panel, members

    await base.setup()
    cog = base.cog
    guild = base.guild
    channel = base.channel
    panel = base.panel_message
    members = base.members
    for member_id, name in (
        (EVE, "eve"),
        (FRANK, "frank"),
        (GRACE, "grace"),
        (HEIDI, "heidi"),
    ):
        members[member_id] = guild.add_member(base.FakeMember(member_id, guild, name))


async def reset(**overrides):
    balances = dict(overrides.pop("balances", None) or {})
    for member_id in ALL:
        balances.setdefault(member_id, 1000)
    for task in list(cog._bridge_tasks.values()):
        task.cancel()
    cog._bridge_tasks.clear()
    cog._bridge_interactions.clear()
    cog._bridge_rounds.clear()
    cog._bridge_messages.clear()
    cog._bridge_card_views.clear()
    for view in list(cog._round_views):
        view.stop()
    await asyncio.sleep(0)
    await base.reset(balances=balances, **overrides)
    rpsarena.BRIDGE_ROUND_TIMEOUT = 30.0


def interaction(member_id):
    return base.FakeInteraction(members[member_id])


async def open_table(host=ALICE, wait=2):
    inter = interaction(host)
    await cog._bridge_open(inter, wait)
    return inter


async def join_table(member_id, token=None):
    inter = interaction(member_id)
    await cog._bridge_join(inter, token)
    return inter


async def tables():
    return (await base.state())["bridge_tables"]


async def single_table():
    records = await tables()
    assert len(records) == 1, records
    return next(iter(records.items()))


async def update_table(token, **fields):
    cfg = cog.config.guild(guild)
    records = dict(await cfg.bridge_tables() or {})
    records[token] = {**records.get(token, {}), **fields}
    await cfg.bridge_tables.set(records)


async def wait_until(predicate, timeout=4.0, label="condition"):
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


async def wait_state(token, expected, timeout=4.0):
    async def check():
        record = (await tables()).get(token)
        return record if record is not None and record.get("state") == expected else None

    return await wait_until(check, timeout, f"state {expected}")


async def wait_round(token, number, timeout=5.0):
    async def check():
        round_ = cog._bridge_rounds.get(token)
        return round_ if getattr(round_, "number", 0) == number else None

    return await wait_until(check, timeout, f"round {number}")


def round_cards():
    return sorted(
        (
            message
            for message in channel.messages.values()
            if message.embed
            and str(message.embed.title or "").startswith("断桥 · 第")
        ),
        key=lambda message: message.id,
    )


def last_round_text():
    cards = round_cards()
    assert cards, "no bridge round card"
    return cards[-1].embed.description or ""


def final_cards():
    return sorted(
        (
            message
            for message in channel.messages.values()
            if message.embed and message.embed.title == "断桥 · 结算"
        ),
        key=lambda message: message.id,
    )


async def wait_final_card(timeout=6.0):
    def latest():
        cards = final_cards()
        return cards[-1] if cards else None

    return await wait_until(latest, timeout, "final bridge panel")


async def wait_pick_view(inter, player_id, round_no, timeout=5.0):
    from rpsarena.bridge import BridgePickView

    def check():
        for entry in reversed(inter.outbox):
            view = entry.get("view")
            if (
                isinstance(view, BridgePickView)
                and view.player_id == player_id
                and view.round_no == round_no
                and not view.is_finished()
            ):
                return view
        return None

    return await wait_until(check, timeout, f"pick view for {player_id}")


async def press_select(view, member_id, bridge_no):
    select = view.children[0]
    select._values = [str(bridge_no)]
    inter = interaction(member_id)
    await select.callback(inter)
    return inter


async def pick(inter, member_id, round_no, bridge_no):
    view = await wait_pick_view(inter, member_id, round_no)
    return await press_select(view, member_id, bridge_no)


async def layout(count):
    """Open one table and join until it has ``count`` seats."""
    host_inter = await open_table(ALL[0])
    handles = {ALL[0]: host_inter}
    token, _record = await single_table()
    for member_id in ALL[1:count]:
        handles[member_id] = await join_table(member_id, token)
    return token, handles


async def stop_play(token):
    task = cog._bridge_tasks.get(token)
    cog._bridge_tasks.pop(token, None)
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    cog._bridge_rounds.pop(token, None)


async def assert_balances(expected, member_ids):
    for member_id in member_ids:
        actual = await base.balance(member_id)
        assert actual == expected, (member_id, actual)


async def fabricate(players, *, state="playing", balances=None, **fields):
    """A persisted table without a live task, for settlement and recovery tests."""
    amounts = {member_id: 980 for member_id in players}
    amounts.update(balances or {})
    await reset(balances=amounts)
    now = time.time()
    token = "fabricated"
    record = {
        "token": token,
        "stake": 20,
        "host_id": players[0],
        "players": list(players),
        "before": [1000] * len(players),
        "taking": [False] * len(players),
        "charged": [True] * len(players),
        "refunding": [False] * len(players),
        "created_at": now,
        "expires_at": now + 60,
        "message_id": 0,
        "state": state,
        "verdict": {},
        "text": "",
    }
    record.update(fields)
    await cog.config.guild(guild).bridge_tables.set({token: record})
    return token, record


class ReadOnly:
    """A config group whose every write fails, as if the process died
    mid-write. Reads still go through."""

    def __init__(self, group):
        self._group = group

    def __getattr__(self, name):
        attribute = getattr(self._group, name)
        # A bound method (all()) is a read; anything else is a sub-group
        # such as rating, whose own set has to fail as well.
        return attribute if inspect.ismethod(attribute) else ReadOnly(attribute)

    async def set(self, *args, **kwargs):
        raise RuntimeError("storage down")


class NoCommitWrite:
    """The guild group with its whole-group write failing: the commit write
    (fee, payout rows, committed mark) dies as if the process was killed
    right before it landed. Sub-group reads and writes still go through."""

    def __init__(self, group):
        self._group = group

    def __getattr__(self, name):
        return getattr(self._group, name)

    async def set(self, *args, **kwargs):
        raise RuntimeError("storage down")


async def settle_interrupted(token, member_id, scores):
    """Settle a table with every write to one member's record failing: the
    commit stops between that member's seat and the next one."""
    real_from_ids = cog.config.member_from_ids

    def from_ids(guild_id, wanted):
        group = real_from_ids(guild_id, wanted)
        return ReadOnly(group) if wanted == member_id else group

    cog.config.member_from_ids = from_ids
    try:
        await cog._bridge_settle(guild, token, scores)
    except RuntimeError:
        pass
    else:
        raise AssertionError("the interrupted commit must raise")
    finally:
        cog.config.member_from_ids = real_from_ids


async def seed_ladder(rows, season, stat_day):
    """rating, games and the stamps on members who played the season."""
    for member_id, rating, games in rows:
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(rating)
        await member_cfg.games.set(games)
        await member_cfg.wins.set(0)
        await member_cfg.losses.set(0)
        await member_cfg.season.set(season)
        await member_cfg.stat_day.set(stat_day)


async def ladder_record(member_id):
    """The ladder keys of one member as a tuple, stamps included."""
    member_cfg = base.member_conf(member_id)
    return (
        await member_cfg.rating(),
        await member_cfg.games(),
        await member_cfg.wins(),
        await member_cfg.losses(),
        await member_cfg.season(),
        await member_cfg.stat_day(),
    )


# ---------------------------------------------------------------------------
# Opening, joining, money and exclusion
# ---------------------------------------------------------------------------


async def test_open_persists_stake_and_charges_twenty():
    await reset()
    inter = await open_table(ALICE)
    token, record = await single_table()
    assert record["stake"] == 20
    assert record["host_id"] == ALICE
    assert record["players"] == [ALICE]
    assert record["state"] == "waiting"
    assert record["before"] == [1000]
    assert record["taking"] == [False]
    assert record["charged"] == [True]
    assert record["refunding"] == [False]
    assert int(record["expires_at"] - record["created_at"]) == 120
    assert record["verdict"] == {}
    assert await base.balance(ALICE) == 980
    assert any("断桥桌已创建" in text for text in base.texts(inter))


async def test_join_charges_and_one_table_per_guild():
    await reset()
    await open_table(ALICE)
    bob_inter = await join_table(BOB)
    token, record = await single_table()
    assert record["players"] == [ALICE, BOB]
    assert record["charged"] == [True, True]
    assert record["taking"] == [False, False]
    assert record["before"] == [1000, 1000]
    assert await base.balance(ALICE) == 980
    assert await base.balance(BOB) == 980
    dave_inter = interaction(DAVE)
    await cog._bridge_open(dave_inter, 2)
    assert any("已有断桥桌" in text for text in base.texts(dave_inter))
    assert await base.balance(DAVE) == 1000
    assert len(await tables()) == 1


async def test_open_refuses_without_a_current_panel():
    await reset(message_id=0)
    inter = await open_table(ALICE)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert any("天梯尚未开启" in text for text in base.texts(inter))
    command_inter = interaction(BOB)
    await cog._bridge_open(command_inter, 2, command=True)
    assert await tables() == {}
    assert await base.balance(BOB) == 1000


async def test_rps_pending_match_and_bridge_seat_are_exclusive():
    await reset()
    cfg = cog.config.guild(guild)
    await cfg.matches.set(
        {
            "rpsmatch": {
                "p1": ALICE,
                "p2": BOB,
                "stake": 10,
                "token": "rpsmatch",
                "before": [1000, 1000],
                "charged": [True, True],
            }
        }
    )
    inter = interaction(ALICE)
    await cog._bridge_open(inter, 2)
    assert await tables() == {}
    assert any("已有对局" in text for text in base.texts(inter))

    await cfg.matches.set({})
    await cfg.pending.set(
        {
            "pending": {
                "challenger_id": BOB,
                "stake": 10,
                "wait": 60,
                "at": time.time(),
            }
        }
    )
    bob_inter = interaction(BOB)
    await cog._bridge_open(bob_inter, 2)
    assert await tables() == {}
    assert any("已有对局" in text for text in base.texts(bob_inter))
    await cfg.pending.set({})

    alice_open = await open_table(ALICE)
    assert await tables() != {}
    challenge_inter = interaction(ALICE)
    await base.choose(challenge_inter, "猜拳挑战")
    assert any("已有对局正在进行" in text for text in base.texts(challenge_inter))

    token, _record = await single_table()
    await cfg.matches.set(
        {
            "other": {
                "p1": BOB,
                "p2": CAROL,
                "stake": 10,
                "token": "other",
                "before": [1000, 1000],
                "charged": [True, True],
            }
        }
    )
    bob_join = await join_table(BOB, token)
    record = (await tables())[token]
    assert record["players"] == [ALICE]
    assert await base.balance(BOB) == 1000
    assert any("已有对局" in text for text in base.texts(bob_join))


async def test_payouts_gate_refuses_open_and_join():
    await reset(payouts=[{"id": ALICE, "rank": 1, "amount": 1, "before": 1000}])
    inter = await open_table(ALICE)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert any("赛季奖励发放中" in text for text in base.texts(inter))

    await reset()
    await open_table(ALICE)
    cfg = cog.config.guild(guild)
    await cfg.payouts.set([{"id": ALICE, "rank": 1, "amount": 1, "before": 1000}])
    bob_inter = await join_table(BOB)
    token, record = await single_table()
    assert record["players"] == [ALICE]
    assert await base.balance(BOB) == 1000
    assert any("赛季奖励发放中" in text for text in base.texts(bob_inter))


async def test_season_end_refuses_open_and_join():
    past = time.time() - 1
    await reset(season_end=past)
    inter = await open_table(ALICE)
    assert await tables() == {}
    assert any("赛季结算中" in text for text in base.texts(inter))

    await reset()
    await open_table(ALICE)
    await cog.config.guild(guild).season_end.set(past)
    bob_inter = await join_table(BOB)
    token, record = await single_table()
    assert record["players"] == [ALICE]
    assert await base.balance(BOB) == 1000
    assert any("赛季结算中" in text for text in base.texts(bob_inter))


async def test_funds_and_max_balance_refusals():
    await reset(balances={ALICE: 10})
    inter = await open_table(ALICE)
    assert await tables() == {}
    assert await base.balance(ALICE) == 10
    assert any("余额不足" in text for text in base.texts(inter))

    await reset()
    await base.bank.set_max_balance(1010, guild)
    inter = await open_table(ALICE)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert any("上限" in text for text in base.texts(inter))

    await reset()
    await open_table(ALICE)
    await base.bank.set_balance(members[BOB], 10)
    bob_inter = await join_table(BOB)
    token, record = await single_table()
    assert record["players"] == [ALICE]
    assert await base.balance(BOB) == 10
    assert any("余额不足" in text for text in base.texts(bob_inter))

    await reset()
    await open_table(ALICE)
    await base.bank.set_max_balance(1005, guild)
    bob_inter = await join_table(BOB)
    token, record = await single_table()
    assert record["players"] == [ALICE]
    assert await base.balance(BOB) == 1000
    assert any("上限" in text for text in base.texts(bob_inter))


async def test_join_refused_when_playing():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE])
    record = await wait_state(token, "playing")
    dave_inter = await join_table(DAVE, token)
    assert record["players"] == [ALICE, BOB, CAROL]
    assert await base.balance(DAVE) == 1000
    assert any("对局已开始" in text for text in base.texts(dave_inter))
    await stop_play(token)


async def test_playing_table_refuses_start_and_cancel():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    cfg = cog.config.guild(guild)
    record_before = dict((await tables())[token])
    stats_before = {
        member_id: dict(await base.member_conf(member_id).all())
        for member_id in (ALICE, BOB, CAROL)
    }
    start_inter = interaction(ALICE)
    await cog._bridge_start(start_inter, token)
    cancel_inter = interaction(ALICE)
    await cog._bridge_cancel(cancel_inter, token)
    data = await base.state()
    assert data["bridge_tables"][token] == record_before
    assert data["payouts"] == []
    assert data["pool"] == 0
    await assert_balances(980, (ALICE, BOB, CAROL))
    for member_id in (ALICE, BOB, CAROL):
        assert dict(await base.member_conf(member_id).all()) == stats_before[member_id]
    assert any("对局已开始" in text for text in base.texts(start_inter))
    assert any("无法取消" in text for text in base.texts(cancel_inter))


# ---------------------------------------------------------------------------
# Waiting: leave, cancel, start triggers
# ---------------------------------------------------------------------------


async def test_leave_refunds_one_seat_and_transfers_host():
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    await join_table(CAROL)
    token, record = await single_table()
    bob_inter = await join_table(BOB)  # already seated: no double charge
    assert record["players"] == [ALICE, BOB, CAROL]
    assert await base.balance(BOB) == 980

    bob_leave = interaction(BOB)
    await cog._bridge_leave(bob_leave, token)
    record = (await tables())[token]
    assert record["players"] == [ALICE, CAROL]
    assert record["charged"] == [True, True]
    assert record["before"] == [1000, 1000]
    assert await base.balance(BOB) == 1000
    assert await base.balance(ALICE) == 980
    assert await base.balance(CAROL) == 980

    alice_leave = interaction(ALICE)
    await cog._bridge_leave(alice_leave, token)
    record = (await tables())[token]
    assert record["players"] == [CAROL]
    assert record["host_id"] == CAROL
    assert await base.balance(ALICE) == 1000
    assert await base.balance(CAROL) == 980  # still seated and charged


async def test_leave_refused_once_playing():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE])
    await wait_state(token, "playing")
    bob_leave = interaction(BOB)
    await cog._bridge_leave(bob_leave, token)
    assert await base.balance(BOB) == 980
    assert any("无法离桌" in text for text in base.texts(bob_leave))
    await stop_play(token)


async def test_failed_leave_refund_cancels_the_table():
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    token, _record = await single_table()
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    try:
        bob_leave = interaction(BOB)
        await cog._bridge_leave(bob_leave, token)
    finally:
        base.bank.deposit_credits = real_deposit
    record = (await tables())[token]
    assert record.get("cancelled") is True
    assert record["players"] == [ALICE, BOB]
    assert record["charged"] == [True, True]
    assert await base.balance(ALICE) == 980
    assert await base.balance(BOB) == 980
    assert any("退款失败" in text for text in base.texts(bob_leave))


async def test_full_eighth_join_auto_starts():
    await reset()
    token, handles = await layout(8)
    record = await wait_state(token, "playing")
    assert len(record["players"]) == 8
    assert record["charged"] == [True] * 8
    await assert_balances(980, ALL)
    await wait_round(token, 1)
    await stop_play(token)


async def test_expiry_below_three_refunds():
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    token, _record = await single_table()
    task = cog._bridge_tasks.pop(token, None)
    if task is not None:
        task.cancel()
    await update_table(token, expires_at=time.time())
    await cog._bridge_expire(guild, token)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000


async def test_expiry_at_least_three_auto_starts():
    await reset()
    token, handles = await layout(3)
    task = cog._bridge_tasks.pop(token, None)
    if task is not None:
        task.cancel()
    await update_table(token, expires_at=time.time())
    await cog._bridge_expire(guild, token)
    record = await wait_state(token, "playing")
    assert len(record["players"]) == 3
    await wait_round(token, 1)
    await stop_play(token)


async def test_host_early_start_at_three():
    await reset()
    token, handles = await layout(3)
    host_inter = handles[ALICE]
    await cog._bridge_start(host_inter, token)
    record = await wait_state(token, "playing")
    assert len(record["players"]) == 3
    assert any("断桥对局开始" in text for text in base.texts(host_inter))
    fields = {field.name: field.value for field in cog._bridge_messages[token].embed.fields}
    assert fields["轮数"] == "3 轮"
    assert fields["桥数"] == "4 座"
    await stop_play(token)


async def test_host_start_below_three_is_refused():
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    token, _record = await single_table()
    host_inter = interaction(ALICE)
    await cog._bridge_start(host_inter, token)
    record = (await tables())[token]
    assert record["state"] == "waiting"
    assert any("至少需要" in text for text in base.texts(host_inter))


async def test_all_start_triggers_check_season_end():
    past = time.time() - 1
    # Host trigger.
    await reset()
    token, handles = await layout(3)
    await cog.config.guild(guild).season_end.set(past)
    await cog._bridge_start(handles[ALICE], token)
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))

    # Expiry trigger with at least three players.
    await reset()
    token, handles = await layout(3)
    await cog.config.guild(guild).season_end.set(past)
    task = cog._bridge_tasks.pop(token, None)
    if task is not None:
        task.cancel()
    await update_table(token, expires_at=time.time())
    await cog._bridge_expire(guild, token)
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))

    # Eighth join trigger: the join itself refuses at the boundary.
    await reset()
    token, handles = await layout(7)
    await cog.config.guild(guild).season_end.set(past)
    heidi_inter = await join_table(HEIDI, token)
    record = (await tables())[token]
    assert len(record["players"]) == 7
    assert await base.balance(HEIDI) == 1000
    assert any("赛季结算中" in text for text in base.texts(heidi_inter))

    # The shared start function aborts and refunds under the lock.
    await reset()
    token, handles = await layout(8)
    await update_table(token, state="waiting")
    await cog.config.guild(guild).season_end.set(past)
    async with cog._lock(guild):
        started = await cog._bridge_start_locked(guild, token)
    assert started is False
    assert await tables() == {}
    await assert_balances(1000, ALL)


async def test_start_refund_failure_does_not_claim_refund():
    await reset()
    token, handles = await layout(3)
    card = cog._bridge_messages[token]
    await cog.config.guild(guild).season_end.set(time.time() - 1)
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    try:
        await cog._bridge_start(handles[ALICE], token)
    finally:
        base.bank.deposit_credits = real_deposit

    record = (await tables())[token]
    assert record.get("cancelled") is True
    assert any("查看桌卡" in text for text in base.texts(handles[ALICE]))
    assert not any("押注已退回" in text for text in base.texts(handles[ALICE]))
    assert "退还押注时遇到问题" in (card.embed.description or "")
    for uid in (ALICE, BOB, CAROL):
        await base.confirm_transfer(uid)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))


# ---------------------------------------------------------------------------
# Playing: secret picks, reveal, scoring
# ---------------------------------------------------------------------------


async def test_secret_pick_binding_rejections_and_memory_only():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE], token)
    round_ = await wait_round(token, 1)
    view = await wait_pick_view(handles[ALICE], ALICE, 1)
    alice_pick = await press_select(view, ALICE, 1)
    assert round_.choices[ALICE] == 1
    assert any("你选择了 1 号桥" in text for text in base.texts(alice_pick))

    duplicate = await press_select(view, ALICE, 2)
    assert any("已经选过了" in text for text in base.texts(duplicate))

    stale = interaction(ALICE)
    assert await cog._bridge_picked(stale, token, 2, ALICE, 1) == "本轮已结束。"
    outsider = interaction(DAVE)
    assert await cog._bridge_picked(outsider, token, 1, DAVE, 1) == "你不在这一桌。"

    record = (await tables())[token]
    for key in ("picks", "scores", "choices", "rounds"):
        assert key not in record
    card = cog._bridge_messages[token]
    assert "号桥" not in card.embed.description
    await stop_play(token)


async def test_early_reveal_collapse_and_solo_scoring():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE], token)
    round_ = await wait_round(token, 1)
    values = round_.values
    await pick(handles[ALICE], ALICE, 1, 1)
    await pick(handles[BOB], BOB, 1, 1)
    await pick(handles[CAROL], CAROL, 1, 2)
    next_round = await wait_round(token, 2, timeout=3)
    assert next_round.number == 2
    description = last_round_text()
    assert "同桥，全部坍塌" in description
    assert f"<@{CAROL}> 独得 {values[1]} 分" in description
    assert f"<@{ALICE}> 0" in description
    assert f"<@{BOB}> 0" in description
    assert f"<@{CAROL}> {values[1]}" in description
    await stop_play(token)


async def test_timeout_missing_player_scores_zero():
    await reset()
    rpsarena.BRIDGE_ROUND_TIMEOUT = 1.0
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE], token)
    await wait_round(token, 1)
    await pick(handles[ALICE], ALICE, 1, 1)
    await pick(handles[BOB], BOB, 1, 2)
    await wait_round(token, 2, timeout=4)
    description = last_round_text()
    assert f"未选：<@{CAROL}>" in description
    assert f"<@{CAROL}> 0" in description
    record = (await tables())[token]
    assert "picks" not in record
    await stop_play(token)
    rpsarena.BRIDGE_ROUND_TIMEOUT = 30.0


async def test_pick_delivery_failure_times_out_without_public_leak():
    await reset()
    rpsarena.BRIDGE_ROUND_TIMEOUT = 1.0
    token, handles = await layout(3)
    card = cog._bridge_messages[token]

    async def fail_send(*args, **kwargs):
        raise RuntimeError("delivery down")

    handles[CAROL].followup.send = fail_send
    await cog._bridge_start(handles[ALICE], token)
    await wait_round(token, 1)
    # A choice is public only after the reveal, never while the round runs.
    assert "号桥" not in (card.embed.description or "")
    await pick(handles[ALICE], ALICE, 1, 1)
    await pick(handles[BOB], BOB, 1, 2)
    await wait_round(token, 2, timeout=4)  # the 1 second deadline still resolves
    description = last_round_text()
    assert f"未选：<@{CAROL}>" in description
    assert f"<@{CAROL}> 0" in description
    record = (await tables())[token]
    assert record["state"] == "playing"  # no crash and no unexpected refund
    await assert_balances(980, (ALICE, BOB, CAROL))
    await stop_play(token)
    rpsarena.BRIDGE_ROUND_TIMEOUT = 30.0


async def test_pick_edit_failure_still_counts_without_public_leak():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE], token)
    round_ = await wait_round(token, 1)
    card = cog._bridge_messages[token]
    view = await wait_pick_view(handles[ALICE], ALICE, 1)
    select = view.children[0]
    select._values = ["1"]
    click = interaction(ALICE)

    async def fail_edit(*args, **kwargs):
        raise RuntimeError("edit down")

    click.response.edit_message = fail_edit
    try:
        await select.callback(click)
    except RuntimeError:
        pass
    assert round_.choices[ALICE] == 1  # the failed confirmation cannot drop the pick
    assert "号桥" not in (card.embed.description or "")
    await pick(handles[BOB], BOB, 1, 2)
    await pick(handles[CAROL], CAROL, 1, 3)
    await wait_round(token, 2, timeout=3)
    description = last_round_text()
    values = round_.values
    assert f"<@{ALICE}> 独得 {values[0]} 分" in description
    assert f"<@{BOB}> 独得 {values[1]} 分" in description
    assert f"<@{CAROL}> 独得 {values[2]} 分" in description
    record = (await tables())[token]
    assert record["state"] == "playing"
    await assert_balances(980, (ALICE, BOB, CAROL))
    await stop_play(token)


async def test_rematch_button_opens_a_new_table_for_an_old_player():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    final = final_cards()[-1]
    assert isinstance(final.view, rules.BridgeRematchView)
    assert [getattr(item, "label", None) for item in final.view.children] == ["再来一局"]

    outsider = interaction(DAVE)
    await base.press(final.view, "再来一局", outsider)
    assert any("只有这一桌的玩家" in text for text in base.texts(outsider))
    assert await tables() == {}

    before = await base.balance(ALICE)
    rematch = interaction(ALICE)
    await base.press(final.view, "再来一局", rematch)
    records = await tables()
    assert len(records) == 1
    new_token, record = next(iter(records.items()))
    assert record["state"] == "waiting"
    assert record["players"] == [ALICE]
    assert await base.balance(ALICE) == before - 20
    assert any("断桥桌已创建" in text for text in base.texts(rematch))
    await cog._bridge_cancel(interaction(ALICE), new_token)
    assert await tables() == {}


async def test_rematch_persistent_fallback_uses_panel_players():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    final = final_cards()[-1]
    assert any(
        field.name == "原桌玩家" and f"<@{ALICE}>" in field.value
        for field in final.embed.fields
    )
    final.view.stop()  # the per-message view timed out or was unloaded

    fallback = cog._rematch
    assert fallback.players == frozenset()
    assert fallback.is_persistent()
    assert fallback in base.bot.persistent_views
    panel_button = next(
        item for item in final.view.children if getattr(item, "label", None) == "再来一局"
    )
    fallback_button = next(
        item for item in fallback.children if getattr(item, "label", None) == "再来一局"
    )
    assert (
        panel_button.custom_id
        == fallback_button.custom_id
        == "rpsarena_bridge_rematch"
    )

    outsider = interaction(DAVE)
    outsider.message = final
    await base.press(fallback, "再来一局", outsider)
    assert any("只有这一桌的玩家" in text for text in base.texts(outsider))
    assert await tables() == {}

    before = await base.balance(ALICE)
    rematch = interaction(ALICE)
    rematch.message = final
    await base.press(fallback, "再来一局", rematch)
    records = await tables()
    assert len(records) == 1
    new_token, record = next(iter(records.items()))
    assert record["state"] == "waiting"
    assert record["players"] == [ALICE]
    assert await base.balance(ALICE) == before - 20
    await cog._bridge_cancel(interaction(ALICE), new_token)
    assert await tables() == {}


async def test_rematch_refusals():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    final = final_cards()[-1].view
    assert isinstance(final, rules.BridgeRematchView)

    # Insufficient balance after the settlement.
    await base.bank.set_balance(members[ALICE], 10)
    inter = interaction(ALICE)
    await base.press(final, "再来一局", inter)
    assert any("余额不足" in text for text in base.texts(inter))
    assert await tables() == {}
    assert await base.balance(ALICE) == 10

    # An existing table blocks a second one.
    await base.bank.set_balance(members[ALICE], 1000)
    await open_table(ALICE)
    host_inter = interaction(ALICE)
    await base.press(final, "再来一局", host_inter)
    assert any("已有断桥桌" in text for text in base.texts(host_inter))
    assert await base.balance(ALICE) == 980
    token, _record = await single_table()
    await cog._bridge_cancel(interaction(ALICE), token)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000

    # Season settlement in progress refuses a new table.
    await cog.config.guild(guild).season_end.set(int(time.time()) - 1)
    season_inter = interaction(ALICE)
    await base.press(final, "再来一局", season_inter)
    assert any("赛季结算中" in text for text in base.texts(season_inter))
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000


async def test_rematch_refused_after_panel_closed():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    final = final_cards()[-1].view
    cfg = cog.config.guild(guild)
    await cfg.channel_id.set(0)
    await cfg.message_id.set(0)
    before = await base.balance(ALICE)
    inter = interaction(ALICE)
    await base.press(final, "再来一局", inter)
    assert any("天梯尚未开启" in text for text in base.texts(inter))
    assert await tables() == {}
    assert await base.balance(ALICE) == before


async def test_three_round_game_settles_and_pays():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE], token)
    start_card = cog._bridge_messages[token]
    scores = {ALICE: 0, BOB: 0, CAROL: 0}
    for round_no in (1, 2, 3):
        round_ = await wait_round(token, round_no, timeout=5)
        values = round_.values
        await pick(handles[ALICE], ALICE, round_no, 1)
        await pick(handles[BOB], BOB, round_no, 2)
        await pick(handles[CAROL], CAROL, round_no, 3)
        scores[ALICE] += int(values[0])
        scores[BOB] += int(values[1])
        scores[CAROL] += int(values[2])

    # The paid table stays stored until the settlement panel is attempted, then
    # is dropped.
    final = await wait_final_card()

    async def table_gone():
        return not await tables()

    await wait_until(table_gone, 4.0, "table dropped after final panel")
    assert await tables() == {}
    assert len(round_cards()) == 3
    assert "断桥已结束" in (start_card.embed.description or "")
    assert "断桥结束" in final.embed.description
    assert [getattr(item, "label", None) for item in final.view.children] == ["再来一局"]
    score_list = [scores[ALICE], scores[BOB], scores[CAROL]]
    entries, fee, leftover = rules.payout_entries(
        [ALICE, BOB, CAROL], score_list, 60, [980] * 3
    )
    amounts = {ALICE: 0, BOB: 0, CAROL: 0}
    for entry in entries:
        amounts[entry["id"]] = entry["amount"]
    for member_id in (ALICE, BOB, CAROL):
        assert await base.balance(member_id) == 980 + amounts[member_id]
    assert (await base.state())["pool"] == fee + leftover
    assert (await base.state())["payouts"] == []


# ---------------------------------------------------------------------------
# Settlement: splits, ties, Elo, all-zero
# ---------------------------------------------------------------------------


async def test_payout_splits_for_three_four_five_eight():
    cases = (
        (3, 60, [3, 2, 1], [32, 21, 0], 6, 1),
        (4, 80, [4, 3, 2, 1], [50, 21, 0, 0], 8, 1),
        (5, 100, [5, 4, 3, 2, 1], [49, 27, 13, 0, 0], 10, 1),
        (8, 160, list(range(8, 0, -1)), [79, 43, 21, 0, 0, 0, 0, 0], 16, 1),
    )
    for count, total, scores, expected, fee, leftover in cases:
        amounts, actual_fee, actual_leftover = rules.settle_amounts(total, scores)
        assert amounts == expected, (count, amounts)
        assert actual_fee == fee, (count, actual_fee)
        assert actual_leftover == leftover, (count, actual_leftover)
        assert sum(amounts) + actual_leftover == total - actual_fee


async def test_ties_merge_shares_including_zero_score_groups():
    amounts, fee, leftover = rules.settle_amounts(60, [3, 3, 1])
    assert amounts == [27, 27, 0]
    assert (fee, leftover) == (6, 0)

    amounts, fee, leftover = rules.settle_amounts(100, [5, 4, 4, 1, 0])
    assert amounts == [49, 20, 20, 0, 0]
    assert (fee, leftover) == (10, 1)

    amounts, fee, leftover = rules.settle_amounts(100, [10, 0, 0, 0, 0])
    assert amounts == [49, 10, 10, 10, 10]
    assert (fee, leftover) == (10, 1)
    entries, _fee, _leftover = rules.payout_entries(
        [ALICE, BOB, CAROL, DAVE, EVE], [10, 0, 0, 0, 0], 100, [980] * 5
    )
    assert [entry["id"] for entry in entries] == [ALICE, BOB, CAROL, DAVE, EVE]
    assert [entry["amount"] for entry in entries] == [49, 10, 10, 10, 10]


async def test_settlement_commits_fee_leftover_and_absolute_ratings():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    scores = {ALICE: 3, BOB: 2, CAROL: 1}
    await cog._bridge_settle(guild, token, scores)
    data = await base.state()
    assert data["bridge_tables"] == {}
    assert data["payouts"] == []
    assert data["pool"] == 7  # 10% fee 6 + floor leftover 1
    assert await base.balance(ALICE) == 1012
    assert await base.balance(BOB) == 1001
    assert await base.balance(CAROL) == 980
    assert await base.member_conf(ALICE).rating() == 12
    assert await base.member_conf(BOB).rating() == 0
    assert await base.member_conf(CAROL).rating() == 0
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).games() == 1
        assert await base.member_conf(member_id).wins() == 0
        assert await base.member_conf(member_id).losses() == 0
        assert await base.member_conf(member_id).season() == 0


async def test_settlement_replays_absolute_elo_over_existing_rps_stats():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    cfg = cog.config.guild(guild)
    await cfg.season.set(2)
    stats = {
        ALICE: (120, 5, 3, 2),
        BOB: (80, 3, 1, 2),
        CAROL: (40, 2, 1, 1),
    }
    for member_id, (rating, games, wins, losses) in stats.items():
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(rating)
        await member_cfg.games.set(games)
        await member_cfg.wins.set(wins)
        await member_cfg.losses.set(losses)
        await member_cfg.season.set(2)
        # The seeded stats are this season's, so they carry today's day mark.
        await member_cfg.stat_day.set(rpsarena._beijing_day(time.time()))
    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    assert await tables() == {}
    # Absolute Elo from the existing season ratings, not a relative bump.
    assert await base.member_conf(ALICE).rating() == 130
    assert await base.member_conf(BOB).rating() == 80
    assert await base.member_conf(CAROL).rating() == 30
    # Games increment from the existing count; wins and losses are untouched.
    assert await base.member_conf(ALICE).games() == 6
    assert await base.member_conf(BOB).games() == 4
    assert await base.member_conf(CAROL).games() == 3
    for member_id, (_rating, _games, wins, losses) in stats.items():
        assert await base.member_conf(member_id).wins() == wins
        assert await base.member_conf(member_id).losses() == losses
        assert await base.member_conf(member_id).season() == 2
    data = await base.state()
    assert data["season"] == 2
    assert data["payouts"] == []
    assert data["pool"] == 7  # 10% fee 6 + floor leftover 1
    assert await base.balance(ALICE) == 1012
    assert await base.balance(BOB) == 1001
    assert await base.balance(CAROL) == 980


async def test_first_bridge_of_season_resets_old_wins_and_losses():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(1)
    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(100)
        await member_cfg.games.set(5)
        await member_cfg.wins.set(3)
        await member_cfg.losses.set(2)
        await member_cfg.season.set(0)

    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})

    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        assert await member_cfg.season() == 1
        assert await member_cfg.games() == 1
        assert await member_cfg.wins() == 0
        assert await member_cfg.losses() == 0
    assert await base.member_conf(ALICE).rating() == 12
    assert await base.member_conf(BOB).rating() == 0
    assert await base.member_conf(CAROL).rating() == 0


async def test_bridge_commit_cuts_yesterday_counters():
    # 结算落地前赛季号不动，昨天的绝对快照不得在今天复活成当日战绩：
    # 提交时把旧日计数器清零，这一桌按当日第一局落账。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    yesterday = rpsarena._beijing_day(time.time()) - 1
    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(100)
        await member_cfg.games.set(5)
        await member_cfg.wins.set(3)
        await member_cfg.losses.set(2)
        await member_cfg.season.set(2)
        await member_cfg.stat_day.set(yesterday)

    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})

    today = rpsarena._beijing_day(time.time())
    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        assert await member_cfg.season() == 2
        assert await member_cfg.games() == 1
        assert await member_cfg.wins() == 0
        assert await member_cfg.losses() == 0
        assert await member_cfg.stat_day() == today


async def test_day_cut_retry_replays_trimmed_rows():
    # 首次提交在日切裁剪并写完成员记录之后、落账写入之前被杀，重试时成员记录已是
    # "今天写过"：必须回放持久化到 verdict 里的裁剪行，而不是把昨日快照复活成当日
    # 绝对战绩。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    yesterday = rpsarena._beijing_day(time.time()) - 1
    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(100)
        await member_cfg.games.set(5)
        await member_cfg.wins.set(3)
        await member_cfg.losses.set(2)
        await member_cfg.season.set(2)
        await member_cfg.stat_day.set(yesterday)

    real_guild = cog.config.guild
    cog.config.guild = lambda target: NoCommitWrite(real_guild(target))
    try:
        await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    except RuntimeError:
        pass
    else:
        raise AssertionError("the interrupted commit must raise")
    finally:
        cog.config.guild = real_guild

    # The first pass cut the counters, stamped today and wrote every seat; the
    # commit write never landed, so the table is still uncommitted and owes
    # its fee and payout rows.
    today = rpsarena._beijing_day(time.time())
    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        assert await member_cfg.games() == 1
        assert await member_cfg.wins() == 0
        assert await member_cfg.losses() == 0
        assert await member_cfg.stat_day() == today
    record = (await tables())[token]
    assert not record.get("committed")
    assert record["verdict"]["ratings"][str(ALICE)]["games"] == 1
    assert (await base.state())["payouts"] == []

    await cog._bridge_recover_guild(guild)
    # Recovery replayed the persisted trimmed rows: still today's 1 game, and
    # the commit write landed exactly once.
    for member_id in (ALICE, BOB, CAROL):
        member_cfg = base.member_conf(member_id)
        assert await member_cfg.games() == 1
        assert await member_cfg.wins() == 0
        assert await member_cfg.losses() == 0
        assert await member_cfg.stat_day() == today
    assert await tables() == {}
    data = await base.state()
    assert data["payouts"] == []
    assert data["pool"] == 7  # fee and leftover landed once
    assert await base.balance(ALICE) == 980 + 32
    assert await base.balance(BOB) == 980 + 21
    assert await base.balance(CAROL) == 980


async def test_cross_midnight_result_stays_out_of_closing_ranking():
    # 零点后才出结果的一桌算新赛季的数据：积分从 0 分起算、盖上新赛季的赛季号；
    # 收尾赛季的奖池排名按边界前的快照，本桌的 Elo 与计数器都不参与昨日结算
    # 排行；从未参赛的玩家也不会因为跨零点一桌被"收编"进收尾排名。
    token, _record = await fabricate([ALICE, BOB, CAROL], stake=200)
    await cog.config.guild(guild).season.set(2)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 30)
    yesterday = rpsarena._beijing_day(time.time()) - 1
    for member_id, rating, games in ((ALICE, 120, 11), (BOB, 100, 5)):
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(rating)
        await member_cfg.games.set(games)
        await member_cfg.wins.set(0)
        await member_cfg.losses.set(0)
        await member_cfg.season.set(2)
        await member_cfg.stat_day.set(yesterday)
    # CAROL 从未参赛（season=0、stat_day=0），这桌是她唯一的一局。

    await cog._bridge_settle(guild, token, {BOB: 3, CAROL: 2, ALICE: 1})

    # The table is the next season's first game for every seat, rated from the
    # starting ratings: BOB scored most, ALICE least. The season number itself
    # waits for the settlement.
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).season() == 3
        assert await base.member_conf(member_id).games() == 1
    assert await base.member_conf(BOB).rating() == 12
    assert await base.member_conf(CAROL).rating() == 0
    assert await base.member_conf(ALICE).rating() == 0
    # The closing ranking works from the pre-boundary snapshots; CAROL's own
    # empty-season stamp is photographed with her.
    final = (await base.state()).get("season_final") or {}
    assert final.get(str(ALICE), {}).get("rating") == 120
    assert final.get(str(BOB), {}).get("rating") == 100
    assert final.get(str(ALICE), {}).get("games") == 11
    assert final.get(str(CAROL), {}).get("season") == 0

    # The settlement pays instantly, so the closing ranking is asserted on an
    # unpaid ledger: failing deposits keep the payout entries for the retry.
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    try:
        assert await cog._settle_season(guild) is True
    finally:
        base.bank.deposit_credits = real_deposit
    data = await base.state()
    assert data["season"] == 3
    assert data.get("season_final") == {}
    payouts = data["payouts"]
    # ALICE ranks first on the snapshot (120), BOB second (100) — the Elo gain
    # from the cross-midnight table is not counted for the closing season.
    # CAROL never played before midnight: her snapshot keeps her out even
    # though the table itself gave her a first game.
    assert [entry["id"] for entry in payouts] == [ALICE, BOB]

    # The settled season is the one the table was stamped for: the board and
    # the profile page keep the cross-midnight table.
    rows = rpsarena._standings(await cog.config.all_members(guild), 3)
    assert [(row[0], row[1], row[4]) for row in rows] == [
        (BOB, 12, 1),
        (ALICE, 0, 1),
        (CAROL, 0, 1),
    ]
    text = await cog._record_text(guild, members[BOB])
    assert "本赛季积分 12 分（青铜），1 局 0 胜 0 负。" in text
    text = await cog._record_text(guild, members[CAROL])
    assert "本赛季积分 0 分（青铜），1 局 0 胜 0 负。" in text

    # The next table of the new season continues from it instead of starting
    # over: BOB is rated from the 12 the cross-midnight table gave him, and a
    # reset record would have left him at 0.
    await base.confirm_transfer(ALICE, False)
    await base.confirm_transfer(BOB, False)
    second = {**_record, "token": "second"}
    await cog.config.guild(guild).bridge_tables.set({"second": second})
    await cog._bridge_settle(guild, "second", {ALICE: 3, BOB: 2, CAROL: 1})
    assert await tables() == {}
    assert rules.elo_ratings([0, 12, 0], [3, 2, 1]) == [12, 12, 0]
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).season() == 3
        assert await base.member_conf(member_id).games() == 2
    assert await base.member_conf(BOB).rating() == 12
    assert await base.member_conf(ALICE).rating() == 12
    assert await base.member_conf(CAROL).rating() == 0


async def test_cross_midnight_retry_photographs_the_pre_table_record():
    # 零点后才出结果的一桌在写成员键中途被打断，次日才恢复提交：成绩单上的赛季号和
    # 日号决定归属，这桌仍是新赛季的首局、记在出结果那天；同桌每个人的收尾赛季
    # 快照都必须是赛前记录，不能因为中断前写到谁而口径不一。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    today = rpsarena._beijing_day(time.time())
    await seed_ladder(((ALICE, 120, 11), (BOB, 100, 5)), 2, today)
    # The boundary has passed; the settlement is waiting for this table.
    await cog.config.guild(guild).season_end.set(int(time.time()) - 30)
    # Rated as the new season's first game for every seat: BOB scored most.
    expected = rules.elo_ratings([rpsarena.START_RATING] * 3, [1, 3, 2])
    assert expected == [0, 12, 0]

    await settle_interrupted(token, BOB, {BOB: 3, CAROL: 2, ALICE: 1})

    # ALICE was written as the new season's first game; BOB and CAROL were not
    # written at all. The verdict carries both stamps.
    assert await ladder_record(ALICE) == (0, 1, 0, 0, 3, today)
    assert await ladder_record(BOB) == (100, 5, 0, 0, 2, today)
    record = (await tables())[token]
    assert record["verdict"]["season"] == 3
    assert record["verdict"]["day"] == today
    assert not record.get("committed")

    # Recovery lands the next day.
    real_time = time.time
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    time.time = lambda: real_time() + 86400
    try:
        await cog._bridge_recover_guild(guild)
        assert await tables() == {}
        # One rule for the whole table: every seat is photographed on the
        # record it had before the table, ALICE's interrupted write included.
        final = (await base.state()).get("season_final") or {}
        assert final[str(ALICE)] == {
            "rating": 120,
            "games": 11,
            "wins": 0,
            "losses": 0,
            "season": 2,
        }
        assert final[str(BOB)] == {
            "rating": 100,
            "games": 5,
            "wins": 0,
            "losses": 0,
            "season": 2,
        }
        assert final[str(CAROL)]["season"] == 0
        assert final[str(CAROL)]["games"] == 0
        # The table stays the new season's first game and stays on the day it
        # was decided, although the commit landed a day later.
        for member_id, rating in zip((ALICE, BOB, CAROL), expected):
            assert await ladder_record(member_id) == (rating, 1, 0, 0, 3, today)

        # The settlement pays instantly, so the closing ranking is asserted on
        # an unpaid ledger.
        base.bank.deposit_credits = deposit
        assert await cog._settle_season(guild) is True
    finally:
        time.time = real_time
        base.bank.deposit_credits = real_deposit
    data = await base.state()
    assert data["season"] == 3
    assert data.get("season_final") == {}
    assert [entry["id"] for entry in data["payouts"]] == [ALICE, BOB]
    rows = rpsarena._standings(await cog.config.all_members(guild), 3)
    assert [(row[0], row[1], row[4]) for row in rows] == [
        (BOB, 12, 1),
        (ALICE, 0, 1),
        (CAROL, 0, 1),
    ]


async def test_table_decided_before_midnight_keeps_its_season_when_committed_late():
    # 午夜前出了结果、写成员键中途被打断，次日才恢复提交：归属在出结果时冻结，这桌
    # 仍算午夜前那个赛季、记在出结果那天，不会因为落账晚了就改判成新赛季首局。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    today = rpsarena._beijing_day(time.time())
    await seed_ladder(((ALICE, 120, 11), (BOB, 100, 5)), 2, today)
    await cog.config.guild(guild).pool.set(1000)
    # The boundary is still an hour away when the table is settled.
    await cog.config.guild(guild).season_end.set(int(time.time()) + 3600)
    # Rated on the closing season's records: BOB scored most and overtakes ALICE.
    expected = rules.elo_ratings([120, 100, 0], [1, 3, 2])
    assert expected == [106, 111, 4]

    await settle_interrupted(token, BOB, {BOB: 3, CAROL: 2, ALICE: 1})

    # ALICE was written on the closing season's ratings; BOB and CAROL were
    # not written at all.
    assert await ladder_record(ALICE) == (106, 12, 0, 0, 2, today)
    assert await ladder_record(BOB) == (100, 5, 0, 0, 2, today)
    record = (await tables())[token]
    assert record["verdict"]["season"] == 2
    assert record["verdict"]["day"] == today
    assert not record.get("committed")

    # Recovery lands the next day, after the boundary.
    real_time = time.time
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    time.time = lambda: real_time() + 86400
    try:
        await cog._bridge_recover_guild(guild)
        assert await tables() == {}
        # No snapshot was taken: the table counts in the season it was decided
        # in, so the closing ranking ranks it together with that season's
        # records. Every seat keeps the day the table was decided on.
        assert (await base.state()).get("season_final") == {}
        for member_id, rating, games in zip((ALICE, BOB, CAROL), expected, (12, 6, 1)):
            assert await ladder_record(member_id) == (rating, games, 0, 0, 2, today)

        # The settlement pays instantly, so the closing ranking is asserted on
        # an unpaid ledger.
        base.bank.deposit_credits = deposit
        assert await cog._settle_season(guild) is True
    finally:
        time.time = real_time
        base.bank.deposit_credits = real_deposit
    data = await base.state()
    assert data["season"] == 3
    # The closing ranking counts the table: BOB's 111 took first place from
    # ALICE's 106, and CAROL's first game is ranked with them.
    payouts = [
        (entry["id"], entry["rank"], entry["amount"]) for entry in data["payouts"]
    ]
    assert payouts == [(BOB, 1, 251), (ALICE, 2, 181), (CAROL, 3, 140)]


async def test_committed_table_retried_after_midnight_only_pays():
    # 成员记录已写完、只欠奖金的一桌在午夜后被重试（这里是赛季计时器；重载恢复和
    # 管理员关闭天梯走同一个入口）：不得重新落账——积分、局数、赛季号、日号都停在
    # 第一次落账的结果，也不补收尾赛季快照，只把奖金发出去，且只发一次。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    today = rpsarena._beijing_day(time.time())
    await seed_ladder(((ALICE, 130, 12), (BOB, 100, 5)), 2, today)
    await cog.config.guild(guild).season_end.set(int(time.time()) + 3600)

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    real_deposit = base.bank.deposit_credits
    base.bank.deposit_credits = deposit
    try:
        await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    finally:
        base.bank.deposit_credits = real_deposit

    # Every member value landed before the boundary; only the payout is owed.
    assert rules.elo_ratings([130, 100, 0], [3, 2, 1]) == [139, 99, 0]
    landed = {
        ALICE: (139, 13, 0, 0, 2, today),
        BOB: (99, 6, 0, 0, 2, today),
        CAROL: (0, 1, 0, 0, 2, today),
    }
    for member_id, expected in landed.items():
        assert await ladder_record(member_id) == expected
    record = (await tables())[token]
    assert record["committed"] is True
    assert (await base.state()).get("season_final") == {}
    owed = {entry["id"]: entry["amount"] for entry in (await base.state())["payouts"]}
    assert owed == {ALICE: 32, BOB: 21}

    # Midnight passes before the season timer retries the payout.
    await cog.config.guild(guild).season_end.set(int(time.time()) - 30)
    await base.confirm_transfer(ALICE, False)
    await base.confirm_transfer(BOB, False)
    await cog._bridge_tick_recover(guild)
    assert await tables() == {}
    for member_id, expected in landed.items():
        assert await ladder_record(member_id) == expected
    data = await base.state()
    assert data.get("season_final") == {}
    assert data["payouts"] == []
    # The prize moved exactly once.
    assert await base.balance(ALICE) == 980 + 32
    assert await base.balance(BOB) == 980 + 21
    assert await base.balance(CAROL) == 980


async def test_committed_old_table_retried_after_midnight_only_pays():
    # 升级前落账完成、只欠奖金的桌（成绩单没有戳）在午夜后被重试：同样不得重新落账。
    # 旧成绩单落账时才看钟，重放的话会被时钟改判到新赛季；已落账的桌只补发奖金。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    today = rpsarena._beijing_day(time.time())
    await seed_ladder(((ALICE, 120, 11), (BOB, 100, 5)), 2, today)
    await cog.config.guild(guild).season_end.set(int(time.time()) + 3600)
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 2,
        "ratings": {
            str(ALICE): {"rating": 108, "games": 12},
            str(BOB): {"rating": 112, "games": 6},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [
            {"id": BOB, "rank": 1, "amount": 32, "before": 980, "code": ""},
            {"id": CAROL, "rank": 2, "amount": 21, "before": 980, "code": ""},
        ],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
        "at": time.time(),
    }
    await update_table(
        token, state="settled", verdict=verdict, text="断桥结束。", committed=False
    )
    landed = {
        ALICE: (108, 12, 0, 0, 2, today),
        BOB: (112, 6, 0, 0, 2, today),
        CAROL: (0, 1, 0, 0, 2, today),
    }

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    real_deposit = base.bank.deposit_credits
    base.bank.deposit_credits = deposit
    try:
        await cog._bridge_recover_guild(guild)
    finally:
        base.bank.deposit_credits = real_deposit
    # Before midnight the old verdict is committed as rated; the payout is owed.
    assert (await tables())[token]["committed"] is True
    for member_id, expected in landed.items():
        assert await ladder_record(member_id) == expected

    # Midnight passes before the season timer retries the payout.
    await cog.config.guild(guild).season_end.set(int(time.time()) - 30)
    await base.confirm_transfer(BOB, False)
    await base.confirm_transfer(CAROL, False)
    await cog._bridge_tick_recover(guild)
    assert await tables() == {}
    for member_id, expected in landed.items():
        assert await ladder_record(member_id) == expected
    data = await base.state()
    assert data.get("season_final") == {}
    assert data["payouts"] == []
    assert await base.balance(BOB) == 980 + 32
    assert await base.balance(CAROL) == 980 + 21
    assert await base.balance(ALICE) == 980


async def test_old_verdict_crossing_midnight_lands_in_the_new_season():
    # 升级前留下的成绩单没有赛季号和日号这两个戳（也没存赛前记录）：落账时才退回
    # 看钟，跨零点提交照样落进新赛季，积分无从重算就停在起步分、只数局；收尾赛季
    # 快照退回取成员当前记录。
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog.config.guild(guild).season.set(2)
    await cog.config.guild(guild).season_end.set(int(time.time()) - 30)
    yesterday = rpsarena._beijing_day(time.time()) - 1
    for member_id, rating, games in ((ALICE, 120, 11), (BOB, 100, 5)):
        member_cfg = base.member_conf(member_id)
        await member_cfg.rating.set(rating)
        await member_cfg.games.set(games)
        await member_cfg.season.set(2)
        await member_cfg.stat_day.set(yesterday)
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 2,
        "ratings": {
            str(ALICE): {"rating": 108, "games": 12},
            str(BOB): {"rating": 112, "games": 6},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [
            {"id": BOB, "rank": 1, "amount": 32, "before": 980, "code": ""},
        ],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token,
        state="settled",
        verdict=verdict,
        text="断桥结束。",
        committed=False,
    )
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).season() == 3
        assert await base.member_conf(member_id).rating() == 0
        assert await base.member_conf(member_id).games() == 1
    final = (await base.state()).get("season_final") or {}
    assert final[str(ALICE)]["rating"] == 120
    assert final[str(ALICE)]["games"] == 11
    assert final[str(BOB)]["rating"] == 100
    assert final[str(BOB)]["games"] == 5


async def test_payout_cap_note_is_written_to_the_card():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    card = base.FakeMessage(base.MESSAGE_ID + 20)
    cog._bridge_messages[token] = card
    await base.bank.set_max_balance(1005, guild)

    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})

    final = final_cards()[-1]
    assert "余额达到上限" in final.embed.description
    assert "32 credits 已退回奖池" in final.embed.description
    assert "断桥已结束" in (card.embed.description or "")
    assert await base.balance(ALICE) == 980
    assert await base.balance(BOB) == 1001
    assert (await base.state())["pool"] == 39


async def test_final_panel_send_failure_falls_back_to_card_text():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    card = base.FakeMessage(base.MESSAGE_ID + 21)
    cog._bridge_messages[token] = card
    real_send = channel.send

    async def fail_send(*args, **kwargs):
        raise RuntimeError("send down")

    channel.send = fail_send
    try:
        await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    finally:
        channel.send = real_send
    assert final_cards() == []
    assert await tables() == {}
    assert await base.balance(ALICE) == 1012
    assert "断桥结束" in (card.embed.description or "")
    assert "断桥已结束，结算见下方" not in (card.embed.description or "")
    assert not any(
        isinstance(view, rules.BridgeRematchView) and not view.is_finished()
        for view in cog._temp_views
    )


async def test_five_player_split_games_increment_and_elo():
    players = [ALICE, BOB, CAROL, DAVE, EVE]
    token, _record = await fabricate(players)
    scores = {player_id: 5 - index for index, player_id in enumerate(players)}
    await cog._bridge_settle(guild, token, scores)
    data = await base.state()
    assert data["bridge_tables"] == {}
    assert data["pool"] == 11  # fee 10 + leftover 1
    assert await base.balance(ALICE) == 980 + 49
    assert await base.balance(BOB) == 980 + 27
    assert await base.balance(CAROL) == 980 + 13
    assert await base.balance(DAVE) == 980
    assert await base.balance(EVE) == 980
    assert await base.member_conf(ALICE).rating() == 16
    assert await base.member_conf(BOB).rating() == 8
    assert await base.member_conf(CAROL).rating() == 0
    assert await base.member_conf(DAVE).rating() == 0  # floor at zero
    assert await base.member_conf(EVE).rating() == 0
    for member_id in players:
        assert await base.member_conf(member_id).games() == 1
        assert await base.member_conf(member_id).wins() == 0
        assert await base.member_conf(member_id).losses() == 0


async def test_elo_k_factor_ties_and_floor():
    assert rules.elo_ratings([0, 0, 0], [3, 2, 1]) == [12, 0, 0]
    assert rules.elo_ratings([0, 0, 0], [1, 1, 1]) == [0, 0, 0]
    assert rules.elo_ratings([0] * 4, [4, 3, 2, 1])[0] == 14
    assert rules.elo_ratings([0] * 5, [5, 4, 3, 2, 1])[0] == 16
    assert rules.elo_ratings([0] * 6, list(range(6, 0, -1)))[0] == 18
    assert rules.elo_ratings([0] * 7, list(range(7, 0, -1)))[0] == 20
    assert rules.elo_ratings([0] * 8, list(range(8, 0, -1)))[0] == 22
    assert rules.elo_ratings([0, 0, 0], [1, 2, 3]) == [0, 0, 12]
    # A tie between equal ratings moves nobody.
    assert rules.elo_ratings([50, 50], [1, 1]) == [50, 50]


async def test_all_zero_refunds_without_fee_rating_or_games():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog._bridge_settle(guild, token, {ALICE: 0, BOB: 0, CAROL: 0})
    data = await base.state()
    assert data["bridge_tables"] == {}
    assert data["payouts"] == []
    assert data["pool"] == 0
    for member_id in (ALICE, BOB, CAROL):
        assert await base.balance(member_id) == 1000
        assert await base.member_conf(member_id).rating() == 0
        assert await base.member_conf(member_id).games() == 0


async def test_uncharged_seat_aborts_start_and_settlement():
    # A table with one seat that was never charged must not start.
    token, _record = await fabricate(
        [ALICE, BOB, CAROL],
        state="waiting",
        balances={BOB: 1000},
        charged=[True, False, True],
    )
    host_inter = interaction(ALICE)
    await cog._bridge_start(host_inter, token)
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))
    assert any("断桥未能开始" in text for text in base.texts(host_inter))
    assert not any("赛季结算中" in text for text in base.texts(host_inter))
    data = await base.state()
    assert data["payouts"] == []
    assert data["pool"] == 0
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).rating() == 0
        assert await base.member_conf(member_id).games() == 0

    # A refund intent left after a crash also blocks the pot until reconciled.
    token, _record = await fabricate(
        [ALICE, BOB, CAROL],
        state="waiting",
        charged=[True, True, True],
        refunding=[False, True, False],
    )
    host_inter = interaction(ALICE)
    await cog._bridge_start(host_inter, token)
    await base.confirm_transfer(BOB)
    await cog._bridge_tick_recover(guild)
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))

    # The same broken table must not create payouts or games at settlement.
    token, _record = await fabricate(
        [ALICE, BOB, CAROL],
        state="playing",
        balances={BOB: 1000},
        charged=[True, False, True],
    )
    await cog._bridge_settle(guild, token, {ALICE: 3, BOB: 2, CAROL: 1})
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))
    data = await base.state()
    assert data["payouts"] == []
    assert data["pool"] == 0
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).rating() == 0
        assert await base.member_conf(member_id).games() == 0


# ---------------------------------------------------------------------------
# Recovery, retries and money safety
# ---------------------------------------------------------------------------


async def test_recovery_refunds_waiting_playing_and_cancelled():
    # A waiting table refunds every seat.
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    await cog._bridge_recover_guild(guild)  # no table left, nothing pays twice
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    token, _record = await fabricate([ALICE, BOB, CAROL])
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))
    for member_id in (ALICE, BOB, CAROL):
        assert await base.member_conf(member_id).games() == 0

    # A cancelled table with a failed refund keeps its record until a retry.
    await fabricate(
        [ALICE, BOB],
        state="waiting",
        cancelled=True,
        text="断桥因重启取消，押注已退回。",
    )
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    try:
        await cog._bridge_recover_guild(guild)
    finally:
        base.bank.deposit_credits = real_deposit
    assert len(await tables()) == 1
    record = next(iter((await tables()).values()))
    assert record.get("cancelled") is True
    assert await base.balance(ALICE) == 980
    assert await base.balance(BOB) == 980
    await base.confirm_transfer(ALICE)
    await base.confirm_transfer(BOB)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000


async def test_recovery_finishes_verdict_and_never_doubles():
    await fabricate([ALICE, BOB, CAROL])
    token = "fabricated"
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 0,
        "ratings": {
            str(ALICE): {"rating": 12, "games": 1},
            str(BOB): {"rating": 0, "games": 1},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [
            {"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""},
            {"id": BOB, "rank": 2, "amount": 21, "before": 980, "code": ""},
        ],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token,
        state="settled",
        verdict=verdict,
        text="断桥结束。",
        committed=False,
    )
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    data = await base.state()
    assert data["payouts"] == []
    assert data["pool"] == 7
    assert await base.balance(ALICE) == 1012
    assert await base.balance(BOB) == 1001
    final = final_cards()[-1]
    assert isinstance(final.view, rules.BridgeRematchView)
    assert final.view.players == frozenset({ALICE, BOB, CAROL})
    assert "断桥结束" in (final.embed.description or "")
    for member_id, rating in ((ALICE, 12), (BOB, 0), (CAROL, 0)):
        assert await base.member_conf(member_id).rating() == rating
        assert await base.member_conf(member_id).games() == 1
        assert await base.member_conf(member_id).season() == 0

    # A second recovery finds no table and pays nothing twice.
    await cog._bridge_recover_guild(guild)
    assert await base.balance(ALICE) == 1012
    assert await base.balance(BOB) == 1001
    assert (await base.state())["pool"] == 7
    assert len(final_cards()) == 1


async def test_recovery_delivers_a_paid_table_whose_delivery_was_lost():
    token, _record = await fabricate([ALICE, BOB, CAROL])
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 0,
        "ratings": {
            str(ALICE): {"rating": 12, "games": 1},
            str(BOB): {"rating": 0, "games": 1},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [
            {"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""},
            {"id": BOB, "rank": 2, "amount": 21, "before": 980, "code": ""},
        ],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token, state="settled", verdict=verdict, text="断桥结束。", committed=True
    )
    cfg = cog.config.guild(guild)
    await cfg.pool.set(7)
    await base.bank.set_balance(members[ALICE], 1012)
    await base.bank.set_balance(members[BOB], 1001)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert len(final_cards()) == 1
    assert isinstance(final_cards()[0].view, rules.BridgeRematchView)
    assert await base.balance(ALICE) == 1012
    assert await base.balance(BOB) == 1001
    assert (await base.state())["payouts"] == []


async def test_settled_payout_retry_pays_current_ledger_once():
    await fabricate([ALICE, BOB, CAROL])
    token = "fabricated"
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 0,
        "ratings": {
            str(ALICE): {"rating": 12, "games": 1},
            str(BOB): {"rating": 0, "games": 1},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [
            {"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""},
            {"id": BOB, "rank": 2, "amount": 21, "before": 980, "code": ""},
        ],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token,
        state="settled",
        verdict=verdict,
        text="断桥结束。",
        committed=True,
    )
    cfg = cog.config.guild(guild)
    await cfg.pool.set(7)  # a committed table already paid its fee
    await cfg.payouts.set(
        [
            {"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""},
            {"id": BOB, "rank": 2, "amount": 21, "before": 980, "code": ""},
        ]
    )
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        if member.id == BOB:
            raise RuntimeError("deposit down")
        return await real_deposit(member, amount)

    base.bank.deposit_credits = deposit
    try:
        await cog._bridge_recover_guild(guild)
    finally:
        base.bank.deposit_credits = real_deposit
    assert len(await tables()) == 1
    assert await base.balance(ALICE) == 1012  # only Alice's row paid once
    assert await base.balance(BOB) == 980
    payouts = (await base.state())["payouts"]
    assert [entry["id"] for entry in payouts] == [BOB]

    await base.confirm_transfer(BOB)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1012
    assert await base.balance(BOB) == 1001
    assert (await base.state())["payouts"] == []
    assert (await base.state())["pool"] == 7
    await cog._bridge_recover_guild(guild)
    assert await base.balance(BOB) == 1001


async def test_join_uncertain_charge_cancels_until_confirmed():
    await reset()
    await open_table(ALICE)
    token, _record = await single_table()
    real_withdraw = base.bank.withdraw_credits

    async def withdraw(member, amount):
        if member.id == BOB:
            await real_withdraw(member, amount)
            raise RuntimeError("gateway failed after the withdrawal")
        return await real_withdraw(member, amount)

    base.bank.withdraw_credits = withdraw
    try:
        bob_inter = await join_table(BOB, token)
    finally:
        base.bank.withdraw_credits = real_withdraw
    record = (await tables())[token]
    assert record["cancelled"] and record["taking"] == [False, True]
    assert await base.balance(BOB) == 980
    assert await base.balance(ALICE) == 1000
    assert any("已取消" in text for text in base.texts(bob_inter))
    await cog._bridge_tick_recover(guild)
    assert await base.balance(BOB) == 980
    await base.confirm_transfer(BOB, True)
    await cog._bridge_tick_recover(guild)
    assert not await tables() and await base.balance(BOB) == 1000


async def uncertain_join_card():
    await reset()
    await open_table(ALICE)
    token, _record = await single_table()
    card = cog._bridge_messages[token]
    real_withdraw = base.bank.withdraw_credits

    async def withdraw(member, amount):
        if member.id == BOB:
            await real_withdraw(member, amount)
            raise RuntimeError("gateway failed after the withdrawal")
        return await real_withdraw(member, amount)

    base.bank.withdraw_credits = withdraw
    try:
        await join_table(BOB, token)
    finally:
        base.bank.withdraw_credits = real_withdraw
    assert "扣款待核对" in (card.embed.description or "")
    await base.confirm_transfer(BOB, True)
    return card


async def test_tick_recovery_clears_pending_charge_text():
    card = await uncertain_join_card()
    await cog._bridge_tick_recover(guild)
    assert await tables() == {}
    assert "扣款待核对" not in (card.embed.description or "")
    assert "账款已结清" in (card.embed.description or "")


async def test_restart_recovery_clears_pending_charge_text():
    card = await uncertain_join_card()
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert "扣款待核对" not in (card.embed.description or "")
    assert "账款已结清" in (card.embed.description or "")


async def test_join_charge_and_seat_refund_failure_cancels_everything():
    await reset()
    await open_table(ALICE)
    token, _record = await single_table()
    real_withdraw = base.bank.withdraw_credits

    async def withdraw(member, amount):
        if member.id == BOB:
            await real_withdraw(member, amount)
            raise RuntimeError("gateway failed")
        return await real_withdraw(member, amount)

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.withdraw_credits = withdraw
    base.bank.deposit_credits = deposit
    try:
        bob_inter = await join_table(BOB, token)
    finally:
        base.bank.withdraw_credits = real_withdraw
        base.bank.deposit_credits = real_deposit

    record = (await tables())[token]
    assert record.get("cancelled") is True
    assert record["players"] == [ALICE, BOB]
    assert await base.balance(ALICE) == 980
    assert await base.balance(BOB) == 980
    assert any("已取消" in text for text in base.texts(bob_inter))
    await base.confirm_transfer(ALICE)
    await base.confirm_transfer(BOB, True)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000


async def test_open_charge_failure_clears_after_confirmation():
    await reset()
    real_withdraw = base.bank.withdraw_credits

    async def withdraw(member, amount):
        raise RuntimeError("withdrawal down")

    base.bank.withdraw_credits = withdraw
    try:
        inter = await open_table(ALICE)
    finally:
        base.bank.withdraw_credits = real_withdraw
    await base.confirm_transfer(ALICE)
    await cog._bridge_tick_recover(guild)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert any("扣款失败" in text for text in base.texts(inter))


# ---------------------------------------------------------------------------
# Season and panel gates
# ---------------------------------------------------------------------------


async def test_season_open_and_close_gates_include_bridge():
    await reset()
    await open_table(ALICE)
    assert await cog._settle_season(guild, force=True) is False
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    try:
        await cog._open(ctx)
    except base.commands.UserFeedbackCheckFailure as exc:
        assert "断桥" in str(exc) or "未结算" in str(exc)
    else:
        raise AssertionError("_open accepted a bridge table")

    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    await cog._close(ctx)
    data = await base.state()
    assert data["bridge_tables"] == {}
    assert data["channel_id"] == 0
    assert data["message_id"] == 0
    assert panel.deleted is True
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000


async def test_close_refunds_a_cancelled_table():
    await reset()
    await open_table(ALICE)
    await join_table(BOB)
    token, _record = await single_table()
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    try:
        cancel_inter = interaction(ALICE)
        await cog._bridge_cancel(cancel_inter, token)
    finally:
        base.bank.deposit_credits = real_deposit
    record = (await tables())[token]
    assert record.get("cancelled") is True
    assert record["charged"] == [True, True]

    await base.confirm_transfer(ALICE)
    await base.confirm_transfer(BOB)
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    await cog._close(ctx)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert (await base.state())["message_id"] == 0


async def test_close_refuses_while_payout_fails_then_retries():
    await reset()
    token, _record = await fabricate([ALICE, BOB, CAROL])
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 0,
        "ratings": {
            str(ALICE): {"rating": 12, "games": 1},
            str(BOB): {"rating": 0, "games": 1},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [{"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""}],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token, state="settled", verdict=verdict, text="断桥结束。", committed=False
    )
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    try:
        try:
            await cog._close(ctx)
        except base.commands.UserFeedbackCheckFailure:
            pass
        else:
            raise AssertionError("_close accepted a failed payout")
    finally:
        base.bank.deposit_credits = real_deposit
    assert len(await tables()) == 1
    assert (await base.state())["message_id"] != 0
    await base.confirm_transfer(ALICE)
    await cog._bridge_recover_guild(guild)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1012
    assert isinstance(final_cards()[-1].view, rules.BridgeRematchView)


async def test_close_finishes_a_settled_table_with_final_panel():
    await reset()
    token, _record = await fabricate([ALICE, BOB, CAROL])
    card = base.FakeMessage(base.MESSAGE_ID + 22)
    cog._bridge_messages[token] = card
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 0,
        "ratings": {
            str(ALICE): {"rating": 12, "games": 1},
            str(BOB): {"rating": 0, "games": 1},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [{"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""}],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token, state="settled", verdict=verdict, text="断桥结束。", committed=False
    )
    ctx = base.FakeCtx(guild, channel, members[ALICE])
    await cog._close(ctx)
    assert await tables() == {}
    data = await base.state()
    assert data["channel_id"] == 0
    assert data["message_id"] == 0
    assert await base.balance(ALICE) == 1012
    final = final_cards()[-1]
    assert isinstance(final.view, rules.BridgeRematchView)
    assert final.view.players == frozenset({ALICE, BOB, CAROL})
    assert "断桥已结束，结算见下方" in (card.embed.description or "")


async def test_season_tick_leaves_live_bridge_and_blocks_settlement():
    past = time.time() - 1
    await reset(pool=100)
    await open_table(ALICE)
    await join_table(BOB)
    token, _record = await single_table()
    await cog.config.guild(guild).season_end.set(past)
    base.patch_guild_lookup()
    try:
        await cog._season_tick()
        data = await base.state()
        assert data["season"] == 0
        assert data["pool"] == 100
        assert data["bridge_tables"] != {}
        record = data["bridge_tables"][token]
        assert record["state"] == "waiting"  # a live table is never refunded by the tick
        assert await base.balance(ALICE) == 980
        assert await base.balance(BOB) == 980

        # Once the table is gone the same tick can settle the season.
        await cog._bridge_recover_guild(guild)
        assert await tables() == {}
        await cog._season_tick()
        data = await base.state()
        assert data["season"] == 1
    finally:
        base.unpatch_guild_lookup()


async def test_season_tick_finishes_a_settled_table():
    await reset()
    token, _record = await fabricate([ALICE, BOB, CAROL])
    verdict = {
        "players": [ALICE, BOB, CAROL],
        "season": 0,
        "ratings": {
            str(ALICE): {"rating": 12, "games": 1},
            str(BOB): {"rating": 0, "games": 1},
            str(CAROL): {"rating": 0, "games": 1},
        },
        "payouts": [{"id": ALICE, "rank": 1, "amount": 32, "before": 980, "code": ""}],
        "fee": 6,
        "leftover": 1,
        "text": "断桥结束。",
    }
    await update_table(
        token, state="settled", verdict=verdict, text="断桥结束。", committed=False
    )
    base.patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        base.unpatch_guild_lookup()
    assert await tables() == {}
    assert await base.balance(ALICE) == 1012
    assert (await base.state())["payouts"] == []
    final = final_cards()[-1]
    assert isinstance(final.view, rules.BridgeRematchView)
    assert final.view.players == frozenset({ALICE, BOB, CAROL})


async def test_season_tick_retries_a_cancelled_refund_and_settles():
    past = time.time() - 1
    await reset(pool=100)
    await open_table(ALICE)
    await join_table(BOB)
    token, _record = await single_table()
    card = cog._bridge_messages[token]
    real_deposit = base.bank.deposit_credits

    async def deposit(member, amount):
        raise RuntimeError("deposit down")

    base.bank.deposit_credits = deposit
    try:
        cancel_inter = interaction(ALICE)
        await cog._bridge_cancel(cancel_inter, token)
    finally:
        base.bank.deposit_credits = real_deposit
    record = (await tables())[token]
    assert record.get("cancelled") is True
    assert "退还押注时遇到问题" in (card.embed.description or "")

    await base.confirm_transfer(ALICE)
    await base.confirm_transfer(BOB)
    await cog.config.guild(guild).season_end.set(past)
    base.patch_guild_lookup()
    try:
        await cog._season_tick()
    finally:
        base.unpatch_guild_lookup()
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert await base.balance(BOB) == 1000
    assert "房主已取消断桥桌" in (card.embed.description or "")
    assert "退还押注时遇到问题" not in (card.embed.description or "")
    assert (await base.state())["season"] == 1


async def test_unload_stops_bridge_tasks_and_views_without_refunding():
    await reset()
    token, handles = await layout(3)
    await cog._bridge_start(handles[ALICE], token)
    await wait_round(token, 1)
    task = cog._bridge_tasks.get(token)
    assert task is not None
    cog.cog_unload()
    await asyncio.sleep(0)
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    assert cog._bridge_tasks == {}
    assert cog._round_views == set()
    record = (await tables())[token]
    assert record["state"] == "playing"
    card = channel.messages[record["message_id"]]
    assert "断桥对局开始" in (card.embed.description or "")

    fresh = rpsarena.RPSArena(base.bot)
    base.patch_guild_lookup()
    try:
        await fresh.cog_load()
    finally:
        base.unpatch_guild_lookup()
        fresh.cog_unload()
    assert await tables() == {}
    await assert_balances(1000, (ALICE, BOB, CAROL))
    assert "断桥因重启取消" in (card.embed.description or "")
    assert "断桥对局进行中" not in (card.embed.description or "")


# ---------------------------------------------------------------------------
# Panel menu, slash commands and table-card buttons
# ---------------------------------------------------------------------------


async def test_waiting_card_has_action_buttons_and_join_works():
    await reset()
    host_inter = await open_table(ALICE)
    token, _record = await single_table()
    card = cog._bridge_messages[token]
    assert isinstance(card.view, rules.BridgeTableView)
    assert card.view.token == token
    assert cog._bridge_card_views[token] is card.view
    assert len(cog._temp_views) == 0
    labels = [getattr(item, "label", None) for item in card.view.children]
    assert labels == ["加入", "开始", "离桌", "取消"]

    old_view = card.view
    bob_inter = interaction(BOB)
    await base.press(card.view, "加入", bob_inter)
    assert bob_inter.outbox[0]["via"] == "response_defer"
    assert bob_inter.outbox[0]["ephemeral"] is True
    assert any("已加入断桥桌" in text for text in base.texts(bob_inter))
    record = (await tables())[token]
    assert record["players"] == [ALICE, BOB]
    assert await base.balance(BOB) == 980
    assert isinstance(card.view, rules.BridgeTableView)
    assert [getattr(item, "label", None) for item in card.view.children] == labels
    assert card.view is old_view
    assert cog._bridge_card_views[token] is card.view
    assert len(cog._temp_views) == 0

    non_host = interaction(BOB)
    await base.press(card.view, "开始", non_host)
    assert any("只有房主" in text for text in base.texts(non_host))
    early = interaction(ALICE)
    await base.press(card.view, "开始", early)
    assert any("至少需要" in text for text in base.texts(early))

    carol_inter = interaction(CAROL)
    await base.press(card.view, "加入", carol_inter)
    start_inter = interaction(ALICE)
    await base.press(card.view, "开始", start_inter)
    assert (await tables())[token]["state"] == "playing"
    assert card.view is None
    assert token not in cog._bridge_card_views
    await stop_play(token)
    await cog._bridge_recover_guild(guild)
    await assert_balances(1000, (ALICE, BOB, CAROL))


async def test_failed_waiting_card_edit_keeps_the_buttons():
    await reset()
    await open_table(ALICE)
    token, record = await single_table()
    card = cog._bridge_messages[token]
    view = card.view
    real_edit = card.edit

    async def fail_edit(*args, **kwargs):
        raise RuntimeError("edit failed")

    card.edit = fail_edit
    try:
        await cog._edit_bridge_card(guild, record, "等待更新")
    finally:
        card.edit = real_edit

    assert card.view is view
    assert not view.is_finished()
    assert cog._bridge_card_views[token] is view


async def test_waiting_card_leave_and_cancel_buttons():
    await reset()
    await open_table(ALICE)
    token, _record = await single_table()
    card = cog._bridge_messages[token]
    join_inter = interaction(BOB)
    await base.press(card.view, "加入", join_inter)
    assert await base.balance(BOB) == 980

    leave_inter = interaction(BOB)
    await base.press(card.view, "离桌", leave_inter)
    assert any("已离桌" in text for text in base.texts(leave_inter))
    assert (await tables())[token]["players"] == [ALICE]
    assert await base.balance(BOB) == 1000
    assert isinstance(card.view, rules.BridgeTableView)

    non_host = interaction(BOB)
    await base.press(card.view, "取消", non_host)
    assert any("只有房主" in text for text in base.texts(non_host))
    assert await tables() != {}
    host_cancel = interaction(ALICE)
    await base.press(card.view, "取消", host_cancel)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000
    assert card.view is None


async def test_table_buttons_ignore_the_panel_and_playing_card_has_none():
    await reset()
    await open_table(ALICE)
    token, _record = await single_table()
    card = cog._bridge_messages[token]
    old_view = card.view
    # The card buttons bind the token, not the panel: a moved panel does not
    # stop a waiting table from accepting its join.
    await cog.config.guild(guild).message_id.set(base.MESSAGE_ID + 99)
    bob_inter = interaction(BOB)
    await base.press(old_view, "加入", bob_inter)
    assert (await tables())[token]["players"] == [ALICE, BOB]
    assert await base.balance(BOB) == 980
    await cog.config.guild(guild).message_id.set(base.MESSAGE_ID)

    await join_table(CAROL, token)
    start_inter = interaction(ALICE)
    await cog._bridge_start(start_inter, token)
    assert (await tables())[token]["state"] == "playing"
    assert cog._bridge_messages[token].view is None
    late_inter = interaction(DAVE)
    await base.press(old_view, "加入", late_inter)
    assert any("对局已开始" in text for text in base.texts(late_inter))
    assert await base.balance(DAVE) == 1000
    await stop_play(token)
    await cog._bridge_recover_guild(guild)


async def test_bridge_menu_dispatches_open_join_leave_and_cancel():
    await reset()
    alice_menu = interaction(ALICE)
    menu = await base.choose(alice_menu, "断桥开桌")
    assert menu.panel_id == base.MESSAGE_ID
    token, record = await single_table()
    assert record["players"] == [ALICE]
    assert await base.balance(ALICE) == 980
    defers = [entry for entry in alice_menu.outbox if entry["via"] == "response_defer"]
    assert len(defers) == 1 and defers[0]["ephemeral"] is True
    assert any("断桥桌已创建" in text for text in base.texts(alice_menu))

    bob_menu = interaction(BOB)
    await base.choose(bob_menu, "断桥加入")
    assert (await tables())[token]["players"] == [ALICE, BOB]
    assert await base.balance(BOB) == 980

    leave_menu = interaction(BOB)
    await base.choose(leave_menu, "断桥离桌")
    assert (await tables())[token]["players"] == [ALICE]
    assert await base.balance(BOB) == 1000

    cancel_menu = interaction(ALICE)
    await base.choose(cancel_menu, "断桥取消")
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000


async def test_bridge_menu_dispatches_start():
    await reset()
    await open_table(ALICE)
    token, _record = await single_table()
    await join_table(BOB, token)
    await join_table(CAROL, token)
    start_menu = interaction(ALICE)
    await base.choose(start_menu, "断桥开始")
    assert (await tables())[token]["state"] == "playing"
    assert any("断桥对局开始" in text for text in base.texts(start_menu))
    await stop_play(token)
    await cog._bridge_recover_guild(guild)
    await assert_balances(1000, (ALICE, BOB, CAROL))


async def test_bridge_slash_commands_defer_and_act():
    await reset()

    async def bridge_page(member_id):
        _, view = await base.open_hub(member_id)
        _, games = await base.press_hub(view, "游戏", member_id)
        _, bridge = await base.press_hub(games, "断桥", member_id)
        return bridge

    # The default wait is two minutes and the modal submission defers before acting.
    alice_bridge = await bridge_page(ALICE)
    inter, _ = await base.press_hub(alice_bridge, "开桌", ALICE)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )
    assert isinstance(modal, rpsarena.BridgeOpenModal)
    assert modal.wait_minutes.value == ""
    submit = base.FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)
    token, record = await single_table()
    assert int(record["expires_at"] - record["created_at"]) == 120
    defers = [entry for entry in submit.outbox if entry["via"] == "response_defer"]
    assert len(defers) == 1 and defers[0]["ephemeral"] is True
    assert any("断桥桌已创建" in text for text in base.texts(submit))
    inter, _ = await base.press_hub(alice_bridge, "取消", ALICE)
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000

    # An explicit wait is used, and join/leave/start go through the lock.
    inter, _ = await base.press_hub(alice_bridge, "开桌", ALICE)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )
    modal.wait_minutes._value = "3"
    submit = base.FakeInteraction(members[ALICE])
    submit.message = None
    await modal.on_submit(submit)
    token, record = await single_table()
    assert int(record["expires_at"] - record["created_at"]) == 180
    assert await base.balance(ALICE) == 980

    bob_bridge = await bridge_page(BOB)
    inter, _ = await base.press_hub(bob_bridge, "加入", BOB)
    assert (await tables())[token]["players"] == [ALICE, BOB]
    assert await base.balance(BOB) == 980
    inter, _ = await base.press_hub(bob_bridge, "离桌", BOB)
    assert (await tables())[token]["players"] == [ALICE]
    assert await base.balance(BOB) == 1000

    carol_bridge = await bridge_page(CAROL)
    await base.press_hub(carol_bridge, "加入", CAROL)
    dave_bridge = await bridge_page(DAVE)
    await base.press_hub(dave_bridge, "加入", DAVE)
    inter, _ = await base.press_hub(alice_bridge, "开始", ALICE)
    assert (await tables())[token]["state"] == "playing"
    assert any("断桥对局开始" in text for text in base.texts(inter))
    await stop_play(token)
    await cog._bridge_recover_guild(guild)


async def test_bridge_modal_validates_input_and_rejects_stale_panel():
    await reset()

    async def bridge_page(member_id):
        _, view = await base.open_hub(member_id)
        _, games = await base.press_hub(view, "游戏", member_id)
        _, bridge = await base.press_hub(games, "断桥", member_id)
        return bridge

    alice_bridge = await bridge_page(ALICE)
    inter, _ = await base.press_hub(alice_bridge, "开桌", ALICE)
    modal = next(
        entry["modal"] for entry in inter.outbox if entry["via"] == "response_modal"
    )
    for raw in ("6", "0", "x"):
        modal.wait_minutes._value = raw
        submit = base.FakeInteraction(members[ALICE])
        submit.message = None
        await modal.on_submit(submit)
        assert submit.outbox[0]["via"] == "response", raw
        assert any(
            "等待时间必须是 1 到 5 分钟" in text for text in base.texts(submit)
        ), raw
        assert await tables() == {}
        assert await base.balance(ALICE) == 1000

    # A modal opened before a close/reopen is stale on submission.
    await cog._close(base.FakeCtx(guild, channel, members[ALICE]))
    await cog._open(base.FakeCtx(guild, channel))
    modal.wait_minutes._value = "3"
    stale = base.FakeInteraction(members[ALICE])
    stale.message = None
    await modal.on_submit(stale)
    assert any("已失效" in text for text in base.texts(stale))
    assert await tables() == {}
    assert await base.balance(ALICE) == 1000


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = (
    test_open_persists_stake_and_charges_twenty,
    test_join_charges_and_one_table_per_guild,
    test_open_refuses_without_a_current_panel,
    test_rps_pending_match_and_bridge_seat_are_exclusive,
    test_payouts_gate_refuses_open_and_join,
    test_season_end_refuses_open_and_join,
    test_funds_and_max_balance_refusals,
    test_join_refused_when_playing,
    test_playing_table_refuses_start_and_cancel,
    test_leave_refunds_one_seat_and_transfers_host,
    test_leave_refused_once_playing,
    test_failed_leave_refund_cancels_the_table,
    test_full_eighth_join_auto_starts,
    test_expiry_below_three_refunds,
    test_expiry_at_least_three_auto_starts,
    test_host_early_start_at_three,
    test_host_start_below_three_is_refused,
    test_all_start_triggers_check_season_end,
    test_start_refund_failure_does_not_claim_refund,
    test_secret_pick_binding_rejections_and_memory_only,
    test_early_reveal_collapse_and_solo_scoring,
    test_timeout_missing_player_scores_zero,
    test_pick_delivery_failure_times_out_without_public_leak,
    test_pick_edit_failure_still_counts_without_public_leak,
    test_rematch_button_opens_a_new_table_for_an_old_player,
    test_rematch_persistent_fallback_uses_panel_players,
    test_rematch_refusals,
    test_rematch_refused_after_panel_closed,
    test_three_round_game_settles_and_pays,
    test_payout_splits_for_three_four_five_eight,
    test_ties_merge_shares_including_zero_score_groups,
    test_settlement_commits_fee_leftover_and_absolute_ratings,
    test_settlement_replays_absolute_elo_over_existing_rps_stats,
    test_first_bridge_of_season_resets_old_wins_and_losses,
    test_bridge_commit_cuts_yesterday_counters,
    test_day_cut_retry_replays_trimmed_rows,
    test_cross_midnight_result_stays_out_of_closing_ranking,
    test_cross_midnight_retry_photographs_the_pre_table_record,
    test_table_decided_before_midnight_keeps_its_season_when_committed_late,
    test_committed_table_retried_after_midnight_only_pays,
    test_committed_old_table_retried_after_midnight_only_pays,
    test_old_verdict_crossing_midnight_lands_in_the_new_season,
    test_payout_cap_note_is_written_to_the_card,
    test_final_panel_send_failure_falls_back_to_card_text,
    test_five_player_split_games_increment_and_elo,
    test_elo_k_factor_ties_and_floor,
    test_all_zero_refunds_without_fee_rating_or_games,
    test_uncharged_seat_aborts_start_and_settlement,
    test_recovery_refunds_waiting_playing_and_cancelled,
    test_recovery_finishes_verdict_and_never_doubles,
    test_recovery_delivers_a_paid_table_whose_delivery_was_lost,
    test_settled_payout_retry_pays_current_ledger_once,
    test_join_uncertain_charge_cancels_until_confirmed,
    test_tick_recovery_clears_pending_charge_text,
    test_restart_recovery_clears_pending_charge_text,
    test_join_charge_and_seat_refund_failure_cancels_everything,
    test_open_charge_failure_clears_after_confirmation,
    test_season_open_and_close_gates_include_bridge,
    test_close_refunds_a_cancelled_table,
    test_close_refuses_while_payout_fails_then_retries,
    test_close_finishes_a_settled_table_with_final_panel,
    test_season_tick_leaves_live_bridge_and_blocks_settlement,
    test_season_tick_finishes_a_settled_table,
    test_season_tick_retries_a_cancelled_refund_and_settles,
    test_unload_stops_bridge_tasks_and_views_without_refunding,
    test_waiting_card_has_action_buttons_and_join_works,
    test_failed_waiting_card_edit_keeps_the_buttons,
    test_waiting_card_leave_and_cancel_buttons,
    test_table_buttons_ignore_the_panel_and_playing_card_has_none,
    test_bridge_menu_dispatches_open_join_leave_and_cancel,
    test_bridge_menu_dispatches_start,
    test_bridge_slash_commands_defer_and_act,
    test_bridge_modal_validates_input_and_rejects_stale_panel,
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
