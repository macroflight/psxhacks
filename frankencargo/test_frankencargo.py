"""frankencargo's own tests (the engine has its own, in engine/tests).

The Trip file, through cargo between legs, a whole loading and unloading on the simulated
aircraft, and the web API.
"""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase
from aiohttp import web

from frankencargo import links, loader as loader_mod, trip as trip_mod  # pylint: disable=no-name-in-module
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

    def test_file_with_a_loading_is_taken_back(self):
        """Take a loading in a Trip file back to its finished plan; refuse other formats."""
        data = trip_mod.new_trip("ESSA-EHAM")
        data["flights"][0].update(status="loading", loading={"phase": "loading"})
        data = trip_mod.from_file_data(json.loads(json.dumps(data)))
        self.assertEqual((data["flights"][0]["status"], data["flights"][0]["loading"]),
                         ("finished", None))
        with self.assertRaises(trip_mod.TripError):
            trip_mod.from_file_data({"format": 99})


class TestRestart(unittest.TestCase):
    """A restart mid-loading carries on with the loading (the working copy isn't reset)."""

    def test_working_copy_keeps_its_loading(self):
        """A Trip saved mid-loading opens still loading, and the loader resumes it."""
        import importlib.util  # pylint: disable=import-outside-toplevel
        script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frankencargo.py")
        spec = importlib.util.spec_from_file_location("frankencargo_main", script)
        fc_main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fc_main)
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
        self.assertTrue(any("LOADSHEET" in p["text"] for p in link.v["printouts"]))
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


class FakeApp:  # pylint: disable=too-few-public-methods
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

    def replace_trip(self, data):
        """Put a new Trip in place of this one."""
        self.trip = self.loader.trip = trip_mod.Trip(data)


class TestWeb(AioHTTPTestCase):
    """The page's calls: state, a preset, finishing, the Trip file."""

    async def get_application(self):
        """Make the web app around a FakeApp."""
        self.fake = FakeApp()  # pylint: disable=attribute-defined-outside-init
        app = web.Application()
        app.add_routes(WebUI(self.fake).routes())
        return app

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

    async def test_aircraft_data(self):
        """Set the aircraft's tail and weights; refuse a bad weight."""
        r = await self.client.post("/leg/1/aircraft_data",
                                   json={"tail": "N401KZ", "dow_kg": 165000})
        self.assertEqual(r.status, 200, await r.text())
        s = await r.json()
        self.assertEqual((s["aircraft"]["tail"], s["aircraft"]["dow_kg"]), ("N401KZ", 165000))
        r = await self.client.post("/leg/1/aircraft_data", json={"dow_kg": 1})
        self.assertEqual(r.status, 409)


if __name__ == "__main__":
    unittest.main()
