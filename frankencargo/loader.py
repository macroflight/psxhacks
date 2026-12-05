# pylint: disable=too-many-lines
"""frankencargo's loader: runs the Trip's loading and unloading on its aircraft.

(Flight Centre's CargoLoader for one aircraft and one Trip.)

Once a second (tick): the simulated aircraft moves on, a loaded flight is watched for its
arrival (airborne, landed, parked: unloading starts by itself), and a loading or unloading
under way advances (engine/loading.py) -- its events go to the flight's log and, for the crew,
to the aircraft's printer; PSX's ZFW, CG and doors follow (`cargo_state` to the link). One
loading at a time: the Trip's aircraft is one aircraft.

Everything here is synchronous behind one lock (the engine may search for a few seconds): the
web server and the tick loop call it from worker threads. Lessons kept from Flight Centre: a
resumed loading carries on from where it was saved (no catching up); plan and result are saved
together; a loading pauses (never aborts) while the aircraft can't be used; PSX's ZFW is
re-sent when it drifts, its CG only on a real change (comparing CGs fought PSX while
refuelling).
"""
import logging
import random
import threading
import time

from frankencargo.engine import (  # pylint: disable=no-name-in-module
    aircraft, balance, climate, loading, model, sequence)
from frankencargo import links

log = logging.getLogger(__name__)

RESYNC_S = 5.0
CG_EVERY_S = 60                     # a change of PSX's CG alone is sent at most this often
AIRBORNE_S = 30                     # off the ground this long without a break: a flight
STILL_S = 60
ARRIVAL_WAITING = ("origin", "airborne", "landed")
FUEL_RISE_KG = 50                   # fuel up by this much since last noted: it's being fuelled
FUEL_QUIET_S = 60                   # ... and no rise for this long: fuelling done
PSX_DOOR = {"nose": "nose", "side": "side", "FWD": "lower_fwd", "AFT": "lower_aft",
            "BULK": "bulk", "entry_1l": "entry_1l"}
ME = "FRANKENCARGO"

# What frankencargo prints on the aircraft's printer, by kind (each can be switched off for
# the Trip)
PRINTER_KINDS = {
    "progress": "Loading and unloading started, complete, paused or aborted",
    "decision": "Decisions for the crew",
    "lmc": "Last-minute changes (LMC)",
    "inspection": "The crew's cargo inspection and fixes",
    "holds": "Customs holds and damage found when unloading",
    "loadsheet": "The final loadsheet",
    "tip": "Tail tip (game over) and righting the aircraft",
}

DONE_OK = ("offload", "inspect", "fix", "speed", "teams", "unload_start", "unload_abort",
           "strut", "wait", "replace_loader", "tip", "auto", "crew", "trouble", "hold",
           "resume", "then_load")
ACTIONS = DONE_OK + ("last", "leave", "takeoff", "accept", "decline", "fuel", "continue",
                     "fuel_back", "abort")


# (Mats 2026-11-29) a question unanswered this long (real time) gets the safe choice, never an abort
DECISION_TIMEOUT_S = 300
CHOICE_WORDS = {"last": "LOAD IT LAST", "wait": "WAIT FOR IT", "leave": "LEAVE IT BEHIND",
                "takeoff": "TAKE IT OFF", "accept": "ACCEPT THEM", "decline": "DECLINE THEM",
                "continue": "CONTINUE WITH THE NEW FUEL", "fuel_back": "THE OLD PLANNED FUEL BACK"}
# the safe choice per question: what changes least and risks nothing (an extra pallet declined,
# a ULD too heavy for its place left behind or taken off, a late one loaded last or waited for)
SAFE_ORDER = {"delayed": ("last", "wait", "leave"), "stuck": ("leave", "wait"),
              "heavy": ("takeoff",), "overweight": ("leave",), "extra": ("decline",),
              "fuel": ("continue", "fuel_back"), "no_show": ("wait", "leave")}


def _ask_view(top, st):
    """Return what the crew is asked, for the page's popup: {kind, safe, left_s}, or None."""
    ask = st.get("ask") if st.get("decision") else top.get("ask")
    if not ask:
        return None
    return {"kind": ask.get("kind"), "safe": ask.get("safe"),
            "left_s": None if ask.get("safe") is None else
            max(0, round(DECISION_TIMEOUT_S - (time.time() - ask["since"])))}


def safe_choice(dec):
    """Return the safe answer to the ground crew's question dec (never "abort"), or None."""
    opts = [o for o in dec.get("options", []) if o not in ("abort", "offload")]
    for o in SAFE_ORDER.get(dec.get("kind"), ()):
        if o in opts:
            return o
    return opts[0] if opts else None


class LoaderError(Exception):
    """An action that can't be done now (the text says why; the page shows it)."""


def print_kind(kind, text):
    """Return the printer kind of a loading event."""
    if kind == "crew":
        if text == loading.TIP_TEXT or text.startswith("AIRCRAFT RIGHTED"):
            return "tip"
        return "progress"
    return {"decision": "decision", "lmc": "lmc", "inspect": "inspection",
            "hiccup": "holds"}.get(kind, "progress")


def near_plan(kg, planned):
    """Tell whether kg of fuel aboard is the planned fuel or more, give or take max(500 kg, 2 %)."""
    if not planned or kg is None:
        return False
    return kg >= planned - max(500, 0.02 * planned)


def track_fuel(st, kg, now, planned=None):
    """Follow the fuelling as seen from the fuel on board.

    Unknown at first; rising -> fuelling; no longer rising for FUEL_QUIET_S, or the planned fuel
    (near_plan) aboard -> done (Mats 2026-12-05: no minute's wait once the plan's fuel is in);
    rising again -> fuelling again, but not once the planned fuel is aboard (the last few hundred
    kg would only say "under way" and "complete" again). Returns an event text when that
    changes, else None.
    """
    f = st.setdefault("fuel", {"state": "unknown", "ref": None, "kg": None, "rise_at": None})
    if kg is None:
        return None
    f["kg"] = round(kg)
    if f["ref"] is None:
        f["ref"] = kg
        return None
    if kg > f["ref"] + FUEL_RISE_KG:
        f["ref"], f["rise_at"] = kg, now
        if f["state"] != "fuelling" and not (f["state"] == "done" and near_plan(kg, planned)):
            f["state"] = "fuelling"
            if not near_plan(kg, planned):
                return f"FUELLING UNDER WAY ({round(kg):,} KG ON BOARD)"
    elif kg < f["ref"] - FUEL_RISE_KG:
        f["ref"] = kg
    if f["state"] == "fuelling" and near_plan(kg, planned):
        f["state"] = "done"
        return f"FUELLING COMPLETE: {round(kg):,} KG ON BOARD (THE PLANNED FUEL)"
    if f["state"] == "fuelling" and now - (f["rise_at"] or now) > FUEL_QUIET_S:
        f["state"] = "done"
        return f"FUELLING COMPLETE: {round(kg):,} KG ON BOARD"
    return None


def fuel_ready(st, plan):
    """Tell whether the loadsheet may be issued as far as the fuel goes.

    Not while fuelling; with the fuelling never seen, once the planned fuel is aboard (or when
    the fuel isn't known at all).
    """
    f = st.get("fuel") or {}
    if f.get("state") == "fuelling":
        return False
    if f.get("state") == "done" or f.get("kg") is None:
        return True
    return near_plan(f["kg"], plan.get("fuel_planned", 0)) or not plan.get("fuel_planned")


def sheet_ok(st, plan):
    """May the final loadsheet go out: the inspection and its fixes done, and the fuelling."""
    return loading.sheet_ready(st) and fuel_ready(st, plan)


def loadsheet_issued(f, st):
    """Tell whether the final loadsheet is issued.

    It is once loading is done (doors closed), no inspection finding is open and the fuelling
    is complete.
    """
    if f["status"] != "done" or not st or st.get("phase") != "done" or \
            loading.inspection_busy(st) or st.get("sheet_wait"):
        return False
    return not any(x["state"] != "fixed"
                   for x in (st.get("inspection") or {}).get("findings", []))


def job_frac(job, st):
    """How far a door's job (moving a ULD in or out) has got, 0-1; None if not moving/unknown."""
    if job.get("stage") != "move" or job.get("since") is None or job["until"] <= job["since"]:
        return None
    return round(min(1.0, max(0.0, (st["t"] - job["since"]) / (job["until"] - job["since"]))), 3)


def _wall(sim_s, st):
    return None if sim_s is None else round(sim_s / max(1, st["speed"]))


def _leg(plan, st):
    """(Multi-stop) the intermediate stop the aircraft is at, or None at the last stop/no stops."""
    stops = model.plan_stops(plan)
    leg = (st.get("arrival") or {}).get("leg", 1)
    return leg if len(stops) > 2 and leg < len(stops) - 1 else None


def _utc():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


class Loader:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """The Trip's loading and unloading on its aircraft (link).

    Call resume() once, then tick() every second.
    """

    def __init__(self, trip, link):
        """Set up the loader for a Trip and its aircraft link."""
        self.trip = trip
        self.link = link
        self.lock = threading.RLock()
        # the loading/unloading under way: {"leg", "st", "rng", "parent", ...}
        self.live = None
        self.watch = None               # a loaded flight watched for its arrival: {"leg", "st"}
        self.psx = {}                   # what was last sent to the aircraft (key, times)

    # -- helpers -------------------------------------------------------------------------------

    def flight(self, leg):
        """Return the Trip's flight for a leg."""
        return self.trip.flight(leg)

    def usable(self):
        """Return why the aircraft can't be loaded now, or None."""
        s = self.link.state
        if not s.connected:
            return "THE AIRCRAFT ISN'T CONNECTED"
        if s.is_freighter is False:
            return "PSX ISN'T SET TO THE FREIGHTER"
        return None

    def fuel_kg(self):
        """Return the fuel on board in kg, or None if it isn't known."""
        s = self.link.state
        if getattr(self.link, "simulated", False):
            return self.link.fuel_total()
        return sum(s.fuel_kg.values()) if s.fuel_kg else None

    def _print(self, lines, heading="LOADMASTER", kind="progress"):
        """Print lines (text, or (kind, text)) on the aircraft's printer: the kinds it prints."""
        off = set(self.trip.data.get("printer_off") or ())
        lines = [x[1] if isinstance(x, tuple) else x for x in lines
                 if (x[0] if isinstance(x, tuple) else kind) not in off]
        if lines:
            self.link.send({"type": "psx_print", "text": links.frame(lines, heading)})

    def _keep_virtual(self, st):
        if getattr(self.link, "simulated", False):
            self.trip.data["virtual"] = self.link.saved()
        return st

    def _live(self, leg, st, rng, parent=None):
        live = {"leg": leg, "st": st, "rng": rng, "parent": parent, "view": None}
        live["view"] = self._view(live)
        return live

    # -- resume --------------------------------------------------------------------------------

    def resume(self):
        """Pick up after a start (or on becoming active).

        A loading or unloading under way carries on where it was saved, a loaded flight is
        watched for its arrival again. One loading per aircraft: any other left 'loading' is
        ended.
        """
        with self.lock:
            self.live = self.watch = None
            loadings = [f for f in self.trip.flights
                        if f["status"] == "loading" and f.get("loading")]
            for f in loadings[:-1]:
                f["status"], f["loading"] = "finished", None
                self.trip.log(f["leg"], "info",
                              f"LOADING ENDED: LEG {loadings[-1]['leg']} "
                              "IS THIS AIRCRAFT'S LOADING")
            if loadings:
                f = loadings[-1]
                st = f["loading"]
                st["wall"] = time.time()
                fixed = loading.restore_missing(aircraft.for_plan(f["plan"]), f["plan"],
                                                f["result"], st)
                if fixed:
                    self.trip.log(f["leg"], "info",
                                  "RESTORED TO THE PLAN AFTER A RESTART: " + ", ".join(fixed))
                self.live = self._live(f["leg"], st, random.Random())
                self.trip.changed()
                return
            for f in self.trip.flights:
                st = f.get("loading") or {}
                if f["status"] != "done" or f.get("completed_at"):
                    continue
                stage = (st.get("arrival") or {}).get("stage")
                if stage in ARRIVAL_WAITING:
                    self.watch = {"leg": f["leg"], "st": st}
                elif stage == "unloading" and st.get("unload_st"):
                    st["unload_st"]["wall"] = time.time()
                    self.live = self._live(f["leg"], st["unload_st"], random.Random(), parent=st)
                return

    # -- starting ------------------------------------------------------------------------------

    def _one_at_a_time(self, leg):
        if self.live is not None and self.live["leg"] != leg:
            raise LoaderError(f"Leg {self.live['leg']} is loading or unloading: one at a time.")
        for f in self.trip.flights:
            if f["leg"] != leg and f["status"] == "done" and not f.get("completed_at"):
                raise LoaderError(f"Leg {f['leg']}'s cargo is still aboard: unload it first.")

    def start(self, leg, by, speed=1, teams=None,  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
              auto=False, crew=None, trouble=None, open_doors=()):
        """Start loading a finished plan (open_doors: still open from the unloading just before)."""
        with self.lock:
            f = self.flight(leg)
            if f["status"] != "finished":
                raise LoaderError("Finish the plan first.")
            why = self.usable()
            if why:
                raise LoaderError(why.capitalize() + ".")
            self._one_at_a_time(leg)
            self.watch = None
            ac = aircraft.for_plan(f["plan"])
            rng = random.Random()
            if getattr(self.link, "simulated", False) and self.link.v["refuel_to"] is None:
                # (last flight's fuel on board)
                self.link.v["fuel_kg"] = float(f["plan"]["fuel_remaining"])
                self.link.apply()
            st = loading.start(ac, f["plan"], f["result"], time.time(), rng, speed, open_doors)
            st["teams"] = teams if teams in loading.TEAMS else loading.DEFAULT_TEAMS
            st["auto"] = bool(auto)
            st["crew"] = crew if crew in loading.CREWS else "normal"
            st["trouble"] = trouble if trouble in loading.TROUBLE else "normal"
            f["status"], f["loading"] = "loading", st
            self.live = self._live(leg, st, rng)
            self.psx = {}
            doors = ", ".join(loading.DOOR_NAMES[d] for d in st["doors"]
                              if st["doors"][d]["state"] != "open")
            already = ", ".join(loading.DOOR_NAMES[d] for d in st["doors"]
                                if st["doors"][d]["state"] == "open")
            doors = "; ".join(x for x in (doors and "OPENING: " + doors,
                                          already and "ALREADY OPEN: " + already) if x)
            self.trip.log(leg, "info", f"GROUND CREW CLEARED TO LOAD BY {by.upper()}. {doors}")
            self.trip.note_changes(leg, by, ["loading started"])
            self._print(["LOADING STARTED", f"CLEARED TO LOAD BY {by.upper()}",
                         f"FLT {f['plan'].get('flight') or ''} {f['plan'].get('route') or ''}",
                         f"{len(f['result']['order'])} ULD, "
                         f"{f['result']['final']['payload_kg']:,} KG PLANNED",
                         doors] +
                        climate.requirements(f["plan"], f["result"])["lines"])
            self._keep_virtual(st)
            self.trip.changed(now=True)

    def mark_loaded(self, leg, by, speed=1, teams=None):
        """Take a finished plan as already aboard.

        Loaded before frankencargo took over, or only the approach and landing flown here: no
        loading -- it's watched for its arrival and unloaded there. PSX's weights are left as
        they are.
        """
        with self.lock:
            f = self.flight(leg)
            if f["status"] != "finished":
                raise LoaderError("Finish the plan first.")
            self._one_at_a_time(leg)
            ac = aircraft.for_plan(f["plan"])
            st = loading.already_loaded(ac, f["plan"], f["result"], time.time(),
                                        random.Random(), speed, teams)
            st["done_wall"] = time.time()
            airborne = self.link.state.on_ground is False
            st["arrival"] = {"stage": "airborne" if airborne else "origin",
                             "airborne_at": time.time() if airborne else None}
            if getattr(self.link, "simulated", False):
                w = loading.weights(ac, f["plan"], f["result"], st)
                if self.link.v["refuel_to"] is None:
                    self.link.v["fuel_kg"] = float(f["plan"]["fuel_planned"])
                self.link.v.update(zfw_kg=float(w["zfw_kg"]), cg_pct_mac=w["zfw_pct"])
                self.link.log.append({"t": time.time(),
                                      "text": "CARGO ABOARD AS PLANNED (LOADED ELSEWHERE)"})
                self.link.apply()
            f["status"], f["loading"] = "done", st
            self.watch = {"leg": leg, "st": st}
            self.trip.log(leg, "info",
                          f"ALREADY LOADED (UNLOADING ONLY), SET BY {by.upper()}: "
                          f"{len(st['aboard'])} ULD ABOARD AS PLANNED -- "
                          "UNLOADING AT THE DESTINATION")
            self.trip.note_changes(leg, by, ["already loaded: unloading only"])
            self._print(["CARGO ABOARD AS PLANNED", "(LOADED BEFORE FRANKENCARGO TOOK OVER)",
                         f"FLT {f['plan'].get('flight') or ''} {f['plan'].get('route') or ''}",
                         f"{len(st['aboard'])} ULD, {f['result']['final']['payload_kg']:,} KG",
                         "UNLOADING AT THE DESTINATION"] +
                        climate.requirements(f["plan"], f["result"])["lines"])
            self._keep_virtual(st)
            self.trip.changed(now=True)

    # -- the crew's actions --------------------------------------------------------------------

    def act(self, leg, action, by,  # pylint: disable=too-many-branches,too-many-statements,too-many-return-statements,too-many-locals
            ids=None, value=None):
        """Do a decision, offload, speed change ... for the leg's loading or unloading.

        Raises LoaderError if it can't.
        """
        with self.lock:
            f = self.flight(leg)
            if action == "unload_start":
                return self.start_unloading(leg, by)
            if action not in ACTIONS:
                raise LoaderError("unknown action")
            live = self.live if self.live is not None and self.live["leg"] == leg else None
            if action == "then_load":
                return self._then_load(leg, live, by, bool(value))
            # (an unloading runs on a "done" leg: its questions must be answerable too)
            unloading = bool(live and live.get("parent"))
            if f["status"] not in (("loading", "done") if action in DONE_OK or unloading
                                   else ("loading",)):
                raise LoaderError("No loading is running.")
            if action == "unload_abort":
                if live is None or not live.get("parent"):
                    raise LoaderError("No unloading is running.")
                action = "abort"
            if live is None and action in ("inspect", "fix", "speed", "teams") and \
                    f["status"] == "done" and f["loading"]:
                f["loading"]["wall"] = time.time()
                self.watch = None
                live = self.live = self._live(leg, f["loading"], random.Random())
            if live is None and action == "offload" and f["status"] == "done" and f["loading"]:
                # a finished loading: the doors open again to take something off
                self._one_at_a_time(leg)
                f["status"] = "loading"
                ls = f["loading"]
                ls["wall"] = time.time()
                ls["sheet"] = {"edition": (ls.get("sheet") or {}).get("edition", 1) + 1}
                ls["done_wall"], ls["sheet_printed"] = None, False
                self.watch = None
                live = self.live = self._live(leg, ls, random.Random())
            if live is None:
                raise LoaderError("No loading is running.")
            st = live["st"]
            ac = aircraft.for_plan(f["plan"])
            if action == "tip":
                if not st.get("tipped") and not st.get("strut"):
                    st["forced_tip"] = True
                    self.trip.log(leg, "info", f"{by.upper()}: SIMULATED AFT-CG EVENT -- "
                                  "AN UNLOCKED PALLET ROLLS AFT")
                return True
            if action == "strut":
                if not st.get("tipped"):
                    return True
                st["tipped"], st["strut"], st["forced_tip"] = False, True, False
                ev = [("info", f"{by.upper()}: THE AIRCRAFT IS BACK ON ITS NOSE GEAR, INSPECTED "
                               "(NO DAMAGE) AND A TAIL SUPPORT STRUT IS FITTED FOR THE REST OF "
                               "THIS LOADING"),
                      ("crew", "AIRCRAFT RIGHTED, TAIL SUPPORT STRUT FITTED")]
                if getattr(self.link, "simulated", False):
                    self.link.v["strut"], self.link.v["forced_tip"] = True, False
                    self.link.apply()
                self.link.send({"type": "tail_tip", "active": False})
                self.trip.note_changes(leg, by, ["aircraft righted, tail strut fitted"])
                self._handle(live, ev)
                return True
            if action == "speed":
                if value in loading.SPEEDS:
                    st["speed"] = value
                ev = [("info", f"SPEED x{int(st['speed'])} (SET BY {by.upper()})")]
            elif action in ("inspect", "fix"):
                ev = (loading.inspect(f["plan"], f["result"], st, live["rng"])
                      if action == "inspect" else
                      loading.fix(st, live["rng"], ids or None))
                if not ev:
                    return True
                what = ("CREW INSPECTION" if action == "inspect" else
                        "ASKED THE GROUND CREW TO FIX IT")
                ev = [("info", f"{by.upper()}: {what}")] + ev
            elif action == "teams":
                if value in loading.TEAMS:
                    st["teams"] = value
                ev = [("info", f"{int(st.get('teams', 2))} TIE-DOWN TEAMS ON THE MAIN DECK "
                               f"(SET BY {by.upper()})")]
            elif action in ("crew", "trouble"):
                table = loading.CREWS if action == "crew" else loading.TROUBLE
                if ids and ids[0] in table:
                    st[action] = ids[0]
                if action == "crew":
                    title = loading.CREWS[st.get("crew", "normal")]["title"].upper()
                    text = f"CARGO HANDLING TEAM: {title}"
                else:
                    level = {"few": "RARE", "normal": "NORMAL",
                             "many": "FREQUENT"}[st.get("trouble", "normal")]
                    text = f"CARGO PROBLEMS: {level}"
                ev = [("info", text + f" (SET BY {by.upper()})")]
            elif action in ("hold", "resume"):
                word = "UNLOADING" if live.get("parent") else "LOADING"
                if st["phase"] in ("done", "aborted") or bool(st.get("hold")) == (action == "hold"):
                    return True
                if action == "hold":
                    st["hold"] = {"by": by}
                    text = (f"{word} PAUSED BY {by.upper()}: THE GROUND CREW FINISHES WHAT'S "
                            "UNDER WAY, THEN WAITS")
                else:
                    st.pop("hold", None)
                    text = f"{word} RESUMED BY {by.upper()}"
                ev = [("info", text), ("crew", text)]
                self.trip.note_changes(leg, by, [text.split(":", maxsplit=1)[0].lower()])
            elif action == "fuel":
                if live.get("parent") or st["phase"] in ("done", "aborted"):
                    raise LoaderError(
                        "The planned fuel can be changed this way only while loading.")
                if st.get("decision") and st["decision"].get("kind") != "fuel":
                    raise LoaderError("Answer the ground crew's question first.")
                ev = loading.change_fuel(ac, f["plan"], f["result"], st, value)
                if not ev:
                    return True
                self.trip.note_changes(leg, by, [f"planned fuel {value} kg (during loading)"])
                ev = [("info", f"{by.upper()}: PLANNED FUEL {value:,} KG")] + ev
                if st.get("auto") and st.get("decision"):
                    ev += loading.auto_decide(ac, f["plan"], f["result"], st, live["rng"])
            elif action == "auto":
                st["auto"] = bool(value)
                how = ("DECIDES FROM NOW ON -- NO QUESTIONS" if st["auto"] else "ASKS AGAIN")
                ev = [("info", f"THE LOADMASTER {how} (SET BY {by.upper()})")]
                if st["auto"] and st.get("decision"):
                    ev += loading.auto_decide(ac, f["plan"], f["result"], st, live["rng"])
            else:
                ev = loading.decide(ac, f["plan"], f["result"], st, action, live["rng"], ids)
                self.trip.note_changes(
                    leg, by, ["loading: " + action + (" " + ", ".join(ids) if ids else "")])
                ev = [("info", f"{by.upper()}: {action.upper()}")] + ev
            self._handle(live, ev)
            return True

    def start_unloading(self, leg, by, automatic=False):  # pylint: disable=too-many-locals
        """Start unloading (on arrival by itself, or by the crew): True, or a LoaderError."""
        with self.lock:
            f = self.flight(leg)
            st = f.get("loading")
            if f["status"] != "done" or not st or \
                    (self.live is not None and self.live["leg"] == leg):
                raise LoaderError("Nothing to unload.")
            if st.get("phase") != "done" or \
                    (st.get("arrival") or {}).get("stage") in ("unloading", "unloaded"):
                raise LoaderError("Nothing to unload.")
            ac, rng = aircraft.for_plan(f["plan"]), random.Random()
            nxt = self.trip.flights[leg] if leg < len(self.trip.flights) else None
            # through cargo the next leg's plan moved (a preset there): it comes off here and
            # goes back on
            also = {ld["id"] for ld in nxt["plan"].get("loads", [])
                    if ld.get("through") and not ld.get("aboard")} \
                if nxt is not None else set()
            ust, why = loading.start_unload(ac, f["plan"], f["result"], st, time.time(), rng,
                                            st.get("speed", 1), self.fuel_kg(), st.get("teams"),
                                            _leg(f["plan"], st), also)
            if ust is None:
                self.trip.log(leg, "decision", "UNLOADING CAN'T START SAFELY: " + why)
                st.setdefault("arrival", {})["error"] = why
                raise LoaderError("Unloading can't start safely: " + why.lower())
            ust["started_wall"] = time.time()
            for k in ("crew", "trouble", "auto"):
                if k in st:
                    ust[k] = st[k]
            st["unload_st"] = ust
            st.setdefault("arrival", {}).update(stage="unloading", error=None)
            self.watch = None
            self.live = self._live(leg, ust, rng, parent=st)
            self.psx = {}
            doors = ", ".join(loading.DOOR_NAMES[d] for d in ust["doors"])
            how = ("AUTOMATIC: PARKED, ENGINES OFF, BEACON OFF" if automatic
                   else f"CLEARED BY {by.upper()}")
            at = f" AT {ust['stop']}" if ust.get("stop") else ""
            rehandling = "; REHANDLING " + " ".join(ust["rehandle"]) if ust["rehandle"] else ""
            self.trip.log(leg, "info",
                          f"UNLOADING{at} STARTED ({how}). OPENING: {doors}{rehandling}")
            if ust.get("support"):          # (no safe order as it stands: a jack or tiedown first)
                self.trip.log(leg, "hiccup", ust["support"]["text"])
            self.trip.note_changes(leg, by, [f"unloading{at.lower()} started"])
            stay = len(ust["aboard"]) - len(ust["order"]) - \
                (len(ust["rehandle"]) if ust["rehandle"] else 0)
            self._print([f"UNLOADING{at} STARTED", how, f"{len(ust['order'])} ULD TO COME OFF"] +
                        ([f"{stay} THROUGH ULD STAY ABOARD"] if ust.get("stop") else []) +
                        (["REHANDLING: " + " ".join(ust["rehandle"])]
                         if ust.get("stop") and ust["rehandle"] else []) +
                        ["OPENING: " + doors])
            self.trip.changed(now=True)
            return True

    def accept_sheet(self, leg, by):
        """Have the captain accept the final loadsheet."""
        with self.lock:
            f = self.flight(leg)
            if self.live is not None and self.live["leg"] == leg:
                st = self.live["parent"] or self.live["st"]
            else:
                st = f.get("loading")
            if not st or not loadsheet_issued(f, st):
                raise LoaderError("The loadsheet hasn't been issued yet.")
            sheet = st.setdefault("sheet", {"edition": 1})
            sheet.update(accepted_by=by, accepted_at=time.time())
            # (the ground crew has left the aircraft)
            st.setdefault("psx_doors", {})["entry_1l"] = "closed"
            if self.link.state.cargo_loading_allowed:
                self.link.send(self._psx_msg(aircraft.for_plan(f["plan"]), f, st))
            self.trip.log(leg, "info",
                          f"LOADSHEET EDITION {sheet['edition']} ACCEPTED BY {by.upper()}")
            # (Mats 2026-11-29) printed now that it's signed
            ac = aircraft.for_plan(f["plan"])
            tail = self.link.state.tail_number or self.trip.data["aircraft"]["tail"]
            lines = loading.loadsheet(ac, f["plan"], f["result"], st, tail or "",
                                      time.strftime("%H%MZ", time.gmtime()),
                                      aircraft.unit_of(f["plan"], self.link.state))
            self._print(list(lines) + [f"ACCEPTED BY {by.upper()} "
                                       f"{time.strftime('%H%MZ', time.gmtime())}"],
                        heading="LOADSHEET", kind="loadsheet")
            self.trip.note_changes(leg, by, [f"loadsheet accepted (edition {sheet['edition']})"])
            self.trip.changed(now=True)

    # -- the tick ------------------------------------------------------------------------------

    def speed_of(self):
        """Return the time acceleration the simulated aircraft follows.

        The loading's or unloading's under way, else the one waiting for its flight, else 1
        (Flight Centre's speed_of).
        """
        for rec in (self.live, self.watch):
            if rec is not None:
                return max(1, int(rec["st"].get("speed") or 1))
        return 1

    def tick(self, now=None):
        """Run once a second: the simulated aircraft, the arrival watch, the loading under way."""
        now = time.time() if now is None else now
        with self.lock:
            if getattr(self.link, "simulated", False):
                for text in self.link.tick(now, self.speed_of()):
                    if self.live is not None:
                        self.trip.log(self.live["leg"], "aircraft", "AIRCRAFT: " + text)
                self.trip.data["virtual"] = self.link.saved()
            try:
                self._watch_tick(now)
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("frankencargo: the arrival watch failed")
            if self.live is not None:
                try:
                    self._tick_live(now)
                except Exception:  # pylint: disable=broad-exception-caught
                    log.exception("frankencargo: the loading's tick failed")
            try:
                self._ask_timeout()
            except LoaderError as e:
                log.warning("frankencargo: the safe answer couldn't be given: %s", e)
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("frankencargo: the 5-minute timeout failed")
            self.trip.save_due()

    def _watch_tick(self, now):  # pylint: disable=too-many-branches
        """Watch a loaded flight.

        Seen airborne, then on the ground, then parked with the brake on, all engines off and
        the beacon off -- and unloading starts by itself.
        """
        watch = self.watch
        if watch is None:
            return
        f = self.flight(watch["leg"])
        st = watch["st"]
        arr = st.setdefault("arrival", {"stage": "origin"})
        s, before, ev = self.link.state, arr.get("stage"), []
        if arr.get("stage") == "origin" and \
                (st.get("sheet_wait") or (st.get("fuel") or {}).get("state") == "fuelling"):
            if self._fuel_tick(f, st, aircraft.for_plan(f["plan"])):
                watch["dirty"] = True
        air, ground = s.on_ground is False, s.on_ground is True
        # airborne only after AIRBORNE_S off the ground without a break: a situation reload or a
        # reconnect makes on_ground flicker
        if arr["stage"] == "origin" and air:
            watch.setdefault("air_since", now)
            if now - watch["air_since"] >= AIRBORNE_S:
                arr.update(stage="airborne", airborne_at=now)
                ev.append("AIRBORNE")
        elif arr["stage"] == "origin":
            watch.pop("air_since", None)
        elif arr["stage"] == "airborne" and ground:
            arr.update(stage="landed", landed_at=now)
            ev.append("LANDED")
        if arr["stage"] == "landed":
            wait = []
            if s.parking_brake is not True:
                wait.append("PARKING BRAKE")
            if s.engines_running != 0:
                wait.append("ENGINES OFF")
            if s.beacon_on is not False:
                wait.append("BEACON OFF")
            if wait != arr.get("waiting"):
                arr["waiting"] = wait
                watch["dirty"] = True
            if not wait and now - arr.get("tried_at", 0) > 30:
                arr["tried_at"] = now
                try:
                    self.start_unloading(watch["leg"], ME, automatic=True)
                except LoaderError:
                    pass
                return
        for text in ev:
            self.trip.log(watch["leg"], "info", text)
        if arr.get("stage") != before or watch.pop("dirty", False):
            self.trip.changed()

    def _tick_live(self, now):  # pylint: disable=too-many-locals
        live = self.live
        f = self.flight(live["leg"])
        st = live["st"]
        ac = aircraft.for_plan(f["plan"])
        why = self.usable()
        s = self.link.state
        psx_doors = None
        if why is None and s.cargo_loading_allowed:
            if s.cargo_power_ok is False:
                why = "NO POWER FOR THE DOORS / CARGO HANDLING SYSTEM" + (
                    f" ({s.cargo_power_text})" if s.cargo_power_text else "")
            if s.cargo_doors is not None:
                psx_doors = {d: s.cargo_doors.get(PSX_DOOR[d]) for d in st["doors"]}
        fuel = self.fuel_kg()
        if not live.get("parent"):
            self._fuel_tick(f, st, ac)
        elif st.get("then_load") and st["phase"] not in ("done", "aborted"):
            st["keep_open"] = self._next_doors(live["leg"])
        else:
            st.pop("keep_open", None)
        tip_ev = []
        forced = ((getattr(self.link, "simulated", False) and self.link.v.get("forced_tip")) or
                  st.get("forced_tip")) \
            and not st.get("strut")
        if not st.get("tipped") and \
                (forced or loading.tipped(ac, f["plan"], f["result"], st, fuel)):
            st["tipped"] = True
            loading.trace(st, "tipped", forced=bool(forced), fuel=fuel,
                          weights=loading.weights(ac, f["plan"], f["result"], st))
            tip_ev = [("tip", loading.TIP_TEXT), ("crew", loading.TIP_TEXT)]
            self.link.send({"type": "tail_tip", "active": True})
        if st.get("tipped"):
            why = "THE AIRCRAFT IS SITTING ON ITS TAIL"
        ev = []
        if why != st.get("paused_why"):
            st["paused_why"] = why
            word = "UNLOADING" if st.get("unload") else "LOADING"
            ev = [("info", word + " PAUSED: " + why if why else word + " RESUMED")]
            if why and not tip_ev and not st.get("tipped"):
                ev.append(("crew", word + " PAUSED: " + why))
        ev = tip_ev + ev
        pre = len(ev)
        ev += loading.tick(ac, f["plan"], f["result"], st, now, live["rng"],
                           paused=why is not None, psx_doors=psx_doors)
        # each event stamped with the real UTC time it falls on at this speed, not the tick's
        stamps = [now] * pre + [now - (st["t"] - t) / max(1, st["speed"])
                                for t in st.get("_ev_times") or []]
        self._handle(live, ev, stamps)
        if why is not None and (st.get("ask") or {}).get("since"):
            st["ask"]["since"] = time.time()        # (paused: the 5 minutes start again after it)

    def _asking(self):
        """Return (leg, the state holding the timer, what is asked) for the crew, or None.

        What is asked: ("decision", key, safe choice), ("inspection", key, "fix") or
        ("loadsheet", key, "accept") -- a ground crew question, inspection findings still open,
        or an issued loadsheet the captain hasn't accepted.
        """
        if self.live is not None:
            leg, st = self.live["leg"], self.live["st"]
            top = self.live["parent"] or st
        elif self.watch is not None:
            leg = self.watch["leg"]
            st = top = self.flight(leg).get("loading")
        else:
            return None
        if not st:
            return None
        f = self.flight(leg)
        dec = st.get("decision")
        if dec:
            return leg, st, ("decision", f"d|{dec.get('kind')}|{dec.get('id')}|{dec.get('text')}",
                             safe_choice(dec))
        ins = top.get("inspection") or {}
        open_ = sorted(x.get("id", "") for x in ins.get("findings", []) if x.get("state") == "open")
        if open_ and not top.get("unload"):
            return leg, top, ("inspection", "i|" + ",".join(open_), "fix")
        sheet = top.get("sheet") or {}
        if not top.get("unload") and loadsheet_issued(f, top) and not sheet.get("accepted_by"):
            # (Mats 2026-11-29) no timeout: the popup stays until the captain acts on it
            return leg, top, ("loadsheet", f"s|{sheet.get('edition', 1)}", None)
        return None

    def _ask_timeout(self):
        """(Mats 2026-11-29) Give what the crew is asked its safe answer after DECISION_TIMEOUT_S.

        Real time, at any speed (restarted after a pause): a question gets its safe choice --
        never an abort --, open inspection findings are sent to be fixed, an issued loadsheet is
        accepted for the captain.
        """
        asking = self._asking()
        holders = []
        if self.live is not None:
            holders += [self.live["st"], self.live["parent"] or {}]
        if self.watch is not None:
            holders.append(self.flight(self.watch["leg"]).get("loading") or {})
        for h in holders:              # (what's no longer asked: its popup and countdown go)
            if h.get("ask") and (asking is None or h is not asking[1]):
                h.pop("ask", None)
        if asking is None:
            return
        leg, holder, (kind, key, safe) = asking
        ask = holder.get("ask") or {}
        if ask.get("key") != key:
            holder["ask"] = {"key": key, "since": time.time(), "kind": kind, "safe": safe}
            return
        if time.time() - ask["since"] < DECISION_TIMEOUT_S or safe is None:
            return
        holder.pop("ask", None)
        mins = DECISION_TIMEOUT_S // 60
        by = "LOADMASTER (NO ANSWER)"
        if kind == "decision":
            dec = holder.get("decision") or {}
            what = CHOICE_WORDS.get(safe, safe.upper())
            what += f" ({dec['id']})" if dec.get("id") else ""
            self.trip.log(leg, "info", f"NO ANSWER FOR {mins} MINUTES: THE LOADMASTER CHOSE {what}")
            self.act(leg, safe, by)
        elif kind == "inspection":
            self.trip.log(leg, "info", f"NO ANSWER FOR {mins} MINUTES: THE GROUND CREW IS ASKED "
                                       "TO FIX THE INSPECTION'S FINDINGS")
            self.act(leg, "fix", by)
        else:
            self.trip.log(leg, "info", f"NO ANSWER FOR {mins} MINUTES: LOADSHEET ACCEPTED FOR THE "
                                       "CAPTAIN")
            self.accept_sheet(leg, "LOADMASTER FOR THE CAPTAIN")
        self.trip.note_changes(leg, "LOADMASTER", [f"no answer in time: {kind} -> {safe}"])

    def _handle(self, live, ev,  # pylint: disable=too-many-branches,too-many-statements
                stamps=None):
        leg, st = live["leg"], live["st"]
        f = self.flight(leg)
        ac = aircraft.for_plan(f["plan"])
        if st.pop("_result_changed", False):
            # a re-plan moved loads (extra pallets accepted change the plan too): plan and result
            # live together in the Trip, the page reloads them
            st.pop("_plan_changed", False)
            self.trip.bump(f)
        crew = []
        for n, (kind, text) in enumerate(ev):
            if kind != "crew":
                self.trip.log(leg, kind, text, t=stamps[n] if stamps and n < len(stamps) else None)
            if (kind in ("crew", "decision", "lmc") or  # pylint: disable=too-many-boolean-expressions
                    (kind == "inspect" and text.startswith(("CARGO INSPECTION", "FIXED"))) or
                    (kind == "hiccup" and ("CUSTOMS" in text or
                                           "NOTED ON THE UNLOADING REPORT" in text))):
                crew.append((print_kind(kind, text), text))
        self._send_psx(live, f, st, ac)
        keep = live.get("parent") or st    # (an unloading lives inside its loading's state)
        unload = bool(st.get("unload"))
        self._keep_virtual(keep)
        live["view"] = self._view(live)
        if unload and st["phase"] in ("done", "aborted"):
            self._unload_over(live, f, st, keep, crew)
            return
        if st["phase"] in ("done", "aborted"):
            self._load_over(live, f, st, ac, crew)
            return
        if crew:
            self._print(crew)
        if ev:
            self.trip.changed()

    def _send_psx(self, live, f, st, ac):
        """Send PSX's ZFW, CG and doors (if the link allows loading).

        At once when the ZFW, the doors or what's aboard change; a change of the CG alone at most
        every CG_EVERY_S; re-sent if the aircraft reports another ZFW (a reconnect, a situation
        reload, BACARS) at most every RESYNC_S while loading is active.
        """
        s = self.link.state
        if not s.cargo_loading_allowed:
            return
        msg = self._psx_msg(ac, f, st)
        key = (msg["zfw_kg"], tuple(sorted(msg["doors"].items())), len(st["aboard"]),
               live["leg"], bool(live.get("parent")))
        now = time.time()
        cg_due = msg["cg_pct_mac"] != self.psx.get("cg") and \
            now - self.psx.get("cg_at", 0) >= CG_EVERY_S
        drift = st["phase"] not in ("done", "aborted") and s.zfw_kg is not None and \
            abs(s.zfw_kg - msg["zfw_kg"]) > 100
        if key != self.psx.get("key") or cg_due or \
                (drift and now - self.psx.get("at", 0) > RESYNC_S):
            loading.trace(st, "psx", zfw=msg["zfw_kg"], cg=msg["cg_pct_mac"], doors=msg["doors"],
                          why="change" if key != self.psx.get("key") else
                          ("cg" if cg_due else "resync"),
                          psx_zfw=s.zfw_kg,
                          psx_fuel=round(sum(s.fuel_kg.values())) if s.fuel_kg else None)
            self.psx = {"key": key, "at": now, "cg": msg["cg_pct_mac"], "cg_at": now}
            self.link.send(msg)

    def _unload_over(self, live, f, st, keep, crew):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        leg = live["leg"]
        st["done_wall"] = time.time()
        arr = keep.setdefault("arrival", {})
        if st["phase"] == "done":
            # (what flew here: still aboard, or off here -- a ULD the plan had that never went
            # aboard isn't at this airport)
            flew = set(st["aboard"]) | {x["id"] for x in st["off"]} | set(st.get("rehandle") or [])
            keep["aboard"], keep["kg"] = dict(st["aboard"]), dict(st["kg"])
            if st.get("stop"):
                keep.setdefault("stops_done", []).append(
                    {"stop": st["stop"], "off": [x["id"] for x in st["off"]],
                     "rehandle": st["rehandle"], "damage": st["damage"],
                     "done_wall": st["done_wall"]})
            arr["stage"] = "unloaded"
            rem = len(st["aboard"])
            at = f" AT {st['stop']}" if st.get("stop") else ""
            kept = st.get("kept_open") or []
            self._print(crew + [f"UNLOADING{at} COMPLETE", f"{len(st['off'])} ULD OFF"] +
                        [f"DAMAGE: {d['id']} {d['text']}" for d in st["damage"]] +
                        ([f"{rem} ULD STAY ABOARD"] if rem else []) +
                        (["ALL CARGO DOORS CLOSED"] if not kept else
                         ["LEFT OPEN FOR LEG " + str(leg + 1) + ": " +
                          ", ".join(loading.DOOR_NAMES[d] for d in kept)]), heading="UNLOADING")
            f["completed_at"] = _utc()
            self.live = None
            self.trip.log(leg, "info", "FLIGHT COMPLETED")
            nxt = self.trip.flights[leg] if leg < len(self.trip.flights) else None
            ready = nxt is not None and nxt["status"] == "finished"
            self.trip_leg_done(f, keep, flew)
            if st.get("then_load"):
                self._load_next(f, st, nxt if ready else None)
        else:
            arr["stage"] = "unload_aborted"
            self._print(crew + ["UNLOADING ABORTED", f"{len(st['aboard'])} ULD STILL ABOARD"])
            self.live = None
        self.trip.changed(now=True)

    def _next_doors(self, leg):
        """Return the cargo doors the next leg's loading uses, if its plan is finished; else []."""
        nxt = self.trip.flights[leg] if leg < len(self.trip.flights) else None
        if nxt is None or nxt["status"] != "finished" or not (nxt["result"] or {}).get("ok"):
            return []
        r = nxt["result"]
        ids = list(r.get("order") or []) + list(r.get("rehandle") or [])
        return sorted({r["doors"][i] for i in ids if i in (r.get("doors") or {})})

    def _then_load(self, leg, live, by, on):
        """(Mats) Load the next leg straight after this unloading (its doors left open): on/off."""
        if live is None or not live.get("parent") or live["st"]["phase"] in ("done", "aborted"):
            raise LoaderError("No unloading is running.")
        if leg >= len(self.trip.flights):
            raise LoaderError("This is the Trip's last leg.")
        st = live["st"]
        if bool(st.get("then_load")) == on:
            return True
        st["then_load"] = on
        text = (f"LEG {leg + 1} TO BE LOADED STRAIGHT AFTER THE UNLOADING (ITS DOORS STAY OPEN, "
                f"ONCE ITS PLAN IS FINISHED), SET BY {by.upper()}" if on else
                f"LEG {leg + 1} NOT LOADED STRAIGHT AFTER THE UNLOADING, SET BY {by.upper()}")
        self.trip.log(leg, "info", text)
        self.trip.note_changes(leg, by, ["load the next leg straight after: " +
                                         ("on" if on else "off")])
        live["view"] = self._view(live)
        self.trip.changed(now=True)
        return True

    def _load_next(self, f, st, nxt):
        """After an unloading with "load the next leg straight after": start its loading.

        nxt: the next leg if its plan was finished when the unloading ended, else None. It still
        has to check out with the cargo that stayed aboard; if it doesn't, or the loading can't
        start, the doors left open close.
        """
        why = None
        if nxt is None:
            why = f"LEG {f['leg'] + 1}'S PLAN ISN'T FINISHED"
        elif not (nxt["result"] or {}).get("ok"):
            why = f"LEG {f['leg'] + 1}'S PLAN NO LONGER CHECKS OUT WITH THE CARGO STILL ABOARD"
        else:
            nxt["status"] = "finished"
            try:
                self.start(nxt["leg"], ME, st.get("speed", 1), st.get("teams"),
                           auto=bool(st.get("auto")), crew=st.get("crew"),
                           trouble=st.get("trouble"), open_doors=st.get("kept_open") or ())
                return
            except LoaderError as e:
                why = str(e).rstrip(".").upper()
        kept = [d for d in st.get("kept_open") or () if st["psx_doors"].get(d) == "open"]
        self.trip.log(f["leg"], "info", f"NO LOADING STRAIGHT AFTER: {why}" +
                      (" -- CLOSING THE DOORS" if kept else ""))
        if kept:
            for d in kept:
                st["psx_doors"][d] = "closed"
            st["kept_open"] = []
            if self.link.state.cargo_loading_allowed:
                self.link.send(self._psx_msg(aircraft.for_plan(f["plan"]), f, st))
            self._print([f"NO LOADING STRAIGHT AFTER: {why}", "ALL CARGO DOORS CLOSING"],
                        heading="UNLOADING")

    def _load_over(self, live, f, st, ac, crew):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        leg = live["leg"]
        if st["phase"] == "done":
            st.setdefault("arrival", {"stage": "origin"})
            if not st.get("done_wall"):
                st["done_wall"] = time.time()
            f["status"] = "done"
            if not st.get("sheet_printed") and not st.get("sheet_wait"):
                if sheet_ok(st, f["plan"]):
                    self._issue_sheet(f, st, ac)
                else:
                    st["sheet_wait"] = True
                    why = "FUELLING" if loading.sheet_ready(st) else "THE CARGO INSPECTION"
                    st["sheet_fuel_said"] = why == "FUELLING"
                    loading.trace(st, "sheet_held", until=why, fuel=st.get("fuel"),
                                  inspection=(st.get("inspection") or {}).get("state"))
                    self.trip.log(leg, "info", f"LOADSHEET HELD UNTIL {why} IS COMPLETE")
                    crew.append(("progress", f"LOADSHEET HELD UNTIL {why} IS COMPLETE"))
            if crew:
                self._print(crew)
            if st.get("sheet_wait") and sheet_ok(st, f["plan"]):
                self._issue_sheet(f, st, ac)
            live["view"] = self._view(live)
            if not loading.inspection_busy(st):
                self.live = None
                if st["arrival"].get("stage") in ARRIVAL_WAITING:
                    self.watch = {"leg": leg, "st": st}
        else:
            self._print(crew + ["LOADING ABORTED"])
            # (a Trip's leg isn't dead: the cargo comes off, the plan is finished again -- load it
            # again, or reopen it; the Trip stays on this leg)
            f["status"], f["loading"] = "finished", None
            self.trip.log(leg, "info", "LOADING ABORTED: THE CARGO LOADED COMES OFF; THE PLAN IS "
                          "FINISHED AGAIN (START LOADING AGAIN, OR REOPEN IT TO CHANGE IT)")
            if getattr(self.link, "simulated", False):
                # a simulated aircraft is emptied again, doors closed -- but for cargo from an
                # earlier leg, still aboard
                left = {ld["id"]: True for ld in f["plan"]["loads"] if ld.get("aboard")}
                w = loading.weights(ac, f["plan"], f["result"], {"aboard": left, "kg": {}})
                gross = balance.psx_cg_pct(ac, w["zfw_kg"], w["zfw_pct"], self.link.state.fuel_kg)
                self.link.send({"type": "cargo_state", "zfw_kg": w["zfw_kg"],
                                "cg_pct_mac": round(min(33.0, max(8.5, gross)), 1),
                                "doors": {d: "closed" for d in self.link.v["doors"]}})
                self.link.v["printouts"] = []
                self.link.log = [{"t": time.time(),
                                  "text": "LOADING ABORTED: CARGO TAKEN OFF, DOORS CLOSING"}]
                self.link.apply()
            self.live = None
        self.trip.changed(now=True)

    def _issue_sheet(self, f, st, ac):  # pylint: disable=unused-argument
        """Issue the final loadsheet, with the fuel really on board when there's a figure.

        (Mats 2026-11-29) It's printed once the captain has accepted it (accept_sheet), not now.
        """
        st["sheet_printed"], st["sheet_wait"] = True, False
        loading.trace(st, "sheet_issued", fuel=(st.get("fuel") or {}).get("kg"))
        kg = (st.get("fuel") or {}).get("kg")
        if kg is not None:
            st["sheet_fuel"] = int(round(kg / 100) * 100)
            # (Flight Centre ce5938a, MACRO) and where PSX has it, tank by tank: the TOW CG from
            # that, not the fill order's model (the simulated aircraft's tanks are the model anyway)
            tanks = None if getattr(self.link, "simulated", False) else self.link.state.fuel_kg
            if tanks and sum(tanks.values()) > 0:
                st["sheet_tanks"] = {t: round(v) for t, v in tanks.items()}
        self.trip.log(f["leg"], "info", "FINAL LOADSHEET ISSUED: FOR THE CAPTAIN TO ACCEPT")

    def _fuel_tick(self, f, st, ac):
        """Follow the fuelling during and after loading; issue a held loadsheet once complete."""
        text = track_fuel(st, self.fuel_kg(), time.time(), f["plan"].get("fuel_planned"))
        if text:
            loading.trace(st, "fuel", state=st["fuel"]["state"], kg=st["fuel"]["kg"])
            self.trip.log(f["leg"], "info", text)
        if st.get("sheet_wait") and sheet_ok(st, f["plan"]):
            self._issue_sheet(f, st, ac)
            self.trip.log(f["leg"], "info", "LOADSHEET ISSUED (FUELLING AND INSPECTION COMPLETE)")
            text = True
        elif st.get("sheet_wait") and loading.sheet_ready(st) and not st.get("sheet_fuel_said"):
            st["sheet_fuel_said"] = True
            loading.trace(st, "sheet_held", until="FUELLING", fuel=st.get("fuel"))
            self.trip.log(f["leg"], "info", "LOADSHEET NOW HELD UNTIL FUELLING IS COMPLETE")
            self._print(["CARGO INSPECTION COMPLETE", "LOADSHEET HELD UNTIL FUELLING IS COMPLETE"])
            text = True
        return bool(text)

    def _psx_msg(self, ac, f, st):
        """Build cargo_state for the aircraft.

        The ZFW, the CG (with the actual fuel -- PSX's TrueCg is the CG with fuel) within
        8.5-33.0 % MAC, and the doors wanted (cargo doors and entry L1).
        """
        w = loading.weights(ac, f["plan"], f["result"], st)
        gross = balance.psx_cg_pct(ac, w["zfw_kg"], w["zfw_pct"], self.link.state.fuel_kg)
        if getattr(self.link, "simulated", False):
            # the simulated aircraft knows the nose wheel tiedown (the airport's, or a temporary
            # one in place) for its own tail tip check -- PSX never tips by itself
            self.link.v["tiedown"] = loading._ground(  # pylint: disable=protected-access
                f["plan"], st)[0]
        return {"type": "cargo_state", "zfw_kg": w["zfw_kg"],
                "cg_pct_mac": round(min(33.0, max(8.5, gross)), 1),
                "doors": {PSX_DOOR[d]: v for d, v in (st.get("psx_doors") or {}).items()
                          if d in PSX_DOOR}}

    # -- the Trip's legs -----------------------------------------------------------------------

    def trip_leg_done(self, f, st, flew=None):  # pylint: disable=too-many-locals,too-many-branches
        """Hand a leg's leftover cargo to the next leg once it is unloaded.

        The cargo still aboard goes to the next leg's flight as cargo aboard (pinned where it
        is, at its actual weight, its stop counted from there); when every leg is completed, so
        is the Trip. flew: what was aboard on the flight here -- through cargo planned for the
        next leg that never went aboard (left behind, a no-show) isn't at this airport: it is
        taken out of the next leg's plan.
        """
        legs = self.trip.flights
        nxt = legs[f["leg"]] if f["leg"] < len(legs) else None
        if nxt is not None and nxt["status"] in ("draft", "finished") and \
                not nxt.get("completed_at"):
            placed = f["result"].get("placed") or {}
            kg = st.get("kg", {})
            aboard, ids = [], set()
            for ld in f["plan"]["loads"]:
                if ld["id"] in st.get("aboard", {}) and ld["id"] in placed:
                    pos = "+".join(placed[ld["id"]]["positions"])
                    x = {k: v for k, v in ld.items()
                         if k not in ("dest", "through", "pin", "aboard")}
                    x.update(kg=kg.get(ld["id"], ld["kg"]), pin=pos, aboard=True,
                             through={"leg": f["leg"], "pos": pos})
                    k = ld.get("dest") if isinstance(ld.get("dest"), int) else 1
                    if k - 1 >= 2:
                        # (the same airport, counted from the next leg's stops)
                        x["dest"] = k - 1
                    aboard.append(x)
                    ids.add(ld["id"])
            own, left = [], []
            for ld in nxt["plan"].get("loads", []):
                if ld.get("id") in ids:
                    continue                            # (aboard now: as it really is, above)
                if ld.get("through") and ld["through"].get("leg") == f["leg"] and \
                        flew is not None and ld.get("id") not in flew:
                    left.append(ld["id"])               # (never flew here: not at this airport)
                    continue
                ld = dict(ld)
                if ld.get("through"):
                    # planned to go on but not aboard now (moved by a preset there, taken off,
                    # left behind): loaded at this stop like the rest
                    ld.pop("aboard", None)
                    if ld.get("pin") == ld["through"].get("pos"):
                        ld.pop("pin", None)
                own.append(ld)
            plan = dict(nxt["plan"], loads=aboard + own)
            fuel = self.fuel_kg()
            if fuel:
                plan["fuel_remaining"] = int(round(fuel / 100) * 100)
            nxt["plan"] = self.trip.clean(plan, nxt["leg"])
            nxt["result"] = self.trip.check(nxt["plan"])
            nxt["status"] = "draft"
            if aboard:
                self.trip.note_changes(
                    nxt["leg"], None,
                    [f"through cargo from leg {f['leg']} aboard: {' '.join(sorted(ids))}"])
            self.trip.log(f["leg"], "info", f"{len(aboard)} ULD STAY ABOARD FOR THE NEXT LEG")
            if left:
                never = " ".join(sorted(left))
                self.trip.note_changes(nxt["leg"], None, [
                    f"not carried from leg {f['leg']} (never went aboard there): {never}"])
                self.trip.log(f["leg"], "info", "NOT ON THIS FLIGHT, SO NOT IN THE NEXT LEG'S "
                              "PLAN: " + " ".join(sorted(left)))
        if all(x.get("completed_at") or x["status"] == "aborted" for x in legs):
            self.trip.data["trip"]["completed_at"] = _utc()

    def sync_trip(self, leg, by=None):
        """Carry each leg's ULDs for later airports into the next leg's plan, while planning.

        As cargo already aboard where this leg puts it (unless a preset there moved it: then it
        comes off at the stop and goes back on), its stop counted on -- and so on down the trip.
        Only into a next leg still being planned; a finished one that changes is back to draft.
        """
        with self.lock:
            f = self.flight(leg)
            while f["status"] in ("draft", "finished") and not f.get("completed_at") and \
                    f["leg"] < len(self.trip.flights):
                nxt = self.trip.flights[f["leg"]]
                if nxt["status"] not in ("draft", "finished") or nxt.get("completed_at"):
                    return
                loads, ids = model.carry_through(f["plan"], f["result"] or {}, f["leg"],
                                                 nxt["plan"].get("loads", []))
                plan = self.trip.clean(dict(nxt["plan"], loads=loads), nxt["leg"])
                if plan["loads"] == nxt["plan"].get("loads"):
                    return
                nxt["plan"] = plan
                nxt["result"] = self.trip.check(plan)
                if nxt["status"] == "finished" and not nxt["result"]["ok"]:
                    nxt["status"] = "draft"
                self.trip.note_changes(
                    nxt["leg"], by,
                    [f"through cargo from leg {f['leg']}: {' '.join(sorted(ids)) or 'none'}"])
                f = nxt

    # -- the page's view -----------------------------------------------------------------------

    def live_view(self, leg):
        """Return the leg's loading/unloading as the page shows it: running, saved, or None."""
        with self.lock:
            if self.live is not None and self.live["leg"] == leg:
                return self.live["view"]
            f = self.flight(leg)
            st = f.get("loading")
            if f["status"] not in ("done", "loading") or not st:
                return None
            if st.get("unload_st"):
                return self._view({"leg": leg, "st": _moved_on(st["unload_st"], f), "parent": st})
            return self._view({"leg": leg, "st": _moved_on(st, f)})

    def arrival(self, leg):
        """Return the leg's arrival watch state, or None."""
        with self.lock:
            if self.watch is not None and self.watch["leg"] == leg:
                return self.watch["st"].get("arrival")
            return (self.flight(leg).get("loading") or {}).get("arrival")

    def _ground(self, ac, f, st):
        """Return the CG now and the CG limits on the ground at this weight.

        The CG with the fuel really on board (else the plan's fuel remaining) -- arms and % MAC.
        """
        items = loading._items(f["result"], f["plan"])  # pylint: disable=protected-access
        moving = loading.moving_cargo(ac, f["plan"], f["result"], st) if st.get("doors") else {}
        cargo = [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in st["aboard"]
                 if i in items and i not in moving]
        cargo += [(kg, arm) for kg, arm in moving.values() if arm is not None]
        fuel = self.fuel_kg()
        if fuel is None:
            fuel = f["plan"].get("fuel_remaining", 0)
        w, arm = balance.weigh(ac, cargo, fuel)
        fwd = balance.fwd_ground_arm(ac, w)
        sup = st.get("support") or {}
        aft = balance.aft_ground_arm(ac, w, (f["plan"].get("tiedown") and not st.get("strut")) or
                                     (sup.get("ready") and sup.get("kind") == "tiedown"))
        return {"arm": round(arm, 1), "pct": round(ac.pct_mac(arm), 1), "fwd_arm": round(fwd, 1),
                "fwd_pct": round(ac.pct_mac(fwd), 1), "aft_arm": round(aft, 1),
                "aft_pct": round(ac.pct_mac(aft), 1),
                "fuel": round(fuel), "weight": round(w), "strut": bool(st.get("strut"))}

    def _view(self, live):
        f = self.flight(live["leg"])
        st, parent = live["st"], live.get("parent")
        top = parent or st
        ac = aircraft.for_plan(f["plan"])
        return {"leg": live["leg"], "phase": st["phase"], "t": round(st["t"]),
                "speed": st["speed"],
                "decision": st["decision"], "hold": st.get("hold"),
                "ask": _ask_view(live.get("parent") or st, st),
                "doors": {d: {"state": x["state"], "loader": x["loader"],
                              "broken_s": _wall(max(0, x["broken"]["until"] - st["t"]), st)
                              if x.get("broken") else None,
                              "replacement": bool(x.get("broken") and
                                                  x["broken"].get("replacement")),
                              "job": x["job"]["id"] if x["job"] else None,
                              "next": (x.get("next") or {}).get("id"),
                              "job_frac": job_frac(x["job"], st) if x["job"] else None,
                              "job_left_s": round(max(0, x["job"]["until"] - st["t"]) /
                                                  max(1, st["speed"]), 1)
                              if x["job"] else None,
                              "dir": x["job"]["dir"] if x["job"] else None,
                              "stage": x["job"]["stage"] if x["job"] else None,
                              "queue": [q["id"] if isinstance(q, dict) else q for q in x["queue"]]}
                          for d, x in st["doors"].items()},
                "entry_1l": (top.get("psx_doors") or {}).get("entry_1l"),
                "ladder": loading.ladder(f["result"], f["plan"], st),
                "aboard": list(st["aboard"]), "missing": st["missing"],
                "offloaded": st["offloaded"],
                "kg": dict(st.get("kg") or {}),
                "securing": {i: ("working" if x["until"] is not None else "waiting")
                             for i, x in st.get("securing", {}).items()},
                "teams": st.get("teams", loading.DEFAULT_TEAMS), "auto": bool(st.get("auto")),
                "fuel": top.get("fuel"), "sheet_wait": bool(top.get("sheet_wait")),
                "sheet_why": (("FUELLING" if loading.sheet_ready(top) else "THE CARGO INSPECTION")
                              if top.get("sheet_wait") else None),
                "ground": self._ground(ac, f, st),
                "crew": st.get("crew", "normal"), "trouble": st.get("trouble", "normal"),
                "inspection": st.get("inspection"),
                "sheet": dict(top.get("sheet") or {"edition": 1}, issued=loadsheet_issued(f, top)),
                "lmc": st["lmc"], "weights": loading.weights(ac, f["plan"], f["result"], st),
                "progress": ({"aboard": len(st.get("off", [])), "total": len(st.get("order", []))}
                             if st.get("unload")
                             else loading.progress(st, f["result"])),
                "late": list(st["late"]),
                "remaining_s": _wall(loading.remaining_s(f["plan"], f["result"], st, ac), st),
                "paused_why": st.get("paused_why"), "tipped": bool(st.get("tipped")),
                "strut": bool(st.get("strut")),
                "support": ({"kind": st["support"]["kind"],
                             "ready": st["support"].get("ready", False),
                             "left_s": _wall(max(0, st["support"]["until"] - st["t"]), st)}
                            if st.get("support") else None),
                "unload": bool(st.get("unload")), "off": st.get("off", []),
                "untying": list(st.get("untying", {})),
                "holds": list(st.get("holds", {})), "damage": st.get("damage", []),
                "stop": st.get("stop"), "rehandle": st.get("rehandle", []),
                "then_load": bool(st.get("then_load")), "keep_open": st.get("keep_open") or [],
                "arrival": top.get("arrival") if parent or not st.get("unload") else None}


def _moved_on(st, f):
    """Return a followed loading state with its clock moved on since it arrived.

    For a passive frankencargo: the active one sends a change only when something happens, the floor
    plan animates in between.

    At most to the end of the next job under way (the active one's next update carries on from
    there).
    """
    rx = f.get("_rx")
    if (rx is None or st.get("phase") in ("done", "aborted") or st.get("paused_why") or
            st.get("hold")):
        return st
    t = st["t"] + max(0.0, time.time() - rx) * max(1, st.get("speed") or 1)
    ends = [x["job"]["until"] for x in (st.get("doors") or {}).values() if x.get("job")]
    if ends:
        t = min(t, *ends)
    return dict(st, t=max(st["t"], t))


def check_plan(plan):
    """Return the engine's plan check (for callers that don't hold a Trip)."""
    return sequence.check_plan(aircraft.for_plan(plan), plan)
