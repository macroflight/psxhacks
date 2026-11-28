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
                mock.patch.object(loading.sequence, "find_order", fake_order):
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

    def test_holds_and_damage(self):
        plan, res, st, now = self.loaded(preset="light", seed=1)
        u, evs = self.unload(plan, res, st, now, HOLD=1.0, DAMAGE=1.0)
        self.assertEqual(u["phase"], "done")                 # (every hold released in the end)
        self.assertEqual(len(u["held_once"]), len(res["order"]))
        self.assertEqual(len(u["damage"]), len(res["order"]))
        self.assertTrue(any("HELD BY CUSTOMS" in t for _, t in evs))
        self.assertTrue(any("RELEASED BY CUSTOMS" in t for _, t in evs))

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
