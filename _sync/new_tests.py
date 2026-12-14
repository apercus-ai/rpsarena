async def open_revenge_offer():
    """M1: ALICE loses to BOB, the loser presses 复仇.
    Returns (loser_view, dialog, offer, challenge_inter, accept_inter, loser_click)."""
    import rpsarena

    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    dialog = await wait_for_view(accept_inter, rpsarena.RevengeResponseView)
    offer = next(iter(cog._revenges.values()))
    return loser_view, dialog, offer, challenge_inter, accept_inter, loser_click


async def test_stale_dialog_cannot_touch_new_offer():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    # O1: ALICE loses to BOB, revenge offered, BOB holds dialog V1.
    loser_view1, dialog1, offer1, _, _, _ = await open_revenge_offer()
    # Season-style cleanup retires O1 and kills V1.
    cog._forget_revenges(guild.id)
    assert cog._revenges == {}
    assert dialog1.is_finished() is True
    # O2: the same loser loses to CAROL; the key is reused but the id differs.
    c2 = await challenge(CAROL)
    pending = (await state())["pending"]
    token2 = next(key for key, r in pending.items() if r["challenger_id"] == CAROL)
    t2, a2 = await accept_start(ALICE, token2)
    await wait_throw_view(a2, ALICE)
    await play_rounds(c2, a2, CAROL, ALICE, [("石头", "剪刀"), ("石头", "剪刀")])
    await asyncio.wait_for(t2, 5)
    loser_view2 = await wait_for_view(a2, rpsarena.ResultView)
    loser_click2 = FakeInteraction(members[ALICE])
    await press(loser_view2, "复仇", loser_click2)
    dialog2 = await wait_for_view(c2, rpsarena.RevengeResponseView)
    offer2 = next(iter(cog._revenges.values()))
    assert offer2["id"] != offer1["id"]
    assert offer2["winner_id"] == CAROL
    balances_before = (await balance(ALICE), await balance(CAROL))
    # BOB's stale V1 presses accept: refused by id mismatch, O2 untouched.
    bob_press = FakeInteraction(members[BOB])
    await press(dialog1, "接受", bob_press)
    assert any("已失效" in text for text in texts(bob_press))
    assert len(cog._revenges) == 1
    assert next(iter(cog._revenges.values()))["id"] == offer2["id"]
    assert (await balance(ALICE), await balance(CAROL)) == balances_before
    # BOB's stale V1 cannot decline O2 either.
    bob_press2 = FakeInteraction(members[BOB])
    await press(dialog1, "拒绝", bob_press2)
    assert any("已失效" in text for text in texts(bob_press2))
    assert len(cog._revenges) == 1
    # The real winner still controls O2.
    carol_press = FakeInteraction(members[CAROL])
    await press(dialog2, "拒绝", carol_press)
    assert cog._revenges == {}
    assert "对方拒绝了您的复仇申请" in loser_view2.embed.description


async def test_revenge_click_refusals():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    # Ladder closed: the click is refused before anything else.
    await cog.config.guild(guild).message_id.set(0)
    loser_click = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click)
    assert any("天梯尚未开启" in text for text in texts(loser_click))
    assert cog._revenges == {}
    # Someone already in a match.
    await cog.config.guild(guild).message_id.set(MESSAGE_ID)
    other = await challenge(CAROL)
    pending = (await state())["pending"]
    token = next(key for key, r in pending.items() if r["challenger_id"] == CAROL)
    other_task, other_accept = await accept_start(BOB, token)
    await wait_throw_view(other_accept, BOB)
    loser_click2 = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click2)
    assert any("双方中已有人进入对局" in text for text in texts(loser_click2))
    assert cog._revenges == {}
    # Play the ordinary match out, then have the loser hang a challenge.
    await play_rounds(
        other, other_accept, CAROL, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(other_task, 5)
    await challenge(ALICE)
    loser_click3 = FakeInteraction(members[ALICE])
    await press(loser_view, "复仇", loser_click3)
    assert any("双方中已有人挂出了挑战" in text for text in texts(loser_click3))
    assert cog._revenges == {}


async def test_revenge_busy_guild_scope_and_normal_paths():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    # An offer in another server must not block this guild.
    cog._revenges[(GUILD2_ID, ALICE)] = {
        "id": "elsewhere",
        "loser_id": ALICE,
        "winner_id": BOB,
        "stake": 10,
        "at": time.time(),
        "status": "offered",
    }
    inter = await challenge(ALICE)
    assert not any("复仇申请正在等待回应" in text for text in texts(inter))
    await reset()
    # Same-guild offer: the winner cannot open a normal challenge...
    _, dialog, offer, _, _, _ = await open_revenge_offer()
    assert offer["winner_id"] == BOB
    winner_inter = await challenge(BOB)
    assert any("复仇申请正在等待回应" in text for text in texts(winner_inter))
    # ...nor accept a normal challenge...
    other = await challenge(CAROL)
    pending = (await state())["pending"]
    token = next(key for key, r in pending.items() if r["challenger_id"] == CAROL)
    other_task, other_accept = await accept_start(BOB, token)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2
    while loop.time() < deadline:
        if any("复仇申请正在等待回应" in text for text in texts(other_accept)):
            break
        await asyncio.sleep(0.01)
    assert any("复仇申请正在等待回应" in text for text in texts(other_accept))
    await asyncio.wait_for(other_task, 5)
    # ...and the loser cannot open one either.
    loser_inter = await challenge(ALICE)
    assert any("复仇申请正在等待回应" in text for text in texts(loser_inter))
    # Cleanup: the winner declines so later tests start clean.
    carol_press = FakeInteraction(members[CAROL])
    await press(dialog, "拒绝", carol_press)
    assert cog._revenges == {}


async def test_popup_send_failure_degrades():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    challenge_inter, accept_inter = await settle_simple_match(winner="accepter")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    real_send = accept_inter.followup.send

    async def explode(*args, **kwargs):
        raise RuntimeError("webhook down")

    accept_inter.followup.send = explode
    try:
        loser_click = FakeInteraction(members[ALICE])
        await press(loser_view, "复仇", loser_click)
    finally:
        accept_inter.followup.send = real_send
    # The offer is rolled back and the loser is told the request never arrived.
    assert cog._revenges == {}
    assert "无法联系对方" in loser_view.embed.description
    assert not any(
        isinstance(entry.get("view"), rpsarena.RevengeResponseView)
        for entry in accept_inter.outbox
    )


async def test_refund_match_sends_no_popups():
    import rpsarena

    await reset()
    rpsarena.THROW_TIMEOUT = 0.3
    challenge_inter = await challenge(ALICE)
    task, accept_inter = await accept_start(BOB)
    await wait_throw_view(accept_inter, BOB)
    await asyncio.wait_for(task, 5)
    # Both players timed out: a refund, no winner, no popups.
    assert not any(
        isinstance(entry.get("view"), rpsarena.ResultView)
        for entry in challenge_inter.outbox + accept_inter.outbox
    )
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 1000
    assert await balance(BOB) == 1000


async def test_close_clears_offers_and_dialog():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    _, dialog, _, _, _, _ = await open_revenge_offer()
    await cog._close(type("Ctx", (), {"guild": guild})())
    assert cog._revenges == {}
    assert dialog.is_finished() is True
    assert not cog._revenge_views


async def test_double_accept_is_refused():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    loser_view, dialog, offer, _, _, loser_click = await open_revenge_offer()
    offer_id = offer["id"]
    winner_click = FakeInteraction(members[BOB])
    accept_task = asyncio.create_task(press(dialog, "接受", winner_click))
    await wait_throw_view(loser_click, ALICE)
    await wait_throw_view(winner_click, BOB)
    assert cog._revenges == {}
    # A second accept on the same dialog finds no offer: refused, nothing re-charged.
    await cog._revenge_responded(winner_click, dialog.key, offer_id, True)
    assert any("已失效" in text for text in texts(winner_click))
    assert len(await match_records()) == 1
    await play_rounds(
        loser_click, winner_click, ALICE, BOB, [("石头", "剪刀"), ("石头", "剪刀")]
    )
    await asyncio.wait_for(accept_task, 5)
    assert (await state())["matches"] == {}


async def test_zombie_offer_cleared_when_storage_fails():
    import rpsarena

    await reset()
    rpsarena.REVENGE_TIMEOUT = 5.0
    loser_view, dialog, _, _, _, _ = await open_revenge_offer()
    driver = cog.config._driver
    real_set = driver.set

    async def fail_match_set(identifier_data, value=None):
        if "matches" in tuple(identifier_data.identifiers):
            raise RuntimeError("disk full")
        return await real_set(identifier_data, value=value)

    driver.set = fail_match_set
    try:
        winner_click = FakeInteraction(members[BOB])
        await press(dialog, "接受", winner_click)
    finally:
        driver.set = real_set
    # The offer is retired even though storage exploded mid-acceptance.
    assert cog._revenges == {}
    assert any("开启失败" in text for text in texts(winner_click))
    assert "复仇申请失效" in loser_view.embed.description
    assert (await state())["matches"] == {}
    assert await balance(ALICE) == 990
    assert await balance(BOB) == 1008


async def test_ttl_floor_and_clamp():
    cmd = bot.get_command("猜拳天梯管理").get_command("消息清除")
    await reset()
    ctx = prefix_ctx(ALICE)
    try:
        await cmd.callback(cog, ctx, 30)
        raise AssertionError("below-floor seconds were accepted")
    except commands.UserFeedbackCheckFailure:
        pass
    assert await cog.config.guild(guild).message_ttl() == 60
    # Reads clamp a hand-edited config value into the playable range.
    await cog.config.guild(guild).message_ttl.set(10)
    assert await cog._guild_ttl(guild) == 60
    await cog.config.guild(guild).message_ttl.set(0)
    assert await cog._guild_ttl(guild) == 0


async def test_invite_survives_pending_then_ttl():
    import rpsarena

    await reset()
    rpsarena.MIN_TTL = 0
    await cog.config.guild(guild).message_ttl.set(1)
    inter = await challenge(ALICE)
    pending = (await state())["pending"]
    token = next(iter(pending))
    invite = channel.messages[pending[token]["message_id"]]
    # A pending invitation is a live affordance: never TTL-deleted mid-wait.
    await asyncio.sleep(1.15)
    assert invite.deleted is False
    # Cancelling closes it with a final edit, and only then does the TTL apply.
    reply = await cog._cancel_pending(guild, ALICE, token)
    assert "已取消" in reply
    await asyncio.sleep(1.3)
    assert invite.deleted is True


async def test_popup_buttons_grey_after_reload():
    import rpsarena

    await reset()
    challenge_inter = FakeInteraction(members[ALICE])
    accept_inter = FakeInteraction(members[BOB])
    cog._unloaded = True
    match = {
        "p1": ALICE,
        "p2": BOB,
        "stake": 10,
        "token": "probe",
        "before": [1000, 1000],
        "charged": [False, False],
        "taking": [False, False],
    }
    await cog._send_result_popups(guild, match, BOB, challenge_inter, accept_inter, "测试文本")
    loser_view = await wait_for_view(challenge_inter, rpsarena.ResultView)
    winner_view = await wait_for_view(accept_inter, rpsarena.ResultView)
    assert loser_view.revenge.disabled is True
    assert winner_view.revenge.disabled is True
    assert "复仇暂不可用" in loser_view.embed.footer.text
    cog._unloaded = False


