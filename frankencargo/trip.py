"""frankencargo's Trip: one aircraft and one or more flights (legs), saved as one JSON file.

A Trip file holds everything: the trip (airline, description, route), the aircraft (tail number,
empty weight, maximum weights), and per flight its plan, result, loading state, status, log and
changes -- the same plan, result and loading JSON as Flight Centre's Cargo (frankencargo/engine).
Every change bumps `seq`; the file is written atomically (a temporary file, fsync, rename), on
every event and at least every SAVE_EVERY_S while something changed. In a shared cockpit only the
active frankencargo changes the Trip; the passive ones keep the copies they receive, and an
instance that becomes active resumes from the highest `seq` it holds.
"""
import copy
import json
import os
import re
import tempfile
import time
import uuid

from frankencargo.engine import aircraft, model, sequence  # pylint: disable=no-name-in-module

FORMAT = 1
SAVE_EVERY_S = 10.0
MAX_EVENTS = 5000                   # a flight's log kept in the Trip (the newest)
MAX_CHANGES = 500
STATUSES = ("draft", "finished", "loading", "done", "aborted")
AIRCRAFT_FIELDS = ("tail", "dow_kg", "mzfw_kg", "mtow_kg")


class TripError(Exception):
    """A Trip that can't be made, changed or read as asked (the text says why)."""


def _now_iso():
    """Return the time now (UTC) as an ISO 8601 string."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def default_aircraft():
    """Return the standard 747-400F (frankencargo/data/b744f.json) with a made-up tail number."""
    ac = aircraft.load()
    return {"tail": "N744SIM", "dow_kg": ac.dow_kg, "mzfw_kg": ac.mzfw, "mtow_kg": ac.mtow}


def clean_aircraft(d, old=None):
    """Return the Trip's aircraft from a form or file.

    Tail number and weights within what the engine accepts.
    """
    out = dict(old or default_aircraft())
    if not isinstance(d, dict):
        raise TripError("aircraft: not an object")
    if "tail" in d:
        tail = "".join(ch for ch in str(d.get("tail") or "").upper()
                       if ch.isalnum() or ch == "-")[:10]
        if not tail:
            raise TripError("aircraft: a tail number is needed")
        out["tail"] = tail
    for key, rng, label in (("dow_kg", aircraft.DOW_RANGE, "empty weight"),
                            ("mzfw_kg", aircraft.MZFW_RANGE, "maximum zero fuel weight"),
                            ("mtow_kg", aircraft.MTOW_RANGE, "maximum take-off weight")):
        if key in d:
            try:
                out[key] = round(
                    model._num(d[key], rng[0], rng[1], label))  # pylint: disable=protected-access
            except model.LoadError as e:
                raise TripError(str(e)) from e
    return out


def clean_route(route):
    """Return a trip's airports: two or more ICAO codes.

    A loop may visit one twice, not twice in a row.
    """
    if isinstance(route, str):
        route = route.replace(" ", "-").split("-")
    if not isinstance(route, list):
        raise TripError("route: a list of airports")
    out = [str(x).strip().upper() for x in route if str(x).strip()]
    if len(out) < 2 or len(out) > model.MAX_FLIGHT_STOPS:
        raise TripError(f"route: two to {model.MAX_FLIGHT_STOPS:d} airports")
    for x in out:
        if not (3 <= len(x) <= 4 and x.isalnum()):
            raise TripError(f"route: {x!r} isn't an airport code")
    if any(a == b for a, b in zip(out, out[1:])):
        raise TripError("route: the same airport twice in a row")
    return out


def flight_stops(route, leg):
    """Return a leg's stops as the engine counts them: [DEP, ARR, the trip's later airports].

    A single flight's last stop is REMAIN (cargo that stays on the aircraft).
    """
    later = route[leg + 1:]
    return [route[leg - 1], route[leg]] + (later if later else [model.REMAIN])


def new_flight(route, leg, fuel_kg=0):
    """Return an empty draft plan for one leg of the route."""
    stops = flight_stops(route, leg)
    plan = {"loads": [], "fuel_remaining": fuel_kg, "fuel_planned": 0, "tiedown": False,
            "flight": "", "route": f"{stops[0]}-{stops[1]}", "stops": stops, "leg_no": leg}
    return {"leg": leg, "status": "draft", "plan": plan, "result": None, "loading": None,
            "completed_at": None, "events": [], "next_event": 1, "changes": [], "version": 1,
            "airline": "", "callsign": ""}


def clean_airline(airline):
    """Return the Trip's airline: an ICAO airline code (3 letters), or "" for none.

    Any airline (Mats 2026-11-29), not only model.AIRLINES' (those are suggested on the page).
    """
    code = str(airline or "").strip().upper()
    if code and not re.fullmatch(r"[A-Z]{3}", code):
        raise TripError("airline: a 3-letter ICAO airline code, e.g. GTI")
    return code


def airline_name(data):
    """Return the Trip's airline's name: its own, model.AIRLINES', else "" (only the code)."""
    t = data["trip"]
    return t.get("airline_name") or model.AIRLINES.get(t.get("airline") or "", "")


def airlines_for(data):
    """Return {code: name} for the page: model.AIRLINES plus the Trip's own airline."""
    out = dict(model.AIRLINES)
    code = data["trip"].get("airline")
    if code:
        out[code] = airline_name(data) or code
    return out


def callsign_of(data, f):
    """Return a leg's callsign: its own, else the Trip's airline code plus the flight number."""
    if f.get("callsign"):
        return f["callsign"]
    flight = f["plan"].get("flight") or ""
    return (data["trip"].get("airline") or "") + flight if flight else ""


def new_trip(route, airline="", description="", ac=None, airline_name_=""):
    """Return a new Trip over the route (two or more airports), a draft flight per leg.

    The airline (an ICAO airline code; airline_name_ its name, optional) is the Trip's, for
    every leg.
    """
    route = clean_route(route)
    airline = clean_airline(airline)
    name = str(airline_name_ or "").strip()[:40] if airline else ""
    data = {"format": FORMAT, "seq": 0, "saved_at": None,
            "trip": {"id": str(uuid.uuid4()), "airline": airline, "airline_name": name,
                     "description": str(description or "")[:120], "route": route,
                     "created": _now_iso(), "completed_at": None},
            "aircraft": clean_aircraft(ac or {}, default_aircraft()),
            "flights": [new_flight(route, leg) for leg in range(1, len(route))],
            "simulated": True,              # loading the simulated aircraft (not PSX)
            "virtual": None}                # the simulated aircraft's state ({"v", "log"})
    return data


def from_file_data(data):
    """Check a Trip read from a file (one saved by frankencargo).

    Any loading under way is taken back to its finished plan (a Trip from a file isn't loading
    anything here).
    """
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise TripError(f"not a frankencargo Trip file (format {FORMAT})")
    try:
        route = clean_route(data["trip"]["route"])
        data["aircraft"] = clean_aircraft(data.get("aircraft") or {}, default_aircraft())
        flights = data["flights"]
    except (KeyError, TypeError) as e:
        raise TripError(f"not a frankencargo Trip file: {e} missing") from e
    if not isinstance(flights, list) or len(flights) != len(route) - 1:
        raise TripError("the Trip's flights don't match its route")
    for f in flights:
        if (not isinstance(f, dict) or f.get("status") not in STATUSES or
                not isinstance(f.get("plan"), dict)):
            raise TripError("a flight in the Trip isn't valid")
        if f["status"] in ("loading", "aborted"):
            # (an aborted leg -- frankencargo before 0.1.0's fix -- is finished again too)
            f["status"], f["loading"] = "finished", None
        f.setdefault("events", [])
        f.setdefault("next_event", 1 + max([e.get("id", 0) for e in f["events"]] or [0]))
        f.setdefault("changes", [])
        f.setdefault("completed_at", None)
    data["trip"]["route"] = route
    data.setdefault("simulated", True)
    data.setdefault("virtual", None)
    data.setdefault("seq", 0)
    return data


class Trip:  # pylint: disable=too-many-public-methods
    """The Trip in memory, its file, and the changes to it.

    `data` is the whole Trip (see new_trip).
    """

    def __init__(self, data, path=None):
        """Hold the Trip data, saved to path (None: not saved)."""
        self.data = data
        self.path = path
        self.dirty = False
        self.saved_at = 0.0

    # -- file ----------------------------------------------------------------------------------

    @classmethod
    def load(cls, path):
        """Read the Trip in a file (a working copy or one saved by a user), as it was saved."""
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            raise TripError(f"{path}: not a frankencargo Trip file")
        return cls(data, path)

    def save(self, force=False):
        """Write the Trip to its file atomically, if it changed (force: whatever).

        Return True if written.
        """
        if self.path is None or not (self.dirty or force):
            return False
        self.data["saved_at"] = _now_iso()
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".trip-", suffix=".json", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.dirty, self.saved_at = False, time.time()
        return True

    def save_due(self):
        """Save if it changed and SAVE_EVERY_S has passed since the last save."""
        if self.dirty and time.time() - self.saved_at >= SAVE_EVERY_S:
            self.save()

    def export(self):
        """Return the Trip as a user saves it to a file.

        The whole thing; loading it back takes any loading under way back to its finished plan.
        """
        return copy.deepcopy(self.data)

    def changed(self, now=False):
        """Note a change: seq goes up, saved at once (now) or within SAVE_EVERY_S."""
        self.data["seq"] = self.data.get("seq", 0) + 1
        self.dirty = True
        if now:
            self.save()

    @property
    def seq(self):
        """Return the Trip's change counter."""
        return self.data.get("seq", 0)

    # -- flights -------------------------------------------------------------------------------

    @property
    def flights(self):
        """Return the Trip's flights, one per leg."""
        return self.data["flights"]

    @property
    def route(self):
        """Return the Trip's airports."""
        return self.data["trip"]["route"]

    def flight(self, leg):
        """Return the flight of a leg (1 = the first), or a TripError."""
        try:
            leg = int(leg)
        except (TypeError, ValueError) as e:
            raise TripError("no such leg") from e
        if not 1 <= leg <= len(self.flights):
            raise TripError("no such leg")
        return self.flights[leg - 1]

    def current_leg(self):
        """Return the leg the aircraft is on.

        The first that isn't completed or aborted (the last if all are).
        """
        for f in self.flights:
            if not f.get("completed_at") and f["status"] != "aborted":
                return f["leg"]
        return len(self.flights)

    def busy(self):
        """Tell if a flight is loading, or has cargo aboard (done but not completed).

        Then the aircraft's data can't change.
        """
        return any(f["status"] == "loading" or (f["status"] == "done" and not f.get("completed_at"))
                   for f in self.flights)

    def busy_text(self):
        """Say what a new Trip would throw away (a loading under way, cargo aboard), or None."""
        for f in self.flights:
            route = "-".join(flight_stops(self.route, f["leg"])[:2])
            if f["status"] == "loading":
                return f"leg {f['leg']} ({route}) is loading"
            if f["status"] == "done" and not f.get("completed_at"):
                return f"leg {f['leg']} ({route}) has its cargo aboard"
        return None

    def file_name(self, when=None):
        """Return a descriptive file name for this Trip: route, how far it got, the time (UTC)."""
        when = time.strftime("%Y%m%dT%H%MZ", time.gmtime(when))
        state = "completed" if self.data["trip"].get("completed_at") else None
        for f in self.flights:
            if state:
                break
            if f["status"] == "loading":
                state = f"leg{f['leg']}-loading"
            elif f["status"] == "done" and not f.get("completed_at"):
                state = f"leg{f['leg']}-cargo-aboard"
        if state is None:
            done = [f["leg"] for f in self.flights if f.get("completed_at")]
            state = f"leg{max(done)}-completed" if done else "planning"
        return f"frankencargo-{'-'.join(self.route)}-{state}-{when}.json"

    def set_aircraft(self, d):
        """Set the aircraft's tail number and weights (not while loading or with cargo aboard).

        Every draft and finished plan is checked again. When a weight changes, every finished
        (planned, not yet loaded) leg is back to draft: the crew checks the cargo can still be
        carried, and finishes the plan again. Return those legs.
        """
        if self.busy():
            raise TripError(
                "The aircraft's data can't change while loading or with cargo aboard.")
        old = self.data["aircraft"]
        new = clean_aircraft(d, old)
        weights = [k for k in ("dow_kg", "mzfw_kg", "mtow_kg") if new[k] != old[k]]
        self.data["aircraft"] = new
        back = []
        for f in self.flights:
            if f["status"] in ("draft", "finished"):
                f["plan"] = self.clean(f["plan"], f["leg"])
                f["result"] = self.check(f["plan"])
                if f["status"] == "finished" and (weights or not f["result"]["ok"]):
                    f["status"] = "draft"
                    f["version"] = f.get("version", 1) + 1
                    back.append(f["leg"])
                    self.log(f["leg"], "aircraft", "AIRCRAFT WEIGHTS CHANGED: PLAN BACK TO "
                             "DRAFT, CHECK IT AND FINISH IT AGAIN")
        self.changed(now=True)
        return back

    def with_aircraft(self, plan, leg):
        """Return a plan with the Trip's aircraft weights and the leg's stops.

        That is what the engine reads.
        """
        a = self.data["aircraft"]
        plan = {k: v for k, v in plan.items()
                if k not in ("dow_kg", "mzfw_kg", "mtow_kg", "airframe")}
        plan.update(dow_kg=a["dow_kg"], mzfw_kg=a["mzfw_kg"], mtow_kg=a["mtow_kg"])
        stops = flight_stops(self.route, leg)
        plan.update(stops=stops, route=f"{stops[0]}-{stops[1]}", leg_no=leg)
        return plan

    def clean(self, plan, leg):
        """Return a plan checked by the engine (model.clean_plan).

        With the Trip's aircraft and the leg's stops.
        """
        try:
            return model.clean_plan(aircraft.load(), self.with_aircraft(dict(plan), leg))
        except model.LoadError as e:
            raise TripError(str(e)) from e

    @staticmethod
    def check(plan):
        """Return the plan's result: placements, order, limits.

        Uses sequence.check_plan; may take a few seconds.
        """
        return sequence.check_plan(aircraft.for_plan(plan), plan)

    def bump(self, f):
        """Note that a flight's plan, result or status changed.

        Its version goes up (the page reloads it in full).
        """
        f["version"] = f.get("version", 0) + 1
        self.changed()

    def log(self, leg, kind, text, t=None):
        """Add a line to a flight's loading log.

        Kind: info, decision, lmc, hiccup, inspect, aircraft, ...
        """
        f = self.flight(leg)
        f["events"].append({"id": f["next_event"], "t": t if t is not None else time.time(),
                            "kind": kind, "text": text})
        f["next_event"] += 1
        del f["events"][:-MAX_EVENTS]
        self.changed()

    def events(self, leg, after=0):
        """Return a flight's log lines after the event id `after`."""
        return [e for e in self.flight(leg)["events"] if e["id"] > after]

    def note_changes(self, leg, by, texts):
        """Note who changed what in a flight's plan (the page's change list)."""
        f = self.flight(leg)
        for text in texts or []:
            f["changes"].append({"at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                                 "user": by or "", "text": text})
        del f["changes"][:-MAX_CHANGES]
        self.changed()
