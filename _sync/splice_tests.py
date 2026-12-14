"""Splice _sync/new_tests.py into tests/test_rpsarena.py."""
import io
import sys

TEST_PATH = r"D:\develop\Repository\rpsarena\tests\test_rpsarena.py"
NEW_PATH = r"D:\develop\Repository\rpsarena\_sync\new_tests.py"

NEW_NAMES = [
    "test_stale_dialog_cannot_touch_new_offer",
    "test_revenge_click_refusals",
    "test_revenge_busy_guild_scope_and_normal_paths",
    "test_popup_send_failure_degrades",
    "test_refund_match_sends_no_popups",
    "test_close_clears_offers_and_dialog",
    "test_double_accept_is_refused",
    "test_zombie_offer_cleared_when_storage_fails",
    "test_ttl_floor_and_clamp",
    "test_invite_survives_pending_then_ttl",
    "test_popup_buttons_grey_after_reload",
]

with io.open(TEST_PATH, "r", encoding="utf-8", newline="") as f:
    s = f.read()
with io.open(NEW_PATH, "r", encoding="utf-8", newline="") as f:
    new_tests = f.read().rstrip("\n") + "\n"

# Normalize nothing: this file is LF on disk in git and we read/wrote it as-is.

tests_anchor = "\nTESTS = ("
assert s.count(tests_anchor) == 1, "TESTS header not found exactly once"
s = s.replace(tests_anchor, "\n" + new_tests + "\nTESTS = (", 1)

tail_anchor = "    test_on_stake_modal_edits_original_response_no_thinking_ghost,\n)"
assert s.count(tail_anchor) == 1, "TESTS tail not found exactly once"
names = "".join("    %s,\n" % n for n in NEW_NAMES)
s = s.replace(
    tail_anchor,
    "    test_on_stake_modal_edits_original_response_no_thinking_ghost,\n"
    + names
    + ")",
    1,
)

# Sanity: every new name appears exactly twice (definition + tuple entry).
for n in NEW_NAMES:
    assert s.count("async def %s(" % n) == 1, "def missing: " + n
    assert s.count("    %s,\n" % n) == 1, "tuple entry missing: " + n

with io.open(TEST_PATH, "w", encoding="utf-8", newline="") as f:
    f.write(s)
print("spliced OK")
