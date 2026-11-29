"""frankencargo's link to PSX: what the loader reads from PSX, and its writes.

The writes: ZFW, CG, doors, printer, tail tip.

The same interface as the simulated aircraft (links.VirtualLink): `state` and `send(msg)` with
Flight Centre's messages. The PSX side is frankenpush's cargo logic (fp_cargo.py: which variables
mean what, the writes for a cargo_state, the tail tip's pitch-up), here driven directly:
frankenpush and Flight Centre are no longer involved.

Only the frankencargo that runs the loading writes (`writer` True: standalone or active); a passive
one only reads. The loader runs in worker threads: send() hands its writes to the event loop
(call_soon_threadsafe).
"""
import asyncio
import json
import logging
import time

import fp_cargo
import psx

from frankencargo.links import AircraftState

log = logging.getLogger(__name__)

# frankenrouter's FRDP (router/docs/NOTES.md): SUBSCRIBE, answered with YOUAREON
FRDP_VERSION = "1"

# CfgVariant: 1 Freighter, 3 Freighter ER (0 Combi, 2/4 Passenger)
FREIGHTER_VARIANTS = (1, 3)
INT_VARS = ("TrueZfw", "TrueCg", "EicasGrWt", "Refueling", "DoorComBits", "DoorOpenBits",
            "ParkBrkLev", "LtBeacon", "CfgPinProg", "CfgVariant",
            "OnGround") + fp_cargo.POWER_SOURCES
CUTOFFS = ("FuelCutoff1", "FuelCutoff2", "FuelCutoff3", "FuelCutoff4")
RAW = {"TrueZfw": "true_zfw", "TrueCg": "true_cg", "EicasGrWt": "eicas_grwt",
       "Refueling": "refueling", "DoorComBits": "door_com_bits",
       "DoorOpenBits": "door_open_bits", "ParkBrkLev": "park_brake_lever",
       "LtBeacon": "beacon", "CfgPinProg": "pin_prog"}


class PsxLink:  # pylint: disable=too-many-instance-attributes
    """PSX through its network (a frankenrouter or the main server)."""

    simulated = False

    def __init__(self, host, port, name, version):
        """Set up the link to PSX at host:port (not connected yet)."""
        self.host, self.port = host, port
        self.ident = f"FRANKENCARGO:frankencargo {version}" + (f" ({name})" if name else "")
        self.sim_name = None            # our own sim's name, from our frankenrouter's YOUAREON
        self.sim_name_handlers = []     # callables (name), called when it's first learnt or changes
        self.state = AircraftState()
        self.raw = {"fuel_cutoffs": [None] * 4}
        self.variant = None
        self.tail = None
        self.writer = True              # this frankencargo writes (standalone or active)
        self.loop = None
        self.client = psx.Client()
        self.client.logger = self._psx_log
        self.failed_at = None           # when a failed connection attempt was last logged
        self.client.onConnect = self._on_connect
        self.client.onDisconnect = self._on_disconnect
        self.client.onPause = lambda: None
        self.client.onResume = lambda: None
        self.tip_task = None
        # callables (payload) for addon=FRANKENCARGO:... lines (shared cockpit)
        self.addon_handlers = []
        # subscribed once for the process lifetime (psx.Client survives reconnects: CLAUDE.md)
        for var in INT_VARS:
            self.client.subscribe(var, self._on_int)
        for var in CUTOFFS:
            self.client.subscribe(var, self._on_cutoff)
        self.client.subscribe("FuelQty", self._on_fuelqty)
        self.client.subscribe("CfgRego", self._on_tail)
        self.client.subscribe("PiBaHeAlTas")
        self.client.subscribe("addon", self._on_addon)

    # -- connection ------------------------------------------------------------------------

    def _psx_log(self, msg):
        """psx.py's messages: debug, except failed connections (a warning every 5 minutes).

        Silent retries left a frankencargo on the wrong port looking alive but never
        connected (MACRO 2026-11-29).
        """
        log.debug("psx: %s", msg)
        now = time.time()
        if msg.startswith("Oops") and (self.failed_at is None or now - self.failed_at > 300):
            self.failed_at = now
            log.warning("Can't connect to PSX at %s:%d (retrying every 10 s): is the "
                        "frankenrouter running on that port? (If you run frankencargo without "
                        "PSX, start it with --no-psx to silence this warning.)",
                        self.host, self.port)

    async def run(self):
        """Connect (and reconnect) for ever."""
        log.info("Connecting to PSX at %s:%d", self.host, self.port)
        self.loop = asyncio.get_running_loop()
        await self.client.connect(self.host, self.port)

    def _on_connect(self):
        log.info("Connected to PSX at %s:%d", self.host, self.port)
        self.failed_at = None
        self.client.send("name", self.ident)
        # Ask our frankenrouter who it is (YOUAREON: its simulator_name, sent to us only).
        # A PSX main server ignores it.
        self.client.send("addon", f"FRANKENROUTER:{FRDP_VERSION}:SUBSCRIBE")
        self.state.connected = True
        self._refresh()

    def _on_disconnect(self):
        log.warning("PSX connection lost")
        self.state.connected = False
        self._refresh()

    # -- what PSX says ---------------------------------------------------------------------

    def _on_int(self, key, value):
        try:
            n = int(value)
        except (TypeError, ValueError):
            return
        if key in fp_cargo.POWER_SOURCES:
            self.raw[key] = n
        elif key == "CfgVariant":
            self.variant = n
        elif key == "OnGround":
            self.raw["on_ground"] = n != 0
        else:
            self.raw[RAW[key]] = n
        self._refresh()

    def _on_cutoff(self, key, value):
        try:
            self.raw["fuel_cutoffs"][CUTOFFS.index(key)] = int(value)
        except (TypeError, ValueError):
            return
        self._refresh()

    def _on_fuelqty(self, _key, value):
        self.raw["fuelqty"] = value
        self._refresh()

    def _on_tail(self, _key, value):
        tail = str(value or "").strip()
        if tail:
            self.tail = tail
            self._refresh()

    def _on_addon(self, _key, value):
        value = str(value)
        if value.startswith("FRANKENROUTER:"):
            self._on_frdp(value)
        elif value.startswith("FRANKENCARGO:"):
            for handler in self.addon_handlers:
                try:
                    handler(value[len("FRANKENCARGO:"):])
                except Exception:  # pylint: disable=broad-exception-caught
                    log.exception("frankencargo: an addon message couldn't be handled")

    def _on_frdp(self, value):
        """Pick our sim's name out of our frankenrouter's YOUAREON (other FRDP messages: ignored).

        Only YOUAREON, sent to us alone, says which sim is ours (ROUTERINFO comes from every sim).
        """
        parts = value[len("FRANKENROUTER:"):].split(":", 2)
        if len(parts) < 3 or parts[1] != "YOUAREON":
            return
        try:
            name = str(json.loads(parts[2]).get("simulator_name") or "").strip()
        except (ValueError, AttributeError):
            return
        if name and name != self.sim_name:
            log.info("Our frankenrouter is on the sim %s", name)
            self.sim_name = name
            for handler in self.sim_name_handlers:
                handler(name)

    def _refresh(self):
        """Update the state the loader reads from PSX's values.

        fp_cargo.telemetry: frankenpush's reading of them.
        """
        t = fp_cargo.telemetry(True, self.raw)
        s = self.state
        for k in ("cargo_doors", "cargo_power_ok", "cargo_power_text", "zfw_kg",
                  "gross_weight_kg", "cg_pct_mac", "fuel_kg", "weight_unit", "on_ground",
                  "parking_brake", "engines_running", "beacon_on"):
            setattr(s, k, t.get(k))
        s.cargo_loading_allowed = s.connected and self.writer
        s.cargo_cg_writable = s.cargo_loading_allowed
        s.tail_number = self.tail
        s.is_freighter = None if self.variant is None else self.variant in FREIGHTER_VARIANTS
        s.updated_at = time.time()

    def fuel_total(self):
        """Return the total fuel in kg, or None if unknown."""
        return sum(self.state.fuel_kg.values()) if self.state.fuel_kg else None

    def view(self):
        """Return None: PSX has no floor plan view of its own."""
        return None

    # -- writes ----------------------------------------------------------------------------

    def send(self, msg):
        """Take a message from the loader (any thread): carried out on the event loop."""
        if self.loop is None or not self.state.connected:
            return False
        self.loop.call_soon_threadsafe(self._carry_out, msg)
        return True

    def send_addon(self, payload):
        """Send an addon=FRANKENCARGO:<payload> line to the network (any thread)."""
        if self.loop is not None and self.state.connected:
            self.loop.call_soon_threadsafe(self.client.send, "addon", "FRANKENCARGO:" + payload)

    def _carry_out(self, msg):
        if not self.writer or not self.state.connected:
            return
        kind = msg.get("type")
        if kind == "cargo_state":
            writes, notes = fp_cargo.apply(msg, True, self.raw)
            for note in notes:
                log.info("Cargo: %s", note)
            for name, value in writes:
                log.info("Cargo: %s = %s%s", name, value,
                         f" lb ({value * fp_cargo.LB_KG:.0f} kg)" if name == "TrueZfw" else "")
                # send and cache: PSX and the router never echo our own write back
                self.client.send(name, str(value))
                self.client._set(name, str(value))  # pylint: disable=protected-access
        elif kind == "psx_print":
            text = msg.get("text") or ""
            if text:
                self.client.send("PrinterText", text.replace("\n", "^"))
        elif kind == "tail_tip" and msg.get("active"):
            if self.tip_task is None or self.tip_task.done():
                self.tip_task = asyncio.ensure_future(self._tail_tip())

    def _tip_refusal(self):
        if not self.state.connected:
            return "no PSX connection"
        if self.raw.get("on_ground") is not True:
            return "not on the ground"
        return None

    async def _tail_tip(self):
        """Sit the aircraft on its tail: lift PSX's nose to about 12 deg for a few seconds.

        fp_cargo's pitch-up, ~20 writes a second, then PSX settles back by itself.
        """
        why = self._tip_refusal()
        if why:
            log.info("Tail tip: no pitch-up (%s)", why)
            return
        log.info("Tail tip: lifting the nose to %.1f deg (PSX shows about 12)",
                 fp_cargo.TIP_PITCH_DEG)
        start = self.loop.time()
        while (pitch := fp_cargo.tail_tip_pitch(self.loop.time() - start)) is not None:
            why = self._tip_refusal()
            value = fp_cargo.with_pitch(self.client.get("PiBaHeAlTas"), pitch) if not why else None
            if value is None:
                log.info("Tail tip: stopped (%s)", why or "no PiBaHeAlTas from PSX")
                return
            self.client.send("PiBaHeAlTas", value)
            await asyncio.sleep(fp_cargo.TIP_STEP_S)
        log.info("Tail tip: done, PSX lets the nose down by itself")
