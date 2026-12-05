"""frankencargo's own tests (the engine has its own, in engine/tests).

The Trip file, through cargo between legs, a whole loading and unloading on the simulated
aircraft, and the web API.
"""
import json
import os
import random
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase
from aiohttp import web

from frankencargo import cluster, links, loader as loader_mod, standby, trip as trip_mod  # pylint: disable=no-name-in-module
from frankencargo.engine import aircraft, loading, model  # pylint: disable=no-name-in-module
from frankencargo.webui import WebUI  # pylint: disable=no-name-in-module

NO_HICCUPS = {"NO_SHOW": 0, "STUCK": 0, "LOADER_BREAKS": 0, "WEIGHT_OFF": 0, "PAPERWORK": 0,
              "EXTRA": 0, "FIND_LASHED": 0, "FIND_PLAIN": 0, "HOLD": 0, "JAMMED": 0, "DAMAGE": 0}


def pmc(i, kg=3000, dest=None):
    """Return a PMC pallet; dest: the stop index it comes off at (2 = the leg after next ...)."""
    ld = {"id": f"P{i:02d}", "uld": "PMC", "kg": kg, "h": 96, "code": "GEN",
          "desc": "General cargo"}
    if dest:
        ld["dest"] = dest
    return ld


def planned(t, leg, loads, fuel=(20000, 60000)):
    """Give a leg a plan with these loads, checked (not finished)."""
    f = t.flight(leg)
    f["plan"] = t.clean(dict(f["plan"], loads=loads, fuel_remaining=fuel[0],
                             fuel_planned=fuel[1]), leg)
    f["result"] = t.check(f["plan"])
    return f


def run(ld, until, limit=4000, step=5.0):
    """Tick the loader (faked clock) until until() or limit ticks; return the ticks used."""
    now = time.time()
    with mock.patch.multiple(loading, **NO_HICCUPS):
        for n in range(limit):
            now += step
            with mock.patch("time.time", return_value=now):
                ld.tick(now)
            if until():
                return n
    raise AssertionError(f"not done in {limit:d} ticks")


class TestTripFile(unittest.TestCase):
    """A Trip: legs from its route, saved atomically, read back as it was."""

    def test_new_trip_and_round_trip(self):
        """Make a new Trip, save it and read it back."""
        data = trip_mod.new_trip("ESSA-EHAM-KJFK", "BAN", "test")
        self.assertEqual([f["plan"]["stops"] for f in data["flights"]],
                         [["ESSA", "EHAM", "KJFK"], ["EHAM", "KJFK", model.REMAIN]])
        with tempfile.TemporaryDirectory() as d:
            t = trip_mod.Trip(data, os.path.join(d, "trip.json"))
            t.changed(now=True)
            self.assertEqual(t.seq, 1)
            again = trip_mod.Trip.load(t.path)
            self.assertEqual(again.data, t.data)
            # (no temp file left)
            self.assertEqual([n for n in os.listdir(d) if n.startswith(".trip-")], [])

    def test_airline_and_callsign(self):
        """The airline is the Trip's; a leg's callsign is its own, else airline + flight number."""
        with self.assertRaises(trip_mod.TripError):
            trip_mod.new_trip("ESSA-EHAM", "Martinair")
        data = trip_mod.new_trip("ESSA-EHAM-KJFK", "mph")
        self.assertEqual(data["trip"]["airline"], "MPH")
        f1, f2 = data["flights"]
        self.assertEqual(trip_mod.callsign_of(data, f1), "")
        f1["plan"]["flight"] = "126"
        self.assertEqual(trip_mod.callsign_of(data, f1), "MPH126")
        f2["callsign"] = "MPH9A"
        self.assertEqual(trip_mod.callsign_of(data, f2), "MPH9A")

    def test_any_airline(self):
        """Any 3-letter ICAO code is an airline, named or not; the suggested ones keep theirs."""
        data = trip_mod.new_trip("ESSA-EHAM", "sas", airline_name_="Scandinavian")
        self.assertEqual((data["trip"]["airline"], trip_mod.airline_name(data)),
                         ("SAS", "Scandinavian"))
        self.assertEqual(trip_mod.airlines_for(data)["SAS"], "Scandinavian")
        self.assertEqual(trip_mod.airline_name(trip_mod.new_trip("ESSA-EHAM", "GTI")),
                         "Atlas Air")
        self.assertEqual(trip_mod.airline_name(trip_mod.new_trip("ESSA-EHAM", "ABW")), "")
        for bad in ("AB", "ABCD", "A1B"):
            with self.assertRaises(trip_mod.TripError):
                trip_mod.new_trip("ESSA-EHAM", bad)

    def test_bad_route_and_aircraft(self):
        """Refuse bad routes and aircraft weights; take good ones into every plan."""
        for route in ("ESSA", "ESSA-ESSA", "ESSA-E!AM"):
            with self.assertRaises(trip_mod.TripError):
                trip_mod.new_trip(route)
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM"))
        with self.assertRaises(trip_mod.TripError):
            t.set_aircraft({"mzfw_kg": 100})
        t.set_aircraft({"tail": "se-rka", "mzfw_kg": 270000})
        self.assertEqual((t.data["aircraft"]["tail"], t.data["aircraft"]["mzfw_kg"]),
                         ("SE-RKA", 270000))
        # (every plan has the Trip's weights)
        self.assertEqual(t.flight(1)["plan"]["mzfw_kg"], 270000)

    def test_new_weights_take_planned_legs_back_to_draft(self):
        """A changed weight takes a planned, not loaded, leg back to draft; a tail alone doesn't."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        t.flight(1)["status"] = "finished"
        t.flight(2)["status"] = "completed"
        self.assertEqual(t.set_aircraft({"tail": "SE-RKB"}), [])
        self.assertEqual(t.flight(1)["status"], "finished")
        self.assertEqual(t.set_aircraft({"mtow_kg": t.data["aircraft"]["mtow_kg"] - 1000}), [1])
        self.assertEqual((t.flight(1)["status"], t.flight(2)["status"]), ("draft", "completed"))
        self.assertIn("BACK TO DRAFT", t.flight(1)["events"][-1]["text"])

    def test_busy_text_and_file_name(self):
        """Say what a new Trip would lose; name the file after the route and how far it got."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        self.assertIsNone(t.busy_text())
        self.assertEqual(t.file_name(0),
                         "frankencargo-ESSA-EHAM-KJFK-planning-19700101T0000Z.json")
        t.flight(1)["completed_at"] = "x"
        t.flight(2)["status"] = "done"
        self.assertEqual(t.busy_text(), "leg 2 (EHAM-KJFK) has its cargo aboard")
        self.assertIn("-leg2-cargo-aboard-", t.file_name())

    def test_file_with_a_loading_is_taken_back(self):
        """Take a loading in a Trip file back to its finished plan; refuse other formats."""
        data = trip_mod.new_trip("ESSA-EHAM")
        data["flights"][0].update(status="loading", loading={"phase": "loading"})
        data = trip_mod.from_file_data(json.loads(json.dumps(data)))
        self.assertEqual((data["flights"][0]["status"], data["flights"][0]["loading"]),
                         ("finished", None))
        with self.assertRaises(trip_mod.TripError):
            trip_mod.from_file_data({"format": 99})


def main_module():
    """Return frankencargo.py (the package of the same name shadows it for import)."""
    import importlib.util  # pylint: disable=import-outside-toplevel
    script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frankencargo.py")
    spec = importlib.util.spec_from_file_location("frankencargo_main", script)
    fc_main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fc_main)
    return fc_main


class TestTripLock(unittest.TestCase):
    """Two frankencargos can't share a Trip file."""

    def test_second_one_on_a_trip_file_refuses_to_start(self):
        """Check the second lock on a Trip file exits, and another file is fine."""
        fc_main = main_module()
        with tempfile.TemporaryDirectory() as d:
            first = fc_main.App.lock_trip(os.path.join(d, "trip.json"))
            with self.assertRaises(SystemExit):
                fc_main.App.lock_trip(os.path.join(d, "trip.json"))
            other = fc_main.App.lock_trip(os.path.join(d, "trip2.json"))
            first.close()
            other.close()


class TestRestart(unittest.TestCase):
    """A restart mid-loading carries on with the loading (the working copy isn't reset)."""

    def test_working_copy_keeps_its_loading(self):
        """A Trip saved mid-loading opens still loading, and the loader resumes it."""
        fc_main = main_module()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "trip.json")
            t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM"), path)
            link = links.VirtualLink()
            ld = loader_mod.Loader(t, link)
            f = planned(t, 1, [pmc(i) for i in range(1, 5)], fuel=(60000, 60000))
            f["status"] = "finished"
            link.control("ext_on")
            with mock.patch.multiple(loading, **NO_HICCUPS):
                ld.start(1, "TEST", speed=10)
            t.save(force=True)
            again = fc_main.App._open_trip(path)  # pylint: disable=protected-access
            self.assertEqual(again.flight(1)["status"], "loading")
            self.assertIsNotNone(again.flight(1)["loading"])
            ld2 = loader_mod.Loader(again, links.VirtualLink())
            ld2.resume()
            self.assertIsNotNone(ld2.live)


class TestThroughCargo(unittest.TestCase):
    """(Mats) a ULD for a later airport is in the next leg's plan while planning.

    Aboard where this leg puts it.
    """

    def test_sync_and_preset_keeps_it(self):
        """Put a through ULD into the next leg's plan, aboard."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        ld = loader_mod.Loader(t, links.VirtualLink())
        planned(t, 1, [pmc(1), pmc(2), pmc(3, dest=2)])
        ld.sync_trip(1)
        nxt = t.flight(2)["plan"]["loads"]
        self.assertEqual([x["id"] for x in nxt], ["P03"])
        self.assertTrue(nxt[0]["aboard"])
        self.assertEqual(nxt[0]["through"]["leg"], 1)
        self.assertNotIn("dest", nxt[0])                    # (KJFK is the next leg's ARR)


class TestLoadingAndUnloading(unittest.TestCase):
    """A whole leg on the simulated aircraft.

    Loading, the loadsheet, flying, unloading, the hand-over.
    """

    def test_two_legs(self):
        """Load, fly and unload leg 1, with a through ULD left aboard for leg 2."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        link = links.VirtualLink()
        ld = loader_mod.Loader(t, link)
        f = planned(t, 1, [pmc(i) for i in range(1, 5)] + [pmc(5, dest=2)], fuel=(60000, 60000))
        ld.sync_trip(1)
        self.assertTrue(f["result"]["ok"], f["result"]["problems"])
        f["status"] = "finished"
        link.control("ext_on")
        with self.assertRaises(loader_mod.LoaderError):
            ld.start(2, "TEST")                                          # (not finished)
        with mock.patch.multiple(loading, **NO_HICCUPS):
            ld.start(1, "TEST", speed=60, auto=True)
        run(ld, lambda: ld.live is None and f["status"] == "done")
        self.assertEqual(len(f["loading"]["aboard"]), 5)
        self.assertTrue(f["loading"]["sheet_printed"])      # (the planned fuel was aboard)
        self.assertEqual(round(link.v["zfw_kg"]), aircraft.load().dow_kg + 15000)
        # (Mats 2026-11-29) issued, but printed only once the captain accepts it
        self.assertFalse(any("LOADSHEET" in p["text"] for p in link.v["printouts"]))
        ld.accept_sheet(1, "CAPTAIN")
        self.assertTrue(any("LOADSHEET" in p["text"] and "ACCEPTED BY CAPTAIN" in p["text"]
                            for p in link.v["printouts"]))
        link.control("engines_on")
        link.control("brake_off")
        link.control("beacon_on")
        link.control("fly", 20000)
        run(ld, lambda: (ld.watch or {}).get("st", {}).get("arrival", {}).get("stage") == "landed")
        for action in ("brake_on", "engines_off", "beacon_off"):
            link.control(action)
        run(ld, lambda: f.get("completed_at") is not None)
        nxt = t.flight(2)["plan"]["loads"]
        # (still aboard for KJFK)
        self.assertEqual([(x["id"], x.get("aboard")) for x in nxt], [("P05", True)])
        self.assertEqual(t.current_leg(), 2)


class TestLoadNextStraightAfter(unittest.TestCase):
    """(Mats) Unloading with the next leg loaded straight after: its doors stay open."""

    def _unloading(self, finish_next):
        """Load and fly leg 1, plan leg 2 (finished or not), start unloading at EHAM."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        link = links.VirtualLink()
        ld = loader_mod.Loader(t, link)
        f = planned(t, 1, [pmc(i) for i in range(1, 5)] + [pmc(5, dest=2)], fuel=(60000, 60000))
        ld.sync_trip(1)
        f["status"] = "finished"
        link.control("ext_on")
        with mock.patch.multiple(loading, **NO_HICCUPS):
            ld.start(1, "TEST", speed=60, auto=True)
        run(ld, lambda: ld.live is None and f["status"] == "done")
        ld.accept_sheet(1, "CAPTAIN")
        nxt = t.flight(2)
        nxt["plan"] = t.clean(dict(nxt["plan"], loads=nxt["plan"]["loads"] +
                                   [pmc(6), pmc(7)], fuel_remaining=20000,
                                   fuel_planned=60000), 2)
        nxt["result"] = t.check(nxt["plan"])
        self.assertTrue(nxt["result"]["ok"], nxt["result"]["problems"])
        if finish_next:
            nxt["status"] = "finished"
        with mock.patch.multiple(loading, **NO_HICCUPS):
            ld.start_unloading(1, "TEST")
        with self.assertRaises(loader_mod.LoaderError):
            ld.act(2, "then_load", "TEST", value=1)                    # (no unloading there)
        ld.act(1, "then_load", "TEST", value=1)
        self.assertTrue(ld.live_view(1)["then_load"])
        return t, link, ld, f, nxt

    def test_doors_stay_open_and_the_next_leg_loads(self):
        """Check the next leg's doors stay open and its loading starts at once."""
        t, link, ld, f, nxt = self._unloading(True)
        run(ld, lambda: f.get("completed_at") is not None)
        kept = f["loading"]["unload_st"]["kept_open"]
        self.assertTrue(kept)
        self.assertEqual(nxt["status"], "loading")
        self.assertEqual(ld.live["leg"], 2)
        for d in kept:
            self.assertEqual(nxt["loading"]["doors"][d]["state"], "open")
            self.assertTrue(nxt["loading"]["doors"][d]["loader"])
            self.assertEqual(f["loading"]["unload_st"]["psx_doors"][d], "open")
        self.assertTrue(any("LEFT OPEN FOR LEG 2" in p["text"] for p in link.v["printouts"]))
        run(ld, lambda: ld.live is None and nxt["status"] == "done")
        self.assertEqual(sorted(nxt["loading"]["aboard"]), ["P05", "P06", "P07"])
        self.assertEqual(t.current_leg(), 2)

    def test_next_plan_not_finished_the_doors_close(self):
        """Check the doors close as usual when the next leg's plan isn't finished."""
        t, _, ld, f, nxt = self._unloading(False)
        run(ld, lambda: f.get("completed_at") is not None)
        ust = f["loading"]["unload_st"]
        self.assertEqual(ust["kept_open"], [])
        self.assertTrue(all(v == "closed" for d, v in ust["psx_doors"].items()
                            if d in loading.DOOR_NAMES))
        self.assertEqual(nxt["status"], "draft")
        self.assertIsNone(ld.live)
        self.assertTrue(any("NO LOADING STRAIGHT AFTER" in e["text"]
                            for e in t.flight(1)["events"]))


class TestAbort(unittest.TestCase):
    """An aborted loading in a Trip."""

    def test_abort_leaves_the_leg_finished_and_current(self):
        """The leg is finished again (loadable again), and the Trip stays on it."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        link = links.VirtualLink()
        ld = loader_mod.Loader(t, link)
        f = planned(t, 1, [pmc(i) for i in range(1, 5)], fuel=(60000, 60000))
        f["status"] = "finished"
        link.control("ext_on")
        with mock.patch.multiple(loading, **NO_HICCUPS):
            ld.start(1, "TEST", speed=10)
        ld.act(1, "abort", "TEST")
        run(ld, lambda: ld.live is None)
        self.assertEqual((f["status"], f["loading"], t.current_leg()), ("finished", None, 1))
        self.assertTrue(any("LOADING ABORTED" in e["text"] for e in f["events"]))
        self.assertEqual(round(link.v["zfw_kg"]), aircraft.load().dow_kg)
        with mock.patch.multiple(loading, **NO_HICCUPS):
            ld.start(1, "TEST", speed=10)                    # (and it can be loaded again)
        self.assertEqual(f["status"], "loading")

    def test_old_aborted_leg_comes_back_finished(self):
        """A Trip file with an aborted leg (before this fix) has it finished again."""
        data = trip_mod.new_trip("ESSA-EHAM")
        data["flights"][0].update(status="aborted", loading={"phase": "aborted"})
        data = trip_mod.from_file_data(json.loads(json.dumps(data)))
        self.assertEqual((data["flights"][0]["status"], data["flights"][0]["loading"]),
                         ("finished", None))


class TestUnloadingQuestions(unittest.TestCase):
    """The ground crew's questions during an unloading (the leg is "done" then)."""

    def test_question_during_unloading_can_be_answered(self):
        """A "leave" (not allowed on a done leg otherwise) reaches the engine while unloading."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM"))
        ld = loader_mod.Loader(t, links.VirtualLink())
        f = planned(t, 1, [pmc(1)])
        f["status"] = "done"
        st = {"phase": "loading", "unload": True, "decision": {"kind": "stuck", "id": "P01",
                                                               "options": ["wait", "leave"]}}
        ld.live = {"leg": 1, "parent": {"phase": "done"}, "st": st, "rng": random.Random(1)}
        with mock.patch.object(loading, "decide", return_value=[]) as decide, \
                mock.patch.object(ld, "_handle"):
            ld.act(1, "leave", "TEST")
        self.assertEqual(decide.call_args[0][4], "leave")
        ld.live = None                                       # (no unloading: refused as before)
        with self.assertRaises(loader_mod.LoaderError):
            ld.act(1, "leave", "TEST")


class TestQuestionTimeout(unittest.TestCase):
    """A question nobody answers gets the safe choice after 5 minutes (Mats 2026-11-29)."""

    def test_safe_choice_is_never_an_abort(self):
        """The safe answer per kind of question; abort and offload never."""
        sc = loader_mod.safe_choice
        self.assertEqual(sc({"kind": "overweight", "options": ["leave", "abort"]}), "leave")
        self.assertEqual(sc({"kind": "heavy", "options": ["takeoff", "abort"]}), "takeoff")
        self.assertEqual(sc({"kind": "extra", "options": ["accept", "decline"]}), "decline")
        self.assertEqual(sc({"kind": "delayed", "options": ["wait", "last", "leave", "abort"]}),
                         "last")
        self.assertEqual(sc({"kind": "stuck", "options": ["wait", "offload", "abort"]}), "wait")
        self.assertIsNone(sc({"kind": "stuck", "options": ["offload", "abort"]}))

    def _ld(self, st, status="loading"):
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM"))
        ld = loader_mod.Loader(t, links.VirtualLink())
        f = planned(t, 1, [pmc(1)])
        f["status"] = status
        ld.live = {"leg": 1, "st": st, "parent": None, "rng": random.Random(1)}
        return ld

    def _run(self, ld, at):
        with mock.patch.object(ld, "act") as act, mock.patch.object(ld, "accept_sheet") as acc, \
                mock.patch("time.time", return_value=at):
            ld._ask_timeout()  # pylint: disable=protected-access
        return act, acc

    def test_timeout_takes_the_safe_choice(self):
        """Counted from when the question is first seen (real time); then the safe answer."""
        st = {"decision": {"kind": "overweight", "id": "P01", "text": "P01 WEIGHS ...",
                           "options": ["leave", "abort"]}}
        ld = self._ld(st)
        act, _ = self._run(ld, 1000.0)
        act.assert_not_called()
        self.assertEqual((st["ask"]["since"], st["ask"]["safe"]), (1000.0, "leave"))
        act, _ = self._run(ld, 1000.0 + loader_mod.DECISION_TIMEOUT_S - 1)
        act.assert_not_called()
        act, _ = self._run(ld, 1000.0 + loader_mod.DECISION_TIMEOUT_S)
        act.assert_called_once_with(1, "leave", "LOADMASTER (NO ANSWER)")
        self.assertIn("NO ANSWER FOR 5 MINUTES", ld.trip.flight(1)["events"][-1]["text"])

    def test_inspection_findings_get_fixed(self):
        """Open findings nobody acts on are sent to the ground crew to fix."""
        st = {"phase": "done", "inspection": {"findings": [{"id": "P01", "state": "open"}]}}
        ld = self._ld(st)
        self._run(ld, 1000.0)
        self.assertEqual(st["ask"]["kind"], "inspection")
        act, _ = self._run(ld, 1000.0 + loader_mod.DECISION_TIMEOUT_S)
        act.assert_called_once_with(1, "fix", "LOADMASTER (NO ANSWER)")

    def test_loadsheet_waits_for_the_captain(self):
        """An issued loadsheet is asked about without a timeout: never accepted for the captain."""
        st = {"phase": "done"}
        ld = self._ld(st, status="done")
        with mock.patch.object(loader_mod, "loadsheet_issued", return_value=True):
            self._run(ld, 1000.0)
            self.assertEqual((st["ask"]["kind"], st["ask"]["safe"]), ("loadsheet", None))
            _, acc = self._run(ld, 1000.0 + 10 * loader_mod.DECISION_TIMEOUT_S)
        acc.assert_not_called()

    def test_answered_question_clears_its_countdown(self):
        """Once nothing is asked any more, the popup's countdown goes."""
        st = {"decision": {"kind": "stuck", "id": "P01", "text": "...",
                           "options": ["wait", "abort"]}}
        ld = self._ld(st)
        self._run(ld, 1000.0)
        self.assertIn("ask", st)
        st["decision"] = None
        self._run(ld, 1001.0)
        self.assertNotIn("ask", st)


class TestStandby(unittest.TestCase):
    """The standby slot: a Trip from Flight Centre, kept until frankencargo's page uses it."""

    def test_receive_keep_and_take(self):
        """A good Trip is kept (who, when), a bad one refused; taking it gives a fresh Trip."""
        with tempfile.TemporaryDirectory() as d:
            slot = standby.Slot(os.path.join(d, "trip.standby.json"))
            self.assertIsNone(slot.get())
            with self.assertRaises(trip_mod.TripError):
                slot.trip()
            ok, err = slot.receive({"id": "u1", "trip": {"nonsense": 1}, "by": "MATS"})
            self.assertFalse(ok)
            self.assertIn("not a usable Trip", err)
            self.assertIsNone(slot.get())
            data = json.loads(json.dumps(trip_mod.new_trip("KBOS-EGLL-EDDF", "BAN", "Test")))
            ok, err = slot.receive({"id": "u2", "trip": data, "by": "MATS", "title": "two legs"})
            self.assertTrue(ok, err)
            got = slot.get()
            self.assertEqual((got["id"], got["by"], got["title"]), ("u2", "MATS", "two legs"))
            self.assertEqual(slot.trip()["trip"]["route"], ["KBOS", "EGLL", "EDDF"])
            slot.discard()
            self.assertIsNone(slot.get())

    def test_a_simulated_trip_arrives_as_plans(self):
        """A Trip simulated to completion in Flight Centre arrives with its legs back to plans."""
        data = json.loads(json.dumps(trip_mod.new_trip("KBOS-EGLL-EDDF", "BAN", "Test")))
        data["flights"][0].update(status="done", loading={"aboard": []}, completed_at="x",
                                  events=[{"id": 1, "t": 0, "kind": "info", "text": "x"}],
                                  next_event=2, changes=["x"])
        data["virtual"] = {"v": {}, "log": []}
        with tempfile.TemporaryDirectory() as d:
            slot = standby.Slot(os.path.join(d, "trip.standby.json"))
            self.assertTrue(slot.receive({"id": "u3", "trip": data, "by": "MATS"})[0])
            got = slot.trip()
        f = got["flights"][0]
        self.assertEqual((f["status"], f["loading"], f["completed_at"], f["events"],
                          f["next_event"], f["changes"]), ("finished", None, None, [], 1, []))
        self.assertEqual(got["flights"][1]["status"], "draft")
        self.assertIsNone(got["virtual"])

    def test_upload_over_the_network(self):
        """An UPLOAD from frankenpush is kept, and the one running the cargo answers UPLOADED."""
        app = mock.Mock()
        app.standby_received.return_value = (True, None)
        app.name = "MACRO"
        node = cluster.Node(app, "00000000-0000-0000-0000-000000000001", standalone=True)
        sent = []
        node.send = lambda kind, payload: sent.append((kind, cluster.decode(payload)))
        body = {"id": "u3", "trip": {"x": 1}, "by": "MATS"}
        node.received(cluster.message("11111111-2222-3333-4444-555555555555", "UPLOAD",
                                      cluster.encode(body)))
        app.standby_received.assert_called_once_with(body)
        self.assertEqual(sent, [("UPLOADED", {"id": "u3", "ok": True, "error": None,
                                              "name": "MACRO"})])


class TestHandOver(unittest.TestCase):
    """The hand-over after unloading at a stop."""

    def test_through_cargo_that_never_flew_isnt_carried(self):
        """A ULD for a later stop left behind at the origin isn't loaded at the stop."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        ld = loader_mod.Loader(t, links.VirtualLink())
        f = planned(t, 1, [pmc(1), pmc(2, dest=2), pmc(3, dest=2)])
        ld.sync_trip(1)
        self.assertEqual(sorted(x["id"] for x in t.flight(2)["plan"]["loads"]), ["P02", "P03"])
        placed = f["result"]["placed"]
        # (P03 didn't show up at ESSA: only P01 and P02 flew; P01 came off at EHAM)
        st = {"aboard": {"P02": True}, "kg": {}}
        ld.trip_leg_done(f, st, flew={"P01", "P02"})
        nxt = t.flight(2)["plan"]["loads"]
        self.assertEqual([(x["id"], x.get("aboard"), x.get("pin")) for x in nxt],
                         [("P02", True, "+".join(placed["P02"]["positions"]))])
        self.assertIn("P03", t.flight(2)["changes"][-1]["text"])


class FakeApp:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """What WebUI needs of frankencargo.App, without PSX."""

    def __init__(self):
        """Make a standalone App on the simulated aircraft."""
        self.name = "TEST"
        self.version = "test"
        self.trip = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM"))
        self.virtual_link = self.link = links.VirtualLink()
        self.psx_link = None
        self.loader = loader_mod.Loader(self.trip, self.link)

    @staticmethod
    def role():
        """Return the role: standalone."""
        return "standalone"

    @staticmethod
    def role_text():
        """Return the role text."""
        return "test"

    @staticmethod
    def readonly():
        """Return None: the Trip may be changed."""
        return None

    def choose_link(self, simulated):
        """Refuse PSX (there is none)."""
        if not simulated:
            raise trip_mod.TripError("no PSX")

    psx_connected = False

    def new_trip_simulated(self):
        """Return True (the simulated aircraft) unless PSX is connected, as App does."""
        return not self.psx_connected

    slot = None
    slot_dir = None

    def standby(self):
        """Return the standby slot's Trip (a slot in a temporary folder, made on first use)."""
        return self._slot().get()

    def _slot(self):
        if self.slot is None:
            self.slot_dir = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
            self.slot = standby.Slot(os.path.join(self.slot_dir.name, "trip.standby.json"))
        return self.slot

    def standby_discard(self):
        """Empty the standby slot."""
        self._slot().discard()

    def standby_activate(self, force=False):
        """Make the standby Trip the active one, as App does."""
        kept = self.replace_trip(self._slot().trip(), force)
        self._slot().discard()
        return kept

    @staticmethod
    def debug_info():
        """Return the bug report's extras (App has them all)."""
        return {"frankencargo": {"version": "test"}, "psx": None, "log_tail": []}

    def replace_trip(self, data, force=False):
        """Put a new Trip in place of this one (refused while busy unless forced, as App does)."""
        busy = self.trip.busy_text()
        if busy and not force:
            raise trip_mod.TripError(busy)
        self.trip = self.loader.trip = trip_mod.Trip(data)
        return "/kept/old.json" if busy else None


class TestWebUnderARoot(AioHTTPTestCase):
    """Mounted under a path (Flight Centre's Cargo page): the links and redirects keep it."""

    ROOT = "/cargo/trip/7"

    async def get_application(self):
        """Make the web app around a FakeApp, mounted under ROOT."""
        self.fake = FakeApp()  # pylint: disable=attribute-defined-outside-init
        ui = WebUI(self.fake, root=self.ROOT)
        sub = web.Application()
        sub.add_routes(ui.routes())
        app = web.Application()
        app.add_subapp(self.ROOT, sub)
        return app

    async def test_links_and_redirects_carry_the_root(self):
        """The index goes to ROOT/leg/1; the links and the script's paths start with ROOT."""
        r = await self.client.get(self.ROOT + "/", allow_redirects=False)
        self.assertEqual(r.headers["Location"], self.ROOT + "/leg/1")
        page = await (await self.client.get(self.ROOT + "/trip")).text()
        self.assertIn(f'href="{self.ROOT}/leg/1"', page)
        self.assertIn(f'action="{self.ROOT}/trip/new"', page)
        leg = await (await self.client.get(self.ROOT + "/leg/1")).text()
        self.assertIn(f'"base": "{self.ROOT}/leg/1"', leg)
        self.assertIn(f'{self.ROOT}/static/cargo.js', leg)
        r = await self.client.post(self.ROOT + "/trip/standby/discard", allow_redirects=False)
        self.assertEqual(r.headers["Location"], self.ROOT + "/trip")


class TestWeb(AioHTTPTestCase):
    """The page's calls: state, a preset, finishing, the Trip file."""

    async def get_application(self):
        """Make the web app around a FakeApp."""
        self.fake = FakeApp()  # pylint: disable=attribute-defined-outside-init
        ui = WebUI(self.fake)
        app = web.Application(middlewares=[ui.election_middleware])
        app.add_routes(ui.routes())
        return app

    async def test_election_page_everywhere(self):
        """While the election is on, every page is the election page; the page's calls get a 503."""
        html = {"Accept": "text/html"}
        with mock.patch.object(self.fake, "role", return_value="unknown"):
            for path in ("/", "/trip", "/leg/1", "/manual"):
                r = await self.client.get(path, headers=html, allow_redirects=False)
                self.assertEqual(r.status, 200, path)
                self.assertIn("Election in progress", await r.text(), path)
            r = await self.client.get("/leg/1/state")
            self.assertEqual(r.status, 503)
            r = await self.client.get("/role.json")
            self.assertEqual((await r.json())["role"], "unknown")
        r = await self.client.get("/trip", headers=html)
        self.assertNotIn("Election in progress", await r.text())

    async def test_plan_finish_and_trip_file(self):
        """Preset a plan, finish it, save the Trip file, fetch the pages."""
        r = await self.client.get("/leg/1/state")
        s = await r.json()
        self.assertEqual((s["status"], s["sim"]["usable"]), ("draft", True))
        r = await self.client.post("/leg/1/preset", json={"name": "light", "version": s["version"]})
        self.assertEqual(r.status, 200, await r.text())
        s = await r.json()
        self.assertEqual(len(s["plan"]["loads"]), 12)
        r = await self.client.post("/leg/1/plan", json={"version": 1, "plan": s["plan"]})
        self.assertEqual(r.status, 409)                     # (an old version)
        r = await self.client.post("/leg/1/status",
                                   json={"action": "finish", "version": s["version"]})
        self.assertEqual((r.status, (await r.json())["status"]), (200, "finished"))
        r = await self.client.get("/trip.json")
        data = json.loads(await r.text())
        self.assertEqual(data["flights"][0]["status"], "finished")
        for path in ("/leg/1", "/trip", "/technical", "/manual", "/leg/1/lir/1", "/layout.json"):
            r = await self.client.get(path)
            self.assertEqual(r.status, 200, path)
        r = await self.client.get("/leg/2/state")
        self.assertEqual(r.status, 404)

    async def test_printer_setting_new_trip_has_none(self):
        """A new Trip has no printer setting yet (the page gives it the browser's); set, it has."""
        s = await (await self.client.get("/leg/1/state")).json()
        self.assertEqual((s["printer"]["off"], s["printer"]["set"]), ([], False))
        self.assertIsNone(s["next_leg"])                    # (a one-leg Trip)
        r = await self.client.post("/leg/1/printer", json={"off": ["lmc"]})
        self.assertEqual(r.status, 200, await r.text())
        kinds = [list(k) for k in loader_mod.PRINTER_KINDS.items()]
        self.assertEqual(await r.json(), {"kinds": kinds, "off": ["lmc"], "set": True})
        r = await self.client.post("/leg/1/printer", json={"off": []})
        self.assertTrue((await r.json())["set"])

    async def test_trip_page_flight_and_callsign(self):
        """The Trip page shows each leg's flight number and its callsign."""
        f = self.fake.trip.flight(1)
        f["plan"]["flight"], f["callsign"] = "126", "MPH9A"
        r = await self.client.get("/trip")
        page = await r.text()
        self.assertIn("<th>Flight</th><th>Callsign</th>", page)
        self.assertIn("<td>126</td><td>MPH9A</td>", page)
        self.assertIn('data-href="/leg/1"', page)              # (the whole row opens the leg)
        self.assertNotIn(">Open</a>", page)

    async def test_trip_page_aircraft(self):
        """Change the aircraft from the Trip page's form; refuse a bad weight."""
        r = await self.client.post("/trip/aircraft", data={"tail": "n401kz", "dow_kg": "165000"},
                                   allow_redirects=False)
        self.assertEqual(r.status, 302, await r.text())
        a = self.fake.trip.data["aircraft"]
        self.assertEqual((a["tail"], a["dow_kg"]), ("N401KZ", 165000))
        r = await self.client.post("/trip/aircraft", data={"mzfw_kg": "1"}, allow_redirects=False)
        self.assertEqual(r.status, 409)
        r = await self.client.get("/trip")
        self.assertIn('name="dow_kg" type="number" value="165000"', await r.text())

    async def test_new_trip_over_a_loading(self):
        """A new Trip over a loading needs "start anyway"; the page warns, the old one is kept."""
        self.fake.trip.flight(1)["status"] = "loading"
        r = await self.client.get("/trip")
        page = await r.text()
        self.assertIn("leg 1 (ESSA-EHAM) is loading", page)
        self.assertIn('name="force"', page)
        r = await self.client.post("/trip/new", data={"route": "EHAM-KJFK"}, allow_redirects=False)
        self.assertEqual(r.status, 409)
        r = await self.client.post("/trip/new", data={"route": "EHAM-KJFK", "force": "1"},
                                   allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertIn("/kept/old.json", urllib.parse.unquote(r.headers["Location"]))
        self.assertEqual(self.fake.trip.route, ["EHAM", "KJFK"])
        r = await self.client.get(r.headers["Location"])
        self.assertIn("kept as <code>/kept/old.json</code>", await r.text())

    async def test_standby_trip_on_the_trip_page(self):
        """A Trip from Flight Centre waits on the Trip page; made active, it replaces the Trip."""
        data = json.loads(json.dumps(trip_mod.new_trip("KBOS-EGLL", "BAN", "From FC")))
        ok, _ = self.fake._slot().receive({"id": "u1", "trip": data, "by": "MATS"})  # pylint: disable=protected-access
        self.assertTrue(ok)
        page = await (await self.client.get("/trip")).text()
        self.assertIn("Waiting: a Trip from Flight Centre", page)
        self.assertIn("KBOS - EGLL", page)
        r = await self.client.post("/trip/standby/activate", data={}, allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(self.fake.trip.route, ["KBOS", "EGLL"])
        self.assertIsNone(self.fake.standby())
        page = await (await self.client.get("/trip")).text()
        self.assertNotIn("Waiting: a Trip from Flight Centre", page)

    async def test_new_trip_loads_psx_when_connected(self):
        """A new Trip loads PSX when frankencargo is connected to it, else the simulated one."""
        self.fake.psx_connected = True
        r = await self.client.post("/trip/new", data={"route": "EHAM-KJFK"}, allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertFalse(self.fake.trip.data["simulated"])
        self.fake.psx_connected = False
        await self.client.post("/trip/new", data={"route": "EHAM-KJFK"}, allow_redirects=False)
        self.assertTrue(self.fake.trip.data["simulated"])

    async def test_fill_with_general_cargo(self):
        """The Fill button keeps the crew's loads and fills the room left with cargo."""
        f = self.fake.trip.flight(1)
        f["plan"] = self.fake.trip.clean(dict(f["plan"], loads=[pmc(1, kg=5000)]), 1)
        r = await self.client.post("/leg/1/preset",
                                   json={"name": "fill", "version": f.get("version", 1)})
        self.assertEqual(r.status, 200, await r.text())
        s = await r.json()
        self.assertRegex(s["notice"], r"^\d+ general cargo PMC added$")
        ids = [ld["id"] for ld in s["plan"]["loads"]]
        self.assertEqual(ids[0], "P01")
        self.assertGreater(len(ids), 10)
        self.assertTrue(s["result"]["ok"], s["result"]["problems"])

    async def test_aircraft_data(self):
        """Set the aircraft's tail and weights; refuse a bad weight."""
        r = await self.client.post("/leg/1/aircraft_data",
                                   json={"tail": "N401KZ", "dow_kg": 165000})
        self.assertEqual(r.status, 200, await r.text())
        s = await r.json()
        self.assertEqual((s["aircraft"]["tail"], s["aircraft"]["dow_kg"]), ("N401KZ", 165000))
        r = await self.client.post("/leg/1/aircraft_data", json={"dow_kg": 1})
        self.assertEqual(r.status, 409)


class TestSimName(unittest.TestCase):
    """The sim's name from our frankenrouter's YOUAREON."""

    def test_youareon_names_the_sim(self):
        """Check only YOUAREON's simulator_name is taken, once per change."""
        from frankencargo.psxlink import PsxLink  # pylint: disable=import-outside-toplevel,no-name-in-module
        link = PsxLink("127.0.0.1", 1, None, "0")
        names = []
        link.sim_name_handlers.append(names.append)
        hear = link._on_addon  # pylint: disable=protected-access
        hear("addon", 'FRANKENROUTER:1:ROUTERINFO:{"simulator_name": "OTHER"}')
        hear("addon", "FRANKENROUTER:1:YOUAREON:not json")
        for _ in range(2):
            hear("addon", 'FRANKENROUTER:1:YOUAREON:{"simulator_name": "FTECH2", "uuid": "x"}')
        self.assertEqual(names, ["FTECH2"])
        self.assertEqual(link.ident, "FRANKENCARGO:frankencargo 0")


class TestFuelling(unittest.TestCase):
    """The fuelling watch: complete after a minute without a rise, or with the plan's fuel in."""

    def test_complete_once_the_planned_fuel_is_aboard(self):
        """Check fuelling is complete at the plan's fuel at once, without a minute's wait."""
        st, track = {}, loader_mod.track_fuel
        self.assertIsNone(track(st, 20000, 0, 60000))
        self.assertIn("UNDER WAY", track(st, 21000, 10, 60000))
        self.assertIsNone(track(st, 40000, 20, 60000))
        self.assertIn("THE PLANNED FUEL", track(st, 59600, 30, 60000))    # (within 2 %)
        self.assertEqual(st["fuel"]["state"], "done")
        # the last few hundred kg: no "under way" and "complete" again
        self.assertIsNone(track(st, 60000, 40, 60000))
        self.assertEqual(st["fuel"]["state"], "done")
        self.assertTrue(loader_mod.fuel_ready(st, {"fuel_planned": 60000}))

    def test_short_of_the_plan_waits_a_quiet_minute(self):
        """Check fuelling stopped short of the plan is complete after a minute without a rise."""
        st, track = {}, loader_mod.track_fuel
        track(st, 20000, 0, 60000)
        track(st, 30000, 10, 60000)
        self.assertIsNone(track(st, 30000, 60, 60000))
        self.assertIn("FUELLING COMPLETE: 30,000 KG", track(st, 30000, 71, 60000))
        self.assertTrue(loader_mod.fuel_ready(st, {"fuel_planned": 60000}))   # (done is done)

    def test_without_a_planned_fuel(self):
        """Check a plan without fuel keeps the quiet-minute rule."""
        st, track = {}, loader_mod.track_fuel
        track(st, 20000, 0, None)
        self.assertIn("UNDER WAY", track(st, 25000, 10, None))
        self.assertIsNone(track(st, 25000, 30, None))
        self.assertIn("COMPLETE", track(st, 25000, 71, None))


if __name__ == "__main__":
    unittest.main()
