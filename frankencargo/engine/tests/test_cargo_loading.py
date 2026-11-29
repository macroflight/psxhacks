"""The cargo loading simulation (psccfc/cargo/loading.py): a whole loading, hiccups, decisions, offloading."""
import random
import unittest
from unittest import mock

from frankencargo.engine import aircraft, balance, loading, model, sequence

AC = aircraft.load()


def make(loads, rem=18000, planned=105000, **kw):
    plan = model.clean_plan(AC, dict({"loads": loads, "fuel_remaining": rem, "fuel_planned": planned}, **kw))
    return plan, sequence.check_plan(AC, plan)


def run(plan, res, st, rng, until=8 * 3600, step=30, decide=None):
    now, evs = st["wall"], []
    while st["phase"] not in ("done", "aborted") and st["t"] < until:
        now += step
        evs += loading.tick(AC, plan, res, st, now, rng)
        if st["decision"] and decide:
            evs += loading.decide(AC, plan, res, st, decide(st["decision"]), rng)
        elif st["decision"]:
            break
    return evs


def pmc(i, pin=None, kg=3000, **kw):
    d = {"id": "P%d" % i, "uld": "PMC", "kg": kg, "h": 96}
    if pin:
        d["pin"] = pin
    d.update(kw)
    return d


class TestLoading(unittest.TestCase):
    def quiet(self):
        """No random hiccups."""
        return mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0)

    def test_whole_loading(self):
        plan, res = make(model.preset("general", random.Random(3)))
        self.assertTrue(res["ok"])
        rng = random.Random(1)
        with self.quiet():
            st = loading.start(AC, plan, res, 1000.0, rng)
            self.assertEqual(set(st["doors"]), set(res["doors"].values()))
            evs = run(plan, res, st, rng)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(len(st["aboard"]), len(res["order"]))
        self.assertIsNone(loading.remaining_s(plan, res, st))
        self.assertTrue(30 * 60 < st["t"] < 4 * 3600, st["t"] / 60)       # (realistic: an hour or two)
        texts = [t for _, t in evs]
        self.assertIn("LOADING COMPLETE, ALL CARGO DOORS CLOSED", texts)
        self.assertEqual(st["psx_doors"], dict({d: "closed" for d in loading.DOOR_NAMES},   # (unused ones too;
                                               entry_1l="open"))                       #  L1 until the loadsheet)
        self.assertTrue(any("MAIN DECK CARGO DOOR OPEN" in t for t in texts))
        w = loading.weights(AC, plan, res, st)
        self.assertEqual(w["zfw_kg"], res["final"]["zfw_kg"])
        self.assertAlmostEqual(w["zfw_pct"], res["final"]["zfw_pct"], places=1)
        sheet = loading.loadsheet(AC, plan, res, st, "N475MC", "1432Z")
        self.assertTrue(all(len(x) <= 40 for x in sheet))
        self.assertIn("LOADSHEET FINAL", sheet)

    def test_estimate(self):
        plan, res = make(model.preset("general", random.Random(3)))
        rng = random.Random(4)
        with self.quiet():
            st = loading.start(AC, plan, res, 0.0, rng)
            first = loading.remaining_s(plan, res, st)
            now, guesses = 0.0, []
            while st["phase"] != "done":
                guesses.append((st["t"], loading.remaining_s(plan, res, st)))
                now += 60
                loading.tick(AC, plan, res, st, now, rng)
        total = st["t"]
        # (a dry run: close from the start; 0 to +10 % from the random times -- 12 seeds, 2026-11-27)
        self.assertLess(abs(first - total) / total, 0.12, (first, total))
        t, g = guesses[len(guesses) // 2]
        self.assertLess(abs(t + g - total) / total, 0.05)

    def test_tie_down_teams_work_in_parallel(self):
        plan, res = make(model.preset("cars", random.Random(1)))
        took = {}
        with self.quiet():
            for teams in (1, 3):
                rng = random.Random(5)
                st = loading.start(AC, plan, res, 0.0, rng)
                st["teams"] = teams
                busy = 0
                run_now = 0.0
                while st["phase"] != "done":
                    run_now += 30
                    loading.tick(AC, plan, res, st, run_now, rng)
                    busy = max(busy, sum(1 for x in st["securing"].values() if x["group"] == "main" and x["until"]))
                took[teams] = st["t"]
                self.assertLessEqual(busy, teams)                            # (never more teams at work than there are)
        self.assertLess(took[3], took[1] * 0.75)                             # (lashing in parallel saves a lot)

    def test_outsize_and_vehicles_take_longer_to_secure(self):
        rng = random.Random(0)
        car = {"uld": "PGA", "code": "RMD", "kg": 1800, "h": 60}
        plain = {"uld": "PMC", "code": "GEN", "kg": 3000, "h": 96}
        out = {"uld": "OUT", "code": "HEA", "kg": 9000, "l": 300, "w": 120, "h": 90}
        self.assertGreater(min(loading.secure_s(car, rng) for _ in range(20)),
                           max(loading.secure_s(plain, rng) for _ in range(20)))
        self.assertGreater(min(loading.secure_s(out, rng) for _ in range(20)),
                           max(loading.secure_s(car, rng) for _ in range(20)) * 0.6)

    def test_no_show_replanned(self):
        plan, res = make(model.preset("general", random.Random(3)))
        rng = random.Random(2)
        with mock.patch.multiple(loading, NO_SHOW=0.3, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, DELAYED_SHARE=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            evs = run(plan, res, st, rng, decide=lambda d: "wait")
        self.assertEqual(st["phase"], "done")
        self.assertTrue(st["missing"] or st.get("late_once"))
        for i in st["missing"]:
            self.assertNotIn(i, st["aboard"])
            self.assertIn({"id": i, "kg": -next(x["kg"] for x in plan["loads"] if x["id"] == i), "why": "NO SHOW"},
                          st["lmc"])
        self.assertTrue(any("DID NOT SHOW UP" in t for _, t in evs))

    def test_unsafe_no_show_waits_for_a_decision(self):
        # forward loads balance the aft ones: without the forward one the aft ones would tip it
        plan, res = make([pmc(1, "CL", kg=4800), pmc(2, "SL", kg=3000), pmc(3, "SR", kg=3000)], rem=0, planned=0)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["order"][0], "P1")
        rng = random.Random(0)
        with mock.patch.multiple(loading, NO_SHOW=1.0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, DELAYED_SHARE=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
        self.assertEqual(st["decision"]["kind"], "no_show")
        self.assertEqual(st["decision"]["id"], "P1")
        with self.quiet():
            loading.decide(AC, plan, res, st, "wait", rng)
            self.assertIn("P1", st["late"])
            run(plan, res, st, rng)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(set(st["aboard"]), {"P1", "P2", "P3"})

    def test_delayed_uld_loaded_last(self):
        plan, res = make(model.preset("general", random.Random(3)))
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=1.0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, DELAYED_SHARE=1.0):
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)                                          # (stops at the first ULD's turn)
        dec = st["decision"]
        first = dec["id"]
        self.assertEqual(dec["kind"], "delayed")
        self.assertIn("last", dec["options"])
        before = dict(res["placed"][first])
        with self.quiet():
            ev = loading.decide(AC, plan, res, st, "last", rng)
            self.assertTrue(any("LOADED LAST" in t for _, t in ev), ev)
            evs = run(plan, res, st, rng)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(len(st["aboard"]), len(res["order"]))
        loaded = [t.split()[0] for _, t in evs if " IN POSITION AT " in t and not t.startswith("LOADER")]
        door = res["doors"][first]
        same_door = [i for i in loaded if res["doors"][i] == door]
        self.assertEqual(same_door[-1], first)                              # (the last through its door)
        if dec["plan_last"]["swap"]:                                         # (swapped: positions follow, nothing lost)
            self.assertNotEqual(res["placed"][first]["positions"], before["positions"])
        w = loading.weights(AC, plan, res, st)
        self.assertEqual(w["payload_kg"], sum(ld["kg"] for ld in plan["loads"]))

    def test_delayed_uld_left_behind(self):
        plan, res = make(model.preset("general", random.Random(3)))
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=1.0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, DELAYED_SHARE=1.0):
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
        i = st["decision"]["id"]
        self.assertIn("leave", st["decision"]["options"])
        with self.quiet():
            loading.decide(AC, plan, res, st, "leave", rng)
            run(plan, res, st, rng)
        self.assertEqual(st["phase"], "done")
        self.assertIn(i, st["missing"])
        self.assertEqual(st["lmc"][0]["why"], "DELAYED, LEFT BEHIND")

    def test_offload_takes_what_is_in_the_way_off_first(self):
        plan, res = make([pmc(1, "CL"), pmc(2, "DL"), pmc(3, "EL"), pmc(4, "CR")])
        self.assertEqual(res["order"].index("P1") < res["order"].index("P2") < res["order"].index("P3"), True)
        rng = random.Random(0)
        with self.quiet():
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
            self.assertEqual(st["phase"], "done")
            evs = loading.offload(AC, plan, res, st, ["P1"], rng)
            self.assertTrue(any("P3, P2 MUST COME OFF" in t for _, t in evs), evs)     # (nearest the door first)
            self.assertEqual(st["doors"]["side"]["state"], "opening")
            evs = run(plan, res, st, rng)
        texts = [t for _, t in evs]
        order = [t.split()[0] for t in texts if "OFF (IN THE WAY)" in t or "OFFLOADED" in t]
        self.assertEqual(order, ["P3", "P2", "P1"])
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["offloaded"], ["P1"])
        self.assertEqual(set(st["aboard"]), {"P2", "P3", "P4"})
        self.assertEqual(st["lmc"][-1], {"id": "P1", "kg": -3000, "why": "OFFLOADED"})

    def test_offloading_several_behind_one_pallet(self):
        # (Mats) two offloaded behind the same pallets: each blocker off and back in once, never twice
        plan, res = make([pmc(1, "CL"), pmc(2, "DL"), pmc(3, "EL"), pmc(4, "CR")])
        rng = random.Random(0)
        with self.quiet():
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
            loading.offload(AC, plan, res, st, ["P1", "P2"], rng)
            q = st["doors"]["side"]["queue"]
            self.assertEqual([(x["id"], x["dir"]) for x in q], [("P3", "out"), ("P2", "out"), ("P1", "out"), ("P3", "in")])
            loading.offload(AC, plan, res, st, ["P1", "P2"], rng)            # (asked again: nothing more)
            self.assertEqual(len(st["doors"]["side"]["queue"]), 4)
            run(plan, res, st, rng)
        self.assertEqual(st["phase"], "done")
        self.assertEqual(sorted(st["offloaded"]), ["P1", "P2"])
        self.assertEqual(set(st["aboard"]), {"P3", "P4"})
        self.assertEqual(loading.weights(AC, plan, res, st)["zfw_kg"], AC.dow_kg + 6000)

    def test_psx_moves_the_doors(self):
        plan, res = make([pmc(1, "CL")])
        rng = random.Random(0)
        with self.quiet():
            st = loading.start(AC, plan, res, 0.0, rng)
            evs = loading.tick(AC, plan, res, st, 600.0, rng, psx_doors={"side": "closed"})
            self.assertEqual(st["doors"]["side"]["state"], "opening")      # (PSX hasn't opened it)
            self.assertTrue(any("WAITING FOR PSX" in t for _, t in evs))
            evs = loading.tick(AC, plan, res, st, 610.0, rng, psx_doors={"side": "open"})
            self.assertIn("MAIN DECK CARGO DOOR OPEN", [t for _, t in evs])
            self.assertEqual(st["doors"]["side"]["state"], "open")
            now = 610.0
            while not st["aboard"]:
                now += 30
                loading.tick(AC, plan, res, st, now, rng, psx_doors={"side": "open"})
            for _ in range(40):
                now += 30
                loading.tick(AC, plan, res, st, now, rng, psx_doors={"side": "open"})
            self.assertEqual(st["psx_doors"]["side"], "closing")            # (asked; PSX still has it open)
            self.assertNotEqual(st["phase"], "done")
            loading.tick(AC, plan, res, st, now + 60, rng, psx_doors={"side": "closed"})
            self.assertEqual(st["phase"], "done")

    def test_tipped_by_the_real_fuel(self):
        # 20 t right at the back (as if wrongly loaded): on its tail with no or some fuel, not with the centre tank full
        plan, res = make([pmc(i, p, kg=4800) for i, p in enumerate(["RL", "RR", "SL", "SR"])], rem=0, planned=160000)
        st = loading.start(AC, plan, res, 0.0, random.Random(0))
        st["aboard"] = {i: True for i in res["placed"]}
        self.assertTrue(loading.tipped(AC, plan, res, st, 0))                # (nobody fuelled)
        self.assertFalse(loading.tipped(AC, plan, res, st, 160000))
        self.assertFalse(loading.tipped(AC, plan, res, st, None))            # (fuel unknown: no verdict)
        st["strut"] = True
        self.assertFalse(loading.tipped(AC, plan, res, st, 0))
        # (psxhacks' fuzzing) a nose wheel tiedown holds it down -- up to what it can take
        st["strut"] = False
        plan["tiedown"] = True
        self.assertFalse(loading.tipped(AC, plan, res, st, 0))
        with mock.patch.object(AC, "tiedown_max", 1):
            self.assertTrue(loading.tipped(AC, plan, res, st, 0))

    def test_event_times(self):
        plan, res = make([pmc(1, "CL")])
        rng = random.Random(0)
        with self.quiet():
            st = loading.start(AC, plan, res, 0.0, rng, speed=60)
            ev = loading.tick(AC, plan, res, st, 60.0, rng)              # (an hour of loading in one tick)
        self.assertEqual(len(st["_ev_times"]), len(ev))
        self.assertEqual(st["_ev_times"], sorted(st["_ev_times"]))
        self.assertGreater(st["_ev_times"][-1] - st["_ev_times"][0], 300)  # (spread over the simulated time)

    def test_crew_inspection_and_fixes(self):
        plan, res = make(model.preset("cars", random.Random(1)))
        rng = random.Random(3)
        with self.quiet(), mock.patch.multiple(loading, FIND_LASHED=1.0, FIND_PLAIN=0.0):
            st = loading.start(AC, plan, res, 0.0, rng)
            now = 0.0
            self.assertEqual(loading.inspect(plan, res, st, rng), [])        # (not before loading is done)
            evs = []
            while st["phase"] != "done":
                now += 60
                evs += loading.tick(AC, plan, res, st, now, rng)
            # (Mats) the inspection starts by itself once the last ULD is strapped down
            self.assertTrue(any(t.startswith("LAST ULD SECURED") for _, t in evs))
            while loading.inspection_busy(st):
                now += 60
                loading.tick(AC, plan, res, st, now, rng)
            found = st["inspection"]["findings"]
            by = {ld["id"]: ld for ld in plan["loads"]}
            lashed = {i for i in st["aboard"] if res["placed"][i]["deck"] == "main" and loading._lashed(by[i])}
            self.assertEqual({f["id"] for f in found}, lashed)                # (every lashed load, at 100 %)
            self.assertTrue(any(i.startswith("CAR") for i in lashed))
            t0 = st["t"]
            self.assertEqual(len(loading.fix(st, rng)), len(found))
            ends = sorted(f["until"] for f in found)
            self.assertGreater(ends[-1] - t0, len(found) * loading.FIX_S[0] - 1)   # (one after another)
            while loading.inspection_busy(st):
                now += 60
                loading.tick(AC, plan, res, st, now, rng)
            self.assertTrue(all(f["state"] == "fixed" for f in found))
            loading.inspect(plan, res, st, rng)                               # (and the crew may look again)
            self.assertEqual(st["inspection"]["rounds"], 2)

    def test_loader_breakdown_and_replacement(self):
        plan, res = make([pmc(1, "CL"), pmc(2, "DL")])
        rng = random.Random(0)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=1.0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, REPAIR_S=(1200, 1200)):
            st = loading.start(AC, plan, res, 0.0, rng)
            now = 0.0
            while not st["doors"]["side"].get("broken"):
                now += 30
                loading.tick(AC, plan, res, st, now, rng)
            b = st["doors"]["side"]["broken"]
            left = b["until"] - st["t"]
            ev = loading.decide(AC, plan, res, st, "replace_loader", rng, ["side"])
            self.assertTrue(any("REPLACEMENT LOADER ORDERED" in t for _, t in ev))
            self.assertLess(b["until"] - st["t"], left)                       # (sooner than the repair)
            self.assertEqual(b["until"] - st["t"], loading.REPLACEMENT_S)
            evs = []
            while st["doors"]["side"].get("broken") is b:
                now += 30
                evs += loading.tick(AC, plan, res, st, now, rng)
            self.assertTrue(any("REPLACEMENT LOADER IN POSITION" in t for _, t in evs))

    def test_speed(self):
        plan, res = make([pmc(1, "CL")])
        rng = random.Random(0)
        st = loading.start(AC, plan, res, 0.0, rng, speed=10)
        loading.tick(AC, plan, res, st, 6.0, rng)
        self.assertAlmostEqual(st["t"], 60.0)
        loading.tick(AC, plan, res, st, 12.0, rng, paused=True)
        self.assertAlmostEqual(st["t"], 60.0)                              # (paused: time stands still)


class TestStuckLoading(unittest.TestCase):
    """(Mats: "CAR3 NEXT WOULD GIVE NOSE GEAR OVERLOADED" froze a loading; Offload with nothing chosen did nothing)."""

    def run_with(self, blocked_until):
        plan, res = make([pmc(i) for i in range(6)], 0, 0)
        first = res["order"][0]
        real = loading._safe

        def fake_safe(ac, plan_, st, items, extra_in=(), extra_out=()):
            if first in extra_in and len(st["aboard"]) < blocked_until:
                return "NOSE GEAR OVERLOADED (TEST)"
            return real(ac, plan_, st, items, extra_in, extra_out)
        real_order = loading.sequence.find_order

        def fake_order(ac, plan_, items, before, mode, base=()):
            # (consistent with fake_safe: a re-sequence puts it after the others while it can't go yet)
            order, why = real_order(ac, plan_, items, before, mode, base)
            if order and first in order and len(base) < blocked_until:
                if blocked_until > 50:
                    return None, "NOSE GEAR OVERLOADED (TEST)"
                order = [x for x in order if x != first] + [first]
            return order, why
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0), \
                mock.patch.object(loading, "_safe", fake_safe), \
                mock.patch.object(loading.sequence, "find_order", fake_order), \
                mock.patch.object(loading, "_in_the_way", lambda *a: []):
            # (the fake re-sequence puts the first ULD last, behind the others: not the path check's business here)
            st = loading.start(AC, plan, res, 0.0, rng)
            evs = run(plan, res, st, rng, decide=lambda st_: "leave")
        return st, evs, first

    def test_resequenced_instead_of_stuck(self):
        st, evs, first = self.run_with(3)               # (it can go once a few others are in)
        self.assertEqual(st["phase"], "done")
        self.assertIn(first, st["aboard"])
        self.assertTrue(any("RE-SEQUENCED" in t for _, t in evs))
        self.assertFalse(any(k == "decision" for k, _ in evs))

    def test_an_old_stuck_question_is_looked_at_again(self):
        # (a loading saved with the old "offload/abort" question carries on after the deploy)
        plan, res = make([pmc(i) for i in range(4)], 0, 0)
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            st["decision"] = {"kind": "stuck", "id": res["order"][0], "why": "X", "text": "X",
                              "options": ["offload", "abort"]}
            run(plan, res, st, rng)
        self.assertEqual((st["phase"], st["decision"]), ("done", None))

    def test_stuck_for_good_asks_and_leave_it_behind(self):
        st, evs, first = self.run_with(99)              # (never safe): asked, left behind, the rest goes on
        self.assertTrue(any(k == "decision" and "LEAVE IT BEHIND" in t for k, t in evs))
        self.assertEqual(st["phase"], "done")
        self.assertIn(first, st["missing"])
        self.assertEqual(len(st["aboard"]), 5)


class TestQuestionsAndTheLoadmaster(unittest.TestCase):
    def loading_with_delays(self, auto):
        plan, res = make([pmc(i) for i in range(8)], 0, 0)
        rng = random.Random(4)
        with mock.patch.multiple(loading, NO_SHOW=0.5, DELAYED_SHARE=1.0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            st["auto"] = auto
            now, evs = 0.0, []
            while st["phase"] != "done" and now < 6 * 3600:
                now += 30
                evs += loading.tick(AC, plan, res, st, now, rng)
                if st["decision"] and not auto:
                    break
        return plan, res, st, evs, rng

    def test_work_goes_on_while_asking(self):
        # (Mats) a question holds up only new ULDs: tie-downs under way finish meanwhile
        plan, res, st, evs, rng = self.loading_with_delays(False)
        self.assertIsNotNone(st["decision"])
        t0, securing0 = st["t"], dict(st.get("securing", {}))
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            loading.tick(AC, plan, res, st, st["wall"] + 1800, rng)
        self.assertGreater(st["t"], t0)                                  # (time goes on)
        self.assertIsNotNone(st["decision"])                             # (still asking)
        if securing0:
            self.assertFalse(set(securing0) & set(st.get("securing", {})))   # (those tie-downs finished)

    def test_the_loadmaster_decides(self):
        # (Mats: the crew went to make food) no question waits; never an abort
        plan, res, st, evs, rng = self.loading_with_delays(True)
        self.assertEqual(st["phase"], "done")
        self.assertIsNone(st["decision"])
        self.assertTrue(any(t.startswith("LOADMASTER DECIDED") for _, t in evs))
        self.assertFalse(any("ABORT" in t for _, t in evs if t.startswith("LOADMASTER")))


class TestTeamsAndTrouble(unittest.TestCase):
    """(Mats) the handling team's experience, how often the cargo causes trouble, and heavier-than-declared cargo."""

    def test_selectors_scale_the_odds(self):
        st = {"crew": "rookie", "trouble": "many"}
        self.assertAlmostEqual(loading._odds(st, "STUCK"), loading.STUCK * 2.5)
        self.assertAlmostEqual(loading._odds(st, "NO_SHOW"), loading.NO_SHOW * 2.5)
        st = {"crew": "experienced", "trouble": "few"}
        self.assertAlmostEqual(loading._odds(st, "JAMMED"), loading.JAMMED * 0.3)
        self.assertAlmostEqual(loading._odds(st, "WEIGHT_OFF"), loading.WEIGHT_OFF * 0.3)
        self.assertAlmostEqual(loading._odds({}, "STUCK"), loading.STUCK)
        self.assertGreater(loading._pace({"crew": "rookie"}), loading._pace({"crew": "experienced"}))

    def load(self, loads, auto=False, **odds):
        plan, res = make(loads, 0, 0)
        rng = random.Random(3)
        quiet = dict(NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0)
        quiet.update(odds)
        with mock.patch.multiple(loading, **quiet):
            st = loading.start(AC, plan, res, 0.0, rng)
            st["auto"] = auto
            evs = run(plan, res, st, rng)
        return st, evs

    def test_heavier_at_the_door_and_in_the_paperwork(self):
        st, evs = self.load([pmc(i) for i in range(6)], WEIGHT_OFF=1.0)
        self.assertTrue(any(t.startswith("GROUND CREW: ") for _, t in evs))
        st, evs = self.load([pmc(i) for i in range(6)], PAPERWORK=1.0, PAPERWORK_S=(10, 20))
        texts = [t for _, t in evs]
        self.assertTrue(any("PAPERWORK CHECK" in t for t in texts))
        self.assertTrue(any(x["why"] == "WEIGHT (PAPERWORK)" and x["kg"] > 0 for x in st["lmc"]))
        self.assertEqual(st["phase"], "done")

    def test_too_heavy_after_the_paperwork_comes_off(self):
        # over the MZFW once the paperwork's found it heavier: asked; the loadmaster takes it off again
        loads = [pmc(i) for i in range(4)]
        with mock.patch.object(AC, "mzfw", AC.dow_kg + 4 * 3000 + 20):
            st, evs = self.load(loads, auto=True, PAPERWORK=1.0, PAPERWORK_S=(10, 20))
        texts = [t for _, t in evs]
        self.assertTrue(any("HEAVIER THAN DECLARED, AND NOW ZFW OVER THE MAXIMUM" in t for t in texts))
        self.assertTrue(any(t.startswith("LOADMASTER DECIDED (FLIGHT LOADMASTER)") and "TAKE IT OFF" in t for t in texts))
        self.assertTrue(st["offloaded"])


    def test_weighed_at_the_door_over_the_position_limit_is_left_behind(self):
        # (psxhacks' campaign, seed 35) weighed heavier at the door than its position takes: asked, and the loadmaster
        # leaves it behind -- it went in and was flown there
        over = 0
        for seed in range(6):
            plan, res = make([pmc(1, "CR", kg=4700), pmc(2), pmc(3)], 0, 0)
            rng = random.Random(seed)
            with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=1.0, PAPERWORK=0, EXTRA=0):
                st = loading.start(AC, plan, res, 0.0, rng)
                st["auto"] = True
                evs = run(plan, res, st, rng)
            self.assertEqual(st["phase"], "done")
            if st["kg"]["P1"] > 4808:
                self.assertIn("P1", st["missing"])
                self.assertNotIn("P1", st["aboard"])
                self.assertTrue(any("TOO HEAVY FOR ITS POSITION" in t for _, t in evs))
                over += 1
        self.assertGreater(over, 0)

    def test_paperwork_over_the_position_limit_is_asked(self):
        # (psxhacks' campaign, seed 6) heavier in the paperwork than its position (CR: 4,808 kg) takes: asked, and the
        # loadmaster takes it off -- it was flown there
        loads = [pmc(1, "CR", kg=4600), pmc(2), pmc(3)]
        st, evs = self.load(loads, auto=True, PAPERWORK=1.0, PAPERWORK_S=(10, 20))
        texts = [t for _, t in evs]
        self.assertTrue(any("HEAVIER THAN DECLARED, AND NOW OVER THE LIMIT OF POSITION CR" in t for t in texts), texts)
        self.assertIn("P1", st["offloaded"])

class TestDoorsReopen(unittest.TestCase):
    """(psxhacks' fuzzing, 2026-11-28) a late ULD re-planned to a door that had closed: P11 sat in the closed side
    door's queue and the loading never ended."""

    def test_a_closed_door_with_something_queued_opens_again(self):
        plan, res = make([pmc(i) for i in range(4)])
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
            self.assertEqual(st["phase"], "done")
            i = res["order"][-1]                     # (as if it were still to come by the closed door)
            st["aboard"].pop(i)
            st.get("securing", {}).pop(i, None)
            door = res["doors"][i]
            st["doors"][door]["queue"] = [i]
            st["phase"] = "loading"
            evs = run(plan, res, st, rng, until=st["t"] + 4 * 3600)
        self.assertTrue(any("TO BE OPENED AGAIN FOR " + i in t for _, t in evs))
        self.assertIn(i, st["aboard"])
        self.assertEqual(st["phase"], "done")

    def test_a_door_done_with_nothing_timed_to_come_still_closes(self):
        # (seed 2) "leave it behind" emptied the nose door's queue with nothing else pending: it stayed open for ever
        plan, res = make([pmc(i) for i in range(2)])
        st = loading.start(AC, plan, res, 0.0, random.Random(1))
        for d in st["doors"].values():
            d.update(state="open", loader=True, queue=[], job=None, until=None, open_at=None, after_side=False)
        st["aboard"] = {i: True for i in res["order"]}
        st["phase"] = "loading"
        evs = loading.tick(AC, plan, res, st, 10.0, random.Random(1))
        self.assertTrue(any("CLOSING" in t for _, t in evs))
        run(plan, res, st, random.Random(1), until=3600)
        self.assertEqual(st["phase"], "done")

    def test_later_stops_first_never_waits_in_a_circle(self):
        # (seeds 4/6/9/10) each door's next waited for later-stop cargo behind the other door's next: nothing moved
        st = {"late": {}, "doors": {
            "side": {"state": "open", "loader": True, "queue": ["A1", "A2"]},
            "nose": {"state": "open", "loader": True, "queue": ["B1", "B2"]}}}
        rank = {"A1": 1, "A2": 2, "B1": 1, "B2": 2}
        self.assertFalse(loading._later_first(st, rank, "side", "A1"))
        self.assertFalse(loading._later_first(st, rank, "nose", "B1"))
        st["doors"]["nose"]["queue"] = ["B2", "B1"]                    # (later-stop cargo next at the nose door)
        self.assertTrue(loading._later_first(st, rank, "side", "A1"))
        self.assertFalse(loading._later_first(st, rank, "nose", "B2"))

    def test_a_replan_to_a_door_not_used_yet_opens_it(self):
        plan, res = make([pmc(i) for i in range(4)])
        st = loading.start(AC, plan, res, 0.0, random.Random(1))
        unused = next(d for d in ("nose", "side") if d not in st["doors"])
        i = res["order"][0]
        res["doors"][i] = unused
        loading._set_queues(st, res, res["order"])
        self.assertEqual(st["doors"][unused]["queue"], [i])
        self.assertEqual(st["doors"][unused]["state"], "closed")
        self.assertIsNotNone(st["doors"][unused]["open_at"])


class TestAlreadyUnsafe(unittest.TestCase):
    """(psxhacks' fuzzing, 2026-11-28) the paperwork found an aft ULD heavier: the aircraft was already at tail tip
    risk, so every job was blocked -- taking it off and loading forward cargo too -- and the loading never ended."""

    def setUp(self):
        self.plan, _ = make([], 54000, 54000)
        self.items = {"AFT": {"kg": 5000, "arm": 2226.0}, "FWD": {"kg": 3000, "arm": 400.0},
                      "AFT2": {"kg": 2000, "arm": 2100.0}}
        self.st = {"mode": "any", "aboard": {"AFT": True}, "kg": {}, "doors": {}}

    def test_a_job_that_makes_it_less_unsafe_may_go(self):
        self.assertIsNotNone(loading._safe(AC, self.plan, self.st, self.items))           # (already unsafe)
        self.assertTrue(loading._better(AC, self.plan, self.st, self.items, "AFT", "out"))
        self.assertTrue(loading._better(AC, self.plan, self.st, self.items, "FWD", "in"))
        self.assertFalse(loading._better(AC, self.plan, self.st, self.items, "AFT2", "in"))

    def test_not_when_safe(self):
        self.st["aboard"] = {}
        self.assertFalse(loading._better(AC, self.plan, self.st, self.items, "AFT2", "in"))

    def test_the_loadmaster_goes_on_to_the_nose_door(self):
        # the main deck door's next ULD is blocked: the nose door, waiting for it to get going, opens anyway
        plan, res = make([pmc(i) for i in range(4)])
        st = loading.start(AC, plan, res, 0.0, random.Random(1))
        st["doors"]["nose"] = {"state": "closed", "until": None, "queue": ["X"], "job": None, "loader": False,
                               "open_at": None, "after_side": True}
        st["doors"]["side"].update(state="open", loader=True, queue=[res["order"][0]], job=None)
        items, by = loading._items(res, plan), {ld["id"]: ld for ld in plan["loads"]}
        with mock.patch.object(loading, "_safe", lambda *a, **k: "TAIL TIP RISK"), \
                mock.patch.object(loading, "_better", lambda *a, **k: False):
            loading._start_jobs(AC, plan, res, st, items, by, random.Random(1), [])
        self.assertTrue(st.get("side_started"))


class TestExtraThenDelayed(unittest.TestCase):
    def test_extra_pallets_accepted_and_a_delay_in_the_same_tick(self):
        # (psxhacks' fuzzing, seed 65) the loadmaster accepted X1 and the next ULD was delayed in the same tick: the
        # re-plan looked X1 up in the tick's stale loads -- KeyError, every tick
        plan, res = make([pmc(i) for i in range(10)])
        rng = random.Random(3)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=1.0):
            st = loading.start(AC, plan, res, 0.0, rng)
            now = 0.0
            while not (st["decision"] and st["decision"]["kind"] == "extra") and now < 4 * 3600:
                now += 30
                loading.tick(AC, plan, res, st, now, rng)
                if st["decision"] and st["decision"]["kind"] != "extra":
                    st["decision"] = None
        self.assertEqual(st["decision"]["kind"], "extra")
        st["auto"] = True
        with mock.patch.multiple(loading, NO_SHOW=1.0, DELAYED_SHARE=1.0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0,
                                 PAPERWORK=0, EXTRA=0):
            for _ in range(20):
                now += 30
                loading.tick(AC, plan, res, st, now, rng)
        self.assertTrue(any(ld["id"].startswith("X") for ld in plan["loads"]))


class TestNoseGearJack(unittest.TestCase):
    def test_heavy_nose_door_load_gets_a_jack(self):
        # (Boeing's WBM, via Mats) over 50,000 lb through the nose door: a nose gear jack first; on the loadsheet
        eng = {"id": "ENG", "uld": "OUT", "kg": 26000, "l": 300, "w": 130, "h": 94, "code": "HEA", "desc": "Big engine"}
        plan, res = make([eng] + [pmc(i) for i in range(6)], 20000, 60000)
        self.assertTrue(res["ok"], (res["problems"], res["unplaced"]))
        self.assertEqual(res["doors"]["ENG"], "nose")
        self.assertEqual(loading.nose_jack(plan, res), ["ENG"])
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            evs = run(plan, res, st, rng)
        self.assertTrue(any("NOSE GEAR JACK" in t for _, t in evs))
        self.assertIn("REMOVE NOSE GEAR JACK", loading.loadsheet(AC, plan, res, st))


class TestLoaderStaging(unittest.TestCase):
    def test_next_uld_waits_at_the_door_one_moving_inside(self):
        # (Mats, after real loaders: two platforms) the next ULD comes up on the loader while the one before rolls
        # in, and goes in once that one is in place -- never two moving inside through one door
        plan, res = make([pmc(i) for i in range(8)], 0, 0)
        rng = random.Random(2)
        staged, overlap = 0, False
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            now = 0.0
            while st["phase"] != "done" and now < 6 * 3600:
                now += 10
                for _, t in loading.tick(AC, plan, res, st, now, rng):
                    staged += "ON THE LOADER, RAISED" in t
                side = st["doors"].get("side") or {}
                if side.get("next") and side.get("job"):
                    overlap = True
                    self.assertNotEqual(side["next"]["id"], side["job"]["id"])
        self.assertEqual(st["phase"], "done")
        self.assertEqual(len(st["aboard"]), 8)
        self.assertGreater(staged, 0)
        self.assertTrue(overlap)


class TestFuellingAndTheLoadsheet(unittest.TestCase):
    def test_loadmaster_fixes_what_the_inspection_finds(self):
        plan, res = make([pmc(i) for i in range(4)] + [{"id": "CAR1", "uld": "PGA", "kg": 1800, "h": 60,
                                                         "code": "RMD"}], 0, 0)
        rng = random.Random(3)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0,
                                 FIND_LASHED=1.0, FIND_PLAIN=1.0):
            st = loading.start(AC, plan, res, 0.0, rng)
            st["auto"] = True
            now, evs = 0.0, []
            while (st["phase"] != "done" or loading.inspection_busy(st)) and now < 6 * 3600:
                now += 60
                evs += loading.tick(AC, plan, res, st, now, rng)
        texts = [t for _, t in evs]
        self.assertTrue(any("FIX THEM ALL" in t for t in texts))
        self.assertTrue(st["inspection"]["findings"])
        self.assertTrue(all(f["state"] == "fixed" for f in st["inspection"]["findings"]))
        self.assertTrue(loading.sheet_ready(st))


class TestExtraPallets(unittest.TestCase):
    """(Mats) Load Control asks the crew to take an extra pallet or two -- never anything impossible."""

    def load(self, answer=None, auto=False):
        plan, res = make([pmc(i) for i in range(8)], 20000, 60000)
        rng = random.Random(5)
        asked = None
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=1.0):
            st = loading.start(AC, plan, res, 0.0, rng)
            st["auto"] = auto
            now, evs = 0.0, []
            while st["phase"] != "done" and now < 8 * 3600:
                now += 30
                evs += loading.tick(AC, plan, res, st, now, rng)
                if st["decision"] and st["decision"]["kind"] == "extra":
                    asked = dict(st["decision"])
                    evs += loading.decide(AC, plan, res, st, answer, rng)
        return plan, res, st, evs, asked

    def test_accepted_they_come_and_go_in(self):
        plan, res, st, evs, asked = self.load("accept")
        self.assertIsNotNone(asked)
        new = [ld["id"] for ld in asked["offer"]["loads"]]
        self.assertTrue(all(i in [ld["id"] for ld in plan["loads"]] for i in new))     # (in the plan)
        self.assertTrue(all(i in res["placed"] and i in st["aboard"] for i in new))     # (placed, loaded)
        self.assertEqual(st["phase"], "done")
        self.assertTrue(any(x["why"] == "EXTRA (LAST MINUTE)" for x in st["lmc"]))
        w = loading.weights(AC, plan, res, st)
        self.assertIsNone(balance.envelope_check(AC, "zfw", w["zfw_kg"], AC.arm_of_pct(w["zfw_pct"])))

    def test_declined_nothing_changes(self):
        plan, res, st, evs, asked = self.load("decline")
        self.assertIsNotNone(asked)
        self.assertEqual(len(plan["loads"]), 8)
        self.assertEqual((st["phase"], len(st["aboard"])), ("done", 8))

    def test_the_loadmaster_accepts_when_nothing_must_come_off(self):
        plan, res, st, evs, asked = self.load(None, auto=True)
        self.assertTrue(any("LOADMASTER DECIDED" in t and ("ACCEPT" in t or "DECLINE" in t) for _, t in evs))
        self.assertEqual(st["phase"], "done")


class TestWeightThroughTheDoor(unittest.TestCase):
    def test_zfw_counts_once_through_the_door(self):
        # (Mats) the ZFW goes up as a ULD passes the door, not when it's in position; its CG moves as it rolls
        plan, res = make([pmc(1, "CL", kg=4000)], 0, 0)
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            now = 0.0
            while not st["doors"]["side"]["job"]:
                now += 5
                loading.tick(AC, plan, res, st, now, rng)
        j = st["doors"]["side"]["job"]
        span = j["until"] - j["since"]
        st["t"] = j["since"] + 0.1 * span                               # (still on the loader)
        self.assertEqual(loading.weights(AC, plan, res, st)["zfw_kg"], AC.dow_kg)
        st["t"] = j["since"] + 0.3 * span                               # (just through the door, near its arm)
        w1 = loading.weights(AC, plan, res, st)
        self.assertEqual(w1["zfw_kg"], AC.dow_kg + 4000)
        st["t"] = j["since"] + 0.95 * span                              # (nearly at CL, well forward of the door)
        w2 = loading.weights(AC, plan, res, st)
        self.assertLess(w2["zfw_pct"], w1["zfw_pct"])
        self.assertEqual(loading.weights(AC, plan, res, dict(st, doors={}))["zfw_kg"], AC.dow_kg)


class TestUnloading(unittest.TestCase):
    def loaded(self, loads=None, preset="general", seed=3, rem=18000, planned=100000, **kw):
        plan, res = make(loads if loads is not None else model.preset(preset, random.Random(seed)), rem, planned, **kw)
        rng = random.Random(seed)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            now = 0.0
            while st["phase"] != "done":
                now += 60
                loading.tick(AC, plan, res, st, now, rng)
        return plan, res, st, now

    def unload(self, plan, res, st, now, fuel=25000, **patch):
        rng = random.Random(9)
        quiet = dict(NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, HOLD=0, DAMAGE=0, JAMMED=0)
        quiet.update(patch)
        with mock.patch.multiple(loading, **quiet):
            u, why = loading.start_unload(AC, plan, res, st, now, rng, fuel_kg=fuel)
            self.assertIsNotNone(u, why)
            evs = []
            while u["phase"] != "done" and u["t"] < 8 * 3600:
                now += 60
                evs += loading.tick(AC, plan, res, u, now, rng)
                self.assertIsNone(u["decision"])
        return u, evs

    def test_everything_comes_off(self):
        plan, res, st, now = self.loaded()
        u, evs = self.unload(plan, res, st, now)
        self.assertEqual(u["phase"], "done")
        self.assertEqual(u["aboard"], {})
        self.assertEqual(loading.weights(AC, plan, res, u)["zfw_kg"], AC.dow_kg)
        self.assertEqual(len(u["off"]), len(res["order"]))
        self.assertIn("UNLOADING COMPLETE, ALL CARGO DOORS CLOSED", [t for _, t in evs])
        self.assertEqual({d: x for d, x in u["psx_doors"].items() if d != "entry_1l"},
                         {d: "closed" for d in loading.DOOR_NAMES})
        self.assertEqual(u["psx_doors"]["entry_1l"], "open")                # (L1 opened for unloading)
        self.assertTrue(20 * 60 < u["t"] < 3 * 3600, u["t"] / 60)

    def test_nothing_in_the_way_and_never_unsafe(self):
        plan, res, st, now = self.loaded()
        u, _ = self.unload(plan, res, st, now)
        items = loading._items(res, plan)
        off = [x["id"] for x in u["off"]]
        for n, i in enumerate(off):                         # (whatever was in its way was off before it)
            p = sequence.path(AC, items[i], res["doors"][i])
            later = {j for j in off[n + 1:]}
            self.assertFalse(any(set(items[j]["cells"]) & p for j in later), i)
        aboard = dict.fromkeys(off)                         # (and every step safe on the ground)
        for i in off:
            del aboard[i]
            w, arm = balance.weigh(AC, [(st["kg"].get(j, items[j]["kg"]), items[j]["arm"]) for j in aboard], 25000)
            self.assertIsNone(balance.ground_check(AC, w, arm))

    def test_forward_first_would_tip_so_it_doesnt(self):
        # forward ballast with aft cargo: taking the forward one off first sits it on its tail
        plan, res, st, now = self.loaded(loads=[pmc(1, "CL", kg=4800), pmc(2, "SL", kg=3000), pmc(3, "SR", kg=3000)],
                                         rem=0, planned=0)
        u, _ = self.unload(plan, res, st, now, fuel=0)
        off = [x["id"] for x in u["off"]]
        self.assertGreater(off.index("P1"), off.index("P2"))
        self.assertGreater(off.index("P1"), off.index("P3"))

    def test_last_on_first_off(self):
        loads = [pmc(i, code="GEN") for i in range(12)] + [pmc(20, code="PER"), pmc(21, code="MAIL")]
        plan, res, st, now = self.loaded(loads=loads)
        u, _ = self.unload(plan, res, st, now)
        off = [x["id"] for x in u["off"]]
        self.assertLess(max(off.index("P20"), off.index("P21")), 6)

    def unload_leg(self, plan, res, st, now, leg, fuel=25000, **patch):
        rng = random.Random(9)
        quiet = dict(NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, HOLD=0, DAMAGE=0, JAMMED=0)
        quiet.update(patch)
        with mock.patch.multiple(loading, **quiet):
            u, why = loading.start_unload(AC, plan, res, st, now, rng, fuel_kg=fuel, leg=leg)
            self.assertIsNotNone(u, why)
            evs = []
            while u["phase"] != "done" and u["t"] < 8 * 3600:
                now += 60
                evs += loading.tick(AC, plan, res, u, now, rng)
                self.assertIsNone(u["decision"])
        return u, evs

    def test_intermediate_stop_only_its_ulds_come_off(self):
        # (multi-stop) at PANC only PANC's ULDs come off; the through cargo stays where it is
        loads = model.preset("general", random.Random(3))
        for k, ld in enumerate(loads):
            if k % 3 == 0:
                ld["dest"] = "PANC"
        plan, res, st, now = self.loaded(loads=loads, route="ESSA-PANC-RJAA")
        rank = model.stop_rank(plan)
        u, evs = self.unload_leg(plan, res, st, now, 1)
        self.assertEqual(u["stop"], "PANC")
        self.assertEqual(sorted(x["id"] for x in u["off"]), sorted(i for i in res["order"] if rank[i] == 1))
        self.assertEqual(sorted(u["aboard"]), sorted(i for i in res["order"] if rank[i] == 2))
        self.assertEqual(u["phase"], "done")

    def test_rehandled_ulds_go_back_in(self):
        # a PANC pallet pinned at EL behind RJAA pallets at CL and FL: one of them comes off and goes back in
        loads = [pmc(1, "EL", dest="PANC"), pmc(2, "FL"), pmc(3, "CL"), pmc(4, "KL"), pmc(5, "KR")]
        plan, res = make(loads, route="ESSA-PANC-RJAA")
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
        u, evs = self.unload_leg(plan, res, st, st["wall"] + st["t"], 1)
        self.assertEqual([x["id"] for x in u["off"]], ["P1"])
        self.assertTrue(u["rehandle"])
        self.assertEqual(sorted(u["aboard"]), ["P2", "P3", "P4", "P5"])      # (the rehandled one is back aboard)
        texts = [t for _, t in evs]
        self.assertTrue(any("OFF (IN THE WAY), GOES BACK IN LATER" in t for t in texts))
        self.assertEqual(loading.weights(AC, plan, res, u)["zfw_kg"], AC.dow_kg + 4 * 3000)

    def test_no_extra_pallet_offer_while_unloading(self):
        # (psxhacks' campaign, seeds 145/150/289) a rehandled ULD going back in at a stop is "in position" like a loaded
        # one -- it must not bring Load Control's extra-pallet offer: nobody answers it there and the stop never ends
        loads = [pmc(1, "EL", dest="PANC"), pmc(2, "FL"), pmc(3, "CL"), pmc(4, "KL"), pmc(5, "KR")]
        plan, res = make(loads, route="ESSA-PANC-RJAA")
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, res, 0.0, rng)
            run(plan, res, st, rng)
        u, evs = self.unload_leg(plan, res, st, st["wall"] + st["t"], 1, EXTRA=1.0)    # (asserts no decision)
        self.assertTrue(u["rehandle"])
        self.assertEqual(u["phase"], "done")
        self.assertFalse(any("MORE PALLET" in t for _, t in evs))

    def test_holds_and_damage(self):
        plan, res, st, now = self.loaded(preset="light", seed=1)
        u, evs = self.unload(plan, res, st, now, HOLD=1.0, DAMAGE=1.0)
        self.assertEqual(u["phase"], "done")                 # (every hold released in the end)
        self.assertEqual(len(u["held_once"]), len(res["order"]))
        self.assertEqual(len(u["damage"]), len(res["order"]))
        self.assertTrue(any("HELD BY CUSTOMS" in t for _, t in evs))
        self.assertTrue(any("RELEASED BY CUSTOMS" in t for _, t in evs))

    def test_safe_at_every_tick_with_several_doors_at_once(self):
        # (psxhacks' fuzzing, 2026-11-28) an aft ULD came off while a forward one was still on its way out: every
        # combination of the jobs under way finishing or not is checked, outgoing ones too
        quiet = dict(NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, HOLD=0, DAMAGE=0, JAMMED=0)
        for preset, seed in (("cars", 2), ("general", 3), ("engine", 5), ("general", 7), ("cars", 11)):
            plan, res, st, now = self.loaded(preset=preset, seed=seed)
            rng = random.Random(seed)
            with mock.patch.multiple(loading, **quiet):
                u, why = loading.start_unload(AC, plan, res, st, now, rng, fuel_kg=10000, teams=3)
                self.assertIsNotNone(u, why)
                items = loading._items(res, plan)
                while u["phase"] != "done" and u["t"] < 8 * 3600:
                    now += 20
                    loading.tick(AC, plan, res, u, now, rng)
                    w, arm = balance.weigh(AC, [(u["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in u["aboard"]],
                                           10000)
                    self.assertIsNone(balance.ground_check(AC, w, arm, plan["tiedown"]), (preset, seed, len(u["aboard"])))
            self.assertEqual(u["phase"], "done", (preset, seed))

    def test_a_load_still_going_out_counts(self):
        # (psxhacks' fuzzing) F (forward, heavy) on its way out by one door, A (aft) about to go out by another: A off
        # while F is still aboard sits the CG forward of the ground limit -- so A waits
        plan, _ = make([], 10000, 10000)
        items = {"F": {"kg": 15000, "arm": 300.0}, "A": {"kg": 3000, "arm": 2100.0}}
        st = {"unload": True, "fuel_actual": 10000, "aboard": {"F": True, "A": True}, "kg": {}, "doors": {}}
        self.assertIsNone(loading._safe(AC, plan, st, items))
        self.assertIsNotNone(loading._safe(AC, plan, st, items, extra_out=["F", "A"]))
        self.assertIsNone(loading._safe(AC, plan, st, items, extra_out=["F"]))      # (F first is fine)

    def test_unloads_by_the_door_with_least_in_the_way(self):
        # (psxhacks, 2026-11-28) a ULD at the front loaded by the side door (a late-ULD swap) needn't wait for everything
        # between it and that door: unloading may use the nose door
        from frankencargo.engine import fit
        plan, res, st, now = self.loaded()
        items = loading._items(res, plan)
        by = {ld["id"]: ld for ld in plan["loads"]}
        front = min((i for i in st["aboard"] if items[i]["deck"] == "main" and "nose" in fit.main_doors(AC, by[i])),
                    key=lambda i: min(c[1] for c in items[i]["cells"]))
        res["doors"][front] = "side"
        loaded_by = {i: res["doors"][i] for i in st["aboard"]}
        self.assertEqual(loading._unload_doors(AC, by, items, list(st["aboard"]), loaded_by)[front], "nose")
        u, _ = self.unload(plan, res, st, now)
        self.assertEqual(u["phase"], "done")

    def test_a_swapped_uld_gets_a_door_clear_of_cargo_aboard(self):
        # (psxhacks, 2026-11-28) the late-ULD swap gave a front position the side door, through all the cargo aboard
        from frankencargo.engine import fit
        ld = model.clean_plan(AC, {"loads": [pmc(1)], "fuel_remaining": 0, "fuel_planned": 0})["loads"][0]
        cs = [c for c in fit.candidates(AC, ld) if c["deck"] == "main" and "nose" in c["doors"]]
        front = min(cs, key=lambda c: min(x[1] for x in c["cells"]))
        side = sequence.path(AC, {"cells": [tuple(x) for x in front["cells"]]}, "side")
        self.assertEqual(loading._clear_door(AC, front, set(), prefer="side"), "side")
        self.assertEqual(loading._clear_door(AC, front, side, prefer="side"), "nose")
        # (seed 8) a lower deck placement: its hold's door, only if the way is clear (AKE1 rolled past P50)
        aft = {"deck": "AFT", "cells": [("AFT", 4, "L")], "doors": ["AFT"]}
        way = sequence.path(AC, aft, "AFT")
        self.assertEqual(loading._clear_door(AC, aft, set()), "AFT")
        if way:
            self.assertIsNone(loading._clear_door(AC, aft, way))

    def test_waits_for_what_another_door_has_still_to_take_off(self):
        # (seed 16) PIPE1 aboard in the side doorway, due off by the nose door: P15 doesn't go out by the side door first
        items = {"PIPE1": {"deck": "main", "cells": [("main", r, "L") for r in (10, 11, 12, 13)], "kg": 4200,
                           "arm": 1659.0},
                 "P15": {"deck": "main", "cells": [("main", 13, "R")], "kg": 3670, "arm": 1848.0}}
        st = {"aboard": {"PIPE1": True, "P15": True}}
        self.assertEqual(loading._in_the_way(AC, st, items, "P15", "side"), ["PIPE1"])
        self.assertEqual(loading._in_the_way(AC, st, items, "PIPE1", "nose"), [])
        del st["aboard"]["PIPE1"]
        self.assertEqual(loading._in_the_way(AC, st, items, "P15", "side"), [])

    def unsafe_unless(self, kind, why):
        """find_unload_order with no safe order unless this support is used."""
        real = sequence.find_unload_order

        def fake(ac, plan, items, fuels, tiedown, base=(), jack=False):
            if (kind == "jack" and jack) or (kind == "tiedown" and tiedown):
                return real(ac, plan, items, fuels, tiedown, base=base, jack=jack)
            return None, why
        return mock.patch.object(sequence, "find_unload_order", fake)

    def test_no_safe_order_a_nose_gear_jack_first(self):
        # (Mats) CG too far forward whatever the order: a nose gear jack is put under the nose axle first, then
        # unloading goes on with the forward ground limit relaxed
        plan, res, st, now = self.loaded(preset="light", seed=1)
        with self.unsafe_unless("jack", "AFTER 4 OFF, TAKING P1 OFF: CG 7.2% MAC FORWARD OF THE GROUND LIMIT 8.0"):
            u, evs = self.unload(plan, res, st, now)
        self.assertEqual(u["support"]["kind"], "jack")
        self.assertIn("NOSE GEAR JACK", u["support"]["text"])
        self.assertTrue(u["support"]["ready"])
        self.assertEqual(loading._ground(plan, u), (False, True))
        self.assertTrue(any("NOSE GEAR JACK UNDER THE NOSE AXLE IS IN PLACE" in t for _, t in evs))
        self.assertTrue(u["off"] and all(x["t"] >= u["support"]["until"] for x in u["off"]))   # (nothing off before)
        self.assertEqual(u["phase"], "done")
        self.assertEqual(u["aboard"], {})

    def test_no_safe_order_a_temporary_tiedown_first(self):
        # (Mats) too far aft at an airport without a nose wheel tiedown: a temporary one, which takes longer
        plan, res, st, now = self.loaded(preset="light", seed=1)
        self.assertFalse(plan["tiedown"])
        with self.unsafe_unless("tiedown", "AFTER 2 OFF, TAKING P3 OFF: TAIL TIP RISK: NOSE GEAR 900 KG (MIN 9000)"):
            u, evs = self.unload(plan, res, st, now)
        self.assertEqual(u["support"]["kind"], "tiedown")
        self.assertGreaterEqual(u["support"]["until"], loading.TEMP_TIEDOWN_S[0])
        self.assertEqual(loading._ground(plan, u), (True, False))
        self.assertTrue(any("TEMPORARY NOSE WHEEL TIEDOWN IS IN PLACE" in t for _, t in evs))
        self.assertEqual(u["phase"], "done")

    def test_stuck_while_unloading_arranges_support_then_asks_wait_or_abort(self):
        # (psxhacks' fuzzing, seed 82) stuck midway through an unloading: not "leave it behind" -- a temporary tiedown
        # (too far aft, none at the airport), and only after that a question: wait or abort
        plan, res, st, now = self.loaded(preset="light", seed=1)
        rng = random.Random(1)
        u, why = loading.start_unload(AC, plan, res, st, now, rng, fuel_kg=25000)
        self.assertIsNotNone(u, why)
        ev = []
        with mock.patch.object(loading, "_safe", lambda *a, **k: "TAIL TIP RISK: TEST"), \
                mock.patch.object(loading, "_better", lambda *a, **k: False):
            for d in u["doors"].values():
                d.update(state="open", loader=True)
            u["untied"] = {i: True for i in u["aboard"]}
            items, by = loading._items(res, plan), {ld["id"]: ld for ld in plan["loads"]}
            loading._start_jobs(AC, plan, res, u, items, by, rng, ev)
            self.assertEqual(u["support"]["kind"], "tiedown")
            self.assertIsNone(u["decision"])
            u["_reseq"] = None
            loading._start_jobs(AC, plan, res, u, items, by, rng, ev)
            self.assertIsNone(u["decision"])                # (the tiedown is on its way: nothing asked yet)
            u["support"]["ready"], u["_reseq"] = True, None
            loading._start_jobs(AC, plan, res, u, items, by, rng, ev)
        self.assertEqual(u["decision"]["options"], ["wait", "abort"])
        self.assertTrue(u["decision"]["after_support"])
        loading.auto_decide(AC, plan, res, dict(u, auto=True), rng)
        loading.decide(AC, plan, res, u, "wait", rng)
        self.assertIsNone(u["decision"])

    def test_no_safe_order_and_no_support_helps(self):
        plan, res, st, now = self.loaded(preset="light", seed=1)
        with mock.patch.object(sequence, "find_unload_order", lambda *a, **k: (None, "AS IT STANDS: CG 5.0% MAC FORWARD")):
            u, why = loading.start_unload(AC, plan, res, st, now, random.Random(1), fuel_kg=25000)
        self.assertIsNone(u)
        self.assertEqual(why, "AS IT STANDS: CG 5.0% MAC FORWARD")

    def test_estimate(self):
        plan, res, st, now = self.loaded(preset="cars", seed=2)
        rng = random.Random(4)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0, HOLD=0, DAMAGE=0,
                                 JAMMED=0):
            u, _ = loading.start_unload(AC, plan, res, st, now, rng, fuel_kg=25000)
            first = loading.remaining_s(plan, res, u)
            while u["phase"] != "done":
                now += 60
                loading.tick(AC, plan, res, u, now, rng)
        self.assertLess(abs(first - u["t"]) / u["t"], 0.05)


class TestVirtualAircraft(unittest.TestCase):
    def test_fuel_truck_at_the_time_acceleration(self):
        # (Mats) the simulated aircraft's fuelling runs at the loading's speed
        from frankencargo.engine import virtual
        for speed in (1, 10):
            v = virtual.new(AC, 10000, 0.0)
            v["refuel_to"] = 100000.0                                           # (the fuel truck connected)
            virtual.tick(AC, v, 60.0, speed)
            self.assertAlmostEqual(v["fuel_kg"], 10000 + virtual.REFUEL_KG_S * 60 * speed, delta=1)

    def test_a_nose_wheel_tiedown_holds_the_simulated_aircraft(self):
        # (psxhacks' fuzzing) up to what the tiedown takes, it's not on its tail
        from frankencargo.engine import virtual
        v = virtual.new(AC, 0, 0.0)
        v["zfw_kg"], v["cg_pct_mac"] = AC.dow_kg + 20000, 48.0
        self.assertTrue(virtual.gross(AC, v)["tipped"])
        v["tiedown"] = True
        g = virtual.gross(AC, v)
        self.assertLess(g["nose_gear_kg"], 0)
        self.assertGreater(g["nose_gear_kg"], -AC.tiedown_max)
        self.assertFalse(g["tipped"])

    def test_power_doors_fuel_and_tipping(self):
        from frankencargo.engine import virtual
        v = virtual.new(AC, 10000, 0.0)
        self.assertEqual(virtual.power_ok(v), (False, "NO GROUND POWER OR APU"))
        virtual.receive(v, {"type": "cargo_state", "zfw_kg": AC.dow_kg, "cg_pct_mac": 29.0, "doors": {"side": "opening"}})
        virtual.tick(AC, v, 100.0)
        self.assertEqual(v["doors"]["side"]["state"], "closed")                     # (no power: nothing moves)
        virtual.control(v, "apu_start", 100.0)
        virtual.tick(AC, v, 150.0)
        self.assertEqual(virtual.power_ok(v)[1], "APU STARTING")
        out = virtual.tick(AC, v, 200.0)
        self.assertEqual(virtual.power_ok(v), (True, None))                          # (APU running: gen AVAIL)
        self.assertIn("SIDE DOOR OPENING", out)
        out = virtual.tick(AC, v, 260.0)
        self.assertIn("SIDE DOOR OPEN", out)
        self.assertEqual(virtual.telemetry(AC, v)["cargo_doors"]["side"], "open")
        # a lot of cargo aft and no fuel: it sits on its tail
        virtual.receive(v, {"type": "cargo_state", "zfw_kg": AC.dow_kg + 30000, "cg_pct_mac": 60.0, "doors": {}})
        self.assertIn("THE AIRCRAFT HAS SAT DOWN ON ITS TAIL!", virtual.tick(AC, v, 261.0))
        virtual.refuel(v, 60000)
        virtual.tick(AC, v, 261.0 + 50 * 60)
        self.assertAlmostEqual(v["fuel_kg"], 60000)
        virtual.receive(v, {"type": "psx_print", "text": "HELLO"})
        self.assertEqual(v["printouts"][-1]["text"], "HELLO")


if __name__ == "__main__":
    unittest.main()


class TestLadder(unittest.TestCase):
    # (Mats) the upper deck ladder: down until a ULD is moved past it, then up until none more must pass and the
    # positions around it are filled and strapped down
    def test_ladder(self):
        from frankencargo.engine import loading as ld
        plan = {"loads": [{"id": i, "kg": 1000} for i in ("F", "B", "A", "Q")]}
        result = {"placed": {"F": {"arm": 215, "deck": "main"}, "B": {"arm": 440, "deck": "main"},
                             "A": {"arm": 1500, "deck": "main"}, "Q": {"arm": 300, "deck": "lower"}}}
        door = lambda job=None, queue=(): {"job": {"id": job} if job else None, "queue": list(queue)}
        lad = lambda doors, **kw: ld.ladder(result, plan, dict({"doors": doors, "aboard": []}, **kw))
        self.assertEqual(lad({"side": door(queue=["A", "F", "B"])}), "down")           # (L1 open, nothing past it yet)
        self.assertEqual(lad({"side": door(job="A", queue=["F", "B"])}, aboard=[]), "down")
        self.assertEqual(lad({"side": door(job="F", queue=["B"])}, aboard=["A"]), "up")  # (moving one past it)
        self.assertEqual(lad({"side": door(queue=["B"])}, aboard=["A", "F"]), "up")     # (more to pass: stays up)
        self.assertEqual(lad({"side": door()}, aboard=["A", "F", "B"], securing={"B": {}}), "up")   # (B by it: strapping)
        self.assertEqual(lad({"side": door()}, aboard=["A", "F", "B"]), "down")         # (all in and strapped down)
        self.assertEqual(lad({"nose": door(queue=["A"])}), "down")
        self.assertEqual(lad({"nose": door(job="A")}), "up")
        self.assertEqual(lad({"lower_fwd": door(job="Q")}), "down")
        # unloading: up from the first ULD out past it until no more must pass
        un = dict(unload=True)
        self.assertEqual(lad({"side": door(queue=["F", "B"])}, aboard=["F", "B", "A"], **un), "down")
        self.assertEqual(lad({"side": door(job="F", queue=["B"])}, aboard=["F", "B", "A"], **un), "up")
        self.assertEqual(lad({"side": door(queue=["B"])}, aboard=["B", "A"], **un), "up")
        self.assertEqual(lad({"side": door(queue=["A"])}, aboard=["A"], **un), "down")


class TestWayOutOrder(unittest.TestCase):
    def test_one_in_anothers_way_comes_out_first(self):
        # (psxhacks' campaign, seed 419) a 20 ft PGA across C-D has the longer way to the nose door, yet stands in the
        # way of a PMC at EL: it comes out first (by path length it came second, and the offload asked for ever)
        from frankencargo.engine import sequence
        items = {"P11": {"cells": [("main", 3, "L"), ("main", 3, "R"), ("main", 4, "L"), ("main", 4, "R")]},
                 "P01": {"cells": [("main", 5, "L")]},
                 "P26": {"cells": [("main", 0, "L")]}}
        near = lambda j: len(sequence.path(AC, items[j], "nose"))      # noqa: E731
        self.assertGreater(near("P11"), near("P01"))
        self.assertEqual(loading._way_out_order(AC, items, "nose", set(items), near), ["P26", "P11", "P01"])


class TestRehandleWay(unittest.TestCase):
    def test_cargo_in_the_way_of_one_coming_off_comes_off_first_and_back_after(self):
        items = {"P1": {"cells": [("main", 3, "R")], "doors": ["nose", "side"]},
                 "P3": {"cells": [("main", 7, "R")], "doors": ["nose", "side"]}}
        st = {"aboard": {"P1": True, "P3": True},
              "doors": {"side": {"queue": [{"id": "P1", "dir": "out", "final": True}, "P9"], "job": None}}}
        self.assertTrue(loading._rehandle_way(AC, st, items, "side", ["P3"]))
        self.assertEqual(st["doors"]["side"]["queue"], [{"id": "P3", "dir": "out"}, {"id": "P1", "dir": "out", "final": True},
                                                        {"id": "P3", "dir": "in"}, "P9"])
        self.assertFalse(loading._rehandle_way(AC, st, items, "side", ["P3"]))       # (already scheduled)


    def test_outgoing_ones_reordered_when_one_is_in_anothers_way(self):
        # (psxhacks' campaign, seed 76) [P07 out, P18 out, X1, P18 in, P07 in] by the nose door, P18 at A1 in the way
        # of P07 at A2: P18 comes off first and goes back in last
        items = {"P07": {"cells": [("main", 1, "L"), ("main", 1, "R")], "doors": ["nose"]},
                 "P18": {"cells": [("main", 0, "L"), ("main", 0, "R")], "doors": ["nose"]}}
        st = {"aboard": {"P07": True, "P18": True},
              "doors": {"nose": {"queue": [{"id": "P07", "dir": "out"}, {"id": "P18", "dir": "out"}, "X1",
                                           {"id": "P18", "dir": "in"}, {"id": "P07", "dir": "in"}], "job": None}}}
        self.assertTrue(loading._rehandle_way(AC, st, items, "nose", ["P18"]))
        self.assertEqual(st["doors"]["nose"]["queue"], [{"id": "P18", "dir": "out"}, {"id": "P07", "dir": "out"}, "X1",
                                                        {"id": "P07", "dir": "in"}, {"id": "P18", "dir": "in"}])


class TestMovingCountsInTheWay(unittest.TestCase):
    def test_one_rolling_in_through_another_door_is_in_the_way(self):
        # (psxhacks' campaign, seed 92) PIPE1 rolling in through the nose door to cells in P01-2's way from the side door
        items = {"PIPE1": {"cells": [("main", 10, "L"), ("main", 11, "L"), ("main", 12, "L")], "deck": "main"},
                 "P01-2": {"cells": [("main", 9, "L")], "deck": "main"}}
        st = {"aboard": {}, "doors": {"nose": {"job": {"id": "PIPE1", "dir": "in"}}, "side": {"job": None}}}
        self.assertEqual(loading._in_the_way(AC, st, items, "P01-2", "side"), ["PIPE1"])


    def test_one_in_the_way_due_off_later_comes_off_now(self):
        # (psxhacks' campaign, seed 367) [P10 out, P01 out final, P10 in, P11 out final]: P11 at A1 is in the way of P10
        # at A2 by the nose door -- it comes off first instead of last
        items = {"P10": {"cells": [("main", 1, "L"), ("main", 1, "R")], "doors": ["nose"]},
                 "P11": {"cells": [("main", 0, "L"), ("main", 0, "R")], "doors": []},
                 "P01": {"cells": [("main", 5, "L")], "doors": ["nose"]}}
        st = {"aboard": {"P10": True, "P11": True, "P01": True},
              "doors": {"nose": {"queue": [{"id": "P10", "dir": "out"}, {"id": "P01", "dir": "out", "final": True},
                                           {"id": "P10", "dir": "in"}, {"id": "P11", "dir": "out", "final": True}],
                                 "job": None}}}
        self.assertTrue(loading._rehandle_way(AC, st, items, "nose", ["P11"]))
        q = st["doors"]["nose"]["queue"]
        self.assertEqual(q[0], {"id": "P11", "dir": "out", "final": True})
        self.assertEqual([x["id"] for x in q if x["dir"] == "out"][:2], ["P11", "P10"])

class TestItemsHaveDoors(unittest.TestCase):
    def test_items_carry_their_doors(self):
        # (psxhacks' campaign, crash 13) _rehandle_way read items[j]["doors"], which _items didn't have: KeyError
        plan, res = make([pmc(1), pmc(2)], 0, 0)
        its = loading._items(res, plan)
        self.assertEqual(its["P1"]["doors"], res["placed"]["P1"]["doors"])



class TestNotIntoTheWayOfOneRollingIn(unittest.TestCase):
    def test_not_into_the_way_of_one_rolling_in_elsewhere(self):
        # (psxhacks' campaign, seed 173) P03 rolling in from the side door to HR still has to pass PL: PIPE1 may not
        # start in through the nose door to cells including PL
        items = {"P03": {"cells": [("main", 8, "R")], "deck": "main"},
                 "PIPE1": {"cells": [("main", 10, "L"), ("main", 11, "L"), ("main", 12, "L"), ("main", 13, "L")],
                           "deck": "main"}}
        st = {"aboard": {}, "doors": {"side": {"job": {"id": "P03", "dir": "in"}}, "nose": {"job": None}}}
        self.assertEqual(loading._in_the_way(AC, st, items, "PIPE1", "nose"), ["P03"])

    def test_not_into_the_way_of_one_due_off_through_another_door(self):
        # (psxhacks' campaign 16, seed 773) P12 at PR due off by the side door (still opening again): PIPE1 may not go
        # in through the nose door to cells including PL, in P12's way -- it would wait for ever behind it
        items = {"P12": {"cells": [("main", 13, "R")], "deck": "main"},
                 "PIPE1": {"cells": [("main", 10, "L"), ("main", 11, "L"), ("main", 12, "L"), ("main", 13, "L")],
                           "deck": "main"}}
        st = {"aboard": {"P12": True},
              "doors": {"side": {"job": None, "queue": [{"id": "P12", "dir": "out", "final": True}]},
                        "nose": {"job": None, "queue": ["PIPE1"]}}}
        self.assertEqual(loading._in_the_way(AC, st, items, "PIPE1", "nose", "in"), ["P12"])
        st["doors"]["side"]["queue"] = ["P07", {"id": "P12", "dir": "out", "final": True}]   # (not next: no hold)
        self.assertEqual(loading._in_the_way(AC, st, items, "PIPE1", "nose", "in"), [])


class TestDropFromQueues(unittest.TestCase):
    def test_plain_and_job_entries_go(self):
        # (psxhacks' campaign, seed 478) left behind, P05's "back in" job stayed in the queue: asked for ever
        st = {"doors": {"side": {"queue": ["P01", {"id": "P05", "dir": "in"}, "P05", {"id": "P02", "dir": "out"}]},
                        "nose": {"queue": []}}}
        self.assertTrue(loading._drop_from_queues(st, "P05"))
        self.assertEqual(st["doors"]["side"]["queue"], ["P01", {"id": "P02", "dir": "out"}])
        self.assertFalse(loading._drop_from_queues(st, "P05"))
