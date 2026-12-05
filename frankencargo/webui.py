"""frankencargo's web UI: Flight Centre's Cargo page (frankencargo/web) served for the one Trip.

No login. A leg's page is /leg/<n>; its script (web/static/cargo.js) polls /leg/<n>/state and
posts its changes and the crew's actions (/plan, /preset, /rearrange, /status, /loading,
/aircraft, /aircraft_data, /printer), the same calls as Flight Centre's. /trip is the Trip: its
legs, a new Trip, saving it to a file and loading one. A passive frankencargo (shared cockpit)
serves the same pages read-only, or with the actions sent on to the active one (`actions`).
"""
# pylint: disable=too-many-lines
import asyncio
import json
import logging
import os
import random
import time
import urllib.parse

from aiohttp import web

from frankencargo import loader as loader_mod  # pylint: disable=no-name-in-module
from frankencargo import trip as trip_mod  # pylint: disable=no-name-in-module
from frankencargo.engine import (  # pylint: disable=no-name-in-module
    aircraft, balance, climate, loading, model, sequence)

log = logging.getLogger(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "web", "static")
# what works during the election (everything else: the election page, or a 503)
ELECTION_FREE = ("/election", "/role.json", "/favicon.ico")
ELECTION_TEXT = ("Election in progress: this frankencargo is finding out who runs the cargo "
                 "(up to a minute).")
TEMPLATES = os.path.join(HERE, "web", "templates")
SPECIAL = {"OUT": "OUTSIZE: extra tie-downs, check contour and floor loading",
           "HEA": "HEAVY: check floor loading and extra tie-downs",
           "RMD": "VEHICLES: chocks, straps, battery disconnected, fuel <1/4",
           "AVI": "LIVE ANIMALS: last on, first off; check ventilation",
           "PER": "PERISHABLES: last on, first off",
           "PES": "PERISHABLES (FISH): last on, first off",
           "VAL": "VALUABLES: last on, first off, under supervision",
           "MAIL": "MAIL: last on, first off",
           "DG": "DANGEROUS GOODS: NOTOC to the captain, keep accessible",
           "COL": "COOL: low temperature compartment"}
BOEING_ZONES = {"nose": ("A1", "A2", "B1"), "forward": "CDEF", "wing": "GHJKL", "aft": "MPRS",
                "tail": ("T",)}
# (Boeing 747-400F sheet)
BOEING_KG = {"nose": 3720, "forward": 4808, "wing": 8210, "aft": 4808, "tail": 2041}
MATCH = "aircraft"
MATCH_TEXT = "Made up to match the aircraft's ZFW and CG (already flying)"
FILL = "fill"           # "Fill with general cargo": the loads kept, the room left filled
MAX_BODY = 4 * 1024 * 1024


def _jinja(root=""):
    import jinja2  # pylint: disable=import-outside-toplevel
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(TEMPLATES),
                             autoescape=jinja2.select_autoescape(["html"]))
    env.globals["path_prefix"] = root
    env.globals["static_version"] = lambda name: str(
        int(os.path.getmtime(os.path.join(STATIC, name))))
    return env


def _report(ac, plan, res, st):
    """Return the engine's loading report in frankencargo's words (it says Flight Centre)."""
    rep = loading.report(ac, plan, res, st)
    rep["deviations"] = [d.replace("FLIGHT CENTRE", "FRANKENCARGO") if isinstance(d, str)
                         else d for d in rep["deviations"]]
    return rep


def keep_aboard(old, new):
    """Keep cargo from an earlier leg (through, aboard or to be reloaded) as it is.

    Whatever a change sends: its loads come from the old plan, can't be removed, and nothing new
    can be marked aboard; a new load with one of their ids gets another (Flight Centre's
    keep_aboard).
    """
    aboard = [ld for ld in old.get("loads", []) if ld.get("aboard") or ld.get("through")]
    if not isinstance(new, dict):
        return new
    ids = {ld["id"] for ld in aboard}
    rest = []
    for ld in new.get("loads") or []:
        if not isinstance(ld, dict) or ld.get("id") in ids and (
                ld.get("aboard") or ld.get("through")):
            continue
        ld = dict(ld)
        ld.pop("aboard", None)
        ld.pop("through", None)
        n = 2
        while ld.get("id") in ids or any(x.get("id") == ld.get("id") for x in rest):
            ld["id"] = f"{str(ld.get('id'))[:9]}-{n:d}"
            n += 1
        rest.append(ld)
    return dict(new, loads=aboard + rest) if aboard or any(
        isinstance(x, dict) and x.get("aboard") for x in new.get("loads") or []) else new


class WebUI:  # pylint: disable=too-many-public-methods
    """The pages and their JSON for one frankencargo.

    app: the running Cargo instance -- trip, loader, links.
    """

    def __init__(self, app, root=""):
        """Serve app (frankencargo.App: .trip, .loader, .link, .role(), .readonly(), ...).

        root: where the pages are mounted (Flight Centre mounts a Trip's under its own path,
        2026-11-29); every link, form and redirect starts with it.
        """
        self.app = app
        self.root = root.rstrip("/")
        self.env = _jinja(self.root)

    # -- plumbing ----------------------------------------------------------------------------

    @property
    def trip(self):
        """Return the app's current Trip."""
        return self.app.trip

    @property
    def loader(self):
        """Return the app's loader."""
        return self.app.loader

    def routes(self):
        """Return the aiohttp routes of every page and call."""
        r = [web.get("/", self.index), web.get("/trip", self.trip_page),
             web.get("/trip/{x}", self.trip_page),
             web.post("/trip/new", self.trip_new), web.get("/trip.json", self.trip_download),
             web.post("/trip/upload", self.trip_upload),
             web.post("/trip/aircraft", self.trip_aircraft),
             web.post("/trip/standby/activate", self.standby_activate),
             web.post("/trip/standby/discard", self.standby_discard),
             web.get("/layout.json", self.layout),
             web.get("/manual", self.manual), web.get("/technical", self.technical),
             web.get("/election", self.election), web.get("/role.json", self.role_json),
             web.get("/favicon.ico", self.favicon), web.static("/static", STATIC)]
        for path, handler in (("", self.leg_page), ("/monitor", self.monitor),
                              ("/state", self.state),
                              ("/lir/{id}", self.lir), ("/loadsheet/{id}", self.loadsheet),
                              ("/unload/{id}", self.unload_report),
                              ("/log/{id}", self.log_download)):
            r.append(web.get("/leg/{leg}" + path, handler))
        for path, handler in (("/plan", self.plan_post), ("/preset", self.preset_post),
                              ("/rearrange", self.rearrange_post),
                              ("/status", self.status_post), ("/loading", self.loading_post),
                              ("/aircraft", self.virtual_post),
                              ("/aircraft_data", self.aircraft_post),
                              ("/printer", self.printer_post),
                              ("/loadsheet/{id}/accept", self.loadsheet_accept)):
            r.append(web.post("/leg/{leg}" + path, handler))
        return r

    def render(self, name, ctx):
        """Render the template name with ctx as an HTML response."""
        return web.Response(text=self.env.get_template(name).render(**ctx),
                            content_type="text/html")

    def leg_of(self, request):
        """Return the request's leg number (404 if the Trip has no such leg)."""
        try:
            leg = int(request.match_info["leg"])
            self.trip.flight(leg)
            return leg
        except (ValueError, trip_mod.TripError) as e:
            raise web.HTTPNotFound(text="No such leg.") from e

    @staticmethod
    async def body(request):
        """Return the request's JSON object (400/413 if it isn't one or is too large)."""
        if request.content_length and request.content_length > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY,
                                                actual_size=request.content_length)
        try:
            data = await request.json()
        except ValueError as e:
            raise web.HTTPBadRequest(text="not JSON") from e
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="not a JSON object")
        return data

    def user(self, request):
        """Who did it: the crew seat this frankencargo serves (its --name), shown in the log."""
        return request.headers.get("X-Frankencargo-User") or self.app.name

    def need_writer(self):
        """Only the active (or a standalone) frankencargo changes the Trip (passive: step 4)."""
        why = self.app.readonly()
        if why:
            raise web.HTTPConflict(text=why)

    async def run(self, fn, *args):
        """Run an engine or loader call in a worker thread; its errors as the page's.

        It may search for seconds.
        """
        try:
            return await asyncio.to_thread(fn, *args)
        except (loader_mod.LoaderError, trip_mod.TripError, model.LoadError) as e:
            raise web.HTTPConflict(text=str(e)) from e

    # -- the state payload -------------------------------------------------------------------

    def simulators(self):
        """List the aircraft the Trip can load: the simulated one, and PSX (if connected)."""
        out = [{"id": 1, "name": "Simulated 747-400F",
                "tail": self.trip.data["aircraft"]["tail"], "type": "747-400F",
                "connected": True, "warning": None}]
        psx = self.app.psx_link
        if psx is not None:
            s = psx.state
            warn = None
            trip_tail = self.trip.data["aircraft"]["tail"]
            if s.tail_number and s.tail_number.replace("-", "") != trip_tail.replace("-", ""):
                warn = (f"PSX's tail number is {s.tail_number}, "
                        f"the Trip's aircraft {trip_tail}.")
            out.append({"id": 2, "name": "PSX", "tail": s.tail_number,
                        "type": "747-400F" if s.is_freighter else
                        ("not the freighter" if s.is_freighter is False
                         else "variant not known yet"),
                        "connected": bool(s.connected), "warning": warn})
        return out

    def payload(self, leg):
        """Return the leg page's state JSON."""
        f = self.trip.flight(leg)
        link = self.app.link
        s = link.state
        why = self.loader.usable()
        ro = self.app.readonly()
        stops = model.plan_stops(f["plan"])
        callsign = trip_mod.callsign_of(self.trip.data, f)
        title = f"Leg {leg:d}: {' - '.join(stops[:2])}" + (f" ({callsign})" if callsign else "")
        simulated = getattr(link, "simulated", False)
        nxt = self.trip.flights[leg] if leg < len(self.trip.flights) else None
        return {"live": self.loader.live_view(leg),
                "next_leg": {"leg": nxt["leg"], "status": nxt["status"]} if nxt else None,
                "arrival": self.loader.arrival(leg) if f["status"] == "done" else None,
                "virtual": link.view() if simulated else None,
                "psx": {"allowed": s.cargo_loading_allowed, "cg_writable": s.cargo_cg_writable,
                        "zfw_kg": s.zfw_kg, "doors": s.cargo_doors,
                        "power_ok": s.cargo_power_ok, "power_text": s.cargo_power_text,
                        "cg_pct_mac": s.cg_pct_mac, "fuel_kg": s.fuel_kg},
                "sim": {"id": 1 if simulated else 2,
                        "name": "the simulated 747-400F" if simulated else "PSX",
                        "usable": why is None and not ro,
                        "why": ro or (why.capitalize() + "." if why else None),
                        "chosen": True, "readonly": bool(ro)},
                "plan_id": leg, "status": f["status"], "version": f.get("version", 1),
                "plan": f["plan"],
                "result": f["result"], "unit": aircraft.unit_of(f["plan"], s),
                "psx_unit": s.weight_unit,
                "updated_by": None, "updated_at": None, "loading": f.get("loading"),
                "printer": {"kinds": list(loader_mod.PRINTER_KINDS.items()),
                            "off": sorted(self.trip.data.get("printer_off") or []),
                            # (a new Trip has none yet: the page gives it the browser's)
                            "set": self.trip.data.get("printer_off") is not None},
                "airframe": None, "airframes": None,
                "aircraft": self.trip.data["aircraft"], "aircraft_locked": self.trip.busy(),
                "flight": {"id": leg, "title": title, "trip_id": "-".join(self.trip.route),
                           "leg": leg,
                           "airline": self.trip.data["trip"].get("airline") or "",
                           "callsign": f.get("callsign") or "",
                           "callsign_set": bool(f.get("callsign")),
                           "completed_at": f.get("completed_at"),
                           "sim_id": 1 if simulated else 2},
                "simulators": self.simulators(), "role": self.app.role(), "seq": self.trip.seq}

    def config(self, leg, monitor=False):
        """Return the leg page script's configuration (with the state)."""
        base = f"{self.root}/leg/{leg:d}"
        return {"base": base, "layout": f"{self.root}/layout.json", "root": self.root,
                "mode": "virtual" if getattr(self.app.link, "simulated", False) else "sim",
                "templates": [], "list": self.root, "speeds": list(loading.SPEEDS),
                "teams": list(loading.TEAMS),
                "presets": dict(model.preset_names(), **model.RANDOM_SIZES, **{MATCH: MATCH_TEXT}),
                "codes": list(model.CODES),
                "specials": {k: {"label": v[0], "load": v[1]}
                             for k, v in model.CONAIR_SPECIALS.items()},
                "monitor": monitor, "page": base, "flight_id": leg,
                "legs": [{"leg": f["leg"], "route": f["plan"].get("route") or "",
                          "status": f["status"],
                          "callsign": trip_mod.callsign_of(self.trip.data, f)}
                         for f in self.trip.flights],
                "airlines": trip_mod.airlines_for(self.trip.data),
                "may_set_printer": not self.app.readonly(), "state": self.payload(leg)}

    # -- pages -------------------------------------------------------------------------------

    @staticmethod
    async def favicon(_request):
        """Serve no favicon."""
        return web.Response(status=204)

    async def index(self, _request):
        """Redirect to the current leg."""
        raise web.HTTPFound(f"{self.root}/leg/{self.trip.current_leg():d}")

    async def election(self, _request):
        """Serve the election page."""
        return self.render("election.html", {"role": self.app.role(), "name": self.app.name})

    @web.middleware
    async def election_middleware(self, request, handler):
        """While the election is on, every page is the election page (it reloads when it's over).

        The page's own calls get a 503 (an open leg page then reloads, showing the election page).
        """
        if self.app.role() != "unknown" or request.path in ELECTION_FREE or \
                request.path.startswith("/static/"):
            return await handler(request)
        if request.method == "GET" and "text/html" in request.headers.get("Accept", ""):
            return await self.election(request)
        raise web.HTTPServiceUnavailable(text=ELECTION_TEXT)

    async def role_json(self, _request):
        """Return this frankencargo's role and the Trip's state number."""
        return web.json_response({"role": self.app.role(), "seq": self.trip.seq})

    async def leg_page(self, request, monitor=False):
        """Serve a leg's Cargo page."""
        leg = self.leg_of(request)
        return self.render("cargo.html", {"sim_name": self.payload(leg)["flight"]["title"],
                                          "config": self.config(leg, monitor),
                                          "role_text": self.app.role_text()})

    async def monitor(self, request):
        """Serve a leg's Cargo page as a monitor."""
        return await self.leg_page(request, monitor=True)

    async def state(self, request):
        """Return a leg's state, changes and (with ?after=) its events."""
        leg = self.leg_of(request)
        out = self.payload(leg)
        out["changes"] = list(reversed(self.trip.flight(leg)["changes"]))[:200]
        if "after" in request.rel_url.query:
            try:
                after = int(request.rel_url.query["after"])
            except ValueError:
                after = 0
            out["events"] = self.trip.events(leg, after)[-400:]
        return web.json_response(out)

    async def layout(self, _request):
        """Return the aircraft's layout."""
        return web.json_response(aircraft.load().layout())

    async def manual(self, _request):
        """Serve the manual page."""
        # (Mats 2026-11-29) the debug logs live here, one per leg that has been loaded
        logs = [{"leg": f["leg"], "route": f["plan"].get("route") or "",
                 "url": f"/leg/{f['leg']:d}/log/{f['leg']:d}"}
                for f in self.trip.flights if f.get("loading")]
        return self.render("cargo_manual.html", {"role_text": self.app.role_text(), "logs": logs})

    async def technical(self, _request):
        """Every limit and assumption the planner uses, with its source.

        Flight Centre's technical data page.
        """
        ac = aircraft.load()
        positions = []
        for name, p in ac.positions.items():
            zone = None
            if p.deck == "main":
                zone = next((z for z, rows in BOEING_ZONES.items() if name in rows or (
                    len(name) == 2 and name[0] in rows and z not in ("nose", "tail"))), None)
            positions.append({"name": name, "deck": p.deck, "arm": p.arm, "max_kg": p.max_kg,
                              "height": p.height,
                              "zone": zone, "boeing": BOEING_KG.get(zone) if zone else
                              (5035 if p.kind == "pallet" else
                               (1588 if p.kind == "ake" else None))})

        def fmt(d):
            return " / ".join(f"{d[k][0]:d}-{d[k][1]:d} s" for k in ("nose", "side", "FWD", "BULK"))
        walk = loading.WALK_TO_SIDE_S + loading.WALK_TO_NOSE_S
        return self.render("cargo_technical.html", {
            "ac": ac, "lay": ac.layout(), "positions": positions, "fuel": ac.data["fuel"],
            "sup_kg": aircraft.SUPRNMRY_KG, "sup_arm": aircraft.SUPRNMRY_ARM,
            "t": {"open": fmt(loading.OPEN_S), "loader": fmt(loading.LOADER_S),
                  "walk": f"{walk[0]:d}-{walk[1]:d} s; {walk[2]:d}-{walk[3]:d} s"},
            "odds": [(k, getattr(loading, k)) for k in loading.HANDLING_ODDS + loading.CARGO_ODDS
                     if hasattr(loading, k)],
            "crews": list(loading.CREWS.items()), "trouble": list(loading.TROUBLE.items()),
            "max_load": 40000,
            "stab_trim": loading.STAB_TRIM})

    async def trip_page(self, request):
        """Serve the Trip page."""
        flights = []
        for f in self.trip.flights:
            stops = model.plan_stops(f["plan"])
            res = f.get("result") or {}
            flights.append({"leg": f["leg"], "dep": stops[0], "arr": stops[1],
                            "status": f["status"],
                            "completed_at": f.get("completed_at"),
                            "flight": f["plan"].get("flight"),
                            "callsign": trip_mod.callsign_of(self.trip.data, f),
                            "loads": len(f["plan"]["loads"]),
                            "through": sum(1 for ld in f["plan"]["loads"]
                                           if ld.get("through") or ld.get("aboard")),
                            "payload_kg": (res.get("final") or {}).get("payload_kg"),
                            "ok": res.get("ok")})
        return self.render("trip.html", {"airlines": model.AIRLINES, "trip": self.trip.data["trip"],
                                         "airline_name": trip_mod.airline_name(self.trip.data),
                                         "aircraft": self.trip.data["aircraft"],
                                         "ranges": {"dow_kg": aircraft.DOW_RANGE,
                                                    "mzfw_kg": aircraft.MZFW_RANGE,
                                                    "mtow_kg": aircraft.MTOW_RANGE},
                                         "flights": flights, "busy": self.trip.busy(),
                                         "busy_text": self.trip.busy_text(),
                                         "kept": request.query.get("kept", "")[:300],
                                         "file_name": self.trip.file_name(),
                                         "seq": self.trip.seq,
                                         "role_text": self.app.role_text(),
                                         "readonly": self.app.readonly(),
                                         "current": self.trip.current_leg(),
                                         "standby": self._standby_summary(),
                                         "path": self.trip.path})

    def _standby_summary(self):
        """Return the standby slot's Trip for the Trip page (route, legs, who, when), or None."""
        slot = self.app.standby()
        if not slot:
            return None
        t = slot["trip"]
        return {"route": t["trip"]["route"], "legs": len(t.get("flights") or []),
                "description": t["trip"].get("description") or "",
                "airline": t["trip"].get("airline"), "tail": (t.get("aircraft") or {}).get("tail"),
                "by": slot.get("by") or "Flight Centre",
                "title": slot.get("title") or "", "received_at": slot.get("received_at") or ""}

    async def standby_activate(self, request):
        """Make the standby slot's Trip the active Trip (as a new Trip: warnings, a kept copy)."""
        self.need_writer()
        form = await request.post()
        try:
            kept = await asyncio.to_thread(self.app.standby_activate, form.get("force") == "1")
        except trip_mod.TripError as e:
            raise web.HTTPConflict(text=str(e)) from e
        raise web.HTTPFound(self.root + ("/trip?" + urllib.parse.urlencode({"kept": kept})
                                         if kept else "/trip"))

    async def standby_discard(self, _request):
        """Empty the standby slot."""
        self.need_writer()
        await asyncio.to_thread(self.app.standby_discard)
        raise web.HTTPFound(self.root + "/trip")

    async def trip_new(self, request):
        """Start a new Trip from the posted form."""
        self.need_writer()
        data = await request.post()
        try:
            new = trip_mod.new_trip(str(data.get("route") or ""), str(data.get("airline") or ""),
                                    str(data.get("description") or ""),
                                    self.trip.data["aircraft"],
                                    str(data.get("airline_name") or ""))
        except trip_mod.TripError as e:
            raise web.HTTPBadRequest(text=str(e)) from e
        new["simulated"] = self.app.new_trip_simulated()
        return await self._replace(new, data)

    async def _replace(self, new, form):
        """Put the new Trip in place (form "force": even over a loading or cargo aboard)."""
        try:
            kept = await asyncio.to_thread(self.app.replace_trip, new, form.get("force") == "1")
        except trip_mod.TripError as e:
            raise web.HTTPConflict(text=str(e)) from e
        # (the copy kept: said on the Trip page it returns to -- a passive one's too)
        raise web.HTTPFound(self.root + ("/trip?" + urllib.parse.urlencode({"kept": kept})
                                         if kept else "/trip"))

    async def trip_download(self, _request):
        """Return the Trip as a JSON file download (a descriptive name: route, how far, when)."""
        name = self.trip.file_name()
        return web.Response(text=json.dumps(self.trip.export(), indent=1),
                            content_type="application/json",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def trip_upload(self, request):
        """Replace the Trip with an uploaded Trip file."""
        self.need_writer()
        data = await request.post()
        upload = data.get("file")
        raw = (upload.file.read(MAX_BODY + 1) if hasattr(upload, "file")
               else str(upload or "").encode())
        if len(raw) > MAX_BODY:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=len(raw))
        try:
            new = trip_mod.from_file_data(json.loads(raw.decode("utf-8")))
        except (ValueError, UnicodeDecodeError, trip_mod.TripError) as e:
            raise web.HTTPBadRequest(text=f"Not a frankencargo Trip file: {e}") from e
        return await self._replace(new, data)

    # -- planning ----------------------------------------------------------------------------

    def _save_plan(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self, leg, version, plan_in, by, why=None, keep=True):
        """Save a draft's new plan: cleaned, checked; the later legs take its through cargo."""
        with self.loader.lock:
            f = self.trip.flight(leg)
            if f["status"] != "draft" or (version is not None and version != f.get("version", 1)):
                raise trip_mod.TripError(
                    "The plan was changed meanwhile (or isn't a draft any more): reloaded.")
            if not isinstance(plan_in, dict):
                raise trip_mod.TripError("plan: not an object")
            plan_in = dict(plan_in)
            plan_in.pop("airline", None)            # (the Trip's, chosen when it was made)
            if "callsign" in plan_in:
                f["callsign"] = "".join(ch for ch in str(plan_in.pop("callsign") or "").upper()
                                        if ch.isalnum())[:10]
            if keep:
                plan_in = keep_aboard(f["plan"], plan_in)
            plan = self.trip.clean(plan_in, leg)
            old = f["plan"]
            f["plan"], f["result"] = plan, self.trip.check(plan)
            link = self.app.link
            if getattr(link, "simulated", False) and link.v["refuel_to"] is None:
                # (on board: what's left from the last flight)
                link.v["fuel_kg"] = float(plan["fuel_remaining"])
                link.apply()
            self.trip.note_changes(leg, by, why or model.diff(old, plan))
            self.trip.bump(f)
        self.loader.sync_trip(leg, by)
        self.trip.save()

    async def plan_post(self, request):
        """Save a leg's changed plan."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        await self.run(self._save_plan, leg, body.get("version"), body.get("plan"),
                       self.user(request))
        return web.json_response(self.payload(leg))

    def _preset(self, leg, version, name, by):
        f = self.trip.flight(leg)
        if name == FILL:
            # (Mats) the loads stay as they are; the room left is filled with general cargo PMCs
            base = self.trip.clean(dict(f["plan"]), leg)
            full = self.trip.with_aircraft(base, leg)
            plan, _, added = sequence.fill_general(aircraft.for_plan(full), full,
                                                   model.general_fill())
            self._save_plan(leg, version, plan, by, why=[
                "filled with general cargo: " + (" ".join(added) if added else "no room left")])
            return (f"{len(added)} general cargo PMC added" if added
                    else "No room left for more cargo.")
        if name == MATCH:
            plan, why = self._match_plan(f["plan"])
            self._save_plan(leg, version, plan, by,
                            why=["loads made up from the aircraft's ZFW and CG" +
                                 (": " + why.lower() if why else "")])
            return why
        if name != "random" and name not in model.preset_names() and \
                name not in model.RANDOM_SIZES:
            raise trip_mod.TripError("unknown preset")
        rng = random.Random()
        plan = None
        for _ in range(6 if name in model.RANDOM_SIZES else 1):
            plan = dict(f["plan"], loads=model.preset(name, rng, aircraft.for_plan(f["plan"])))
            if name not in model.RANDOM_SIZES:
                break
            try:
                if self.trip.check(self.trip.clean(plan, leg))["ok"]:
                    break
            except trip_mod.TripError:
                pass
        if any(ld.get("aboard") or ld.get("through") for ld in f["plan"]["loads"]):
            # cargo already aboard stays: the preset goes around it, trimmed to what fits (an
            # onboard ULD may move: then it comes off at the stop and goes back on)
            base = self.trip.clean(dict(f["plan"]), leg)
            plan, _, dropped = sequence.preset_around(aircraft.for_plan(base), base,
                                                      plan["loads"])
            moved = [ld["id"] for ld in plan["loads"]
                     if ld.get("through") and not ld.get("aboard")]
            self._save_plan(
                leg, version, plan, by, keep=False,
                why=[f"loads replaced by the preset {name!r} around the cargo aboard"] +
                (["preset loads left out (no room): " + " ".join(dropped)] if dropped else []) +
                (["moved (off at the stop and back on): " + " ".join(moved)] if moved else []))
            return None
        self._save_plan(leg, version, plan, by, why=[f"loads replaced by the preset {name!r}"])
        return None

    def _match_plan(self, plan):
        """Make a plan for an aircraft already flying.

        A made-up load giving its ZFW and ZFW CG, the fuel as aboard now.
        """
        s = self.app.link.state
        if s.zfw_kg is None or s.cg_pct_mac is None:
            raise trip_mod.TripError("The aircraft hasn't reported its ZFW and CG yet.")
        ac = aircraft.for_plan(plan)
        tanks = s.fuel_kg or {}
        zfw_pct = balance.zfw_pct_from_gross(ac, s.zfw_kg, s.cg_pct_mac, tanks)
        loads, why = model.match(ac, s.zfw_kg, zfw_pct, random.Random())
        fuel = round(sum(tanks.values()) / 100) * 100
        return dict(plan, loads=loads, fuel_planned=fuel, fuel_remaining=fuel), why

    async def preset_post(self, request):
        """Replace a leg's loads with a preset."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        why = await self.run(self._preset, leg, body.get("version"), body.get("name"),
                             self.user(request))
        out = self.payload(leg)
        if why:
            out["notice"] = why
        return web.json_response(out)

    def _rearrange(self, leg, version, mode, by):
        f = self.trip.flight(leg)
        if f["status"] != "draft":
            raise trip_mod.TripError("Reopen the plan for changes first.")
        plan, r = sequence.rearrange(aircraft.for_plan(f["plan"]), f["plan"], mode)
        if plan is None:
            raise trip_mod.TripError("No arrangement found: " + r.lower())
        word = {"fwd": "forward", "aft": "aft"}[mode]
        final = r["final"]
        self._save_plan(leg, version, plan, by, why=[
            f"loads rearranged for a very {word} CG ({final['zfw_pct']:.1f} % MAC)"])
        return (f"Rearranged for a very {word} CG: ZFW CG {final['zfw_pct']:.1f} % MAC "
                f"(limits {final['zfw_limits'][0]:.1f}-{final['zfw_limits'][1]:.1f}); "
                "every load is pinned where it is now -- Undo takes it back.")

    async def rearrange_post(self, request):
        """Rearrange a leg's loads for a very forward or aft CG."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        if body.get("mode") not in sequence.REARRANGE_MODES:
            raise web.HTTPBadRequest(text="mode: fwd or aft")
        notice = await self.run(self._rearrange, leg, body.get("version"), body["mode"],
                                self.user(request))
        out = self.payload(leg)
        out["notice"] = notice
        return web.json_response(out)

    def _status(self, leg, body, by):  # pylint: disable=too-many-branches
        """Finish, reopen, fuel (until loading starts), simulator (simulated aircraft or PSX)."""
        action = body.get("action")
        with self.loader.lock:
            f = self.trip.flight(leg)
            version = body.get("version")
            if action == "simulator":
                return self.app.choose_link(body.get("sim_id") == 1)
            if version is not None and version != f.get("version", 1):
                raise trip_mod.TripError("The plan was changed meanwhile: reloaded.")
            if action == "fuel":
                if f["status"] not in ("draft", "finished"):
                    raise trip_mod.TripError(
                        "The fuel can't be changed here once loading has started.")
                plan = self.trip.clean(dict(f["plan"], fuel_remaining=body.get("fuel_remaining"),
                                            fuel_planned=body.get("fuel_planned")), leg)
                old = f["plan"]
                f["plan"], f["result"] = plan, self.trip.check(plan)
                notice = None
                if f["status"] == "finished" and not f["result"]["ok"]:
                    f["status"] = "draft"
                    notice = "With that fuel the plan no longer checks out: back to planning."
                self.trip.note_changes(leg, by, model.diff(old, plan))
                link = self.app.link
                if getattr(link, "simulated", False) and link.v["refuel_to"] is None:
                    link.v["fuel_kg"] = float(plan["fuel_remaining"])
                    link.apply()
                self.trip.bump(f)
            elif action == "finish":
                if f["status"] != "draft" or not (f["result"] or {}).get("ok"):
                    raise trip_mod.TripError(
                        "The plan doesn't check out yet: fix its problems first.")
                f["status"] = "finished"
                self.trip.note_changes(leg, by, ["plan finished"])
                self.trip.bump(f)
                notice = None
            elif action == "reopen":
                if f["status"] != "finished":
                    raise trip_mod.TripError("Only a finished plan can be reopened.")
                f["status"] = "draft"
                self.trip.note_changes(leg, by, ["plan reopened"])
                self.trip.bump(f)
                notice = None
            else:
                raise trip_mod.TripError("unknown action")
        if action == "fuel":
            self.loader.sync_trip(leg, by)
        self.trip.save()
        return notice

    async def status_post(self, request):
        """Change a leg's status, fuel or the aircraft loaded."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        notice = await self.run(self._status, leg, body, self.user(request))
        out = self.payload(leg)
        if notice:
            out["notice"] = notice
        return web.json_response(out)

    # -- loading -----------------------------------------------------------------------------

    def _loading(self, leg, body, by):
        action = body.get("action")
        f = self.trip.flight(leg)
        speed = body.get("speed")
        speed = speed if isinstance(speed, int) and not isinstance(speed, bool) else None
        if action in ("start", "already_loaded"):
            if body.get("version") is not None and body.get("version") != f.get("version", 1):
                raise trip_mod.TripError("The plan was changed meanwhile: reloaded.")
            teams = body.get("teams")
            teams = teams if isinstance(teams, int) and not isinstance(teams, bool) else None
            if action == "start":
                self.loader.start(leg, by, speed or 1, teams, auto=bool(body.get("auto")),
                                  crew=body.get("crew"), trouble=body.get("trouble"))
            else:
                self.loader.mark_loaded(leg, by, speed or 1, teams)
            return
        ids = body.get("ids") or []
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > 60:
            raise trip_mod.TripError("ids: a list of load ids")
        value = speed
        if action == "fuel":
            try:
                value = round(model._num(  # pylint: disable=protected-access
                    body.get("kg"), 0, 200000, "planned fuel"))
            except model.LoadError as e:
                raise trip_mod.TripError(str(e)) from e
        elif action == "teams":
            value = body.get("teams") if isinstance(body.get("teams"), int) else None
        elif action in ("auto", "then_load"):
            value = 1 if body.get("on") else 0
        self.loader.act(leg, action, by, ids, value)

    async def loading_post(self, request):
        """Start, mark loaded or act on a leg's loading."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        await self.run(self._loading, leg, body, self.user(request))
        return web.json_response(self.payload(leg))

    async def virtual_post(self, request):
        """Set the simulated aircraft's switches, fuel truck, flight and a ZFW like BACARS."""
        self.need_writer()
        leg = self.leg_of(request)
        link = self.app.link
        if not getattr(link, "simulated", False):
            raise web.HTTPConflict(text="The Trip loads PSX, not the simulated aircraft.")
        body = await self.body(request)
        action = body.get("action")
        if action not in ("ext_on", "ext_off", "apu_start", "apu_stop", "gen_on", "gen_off",
                          "refuel", "refuel_stop",
                          "aft_cg", "fly", "brake_on", "brake_off", "engines_off", "engines_on",
                          "beacon_off", "beacon_on", "zfw"):
            raise web.HTTPBadRequest(text="unknown action")
        kg = pct = None
        try:
            # pylint: disable=protected-access
            if action == "zfw":
                ac = aircraft.load()
                kg = model._num(body.get("kg"), ac.dow_kg, ac.mzfw + 30000, "ZFW")
                pct = model._num(body.get("pct"), 0, 45, "ZFW CG")
            elif action == "refuel" or (action == "fly" and body.get("kg") is not None):
                kg = model._num(body.get("kg"), 0, 200000, "fuel")
            # pylint: enable=protected-access
        except model.LoadError as e:
            raise web.HTTPBadRequest(text=str(e)) from e
        with self.loader.lock:
            link.control(action, kg, pct)
            self.trip.data["virtual"] = link.saved()
            self.trip.changed()
        return web.json_response(self.payload(leg))

    async def aircraft_post(self, request):
        """Change the Trip's aircraft: tail number and weights."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        await self.run(self._set_aircraft, body, self.user(request))
        return web.json_response(self.payload(leg))

    async def trip_aircraft(self, request):
        """Change the Trip's aircraft from the Trip page's form."""
        self.need_writer()
        form = await request.post()
        d = {k: str(form[k]).strip() for k in trip_mod.AIRCRAFT_FIELDS
             if str(form.get(k) or "").strip()}
        # (a refusal: 409, its reason)
        await self.run(self._set_aircraft, d, self.user(request))
        raise web.HTTPFound(self.root + "/trip")

    def _set_aircraft(self, body, by):
        """Set the aircraft (a leg's page or the Trip page); return the legs back to draft."""
        with self.loader.lock:
            back = self.trip.set_aircraft(
                {k: body[k] for k in trip_mod.AIRCRAFT_FIELDS if k in body})
            if getattr(self.app.virtual_link, "tail", None) is not None:
                self.app.virtual_link.tail = self.trip.data["aircraft"]["tail"]
                self.app.virtual_link.apply()
        self.loader.sync_trip(1, by)
        self.trip.save()
        return back

    async def printer_post(self, request):
        """Set which message kinds the printer leaves out."""
        self.need_writer()
        leg = self.leg_of(request)
        body = await self.body(request)
        off = body.get("off")
        if not isinstance(off, list) or not all(k in loader_mod.PRINTER_KINDS for k in off):
            raise web.HTTPBadRequest(text="off: a list of message kinds")
        self.trip.data["printer_off"] = sorted(set(off))
        self.trip.changed(now=True)
        p = self.payload(leg)["printer"]
        return web.json_response(p)

    # -- paperwork ---------------------------------------------------------------------------

    def _row(self, request):
        leg = self.leg_of(request)
        if request.match_info.get("id") not in (None, str(leg)):
            raise web.HTTPNotFound()
        f = self.trip.flight(leg)
        return dict(f, id=leg, updated_at=self.trip.data.get("saved_at") or "", sim_id=1)

    def _tail(self):
        return self.app.link.state.tail_number or self.trip.data["aircraft"]["tail"]

    async def lir(self, request):
        """Serve a leg's LIR page."""
        row = self._row(request)
        if not row["result"]:
            raise web.HTTPNotFound()
        return self.render("cargo_lir.html", self.lir_context(row))

    def lir_context(self, row):  # pylint: disable=too-many-locals
        """Everything the LIR page shows (Flight Centre's lir_context)."""
        ac = aircraft.for_plan(row["plan"])
        plan, res = row["plan"], row["result"]
        by = {ld["id"]: ld for ld in plan["loads"]}
        at = {}
        for i, c in (res.get("placed") or {}).items():
            label = "+".join(c["positions"])
            for p in c["positions"]:
                at[p] = {"load": by[i], "label": label, "kg": c["per_pos_kg"],
                         "first": p == c["positions"][0]}
        decks = {d: ac.layout()["decks"][d] for d in ("main", "FWD", "AFT", "BULK")}
        totals = {"main": 0, "FWD": 0, "AFT": 0, "BULK": 0}
        for i, c in (res.get("placed") or {}).items():
            totals[c["deck"]] += by[i]["kg"]
        commodities = {}
        for ld in plan["loads"]:
            commodities[ld["code"]] = commodities.get(ld["code"], 0) + ld["kg"]
        dg = {}
        for ld in plan["loads"]:
            if ld.get("dg"):
                g = dg.setdefault(ld["dg"], {"dg": ld["dg"], "loads": [], "kg": 0})
                g["loads"].append(ld)
                g["kg"] += ld["kg"]
        special = {}
        for ld in plan["loads"]:
            what = SPECIAL.get("OUT" if ld["uld"] == "OUT" else ld["code"])
            if what:
                special.setdefault(what, []).append(ld)
        jack = loading.nose_jack(plan, res)
        if jack:
            special["NOSE GEAR JACK under the axle before loading "
                    "(over 50,000 lb through the nose door)"] = [by[i] for i in jack]
        order = res.get("order") or []
        priority = [(ld, (res.get("placed") or {}).get(ld["id"], {}).get("positions", []))
                    for ld in plan["loads"]
                    if model.late(ld) and ld["id"] in (res.get("placed") or {})]
        priority.sort(key=lambda x: order.index(x[0]["id"]) if x[0]["id"] in order else 0)
        st = row.get("loading")
        unit = aircraft.unit_of(plan, self.app.link.state)
        stops = model.plan_stops(plan)
        return {"report": _report(ac, plan, res, st) if st else None,
                "done_at": time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(st["done_wall"]))
                if st and st.get("done_wall") else None,
                "loading_st": st, "climate": res.get("climate") or climate.requirements(plan, res),
                "unit": unit, "w": lambda kg: aircraft.in_unit(kg or 0, unit),
                "sim_name": f"Leg {row['id']:d}", "row": row, "plan": plan, "res": res,
                "at": at, "decks": decks,
                "order": order, "totals": totals,
                "commodities": sorted(commodities.items(), key=lambda kv: -kv[1]),
                "dg": list(dg.values()), "special": sorted(special.items()), "by": by,
                "priority": priority,
                "tail": self._tail(), "doors": res.get("doors") or {}, "mzfw": ac.mzfw,
                "stops": stops,
                "multi": len(stops) > 2 and any(isinstance(ld.get("dest"), int)
                                                for ld in plan["loads"]),
                "dest_of": {ld["id"]: model.stop_label(plan, model.stop_rank(plan)[ld["id"]])
                            for ld in plan["loads"]}}

    def loadsheet_context(self, row):  # pylint: disable=too-many-locals
        """Return what the final loadsheet shows (Flight Centre's loadsheet_context)."""
        ac = aircraft.for_plan(row["plan"])
        plan, res, st = row["plan"], row["result"], row["loading"]
        unit = aircraft.unit_of(plan, self.app.link.state)
        ctx = {"sim_name": f"Leg {row['id']:d}", "row": row, "plan": plan,
               "issued": loader_mod.loadsheet_issued(row, st),
               "st": st, "unit": unit, "w": lambda kg: aircraft.in_unit(kg or 0, unit),
               "tail": self._tail()}
        if not st:
            return ctx
        rep = _report(ac, plan, res, st)
        items = loading._items(res, plan)  # pylint: disable=protected-access
        by = {ld["id"]: ld for ld in plan["loads"]}
        cargo = loading._cargo(st, items)  # pylint: disable=protected-access
        zw, za = balance.weigh(ac, cargo, 0)
        fuel = st.get("sheet_fuel", plan["fuel_planned"])
        tw, ta = balance.weigh_psx(ac, cargo, fuel, st.get("sheet_tanks"))
        decks = {"main": 0, "FWD": 0, "AFT": 0, "BULK": 0}
        for i in rep["aboard"]:
            decks[res["placed"][i]["deck"]] += rep["kg"][i]
        dg = {}
        for i in rep["aboard"]:
            if by[i].get("dg"):
                dg.setdefault(by[i]["dg"], []).append(i)
        sheet = st.get("sheet") or {"edition": 1}
        base = aircraft.load()
        sup = int(plan.get("suprnmry") or 0)
        ctx.update(rep=rep, payload=round(zw - ac.dow_kg) + sup * aircraft.SUPRNMRY_KG,
                   dow=plan.get("dow_kg") or base.dow_kg,
                   dow_pct=round(base.pct_mac(base.dow_arm), 1), suprnmry=sup,
                   suprnmry_kg=sup * aircraft.SUPRNMRY_KG,
                   zfw=round(zw), mzfw=ac.mzfw, zfw_pct=round(ac.pct_mac(za), 1),
                   zfw_lim=[round(x, 1) for x in balance.limits(ac, "zfw", zw)], fuel=fuel,
                   tow=round(tw), mtow=ac.mtow, tow_pct=round(ac.pct_mac(ta), 1),
                   tow_lim=[round(x, 1) for x in balance.limits(ac, "tow", tw)],
                   stab=loading.stab_trim_units(ac.pct_mac(ta), tw), decks=decks,
                   uld_count=len(rep["aboard"]), dg=dg,
                   lmc=st.get("lmc", []), sheet=sheet,
                   accepted_at=time.strftime("%H:%MZ", time.gmtime(sheet["accepted_at"]))
                   if sheet.get("accepted_at") else None,
                   done_at=time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(st["done_wall"]))
                   if st.get("done_wall") else None,
                   first_off=[i for i in rep["aboard"] if model.late(by[i])],
                   by_dest=loading.by_destination(plan, st),
                   nose_jack=loading.nose_jack(plan, res, st),
                   tow_over=tw > ac.mtow, tow_env=balance.envelope_check(ac, "tow", tw, ta),
                   cautions=[c for c in (balance.near_limit(ac, "zfw", zw, za),
                                         balance.near_limit(ac, "tow", tw, ta)) if c])
        return ctx

    async def loadsheet(self, request):
        """Serve a leg's loadsheet page."""
        row = self._row(request)
        ctx = self.loadsheet_context(row)
        ctx["may_accept"] = (ctx["issued"] and not self.app.readonly() and
                             not ctx.get("sheet", {}).get("accepted_by"))
        ctx["accept_path"] = request.path + "/accept"
        return self.render("cargo_loadsheet.html", ctx)

    async def loadsheet_accept(self, request):
        """Accept a leg's loadsheet and go back to it."""
        self.need_writer()
        row = self._row(request)
        await self.run(self.loader.accept_sheet, row["id"], self.user(request))
        raise web.HTTPFound(request.path.rsplit("/", 1)[0])

    async def unload_report(self, request):
        """Serve a leg's unloading report."""
        row = self._row(request)
        st = row.get("loading") or {}
        u = st.get("unload_st")
        if not u:
            raise web.HTTPNotFound()
        by = {ld["id"]: ld for ld in row["plan"]["loads"]}
        off = [dict(x, ld=by[x["id"]], kg=u["kg"].get(x["id"], by[x["id"]]["kg"]),
                    minute=round(x["t"] / 60),
                    positions="+".join(row["result"]["placed"][x["id"]]["positions"]))
               for x in u["off"]]
        dg = {}
        for x in off:
            if x["ld"].get("dg"):
                dg.setdefault(x["ld"]["dg"], []).append(x["id"])
        return self.render("cargo_unload.html", {
            "sim_name": f"Leg {row['id']:d}", "row": row, "plan": row["plan"], "u": u,
            "off": off, "dg": dg,
            "still": [i for i in u["order"] if i in u["aboard"]],
            "arrival": st.get("arrival") or {},
            "started": time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(u["started_wall"]))
            if u.get("started_wall") else None,
            "done": time.strftime("%H:%MZ", time.gmtime(u["done_wall"]))
            if u.get("done_wall") else None,
            "tail": self._tail()})

    async def log_download(self, request):
        """Everything about one leg's loading and unloading as one JSON file (for bug reports)."""
        row = self._row(request)
        data = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "leg": row["id"],
                "trip": self.trip.data["trip"], "aircraft": self.trip.data["aircraft"],
                "status": row["status"],
                "version": self.app.version, "plan": row["plan"], "result": row["result"],
                "loading": row.get("loading"),
                "view": self.loader.live_view(row["id"]), "events": row["events"],
                "changes": row["changes"],
                # (Mats 2026-11-29) and everything around it: the whole Trip (every leg: what
                # came aboard before, what goes on after), PSX, the simulated aircraft, the
                # cluster, the log
                "whole_trip": self.trip.data, **self.app.debug_info()}
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        name = f"frankencargo-debug-{'-'.join(self.trip.route)}-leg{row['id']:d}-{stamp}.json"
        return web.Response(text=json.dumps(data, indent=1, default=str),
                            content_type="application/json",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
