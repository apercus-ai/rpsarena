"""Run python tests/test_minority.py with Red installed, using the repository's offline harness."""
import asyncio
import importlib.util
from unittest.mock import patch

import test_rpsarena as h
import minority
from minority.economy import Pending, Rejected, TablePayments, split_prize
from minority.game import Game

A, B, C = h.ALICE, h.BOB, h.CAROL


def wallet(channel=h.CHANNEL_ID, guild=None):
    return TablePayments(h.cog, guild or h.guild, channel)


def interaction(uid):
    return h.FakeInteraction(h.members[uid])


async def press(view, label, uid):
    click = interaction(uid)
    await h.press(view, label, click)
    return h.texts(click)[-1]


async def test_rollover_double_and_score():
    game = Game(range(5))
    game.begin_vote()
    for uid in game.players:
        game.vote(uid, "lime")
    assert game.reveal().carry == 50
    game.advance()
    game.claim(0, "lime")
    game.begin_vote()
    for uid in game.players:
        game.vote(uid, "peach" if uid == 0 else "lime", double=uid == 0)
    result = game.reveal()
    assert result.counts == {"peach": 2, "lime": 4}
    assert game.scores[0] == 100 and game.bluffs()[0] == 1
    game.advance()
    game.begin_vote()
    try:
        game.vote(0, "lime", double=True)
    except ValueError:
        assert not game.votes
    else:
        raise AssertionError("reused double vote")


async def test_lobby_exit_cancel_and_cooldown():
    ctx = h.FakeCtx(h.guild, h.channel, h.members[A])
    run = asyncio.create_task(cog.minority.callback(cog, ctx))
    while not ctx.sent and not run.done():
        await asyncio.sleep(.01)
    if run.done():
        await run
    view = ctx.sent[0].view
    assert await h.balance(A) == 980
    await press(view, "加入 · 20 credits", B)
    await press(view, "加入 · 20 credits", B)
    assert await h.balance(B) == 980
    with patch.object(h.bot, "cog_disabled_in_guild", return_value=True):
        assert "禁用" in await press(view, "加入 · 20 credits", C)
        assert await h.balance(C) == 1000
        await press(view, "退出", B)
        assert await h.balance(B) == 1000
        await press(view, "取消", A)
    await run
    assert await h.balance(A) == 1000 and not await wallet().read()
    await cog.minority.callback(cog, ctx)
    assert "稍后" in ctx.sent[-1].content and await h.balance(A) == 1000


async def test_shared_seats_and_season():
    await wallet().enter(A, host=True)
    assert "已有对局" in h.texts(await h.press_challenge(A))[-1]
    click = interaction(A)
    await h.cog._bridge_open(click, 2)
    assert "已有对局" in h.texts(click)[-1]
    assert not await h.cog._settle_season(h.guild, force=True)
    await h.challenge(B)
    await h.cog._bridge_open(interaction(C), 2)
    assert (await h.state())["bridge_tables"]
    for uid in (A, B, C):
        try:
            await wallet(h.CHANNEL2_ID).enter(uid, host=True)
        except ValueError:
            continue
        raise AssertionError("admitted a busy player")
    await h.cog._bridge_cancel(interaction(C))
    await wallet().finish()


async def test_prize_cap_retry_and_pool_once():
    w = wallet()
    for uid in (A, B, C):
        await w.enter(uid, host=uid == A)
    await h.bank.set_max_balance(1000, h.guild)
    awards, fee = split_prize(3, [A, B])
    try:
        await w.settle([A, B, C], awards, fee)
    except Pending:
        assert (await w.read())["decided"]
    else:
        raise AssertionError("expected capped payments")
    finally:
        await h.bank.set_max_balance(h.default_max_balance, h.guild)
    await cog.on_guild_available(h.guild)
    await cog.recover()
    assert (await h.state())["pool"] == 6
    assert [await h.balance(uid) for uid in (A, B, C)] == [1007, 1007, 980]
    assert not await w.read()


async def test_ambiguous_deposit_is_not_replayed():
    w = wallet()
    await w.enter(A, host=True)
    deposit = h.bank.deposit_credits

    async def interrupted(member, amount):
        await deposit(member, amount)
        raise OSError("bank acknowledgement lost")

    with patch.object(h.bank, "deposit_credits", interrupted):
        try:
            await w.finish()
        except (OSError, Pending):
            pass
    await h.bank.withdraw_credits(h.members[A], 20)  # unrelated purchase
    await cog.recover()
    assert await h.balance(A) == 980
    record = await w.read()
    token = record["uncertain"][str(A)]["id"]
    async with w.lock:
        await w.resolve_locked(token, True)
        await w.finish_locked()
    assert await h.balance(A) == 980 and not await w.read()


async def test_one_bad_channel_does_not_block_other_refunds():
    first, second = wallet(), wallet(h.CHANNEL2_ID)
    await first.enter(A, host=True)
    await second.enter(B, host=True)
    original = TablePayments.read

    async def fail_one(self):
        if self.key == first.key:
            raise OSError("read interrupted")
        return await original(self)

    with patch.object(TablePayments, "read", fail_one):
        await cog.recover()
    assert await first.read() and not await second.read()
    assert await h.balance(B) == 1000
    await first.finish()


async def test_failed_join_save_stops_lobby():
    w = wallet()
    await w.enter(A, host=True)
    table = minority.Table(cog, h.channel, A, w, "credits", h.channel.send)
    view = minority.Stage(table, "join")
    save = w.save

    async def fail_ack(record):
        if str(B) in record["due"]:
            raise OSError("lost admission write")
        await save(record)

    with patch.object(w, "save", fail_ack):
        await press(view, "加入 · 20 credits", B)
    assert view.problem and view.complete() and view.changed.is_set()
    assert table.players == [A] and await h.balance(B) == 980
    await cog.recover()
    assert await h.balance(A) == 1000 and await w.read()


async def test_global_bank_competing_entries_and_relief():
    other = h.FakeGuild(h.GUILD2_ID)
    other.add_member(h.FakeMember(A, other, "alice"))
    await h.cog.config.guild(other).message_id.set(h.MESSAGE2_ID)
    await h.bank.set_global(True)
    try:
        await h.bank.set_balance(h.members[A], 20)
        w1, w2 = wallet(h.CHANNEL2_ID, other), wallet()
        entered = asyncio.Event()
        release = asyncio.Event()
        withdraw = h.bank.withdraw_credits

        async def slow(member, amount):
            entered.set()
            await release.wait()
            return await withdraw(member, amount)

        with patch.object(h.bank, "withdraw_credits", slow):
            first = asyncio.create_task(w1.enter(A, host=True))
            await entered.wait()
            second = asyncio.create_task(w2.enter(A, host=True))
            await asyncio.sleep(.05)
            release.set()
            await first
            try:
                await second
            except ValueError:
                pass
            assert not await w2.read()
        claim = await h.claim(A)
        assert claim.outbox[0]["via"] == "response_defer"
        assert "未结清" in h.texts(claim)[-1]
        assert await h.balance(A) == 0
        await w1.finish()
        assert await h.balance(A) == 20
    finally:
        await h.bank.set_global(False)


async def test_disabled_replay_and_stale_recovery():
    with patch.object(h.bot, "cog_disabled_in_guild", return_value=True):
        reply = await press(minority.Replay(cog, "credits"), "再来一局 · 20 credits", A)
        assert "禁用" in reply and await h.balance(A) == 1000
    stale = minority.Minority(h.bot)
    await stale.cog_unload()
    await wallet().enter(A, host=True)
    await stale.recover()
    assert await h.balance(A) == 980
    await wallet().finish()


async def test_final_card_survives_blocked_payout():
    w = wallet()
    for uid in (A, B, C):
        await w.enter(uid, host=uid == A)
    table = minority.Table(cog, h.channel, A, w, "credits", h.channel.send)
    table.players = [A, B, C]

    async def play_stage(phase):
        if phase == "vote":
            for uid in table.players:
                table.game.vote(uid, "lime" if uid == A else "peach")
        return True

    await h.bank.set_max_balance(1000, h.guild)
    try:
        with patch.object(table, "stage", play_stage), patch.object(minority, "ROUND_DELAY", 0):
            await table.run()
        card = h.channel.sent[-1]["embed"]
        assert "待发" in card.description and "本场排名" in card.description
        assert "到账" not in card.description and (await w.read())["decided"]
    finally:
        await h.bank.set_max_balance(h.default_max_balance, h.guild)
    await w.finish()


async def test_refund_cannot_interleave_with_global_claim():
    other = h.FakeGuild(h.GUILD2_ID)
    other.add_member(h.FakeMember(A, other, "alice"))
    await h.cog.config.guild(other).message_id.set(h.MESSAGE2_ID)
    await h.bank.set_global(True)
    try:
        await h.bank.set_balance(h.members[A], 20)
        w = wallet(h.CHANNEL2_ID, other)
        await w.enter(A, host=True)
        read = h.bank.get_balance
        seen, release = asyncio.Event(), asyncio.Event()

        async def slow(member):
            value = await read(member)
            if member.guild is h.guild and not seen.is_set():
                seen.set()
                await release.wait()
            return value

        with patch.object(h.bank, "get_balance", slow):
            claim = asyncio.create_task(h.claim(A))
            await seen.wait()
            refund = asyncio.create_task(w.finish())
            await asyncio.sleep(.05)
            release.set()
            await asyncio.gather(claim, refund)
        assert await h.balance(A) == 20
    finally:
        await h.bank.set_global(False)


async def test_global_stake_blocks_other_guild_until_confirmation():
    other = h.FakeGuild(h.GUILD2_ID)
    other.add_member(h.FakeMember(A, other, "alice"))
    await h.cog.config.guild(other).message_id.set(h.MESSAGE2_ID)
    await h.bank.set_global(True)
    try:
        for uid in (A, B):
            await h.bank.set_balance(h.members[uid], 1000)
        w = wallet(h.CHANNEL2_ID, other)
        match = dict(h.CRASHED, charged=[False, False], taking=[False, False])
        cfg = h.cog.config.guild(h.guild)
        await cfg.matches.set({"crash": match})
        save = h.cog._save_match
        raced = None

        async def interleave(cfg, record):
            nonlocal raced
            await save(cfg, record)
            if record["taking"][0] and not raced:
                raced = asyncio.create_task(w.enter(A, host=True))
                await asyncio.sleep(.05)
                assert not raced.done()
            if record["charged"][0] and not record["taking"][1] and not record["charged"][1]:
                assert not raced.done()

        async with h.cog._lock(h.guild):
            with patch.object(h.cog, "_save_match", interleave):
                assert not await h.cog._charge_pair(h.guild, match, h.members[A], h.members[B])
        await raced
        assert await h.balance(A) == 970
        await h.cog._recover_guild(h.guild)
        assert await h.balance(A) == 980
        await w.finish()
    finally:
        await h.bank.set_global(False)


async def test_one_failed_prize_does_not_block_peer_or_replay():
    w = wallet()
    for uid in (A, B, C):
        await w.enter(uid, host=uid == A)
    deposit = h.bank.deposit_credits

    async def fail_first(member, amount):
        if member.id == A:
            raise OSError("bank disconnected")
        return await deposit(member, amount)

    with patch.object(h.bank, "deposit_credits", fail_first):
        try:
            await w.settle([A, B, C], {A: 27, B: 27}, 6)
        except Pending:
            pass
    await cog.recover()
    assert await h.balance(A) == 980 and await h.balance(B) == 1007
    record = await w.read()
    assert record["due"] == {str(A): 27} and str(A) in record["uncertain"]
    assert (await h.state())["pool"] == 6


async def test_partial_awards_are_grouped_by_status():
    w = wallet()
    for uid in (A, B, C):
        await w.enter(uid, host=uid == A)
    await h.bank.set_balance(h.members[A], 930)
    table = minority.Table(cog, h.channel, A, w, "credits", h.channel.send)
    table.players = [A, B, C]

    async def play_stage(phase):
        if phase == "vote":
            solo = {1: A, 2: C, 3: A, 4: C}.get(table.game.round)
            for uid in table.players:
                table.game.vote(uid, "lime" if uid == solo else "peach")
        return True

    await h.bank.set_max_balance(1000, h.guild)
    try:
        with patch.object(table, "stage", play_stage), patch.object(minority, "ROUND_DELAY", 0):
            await table.run()
        text = h.channel.sent[-1]["embed"].description
        assert f"<@{A}> 到账 27" in text and f"<@{C}> 待发 27" in text
        assert (await w.read())["due"] == {str(C): 27}
    finally:
        await h.bank.set_max_balance(h.default_max_balance, h.guild)
    await w.finish()
    assert await h.balance(A) == 957 and await h.balance(C) == 1007


async def test_lost_config_ack_never_overwritten_by_peer():
    w = wallet()
    await w.enter(A, host=True)
    await w.enter(B)
    save = w.save

    async def interrupted(record):
        if str(A) not in record["due"] and str(B) in record["due"]:
            raise OSError("confirmation lost")
        await save(record)

    with patch.object(w, "save", interrupted):
        try:
            await w.finish()
        except Pending:
            pass
    await cog.recover()
    record = await w.read()
    assert record["due"] == {str(A): 20} and str(A) in record["uncertain"]
    assert await h.balance(A) == await h.balance(B) == 1000


async def test_admin_review_deleted_channel_and_storage_error():
    ctx = h.FakeCtx(h.guild, h.channel, h.members[A])
    w = wallet(h.CHANNEL2_ID)
    await w.enter(B, host=True)

    async def review(*args):
        await cog.reconcile.callback(cog, ctx, *args)
        return ctx.sent[-1].content

    assert w.key in await review("列表")
    assert "没有" in await review()
    with patch.object(h.bank, "deposit_credits", side_effect=OSError("offline")):
        assert "待核对" in await review("重试", w.key)
    token = (await w.read())["uncertain"][str(B)]["id"]
    assert token in await review("查询", w.key)
    with patch.object(TablePayments, "read", side_effect=OSError("read failure")):
        assert "中断" in await review("重试", w.key)
    assert "没有" in await review("未执行", token, str(h.CHANNEL_ID))
    assert await h.balance(B) == 980
    assert "结清" in await review("未执行", token, w.key)
    assert not await w.read() and await h.balance(B) == 1000


async def test_long_currency_buttons_and_card():
    for name in ("桃" * 81, "🍑" * 2500):
        table = minority.Table(cog, h.channel, A, wallet(), name, h.channel.send)
        view = minority.Stage(table, "join")
        replay = minority.Replay(cog, name)
        assert len(view.children[0].label.encode("utf-16-le")) <= 160
        assert len(replay.again.label.encode("utf-16-le")) <= 160
        assert name[:81] in view.card().description
        assert len(view.card().description) <= 4096
        replay.stop()
        view.stop()


async def test_season_deadline_and_locked_start():
    w = wallet()
    for uid in (A, B, C):
        await w.enter(uid, host=uid == A)
    table = minority.Table(cog, h.channel, A, w, "credits", h.channel.send)
    table.players = [A, B, C]
    view = minority.Stage(table, "join")
    async with w.lock:
        start = asyncio.create_task(press(view, "开始", A))
        await asyncio.sleep(.01)
        assert not start.done()
        end = int(minority.time.time()) - 1
        await w.cfg.season_end.set(end)
    assert "赛季" in await start and not view.started
    view.stop()
    assert not await table.stage("join")
    assert table.view.deadline == end
    assert not await w.read()
    assert all(value == 1000 for value in [await h.balance(uid) for uid in (A, B, C)])


async def test_ttl_survives_arena_unload_and_zero_disables():
    arena = type(h.cog)(h.bot)
    message, retained = h.FakeMessage(77), h.FakeMessage(78)
    with patch.object(arena, "_guild_ttl", return_value=.02):
        cog.schedule_delete(arena, message, h.guild)
        arena.cog_unload()
        await asyncio.sleep(.05)
        assert message.deleted
    await arena.config.guild(h.guild).message_ttl.set(0)
    cog.schedule_delete(arena, retained, h.guild)
    await asyncio.sleep(.05)
    assert not retained.deleted


async def test_delete_respects_independent_receipts_and_legacy():
    assert "转账" in minority.__red_end_user_data_statement__
    first, other = wallet(), wallet(h.CHANNEL2_ID)
    receipt = {"id": "abc", "delta": 27, "before": 980}
    await first.save({"decided": True, "due": {str(A): 27, str(B): 27},
                      "uncertain": {str(A): dict(receipt, id="def"), str(B): receipt}})
    await other.save({"due": {str(C): 20}, "transfer": [A, 1000, -20]})
    with patch.object(h.bot, "get_cog", return_value=None):
        await cog.red_delete_data_for_user(requester="discord_deleted_user", user_id=A)
    assert (await first.read()) == {"decided": True, "due": {str(B): 27},
                                    "uncertain": {str(B): receipt}}
    assert (await other.read()) == {"cancelled": True, "due": {str(C): 20}}
    await cog.recover()
    await cog.recover()
    assert await h.balance(A) == await h.balance(B) == 1000
    assert await h.balance(C) == 1020 and not await other.read()
    assert (await first.read())["uncertain"] == {str(B): receipt}


async def test_delete_live_seat_aborts_and_only_refunds_peers():
    ctx = h.FakeCtx(h.guild, h.channel, h.members[A])
    run = asyncio.create_task(cog.minority.callback(cog, ctx))
    while not ctx.sent and not run.done():
        await asyncio.sleep(.01)
    view = ctx.sent[0].view
    await press(view, "加入 · 20 credits", B)
    await press(view, "加入 · 20 credits", C)
    await cog.red_delete_data_for_user(requester="user_strict", user_id=A)
    assert view.is_finished() and run.done()
    assert (h.guild.id, A) not in cog.cooldowns
    assert not await wallet().read() and h.channel.id not in cog.tables
    assert await h.balance(A) == 980  # Red owns the requesting user's bank deletion.
    assert await h.balance(B) == await h.balance(C) == 1000


async def test_delete_during_open_does_not_recharge_user():
    await h.reset(minority_tables={str(h.CHANNEL_ID): {"due": {str(A): 20}}})
    entered, release = asyncio.Event(), asyncio.Event()
    original_finish = TablePayments.finish

    async def slow_finish(self):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original_finish(self)

    ctx = h.FakeCtx(h.guild, h.channel, h.members[A])
    with patch.object(TablePayments, "finish", slow_finish):
        run = asyncio.create_task(cog.minority.callback(cog, ctx))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await cog.red_delete_data_for_user(requester="user_strict", user_id=A)
            release.set()
            await asyncio.sleep(.05)
            assert run.done()
            assert not await wallet().read()
            assert h.channel.id not in cog.tables
            assert not ctx.sent
            assert await h.balance(A) == 1000
        finally:
            release.set()
            if not run.done():
                run.cancel()
            await asyncio.gather(run, return_exceptions=True)


async def test_minority_and_witch_mutual_exclusion():
    # Active Witch table blocks Minority enter.
    inter = h.FakeInteraction(h.members[A])
    inter.message = h.panel_message
    await h.cog._witch_open(inter, command=True)
    assert h.cog._witch_tables
    try:
        await wallet().enter(A, host=True)
    except Rejected:
        pass
    else:
        raise AssertionError("witch seat should block minority enter")
    await h.cog._close(h.FakeCtx(h.guild, h.channel, h.members[A]))

    # Active Minority seat blocks Witch open and join.
    await h.reset(minority_tables={})
    await wallet().enter(A, host=True)
    w_open = h.FakeInteraction(h.members[A])
    w_open.message = h.panel_message
    assert not await h.cog._witch_open(w_open, command=True)
    assert any("已有对局" in t for t in h.texts(w_open))

    # Another player opens Witch, then Minority seat A tries to join Witch.
    w_host = h.FakeInteraction(h.members[B])
    w_host.message = h.panel_message
    assert await h.cog._witch_open(w_host, command=True)
    w_join = h.FakeInteraction(h.members[A])
    w_join.message = h.panel_message
    await h.cog._witch_join(w_join)
    assert any("已有对局" in t for t in h.texts(w_join))
    await wallet().finish()
    await h.cog._close(h.FakeCtx(h.guild, h.channel, h.members[B]))


async def test_global_bank_serializes_witch_and_minority():
    await h.bank.set_global(True)
    g2 = h.FakeGuild(h.GUILD2_ID)
    c2 = g2.add_channel(h.FakeChannel(h.CHANNEL2_ID, g2))
    p2 = h.FakeMessage(h.MESSAGE2_ID)
    c2.messages[h.MESSAGE2_ID] = p2
    g2.add_member(h.members[A])
    await h.cog.config.guild(g2).channel_id.set(h.CHANNEL2_ID)
    await h.cog.config.guild(g2).message_id.set(h.MESSAGE2_ID)
    await h.bank.set_balance(h.members[A], 60)
    real_withdraw = h.bank.withdraw_credits
    entered = asyncio.Event()

    async def slow_withdraw(member, amount):
        bal = await h.bank.get_balance(member)
        if not entered.is_set():
            entered.set()
            await asyncio.sleep(0.05)
        await h.bank.set_balance(member, bal - amount)

    h.bank.withdraw_credits = slow_withdraw
    w_inter = h.FakeInteraction(h.members[A])
    w_inter.message = h.panel_message
    other_wallet = TablePayments(h.cog, g2, h.CHANNEL2_ID)
    try:
        res_w, res_m = await asyncio.gather(
            h.cog._witch_open(w_inter, command=True),
            other_wallet.enter(A, host=True),
            return_exceptions=True,
        )
        witch_ok = res_w is True
        minority_ok = not isinstance(res_m, BaseException)
        assert witch_ok != minority_ok, (res_w, res_m)
        expected = 10 if witch_ok else 40
        assert await h.balance(A) == expected
    finally:
        h.bank.withdraw_credits = real_withdraw
        await h.bank.set_global(False)
    if witch_ok:
        await h.cog._close(h.FakeCtx(h.guild, h.channel, h.members[A]))
    else:
        await other_wallet.finish()


async def main():
    global cog
    await h.setup()
    await h.bot._async_setup_hook()
    h.patch_guild_lookup()
    await h.bot.load_extension(importlib.util.find_spec("minority"))
    cog = h.bot.get_cog("Minority")
    tests = [f for name, f in globals().items() if name.startswith("test_")]
    try:
        for test in tests:
            await h.reset(minority_tables={})
            await asyncio.wait_for(test(), 10)
            print("PASS", test.__name__)
        print(f"{len(tests)} passed")
    finally:
        await cog.cog_unload()
        h.cog.cog_unload()


if __name__ == "__main__":
    asyncio.run(main())
