"""The cargo engine (psccfc/cargo): balance, placements, load order, presets."""
import random
import unittest
from unittest import mock

from frankencargo.engine import aircraft, balance, fit, model, sequence

AC = aircraft.load()


def plan(loads, rem=0, planned=0, tiedown=False):
    return model.clean_plan(AC, {"loads": loads, "fuel_remaining": rem, "fuel_planned": planned, "tiedown": tiedown})


def pmc(i, kg=3000, h=96, pin=None, **kw):
    d = {"id": "P%d" % i, "uld": "PMC", "kg": kg, "h": h}
    if pin:
        d["pin"] = pin
    d.update(kw)
    return d


class TestBalance(unittest.TestCase):
    def test_weigh_and_mac(self):
        w, arm = balance.weigh(AC, [(10000, 1500.0)], 0)
        self.assertEqual(w, AC.dow_kg + 10000)
        self.assertAlmostEqual(arm, (AC.dow_kg * AC.dow_arm + 10000 * 1500.0) / w)
        self.assertAlmostEqual(AC.pct_mac(AC.lemac + AC.mac / 4), 25.0)

    def test_fuel_order(self):
        cap = {t["tank"]: t["kg"] for t in AC.tanks}
        t = balance.fuel_tanks(AC, 40000)
        self.assertEqual(t["CWT"], 0)
        self.assertAlmostEqual(t["M1"], 10000)
        t = balance.fuel_tanks(AC, 120000)
        self.assertAlmostEqual(sum(t.values()), 120000)
        self.assertEqual((t["M1"], t["M2"], t["R2"]), (cap["M1"], cap["M2"], cap["R2"]))
        self.assertAlmostEqual(t["CWT"], 120000 - 2 * cap["M1"] - 2 * cap["M2"] - 2 * cap["R2"])
        bp = balance.fuel_breakpoints(AC, 0, 120000)
        self.assertEqual(bp[0], 0)
        self.assertIn(4 * cap["M1"], bp)
        self.assertEqual(bp[-1], 120000)

    def test_ground(self):
        w = 200000
        self.assertIsNone(balance.ground_check(AC, w, AC.arm_of_pct(25)))
        self.assertIn("TAIL TIP", balance.ground_check(AC, w, AC.main_arm))
        self.assertIsNone(balance.ground_check(AC, w, AC.main_arm, tiedown=True))
        self.assertIn("TIEDOWN", balance.ground_check(AC, w, AC.main_arm + 400, tiedown=True))

    def test_nose_gear_limit(self):
        # Boeing: 36,350 kg at the forward CG limit (~17 % MAC) at max taxi weight; our geometry agrees within 3 %
        nose = balance.nose_gear_kg(AC, 396000, AC.arm_of_pct(17))
        self.assertLess(abs(nose - AC.max_nose_kg) / AC.max_nose_kg, 0.03)
        self.assertIn("NOSE GEAR OVERLOADED", balance.ground_check(AC, 396000, AC.arm_of_pct(15)))
        self.assertIsNone(balance.ground_check(AC, 200000, AC.arm_of_pct(15)))   # (light: fine that far forward)

    def test_cg_for_psx_includes_its_fuel(self):
        # PSX takes TrueCg as the CG with its fuel aboard: no fuel -> the ZFW CG itself
        self.assertEqual(balance.psx_cg_pct(AC, 200000, 25.0, {}), 25.0)
        tanks = balance.fuel_tanks(AC, 60000)                                     # (mostly mains: 20 / 61 % MAC)
        g = balance.psx_cg_pct(AC, 200000, 25.0, tanks)
        w, arm = balance.weigh_psx(AC, [(200000 - AC.dow_kg, (AC.arm_of_pct(25.0) * 200000 - AC.dow_kg * AC.dow_arm) /
                                         (200000 - AC.dow_kg))], 60000)
        self.assertAlmostEqual(g, AC.pct_mac(arm), places=6)

        from frankencargo.engine import virtual                                          # (the simulated aircraft, like
        v = virtual.new(AC, 60000)                                                #  PSX, works the ZFW CG back out)
        virtual.receive(v, {"type": "cargo_state", "zfw_kg": 200000, "cg_pct_mac": g, "doors": {}})
        self.assertAlmostEqual(v["cg_pct_mac"], 25.0, places=1)

    def test_stab_trim_as_psx_fmc(self):
        from frankencargo.engine import loading                                          # (psxhacks' stack, 2026-11-27)
        self.assertEqual(loading.stab_trim_units(32.0, 381600), 4.0)              # FTECH1: Mats saw 4.0 on the FMC
        self.assertEqual(loading.stab_trim_units(28.0, 300000), 4.0)
        self.assertEqual(loading.stab_trim_units(12.0, 389900), 9.0)
        self.assertEqual(loading.stab_trim_units(24.0, 250000), 4.5)
        self.assertEqual(loading.stab_trim_units(33.0, 150000), 2.0)              # (held at the table's edges)
        self.assertEqual(loading.stab_trim_units(5.0, 500000), 9.0)

    def test_psx_fuel_shifts_with_real_fuel_loads(self):                          # (stack: TrueCg - ZFW CG, 0.1)
        for kg, psx in ((10000, 0.5), (30000, 1.6), (60000, 2.8), (100000, 1.7), (140000, -0.6)):
            self.assertAlmostEqual(balance.fuel_shift(AC, balance.fuel_tanks(AC, kg)), psx, delta=0.15)

    def test_tow_cg_from_psxs_own_tanks(self):
        # (psxhacks, MACRO 2026-11-29) ZFW CG 26.0, 87.8 t with the reserves full and M2/M3 at 70 %: PSX's TrueCg 29.7;
        # the fill order's model (reserves last) said 28.0 -- with PSX's tanks the TOW CG is PSX's
        tanks = {"M1": 13287, "M4": 13287, "M2": 26597, "M3": 26597, "R2": 4005, "R3": 4005, "CWT": 0}
        cargo = [(100000, AC.arm_of_pct(26.0))]
        zw, za = balance.weigh(AC, cargo, 0)
        cargo = [(100000, AC.arm_of_pct(26.0) + (AC.arm_of_pct(26.0) - za) * zw / 100000)]   # (ZFW CG 26.0 exactly)
        _, ta = balance.weigh_psx(AC, cargo, 87778, tanks)
        self.assertAlmostEqual(AC.pct_mac(ta), 29.75, delta=0.1)
        _, tm = balance.weigh_psx(AC, cargo, 87778)
        self.assertAlmostEqual(AC.pct_mac(tm), 28.0, delta=0.1)

    def test_psx_fuel_shifts(self):
        # (psxhacks' stack, 2026-11-27) PSX's CG with fuel: ZFW CG + a shift per tank group, whatever the ZFW CG
        ftech1 = {"M1": 13287, "M4": 13287, "M2": 38128, "M3": 38128, "R2": 4005, "R3": 4005, "CWT": 15847}
        self.assertAlmostEqual(balance.fuel_shift(AC, ftech1), 1.0, delta=0.15)             # (PSX: 26.0 from 25.0)
        self.assertAlmostEqual(balance.psx_cg_pct(AC, 254721, 30.8, ftech1), 31.8, delta=0.15)
        self.assertAlmostEqual(balance.fuel_shift(AC, {"M2": 38128, "M3": 38128}), -2.1, delta=0.05)
        self.assertAlmostEqual(balance.fuel_shift(AC, {"CWT": 15847}), -2.2, delta=0.05)
        self.assertAlmostEqual(balance.zfw_pct_from_gross(AC, 254721, 31.8, ftech1), 30.8, delta=0.15)

    def test_envelope(self):
        self.assertIsNone(balance.envelope_check(AC, "zfw", 250000, AC.arm_of_pct(22)))
        self.assertIn("AFT", balance.envelope_check(AC, "zfw", 250000, AC.arm_of_pct(36)))
        self.assertIn("OVER MAX", balance.envelope_check(AC, "zfw", AC.mzfw + 100, AC.arm_of_pct(22)))


class TestFit(unittest.TestCase):
    def place(self, *loads):
        p = plan(list(loads))
        return fit.fit(AC, p["loads"])

    def test_pga_takes_two_rows_and_wide_car_a_pair(self):
        f = self.place({"id": "PGA", "uld": "PGA", "kg": 1800, "h": 60},
                       {"id": "WIDE", "uld": "OUT", "kg": 2500, "l": 200, "w": 110, "h": 70})
        self.assertEqual(len(f["placed"]["PGA"]["positions"]), 2)
        wide = f["placed"]["WIDE"]["positions"]
        sides = [p for p in wide if p[-1] in "LR" and len(p) == 2]
        for p in sides:                                                  # never one side of a pair alone
            self.assertIn(p[0] + ("R" if p[1] == "L" else "L"), wide)
        self.assertGreaterEqual(len(wide), 2)

    def test_wide_and_long_only_through_the_nose(self):
        press = {"uld": "OUT", "kg": 7800, "l": 230, "w": 130, "h": 90}
        self.assertEqual(fit.main_doors(AC, press), ["nose"])            # (too wide to turn inside the side door)
        self.assertIn("side", fit.main_doors(AC, {"uld": "OUT", "kg": 1, "l": 120, "w": 130, "h": 90}))
        self.assertIn("side", fit.main_doors(AC, {"uld": "PGA", "kg": 1, "l": 238, "w": 96, "h": 60}))

    def test_long_pipe_through_the_nose_door(self):
        f = self.place({"id": "PIPE", "uld": "OUT", "kg": 2000, "l": 470, "w": 40, "h": 40})
        c = f["placed"]["PIPE"]
        self.assertEqual(c["doors"], ["nose"])
        self.assertGreaterEqual(len({x[1] for x in c["cells"]}), 4)
        self.assertEqual(min(x[1] for x in c["cells"]), 0)               # from the very front

    def test_refused(self):
        f = self.place(pmc(1, kg=9000), {"id": "TALL", "uld": "OUT", "kg": 3000, "l": 300, "w": 100, "h": 110},
                       {"id": "AKE", "uld": "AKE", "kg": 2000}, pmc(2, pin="T", h=118))
        self.assertIn("P1", f["unplaced"])                               # over every position's limit
        self.assertIn("DOOR", f["unplaced"]["TALL"])                     # too tall for the nose, too long for the side
        self.assertIn("AKE", f["unplaced"])
        self.assertIn("T", f["unplaced"]["P2"])                          # 118 in doesn't fit at T

    def test_ake_bulk_and_pins(self):
        f = self.place({"id": "A1", "uld": "AKE", "kg": 900}, {"id": "A2", "uld": "AKE", "kg": 900},
                       {"id": "B1", "uld": "BULK", "kg": 1500}, {"id": "B2", "uld": "BULK", "kg": 1500},
                       pmc(1, pin="KL"))
        self.assertEqual({f["placed"]["A1"]["positions"][0], f["placed"]["A2"]["positions"][0]}, {"43L", "43R"})
        self.assertEqual(f["placed"]["B2"]["positions"], ["5"])
        self.assertEqual(f["placed"]["P1"]["positions"], ["KL"])

    def test_low_pallets_may_go_below(self):
        f = self.place(*[pmc(i, kg=2000, h=60) for i in range(39)])                # (30 main deck + 9 lower deck positions)
        decks = {c["deck"] for c in f["placed"].values()}
        self.assertTrue({"FWD", "AFT"} & decks)
        self.assertFalse(f["unplaced"])


class TestSequence(unittest.TestCase):
    def test_side_door_forward_front_to_back_nose_aft_first(self):
        p = plan([pmc(1, pin="CL"), pmc(2, pin="DL"), pmc(3, pin="EL")])
        r = sequence.check_plan(AC, p)
        self.assertEqual(r["order"], ["P1", "P2", "P3"])                 # CL first, it's furthest from the door
        items = [{"id": "N1", "cells": [("main", 0, "L"), ("main", 0, "R")], "doors": ["nose"]},
                 {"id": "N2", "cells": [("main", 1, "L"), ("main", 1, "R")], "doors": ["nose"]}]
        before = sequence.precedence(AC, items, {"N1": "nose", "N2": "nose"})
        self.assertEqual(before["N1"], {"N2"})                           # A2 before A1 through the nose

    def test_tail_tip_and_tiedown(self):
        loads = [pmc(1, pin="SL"), pmc(2, pin="SR")]                     # aft, empty aircraft, no fuel
        r = sequence.check_plan(AC, plan(loads))
        self.assertEqual(r["restriction"], "impossible")
        self.assertIn("TAIL TIP", " ".join(r["problems"]))
        r = sequence.check_plan(AC, plan(loads, tiedown=True))
        self.assertNotEqual(r["restriction"], "impossible")

    def test_no_fuelling_restrictions(self):
        # (Mats, 2026-11-25) no "fuel before/after loading": a load that's only safe with the fuel in first is a plan
        # problem -- and such a load is outside the ZFW limits anyway
        loads = [pmc(1, pin="SL"), pmc(2, pin="SR")]
        r = sequence.check_plan(AC, plan(loads, rem=0, planned=160000))
        self.assertFalse(r["ok"])
        self.assertIn(r["restriction"], (None, "impossible"))
        w, arm = balance.weigh(AC, [(3000, r["placed"][i]["arm"]) for i in ("P1", "P2")], 0)
        self.assertGreater(AC.pct_mac(arm), balance.limits(AC, "zfw", w)[1])   # (aft of the ZFW limit)

    def test_last_on_first_off(self):
        loads = [pmc(i, code="GEN") for i in range(14)] + [pmc(20, code="PER"), pmc(21, code="MAIL", h=60),
                                                           {"id": "FISH", "uld": "PMC", "kg": 2500, "h": 96, "code": "PER"}]
        r = sequence.check_plan(AC, plan(loads, rem=18000, planned=100000))
        self.assertTrue(r["ok"], r["problems"])
        late = ["P20", "P21", "FISH"]
        self.assertEqual(set(r["order"][-3:]), set(late))                      # (loaded last)
        for i in late:                                                          # (by a door: off first)
            c = r["placed"][i]
            rows = [x[1] for x in c["cells"]]
            d = AC.decks[c["deck"]]["door_row"] if c["deck"] != "BULK" else None
            self.assertTrue(c["deck"] == "BULK" or min(abs(x - d) for x in rows) <= 2, (i, c["positions"]))

    def test_over_mzfw_refused(self):
        loads = [pmc(i, kg=4700, h=96) for i in range(25)]
        r = sequence.check_plan(AC, plan(loads))
        self.assertFalse(r["ok"])
        self.assertIn("OVER MAX", " ".join(r["problems"]))

    def test_presets_load(self):
        for seed in range(5):
            for name in model.preset_names():
                p = plan(model.preset(name, random.Random(seed)), rem=20000, planned=120000)
                r = sequence.check_plan(AC, p)
                self.assertTrue(r["ok"], (seed, name, r["problems"], r["unplaced"]))
                self.assertEqual(len(r["order"]), len(p["loads"]))
                self.assertLessEqual(r["final"]["zfw_kg"], AC.mzfw)


class TestClimate(unittest.TestCase):
    def test_temperatures_and_aft_cargo_heat(self):
        from frankencargo.engine import climate
        loads = [pmc(1, pin="CL", code="AVI"), pmc(2, pin="SL", code="PER"), pmc(3, pin="DL"),
                 {"id": "F1", "uld": "PMC", "kg": 2000, "h": 60, "code": "PER", "pin": "41P"}]
        r = sequence.check_plan(AC, plan(loads))
        c = r["climate"]
        self.assertEqual(c["compartments"]["MAIN DECK FWD"]["temp"], "HIGH")        # (live animals)
        self.assertEqual(c["compartments"]["MAIN DECK AFT"]["temp"], "LOW")         # (perishables)
        self.assertEqual(c["compartments"]["LOWER FWD HOLD"]["temp"], "NORMAL")
        self.assertEqual(c["aft_cargo_heat"], "OFF")                                # (perishables in the aft hold)
        self.assertIn("AFT CARGO HEAT OFF", c["lines"])
        r = sequence.check_plan(AC, plan([pmc(1, pin="CL", code="AVI"), pmc(2, pin="CR", code="PER")]))
        self.assertIn("LIVE ANIMALS AND PERISHABLES", " ".join(r["problems"]))      # (one compartment: a conflict)
        self.assertFalse(r["ok"])
        r = sequence.check_plan(AC, plan([{"id": "DOG", "uld": "PMC", "kg": 500, "h": 60, "code": "AVI", "pin": "42P"}]))
        self.assertEqual(r["climate"]["aft_cargo_heat"], "ON")


class TestModel(unittest.TestCase):
    def test_clean(self):
        p = plan([{"uld": "pga", "kg": "1800", "h": 60, "pin": "kr+lr", "code": "rmd", "dg": "un3166 cl9"}])
        ld = p["loads"][0]
        self.assertEqual((ld["l"], ld["w"], ld["pin"], ld["code"], ld["dg"]), (238, 96, "KR+LR", "RMD", "UN3166 CL9"))
        for bad in ({"uld": "XYZ", "kg": 1}, {"uld": "PMC", "kg": "nan"}, {"uld": "PMC", "kg": 1, "pin": "ZZ9"},
                    {"uld": "OUT", "kg": 100, "l": 5000, "w": 50, "h": 50}):
            with self.assertRaises(model.LoadError):
                plan([bad])


class TestTripThroughCargo(unittest.TestCase):
    # (Mats, 2026-11-28) a Trip leg's ULDs for later airports go into the next leg's plan while planning; a preset
    # there goes around them (they may move: off at the stop and back on)
    STOPS1 = ["ESSA", "EHAM", "KMIA", "EHAM", "ESSA"]

    def leg1(self):
        plan = model.clean_plan(AC, {"route": "ESSA-EHAM", "stops": self.STOPS1, "fuel_remaining": 20000,
                                     "fuel_planned": 80000, "loads": [
                                         {"id": "P1", "uld": "PMC", "kg": 3000, "h": 96},
                                         {"id": "BACK", "uld": "PMC", "kg": 2500, "h": 96, "dest": 3},
                                         {"id": "MIA", "uld": "PMC", "kg": 2000, "h": 96, "dest": 2}]})
        return plan, sequence.check_plan(AC, plan)

    def test_carry_through(self):
        plan, r = self.leg1()
        self.assertTrue(r["ok"], r["problems"])
        mine = [{"id": "BACK", "uld": "PMC", "kg": 1000, "h": 96}, {"id": "X", "uld": "PMC", "kg": 1500, "h": 96}]
        loads, ids = model.carry_through(plan, r, 1, mine)
        self.assertEqual(ids, {"BACK", "MIA"})
        by = {ld["id"]: ld for ld in loads}
        self.assertEqual(by["BACK"]["dest"], 2)                               # (the second EHAM, from leg 2)
        self.assertNotIn("dest", by["MIA"])                                  # (KMIA: leg 2's destination)
        self.assertTrue(by["BACK"]["aboard"])
        self.assertEqual(by["BACK"]["pin"], "+".join(r["placed"]["BACK"]["positions"]))
        self.assertEqual(by["BACK"]["through"], {"leg": 1, "pos": by["BACK"]["pin"]})
        self.assertIn("BACK-2", by)                                           # (leg 2's own BACK renamed)
        moved = dict(by["MIA"], pin="T")
        moved.pop("aboard")
        loads2, _ = model.carry_through(plan, r, 1, [moved])
        self.assertEqual(({ld["id"]: ld for ld in loads2})["MIA"].get("pin"), "T")   # (a preset moved it: stays moved)
        self.assertNotIn("aboard", ({ld["id"]: ld for ld in loads2})["MIA"])

    def test_moved_through_cargo_comes_off_at_the_stop(self):
        from frankencargo.engine import loading
        plan, r = self.leg1()
        st = loading.already_loaded(AC, plan, r, 0.0, random.Random(1))
        ust, why = loading.start_unload(AC, plan, r, st, 0.0, random.Random(1), leg=1)
        self.assertIsNone(why)
        finals = lambda u: {j["id"] for q in [d["queue"] for d in u["doors"].values()] for j in q
                            if isinstance(j, dict) and j.get("final")}
        self.assertNotIn("BACK", finals(ust))                                 # (stays aboard)
        ust, why = loading.start_unload(AC, plan, r, st, 0.0, random.Random(1), leg=1, also_off={"BACK"})
        self.assertIn("BACK", finals(ust))                                    # (moved on the next leg: off here)

    def test_preset_around_cargo_aboard(self):
        plan, r = self.leg1()
        loads, _ = model.carry_through(plan, r, 1, [])
        leg2 = model.clean_plan(AC, {"route": "EHAM-KMIA", "stops": self.STOPS1[1:], "leg_no": 2,
                                     "fuel_remaining": 20000, "fuel_planned": 80000, "loads": loads})
        preset = model.preset("general", random.Random(1), AC)
        p, res, dropped = sequence.preset_around(AC, leg2, preset)
        ids = [ld["id"] for ld in p["loads"]]
        self.assertIn("BACK", ids)
        self.assertIn("MIA", ids)
        self.assertTrue(res["ok"], res["problems"])
        self.assertEqual(len(ids) - 2 + len(dropped), len(preset))           # (every preset load kept or left out)
        self.assertLessEqual(res["final"]["zfw_kg"], AC.mzfw)


if __name__ == "__main__":
    unittest.main()


class TestMatchLoad(unittest.TestCase):
    """(Mats) a made-up load for an aircraft already flying: its ZFW and ZFW CG."""

    def test_matches_zfw_and_cg(self):
        from frankencargo.engine import aircraft, balance, model, sequence
        ac = aircraft.load()
        for zfw, pct in ((270000, 22.0), (230000, 18.0), (200000, 28.0), (175000, 25.0)):
            loads, why = model.match(ac, zfw, pct)
            self.assertIsNone(why)
            r = sequence.check_plan(ac, model.clean_plan(ac, {"loads": loads, "fuel_remaining": 20000,
                                                              "fuel_planned": 100000}))
            self.assertTrue(r["ok"], (zfw, pct, r["problems"]))
            self.assertEqual(r["final"]["zfw_kg"], zfw)
            self.assertAlmostEqual(r["final"]["zfw_pct"], pct, delta=0.1)

    def test_limits_and_maximum(self):
        from frankencargo.engine import aircraft, model
        ac = aircraft.load()
        loads, why = model.match(ac, 250000, 5.0)
        self.assertIn("OUTSIDE THE LIMITS", why)
        loads, why = model.match(ac, 300000, 22.0)
        self.assertIn("OVER THE MAXIMUM", why)
        self.assertEqual(sum(x["kg"] for x in loads), ac.mzfw - ac.dow_kg)
        self.assertEqual(model.match(ac, ac.dow_kg, 22.0), ([], None))

    def test_zfw_cg_from_gross(self):
        from frankencargo.engine import aircraft, balance
        ac = aircraft.load()
        tanks = balance.fuel_tanks(ac, 60000)
        g = balance.psx_cg_pct(ac, 240000, 21.0, tanks)
        self.assertNotAlmostEqual(g, 21.0, delta=0.2)
        self.assertAlmostEqual(balance.zfw_pct_from_gross(ac, 240000, g, tanks), 21.0, places=6)


class TestLateLoadsAndTheCg(unittest.TestCase):
    # (FTECH1, 2026-11-27: 13 perishables and mail by the aft side door put the ZFW CG at 31 %)
    def plan(self, **kw):
        loads = [{"id": "F%d" % n, "uld": "PMC", "kg": 3800, "h": 96, "code": "PER"} for n in range(8)] + \
                [{"id": "G%d" % n, "uld": "PMC", "kg": 2500, "h": 96} for n in range(6)]
        return model.clean_plan(AC, dict({"loads": loads, "fuel_remaining": 12000, "fuel_planned": 100000}, **kw))

    def test_crew_asked_then_obeyed(self):
        r = sequence.check_plan(AC, self.plan())
        if not r.get("ask_late"):
            self.skipTest("this load balances with the perishables by the door")
        self.assertFalse(r["ok"])
        self.assertTrue(any(p.startswith("CREW: KEEP") for p in r["problems"]))
        moved = r["ask_late"]["moved"]
        door = sequence.check_plan(AC, self.plan(late_policy="door"))
        self.assertNotIn("ask_late", door)
        bal = sequence.check_plan(AC, self.plan(late_policy="balance"))
        self.assertNotIn("ask_late", bal)
        self.assertTrue(bal["ok"], bal["problems"])
        self.assertLess(abs(bal["final"]["zfw_pct"] - fit.TARGET_ZFW_PCT), abs(door["final"]["zfw_pct"] - fit.TARGET_ZFW_PCT))
        self.assertTrue(any("CREW'S CHOICE" in w for w in bal["warnings"]))
        self.assertTrue(set(moved))

    def test_near_limit_caution(self):
        w = AC.dow_kg + 80000
        self.assertIsNone(balance.near_limit(AC, "zfw", w, AC.arm_of_pct(24.0)))
        self.assertIn("NEAR AFT LIMIT", balance.near_limit(AC, "zfw", w, AC.arm_of_pct(32.0)))
        self.assertIn("NEAR FWD LIMIT", balance.near_limit(AC, "zfw", w, AC.arm_of_pct(14.5)))


class TestMultiStop(unittest.TestCase):
    """(Mats) multi-stop flights: some ULDs come off at a stop, the rest stay aboard for the next leg(s)."""

    def _plan(self, seed=0, route="ESSA-PANC-RJAA", every=3):
        loads = model.preset("general", random.Random(seed))
        for k, ld in enumerate(loads):
            if k % every == 0:
                ld["dest"] = "PANC"
        return model.clean_plan(AC, {"loads": loads, "fuel_remaining": 20000, "fuel_planned": 100000, "route": route})

    def test_stops_and_destinations(self):
        self.assertEqual(model.stops("essa-panc-rjaa"), ["ESSA", "PANC", "RJAA"])
        self.assertEqual(model.stops("ESSA"), [])
        self.assertEqual(model.stops("ESSA-NOT AN AIRPORT"), [])
        plan = self._plan()
        self.assertTrue(any(ld.get("dest") == "PANC" for ld in plan["loads"]))
        rank = model.stop_rank(plan)
        self.assertEqual(set(rank.values()), {1, 2})
        # the last stop isn't stored; a stop taken out of the route sends its loads to the last one
        p = model.clean_plan(AC, dict(plan, loads=[dict(plan["loads"][0], dest="RJAA")]))
        self.assertNotIn("dest", p["loads"][0])
        p = model.clean_plan(AC, dict(plan, route="ESSA-RJAA"))
        self.assertFalse(any("dest" in ld for ld in p["loads"]))
        self.assertEqual(model.dest(p, p["loads"][0]), "RJAA")

    def test_first_stop_cargo_not_stuck_behind_through_cargo(self):
        for seed in range(4):
            plan = self._plan(seed)
            r = sequence.check_plan(AC, plan)
            self.assertTrue(r["ok"], r["problems"])
            self.assertAlmostEqual(r["final"]["zfw_pct"], fit.TARGET_ZFW_PCT, delta=2.0)
            rank = model.stop_rank(plan)
            # on the main deck nothing staying aboard is in the way of what comes off at PANC
            x = r["stops"][0]
            self.assertEqual(x["stop"], "PANC")
            self.assertEqual(sorted(x["off"]), sorted(i for i in r["placed"] if rank[i] == 1))
            main = [i for i in x["rehandle"] if r["placed"][i]["deck"] == "main"]
            self.assertEqual(main, [], seed)
            # the through cargo goes in first, the first stop's after it (perishables last)
            ranks = [rank[i] for i in r["order"] if r["placed"][i]["deck"] == "main"]
            self.assertLess(sum(1 for a, b in zip(ranks, ranks[1:]) if a < b), 3)

    def test_rehandling_warned(self):
        # a PANC pallet pinned at EL with RJAA pallets between it and both doors (CL forward, FL aft)
        loads = [{"id": "X", "uld": "PMC", "kg": 3000, "h": 96, "pin": "EL", "dest": "PANC"},
                 {"id": "F", "uld": "PMC", "kg": 3000, "h": 96, "pin": "FL"},
                 {"id": "C", "uld": "PMC", "kg": 3000, "h": 96, "pin": "CL"}]
        plan = model.clean_plan(AC, {"loads": loads, "fuel_remaining": 20000, "fuel_planned": 100000,
                                     "route": "ESSA-PANC-RJAA"})
        r = sequence.check_plan(AC, plan)
        self.assertEqual(r["stops"][0]["off"], ["X"])
        self.assertTrue(set(r["stops"][0]["rehandle"]) & {"F", "C"})
        self.assertTrue(any(w.startswith("REHANDLING AT PANC") for w in r["warnings"]))

    def test_single_stop_unchanged(self):
        plan = self._plan(route="ESSA-RJAA")
        r = sequence.check_plan(AC, plan)
        self.assertEqual((r["stops"], r["warnings"]), ([], []))


class TestNextLeg(unittest.TestCase):
    """(Multi-stop, step 3) the next leg's plan: through cargo aboard, new cargo added."""

    def test_through_cargo_aboard_and_new_loads(self):
        aboard = [{"id": "T%d" % i, "uld": "PMC", "kg": 3000, "h": 96, "pin": p, "aboard": True}
                  for i, p in enumerate(("EL", "ER", "FL", "FR", "GL", "GR"))]
        new = [{"id": "N%d" % i, "uld": "PMC", "kg": 2500, "h": 96} for i in range(8)]
        plan = model.clean_plan(AC, {"loads": aboard + new, "fuel_remaining": 30000, "fuel_planned": 80000,
                                     "route": "PANC-RJAA"})
        self.assertTrue(all(ld.get("aboard") for ld in plan["loads"][:6]))
        r = sequence.check_plan(AC, plan)
        self.assertTrue(r["ok"], r["problems"])
        self.assertEqual(sorted(r["order"]), sorted(ld["id"] for ld in new))      # (only the new ones go in)
        self.assertEqual(r["final"]["payload_kg"], 6 * 3000 + 8 * 2500)
        self.assertEqual(r["steps"][0]["zfw_kg"], AC.dow_kg + 18000 + 2500)       # (the first step on top of them)
        aboard_cells = {tuple(x) for i in ("T0", "T1", "T2", "T3", "T4", "T5") for x in r["placed"][i]["cells"]}
        for ld in new:                                                            # (nothing new behind them)
            c = r["placed"][ld["id"]]
            self.assertFalse(sequence.path(AC, {"cells": [tuple(x) for x in c["cells"]]}, r["doors"][ld["id"]])
                             & aboard_cells, ld["id"])
        from frankencargo.engine import loading
        st = loading.start(AC, plan, r, 0.0, random.Random(1))
        self.assertEqual(sorted(st["aboard"]), ["T0", "T1", "T2", "T3", "T4", "T5"])
        self.assertEqual(loading.weights(AC, plan, r, st)["zfw_kg"], AC.dow_kg + 18000)
        self.assertEqual(loading.all_ids(r)[:6], sorted(["T0", "T1", "T2", "T3", "T4", "T5"],
                                                        key=lambda i: r["placed"][i]["arm"]))

    def test_never_placed_where_the_cargo_aboard_walls_it_in(self):
        # (Mats, 2026-11-28) a long load aboard at the nose and a 40 t one mid-deck: every new pallet went to FL between
        # them (by the CG balancing) -- then "CAN'T GET PAST THE CARGO ALREADY ABOARD"
        aboard = [{"id": "L2", "uld": "OUT", "kg": 1000, "l": 450, "w": 10, "h": 10, "pin": "A1+A2+B1+CL+CR",
                   "aboard": True},
                  {"id": "L1", "uld": "OUT", "kg": 40000, "l": 470, "w": 130, "h": 20,
                   "pin": "GL+GR+HL+HR+JL+JR+KL+KR", "aboard": True}]
        new = [{"id": "N%d" % i, "uld": "PMC", "kg": 3000, "h": 96} for i in range(4)]
        plan = model.clean_plan(AC, {"loads": aboard + new, "fuel_remaining": 20000, "fuel_planned": 80000,
                                     "route": "VHHH-PANC"})
        r = sequence.check_plan(AC, plan)
        self.assertTrue(r["ok"], r["problems"])
        walls = {tuple(x) for i in ("L1", "L2") for x in r["placed"][i]["cells"]}
        for ld in new:
            c = r["placed"][ld["id"]]
            self.assertFalse(sequence.path(AC, {"cells": [tuple(x) for x in c["cells"]]}, r["doors"][ld["id"]])
                             & walls, (ld["id"], c["positions"]))

    def test_rehandling_is_the_crews_choice(self):
        # (Mats, 2026-11-28) room left only behind the cargo aboard: offered (what comes off, about how long), placed
        # only when the crew allows rehandling; loading then takes it off first and puts it back
        from frankencargo.engine import loading
        aboard = [{"id": "L2", "uld": "OUT", "kg": 1000, "l": 450, "w": 10, "h": 10, "pin": "A1+A2+B1+CL+CR",
                   "aboard": True},
                  {"id": "L1", "uld": "OUT", "kg": 6000, "l": 470, "w": 130, "h": 20,
                   "pin": "GL+GR+HL+HR+JL+JR+KL+KR", "aboard": True}]
        new = [{"id": "N%02d" % i, "uld": "PMC", "kg": 300, "h": 96} for i in range(13)]
        base = {"loads": aboard + new, "fuel_remaining": 20000, "fuel_planned": 60000, "route": "VHHH-PANC"}
        r = sequence.check_plan(AC, model.clean_plan(AC, base))
        self.assertFalse(r["ok"])
        offer = r["ask_rehandle"]
        self.assertTrue(offer["aboard"] and set(offer["aboard"]) <= {"L1", "L2"})
        self.assertEqual(len(offer["loads"]), 2)
        self.assertEqual(offer["minutes"], sequence.REHANDLE_MIN * len(offer["aboard"]))
        self.assertTrue(any("ALLOW REHANDLING" in p for p in r["problems"]))
        plan = model.clean_plan(AC, dict(base, rehandle_ok=True))
        self.assertTrue(plan["rehandle_ok"])
        r = sequence.check_plan(AC, plan)
        self.assertTrue(r["ok"], (r["problems"], r["unplaced"]))
        self.assertEqual(r["rehandle"], offer["aboard"])
        moved = offer["aboard"][0]
        self.assertIn(moved, r["order"])
        rng = random.Random(1)
        with mock.patch.multiple(loading, NO_SHOW=0, STUCK=0, LOADER_BREAKS=0, WEIGHT_OFF=0, PAPERWORK=0, EXTRA=0):
            st = loading.start(AC, plan, r, 0.0, rng)
            self.assertIn(moved, st["aboard"])
            now = 0.0
            while st["phase"] != "done" and now < 8 * 3600:
                now += 60
                loading.tick(AC, plan, r, st, now, rng)
                self.assertIsNone(st["decision"])
        self.assertEqual(st["phase"], "done")
        self.assertEqual(sorted(st["aboard"]), sorted(ld["id"] for ld in aboard + new))
        texts = [e for e in st.get("trace", []) if e.get("id") == moved and e["k"] == "job"]
        self.assertEqual([e["dir"] for e in texts], ["out", "in"])

    def test_stop_summary_counts_through_cargo_coming_off(self):
        # (psxhacks, 2026-11-28) cargo already aboard that comes off at the stop is in its off list and weight
        aboard = [{"id": "T%d" % i, "uld": "PMC", "kg": 3000, "h": 96, "pin": p, "aboard": True,
                   "dest": "RJAA" if i < 2 else "KLAX"} for i, p in enumerate(("EL", "ER", "FL", "FR"))]
        new = [{"id": "N%d" % i, "uld": "PMC", "kg": 2500, "h": 96, "dest": "RJAA"} for i in range(4)]
        plan = model.clean_plan(AC, {"loads": aboard + new, "fuel_remaining": 30000, "fuel_planned": 80000,
                                     "route": "PANC-RJAA-KLAX"})
        r = sequence.check_plan(AC, plan)
        stop = sequence.stop_summary(AC, plan, r)[0][0]
        self.assertEqual(sorted(stop["off"]), ["N0", "N1", "N2", "N3", "T0", "T1"])
        self.assertEqual(stop["kg"], 2 * 3000 + 4 * 2500)
        self.assertEqual(sorted(stop["through"]), ["T2", "T3"])

class TestFillGeneral(unittest.TestCase):
    def test_keeps_the_crews_loads_and_fills_what_fits(self):
        # (Mats, 2026-11-28) "Fill with general cargo": the engine and the car stay, the room left filled -- reachable,
        # safe, within the MZFW
        own = [{"id": "ENG", "uld": "OUT", "kg": 9800, "l": 300, "w": 130, "h": 94, "code": "HEA"},
               {"id": "CAR1", "uld": "PGA", "kg": 1800, "h": 60, "code": "RMD"}]
        plan = model.clean_plan(AC, {"loads": own, "fuel_remaining": 20000, "fuel_planned": 90000})
        p, r, added = sequence.fill_general(AC, plan, model.general_fill(random.Random(2)))
        self.assertTrue(r["ok"], r["problems"])
        self.assertGreater(len(added), 15)
        self.assertEqual([ld["id"] for ld in p["loads"][:2]], ["ENG", "CAR1"])
        self.assertTrue(set(added) <= set(r["placed"]))
        self.assertLessEqual(AC.dow_kg + sum(ld["kg"] for ld in p["loads"]), AC.mzfw)
        p2, r2, more = sequence.fill_general(AC, p, model.general_fill(random.Random(3)))   # (full: nothing more)
        self.assertTrue(r2["ok"])
        self.assertLessEqual(len(more), 3)


class TestListOrderIsPriority(unittest.TestCase):
    def test_the_last_added_never_squeezes_out_an_earlier_load(self):
        # (Mats, 2026-11-28) one ULD too many left the long load out and flipped the layout: the loads latest in the
        # list are what's left out
        own = [{"id": "BIG", "uld": "OUT", "kg": 12000, "l": 300, "w": 130, "h": 96, "code": "HEA"},
               {"id": "LONG", "uld": "OUT", "kg": 2000, "l": 480, "w": 10, "h": 10}]
        pmcs = [{"id": "P%02d" % i, "uld": "PMC", "kg": 1500, "h": 96} for i in range(30)]
        plan = model.clean_plan(AC, {"loads": own + pmcs, "fuel_remaining": 20000, "fuel_planned": 90000})
        r = sequence.check_plan(AC, plan)
        self.assertIn("BIG", r["placed"])
        self.assertIn("LONG", r["placed"])
        self.assertTrue(r["unplaced"])
        self.assertTrue(all(why == sequence.LEFT_OUT for why in r["unplaced"].values()), r["unplaced"])
        out = sorted(r["unplaced"])
        self.assertEqual(out, [x["id"] for x in pmcs][-len(out):])          # (the last ones in the list)
        self.assertNotEqual(r["restriction"], "impossible")
        # without them the plan checks out as it stands
        plan2 = model.clean_plan(AC, dict(plan, loads=[ld for ld in plan["loads"] if ld["id"] not in r["unplaced"]]))
        self.assertTrue(sequence.check_plan(AC, plan2)["ok"])




class TestConairSpecials(unittest.TestCase):
    """(Mats) CONAIR's own cargo: frozen fish, a golden stone sarcophagus."""

    def test_specials_and_preset(self):
        fish = model.clean_load(AC, model.special("fish", "FISH1"))
        self.assertEqual((fish["code"], fish["dg"]), ("PES", "UN1845 CL9"))      # (dry ice: on the NOTOC)
        self.assertTrue(model.late(fish))                                         # (perishable: last on, first off)
        sarc = model.clean_load(AC, model.special("sarcophagus", "SARC1"))
        self.assertEqual((sarc["uld"], sarc["kg"], sarc["code"]), ("OUT", 16000, "HEA"))
        for seed in range(3):
            plan = model.clean_plan(AC, {"loads": model.preset("conair", random.Random(seed)), "fuel_remaining": 20000,
                                         "fuel_planned": 100000})
            r = sequence.check_plan(AC, plan)
            self.assertTrue(r["ok"], r["problems"])
            self.assertIn("SARC1", r["placed"])
            self.assertGreaterEqual(len(r["placed"]["SARC1"]["positions"]), 2)    # (spread over positions)
            cl = r["climate"]["compartments"]
            fish_at = {k for k, v in cl.items() if any("FISH" in w for w in v["why"])}
            self.assertTrue(fish_at and all(cl[k]["temp"] == "LOW" for k in fish_at))


class TestRandomSizes(unittest.TestCase):
    def test_light_medium_heavy(self):
        # (Mats) random loads in three sizes, the heavy one near the MZFW
        top = AC.mzfw - AC.dow_kg
        for size, lo, hi in (("random_light", 20000, 45000), ("random_medium", 50000, 80000),
                             ("random_heavy", top - 3000, top)):
            for seed in range(3):
                plan = model.clean_plan(AC, {"loads": model.preset(size, random.Random(seed), AC),
                                             "fuel_remaining": 30000, "fuel_planned": 120000})
                kg = sum(ld["kg"] for ld in plan["loads"])
                self.assertTrue(lo <= kg <= hi, (size, kg))
                r = sequence.check_plan(AC, plan)
                self.assertTrue(r["ok"], (size, seed, r["problems"]))


class TestEmptyWeightAndSupernumeraries(unittest.TestCase):
    """(Mats) a plan's own empty weight (PSX doesn't tell) and supernumeraries (SUPRNMRY, 100 kg each) in the ZFW."""

    def test_in_the_zfw_and_cg(self):
        loads = [pmc(1), pmc(2), pmc(3)]
        base = sequence.check_plan(AC, plan(loads))
        p2 = model.clean_plan(AC, dict(plan(loads), dow_kg=170000, suprnmry=4))
        self.assertEqual((p2["dow_kg"], p2["suprnmry"]), (170000, 4))
        ac2 = aircraft.for_plan(p2)
        self.assertEqual(ac2.dow_kg, 170000 + 400)
        self.assertEqual(aircraft.load().dow_kg, AC.dow_kg)                       # (the shared one untouched)
        r = sequence.check_plan(ac2, p2)
        self.assertEqual(r["final"]["zfw_kg"], base["final"]["zfw_kg"] + (170000 - AC.dow_kg) + 400)
        self.assertEqual(r["final"]["payload_kg"], base["final"]["payload_kg"])  # (payload: the cargo)
        # the standard empty weight and no supernumeraries aren't stored; nonsense is refused
        p3 = model.clean_plan(AC, dict(plan(loads), dow_kg=AC.dow_kg, suprnmry=0))
        self.assertNotIn("dow_kg", p3)
        self.assertNotIn("suprnmry", p3)
        self.assertIs(aircraft.for_plan(p3), aircraft.load())
        with self.assertRaises(model.LoadError):
            model.clean_plan(AC, dict(plan(loads), dow_kg=90000))


class TestOwnMaximumWeights(unittest.TestCase):
    def test_mzfw_and_mtow_per_plan(self):
        # (Mats) a plan's own MZFW/MTOW, like its empty weight
        loads = [pmc(i, kg=4700, h=96) for i in range(25)]                     # (112.5 t: over the standard)
        r = sequence.check_plan(AC, plan(loads))
        self.assertFalse(r["ok"])
        p2 = model.clean_plan(AC, dict(plan(loads), mzfw_kg=288000, mtow_kg=412000))
        self.assertEqual((p2["mzfw_kg"], p2["mtow_kg"]), (288000, 412000))
        ac2 = aircraft.for_plan(p2)
        self.assertEqual((ac2.mzfw, ac2.mtow), (288000, 412000))
        self.assertEqual(aircraft.load().mzfw, AC.mzfw)
        r2 = sequence.check_plan(ac2, p2)
        self.assertFalse(any("OVER MAX" in p for p in r2["problems"]), r2["problems"])
        p3 = model.clean_plan(AC, dict(plan(loads), mzfw_kg=AC.mzfw))
        self.assertNotIn("mzfw_kg", p3)
        with self.assertRaises(model.LoadError):
            model.clean_plan(AC, dict(plan(loads), mtow_kg=1000))


class TestTurningAtTheSideDoor(unittest.TestCase):
    """(Mats: the sarcophagus turned through FISH ULDs) a load longer than a row turns in the side doorway, so the
    positions round the door can't be loaded before it."""

    def test_door_area_after_a_turning_load(self):
        sarc = sequence.path(AC, {"cells": [("main", AC.positions["GL"].row, "L"), ("main", AC.positions["HL"].row, "L")]},
                             "side")
        pmc = sequence.path(AC, {"cells": [("main", AC.positions["GL"].row, "L")]}, "side")
        for p in ("MR", "PR", "ML"):                                    # (the door row and the next one forward)
            self.assertIn(AC.positions[p].cells[0], sarc, p)
        self.assertNotIn(AC.positions["RR"].cells[0], sarc)
        self.assertNotIn(AC.positions["MR"].cells[0], pmc)              # (a PMC comes in sideways: no sweep)
        plan = model.clean_plan(AC, {"loads": [dict(model.special("sarcophagus", "SARC1"), pin="GL+HL"),
                                               {"id": "F1", "uld": "PMC", "kg": 3000, "h": 96, "pin": "MR"},
                                               {"id": "F2", "uld": "PMC", "kg": 3000, "h": 96, "pin": "PR"}],
                                     "fuel_remaining": 20000, "fuel_planned": 100000})
        r = sequence.check_plan(AC, plan)
        self.assertTrue(r["ok"], r["problems"])
        order = [x if isinstance(x, str) else x["id"] for x in r["order"]]
        self.assertLess(order.index("SARC1"), order.index("F1"))
        self.assertLess(order.index("SARC1"), order.index("F2"))


class TestDoorPastCargoAboard(unittest.TestCase):
    def test_nose_door_when_cargo_aboard_blocks_the_side_door(self):
        # (psxhacks' campaign, seed 4) a Trip's leg 2: through cargo aboard at GL/HL walls in the left lane from the
        # side door; a new load forward of it must come in by the nose door even though a load staying aboard longer
        # (dest 2) is in that way at its stop -- not "CAN'T GET PAST THE CARGO ALREADY ABOARD"
        plan = dict({'fuel_remaining': 9000, 'fuel_planned': 89000, 'route': 'EHAM-EDDF', 'stops': ['EHAM', 'EDDF', 'REMAIN'], 'leg_no': 2, 'dow_kg': 154600, 'mzfw_kg': 281100, 'mtow_kg': 396893}, loads=[{'id': 'P08', 'uld': 'PMC', 'kg': 2660, 'h': 96, 'code': 'MACH', 'aboard': True, 'pin': 'JR'}, {'id': 'P09', 'uld': 'PMC', 'kg': 3210, 'h': 96, 'code': 'PER', 'aboard': True, 'pin': 'HR'}, {'id': 'P10', 'uld': 'PMC', 'kg': 3670, 'h': 96, 'code': 'PER', 'aboard': True, 'pin': 'HL'}, {'id': 'P13', 'uld': 'PMC', 'kg': 2150, 'h': 96, 'code': 'TEXT', 'aboard': True, 'pin': 'ER'}, {'id': 'P14', 'uld': 'PMC', 'kg': 1850, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'T'}, {'id': 'P15', 'uld': 'PMC', 'kg': 3280, 'h': 118, 'code': 'TEXT', 'aboard': True, 'pin': 'GR'}, {'id': 'P25', 'uld': 'PMC', 'kg': 3850, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'FR'}, {'id': 'P27', 'uld': 'PMC', 'kg': 3200, 'h': 118, 'code': 'GEN', 'aboard': True, 'pin': 'GL'}, {'id': 'P54', 'uld': 'PMC', 'kg': 2240, 'h': 63, 'code': 'GEN', 'aboard': True, 'pin': '31P'}, {'id': 'P01', 'uld': 'PMC', 'kg': 1630, 'h': 96, 'code': 'GEN'}, {'id': 'P02', 'uld': 'PMC', 'kg': 3250, 'h': 96, 'code': 'MACH'}, {'id': 'P03', 'uld': 'PMC', 'kg': 3040, 'h': 96, 'code': 'PER'}, {'id': 'P04', 'uld': 'PMC', 'kg': 1980, 'h': 96, 'code': 'TEXT'}, {'id': 'P05', 'uld': 'PMC', 'kg': 2270, 'h': 96, 'code': 'MACH'}, {'id': 'P06', 'uld': 'PMC', 'kg': 2320, 'h': 96, 'code': 'GEN', 'dest': 2}, {'id': 'P07', 'uld': 'PMC', 'kg': 2830, 'h': 96, 'code': 'MAIL'}, {'id': 'P08-2', 'uld': 'PMC', 'kg': 3290, 'h': 96, 'code': 'PER'}, {'id': 'P09-2', 'uld': 'PMC', 'kg': 2870, 'h': 96, 'code': 'TEXT'}, {'id': 'P10-2', 'uld': 'PMC', 'kg': 3750, 'h': 96, 'code': 'TEXT'}, {'id': 'P11', 'uld': 'PMC', 'kg': 2130, 'h': 96, 'code': 'TEXT'}, {'id': 'P12', 'uld': 'PMC', 'kg': 2570, 'h': 96, 'code': 'GEN'}])
        ac = aircraft.for_plan(plan)
        r = sequence.check_plan(ac, model.clean_plan(ac, plan))
        self.assertTrue(r["ok"], r["problems"])
        self.assertFalse([p for p in r["problems"] if "GET PAST" in p])
        items = [{"id": "NEW", "cells": [("main", 4, "L")], "doors": ["nose", "side"], "rank": 1},
                 {"id": "STAY", "cells": [("main", 3, "L")], "doors": ["nose", "side"], "rank": 2},
                 {"id": "ABOARD", "cells": [("main", 9, "L")], "doors": ["side"], "rank": sequence.ABOARD_RANK}]
        self.assertEqual(sequence.choose_doors(ac, items)["NEW"], "nose")


class TestByPriorityOutOfTime(unittest.TestCase):
    def test_out_of_time_keeps_the_given_placement(self):
        # (psxhacks' campaign, seed 252) the budget gone, every attempt cut short: _by_priority found only the cargo
        # aboard and left every new load out -- the given placement, with more placed, stays
        ac = aircraft.load()
        plan = model.clean_plan(ac, {"loads": [pmc(1), pmc(2), pmc(3)], "fuel_remaining": 0, "fuel_planned": 0})
        f = {"placed": {"P1": {}, "P2": {}}, "unplaced": {"P3": "NO ROOM LEFT"}}
        r = {"problems": [], "restriction": None}
        cut = {"placed": {}, "unplaced": {"P1": "NO ROOM LEFT", "P2": "NO ROOM LEFT", "P3": "NO ROOM LEFT"}}
        with mock.patch.object(fit, "fit", lambda *a, **k: cut), mock.patch.object(fit, "out_of_time", lambda: True), \
                mock.patch.object(sequence, "plan_order", lambda *a, **k: {"restriction": None, "problems": []}):
            got = sequence._by_priority(ac, plan, {}, None, "balance", f, r)
        self.assertIs(got[0], f)


class TestMayFitOnTop(unittest.TestCase):
    def test_only_with_a_free_place(self):
        # (psxhacks' campaign, finding 5) _by_priority tries a later load on top only if one of its places is free
        ac = aircraft.load()
        plan = model.clean_plan(ac, {"loads": [{"id": "BIG", "uld": "PGA", "kg": 9000, "h": 96},
                                               {"id": "P1", "uld": "PMC", "kg": 2000, "h": 96},
                                               {"id": "B", "uld": "BULK", "kg": 300}],
                                     "fuel_remaining": 0, "fuel_planned": 0})
        by = {ld["id"]: ld for ld in plan["loads"]}
        everything = {"placed": {"X%d" % k: {"deck": "main", "cells": [list(c)]} for k, c in
                                 enumerate(c for p in ac.positions.values() if p.deck in ("main", "FWD", "AFT")
                                           for c in p.cells)}}
        self.assertFalse(sequence._may_fit_on_top(ac, plan, everything, by["P1"]))
        self.assertTrue(sequence._may_fit_on_top(ac, plan, everything, by["B"]))           # (the bulk hold is empty)
        self.assertTrue(sequence._may_fit_on_top(ac, plan, {"placed": {}}, by["BIG"]))


# (psxhacks, 2026-11-29) campaign plans whose strict fit searches its whole node budget before the rehandle offer: run
# with a smaller node budget and no time limit, so the result doesn't depend on the machine's speed (at 40,000 nodes
# they took 10-19 s, past PLAN_BUDGET_S on a busy box) -- the strict search fails either way
SMALL_SEARCH = mock.patch.multiple(fit, MAX_NODES=1000)
NO_TIME_LIMIT = mock.patch.multiple(sequence, PLAN_BUDGET_S=1e6)


@SMALL_SEARCH
@NO_TIME_LIMIT
class TestRehandleOfferAft(unittest.TestCase):
    def test_offer_found_with_the_new_cargo_further_aft(self):
        # (psxhacks' campaign, seed 6 leg 3) P04 aboard in the side doorway (PL): the room left is behind it, and aimed
        # mid the rehandled layout had the ZFW CG forward of its limit -- no offer; aimed further aft there is one
        plan = dict({'fuel_remaining': 10000, 'fuel_planned': 61000, 'tiedown': True, 'route': 'PANC-ESSA', 'stops': ['PANC', 'ESSA', 'KJFK'], 'leg_no': 3, 'dow_kg': 166500, 'mzfw_kg': 276691, 'mtow_kg': 396893}, loads=[{'id': 'P06', 'uld': 'PMC', 'kg': 4810, 'h': 96, 'code': 'MAIL', 'aboard': True, 'pin': 'JL'}, {'id': 'P09', 'uld': 'PMC', 'kg': 3570, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'DR', 'dest': 2}, {'id': 'FISH5', 'uld': 'PMC', 'kg': 4260, 'h': 96, 'code': 'PES', 'aboard': True, 'pin': 'JR'}, {'id': 'P01-2', 'uld': 'PMC', 'kg': 2240, 'h': 96, 'code': 'MAIL', 'aboard': True, 'pin': 'ML', 'dest': 2}, {'id': 'P04', 'uld': 'PMC', 'kg': 1730, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'PL', 'dest': 2}, {'id': 'P06-2', 'uld': 'PMC', 'kg': 3220, 'h': 96, 'code': 'TEXT', 'aboard': True, 'pin': 'LR'}, {'id': 'P11', 'uld': 'PMC', 'kg': 4050, 'h': 96, 'code': 'TEXT', 'aboard': True, 'pin': 'KR'}, {'id': 'P01', 'uld': 'PMC', 'kg': 2780, 'h': 96, 'code': 'GEN'}, {'id': 'P02', 'uld': 'PMC', 'kg': 3530, 'h': 96, 'code': 'MAIL'}, {'id': 'P03', 'uld': 'PMC', 'kg': 2250, 'h': 96, 'code': 'GEN', 'dest': 2}, {'id': 'P04-2', 'uld': 'PMC', 'kg': 3560, 'h': 96, 'code': 'GEN', 'dest': 2}, {'id': 'P05-2', 'uld': 'PMC', 'kg': 3750, 'h': 96, 'code': 'TEXT'}, {'id': 'P06-2-3', 'uld': 'PMC', 'kg': 3860, 'h': 96, 'code': 'PER'}, {'id': 'P07-2', 'uld': 'PMC', 'kg': 2190, 'h': 96, 'code': 'GEN'}, {'id': 'P08-2', 'uld': 'PMC', 'kg': 3640, 'h': 96, 'code': 'TEXT'}, {'id': 'P09-2', 'uld': 'PMC', 'kg': 3850, 'h': 96, 'code': 'GEN'}, {'id': 'P50', 'uld': 'PMC', 'kg': 2310, 'h': 63, 'code': 'MAIL'}, {'id': 'P51', 'uld': 'PMC', 'kg': 2010, 'h': 63, 'code': 'PER'}, {'id': 'P52', 'uld': 'PMC', 'kg': 2890, 'h': 63, 'code': 'MAIL'}, {'id': 'AKE1', 'uld': 'AKE', 'kg': 740, 'h': 64, 'code': 'MAIL'}])
        ac = aircraft.for_plan(plan)
        r = sequence.check_plan(ac, model.clean_plan(ac, plan))
        self.assertEqual(r["ask_rehandle"]["loads"], ["P04-2", "P03"])
        self.assertIn("P04", r["ask_rehandle"]["aboard"])
        r = sequence.check_plan(ac, model.clean_plan(ac, dict(plan, rehandle_ok=True)))
        self.assertTrue(r["ok"], r["problems"])
        self.assertFalse(r["unplaced"])


class TestPlanBudget(unittest.TestCase):
    def test_deadline_ends_searches_and_is_restored(self):
        # (psxhacks' campaign, finding 5b) check_plan's searches stop at its budget, keeping the best so far
        import time as _time
        ac = aircraft.load()
        plan = model.clean_plan(ac, {"loads": model.preset("general", random.Random(1)), "fuel_remaining": 20000,
                                     "fuel_planned": 100000})
        self.assertFalse(fit.out_of_time())
        old = fit.set_deadline(_time.monotonic() - 1)          # (already past)
        try:
            self.assertTrue(fit.out_of_time())
            f = fit.fit(ac, plan["loads"])
            self.assertTrue(f["placed"])                        # (the greedy placement still)
        finally:
            fit.set_deadline(old)
        with mock.patch.object(sequence, "PLAN_BUDGET_S", 0.0):
            r = sequence.check_plan(ac, plan)
        self.assertIn("placed", r)
        self.assertFalse(fit.out_of_time())                     # (no deadline left behind)


@SMALL_SEARCH
@NO_TIME_LIMIT
class TestRehandleOfferWithinMzfw(unittest.TestCase):
    def test_offer_for_what_fits_within_the_mzfw(self):
        # (psxhacks' campaign, seed 130 leg 4) both walled loads placed by rehandling go over the MZFW, and the doors
        # were chosen as if the cargo aboard couldn't move: no offer -- now P22 is offered, P23 (later) stays out
        plan = dict({'fuel_remaining': 12000, 'fuel_planned': 83000, 'tiedown': False, 'route': 'OMDB-ELLX', 'stops': ['OMDB', 'ELLX', 'REMAIN'], 'leg_no': 4, 'dow_kg': 168300, 'mzfw_kg': 274600, 'mtow_kg': 364700}, loads=[{'id': 'P03', 'uld': 'PMC', 'kg': 3160, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'GL'}, {'id': 'P05', 'uld': 'PMC', 'kg': 2940, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER', 'aboard': True, 'pin': 'JL'}, {'id': 'P07-2', 'uld': 'PMC', 'kg': 2320, 'l': 125, 'w': 96, 'h': 96, 'code': 'MAIL', 'aboard': True, 'pin': 'LR'}, {'id': 'P06', 'uld': 'PMC', 'kg': 2600, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER'}, {'id': 'P08', 'uld': 'PMC', 'kg': 3660, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P51', 'uld': 'PMC', 'kg': 3100, 'l': 125, 'w': 96, 'h': 63, 'code': 'TEXT'}, {'id': 'P52', 'uld': 'PMC', 'kg': 2530, 'l': 125, 'w': 96, 'h': 63, 'code': 'MAIL'}, {'id': 'P07', 'uld': 'PMC', 'kg': 2940, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P01', 'uld': 'PMC', 'kg': 1650, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER'}, {'id': 'P09-2', 'uld': 'PMC', 'kg': 2840, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P01-2', 'uld': 'PMC', 'kg': 2290, 'l': 125, 'w': 96, 'h': 96, 'code': 'TEXT'}, {'id': 'P04', 'uld': 'PMC', 'kg': 2860, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER'}, {'id': 'P05-2', 'uld': 'PMC', 'kg': 3050, 'l': 125, 'w': 96, 'h': 96, 'code': 'TEXT'}, {'id': 'P06-2', 'uld': 'PMC', 'kg': 3120, 'l': 125, 'w': 96, 'h': 96, 'code': 'MACH'}, {'id': 'P07-2-2', 'uld': 'PMC', 'kg': 3640, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'dest': 2}, {'id': 'P08-2', 'uld': 'PMC', 'kg': 2180, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER'}, {'id': 'P09', 'uld': 'PMC', 'kg': 3500, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER'}, {'id': 'P10', 'uld': 'PMC', 'kg': 2900, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P11', 'uld': 'PMC', 'kg': 3600, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P12', 'uld': 'PMC', 'kg': 2550, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P13', 'uld': 'PMC', 'kg': 2110, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN'}, {'id': 'P14', 'uld': 'PMC', 'kg': 2140, 'l': 125, 'w': 96, 'h': 96, 'code': 'TEXT'}, {'id': 'P15', 'uld': 'PMC', 'kg': 2510, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN'}, {'id': 'P16', 'uld': 'PMC', 'kg': 3720, 'l': 125, 'w': 96, 'h': 96, 'code': 'MACH', 'dest': 2}, {'id': 'P17', 'uld': 'PMC', 'kg': 1940, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'dest': 2}, {'id': 'P18', 'uld': 'PMC', 'kg': 3680, 'l': 125, 'w': 96, 'h': 118, 'code': 'PER'}, {'id': 'P19', 'uld': 'PMC', 'kg': 3310, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P20', 'uld': 'PMC', 'kg': 2150, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P21', 'uld': 'PMC', 'kg': 3260, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN'}, {'id': 'P22', 'uld': 'PMC', 'kg': 3740, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN', 'dest': 2}, {'id': 'P23', 'uld': 'PMC', 'kg': 3270, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN', 'dest': 2}, {'id': 'P50', 'uld': 'PMC', 'kg': 2540, 'l': 125, 'w': 96, 'h': 63, 'code': 'TEXT', 'dest': 2}, {'id': 'P51-2', 'uld': 'PMC', 'kg': 3140, 'l': 125, 'w': 96, 'h': 63, 'code': 'PER'}, {'id': 'P52-2', 'uld': 'PMC', 'kg': 2270, 'l': 125, 'w': 96, 'h': 63, 'code': 'TEXT'}, {'id': 'P53', 'uld': 'PMC', 'kg': 1820, 'l': 125, 'w': 96, 'h': 63, 'code': 'GEN'}, {'id': 'P54', 'uld': 'PMC', 'kg': 1870, 'l': 125, 'w': 96, 'h': 63, 'code': 'PER', 'dest': 2}, {'id': 'P55', 'uld': 'PMC', 'kg': 2790, 'l': 125, 'w': 96, 'h': 63, 'code': 'GEN'}, {'id': 'P56', 'uld': 'PMC', 'kg': 2290, 'l': 125, 'w': 96, 'h': 63, 'code': 'PER'}, {'id': 'AKE1', 'uld': 'AKE', 'kg': 970, 'l': 61, 'w': 60, 'h': 64, 'code': 'GEN'}, {'id': 'AKE2', 'uld': 'AKE', 'kg': 870, 'l': 61, 'w': 60, 'h': 64, 'code': 'MAIL'}, {'id': 'BLK', 'uld': 'BULK', 'kg': 1160, 'l': 0, 'w': 0, 'h': 0, 'code': 'GEN'}])
        ac = aircraft.for_plan(plan)
        r = sequence.check_plan(ac, model.clean_plan(ac, plan))
        self.assertEqual(r["ask_rehandle"]["loads"], ["P22"])
        r = sequence.check_plan(ac, model.clean_plan(ac, dict(plan, rehandle_ok=True)))
        self.assertIn("P22", r["placed"])
        self.assertEqual(list(r["unplaced"]), ["P23"])
        self.assertFalse(r["problems"])


@SMALL_SEARCH
@NO_TIME_LIMIT
class TestRehandleOfferBehindThroughCargo(unittest.TestCase):
    def test_offer_when_the_room_is_behind_through_cargo(self):
        # (psxhacks' campaign, seed 10 leg 2) the room left was behind through cargo for a later stop; only one of the
        # three walled loads balances: it is offered
        plan = dict({'fuel_remaining': 11000, 'fuel_planned': 127000, 'tiedown': False, 'route': 'EDDF-OMDB', 'stops': ['EDDF', 'OMDB', 'YSSY', 'ESSA'], 'leg_no': 2, 'dow_kg': 175100, 'mzfw_kg': 276691, 'mtow_kg': 396893}, loads=[{'id': 'P01', 'uld': 'PMC', 'kg': 1980, 'l': 125, 'w': 96, 'h': 96, 'code': 'TEXT', 'aboard': True, 'pin': 'T'}, {'id': 'P06', 'uld': 'PMC', 'kg': 2560, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'HL', 'dest': 2}, {'id': 'P08', 'uld': 'PMC', 'kg': 3270, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'aboard': True, 'pin': 'FL', 'dest': 2}, {'id': 'P12', 'uld': 'PMC', 'kg': 3140, 'l': 125, 'w': 96, 'h': 96, 'code': 'MAIL', 'aboard': True, 'pin': 'EL'}, {'id': 'P16', 'uld': 'PMC', 'kg': 3380, 'l': 125, 'w': 96, 'h': 118, 'code': 'MACH', 'aboard': True, 'pin': 'JL'}, {'id': 'P18', 'uld': 'PMC', 'kg': 2510, 'l': 125, 'w': 96, 'h': 96, 'code': 'TEXT', 'aboard': True, 'pin': 'PL', 'dest': 2}, {'id': 'P20', 'uld': 'PMC', 'kg': 3150, 'l': 125, 'w': 96, 'h': 96, 'code': 'PER', 'aboard': True, 'pin': 'GL', 'dest': 3}, {'id': 'P22', 'uld': 'PMC', 'kg': 3660, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN', 'aboard': True, 'pin': 'FR', 'dest': 2}, {'id': 'P24', 'uld': 'PMC', 'kg': 2650, 'l': 125, 'w': 96, 'h': 118, 'code': 'GEN', 'aboard': True, 'pin': 'JR'}, {'id': 'P53', 'uld': 'PMC', 'kg': 2730, 'l': 125, 'w': 96, 'h': 63, 'code': 'TEXT', 'aboard': True, 'pin': '31P', 'dest': 2}, {'id': 'AKE1', 'uld': 'AKE', 'kg': 690, 'l': 61, 'w': 60, 'h': 64, 'code': 'MAIL', 'aboard': True, 'pin': '43R', 'dest': 2}, {'id': 'P01-2', 'uld': 'PMC', 'kg': 3980, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'dest': 2}, {'id': 'P02', 'uld': 'PMC', 'kg': 2180, 'l': 125, 'w': 96, 'h': 96, 'code': 'MACH', 'dest': 3}, {'id': 'P03', 'uld': 'PMC', 'kg': 3520, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P04', 'uld': 'PMC', 'kg': 3120, 'l': 125, 'w': 96, 'h': 96, 'code': 'MAIL'}, {'id': 'P05', 'uld': 'PMC', 'kg': 2790, 'l': 125, 'w': 96, 'h': 96, 'code': 'MACH'}, {'id': 'P06-2', 'uld': 'PMC', 'kg': 2080, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN'}, {'id': 'P07', 'uld': 'PMC', 'kg': 2310, 'l': 125, 'w': 96, 'h': 96, 'code': 'GEN', 'dest': 2}])
        ac = aircraft.for_plan(plan)
        r = sequence.check_plan(ac, model.clean_plan(ac, plan))
        self.assertEqual(r["ask_rehandle"]["loads"], ["P02"])
