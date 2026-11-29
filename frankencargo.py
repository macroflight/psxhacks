#!/usr/bin/env python3
"""frankencargo: 747-400F cargo planning and loading for PSX (Flight Centre's Cargo as an addon).

A Trip (one aircraft, one or more legs) is planned on a local web page, then loaded and
unloaded with the ground crew's hiccups and decisions -- on the simulated aircraft, or on
PSX, whose ZFW, CG and cargo doors then follow. The Trip is kept in a working file (--trip)
and can be saved to and loaded from other files on the Trip page.

See docs/frankencargo.md.
"""
import argparse
import asyncio
import copy
import json
import logging
import os
import sys
import time

from aiohttp import web

import aiohttp

from frankencargo import cluster, links, standby, trip as trip_mod
from frankencargo.engine import aircraft, virtual  # pylint: disable=no-name-in-module
from frankencargo.loader import Loader
from psxhacks_version import get_version

VERSION = get_version("frankencargo", __file__)
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "frankencargo")
LOG_DIR = os.path.join(CACHE_DIR, "logs")
LOG_KEEP = 10
TICK_S = 1.0
ALIVE_LOG_S = 600.0


def setup_logging(debug, log_dir):
    """Console and a log file per run in log_dir, both UTC (LOG_KEEP kept)."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    console = logging.StreamHandler()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%SZ")
    fmt.converter = time.gmtime
    console.setFormatter(fmt)
    root.addHandler(console)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    try:
        os.makedirs(log_dir, exist_ok=True)
        old = sorted(f for f in os.listdir(log_dir)
                     if f.startswith("frankencargo_") and f.endswith(".log"))
        for name in old[:max(0, len(old) - LOG_KEEP + 1)]:
            os.remove(os.path.join(log_dir, name))
        path = os.path.join(log_dir,
                            time.strftime("frankencargo_%Y%m%dT%H%M%SZ.log", time.gmtime()))
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError as exc:
        logging.warning("No log file in %s: %s", log_dir, exc)
        return None
    ffmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%d %H:%M:%SZ")
    ffmt.converter = time.gmtime
    handler.setFormatter(ffmt)
    root.addHandler(handler)
    logging.info("Logging to %s (times UTC)", path)
    return path


class App:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """One frankencargo: its Trip, loader, aircraft links and role."""

    def __init__(self, args):
        """Open the working Trip and set up the loader and the aircraft links."""
        self.args = args
        # --name, else our sim's name once our frankenrouter has told us (YOUAREON), else CREW
        self.name = args.name or "CREW"
        self.version = VERSION
        self.trip_lock = self.lock_trip(args.trip)
        self.uuid_path = None
        self.trip = self._open_trip(args.trip)
        self.slot = standby.Slot(os.path.splitext(os.path.abspath(args.trip))[0] + ".standby.json")
        self.virtual_link = links.VirtualLink(self.trip.data.get("virtual"),
                                              self.trip.data["aircraft"]["tail"])
        self.psx_link = None
        if not args.no_psx:
            from frankencargo.psxlink import PsxLink  # pylint: disable=import-outside-toplevel
            self.psx_link = PsxLink(args.psx_host, args.psx_port, args.name, VERSION)
        if self.trip.data.pop("new_here", False):
            # (Mats 2026-11-29) a new Trip loads PSX when frankencargo talks to it; it connects in
            # a moment
            self.trip.data["simulated"] = self.psx_link is None
        self.link = self.virtual_link
        if not self.trip.data.get("simulated", True) and self.psx_link is not None:
            self.link = self.psx_link
        self.loader = Loader(self.trip, self.link)
        standalone = args.standalone or self.psx_link is None
        self.node = cluster.Node(self, self._uuid(args.trip), standalone=standalone)
        if self.psx_link is not None:
            self.psx_link.addon_handlers.append(self.node.received)
            if not args.name:
                self.psx_link.sim_name_handlers.append(self._sim_named)
        self.role_was = self.node.role
        self.set_role(self.node.role, quiet=True)
        if self.node.role == "unknown":
            logging.info("Election in progress: listening for other frankencargos for up to "
                         "%d s before taking a role (its web pages say so meanwhile)",
                         cluster.ELECTION_S)
        self.session = None             # aiohttp client session: the active one carries out actions

    def _sim_named(self, name):
        """Take our sim's name (from our frankenrouter) as this frankencargo's name."""
        self.name = name
        logging.info("This frankencargo's name: %s (its sim's)", name)

    def _uuid(self, trip_path):
        """Return this frankencargo's uuid, kept in <trip>.uuid (the same after a restart)."""
        self.uuid_path = os.path.abspath(trip_path) + ".uuid"
        try:
            with open(self.uuid_path, encoding="utf-8") as f:
                me = f.read().strip()
            cluster.uuid.UUID(me)
            return me
        except (OSError, ValueError):
            me = cluster.new_uuid()
            self.uuid_changed(me)
            return me

    def uuid_changed(self, me):
        """Keep our (new) uuid in <trip>.uuid."""
        try:
            os.makedirs(os.path.dirname(self.uuid_path), exist_ok=True)
            with open(self.uuid_path, "w", encoding="utf-8") as f:
                f.write(me + "\n")
        except OSError as e:
            logging.error("Couldn't save our id in %s: %s", self.uuid_path, e)

    @staticmethod
    def lock_trip(trip_path):
        """Hold <trip>.lock for this process's lifetime; exit if another frankencargo holds it.

        Two frankencargos on one Trip file would overwrite each other's Trip (and once shared a
        uuid: both ran the cargo).
        """
        path = os.path.abspath(trip_path) + ".lock"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        f = open(path, "a+", encoding="utf-8")  # pylint: disable=consider-using-with
        try:
            if sys.platform == "win32":
                import msvcrt  # pylint: disable=import-outside-toplevel,import-error
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl  # pylint: disable=import-outside-toplevel,import-error
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            sys.exit(f"frankencargo: another frankencargo already uses the Trip file {trip_path}. "
                     "Give each one its own (--trip), e.g. when two run on one computer.")
        return f

    @staticmethod
    def _open_trip(path):
        """Return the working copy, or a new one-leg Trip.

        A new one if there's none (or it can't be read: then it is kept aside).
        """
        if os.path.exists(path):
            try:
                t = trip_mod.Trip.load(path)
                # checked on a deep copy: from_file_data takes a loading under way back to its
                # finished plan (for a Trip loaded from a user's file); the working copy's loading
                # is resumed, not reset (a restart mid-loading had to be cleared to load again)
                trip_mod.from_file_data(copy.deepcopy(t.data))
                for f in t.flights:         # (aborted legs, before the fix: finished again)
                    if f["status"] == "aborted" and not f.get("completed_at"):
                        f["status"], f["loading"] = "finished", None
                        t.changed()
                logging.info("Trip %s from %s (state %d)", "-".join(t.route), path, t.seq)
                return t
            except (OSError, ValueError, trip_mod.TripError) as e:
                bad = path + time.strftime(".unreadable-%Y%m%dT%H%M%SZ", time.gmtime())
                logging.error("The Trip in %s can't be read (%s): kept as %s, starting a new one",
                              path, e, bad)
                os.replace(path, bad)
        t = trip_mod.Trip(trip_mod.new_trip(["ESSA", "EHAM"], description="A new trip"), path)
        t.data["new_here"] = True       # (App picks its aircraft: PSX unless --no-psx)
        t.changed(now=True)
        logging.info("New Trip in %s", path)
        return t

    # -- what the web UI asks ----------------------------------------------------------------

    def role(self):
        """Return the role: standalone, or in a shared cockpit unknown, active or passive."""
        return self.node.role

    def role_text(self):
        """Return the version, name and role, for the web UI."""
        extra = {"active": ": runs the cargo", "passive": ": follows the active frankencargo",
                 "unknown": ": election in progress", "standalone": ""}[self.role()]
        return f"frankencargo {VERSION} ({self.name}, {self.role()}{extra})"

    def readonly(self):
        """Return why the Trip can't be changed from this frankencargo's page now, or None."""
        role = self.role()
        if role == "unknown":
            return "Election in progress: wait a minute."
        if role == "passive" and self.node.election.active_peer() is None:
            return "No active frankencargo heard on the network: changes have to wait for one."
        return None

    def set_role(self, role, quiet=False):
        """Take on a role: the active (or standalone) one runs the loader and writes to PSX."""
        if not quiet:
            self._log_role(self.role_was, role)
            self.node.hello()
        self.role_was = role
        writer = role in ("active", "standalone")
        if self.psx_link is not None:
            self.psx_link.writer = writer
            self.psx_link._refresh()  # pylint: disable=protected-access
        if role == "active" and not quiet:
            # resume from the Trip we hold (the highest seq we have: our own file or the last we
            # followed)
            with self.loader.lock:
                self.trip.path = self.args.trip
                self._use_link_of_trip()
                self.loader.resume()
                self.trip.changed(now=True)
            self.node.state_asked = True
        if role == "passive":
            with self.loader.lock:
                self.loader.live = self.loader.watch = None

    def _log_role(self, old, new):
        """Log a role change in words: the election's outcome, a takeover or giving way."""
        e = self.node.election
        peer = e.active_peer()
        other = (e.peers.get(peer) or {}).get("name") or (peer or "")[:8]
        if old == "unknown":
            if new == "passive":
                logging.info("Election over: this frankencargo is PASSIVE, %s runs the cargo",
                             other)
            else:
                logging.info("Election over: this frankencargo is ACTIVE and runs the cargo "
                             "(no other one is running it)")
        elif old == "passive" and new == "active":
            logging.warning("No active frankencargo heard for a minute: this one takes over, "
                            "ACTIVE")
        elif old == "active" and new == "passive":
            logging.info("Another frankencargo (%s) also runs the cargo: this one gives way, "
                         "PASSIVE", other)
        else:
            logging.info("This frankencargo is now %s", new.upper())

    def _use_link_of_trip(self):
        self.link = self.virtual_link
        if not self.trip.data.get("simulated", True) and self.psx_link is not None:
            self.link = self.psx_link
        self.loader.link = self.link
        if self.trip.data.get("virtual"):
            self.virtual_link.v = self.trip.data["virtual"]["v"]
            self.virtual_link.v["t"] = time.time()
        self.virtual_link.tail = self.trip.data["aircraft"]["tail"]
        self.virtual_link.apply()

    def follow(self, kind, body):
        """(passive) Follow the active one's STATE or DELTA with our copy of the Trip (saved)."""
        with self.loader.lock:
            if kind == "STATE":
                data = cluster.apply_state(body)
                self.trip = trip_mod.Trip(data, self.args.trip)
                self.loader.trip = self.trip
                self.node.need_state = False
            elif self.node.need_state or not cluster.apply_delta(self.trip.data, body):
                self.node.need_state = True
                return
            for f in self.trip.flights:
                f["_rx"] = time.time()
            self._use_link_of_trip()
            self.trip.dirty = True
        self.trip.save_due()

    def adopt(self, body):
        """(active) Carry on from a newer Trip a passive one sent: resumed like our own."""
        with self.loader.lock:
            data = cluster.apply_state(body)
            data.pop("_received", None)
            self.trip = trip_mod.Trip(data, self.args.trip)
            self.loader.trip = self.trip
            self._use_link_of_trip()
            self.loader.resume()
            self.trip.changed(now=True)

    def carry_out(self, who, action):
        """(active) A passive one's action: done through our own web UI, then a RESULT."""
        asyncio.get_running_loop().create_task(self._carry_out(who, action))

    async def _carry_out(self, who, action):  # pylint: disable=too-many-locals,too-many-branches
        aid = str(action.get("id") or "")
        path = str(action.get("path") or "")
        if not path.startswith(("/leg/", "/trip/")):
            self.node.result(aid, False, "not an action")
            return
        host = "127.0.0.1" if self.args.web_host in ("0.0.0.0", "") else self.args.web_host
        url = f"http://{host}:{self.args.web_port}{path}"
        headers = {"X-Frankencargo-User": str(action.get("by") or "CREW")[:20]}
        if self.session is None:
            self.session = aiohttp.ClientSession()
        try:
            if "form" in action:
                form = aiohttp.FormData()
                for k, v in (action.get("form") or {}).items():
                    if k == "file":
                        form.add_field("file", str(v).encode("utf-8"), filename="trip.json")
                    else:
                        form.add_field(k, str(v))
                kw = {"data": form}
            else:
                kw = {"json": action.get("json") or {}}
            async with self.session.post(url, headers=headers, allow_redirects=False, **kw) as r:
                text = await r.text()
                if r.status in (301, 302, 303):
                    self.node.result(aid, True, extra={"location": r.headers.get("Location", "/")})
                elif r.status == 200:
                    extra = {}
                    if r.content_type == "application/json":
                        notice = (await r.json()).get("notice")
                        if notice:
                            extra["notice"] = notice
                    self.node.result(aid, True, extra=extra)
                else:
                    self.node.result(aid, False, text[:500] or r.reason)
        except aiohttp.ClientError as e:
            self.node.result(aid, False, f"the active frankencargo couldn't do it: {e}")
        logging.info("Action from %s (%s): %s", who[:8], action.get("by"), path)

    def choose_link(self, simulated):
        """Load the simulated aircraft (True) or PSX (False).

        Not while loading or with cargo aboard.
        """
        if self.trip.busy():
            raise trip_mod.TripError("Not while loading or with cargo aboard.")
        if not simulated and self.psx_link is None:
            raise trip_mod.TripError(
                "frankencargo isn't connected to PSX (start it with --psx-host/--psx-port).")
        self.link = self.virtual_link if simulated else self.psx_link
        self.loader.link = self.link
        self.trip.data["simulated"] = bool(simulated)
        self.trip.changed(now=True)

    def new_trip_simulated(self):
        """Return True if a new Trip should load the simulated aircraft: PSX when connected to it.

        (Mats 2026-11-29: a new Trip on the slave sim started on the simulated aircraft, and its
        loading waited for the simulated aircraft's ground power while PSX had it.)
        """
        return not (self.psx_link is not None and self.psx_link.state.connected)

    # -- the standby slot: a Trip from Flight Centre, waiting (Mats 2026-11-29) ----------------

    def standby(self):
        """Return the standby slot's Trip ({id, by, title, received_at, trip}), or None."""
        return self.slot.get()

    def standby_received(self, body):
        """Keep an uploaded Trip in the standby slot. Return (ok, error)."""
        return self.slot.receive(body)

    def standby_discard(self):
        """Empty the standby slot."""
        self.slot.discard()

    def standby_activate(self, force=False):
        """Make the standby Trip the active one, as a new Trip (warnings, a kept copy).

        Return the kept copy's path, or None.
        """
        by = (self.slot.get() or {}).get("by") or "?"
        new = self.slot.trip()
        new["simulated"] = self.new_trip_simulated()    # (PSX when connected, like a new Trip)
        kept = self.replace_trip(new, force)
        self.slot.discard()
        logging.info("The standby Trip from %s is now the active Trip", by)
        return kept

    def debug_info(self, log_lines=3000):
        """Return what a bug report needs beyond the Trip (Mats 2026-11-29).

        PSX's and the simulated aircraft's state, this frankencargo's role and the others heard,
        and the end of its log.
        """
        s = self.psx_link.state if self.psx_link is not None else None
        psx = None if s is None else {
            "host": self.args.psx_host, "port": self.args.psx_port,
            "sim_name": self.psx_link.sim_name,
            **{k: getattr(s, k, None) for k in (
                "connected", "tail_number", "is_freighter", "cargo_loading_allowed",
                "cargo_power_ok", "cargo_power_text", "cargo_doors", "zfw_kg", "gross_weight_kg",
                "cg_pct_mac", "fuel_kg", "weight_unit", "on_ground", "parking_brake",
                "engines_running", "beacon_on")}}
        lines = []
        path = getattr(self.args, "log_path", None)
        if path:
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().splitlines()[-log_lines:]
            except OSError as e:
                lines = [f"(log {path} not readable: {e})"]
        return {"frankencargo": {"version": VERSION, "name": self.name, "role": self.role(),
                                 "uuid": self.node.me, "standalone": self.node.standalone,
                                 "peers": self.node.election.peers,
                                 "aircraft_in_use": "simulated" if self.link is self.virtual_link
                                 else "psx", "args": {k: v for k, v in vars(self.args).items()
                                                      if isinstance(v, (str, int, float, bool))}},
                "psx": psx,
                "simulated_aircraft": {"v": self.virtual_link.v, "tail": self.virtual_link.tail},
                "log_file": path, "log_tail": lines}

    def keep_copy(self):
        """Keep a copy of the Trip in saved/ beside the working file, under a descriptive name.

        Return its path (None if it couldn't be written).
        """
        folder = os.path.join(os.path.dirname(os.path.abspath(self.args.trip)), "saved")
        path = os.path.join(folder, self.trip.file_name())
        try:
            os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.trip.export(), f, indent=1)
        except OSError as e:
            logging.error("Couldn't keep a copy of the Trip in %s: %s", path, e)
            return None
        logging.info("Trip kept as %s", path)
        return path

    def replace_trip(self, data, force=False):
        """Put a new Trip (new, or loaded from a file) in place of this one, same working file.

        force: even while a leg is loading or has cargo aboard -- the loading stops, the cargo
        aboard is forgotten (the simulated aircraft starts empty; PSX's weights are the crew's),
        and the old Trip is kept in saved/ first. Return that copy's path, or None.
        """
        kept = None
        with self.loader.lock:
            busy = self.trip.busy_text()
            if busy and not force:
                raise trip_mod.TripError(
                    f"{busy[0].upper()}{busy[1:]}: start anyway to replace it.")
            if busy or not self.trip.data["trip"].get("completed_at"):
                kept = self.keep_copy()
            if busy:
                logging.warning("Trip replaced while %s: that loading is stopped", busy)
                self.loader.live = self.loader.watch = None
                fuel = self.virtual_link.v.get("fuel_kg", 0.0)
                self.virtual_link.v = virtual.new(aircraft.load(), fuel, time.time())
            data["seq"] = self.trip.seq + 1             # (newer than anything an instance holds)
            new = trip_mod.Trip(data, self.trip.path)
            self.trip = new
            self.loader.trip = new
            self.loader.resume()
            if not new.data.get("simulated", True) and self.psx_link is None:
                new.data["simulated"] = True        # (a file made on a sim with PSX, here without)
            self.link = self.psx_link if not new.data.get("simulated", True) else self.virtual_link
            self.loader.link = self.link            # (it kept the old Trip's aircraft)
            self.virtual_link.tail = new.data["aircraft"]["tail"]
            self.virtual_link.apply()
            new.changed(now=True)
        logging.info("Trip replaced: %s", "-".join(new.route))
        return kept

    # -- running -------------------------------------------------------------------------------

    async def ticker(self):
        """Run the loader once a second, forever (and log that we're alive now and then)."""
        alive = 0.0
        while True:
            t0 = time.time()
            try:
                if self.role() in ("active", "standalone"):
                    await asyncio.to_thread(self.loader.tick, t0)
                else:
                    self.trip.save_due()
                self.node.tick()
            except Exception:  # pylint: disable=broad-exception-caught
                logging.exception("frankencargo tick failed")
            if t0 - alive >= ALIVE_LOG_S:
                alive = t0
                logging.info("frankencargo alive: Trip %s, state %d",
                             "-".join(self.trip.route), self.trip.seq)
            await asyncio.sleep(max(0.1, TICK_S - (time.time() - t0)))

    async def run(self):
        """Start the web UI and run the ticker until stopped."""
        from frankencargo.webui import WebUI  # pylint: disable=import-outside-toplevel
        self.loader.resume()
        ui = WebUI(self)
        self.ui = ui  # pylint: disable=attribute-defined-outside-init
        app = web.Application(client_max_size=4 * 1024 * 1024,
                              middlewares=[ui.election_middleware, self.passive_middleware])
        app.add_routes(ui.routes())
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.args.web_host, self.args.web_port)
        await site.start()
        logging.info("Web UI on http://%s:%d/",
                     "localhost" if self.args.web_host in ("127.0.0.1", "0.0.0.0")
                     else self.args.web_host, self.args.web_port)
        tasks = [asyncio.create_task(self.ticker())]
        if self.psx_link is not None:
            tasks.append(asyncio.create_task(self.psx_link.run()))
        try:
            await asyncio.gather(*tasks)
        finally:
            self.trip.save()
            if self.session is not None:
                await self.session.close()
            await runner.cleanup()

    @web.middleware
    async def passive_middleware(self, request, handler):
        """Send a passive frankencargo's page actions to the active one (and await its answer)."""
        if request.method != "POST" or self.role() != "passive":
            return await handler(request)
        why = self.readonly()
        if why:
            raise web.HTTPConflict(text=why)
        action = {"id": cluster.new_uuid(), "path": request.path,
                  "by": request.headers.get("X-Frankencargo-User") or self.name}
        if request.content_type == "application/json":
            action["json"] = await request.json()
        else:
            form = {}
            for k, v in (await request.post()).items():
                form[k] = v.file.read().decode("utf-8", "replace") if hasattr(v, "file") else str(v)
            action["form"] = form
        try:
            res = await asyncio.wait_for(self.node.forward(action), cluster.ACTION_TIMEOUT_S)
        except asyncio.TimeoutError as e:
            self.node.waiting.pop(action["id"], None)
            raise web.HTTPGatewayTimeout(
                text="The active frankencargo didn't answer within 3 minutes.") from e
        if not res.get("ok"):
            raise web.HTTPConflict(text=res.get("error") or "The active frankencargo refused it.")
        if "location" in res:
            raise web.HTTPFound(res["location"])
        parts = request.path.split("/")
        if len(parts) > 2 and parts[1] == "leg" and parts[2].isdigit():
            out = self.ui.payload(int(parts[2]))
            if request.path.endswith("/printer"):
                return web.json_response(out["printer"])
            if res.get("notice"):
                out["notice"] = res["notice"]
            return web.json_response(out)
        return web.json_response({"ok": True})


def main():
    """Parse the command line and run frankencargo."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0],
                                     formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument("--trip", default=os.path.join(CACHE_DIR, "trip.json"),
                        help="The working copy of the Trip "
                        "(kept up to date while frankencargo runs)")
    parser.add_argument("--web-host", default="127.0.0.1",
                        help="Address the web UI listens on "
                        "(0.0.0.0: every network interface; no login!)")
    parser.add_argument("--web-port", type=int, default=9758, help="Port of the web UI")
    parser.add_argument("--name",
                        help="This frankencargo's name, shown in the log and changes (default: "
                        "its sim's name, from its frankenrouter; CREW without one)")
    parser.add_argument("--psx-host", default="127.0.0.1", help="PSX (or frankenrouter) host")
    parser.add_argument("--psx-port", type=int, default=10747, help="PSX (or frankenrouter) port")
    parser.add_argument("--psx-port-override", type=int, default=None,
                        help="Override --psx-port (used by start_scripts)")
    parser.add_argument("--no-psx", action="store_true",
                        help="No PSX connection: plan and use the simulated aircraft only")
    parser.add_argument("--standalone", action="store_true",
                        help="Run alone: no election, this frankencargo always runs the cargo "
                        "(a shared cockpit needs the default: active/passive)")
    parser.add_argument("--log-dir", default=LOG_DIR, help="Folder for the log files")
    parser.add_argument("--debug", action="store_true", help="Debug logging")
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args()
    args.log_path = setup_logging(args.debug, args.log_dir)
    if args.psx_port_override is not None:
        if args.psx_port_override != args.psx_port and "--psx-port" in sys.argv:
            logging.warning("--psx-port-override %d replaces --psx-port %d", args.psx_port_override,
                            args.psx_port)
        args.psx_port = args.psx_port_override
    logging.info("frankencargo %s starting", VERSION)
    app = App(args)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        app.trip.save()
        logging.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
