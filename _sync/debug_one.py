"""Debug a single failing test: print actual vs expected on AssertionError."""
import asyncio
import sys
import traceback

sys.path.insert(0, r"D:\develop\Repository\rpsarena")
sys.path.insert(0, r"D:\develop\Repository\rpsarena\tests")

import test_rpsarena as t  # noqa: E402


async def main():
    name = sys.argv[1]
    fn = getattr(t, name)
    await t.setup()

    import rpsarena

    real_refresh = rpsarena.RPSArena._refresh

    async def traced_refresh(self, guild):
        try:
            data = await self.config.guild(guild).all()
            print(
                "[refresh] msg_id=%s n_matches=%s" % (data["message_id"], len(data.get("matches") or {}))
            )
            embed = await self._embed(guild, data)
            print("[refresh] embed desc tail=%r" % embed.description[-40:])
        except Exception as exc:
            print("[refresh] PRE-EDIT ERROR: %r" % (exc,))
        try:
            await real_refresh(self, guild)
            print("[refresh] done")
        except Exception as exc:
            print("[refresh] RAISED: %r" % (exc,))

    rpsarena.RPSArena._refresh = traced_refresh

    real_responded = rpsarena.RPSArena._revenge_responded
    real_play = rpsarena.RPSArena._play
    real_clicked = rpsarena.RPSArena._revenge_clicked

    async def traced_clicked(self, interaction, view):
        print("[clicked] loser=%s key=%r" % (view.loser_id, view.key))
        return await real_clicked(self, interaction, view)

    async def traced_responded(self, interaction, key, offer_id, accept):
        print("[responded] user=%s key=%r id=%s accept=%s" % (interaction.user.id, key, offer_id, accept))
        offer = self._revenges.get(key)
        print("[responded] offer status=%s id=%s winner=%s" % (
            offer and offer.get("status"), offer and offer.get("id"), offer and offer.get("winner_id")))
        return await real_responded(self, interaction, key, offer_id, accept)

    async def traced_play(self, guild, match, p1i, p2i):
        print("[play] match=%s p1i.user=%s p2i.user=%s" % (
            match and match.get("token"), p1i.user.id, p2i.user.id))
        return await real_play(guild and self, match, p1i, p2i) if False else await real_play(self, guild, match, p1i, p2i)

    rpsarena.RPSArena._revenge_clicked = traced_clicked
    rpsarena.RPSArena._revenge_responded = traced_responded
    rpsarena.RPSArena._play = traced_play

    if "--play" in sys.argv:
        real_ur = rpsarena.RPSArena._update_round
        real_ttl = rpsarena.RPSArena._ttl_ephemeral
        real_live = rpsarena.RPSArena._match_live

        async def t_ur(self, guild, match, text):
            print("[update_round] %r" % text[:40])
            return await real_ur(self, guild, match, text)

        async def t_ttl(self, interaction, handle):
            print("[ttl_ephemeral] user=%s handle=%s" % (getattr(interaction.user, "id", "?"), type(handle).__name__))
            try:
                return await real_ttl(self, interaction, handle)
            except Exception as exc:
                print("[ttl_ephemeral] RAISED %r" % (exc,))
                raise

        async def t_live(self, guild, match, loaded_only=True):
            r = await real_live(self, guild, match, loaded_only=loaded_only)
            print("[match_live] -> %s unloaded=%s loaded_only=%s" % (r, self._unloaded, loaded_only))
            return r

        real_wr = rpsarena.RPSArena._wait_round

        async def t_wr(self, round_, deadline):
            picks, timed_out = await real_wr(self, round_, deadline)
            print("[wait_round] picks=%s timed_out=%s" % (list(picks), timed_out))
            return picks, timed_out

        async def t_play2(self, guild, match, p1i, p2i):
            print("[play] ENTER unloaded=%s" % self._unloaded)
            try:
                return await real_play(self, guild, match, p1i, p2i)
            finally:
                print("[play] EXIT unloaded=%s" % self._unloaded)

        rpsarena.RPSArena._update_round = t_ur
        rpsarena.RPSArena._ttl_ephemeral = t_ttl
        rpsarena.RPSArena._match_live = t_live
        rpsarena.RPSArena._wait_round = t_wr
        rpsarena.RPSArena._play = t_play2

        real_rec = rpsarena.RPSArena._recover_guild
        real_rec2 = rpsarena.RPSArena._reconcile

        async def t_rec(self, guild):
            print("[recover] ENTER matches=%s" % list((await self.config.guild(guild).matches() or {})))
            try:
                await real_rec(self, guild)
                print("[recover] DONE")
            except Exception as exc:
                print("[recover] RAISED %r" % (exc,))
                raise

        async def t_rec2(self, guild, match, taken=None):
            r = await real_rec2(self, guild, match, taken)
            print("[reconcile] token=%s -> %s winner=%s cancelled=%s" % (
                match.get("token"), r, match.get("winner"), match.get("cancelled")))
            return r

        rpsarena.RPSArena._recover_guild = t_rec
        rpsarena.RPSArena._reconcile = t_rec2

        real_unload = t.cog.cog_unload

        def t_unload():
            print("[cog_unload] CALLED")
            try:
                return real_unload()
            except Exception as exc:
                print("[cog_unload] RAISED %r" % (exc,))
                raise

        t.cog.cog_unload = t_unload
    try:
        await fn()
        print("PASS", name)
    except AssertionError:
        tb = traceback.format_exc()
        print(tb)
        st = await t.state()
        print(
            "--- balances ALICE=%s BOB=%s pool=%s matches=%s"
            % (
                await t.balance(t.ALICE),
                await t.balance(t.BOB),
                st.get("pool"),
                st.get("matches"),
            )
        )
        rec_msg = None
        for m in t.channel.messages.values():
            if getattr(getattr(m, "embed", None), "title", None) == "对阵":
                rec_msg = m
        if rec_msg is not None:
            print("--- match card desc: %r" % (rec_msg.embed.description,))
            print("--- card history tail: %r" % (rec_msg.history[-1:] or [],))


asyncio.run(main())
