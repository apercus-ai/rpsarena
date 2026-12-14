"""Apply the P0/P1 regression fixes to tests/test_rpsarena.py."""
import io

PATH = r"D:\develop\Repository\rpsarena\tests\test_rpsarena.py"

with io.open(PATH, "r", encoding="utf-8", newline="") as f:
    lines = f.readlines()  # keep line endings as-is

DRAIN_SITES = [719, 738, 3320, 3340, 3346, 3480, 3498, 5233, 5324, 5329, 5336, 5345, 7506, 7531]

for n in sorted(DRAIN_SITES, reverse=True):
    target = lines[n - 1]
    assert target.lstrip().startswith("assert "), "line %d is not an assert: %r" % (n, target)
    indent = target[: len(target) - len(target.lstrip())]
    lines.insert(n - 1, indent + "await drain()\n")

s = "".join(lines)

def rep(s, old, new, count=1):
    assert s.count(old) == count, "anchor not found %d times: %r" % (s.count(old), old[:80])
    return s.replace(old, new, count)

# drain helper next to wait_description
s = rep(
    s,
    '    raise AssertionError(f"match message still says {current!r}, expected {expected!r}")\n\n\nasync def wait_matches_empty(timeout=5.0):',
    '    raise AssertionError(f"match message still says {current!r}, expected {expected!r}")\n\n\n'
    "async def drain():\n"
    '    """Flush pending task steps: message edits now yield, so a panel refresh\n'
    '    may sit one tick behind when a test asserts on the panel."""\n'
    "    for _ in range(4):\n"
    "        await asyncio.sleep(0)\n"
    "\n\nasync def wait_matches_empty(timeout=5.0):",
)

# busy test: rename to the freeze semantics and rewrite the scenario
s = rep(
    s,
    "async def test_revenge_accept_refused_when_either_is_busy():",
    "async def test_revenge_offer_freezes_normal_play_until_resolved():",
)
s = rep(
    s,
    "    test_revenge_accept_refused_when_either_is_busy,\n",
    "    test_revenge_offer_freezes_normal_play_until_resolved,\n",
)
OLD_BODY = '''    # BOB enters a normal match while the offer is pending.
    other = await challenge(CAROL)
    pending = (await state())["pending"]
    token = next(
        key for key, record in pending.items() if record["challenger_id"] == CAROL
    )
    other_task, other_accept = await accept_start(BOB, token)
    await wait_throw_view(other_accept, BOB)
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "接受", winner_click)
    assert any("复仇已取消" in text for text in texts(winner_click))
    assert cog._revenges == {}
    assert "复仇申请失效" in loser_view.embed.description
    assert await balance(ALICE) == 990  # the cancelled revenge took no stake
    # Play the ordinary match out so its task settles cleanly.
    await play_rounds(
        other, other_accept, CAROL, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(other_task, 5)
'''
NEW_BODY = '''    # While the offer pends the winner is frozen out of a normal challenge...
    other = await challenge(CAROL)
    assert any("复仇申请正在等待回应" in text for text in texts(other))
    pending = (await state())["pending"]
    token = next(
        key for key, record in pending.items() if record["challenger_id"] == CAROL
    )
    other_task, other_accept = await accept_start(BOB, token)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2
    while loop.time() < deadline:
        if any("复仇申请正在等待回应" in text for text in texts(other_accept)):
            break
        await asyncio.sleep(0.01)
    assert any("复仇申请正在等待回应" in text for text in texts(other_accept))
    # ...and so is the loser.
    loser_inter = await challenge(ALICE)
    assert any("复仇申请正在等待回应" in text for text in texts(loser_inter))
    assert await balance(ALICE) == 990  # freezing moved no money
    # The winner declines: the freeze lifts and normal play resumes.
    winner_click = FakeInteraction(members[BOB])
    await press(dialog, "拒绝", winner_click)
    assert cog._revenges == {}
    assert "对方拒绝了您的复仇申请" in loser_view.embed.description
    other_task, other_accept = await accept_start(BOB, token)
    await wait_throw_view(other_accept, BOB)
    await play_rounds(
        other, other_accept, CAROL, BOB, [("剪刀", "石头"), ("剪刀", "石头")]
    )
    await asyncio.wait_for(other_task, 5)
'''
s = rep(s, OLD_BODY, NEW_BODY)

# close_clears: ResultViews legitimately remain (unload safety net)
s = rep(
    s,
    "    assert cog._revenges == {}\n    assert dialog.is_finished() is True\n    assert not cog._revenge_views\n",
    "    assert cog._revenges == {}\n"
    "    assert dialog.is_finished() is True\n"
    "    assert not any(\n"
    "        isinstance(view, rpsarena.RevengeResponseView) for view in cog._revenge_views\n"
    "    )\n",
)

# busy_guild: only the winner may answer the dialog
s = rep(
    s,
    "    # Cleanup: the winner declines so later tests start clean.\n"
    '    carol_press = FakeInteraction(members[CAROL])\n'
    '    await press(dialog, "拒绝", carol_press)\n',
    "    # Cleanup: the winner declines so later tests start clean.\n"
    '    bob_press = FakeInteraction(members[BOB])\n'
    '    await press(dialog, "拒绝", bob_press)\n',
)

# patch timing: settle round 1 before installing the _wait_round patch
s = rep(
    s,
    "    message = match_message(record)\n    real_wait = cog._wait_round\n\n    async def wait_then_unload(round_, deadline):",
    "    message = match_message(record)\n"
    "    # Settle round 1 before patching: the patched wait must only see round 2.\n"
    '    await wait_description(\n        message, "第 1 局：<@%d> 胜，比分 0:1。第 2 局进行中。" % BOB\n    )\n'
    "    real_wait = cog._wait_round\n\n    async def wait_then_unload(round_, deadline):",
)
s = rep(
    s,
    "    message = match_message(record)\n    real_wait = cog._wait_round\n\n    async def wait_then_recover(round_, deadline):",
    "    message = match_message(record)\n"
    "    # Settle round 1 before patching: the patched wait must only see round 2.\n"
    '    await wait_description(\n        message, "第 1 局：<@%d> 胜，比分 0:1。第 2 局进行中。" % BOB\n    )\n'
    "    real_wait = cog._wait_round\n\n    async def wait_then_recover(round_, deadline):",
)

with io.open(PATH, "w", encoding="utf-8", newline="") as f:
    f.write(s)

for probe in (
    "async def drain()",
    "async def test_revenge_offer_freezes_normal_play_until_resolved():",
    "bob_press = FakeInteraction(members[BOB])",
):
    assert probe in s, "missing: " + probe
print("test fixes applied OK")
