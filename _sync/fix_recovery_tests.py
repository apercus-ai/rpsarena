"""Rewrite the unload/recovery tests to hook ThrowRound.pick deterministically."""
import io

PATH = r"D:\develop\Repository\rpsarena\tests\test_rpsarena.py"
s = io.open(PATH, encoding="utf-8", newline="").read()


def rep(old, new):
    global s
    assert s.count(old) == 1, "anchor %d times: %r" % (s.count(old), old[:60])
    s = s.replace(old, new)


UNLOAD_OLD = """    real_wait = cog._wait_round

    async def wait_then_unload(round_, deadline):
        picks, timed_out = await real_wait(round_, deadline)
        if len(picks) == 2:
            # Both deciding picks are in; the unload lands before the settlement.
            cog.cog_unload()
        return picks, timed_out

    cog._wait_round = wait_then_unload
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
    finally:
        cog._wait_round = real_wait
"""
UNLOAD_NEW = """    # Arm the hook on the round-2 throw object: the in-flight _wait_round call
    # was already started, so patching the method cannot intercept it.
    import rpsarena

    round2_view = await wait_throw_view(challenge_inter, ALICE)
    target_round = round2_view.round
    real_pick = rpsarena.ThrowRound.pick
    fired = False

    def pick_then_unload(player_id, choice):
        nonlocal fired
        went_in = real_pick(player_id, choice)
        if went_in and not fired and len(target_round.choices) == 2:
            fired = True
            # Both deciding picks are in; the unload lands before the settlement.
            cog.cog_unload()
        return went_in

    rpsarena.ThrowRound.pick = pick_then_unload
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
    finally:
        rpsarena.ThrowRound.pick = real_pick
"""
rep(UNLOAD_OLD, UNLOAD_NEW)

RECOVER_OLD = """    real_wait = cog._wait_round

    async def wait_then_recover(round_, deadline):
        picks, timed_out = await real_wait(round_, deadline)
        if len(picks) == 2:
            # The reload's recovery refunds the match before the old instance settles.
            cog.cog_unload()
            fresh = rpsarena.RPSArena(bot)
            await fresh._recover_guild(guild)
        return picks, timed_out

    cog._wait_round = wait_then_recover
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
    finally:
        cog._wait_round = real_wait
"""
RECOVER_NEW = """    # Arm the hook on the round-2 throw object: the in-flight _wait_round call
    # was already started, so patching the method cannot intercept it.
    round2_view = await wait_throw_view(challenge_inter, ALICE)
    target_round = round2_view.round
    real_pick = rpsarena.ThrowRound.pick
    fired = False

    def pick_then_recover(player_id, choice):
        nonlocal fired
        if (
            not fired
            and player_id not in target_round.choices
            and len(target_round.choices) == 1
        ):
            # Second deciding pick: hold it back until recovery has refunded, then
            # release the round waiter so the old settle sees the match cancelled.
            fired = True

            async def recover_then_release():
                cog.cog_unload()
                fresh = rpsarena.RPSArena(bot)
                await fresh._recover_guild(guild)
                real_pick(player_id, choice)

            asyncio.create_task(recover_then_release())
            return True
        return real_pick(player_id, choice)

    rpsarena.ThrowRound.pick = pick_then_recover
    try:
        await play_rounds(challenge_inter, accept_inter, ALICE, BOB, [("石头", "剪刀")])
        await asyncio.wait_for(task, 5)
    finally:
        rpsarena.ThrowRound.pick = real_pick
"""
rep(RECOVER_OLD, RECOVER_NEW)

io.open(PATH, "w", encoding="utf-8", newline="").write(s)
print("rewrite OK")
