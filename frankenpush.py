# pylint: disable=invalid-name,too-many-lines
"""FrankenPush - PSCC Flight Centre push connector.

Connects to a local PSX main server (or frankenrouter), reads live flight
data, and streams it to a PSCC Flight Centre portal over an authenticated
WebSocket connection.  No inbound port forwarding is needed — the connection
is always initiated outward from your machine to the portal.

If connected to a frankenrouter, also sends addon=FRANKENROUTER:SUBSCRIBE
on that same connection to receive FRDP broadcasts - ROUTERINFO
(connected simulator names) - included in each push update to the
portal. This
requires no extra configuration, and is a no-op (silently ignored) if
connected directly to a PSX main server with no frankenrouter in front
of it - see router/docs/NOTES.md's "FRDP SUBSCRIBE" section.

Setup:
  1. Register a "My sim" on the portal (your portal URL)/mysim
     (choose type "Shared cockpit master sim" if this is a master sim)
  2. Copy the logon code shown on the sim's detail page
  3. Run this addon:
       python frankenpush.py --logon-code <code>
     The logon code is saved to frankenpush_cache.json after first use, so
     subsequent runs can omit --logon-code and will use the cached value.
"""

import argparse
import asyncio
import collections
import datetime
import inspect
import json
import logging
import math
import os
import pathlib
import sys
import time
import traceback
import unicodedata
from typing import Optional

import aiohttp

import fp_cargo
import fp_formation
import psx
from psxhacks_version import get_version

__MYNAME__ = 'frankenpush'
__MY_CLIENT_ID__ = 'PUSH'
__MY_DISPLAY_NAME__ = 'FrankenPush'
__MY_DESCRIPTION__ = 'PSCC Flight Centre push connector'
__version__ = get_version("frankenpush", __file__)

_FRDP_VERSION = '1'

# ROUTERINFO is sent every 10 s by frankenrouter; expire entries unseen for 2× that.
_ROUTERINFO_MAX_AGE = 20.0

# Increment this whenever the push protocol changes in a way that is not
# backward-compatible with the version of push_manager.py on the portal.
# The portal will reject connections whose version does not match.
PUSH_PROTOCOL_VERSION = 1

# Logon code cache — written next to this script so the user doesn't have to
# re-enter the code on every run.
_CACHE_FILE = pathlib.Path.home() / '.frankenpush_cache.json'

# AFDS (Qs434) FMA mode number → display name. Mirrors variables.py AFDS_MODE_NAMES.
_AFDS_MODE_NAMES = {
    -29: '', 0: '', 1: 'ATT', 2: 'HDG HOLD', 3: 'HDG SEL', 4: 'LNAV',
    5: 'LOC', 6: 'ROLLOUT', 7: 'TO/GA', 8: 'TO/GA', 9: 'ALT',
    10: 'FLARE', 11: 'FLCH SPD', 12: 'G/S', 13: 'V/S', 14: 'VNAV ALT',
    15: 'VNAV PTH', 16: 'VNAV SPD', 17: 'VNAV', 18: 'IDLE', 19: 'SPD',
    20: 'THR', 21: 'THR HOLD', 22: 'THR REF', 23: 'NO AUTOLAND',
    24: 'LAND 2', 25: 'LAND 3', 26: 'CMD', 27: 'F/D', 28: 'TEST',
    29: 'VNAV FAIL', 30: 'VNAV OFF',
}


def _afds_mode_name(raw):
    """Return display name for an AFDS mode integer (handles negative pitchFault values)."""
    n = int(raw)
    return _AFDS_MODE_NAMES.get(n, _AFDS_MODE_NAMES.get(abs(n), str(n)))


def _parse_afds_fma(value):
    """Return (thr, roll, pitch, roll_armed, pitch_armed) strings from Qs434, or None."""
    try:
        f = value.split(';')
        return (_afds_mode_name(f[0]), _afds_mode_name(f[1]), _afds_mode_name(f[2]),
                _afds_mode_name(f[3]), _afds_mode_name(f[4]))
    except (ValueError, IndexError):
        return None


def _read_cache():
    """Return the logon code cache: {"portals": {portal URL: code}, "logon_code": legacy}."""
    try:
        cache = json.loads(_CACHE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return cache if isinstance(cache, dict) else {}


def _load_cached_logon_code(portal):
    """Return the logon code remembered for portal (a URL), or None.

    A code is only used for the portal it was given for, so a test site's
    code never goes to the live Flight Centre. A cache from before the
    codes were kept per portal (one "logon_code") belongs to the portal
    frankenpush is first started with after the update.
    """
    cache = _read_cache()
    portals = cache.get('portals') if isinstance(cache.get('portals'), dict) else {}
    code = portals.get(portal.rstrip('/'))
    if code:
        return code
    legacy = cache.get('logon_code')
    if legacy and not portals:
        _save_cached_logon_code(portal, legacy)
        return legacy
    return None


def _save_cached_logon_code(portal, code):
    """Remember the logon code for portal (only readable by the user)."""
    cache = _read_cache()
    portals = cache.get('portals') if isinstance(cache.get('portals'), dict) else {}
    portals[portal.rstrip('/')] = code
    try:
        fd = os.open(_CACHE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump({'portals': portals}, fh)
        os.chmod(_CACHE_FILE, 0o600)   # an older file keeps its mode otherwise
    except OSError:
        pass  # not fatal — just means the next run will prompt again


# Matches the portal's WS broadcast rate (web/ws.py _BROADCAST_INTERVAL).
_SEND_INTERVAL = 2.0

# While stationary on the ground, back off to this interval instead — well
# under psccfc's connector/state.py REMOVE_AFTER_SECONDS (300s, drops the sim
# from the feed) and its web/ws.py _STALE_AFTER_SECONDS (120s, fades the icon),
# so a parked aircraft stays fully "live" on the map with far less traffic.
_STATIONARY_SEND_INTERVAL = 60.0

# Below this ground speed the aircraft is considered stationary. Sleeps in
# _SEND_INTERVAL steps even while backed off, so movement resuming (e.g. a
# takeoff roll) is picked up within one normal tick rather than waiting out
# the full stationary interval.
_STATIONARY_SPEED_THRESHOLD_KT = 5.0

# How often to send a full snapshot regardless of what changed.
# Between full sends only changed fields are sent to reduce bandwidth.
_FULL_SEND_INTERVAL = 300.0

# PinguEye (Flight Centre's radar display): the traffic vPilot knows about, from the
# PSX.NET.vPilot plugin's event stream (--vpilot-api), sent as "pingueye_traffic"
# while Flight Centre asks for it ("pingueye_request") and we're airborne. See
# docs/frankenpush.md and Flight Centre's interface description (v1, 2026-11-10).
PINGUEYE_VERSION = 1
_PINGUEYE_MIN_INTERVAL_S = 2.0
_PINGUEYE_DEFAULT_INTERVAL_S = 5.0
_PINGUEYE_DEFAULT_MAX = 300
# An aircraft vPilot hasn't updated for this long is left out (it updates every few s)
_PINGUEYE_STALE_S = 60.0
# The "radar" comes on only after this long airborne: OnGround flickers to 0 for a few
# seconds on the ground (situ loads, elevation corrections; seen live 2026-11-10)
_PINGUEYE_AIRBORNE_S = 10.0

# Delay between the crew clearing a flight_deck_doorbell call (CallFrCabin
# reset to 0) and telling Flight Centre, so its status display doesn't
# reset the "ring the doorbell" button the instant the crew's mic selector
# moves off CAB. See _resolve_doorbell_after_delay()/~/to-psxhacks.md.
_DOORBELL_RESOLVED_DELAY_S = 10.0

# flight_deck_doorbell's optional "call" field -> CallFrCabin (Qi102) code
# to place. No "call" field (the key absent, or None) means the original
# PARTY LINE behaviour. See ~/to-psxhacks.md's 2026-10-19 update.
_DOORBELL_CALL_CODES = {
    None: "07",           # PARTY LINE (status display doorbell, no call field)
    "crew_rest": "44",    # PA CREW REST (voice chat doorbell)
}

# flight_deck_door_locked wire values (frankenpush -> Flight Centre, both
# in the immediate flight_deck_door event and the regular telemetry
# field) -- our own tri-state encoding, not a passthrough of Qh419's raw
# wire values (only _DOOR_STATUS_LOCKED happens to coincide with one).
_DOOR_STATUS_UNKNOWN = 0   # no FltDkDoorTurn movement seen since startup
_DOOR_STATUS_UNLOCKED = 1  # last movement seen was Qh419=0
_DOOR_STATUS_LOCKED = 2    # last movement seen was Qh419=2

# CfgVariant (Qi0) values that have no flight deck door lock and a
# limited intercom -- "Freighter" and "Freighter ER" -- confirmed live
# against a real PSX session across all 5 variants (0=Combi, 1=Freighter,
# 2=Passenger, 3=Freighter ER, 4=Passenger ER; only 1/3 lack a door).
# These show a simulated "flight deck curtain" on Flight Centre's status
# display instead of a door lock.
_FREIGHTER_CFG_VARIANTS = (1, 3)

# Freighter-only: how long after a "U/D" button press (CallPanel/Qh413==0
# -- live-confirmed: a momentary pulse, not a held state, and never seen
# fire during the normal flight_deck_doorbell call-clearing sequence)
# the simulated curtain closes again. See _close_curtain_after_delay().
_CURTAIN_AUTO_CLOSE_DELAY_S = 60.0

# WorldFlight musical web shop purchase alerts (opt-in, see --worldflight-shop-alerts).
_WORLDFLIGHT_SALES_URL = "https://flightofthepenguins.se/api/sales"
_WORLDFLIGHT_TYPE_LABELS = {"merch": "MERCH", "ticket": "TICKET"}

# WorldFlight passenger manifest printing (same --worldflight-shop-alerts opt-in).
# Queried once per distinct FMC route load, keyed by departure/arrival ICAO -
# the site itself decides whether that pair is a WorldFlight leg (a pair
# that isn't one just gets a 404, treated the same as "no passengers").
_WORLDFLIGHT_PASSENGERS_URL = "https://flightofthepenguins.se/api/passengers"
_WORLDFLIGHT_CALLSIGN = "BAN32N"
# Total charity seats sold per leg - fixed for the whole event, not something
# the /api/passengers response itself reports.
_WORLDFLIGHT_TOTAL_SEATS = 76
_WORLDFLIGHT_MANIFEST_CHECK_INTERVAL_S = 5.0
_PRINTER_LINE_WIDTH = 40

# PSX DoorOpenBits (Qi180) bit positions for the two left passenger doors -
# Aerowinx's own constants (DR_ENTRY_1L/DR_ENTRY_2L), a bit set = open.
# "L1"/"L2" are the standard airline names for these two doors.
_DOOR_BIT_L1 = 1 << 3
_DOOR_BIT_L2 = 1 << 5
_FINAL_DOORS_MASK = _DOOR_BIT_L1 | _DOOR_BIT_L2

# PSX FMC route parsing — mirrors psccfc/connector/frdp.py (kept in sync by hand).
_WAYPOINT_PREFIX_LEN = 10
_WAYPOINT_SENTINEL_LATLON = "9.0/9.0"


def _pick_active_route(mode_value, route1, route2):
    """Select route1 or route2 per FmcRteViAcMo's 3rd character (index 2).

    '1' = route 1 active, '2' = route 2 active.  Returns None if neither.
    """
    if not mode_value or len(mode_value) < 3:
        return None
    indicator = mode_value[2]
    if indicator == "1":
        return route1
    if indicator == "2":
        return route2
    return None


def _parse_route_airports(route):
    """Extract (dep_icao, arr_icao) from a PSX FmcRte string.

    Returns (None, None) when missing/malformed or 'bbbb' placeholder is used.
    """
    if not route:
        return None, None
    fields = route.split(";")
    dep_raw = fields[0].strip() if fields else ""
    arr_raw = fields[1].strip() if len(fields) > 1 else ""
    if dep_raw.upper() == "BBBB" or arr_raw.upper() == "BBBB":
        return None, None
    dep = dep_raw if len(dep_raw) == 4 and dep_raw.isalnum() else None
    arr = arr_raw if len(arr_raw) == 4 and arr_raw.isalnum() else None
    return dep, arr


def _to_printer_ascii(text):
    """Normalise to uppercase, printable 7-bit US-ASCII (diacritics stripped, not dropped)."""
    decomposed = unicodedata.normalize('NFKD', text)
    ascii_only = decomposed.encode('ascii', 'ignore').decode('ascii')
    return ascii_only.upper()


def _format_worldflight_manifest_lines(flight_code, dep_icao, arr_icao, passengers):
    """Build the printer lines (header + one per sold seat) for a passenger manifest.

    Each line is normalised to upper-case US-ASCII and truncated to
    _PRINTER_LINE_WIDTH chars; the caller joins them with "^" and sends
    the result as one PrinterText value.
    """
    lines = [
        "PSCC / CONAIR / FALP",
        "WORLDFLIGHT 2026",
        f"{flight_code} {dep_icao}-{arr_icao}",
        "PASSENGER MANIFEST",
        f"{len(passengers)} OF {_WORLDFLIGHT_TOTAL_SEATS} SEATS SOLD",
    ]
    if not passengers:
        lines.append("NO PASSENGERS")
    else:
        seats = [str(passenger.get("seat", "?")) for passenger in passengers]
        seat_width = max(len(seat) for seat in seats)
        for seat, passenger in zip(seats, passengers):
            name = str(passenger.get("name", ""))
            lines.append(f"{seat:<{seat_width}}: {name}")
    return [_to_printer_ascii(line)[:_PRINTER_LINE_WIDTH] for line in lines]


def _parse_route_waypoints(route):
    """Extract [[name, lat_deg, lon_deg], ...] entries from a PSX FmcRte string."""
    if not route or "#" not in route:
        return []
    _header, _sep, body = route.partition("#")
    waypoints = []
    for entry in body.split(";"):
        if not entry:
            continue
        fields = entry.split("'")
        if len(fields) < 4:
            continue
        name = fields[0][_WAYPOINT_PREFIX_LEN:]
        latlon = fields[3]
        if latlon == _WAYPOINT_SENTINEL_LATLON:
            continue
        lat_str, _sep2, lon_str = latlon.partition("/")
        try:
            lat_deg = math.degrees(float(lat_str))
            lon_deg = math.degrees(float(lon_str))
        except ValueError:
            continue
        waypoints.append([name, lat_deg, lon_deg])
    return waypoints


def _great_circle_nm(lat1, lon1, lat2, lon2):
    """Return the great-circle distance in nm between two positions (degrees)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (math.sin((p2 - p1) / 2) ** 2 +
         math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 3440.065 * 2 * math.asin(math.sqrt(min(1.0, h)))


def _print_version_mismatch_warning():
    """Print a prominent console warning that frankenpush is out of date."""
    print()
    print("=" * 68)
    print("  *** FRANKENPUSH IS OUT OF DATE ***")
    print()
    print("  This copy of frankenpush (protocol version"
          f" {PUSH_PROTOCOL_VERSION}) is not")
    print("  compatible with the Flight Centre portal.")
    print()
    print("  Please update frankenpush to the latest version.")
    print("=" * 68)
    print()


class Script():  # pylint: disable=too-many-instance-attributes
    """FrankenPush script."""

    def __init__(self):  # pylint: disable=too-many-statements
        """Initialize script state."""
        self.args = None
        self.taskgroup = None
        self.tasks = set()
        # One-shot background tasks fired via _track_task() (e.g. the
        # doorbell-resolved delay), as opposed to self.tasks's
        # supervised/restarted main coroutines -- tracked only so they
        # can't be garbage-collected mid-flight and any exception gets
        # logged instead of silently dropped.
        self._fire_and_forget_tasks = set()
        # PinguEye: vPilot's traffic (callsign -> latest state, see _on_vpilot_event()),
        # our own vPilot callsign, the latest pingueye_request on this portal connection
        # (None: none yet, so nothing is sent), and whether we are sending
        self._vp_traffic: dict = {}
        self._vp_own_callsign = None
        self._pingueye_request = None
        self._pingueye_sending = False
        self._on_ground = None
        self._airborne_since = None    # time.monotonic() when OnGround last became 0
        self.logger = None
        self.psx = None
        self.psx_connected = False

        # Latest PSX state — updated by psx callbacks, read by push loop.
        # All None until PSX sends the first value.
        self._lat = None
        self._lon = None
        self._alt_ft = None
        self._heading_deg = None
        self._tas_kt = None
        self._pitch_deg = None
        self._bank_deg = None
        self._tail_number = None
        self._flight_number = None
        self._vatsim_status_key = None   # last logged Flight Centre vatsim_status
        self._route_mode = None
        self._route1 = None
        self._route2 = None
        self._eta = None
        # _DOOR_STATUS_UNLOCKED/_DOOR_STATUS_LOCKED once a switch movement
        # has been seen, else _DOOR_STATUS_UNKNOWN (the switch always
        # springs back to neutral, so there's no persistent PSX readback
        # of this). See _on_fltdk_door_turn() and ~/to-psxhacks.md.
        self._flight_deck_door_locked = _DOOR_STATUS_UNKNOWN
        # True from the moment a flight_deck_doorbell request places a
        # call (Qi102=07) until CallFrCabin is seen reset back to 0 --
        # i.e. "we have an outstanding doorbell call, waiting for the
        # crew to clear it". Flight Centre itself infers a rejection from
        # a LOCK/DENY flight_deck_door event arriving while a request is
        # pending, so this flag only tracks the normal clear-the-call
        # path. See _handle_portal_message()/_on_call_fr_cabin().
        self._doorbell_call_active = False

        # True/False once CfgVariant (Qi0) has been seen, else None
        # ("unknown"). True for the Freighter/Freighter ER variants,
        # which have no flight deck door lock -- Flight Centre shows a
        # simulated "curtain" for those instead. See _on_cfg_variant().
        self._is_freighter = None
        # Freighter-only simulated curtain state and the handle of its
        # pending auto-close task, if any. See _on_call_panel()/
        # _close_curtain_after_delay().
        self._curtain_open = False
        self._curtain_close_task = None
        self._tail_tip_task = None      # the tail tip's pitch-up (fp_cargo.tail_tip_pitch)
        # a frankencargo heard on the network (addon=FRANKENCARGO): Flight Centre's cargo is refused
        self._frankencargo_at = None    # time.monotonic() it was last heard
        # present at the last check (for the "accepted again" banner)
        self._frankencargo_was = None
        self._frankencargo_warned_at = -1e9

        # FRDP broadcast state, received over the single PSX connection -
        # see get_psx_connection_coro() and _handle_addon_message().
        self._routerinfos: dict = {}        # {uuid: routerinfo_dict}
        self._sharedinfo: dict = {}         # latest SHAREDINFO from master router
        self._pending_simevents: list = []  # events received since last portal send

        # Messages to send to Flight Centre immediately rather than on the
        # next periodic tick - see _reverse_sync_loop().
        self._reverse_sync_queue: asyncio.Queue = asyncio.Queue()

        # Live flight state derived or received separately from position
        self._ias_kt = None
        self._vs_fpm = None
        self._left_pfd_alt_raw = None       # raw LeftPfdAlt string from PSX (demand)
        self._prev_alt_ft_for_vs = None     # previous altitude for VS computation
        self._prev_ts_for_vs = None         # timestamp of previous altitude sample

        # MCP window values (Qi32-35, ECON — updated by callbacks)
        self._mcp_spd = None    # McpWdoSpd raw integer
        self._mcp_hdg = None    # McpWdoHdg degrees
        self._mcp_vs = None     # McpWdoVs converted to fpm (raw × 100)
        self._mcp_alt = None    # McpWdoAlt converted to ft (raw × 100)
        self._mcp_psh_vs = None  # McpPshVs MCPMOM: bit 3 set = VS window visible

        # AFDS FMA modes (Qs434, ECON — parsed tuple or None)
        self._fma = None
        # Formation autopilot (fp_formation.py, --formation-autopilot): PSX state it needs
        self._afds_raw = None
        self._mcp_spd_raw = None        # McpWdoSpd as PSX sends it (IAS kt / Mach x 1000)
        self._mcp_buttons: dict = {}    # McpPsh* MCPMOM values (bit 8 = light)
        self._bank_limit = None         # McpBankLim, 0 = AUTO
        self._hdg_true_ref = None       # HdgTru
        self._elev_ft = None            # Elev: terrain under the aircraft, raw (ft x 100)
        self._ground_speed = None       # GroundSpeed (DEMAND)
        self._eicas_grwt = None         # EicasGrWt: gross weight, 0.1 t (or 0.1 klb)
        self._true_zfw = None           # TrueZfw, lb
        self._misc = None               # MiscFltData (DEMAND): IAS, OAT, wind, magvar
        self._track_samples = collections.deque(maxlen=40)   # (t, lat, lon) for the track
        self._formation = None          # fp_formation.Formation, made in main()
        self._formation_lock = asyncio.Lock()
        self._formation_notify = False  # tell Flight Centre our state on the next connection
        # Cargo loading (fp_cargo.py, --allow-cargo-loading): PSX state it reports and needs
        self._true_cg = None            # TrueCg, % MAC x 10
        self._refueling = None          # Refueling, 0/1
        self._door_com_bits = None      # DoorComBits: the door preset (OFF 32 = door by door)
        self._fuelqty = None            # FuelQty, raw
        self._power_lights: dict = {}   # ExtPow1/2, ApuGen1/2: AVAIL 256, ON 128
        # Arrival (Flight Centre starts unloading from these; sent with or without the option)
        self._park_brake_lever = None   # ParkBrkLev, 0/1
        self._beacon = None             # LtBeacon, -1/0/1 (0 = OFF)
        self._pin_prog = None           # CfgPinProg: the weight unit (fp_cargo.weight_unit)
        self._fuel_cutoffs = [None] * 4  # FuelCutoff1-4: 1 = RUN, 0 = CUTOFF

        # Control surface levers (ECON)
        self._flap_lever = None     # Qh389 FlapLever 0-6
        self._gear_lever = None     # Qh170 GearLever 1=up 2=off 3=down
        self._spd_brk_lever = None  # Qh388 SpdBrkLever 0-800
        self._seatbelts_on = None  # Qh421 Seatbelts: True when ==2, else False

        # Autosave situ monitoring — set when a file changes, consumed by _build_update
        self._pending_autosave_situ = None

        # Delta tracking: records the last-sent value of each slow-changing field.
        # Reset to {} on each portal (re)connection to force a full first send.
        self._sent_state: dict = {}

        # WorldFlight musical web shop purchase alerts (--worldflight-shop-alerts).
        # Highest sale id already alerted on (or ignored at startup) - seeded
        # once from the API by worldflight_shop_coro() before any polling.
        self._worldflight_last_seen_id = 0
        # Set by _on_mastwarn() when either side's master warning/caution
        # reset switch is pressed (a 0->1 edge on bit 0), to unblock whichever
        # purchase is currently waiting for acknowledgement in
        # _process_worldflight_purchase().
        self._worldflight_ack_event = asyncio.Event()
        self._worldflight_prev_mastwarn_cp = 0
        self._worldflight_prev_mastwarn_fo = 0

        # WorldFlight passenger manifest printing (--worldflight-shop-alerts).
        self._door_open_bits = None   # DoorOpenBits raw int, None until PSX sends one
        # (dep_icao, arr_icao) the manifest was already printed for - printing is
        # blocked for that same pair until the FMC route is cleared (both go
        # None), per _maybe_print_worldflight_manifest().
        self._worldflight_manifest_printed_for = None
        # (dep_icao, arr_icao) for which L1 and/or L2 have been observed open
        # at least once - "currently closed" only means boarding is *done* if
        # the doors were actually open at some point for this same route; a
        # freshly loaded route whose doors just happen to already be closed
        # (boarding hasn't started yet) must not look identical. See
        # _is_ready_for_worldflight_manifest().
        self._worldflight_doors_seen_open_for = None

    # --- PSX callbacks ---

    @staticmethod
    def _tas_to_ias(tas_kt, alt_ft):
        """Derive IAS from TAS using ISA density model (troposphere + stratosphere)."""
        alt_m = alt_ft * 0.3048
        if alt_ft < 36089:
            density_ratio = max(1.0 - 2.2558e-5 * alt_m, 0.0) ** 4.2561
        else:
            density_ratio = 0.2971 * math.exp(-1.5769e-4 * (alt_m - 11000.0))
        return tas_kt * math.sqrt(max(density_ratio, 1e-9))

    def _on_on_ground(self, _key, value):
        """Note whether the aircraft is on the ground (PinguEye's "radar" is on in the air)."""
        try:
            self._on_ground = int(value) != 0
        except (TypeError, ValueError):
            self._on_ground = None
        if self._on_ground is not False:
            self._airborne_since = None
        elif self._airborne_since is None:
            self._airborne_since = time.monotonic()

    def _on_position(self, _key, value):
        """Parse PiBaHeAlTas (pitch;bank;heading_rad;alt_ft*1e3;tas_kt*1e3;lat_rad;lon_rad)."""
        try:
            parts = value.split(';')
            if len(parts) != 7:
                return
            pitch_e5, bank_e5, heading_rad, alt_x1000, tas_x1000, lat_rad, lon_rad = (
                float(p) for p in parts)
            # PSX's unit is 1e-5 rad (a 15 deg turn reads -25754, right wing down
            # negative; flighttest/sim.py agrees). Until 2026-11-11 this divided by 1e6,
            # sending Flight Centre a tenth of the real angles.
            self._pitch_deg = math.degrees(pitch_e5 / 100_000)
            self._bank_deg = math.degrees(bank_e5 / 100_000)
            self._heading_deg = math.degrees(heading_rad) % 360
            self._alt_ft = alt_x1000 / 1000
            self._tas_kt = tas_x1000 / 1000
            self._lat = math.degrees(lat_rad)
            self._lon = math.degrees(lon_rad)
        except (ValueError, IndexError):
            return

        self._ias_kt = self._tas_to_ias(self._tas_kt, self._alt_ft)

        now = time.monotonic()
        if not self._track_samples or now - self._track_samples[-1][0] >= 0.5:
            self._track_samples.append((now, self._lat, self._lon))
        if self._prev_alt_ft_for_vs is not None and self._prev_ts_for_vs is not None:
            dt = now - self._prev_ts_for_vs
            if dt > 0:
                raw_vs = (self._alt_ft - self._prev_alt_ft_for_vs) / dt * 60
                alpha = min(dt / 5.0, 1.0)
                self._vs_fpm = (raw_vs if self._vs_fpm is None
                                else (1 - alpha) * self._vs_fpm + alpha * raw_vs)
        self._prev_alt_ft_for_vs = self._alt_ft
        self._prev_ts_for_vs = now

    def _on_mcp_spd(self, _key, value):
        # McpWdoSpd encoding: >950 = blanked (AFDS controls speed),
        # 400-950 = Mach mode (value/1000 gives Mach, e.g. 780 → 0.780),
        # 0-399 = IAS mode (direct knots).
        try:
            n = int(value)
            self._mcp_spd_raw = n
            if n > 950:
                self._mcp_spd = None
            elif n >= 400:
                self._mcp_spd = round(n / 1000, 3)  # Mach float e.g. 0.780
            else:
                self._mcp_spd = n  # IAS in kt
        except ValueError:
            pass

    def _on_mcp_hdg(self, _key, value):
        try:
            self._mcp_hdg = int(value)
        except ValueError:
            pass

    def _on_mcp_vs(self, _key, value):
        try:
            self._mcp_vs = int(value) * 100
        except ValueError:
            pass

    def _on_mcp_psh_vs(self, key, value):
        try:
            self._mcp_psh_vs = int(value)
        except ValueError:
            pass
        self._on_mcp_button(key, value)

    def _on_mcp_alt(self, _key, value):
        try:
            self._mcp_alt = int(value) * 100
        except ValueError:
            pass

    def _on_afds(self, _key, value):
        self._fma = _parse_afds_fma(value)
        self._afds_raw = value

    def _on_mcp_button(self, key, value):
        """McpPshCmdL/C/R, McpPshVs, McpPshAltHld (MCPMOM: bit 8 = light, 8192 = test)."""
        try:
            self._mcp_buttons[key] = int(value)
        except ValueError:
            pass

    def _on_int_var(self, key, value):
        """Plain integers: McpBankLim, HdgTru, Elev, GroundSpeed, weights, CG, cargo, arrival."""
        try:
            n = int(value)
        except ValueError:
            return
        if key in fp_cargo.POWER_SOURCES:
            self._power_lights[key] = n
            return
        attr = {"McpBankLim": "_bank_limit", "HdgTru": "_hdg_true_ref", "Elev": "_elev_ft",
                "GroundSpeed": "_ground_speed", "EicasGrWt": "_eicas_grwt",
                "TrueZfw": "_true_zfw", "TrueCg": "_true_cg", "Refueling": "_refueling",
                "DoorComBits": "_door_com_bits", "ParkBrkLev": "_park_brake_lever",
                "LtBeacon": "_beacon", "CfgPinProg": "_pin_prog"}.get(key)
        if attr:
            setattr(self, attr, n)

    def _on_fuel_cutoff(self, key, value):
        """FuelCutoff1-4: fp_cargo counts the running engines (switch in RUN) for the telemetry."""
        try:
            self._fuel_cutoffs[int(key[-1]) - 1] = int(value)
        except (ValueError, IndexError):
            pass

    def _on_fuelqty(self, _key, value):
        """FuelQty: kept raw, decoded by fp_cargo for the cargo telemetry."""
        self._fuelqty = value

    def _on_misc_flt_data(self, _key, value):
        """MiscFltData: IAS x10; OAT x10; TAT x10; wind dir; wind speed; magnetic variation x10."""
        try:
            f = [int(x) for x in value.split(';')[:6]]
            self._misc = {"ias": f[0] / 10.0, "oat_c": f[1] / 10.0, "magvar": f[5] / 10.0}
        except (ValueError, IndexError):
            pass

    def _on_left_pfd_alt(self, _key, value):
        self._left_pfd_alt_raw = value or None

    def _on_flap_lever(self, _key, value):
        try:
            self._flap_lever = int(value)
        except ValueError:
            pass

    def _on_gear_lever(self, _key, value):
        try:
            self._gear_lever = int(value)
        except ValueError:
            pass

    def _on_spd_brk_lever(self, _key, value):
        try:
            self._spd_brk_lever = int(value)
        except ValueError:
            pass

    def _on_seatbelts(self, _key, value):
        """Detect the seat belt signs' on/off state (Qh421, ECON).

        On when Qh421==2, off for any other value. Unlike the door
        switch, Qh421 is a real switch position with a readable state,
        so an immediate event is only queued when the derived on/off
        actually changes -- unknown (None) -> known counts as a change,
        per ~/to-psxhacks.md.
        """
        try:
            now_on = int(value) == 2
        except ValueError:
            return
        if now_on == self._seatbelts_on:
            return
        self._seatbelts_on = now_on
        self.logger.info("Seatbelt signs: %s", "ON" if now_on else "OFF")
        self._reverse_sync_queue.put_nowait({
            "type": "seatbelt_signs",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "on": now_on,
        })

    def _on_cfg_variant(self, _key, value):
        """Detect whether the loaded aircraft variant has a door lock (Qi0, ECON).

        The Freighter/Freighter ER variants (_FREIGHTER_CFG_VARIANTS)
        have no flight deck door and a limited intercom; Flight Centre
        shows a simulated curtain for those instead of the door lock
        status -- see ~/to-psxhacks.md. Only queues an event when this
        actually changes (unknown -> known counts as a change, same
        convention as _on_seatbelts()); it shouldn't change again within
        a session, but handling it the same way costs nothing.
        """
        try:
            is_freighter = int(value) in _FREIGHTER_CFG_VARIANTS
        except ValueError:
            return
        if is_freighter == self._is_freighter:
            return
        self._is_freighter = is_freighter
        self.logger.info(
            "Aircraft variant: %s", "freighter (no door lock)" if is_freighter
            else "has a door lock")
        self._reverse_sync_queue.put_nowait({
            "type": "is_freighter",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "is_freighter": is_freighter,
        })

    def _on_call_panel(self, _key, value):
        """Detect a freighter's "U/D" intercom button press (CallPanel/Qh413==0).

        Live-confirmed: a momentary pulse (fires once per physical
        press, even if the value doesn't change) rather than a held
        state, and never seen to fire during the normal
        flight_deck_doorbell call-clearing sequence -- see
        ~/to-psxhacks.md. Only acts while self._is_freighter, since
        Qh413's other values are ordinary call-panel button selections
        on the full intercom, not meaningful here. Opens the simulated
        curtain (if not already open) and (re)starts the 60s auto-close
        countdown on every press, so holding the door "open" is just
        repeated presses rather than a separate explicit close action --
        matching the lack of any described way to close it manually.
        """
        if not self._is_freighter:
            return
        try:
            pressed = int(value) == 0
        except (ValueError, TypeError):
            return
        if not pressed:
            return
        if self._curtain_close_task is not None:
            self._curtain_close_task.cancel()
        if not self._curtain_open:
            self._curtain_open = True
            self.logger.info("Flight deck curtain: OPEN")
            self._reverse_sync_queue.put_nowait({
                "type": "flight_deck_curtain",
                "protocol_version": PUSH_PROTOCOL_VERSION,
                "open": True,
            })
        self._curtain_close_task = asyncio.ensure_future(self._close_curtain_after_delay())

    async def _close_curtain_after_delay(self):
        """Close the simulated flight deck curtain after the fixed delay.

        Can be preempted (cancelled) by _on_call_panel() if another U/D
        press restarts the countdown before this delay elapses.
        """
        await asyncio.sleep(_CURTAIN_AUTO_CLOSE_DELAY_S)
        self._curtain_open = False
        self._curtain_close_task = None
        self.logger.info("Flight deck curtain: CLOSED (auto)")
        self._reverse_sync_queue.put_nowait({
            "type": "flight_deck_curtain",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "open": False,
        })

    def _on_tail_number(self, _key, value):
        self._tail_number = value.strip().upper() or None

    def _on_flight_number(self, _key, value):
        self._flight_number = value or None

    def _on_route_mode(self, _key, value):
        self._route_mode = value or None

    def _on_route1(self, _key, value):
        self._route1 = value or None

    def _on_route2(self, _key, value):
        self._route2 = value or None

    def _on_door_open_bits(self, _key, value):
        try:
            self._door_open_bits = int(value)
        except ValueError:
            pass

    def _on_eta(self, _key, value):
        self._eta = value or None

    # --- helpers ---

    def _parse_capt_baro(self):
        """Return (mode_str, hpa_float) from LeftPfdAlt, or (None, None) if unavailable.

        LeftPfdAlt format: first char 's'=STD, else QNH; then alt_qnh_ft;alt_std_ft;...
        QNH hPa approximated from the difference between QNH and std altitudes.
        """
        raw = self._left_pfd_alt_raw
        if not raw or len(raw) < 2:
            return None, None
        if raw[0] == 's':
            return 'STD', None
        try:
            parts = raw[1:].split(';')
            alt_qnh = float(parts[0])
            alt_std = float(parts[1])
            hpa = round(1013.25 + (alt_qnh - alt_std) / 27.0, 1)
            return 'QNH', hpa
        except (ValueError, IndexError):
            return None, None

    def _connected_sim_names_and_master(self):
        """Return (connected client sim names, master router's sim name).

        The master sim name is returned alongside (rather than as a
        separate property re-scanning self._routerinfos) since Flight
        Centre's status-display name matching needs it too -- see
        ~/to-psxhacks.md -- even though connected_sim_names deliberately
        excludes it from the client list below.
        """
        now = time.time()

        # Expire entries not seen within 2× the ROUTERINFO broadcast interval.
        stale = [uid for uid, ri in self._routerinfos.items()
                 if now - ri.get('received', 0) > _ROUTERINFO_MAX_AGE]
        for uid in stale:
            self.logger.debug("ROUTERINFO: expiring stale entry %s (%s)",
                              uid, self._routerinfos[uid].get('simulator_name', '?'))
            del self._routerinfos[uid]

        # The master sim is the router whose upstream connection is not a
        # frankenrouter (i.e. it connects directly to PSX).  Its simulator
        # name represents the master crew and must be excluded from the list
        # of *client* sim names shown as crew on the flight board.
        master_sim_name = None
        for ri in self._routerinfos.values():
            for conn in ri.get('connections', []):
                if conn.get('upstream') and not conn.get('is_frankenrouter'):
                    master_sim_name = ri.get('simulator_name')
                    break
            if master_sim_name is not None:
                break

        names = sorted({
            ri['simulator_name']
            for ri in self._routerinfos.values()
            if 'simulator_name' in ri and ri['simulator_name'] != master_sim_name
        })
        self.logger.debug("ROUTERINFO: master=%r  clients=%r", master_sim_name, names)
        return names, master_sim_name

    def _build_update(self, full):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        """Build the JSON payload to send to Flight Centre.

        If full=True every field is included. Otherwise only fields whose
        values have changed since the last send are included — the server
        (push_manager.py) ignores absent keys rather than resetting them.
        Position fields are always included: they change on virtually every
        tick, so checking them for change adds cost without saving bandwidth.
        """
        update = {"protocol_version": PUSH_PROTOCOL_VERSION}
        if full:
            # Flight Centre's API shows it (request 2026-11-12); one full message is enough
            update["frankenpush_version"] = str(__version__)

        # Position and derived real-time values — always include when we have a fix.
        if self._lat is not None:
            update.update({
                "lat": self._lat, "lon": self._lon,
                "alt_ft": self._alt_ft, "heading_deg": self._heading_deg,
                "tas_kt": self._tas_kt, "pitch_deg": self._pitch_deg,
                "bank_deg": self._bank_deg,
                "ias_kt": round(self._ias_kt, 1) if self._ias_kt is not None else None,
                "vs_fpm": round(self._vs_fpm) if self._vs_fpm is not None else None,
                # Flight Centre's request 2026-11-11 (formation): PSX's ground speed, and the
                # true track over the ground from our own positions (None when slow)
                "gs_kt": self._ground_speed,
                "trk_deg": self._true_track(),
                # PSX's magnetic variation here, east positive (MiscFltData), for the
                # airborne station's "SET HDG 041 MAG" (Flight Centre 2026-11-11)
                "mag_var_deg": (self._misc or {}).get("magvar"),
                # Pressure altitude (the captain's PFD on STD); alt_ft is the true
                # altitude (PiBaHeAlTas), not the altimeter (Flight Centre 2026-11-11)
                "pressure_alt_ft": self._pressure_alt(),
            })

        # Scalar fields — only when changed or full.
        for key in ("tail_number", "flight_number", "eta"):
            val = getattr(self, f"_{key}")
            if full or self._sent_state.get(key) != val:
                update[key] = val

        # Route: extract the fields FC needs rather than sending raw PSX strings.
        active_route = _pick_active_route(self._route_mode, self._route1, self._route2)
        dep_airport, arr_airport = _parse_route_airports(active_route)
        waypoints = _parse_route_waypoints(active_route)
        route_now = (dep_airport, arr_airport, tuple(tuple(w) for w in waypoints))
        if full or self._sent_state.get("route") != route_now:
            update["dep_airport"] = dep_airport
            update["arr_airport"] = arr_airport
            update["waypoints"] = waypoints

        # connected_sim_names: the server only updates this when the key
        # is present, so omitting it on delta sends is safe.
        names, master_sim_name = self._connected_sim_names_and_master()
        if full or self._sent_state.get("names") != names:
            update["connected_sim_names"] = names
        if full or self._sent_state.get("master_sim_name") != master_sim_name:
            update["master_sim_name"] = master_sim_name
            # INFO rather than DEBUG for now, while this feature is new.
            self.logger.info(
                "Sending master_sim_name=%r to FC (%s)",
                master_sim_name, "full" if full else "delta")

        # Flight deck door lock state (see _on_fltdk_door_turn() and
        # ~/to-psxhacks.md) -- the switch always springs back to neutral,
        # so this is the only persistent record of it; sent here (for
        # resync on reconnect) in addition to the immediate
        # flight_deck_door event queued by _on_fltdk_door_turn().
        door_locked = self._flight_deck_door_locked
        if full or self._sent_state.get("door_locked") != door_locked:
            update["flight_deck_door_locked"] = door_locked
            # INFO rather than DEBUG for now, while this feature is new.
            self.logger.info(
                "Sending flight_deck_door_locked=%r to FC (%s)",
                door_locked, "full" if full else "delta")

        # SHAREDINFO fields — delta-tracked.
        pilot_flying = self._sharedinfo.get("pilot_flying_simulator")
        elev_master = self._sharedinfo.get("elevation_source_simulator")
        traffic_master = self._sharedinfo.get("traffic_source_simulator")
        sharedinfo_now = (pilot_flying, elev_master, traffic_master)
        if full or self._sent_state.get("sharedinfo") != sharedinfo_now:
            update["pilot_flying_sim"] = pilot_flying
            update["elevation_master_sim"] = elev_master
            update["traffic_master_sim"] = traffic_master

        # MCP window values — delta-tracked.
        # V/S window is blank when McpPshVs bit 3 is not set.
        vs_visible = self._mcp_psh_vs is not None and (self._mcp_psh_vs & 8) != 0
        mcp_vs_out = self._mcp_vs if vs_visible else None
        mcp_now = (self._mcp_spd, self._mcp_hdg, mcp_vs_out, self._mcp_alt, self._mcp_psh_vs)
        if full or self._sent_state.get("mcp") != mcp_now:
            update["mcp_spd"] = self._mcp_spd
            update["mcp_hdg"] = self._mcp_hdg
            update["mcp_vs"] = mcp_vs_out
            update["mcp_alt"] = self._mcp_alt

        # AFDS FMA modes — delta-tracked.
        fma = self._fma
        if full or self._sent_state.get("fma") != fma:
            if fma is not None:
                update["fma_thr"] = fma[0]
                update["fma_roll"] = fma[1]
                update["fma_pitch"] = fma[2]
                update["fma_roll_armed"] = fma[3]
                update["fma_pitch_armed"] = fma[4]
            else:
                update.update({"fma_thr": None, "fma_roll": None, "fma_pitch": None,
                               "fma_roll_armed": None, "fma_pitch_armed": None})

        # Control surface levers — delta-tracked.
        _gear_labels = {1: "up", 2: "off", 3: "down"}
        gear_str = _gear_labels.get(self._gear_lever) if self._gear_lever is not None else None
        spd_brk_out = (self._spd_brk_lever > 0) if self._spd_brk_lever is not None else None
        controls_now = (self._flap_lever, self._gear_lever, self._spd_brk_lever)
        if full or self._sent_state.get("controls") != controls_now:
            update["flap_lever"] = self._flap_lever
            update["gear_lever"] = gear_str
            update["spd_brk_out"] = spd_brk_out

        # Seatbelt signs (Qh421==2) -- delta-tracked, for Flight Centre's
        # status display. See ~/to-psxhacks.md.
        if full or self._sent_state.get("seatbelts_on") != self._seatbelts_on:
            update["seatbelts_on"] = self._seatbelts_on

        # Aircraft variant (door lock vs. simulated curtain) and the
        # freighter-only curtain state -- see _on_cfg_variant()/
        # _on_call_panel()/~/to-psxhacks.md.
        if full or self._sent_state.get("is_freighter") != self._is_freighter:
            update["is_freighter"] = self._is_freighter
        if full or self._sent_state.get("curtain_open") != self._curtain_open:
            update["flight_deck_curtain_open"] = self._curtain_open

        # Cargo loading (fp_cargo.py, --allow-cargo-loading) -- delta-tracked as a whole
        cargo = self._cargo_telemetry()
        if full or self._sent_state.get("cargo") != cargo:
            update.update(cargo)

        # Captain's barometric setting — delta-tracked.
        capt_baro_mode, capt_baro_hpa = self._parse_capt_baro()
        capt_baro_now = (capt_baro_mode, capt_baro_hpa)
        if full or self._sent_state.get("capt_baro") != capt_baro_now:
            update["capt_baro_mode"] = capt_baro_mode
            update["capt_baro_hpa"] = capt_baro_hpa

        # Autosave situ — always include when pending (one-shot delivery).
        if self._pending_autosave_situ is not None:
            update["autosave_situ"] = self._pending_autosave_situ
            self._pending_autosave_situ = None

        # Sim events — always include when pending (one-shot delivery).
        if self._pending_simevents:
            update["simevents"] = self._pending_simevents
            self._pending_simevents = []

        return update

    def _record_sent_state(self, update):  # pylint: disable=too-many-branches
        """Record what was just sent so the next delta can skip unchanged fields."""
        for key in ("tail_number", "flight_number", "eta"):
            if key in update:
                self._sent_state[key] = update[key]
        if "dep_airport" in update:
            self._sent_state["route"] = (
                update["dep_airport"], update["arr_airport"],
                tuple(tuple(w) for w in update["waypoints"]))
        if "connected_sim_names" in update:
            self._sent_state["names"] = update["connected_sim_names"]
        if "master_sim_name" in update:
            self._sent_state["master_sim_name"] = update["master_sim_name"]
        if "flight_deck_door_locked" in update:
            self._sent_state["door_locked"] = update["flight_deck_door_locked"]
        if "pilot_flying_sim" in update:
            self._sent_state["sharedinfo"] = (
                update["pilot_flying_sim"],
                update["elevation_master_sim"],
                update["traffic_master_sim"])
        if "mcp_spd" in update:
            self._sent_state["mcp"] = (
                update["mcp_spd"], update["mcp_hdg"],
                update["mcp_vs"], update["mcp_alt"], self._mcp_psh_vs)
        if "fma_thr" in update:
            self._sent_state["fma"] = self._fma
        if "capt_baro_mode" in update:
            self._sent_state["capt_baro"] = (update["capt_baro_mode"], update["capt_baro_hpa"])
        if "flap_lever" in update:
            self._sent_state["controls"] = (
                self._flap_lever, self._gear_lever, self._spd_brk_lever)
        if "seatbelts_on" in update:
            self._sent_state["seatbelts_on"] = update["seatbelts_on"]
        if "is_freighter" in update:
            self._sent_state["is_freighter"] = update["is_freighter"]
        if "flight_deck_curtain_open" in update:
            self._sent_state["curtain_open"] = update["flight_deck_curtain_open"]
        if "cargo_loading_allowed" in update:
            self._sent_state["cargo"] = {k: update[k] for k in self._cargo_telemetry()}

    def _cargo_state(self):
        """Return the PSX state fp_cargo decides and reports on."""
        return {"on_ground": self._on_ground, "door_open_bits": self._door_open_bits,
                "door_com_bits": self._door_com_bits, "true_cg": self._true_cg,
                "true_zfw": self._true_zfw, "eicas_grwt": self._eicas_grwt,
                "fuelqty": self._fuelqty, "refueling": self._refueling,
                "park_brake_lever": self._park_brake_lever, "beacon": self._beacon,
                "pin_prog": self._pin_prog,
                "fuel_cutoffs": list(self._fuel_cutoffs), **self._power_lights}

    def _cargo_telemetry(self):
        """Return the cargo fields for the telemetry (only the flag without the option)."""
        return fp_cargo.telemetry(self._cargo_allowed(), self._cargo_state())

    def _on_cargo_state(self, data):
        """Apply Flight Centre's cargo_state: ZFW, CG and cargo doors (fp_cargo decides)."""
        if self._refused_for_frankencargo("cargo_state"):
            return
        writes, notes = fp_cargo.apply(data, self._cargo_allowed(), self._cargo_state())
        for note in notes:
            self.logger.info("Cargo loading: %s", note)
        if writes and not self.psx_connected:
            self.logger.info("Cargo loading: no PSX connection, nothing written")
            return
        for name, value in writes:
            if name == "TrueZfw":
                self.logger.info("Cargo loading: %s = %s lb (%.0f kg)", name, value,
                                 value * fp_cargo.LB_KG)
            else:
                self.logger.info("Cargo loading: %s = %s", name, value)
            # send and cache: PSX and the router never echo our own write back, and the
            # subscriber callbacks keep our state (and so the telemetry) current
            self.psx.send(name, str(value))
            self.psx._set(name, str(value))  # pylint: disable=protected-access

    def _on_flightcentre_warning(self, data):
        """Show/clear the red FLIGHTCENTRE EICAS warning (fp_cargo.warning decides)."""
        if self._refused_for_frankencargo("flightcentre_warning"):
            return
        value, note = fp_cargo.warning(data, self._cargo_allowed(),
                                       self.psx.get("FreeMsgW") if self.psx else None)
        self.logger.info("Flight Centre: %s", note)
        if self._cargo_allowed() and fp_cargo.is_tail_tip(data):
            self._start_tail_tip()
        if value is None:
            return
        if not self.psx_connected:
            self.logger.info("Flight Centre: no PSX connection for the EICAS warning")
            return
        self.psx.send("FreeMsgW", value)
        self.psx._set("FreeMsgW", value)  # pylint: disable=protected-access

    def _frankencargo_heard(self):
        """Note a frankencargo's addon message: it runs the cargo here (warn loudly at first)."""
        was = self._frankencargo_present()
        self._frankencargo_at = time.monotonic()
        if not was:
            self._frankencargo_banner(True)

    def _frankencargo_present(self) -> bool:
        """Return whether a frankencargo was heard within fp_cargo.FRANKENCARGO_HEARD_S."""
        return (self._frankencargo_at is not None and
                time.monotonic() - self._frankencargo_at < fp_cargo.FRANKENCARGO_HEARD_S)

    def _frankencargo_banner(self, present: bool):
        """Log loudly that Flight Centre's cargo commands are refused (or accepted again)."""
        if not self.args.allow_cargo_loading:
            return
        rule = "=" * 72
        if present:
            lines = ["FRANKENCARGO RUNS THE CARGO ON THIS NETWORK",
                     "Flight Centre's cargo loading commands are REFUSED while it runs",
                     "(ZFW, CG, doors, printer warnings): use frankencargo's page instead."]
        else:
            lines = ["frankencargo no longer heard on this network:",
                     "Flight Centre's cargo loading commands are accepted again."]
        for line in [rule] + lines + [rule]:
            self.logger.warning("Cargo loading: %s", line)

    def _cargo_allowed(self) -> bool:
        """--allow-cargo-loading, and no frankencargo running the cargo on this network."""
        if not self.args.allow_cargo_loading:
            return False
        present = self._frankencargo_present()
        if self._frankencargo_was != present:
            if self._frankencargo_was is not None and not present:
                self._frankencargo_banner(False)
            self._frankencargo_was = present
        return not present

    def _refused_for_frankencargo(self, what: str) -> bool:
        """Return True (and warn at most every 30 s) if a Flight Centre cargo command is refused."""
        if not self.args.allow_cargo_loading or self._cargo_allowed():
            return False
        now = time.monotonic()
        if now - self._frankencargo_warned_at >= 30:
            self._frankencargo_warned_at = now
            self.logger.warning("Cargo loading: Flight Centre's %s REFUSED: "
                                "frankencargo runs the cargo on this network", what)
        return True

    def _start_tail_tip(self):
        """Lift PSX's nose onto the tail (fp_cargo.tail_tip_pitch) if parked and not already."""
        if self._tail_tip_task is not None and not self._tail_tip_task.done():
            self.logger.info("Tail tip: already lifting the nose")
            return
        why = self._tail_tip_refusal()
        if why:
            self.logger.info("Tail tip: no pitch-up (%s)", why)
            return
        self._tail_tip_task = asyncio.ensure_future(self._tail_tip())

    def _tail_tip_refusal(self) -> Optional[str]:
        """Return why the tail tip can't lift the nose now, or None."""
        if not self.psx_connected:
            return "no PSX connection"
        if self._on_ground is not True:
            return "not on the ground"
        speed = self._ground_speed if self._ground_speed is not None else self._tas_kt
        if speed is None or speed > fp_cargo.TIP_MAX_GS_KT:
            return f"not parked (ground speed {speed})"
        return None

    async def _tail_tip(self):
        """Write a rising, then held, pitch ~20 times a second, then stop: PSX settles back."""
        self.logger.info("Tail tip: lifting the nose to %.1f deg (PSX shows about 12)",
                         fp_cargo.TIP_PITCH_DEG)
        loop = asyncio.get_running_loop()
        start = loop.time()
        while (pitch := fp_cargo.tail_tip_pitch(loop.time() - start)) is not None:
            why = self._tail_tip_refusal()
            value = fp_cargo.with_pitch(self.psx.get("PiBaHeAlTas"), pitch) if not why else None
            if value is None:
                self.logger.info("Tail tip: stopped (%s)", why or "no PiBaHeAlTas from PSX")
                return
            # not cached: PSX's own PiBaHeAlTas keeps arriving and is the base of each write
            self.psx.send("PiBaHeAlTas", value)
            await asyncio.sleep(fp_cargo.TIP_STEP_S)
        self.logger.info("Tail tip: done, PSX lets the nose down by itself")

    def _queue_initial_status(self):
        """Queue the currently-known door lock, seatbelt, variant and curtain state.

        Called right after (re)connecting to the portal, so these reach
        Flight Centre immediately rather than waiting for the first
        regular telemetry send -- which additionally only happens once
        PSX has reported a position fix (self._lat is not None), an
        unrelated gate that would otherwise delay this further. Sends
        whatever is currently known, including "unknown"
        (_DOOR_STATUS_UNKNOWN / None) if no PSX data has arrived yet.
        self._curtain_open is never actually unknown (it starts False
        and is only ever derived locally), so that one's always a real
        boolean.
        """
        self._reverse_sync_queue.put_nowait({
            "type": "flight_deck_door",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "locked": self._flight_deck_door_locked,
        })
        self._reverse_sync_queue.put_nowait({
            "type": "seatbelt_signs",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "on": self._seatbelts_on,
        })
        self._reverse_sync_queue.put_nowait({
            "type": "is_freighter",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "is_freighter": self._is_freighter,
        })
        self._reverse_sync_queue.put_nowait({
            "type": "flight_deck_curtain",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "open": self._curtain_open,
        })

    def _on_fltdk_door_turn(self, _key, value):
        """Detect a flight-deck-door-lock switch movement (Qh419, DELTA).

        PSX sends Qh419=0 when the switch is turned to UNLOCK and
        Qh419=2 when turned to LOCK; either way it then springs back to
        neutral (Qh419=1), which is not itself a state change and is
        ignored. Sent to Flight Centre on every occurrence (not only on
        a change) -- see ~/to-psxhacks.md: Flight Centre itself treats a
        LOCK event arriving while a doorbell request is pending as a
        rejection of that request, even if the door was already locked,
        so this must fire every time, independent of
        self._flight_deck_door_locked's previous value. Queued for
        immediate delivery (see _reverse_sync_loop())
        since the status display needs to react right away, not wait
        for the next regular telemetry tick.
        """
        try:
            turn = int(value)
        except (ValueError, TypeError):
            return
        if turn not in (0, 2):
            return
        status = _DOOR_STATUS_LOCKED if turn == 2 else _DOOR_STATUS_UNLOCKED
        self._flight_deck_door_locked = status
        self.logger.info(
            "Flight deck door: %s", "LOCKED" if status == _DOOR_STATUS_LOCKED else "UNLOCKED")
        self._reverse_sync_queue.put_nowait({
            "type": "flight_deck_door",
            "protocol_version": PUSH_PROTOCOL_VERSION,
            "locked": status,
        })

    def _on_call_fr_cabin(self, _key, value):
        """Detect our own flight_deck_doorbell call being cleared (Qi102, DELTA).

        We set Qi102 ("CallFrCabin") to 07 to place the call (see
        _handle_portal_message()); PSX resets it back to 0 once the crew
        switches their mic selector away from CAB, which also clears the
        "PARTY LINE" cabin-call display (Qs457/CallPanelDisp) -- live-
        confirmed sequence, see ~/to-psxhacks.md. Only acts while
        self._doorbell_call_active (i.e. a call we ourselves placed is
        still outstanding), so an unrelated cabin call doesn't trigger
        this. A rejection (the crew denying via the lock switch instead
        of the interphone) is handled entirely on Flight Centre's side
        from _on_fltdk_door_turn()'s flight_deck_door event, so this
        method has nothing special to do for that case -- if the call
        later also happens to clear normally, the resulting
        flight_deck_doorbell_resolved is harmless; Flight Centre only
        logs it since it already resolved the request.
        """
        if not self._doorbell_call_active:
            return
        try:
            cleared = int(value) == 0
        except (ValueError, TypeError):
            return
        if not cleared:
            return
        self._doorbell_call_active = False
        self.logger.info("Flight deck doorbell: crew cleared the call")
        self._track_task(self._resolve_doorbell_after_delay())

    def _track_task(self, coro):
        """Fire-and-forget `coro` as a tracked Task.

        Keeping a reference prevents it from being garbage-collected
        mid-flight, and any exception it raises gets logged instead of
        silently dropped.
        """
        task = asyncio.ensure_future(coro)
        self._fire_and_forget_tasks.add(task)

        def _done(finished_task):
            self._fire_and_forget_tasks.discard(finished_task)
            if finished_task.cancelled():
                return
            exc = finished_task.exception()
            if exc is not None:
                self.logger.error("Background task failed: %s", exc, exc_info=exc)

        task.add_done_callback(_done)
        return task

    async def _resolve_doorbell_after_delay(self):
        """Tell Flight Centre the doorbell call was cleared, after a delay.

        The 10s delay (per ~/to-psxhacks.md) is deliberate -- it gives
        Flight Centre's status display a moment before it resets the
        "ring the doorbell" button, rather than flipping the instant the
        crew's mic selector moves off CAB.
        """
        await asyncio.sleep(_DOORBELL_RESOLVED_DELAY_S)
        self._reverse_sync_queue.put_nowait({
            "type": "flight_deck_doorbell_resolved",
            "protocol_version": PUSH_PROTOCOL_VERSION,
        })

    def _on_mastwarn(self, key, value):
        """Detect a 0->1 edge on bit 0 of MastWarnCp/MastWarnFo (Qh114/Qh115).

        Either side's master warning/caution reset switch sets bit 0; the
        rest of the value carries other, unrelated state (seen values
        include 1 and 129), so only bit 0 matters here. Edge-triggered
        (not level-triggered) so an already-set bit at subscribe time isn't
        mistaken for a fresh press.
        """
        prev_attr = '_worldflight_prev_mastwarn_cp' if key == 'MastWarnCp' \
            else '_worldflight_prev_mastwarn_fo'
        try:
            bit0 = int(value) & 1
        except ValueError:
            return
        if bit0 and not getattr(self, prev_attr):
            self._worldflight_ack_event.set()
        setattr(self, prev_attr, bit0)

    # --- coroutines ---

    async def get_psx_connection_coro(self):  # pylint: disable=too-many-statements
        """Maintain a connection to the PSX main server."""
        def connected():
            self.logger.info("PSX CONNECTED")
            self.psx_connected = True
            self.psx.send("name", f"{__MY_CLIENT_ID__}:{__MY_DISPLAY_NAME__} {__version__}")
            self.psx.send("clientName", f"{__MY_CLIENT_ID__}:{__MY_DISPLAY_NAME__} {__version__}")
            # Opt into FRDP broadcasts (ROUTERINFO/SHAREDINFO/SIMEVENTS)
            # if connected to a frankenrouter - see
            # router/docs/NOTES.md's "FRDP SUBSCRIBE" section. Silently
            # ignored if connected directly to a PSX main server instead.
            self.psx.send("addon", f"FRANKENROUTER:{_FRDP_VERSION}:SUBSCRIBE")

        def disconnected():
            self.logger.info("PSX DISCONNECTED")
            self.psx_connected = False
            self._lat = None
            self._ias_kt = None
            self._vs_fpm = None
            self._prev_alt_ft_for_vs = None
            self._prev_ts_for_vs = None
            self._routerinfos.clear()
            self._sharedinfo = {}

        try:
            self.logger.debug("Starting %s", inspect.currentframe().f_code.co_name)
            self.psx = psx.Client()
            self.psx.onConnect = connected
            self.psx.onDisconnect = disconnected
            self.psx.onPause = lambda: None
            self.psx.onResume = self._send_demands

            # PSX lexicon names (confirmed from session captures):
            #   Qs0 = CfgRego (confirmed) a.k.a. AcTailNo,
            #   PiBaHeAlTas = Qs121, FmcFltNo = Qs401,
            #   FmcRteViAcMo = Qs373, FmcRte1 = Qs376, FmcRte2 = Qs377,
            #   ActDestEta = Qi247, LeftPfdAlt = Qs562 (DEMAND),
            #   Afds = Qs434 (ECON), McpWdo* = Qi32-35 (ECON),
            #   FltDkDoorTurn = Qh419 (DELTA), CallFrCabin = Qi102 (DELTA),
            #   Seatbelts = Qh421 (ECON), CfgVariant = Qi0 (ECON),
            #   CallPanel = Qh413 (DELTA)
            self.psx.subscribe("AcTailNo", self._on_tail_number)
            self.psx.subscribe("CfgRego", self._on_tail_number)
            self.psx.subscribe("PiBaHeAlTas", self._on_position)
            self.psx.subscribe("OnGround", self._on_on_ground)
            self.psx.subscribe("FmcFltNo", self._on_flight_number)
            self.psx.subscribe("FmcRteViAcMo", self._on_route_mode)
            self.psx.subscribe("FmcRte1", self._on_route1)
            self.psx.subscribe("FmcRte2", self._on_route2)
            self.psx.subscribe("DoorOpenBits", self._on_door_open_bits)
            self.psx.subscribe("ActDestEta", self._on_eta)
            self.psx.subscribe("McpWdoSpd", self._on_mcp_spd)
            self.psx.subscribe("McpWdoHdg", self._on_mcp_hdg)
            self.psx.subscribe("McpWdoVs", self._on_mcp_vs)
            self.psx.subscribe("McpWdoAlt", self._on_mcp_alt)
            self.psx.subscribe("McpPshVs", self._on_mcp_psh_vs)
            self.psx.subscribe("Afds", self._on_afds)
            # Formation autopilot (always subscribed: the subscribe-once rule, CLAUDE.md)
            for name in ("McpPshCmdL", "McpPshCmdC", "McpPshCmdR", "McpPshAltHld"):
                self.psx.subscribe(name, self._on_mcp_button)
            for name in ("McpBankLim", "HdgTru", "Elev", "GroundSpeed", "EicasGrWt", "TrueZfw"):
                self.psx.subscribe(name, self._on_int_var)
            # Cargo loading (always subscribed, the subscribe-once rule; used with the option)
            for name in ("TrueCg", "Refueling", "DoorComBits") + fp_cargo.POWER_SOURCES:
                self.psx.subscribe(name, self._on_int_var)
            self.psx.subscribe("FuelQty", self._on_fuelqty)
            for name in ("ParkBrkLev", "LtBeacon", "CfgPinProg"):
                self.psx.subscribe(name, self._on_int_var)
            for name in ("FuelCutoff1", "FuelCutoff2", "FuelCutoff3", "FuelCutoff4"):
                self.psx.subscribe(name, self._on_fuel_cutoff)
            self.psx.subscribe("FreeMsgW")   # cached: FLIGHTCENTRE is cleared only if ours
            self.psx.subscribe("MiscFltData", self._on_misc_flt_data)
            self.psx.subscribe("FltDkDoorTurn", self._on_fltdk_door_turn)
            self.psx.subscribe("CallFrCabin", self._on_call_fr_cabin)
            self.psx.subscribe("CfgVariant", self._on_cfg_variant)
            self.psx.subscribe("CallPanel", self._on_call_panel)
            self.psx.subscribe("LeftPfdAlt", self._on_left_pfd_alt)
            self.psx.subscribe("FlapLever", self._on_flap_lever)
            self.psx.subscribe("GearLever", self._on_gear_lever)
            self.psx.subscribe("SpdBrkLever", self._on_spd_brk_lever)
            self.psx.subscribe("Seatbelts", self._on_seatbelts)
            self.psx.subscribe("addon", self._handle_addon_message)
            # Qh114/Qh115, and DoorOpenBits above - watched for
            # --worldflight-shop-alerts regardless of whether it's enabled,
            # per the "subscribe once, for the process lifetime" rule (see
            # CLAUDE.md).
            self.psx.subscribe("MastWarnCp", self._on_mastwarn)
            self.psx.subscribe("MastWarnFo", self._on_mastwarn)

            self.psx.logger = self.logger.debug

            await self.psx.connect(self.args.psx_host, self.args.psx_port)
            self.logger.warning("psx.connect() returned unexpectedly")

        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical(
                "Unhandled exception %s in %s, shutting down",
                exc, inspect.currentframe().f_code.co_name)
            self.logger.critical(traceback.format_exc())

    def _handle_addon_message(self, _key, value):
        """Process one addon= message received on the PSX connection.

        Handles our own addon=FRANKENROUTER:... FRDP broadcasts
        (ROUTERINFO, SHAREDINFO, SIMEVENTS) - received
        because we sent addon=FRANKENROUTER:<version>:SUBSCRIBE after
        connecting (see get_psx_connection_coro()). No PING/PONG handling
        is needed here: FRDP PING is only ever sent to full router peers
        (is_frankenrouter), and SUBSCRIBE deliberately stops short of
        that - see router/docs/NOTES.md's "FRDP SUBSCRIBE" section.
        addon=FRANKENCARGO:... means a frankencargo runs the cargo on this
        network: Flight Centre's cargo commands are refused while it's heard
        (see _cargo_allowed()). Other addon= messages are ignored
        (frankenweather sends its weather to Flight Centre itself since
        2026-11-21: its flight report).
        """
        if value.startswith('FRANKENCARGO:'):
            self._frankencargo_heard()
            return
        if not value.startswith('FRANKENROUTER:'):
            return
        parts = value[len('FRANKENROUTER:'):].split(':', 2)
        if len(parts) < 2:
            return
        msg_type = parts[1]
        payload = parts[2] if len(parts) > 2 else ''
        if msg_type == 'ROUTERINFO':
            self._handle_frdp_routerinfo(payload)
        elif msg_type == 'SHAREDINFO':
            self._handle_frdp_sharedinfo(payload)
        elif msg_type == 'SIMEVENTS' and self.args.simevents:
            self._handle_frdp_simevents(payload)

    def _handle_frdp_routerinfo(self, payload):
        """Process a ROUTERINFO addon message received over FRDP."""
        try:
            ri = json.loads(payload)
            ri_uuid = ri.get('uuid')
            if ri_uuid:
                ri['received'] = time.time()
                self._routerinfos[ri_uuid] = ri
                self.logger.debug("FRDP: ROUTERINFO from %s (%s)",
                                  ri_uuid, ri.get('simulator_name', '?'))
        except json.JSONDecodeError:
            pass

    def _handle_frdp_sharedinfo(self, payload):
        """Process a SHAREDINFO addon message received over FRDP."""
        try:
            self._sharedinfo = json.loads(payload)
            self.logger.debug("FRDP: received SHAREDINFO")
        except json.JSONDecodeError:
            pass

    def _handle_frdp_simevents(self, payload):
        """Process a SIMEVENTS addon message received over FRDP."""
        try:
            data = json.loads(payload)
            # Payload is {"sim": ..., "router": ..., "events": [...]}
            events = data.get('events') if isinstance(data, dict) else data
            if isinstance(events, list):
                self._pending_simevents.extend(events)
                self.logger.debug("FRDP: queued %d SIMEVENTS from %s/%s",
                                  len(events),
                                  data.get('sim', '?') if isinstance(data, dict) else '?',
                                  data.get('router', '?') if isinstance(data, dict) else '?')
        except json.JSONDecodeError:
            pass

    async def _portal_send_loop(self, ws):
        """Send updates to the portal at the broadcast interval.

        Sends a full snapshot immediately after (re)connecting and every
        _FULL_SEND_INTERVAL seconds thereafter. In between, only fields
        that have changed since the last send are included in the message.
        """
        self._sent_state = {}   # clear so the first send is always a full snapshot
        last_full_at = 0.0
        send_count = 0
        while True:
            if self.psx_connected and self._lat is not None:
                now = asyncio.get_running_loop().time()
                full = not self._sent_state or (now - last_full_at >= _FULL_SEND_INTERVAL)
                update = self._build_update(full)
                await ws.send_json(update)
                self._record_sent_state(update)
                if full:
                    last_full_at = now
                send_count += 1
                if send_count % 5 == 0:
                    self._send_demands()
                n_events = len(update.get("simevents") or [])
                if self.args.show_sent_to_fc:
                    self.logger.info("Sent to FC: %s", json.dumps(update, indent=2))
                elif n_events:
                    self.logger.info("Sent %s update to FC with %d sim event(s)",
                                     "full" if full else "delta", n_events)
                else:
                    self.logger.debug("Sent %s update", "full" if full else "delta")
            await self._sleep_until_next_send()

    async def _sleep_until_next_send(self):
        """Sleep for _SEND_INTERVAL, or _STATIONARY_SEND_INTERVAL while parked.

        Whichever applies right now — but in _SEND_INTERVAL steps,
        re-checking ground speed each step, so movement resuming (e.g. a
        takeoff roll) is picked up within one normal tick rather than
        waiting out the rest of the longer stationary interval.

        Requires self._lat to already be known: before PSX has reported a
        first position, self._tas_kt is also still None, which would
        otherwise read as "stationary" (0 < threshold) and delay that very
        first send — an unrelated startup gap, not real ground-parked
        throttling — by up to _STATIONARY_SEND_INTERVAL.
        """
        stationary = (self._lat is not None and
                      (self._tas_kt or 0) < _STATIONARY_SPEED_THRESHOLD_KT)
        target = _STATIONARY_SEND_INTERVAL if stationary else _SEND_INTERVAL
        elapsed = 0.0
        while elapsed < target:
            step = min(_SEND_INTERVAL, target - elapsed)
            await asyncio.sleep(step)
            elapsed += step
            if stationary and (self._tas_kt or 0) >= _STATIONARY_SPEED_THRESHOLD_KT:
                return
            # cargo: a door, weight or power change goes out at once while parked (Flight
            # Centre waits for the doors' new state), and so do the parking brake, engines
            # and beacon it starts unloading from (with or without the option)
            if (stationary and
                    self._sent_state.get("cargo") not in (None, self._cargo_telemetry())):
                return

    async def push_loop_coro(self):  # pylint: disable=too-many-statements,too-many-branches
        """Maintain a WebSocket connection to the portal and send position updates."""
        ws_url = self.args.portal_url.rstrip('/') + '/ws/push'
        headers = {"Authorization": f"Bearer {self.args.logon_code}"}
        backoff = 2.0
        logon_worked = False  # the portal accepted the code earlier in this run

        try:
            self.logger.debug("Starting %s", inspect.currentframe().f_code.co_name)
            while True:
                try:
                    async with aiohttp.ClientSession() as session:
                        self.logger.info("Connecting to portal at %s ...", ws_url)
                        async with session.ws_connect(
                                ws_url, headers=headers, heartbeat=30) as ws:
                            self.logger.info("Connected to portal")
                            connected_at = time.monotonic()
                            backoff = 2.0  # reset on successful connection
                            # Forget any doorbell request from a previous
                            # connection -- Flight Centre resets its own
                            # button state on every (re)connect (see
                            # ~/to-psxhacks.md), so a stale "outstanding
                            # call" here could fire a resolved event for a
                            # request nobody is tracking anymore.
                            self._doorbell_call_active = False
                            # PinguEye: wait for a new pingueye_request on every
                            # connection (an older Flight Centre never sends one)
                            self._pingueye_request = None
                            self._pingueye_sending = False
                            while not self._reverse_sync_queue.empty():
                                self._reverse_sync_queue.get_nowait()
                            self._queue_initial_status()
                            if self._formation_notify:
                                # Stopped steering while the connection was down: say so
                                self._formation_notify = False
                                self._reverse_sync_queue.put_nowait(self._formation.status())

                            send_task = asyncio.ensure_future(
                                self._portal_send_loop(ws))
                            drain_task = asyncio.ensure_future(
                                self._drain_ws(ws))
                            reverse_sync_task = asyncio.ensure_future(
                                self._reverse_sync_loop(ws))
                            pingueye_task = asyncio.ensure_future(
                                self._pingueye_loop(ws))
                            formation_task = asyncio.ensure_future(self._formation_loop())
                            try:
                                await asyncio.wait(
                                    [send_task, drain_task, reverse_sync_task, pingueye_task,
                                     formation_task],
                                    return_when=asyncio.FIRST_COMPLETED)
                                close_code = ws.close_code
                                if close_code != 4001 and time.monotonic() - connected_at > 10:
                                    logon_worked = True  # a rejected code is closed at once
                                if close_code == 4001:
                                    if logon_worked:
                                        # e.g. the sim was deleted or got a new logon code on
                                        # Flight Centre (the test site drops all sims on update)
                                        self.logger.error(
                                            "Portal NO LONGER accepts the logon code (it did "
                                            "earlier) -- the sim was deleted or its logon code "
                                            "renewed on Flight Centre; get the new code from "
                                            "your My sim page and restart frankenpush")
                                    else:
                                        self.logger.error(
                                            "Portal rejected logon code — "
                                            "check the code shown on your My sim page")
                                    backoff = 30.0  # long pause on auth failure
                                elif close_code == 4002:
                                    _print_version_mismatch_warning()
                                    raise SystemExit(1)
                                elif close_code is not None:
                                    self.logger.info(
                                        "Portal closed connection (code %s)", close_code)
                                else:
                                    self.logger.info("Portal connection closed")
                            finally:
                                send_task.cancel()
                                drain_task.cancel()
                                reverse_sync_task.cancel()
                                pingueye_task.cancel()
                                formation_task.cancel()
                                await asyncio.gather(
                                    send_task, drain_task, reverse_sync_task, pingueye_task,
                                    formation_task, return_exceptions=True)
                                self._formation_connection_lost()

                except aiohttp.ClientResponseError as exc:
                    self.logger.warning("Portal HTTP error %s: %s", exc.status, exc.message)
                except (aiohttp.ClientError, OSError) as exc:
                    self.logger.warning("Portal connection failed: %s", exc)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    self.logger.warning("Push loop error: %s", exc)

                self.logger.info("Retrying portal connection in %.0f s ...", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical(
                "Unhandled exception %s in %s, shutting down",
                exc, inspect.currentframe().f_code.co_name)
            self.logger.critical(traceback.format_exc())

    async def _drain_ws(self, ws):
        """Handle messages the portal sends back down the push WebSocket.

        "flight_deck_doorbell"/"crew_message"/"psx_print" (see
        ~/to-psxhacks.md); anything else (e.g. the no-longer-used
        "flight_plan"/"link_status") is ignored. Exits when the server
        closes the connection.
        """
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
            try:
                await self._handle_portal_message(data)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self.logger.warning("Error handling portal message: %s", exc)

    def _on_vatsim_status(self, data):
        """Flight Centre's view: is this sim online on VATSIM as a pilot (~/to-psxhacks.md).

        Relayed unchanged to the PSX network (addon=FRANKENPUSH:VATSIM:<json>)
        for other add-ons; logged when it changes (heartbeats every <=120 s).
        """
        key = (data.get("online"), data.get("callsign"), data.get("match"))
        if key != self._vatsim_status_key:
            self._vatsim_status_key = key
            self.logger.info("Flight Centre: VATSIM online=%s callsign=%s cid=%s (%s, data %s)",
                             data.get("online"), data.get("callsign"), data.get("cid"),
                             data.get("match"), data.get("checked_at"))
        if self.psx_connected:
            self.psx.send("addon", "FRANKENPUSH:VATSIM:" +
                          json.dumps(data, separators=(",", ":")))

    # ------------------------------------------------------------------ PinguEye

    def _on_pingueye_request(self, data):
        """Note Flight Centre's pingueye_request: whether, how often and how much to send."""
        try:
            interval = float(data.get("interval_s") or _PINGUEYE_DEFAULT_INTERVAL_S)
            max_aircraft = int(data.get("max_aircraft") or _PINGUEYE_DEFAULT_MAX)
        except (TypeError, ValueError):
            interval, max_aircraft = _PINGUEYE_DEFAULT_INTERVAL_S, _PINGUEYE_DEFAULT_MAX
        # on_ground (2026-11-11): the operator switched our radar on while on the ground
        request = {"send": bool(data.get("send")),
                   "interval_s": max(_PINGUEYE_MIN_INTERVAL_S, interval),
                   "max_aircraft": max(0, max_aircraft),
                   "on_ground": data.get("on_ground") is True}
        if request != self._pingueye_request:
            self.logger.info("Flight Centre: PinguEye %s (every %.0f s, at most %d aircraft%s)%s",
                             "wants traffic" if request["send"] else "doesn't want traffic",
                             request["interval_s"], request["max_aircraft"],
                             ", also on the ground" if request["on_ground"] else "",
                             "" if self.args.vpilot_api else
                             " - not sent: no --vpilot-api")
        self._pingueye_request = request

    def _pingueye_wanted(self):
        """Return True to send traffic: opt-in, Flight Centre asks, radar on.

        The radar is on once the aircraft has been airborne for _PINGUEYE_AIRBORNE_S, or
        at once (also on the ground) while the request says on_ground (ÉireEye's operator
        switched it on).
        """
        req = self._pingueye_request
        since = self._airborne_since
        airborne = since is not None and time.monotonic() - since >= _PINGUEYE_AIRBORNE_S
        return bool(self.args.vpilot_api and req and req["send"] and
                    (airborne or req.get("on_ground")))

    def _pingueye_message(self, radar_on):
        """Return a pingueye_traffic message: a complete snapshot (empty when radar_on is False)."""
        aircraft = []
        if radar_on:
            now = time.monotonic()
            own = (self._vp_own_callsign or "").upper()
            for callsign, a in self._vp_traffic.items():
                age = now - a["t"]
                if callsign == own or age > _PINGUEYE_STALE_S:
                    continue
                entry = {"callsign": callsign, "type": a.get("type"), "lat": round(a["lat"], 5),
                         "lon": round(a["lon"], 5), "alt_ft": round(a["alt"]), "alt_type": "true",
                         "pressure_alt_ft": round(a["palt"]) if a.get("palt") else None,
                         "gs_kt": round(a["gs"]) if a.get("gs") is not None else None,
                         "hdg_deg": round(a["hdg"], 1) if a.get("hdg") is not None else None,
                         "pitch_deg": round(a["pitch"], 1) if a.get("pitch") is not None else None,
                         "bank_deg": round(a["bank"], 1) if a.get("bank") is not None else None,
                         "age_s": round(age, 1)}
                aircraft.append({k: v for k, v in entry.items() if v is not None})
            if self._lat is not None:
                aircraft.sort(key=lambda e: _great_circle_nm(self._lat, self._lon,
                                                             e["lat"], e["lon"]))
            aircraft = aircraft[:self._pingueye_request["max_aircraft"]]
        return {"type": "pingueye_traffic", "protocol_version": PUSH_PROTOCOL_VERSION,
                "pingueye_version": PINGUEYE_VERSION,
                "sent_at": datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"),
                "source": "vpilot", "radar_on": radar_on, "aircraft": aircraft}

    async def _pingueye_loop(self, ws):
        """Send pingueye_traffic while wanted (_pingueye_wanted()), radar_on false when it stops.

        Never before a pingueye_request with send true on this connection.
        """
        while True:
            if self._pingueye_wanted():
                message = self._pingueye_message(True)
                await ws.send_json(message)
                if not self._pingueye_sending:
                    self.logger.info("PinguEye: sending vPilot traffic to Flight Centre "
                                     "(%d aircraft now)", len(message["aircraft"]))
                self._pingueye_sending = True
                await asyncio.sleep(self._pingueye_request["interval_s"])
                continue
            if self._pingueye_sending:
                await ws.send_json(self._pingueye_message(False))
                self._pingueye_sending = False
                req = self._pingueye_request
                why = ("on the ground" if self._on_ground and not (req or {}).get("on_ground") else
                       "Flight Centre doesn't want it" if req and not req["send"] else
                       "no longer wanted")
                self.logger.info("PinguEye: stopped sending traffic (%s)", why)
            await asyncio.sleep(1.0)

    # --- formation autopilot (fp_formation.py) ---

    def _send_demands(self):
        """Demand PSX's DEMAND variables we read (again: harmless, and covers reconnects)."""
        if self.psx is None:
            return
        for name in ("LeftPfdAlt", "MiscFltData", "GroundSpeed"):
            self.psx.send("demand", name)

    def _pressure_alt(self):
        """Return our pressure altitude (ft, 1013.25 hPa) from LeftPfdAlt, or None."""
        raw = self._left_pfd_alt_raw
        if not raw or len(raw) < 2:
            return None
        try:
            return round(float(raw[1:].split(";")[1]))
        except (ValueError, IndexError):
            return None

    def _true_track(self):
        """Return our true track (deg, 1 decimal) from recent positions, or None below 30 kt."""
        if self._ground_speed is None or self._ground_speed < 30:
            return None
        track = fp_formation.track_from_samples(list(self._track_samples))
        return round(track, 1) if track is not None else None

    def _formation_snapshot(self):
        """Return the PSX state fp_formation.Formation decides on."""
        afds = []
        try:
            afds = [int(x) for x in (self._afds_raw or "").split(";")[:9] if x != ""]
        except ValueError:
            afds = []
        pitch = afds[2] if len(afds) > 2 else None
        held = afds[7] if len(afds) > 7 and pitch == fp_formation.AFDS_ALT and afds[7] > -9000 \
            else None
        baro = press = None
        raw = self._left_pfd_alt_raw
        if raw and len(raw) > 1:
            try:
                parts = raw[1:].split(";")
                baro = float(parts[1] if raw[0] == "s" else parts[0])
                press = float(parts[1])       # the STD (pressure) altitude
            except (ValueError, IndexError):
                baro = press = None
        vs_lit = bool((self._mcp_buttons.get("McpPshVs") or 0) & 8)
        misc = self._misc or {}
        snap = {name: self._mcp_buttons.get(name, 0)
                for name in ("McpPshCmdL", "McpPshCmdC", "McpPshCmdR")}
        snap.update({
            "thr": afds[0] if afds else None, "roll": afds[1] if len(afds) > 1 else None,
            "pitch": pitch, "alt_held_ft": held, "bank_limit": self._bank_limit,
            "flap_lever": self._flap_lever, "on_ground": self._on_ground,
            "alt_ft": self._alt_ft, "baro_alt_ft": baro, "press_alt_ft": press,
            # Elev (Qi198) is ft x 100 (the router's spike filter agrees); read as plain
            # feet, an island's terrain looked higher than FL360: "TOO LOW" (2026-11-11)
            "elev_ft": self._elev_ft / 100.0 if self._elev_ft is not None else None,
            "gw_t": fp_formation.gross_weight_t(self._eicas_grwt, self._true_zfw),
            "heading_true": self._heading_deg, "bank_deg": self._bank_deg,
            "track_true": fp_formation.track_from_samples(list(self._track_samples)),
            "magvar": misc.get("magvar"), "hdg_true_ref": bool(self._hdg_true_ref),
            "mcp_hdg": self._mcp_hdg, "mcp_spd": self._mcp_spd_raw,
            "mcp_alt": self._mcp_alt // 100 if self._mcp_alt is not None else None,
            "mcp_vs": self._mcp_vs // 100 if (self._mcp_vs is not None and vs_lit) else None,
            "gs": self._ground_speed, "tas": self._tas_kt, "ias": misc.get("ias"),
            "oat_c": misc.get("oat_c"),
            "vs_actual_fpm": self._vs_fpm,     # PSX's vertical speed (smoothed), formation_status
        })
        return snap

    def _formation_flush(self, statuses):
        """Log the formation autopilot's events and queue its formation_status messages."""
        for line in self._formation.events:
            self.logger.info("%s", line)
        self._formation.events.clear()
        for status in statuses:
            self._reverse_sync_queue.put_nowait(status)
            if status["state"] == "disengaged" and status["reason"] == "NO GUIDANCE":
                self._formation_print("NO GUIDANCE")

    def _formation_print(self, reason):
        """Tell the crew on PSX's printer that the formation autopilot stopped steering."""
        if not self.psx_connected:
            return
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H%MZ")
        lines = ["FORMATION AUTOPILOT", f"DISENGAGED {stamp}", reason,
                 "MCP LEFT AS IT WAS"]
        self.psx.send("PrinterText", "^".join(lines))

    def _on_formation_steer(self, data):
        """Apply one formation_steer from Flight Centre (fp_formation.Formation decides)."""
        actions, statuses = self._formation.on_steer(data, self._formation_snapshot())
        self._formation_flush(statuses)
        if actions:
            self.logger.info("Formation autopilot (seq %s): %s", data.get("seq"), ", ".join(
                f"{a[1].replace('McpTurn', '')} {a[2]:+d}" if a[0] == "turn" else
                f"press {a[1].replace('McpPsh', '')}" if a[0] == "press" else
                f"V/S {a[1] * 100:+d}" for a in actions))
            self._track_task(self._formation_do(actions))

    async def _formation_do(self, actions):
        """Send the knob turns and button presses, in order, while still engaged."""
        async with self._formation_lock:
            for action in actions:
                if not self.psx_connected or self._formation.state != "engaged":
                    return
                if action[0] == "turn":
                    self.psx.send(action[1], str(action[2]))
                    await asyncio.sleep(0.1)      # DELTA events: at most 10 Hz here
                elif action[0] == "press":
                    value = self._mcp_buttons.get(action[1]) or 0
                    self.psx.send(action[1], str(value | 1))
                    await asyncio.sleep(1.0)
                elif action[0] == "vs":
                    # V/S just pressed: PSX shows the current V/S; set ours
                    for _ in range(20):
                        if self._mcp_vs is not None and \
                                (self._mcp_buttons.get("McpPshVs") or 0) & 8:
                            break
                        await asyncio.sleep(0.1)
                    current = (self._mcp_vs or 0) // 100
                    self._formation.set_vs_expected(current, action[1])
                    for turn in fp_formation.turns("McpTurnVs", action[1] - current):
                        self.psx.send(turn[1], str(turn[2]))
                        await asyncio.sleep(0.1)

    async def _formation_loop(self):
        """Watch for pilot overrides and timeouts twice a second (per portal connection)."""
        while True:
            await asyncio.sleep(0.5)
            _, statuses = self._formation.tick(self._formation_snapshot())
            self._formation_flush(statuses)

    def _formation_connection_lost(self):
        """Stop steering when the portal connection drops; tell the crew, later Flight Centre."""
        was = self._formation.state
        self._formation.on_connection_lost()
        if was in ("standby", "engaged"):
            self._formation_notify = True
            for line in self._formation.events:
                self.logger.info("%s", line)
            self._formation.events.clear()
            self._formation_print("NO GUIDANCE")

    def _on_vpilot_event(self, event):
        """Apply one event from the PSX.NET.vPilot plugin's stream to _vp_traffic.

        aircraft.added/updated/deleted keep the latest state per callsign; heading is in
        radians and speed is ground speed in knots (checked against the VATSIM feed:
        median 0.3 deg / 0.0 kt off, 2,849 matches, 2026-11-05), altitude true feet,
        pitch/bank degrees; a pressure altitude of 0 (on add) means unknown.
        network.connected/api.status give our own callsign (left out of the snapshot);
        network.disconnected empties the list.
        """
        kind = event.get("type") or ""
        data = event.get("data") or {}
        if kind == "api.status":
            net = data.get("network") or {}
            self._vp_own_callsign = net.get("callsign") if net.get("connected") else None
            return
        if kind == "network.connected":
            self._vp_own_callsign = data.get("callsign")
            return
        if kind == "network.disconnected":
            self._vp_traffic.clear()
            self._vp_own_callsign = None
            return
        callsign = (data.get("callsign") or "").strip().upper()
        if not callsign or not kind.startswith("aircraft."):
            return
        if kind == "aircraft.deleted":
            self._vp_traffic.pop(callsign, None)
            return
        try:
            lat, lon = float(data["latitude"]), float(data["longitude"])
            alt = float(data["altitude"])
        except (KeyError, TypeError, ValueError):
            return
        entry = self._vp_traffic.setdefault(callsign, {})
        if data.get("typeCode"):
            entry["type"] = str(data["typeCode"]).strip().upper()

        def num(key):
            try:
                return float(data[key])
            except (KeyError, TypeError, ValueError):
                return None
        heading = num("heading")
        entry.update(lat=lat, lon=lon, alt=alt, palt=num("pressureAltitude") or None,
                     gs=num("speed"), pitch=num("pitch"), bank=num("bank"),
                     hdg=math.degrees(heading) % 360 if heading is not None else None,
                     t=time.monotonic())

    async def vpilot_traffic_coro(self):
        """Keep the PSX.NET.vPilot plugin's aircraft list from its event stream (--vpilot-api)."""
        url = self.args.vpilot_api
        headers = {"Host": self.args.vpilot_api_host} if self.args.vpilot_api_host else None
        try:
            while True:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.ws_connect(url, heartbeat=30, headers=headers) as ws:
                            self.logger.info("vPilot: connected to %s", url)
                            async for msg in ws:
                                if msg.type != aiohttp.WSMsgType.TEXT:
                                    continue
                                try:
                                    self._on_vpilot_event(json.loads(msg.data))
                                except (ValueError, TypeError, AttributeError):
                                    continue
                    self.logger.info("vPilot: connection closed")
                except (aiohttp.ClientError, OSError) as exc:
                    self.logger.warning("vPilot: no connection to %s: %s", url, exc)
                self._vp_traffic.clear()
                await asyncio.sleep(15.0)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in vpilot_traffic_coro", exc)
            self.logger.critical(traceback.format_exc())

    async def _handle_portal_message(self, data):  # pylint: disable=too-many-branches
        """Apply one message from Flight Centre (doorbell/crew_message/psx_print).

        flight_deck_doorbell places a fake cabin call in PSX -- see
        ~/to-psxhacks.md and _on_fltdk_door_turn(). crew_message
        broadcasts a message for frankenprint to print -- see
        ~/to-psxhacks.md. psx_print prints directly on PSX's own
        printer (PrinterText/Qs119), no frankenprint involved -- see
        ~/to-psxhacks.md's 2026-10-19 update.
        """
        msg_type = data.get("type")
        handler = {"pingueye_request": self._on_pingueye_request,
                   "formation_steer": self._on_formation_steer,
                   "cargo_state": self._on_cargo_state,
                   "flightcentre_warning": self._on_flightcentre_warning}.get(msg_type)
        if handler:
            handler(data)
            return
        if msg_type == "flight_deck_doorbell":
            call = data.get("call")
            if call not in _DOORBELL_CALL_CODES:
                self.logger.warning(
                    "Flight Centre: doorbell rung with unknown call %r, dropping", call)
                return
            if self.psx_connected:
                self.logger.info(
                    "Flight Centre: doorbell rung (call=%r), placing cabin call", call)
                self._doorbell_call_active = True
                self.psx.send("Qi102", _DOORBELL_CALL_CODES[call])
            else:
                # INFO rather than WARNING for now, while this feature is new
                # and we want it visible without raising log noise elsewhere.
                self.logger.info(
                    "Flight Centre: doorbell rung but no PSX connection to place the call")
        elif msg_type == "crew_message":
            sim_name = (data.get("sim_name") or "").strip()
            text = data.get("text") or ""
            if not sim_name or not text:
                return
            if self.psx_connected:
                self.logger.info(
                    "Flight Centre: broadcasting crew message for %s: %r", sim_name, text)
                line = text.replace("\n", "^")
                self.psx.send("addon", f"FRANKENPRINT:{sim_name}:{line}")
            else:
                # INFO rather than WARNING for now, while this feature is new
                # and we want it visible without raising log noise elsewhere.
                self.logger.info(
                    "Flight Centre: crew message received but no PSX "
                    "connection to broadcast it on")
        elif msg_type == "psx_print":
            text = data.get("text") or ""
            if not text:
                return
            if self.psx_connected:
                self.logger.info("Flight Centre: printing psx_print message on PSX's printer")
                self.psx.send("PrinterText", text.replace("\n", "^"))
            else:
                # INFO rather than WARNING for now, while this feature is new
                # and we want it visible without raising log noise elsewhere.
                self.logger.info(
                    "Flight Centre: psx_print message received but no PSX "
                    "connection to print it on")
        elif msg_type == "vatsim_status":
            self._on_vatsim_status(data)

    async def _reverse_sync_loop(self, ws):
        """Send queued immediate messages to Flight Centre as soon as they arrive.

        Sends flight_deck_door events (queued by _on_fltdk_door_turn()) and
        flight_deck_doorbell_resolved events (queued by
        _resolve_doorbell_after_delay()), independent of the regular
        telemetry send interval — the user-facing requirement in all
        cases is that the change goes out immediately, not on the next
        periodic tick (which, while the sim is stationary, can be up to
        _STATIONARY_SEND_INTERVAL away).
        """
        while True:
            message = await self._reverse_sync_queue.get()
            await ws.send_json(message)
            msg_type = message.get("type")
            if msg_type == "flight_deck_door":
                # INFO rather than DEBUG for now, while this feature is new.
                self.logger.info(
                    "Sent flight_deck_door to FC: locked=%s", message.get("locked"))
            elif msg_type == "flight_deck_doorbell_resolved":
                # INFO rather than DEBUG for now, while this feature is new.
                self.logger.info("Sent flight_deck_doorbell_resolved to FC")
            elif msg_type == "seatbelt_signs":
                # INFO rather than DEBUG for now, while this feature is new.
                self.logger.info(
                    "Sent seatbelt_signs to FC: on=%s", message.get("on"))
            elif msg_type == "is_freighter":
                # INFO rather than DEBUG for now, while this feature is new.
                self.logger.info(
                    "Sent is_freighter to FC: is_freighter=%s", message.get("is_freighter"))
            elif msg_type == "flight_deck_curtain":
                # INFO rather than DEBUG for now, while this feature is new.
                self.logger.info(
                    "Sent flight_deck_curtain to FC: open=%s", message.get("open"))
            else:
                self.logger.debug("Sent reverse-sync message to FC: %s", message.get("type"))

    async def _monitor_autosave_coro(self):
        """Poll PSX autosave situ files and queue changed ones for upload.

        Checks -Autosaved[A].situ and -Autosaved[B].situ every 30 seconds.
        When a file's mtime changes, its content and timestamp are stored as
        _pending_autosave_situ and included in the next push update to the
        portal.
        """
        situ_dir = pathlib.Path(self.args.upload_autosave_from)
        mtimes = {
            situ_dir / "-Autosaved[A].situ": None,
            situ_dir / "-Autosaved[B].situ": None,
        }
        self.logger.info("Autosave monitor: watching %s", situ_dir)
        while True:
            for path, last_mtime in list(mtimes.items()):
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                if last_mtime is not None and mtime == last_mtime:
                    continue
                mtimes[path] = mtime
                try:
                    age = datetime.datetime.now(
                        datetime.timezone.utc).timestamp() - mtime
                    if age > 7 * 60:
                        self.logger.debug(
                            "Autosave %s is %.0f s old, skipping", path.name, age)
                        continue
                    content = path.read_text(encoding='utf-8', errors='replace')
                    ts = datetime.datetime.fromtimestamp(
                        mtime, tz=datetime.timezone.utc).isoformat()
                    self._pending_autosave_situ = {"content": content, "timestamp": ts}
                    self.logger.info("Autosave queued for upload: %s", path.name)
                except OSError as exc:
                    self.logger.warning("Failed to read autosave file: %s", exc)
            await asyncio.sleep(30.0)

    @staticmethod
    def _format_worldflight_message(sale):
        """Build the (short, <=16 char) EICAS message text for one sale."""
        type_label = _WORLDFLIGHT_TYPE_LABELS.get(
            sale.get('type'), str(sale.get('type', '?')).upper())
        total = sale.get('total')
        total_str = f"{total:g}" if isinstance(total, (int, float)) else str(total)
        return f"({type_label}: {total_str})"[:16]

    @staticmethod
    async def _fetch_worldflight_sales(session):
        """Fetch the current list of recent sales from the WorldFlight shop API."""
        async with session.get(
                _WORLDFLIGHT_SALES_URL, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def _process_worldflight_purchase(self, sale):
        """Alert on one new WorldFlight shop purchase and wait for it to be acknowledged.

        Sends the master caution message, then blocks until either side's
        master warning/caution reset switch is pressed (see _on_mastwarn()),
        then clears it. Purchases are processed one at a time by the caller
        (worldflight_shop_coro), so only one of these runs at once.
        """
        message = self._format_worldflight_message(sale)
        self.logger.warning(
            "WorldFlight shop purchase #%s: %s - sending master caution",
            sale.get('id'), message)
        self._worldflight_ack_event.clear()
        self.psx.send("FreeMsgW", message)
        await self._worldflight_ack_event.wait()
        self.psx.send("FreeMsgW", "")
        self.logger.info(
            "WorldFlight shop purchase #%s acknowledged, caution cleared", sale.get('id'))

    async def worldflight_shop_coro(self):
        """Poll the WorldFlight shop sales API and alert on new purchases via EICAS.

        On startup, fetches the current sales list once and remembers the
        highest id present without alerting on any of them (so purchases
        made while the sim was offline are ignored) - then polls every
        --worldflight-shop-check-interval seconds and alerts on anything
        newer, one at a time and in id order.
        """
        try:
            self.logger.debug("Starting %s", inspect.currentframe().f_code.co_name)
            async with aiohttp.ClientSession() as session:
                try:
                    sales = await self._fetch_worldflight_sales(session)
                    self._worldflight_last_seen_id = max(
                        (sale['id'] for sale in sales), default=0)
                except (aiohttp.ClientError, OSError, ValueError, TypeError, KeyError) as exc:
                    self.logger.warning(
                        "WorldFlight shop: initial fetch failed, starting from id 0: %s", exc)
                self.logger.info(
                    "WorldFlight shop: ignoring purchases up to id %d, "
                    "checking for new ones every %.0f s",
                    self._worldflight_last_seen_id, self.args.worldflight_shop_check_interval)

                while True:
                    await asyncio.sleep(self.args.worldflight_shop_check_interval)
                    try:
                        sales = await self._fetch_worldflight_sales(session)
                    except (aiohttp.ClientError, OSError, ValueError) as exc:
                        self.logger.warning("WorldFlight shop: fetch failed: %s", exc)
                        continue
                    new_sales = sorted(
                        (sale for sale in sales
                         if sale.get('id', 0) > self._worldflight_last_seen_id),
                        key=lambda sale: sale['id'])
                    if not new_sales:
                        continue
                    self._worldflight_last_seen_id = max(sale['id'] for sale in new_sales)
                    for sale in new_sales:
                        await self._process_worldflight_purchase(sale)

        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical(
                "Unhandled exception %s in %s, shutting down",
                exc, inspect.currentframe().f_code.co_name)
            self.logger.critical(traceback.format_exc())

    @staticmethod
    async def _fetch_worldflight_passengers(session, dep_icao, arr_icao):
        """Return the {"flight", "passengers"} dict for this leg, or None if it isn't one.

        None specifically means the site returned 404 for this dep/arr
        pair (confirmed not a WorldFlight leg); any other failure raises,
        so the caller can tell "not a leg" apart from a transient error.
        """
        async with session.get(
                _WORLDFLIGHT_PASSENGERS_URL, params={"dep": dep_icao, "arr": arr_icao},
                timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 404:
                return None
            resp.raise_for_status()
            return await resp.json()

    def _is_ready_for_worldflight_manifest(self, route_key):
        """Check the non-network conditions: callsign, stationary, and doors closed-after-open.

        "Doors closed" alone isn't enough: a freshly loaded route whose
        doors just happen to already be closed (boarding hasn't started
        yet) looks identical to "boarding just finished and doors were
        re-closed" unless we also require having actually observed L1
        and/or L2 open at some point for this same route_key first (see
        _maybe_print_worldflight_manifest(), which maintains
        self._worldflight_doors_seen_open_for).

        Logs the specific reason at DEBUG level whenever a condition
        isn't met, so --debug shows exactly what's still blocking the
        manifest from printing.
        """
        callsign = (self._flight_number or "").strip().upper()
        if callsign != _WORLDFLIGHT_CALLSIGN:
            self.logger.debug(
                "WorldFlight passenger manifest: callsign is %r, need %r",
                callsign, _WORLDFLIGHT_CALLSIGN)
            return False
        stationary = self._lat is not None and (self._tas_kt or 0) < _STATIONARY_SPEED_THRESHOLD_KT
        if not stationary:
            self.logger.debug(
                "WorldFlight passenger manifest: not stationary (tas_kt=%s)", self._tas_kt)
            return False
        if self._door_open_bits is None:
            self.logger.debug("WorldFlight passenger manifest: DoorOpenBits not seen yet")
            return False
        if (self._door_open_bits & _FINAL_DOORS_MASK) != 0:
            self.logger.debug(
                "WorldFlight passenger manifest: L1 and/or L2 still open (DoorOpenBits=%d)",
                self._door_open_bits)
            return False
        if self._worldflight_doors_seen_open_for != route_key:
            self.logger.debug(
                "WorldFlight passenger manifest: doors closed, but never seen open yet "
                "for this route - boarding hasn't started")
            return False
        return True

    def _print_worldflight_manifest(self, flight_code, dep_icao, arr_icao, passengers):
        lines = _format_worldflight_manifest_lines(flight_code, dep_icao, arr_icao, passengers)
        self.psx.send("PrinterText", "^".join(lines))

    async def _maybe_print_worldflight_manifest(self, session):
        """Print the WorldFlight passenger manifest once, per FMC route load.

        Gated on: the FMC route's departure/arrival ICAO being a
        WorldFlight leg (checked via the passengers API itself, which
        also hands back the WF leg code - see _fetch_worldflight_passengers()),
        the FMC callsign being _WORLDFLIGHT_CALLSIGN, the aircraft being
        stationary, and the final boarding door (L1 or L2) having been
        open at some point and then closed again for this same route
        (see _is_ready_for_worldflight_manifest()) - a route loaded while
        the doors already happen to be closed (boarding hasn't started
        yet) must not be mistaken for "boarding just finished". Once
        printed for a given (dep, arr) pair - or once confirmed via a 404
        that the pair isn't a WorldFlight leg at all, so there's no point
        asking again - printing is blocked for that same pair until the
        FMC route is cleared (both go None), per the module docstring's
        wording.
        """
        active_route = _pick_active_route(self._route_mode, self._route1, self._route2)
        dep_icao, arr_icao = _parse_route_airports(active_route)

        if dep_icao is None or arr_icao is None:
            if self._worldflight_manifest_printed_for is not None:
                self.logger.debug(
                    "WorldFlight passenger manifest: FMC route cleared, re-arming")
            else:
                self.logger.debug("WorldFlight passenger manifest: no FMC route loaded")
            self._worldflight_manifest_printed_for = None
            self._worldflight_doors_seen_open_for = None
            return

        route_key = (dep_icao, arr_icao)
        if self._door_open_bits is not None and (self._door_open_bits & _FINAL_DOORS_MASK) != 0:
            self._worldflight_doors_seen_open_for = route_key
        if route_key == self._worldflight_manifest_printed_for:
            self.logger.debug(
                "WorldFlight passenger manifest: already printed (or confirmed not a "
                "WorldFlight leg) for %s-%s, skipping", dep_icao, arr_icao)
            return
        self.logger.debug(
            "WorldFlight passenger manifest: FMC route is %s-%s, checking readiness",
            dep_icao, arr_icao)
        if not self._is_ready_for_worldflight_manifest(route_key):
            return

        try:
            data = await self._fetch_worldflight_passengers(session, dep_icao, arr_icao)
        except (aiohttp.ClientError, OSError, ValueError) as exc:
            self.logger.debug(
                "WorldFlight passenger manifest: fetch failed for %s-%s: %s",
                dep_icao, arr_icao, exc)
            return  # transient - leave printed_for alone, retry on the next check

        if data is None:
            self.logger.debug(
                "WorldFlight passenger manifest: %s-%s is not a WorldFlight leg",
                dep_icao, arr_icao)
            self._worldflight_manifest_printed_for = route_key
            return

        flight_code = data.get("flight", "?")
        passengers = data.get("passengers", [])
        self._print_worldflight_manifest(flight_code, dep_icao, arr_icao, passengers)
        self._worldflight_manifest_printed_for = route_key
        self.logger.info(
            "Printed WorldFlight passenger manifest for %s (%s-%s), %d passenger(s)",
            flight_code, dep_icao, arr_icao, len(passengers))

    async def worldflight_passenger_manifest_coro(self):
        """Periodically check whether to print the WorldFlight passenger manifest.

        See _maybe_print_worldflight_manifest() for the conditions.
        """
        try:
            self.logger.debug("Starting %s", inspect.currentframe().f_code.co_name)
            async with aiohttp.ClientSession() as session:
                while True:
                    await asyncio.sleep(_WORLDFLIGHT_MANIFEST_CHECK_INTERVAL_S)
                    await self._maybe_print_worldflight_manifest(session)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical(
                "Unhandled exception %s in %s, shutting down",
                exc, inspect.currentframe().f_code.co_name)
            self.logger.critical(traceback.format_exc())

    async def monitor_coro(self):  # pylint: disable=too-many-branches
        """Monitor the coroutines and start/restart as needed."""
        try:
            self.logger.debug("Starting %s", inspect.currentframe().f_code.co_name)
            while True:
                running = []
                tasks_ended = set()
                for task in self.tasks:
                    done = task.done()
                    if done:
                        tasks_ended.add(task)
                        exc = task.exception()
                        if exc is None:
                            self.logger.info("Task %s ended peacefully", task.get_name())
                        else:
                            self.logger.info("Task %s ended: %s", task.get_name(), exc)
                    else:
                        running.append(task.get_name())
                for task in tasks_ended:
                    self.tasks.discard(task)

                all_coros = [
                    ("PSXConnection", self.get_psx_connection_coro),
                    ("PushLoop", self.push_loop_coro),
                ]
                if self.args.upload_autosave_from:
                    all_coros.append(
                        ("AutosaveMonitor", self._monitor_autosave_coro))
                if self.args.vpilot_api:
                    all_coros.append(("VpilotTraffic", self.vpilot_traffic_coro))
                if self.args.worldflight_shop_alerts:
                    all_coros.append(
                        ("WorldFlightShop", self.worldflight_shop_coro))
                    all_coros.append(
                        ("WorldFlightManifest", self.worldflight_passenger_manifest_coro))
                for name, coro_fn in all_coros:
                    if name not in running:
                        self.logger.info("Starting %s ...", name)
                        task = self.taskgroup.create_task(coro_fn(), name=name)
                        self.tasks.add(task)
                        self.logger.info("Started %s.", name)

                self.logger.debug("Running tasks: %s", running)
                await asyncio.sleep(5.0)

        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical(
                "Unhandled exception %s in %s, shutting down",
                exc, inspect.currentframe().f_code.co_name)
            self.logger.critical(traceback.format_exc())

    def handle_args(self):
        """Parse command-line arguments, prompting for missing required values."""
        parser = argparse.ArgumentParser(
            prog=__MYNAME__,
            description=__MY_DESCRIPTION__,
            formatter_class=argparse.ArgumentDefaultsHelpFormatter)
        parser.add_argument(
            '--psx-host',
            type=str, action='store', default='127.0.0.1',
            help="Hostname or IP of the PSX main server or router to connect to.",
        )
        parser.add_argument(
            '--psx-port',
            type=int, action='store', default=10747,
            help="Port of the PSX main server or router.",
        )
        parser.add_argument(
            '--psx-port-override',
            type=int, action='store', default=None, metavar='PORT',
            help="Override --psx-port with this value (a warning is printed). "
                 "Used by start_scripts to force connecting to the correct router port.",
        )
        parser.add_argument(
            '--portal-url',
            type=str, action='store', default='https://mkro.se/flightcentre',
            help="PSCC Flight Centre portal URL.",
        )
        parser.add_argument(
            '--logon-code',
            type=str, action='store', default=None, dest='logon_code',
            help="Logon code from the 'My sim' page on the portal. "
                 "Remembered per --portal-url in .frankenpush_cache.json after first use; "
                 "omit this option on subsequent runs to use the cached value.",
        )
        parser.add_argument(
            '--logon-code-file',
            type=str, action='store', default=None, metavar='FILE',
            help="Read the logon code from this file instead (it then isn't in the process list "
                 "or the start script); the same file frankenweather's --logon-code-file reads. "
                 "Remembered like --logon-code.",
        )
        parser.add_argument(
            '--logon-key',
            type=str, action='store', default=None, dest='logon_code',
            help="Deprecated alias for --logon-code.",
        )
        parser.add_argument(
            '--upload-autosave-from',
            type=str, action='store', default=None, metavar='PATH',
            help="Path to the PSX Situations directory. Monitors -Autosaved[A].situ "
                 "and -Autosaved[B].situ and uploads them to Flight Centre when they "
                 "change (PSX saves every ~3.5 minutes).",
        )
        parser.add_argument(
            '--simevents',
            action='store_true',
            help="Forward SIMEVENTS from the router to Flight Centre.",
        )
        parser.add_argument(
            '--vpilot-api', type=str, default=None, metavar='URL',
            help="Send the traffic vPilot knows about to Flight Centre's PinguEye (opt-in): "
                 "the PSX.NET.vPilot plugin's event stream on the MSFS PC, e.g. "
                 "ws://192.168.1.20:10781/api/v1/events. Sent only while Flight Centre "
                 "asks for it and the aircraft is airborne.",
        )
        parser.add_argument(
            '--vpilot-api-host', type=str, default=None, metavar='HOST:PORT',
            help=argparse.SUPPRESS)   # Host header through a tunnel (the plugin checks it)
        parser.add_argument(
            '--formation-autopilot', action='store_true',
            help="Accept steering commands from Flight Centre's PinguEye formation "
                 "autopilot (opt-in): it then turns the MCP heading, speed, altitude and "
                 "V/S knobs (and switches between ALT HOLD and V/S) to fly into formation, "
                 "only while CMD C is engaged with SPD, HDG SEL, ALT or V/S and the bank "
                 "limit at AUTO. See docs/frankenpush.md.")
        parser.add_argument(
            '--allow-cargo-loading', action='store_true',
            help="Let Flight Centre's Cargo page load the aircraft (opt-in): on the ground it "
                 "then sets PSX's zero fuel weight and CG after each loading step and opens "
                 "and closes the nose and cargo doors (only while an EXT PWR or APU GEN is "
                 "available, powering the cargo handling bus). Weights, CG, fuel, doors and "
                 "power are reported in the telemetry. See docs/frankenpush.md.")
        parser.add_argument(
            '--worldflight-shop-alerts',
            action='store_true',
            help="Show an EICAS master caution alert when a purchase is made in the "
                 "WorldFlight musical web shop, and print the WorldFlight passenger "
                 "manifest on the AIDS printer once ready for departure (FMC route "
                 "matches a WorldFlight leg, callsign BAN32N, stationary, L1/L2 closed).",
        )
        parser.add_argument(
            '--worldflight-shop-check-interval',
            type=float, action='store', default=60.0, metavar='SECONDS',
            help="How often to check the WorldFlight shop for new purchases.",
        )
        parser.add_argument(
            '--show-sent-to-fc',
            action='store_true',
            help="Print each update sent to Flight Centre (useful for troubleshooting).",
        )
        parser.add_argument(
            '--debug',
            action='store_true',
            help="Print more debug info.",
        )
        parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
        self.args = parser.parse_args()
        if self.args.psx_port_override is not None:
            if self.args.psx_port_override != self.args.psx_port:
                print(f"WARNING: --psx-port-override={self.args.psx_port_override} "
                      f"overrides --psx-port={self.args.psx_port}", file=sys.stderr)
            self.args.psx_port = self.args.psx_port_override

        if not self.args.logon_code and self.args.logon_code_file:
            try:
                with open(pathlib.Path(self.args.logon_code_file).expanduser(),
                          encoding="utf-8") as fh:
                    self.args.logon_code = fh.read().strip() or None
            except OSError as exc:
                print(f"ERROR: --logon-code-file {self.args.logon_code_file}: {exc}",
                      file=sys.stderr)
                sys.exit(1)
            if not self.args.logon_code:
                print(f"ERROR: --logon-code-file {self.args.logon_code_file} is empty",
                      file=sys.stderr)
                sys.exit(1)
        if self.args.logon_code:
            # Explicitly provided — persist for future runs.
            _save_cached_logon_code(self.args.portal_url, self.args.logon_code)
        else:
            cached = _load_cached_logon_code(self.args.portal_url)
            if cached:
                print(f"Using cached logon code from {_CACHE_FILE.name}.")
                self.args.logon_code = cached
            else:
                print("Enter the logon code shown on the 'My sim' page of the portal.")
                self.args.logon_code = input("Logon code: ").strip()
                _save_cached_logon_code(self.args.portal_url, self.args.logon_code)

    async def run(self):
        """Start everything."""
        self.handle_args()
        self._formation = fp_formation.Formation(self.args.formation_autopilot)

        log_format = "%(asctime)s: %(message)s"
        logging.Formatter.converter = time.gmtime    # log times in UTC, like every psxhacks log
        logging.basicConfig(
            format=log_format,
            level=logging.INFO,
            datefmt="%H:%M:%SZ",
            handlers=[logging.StreamHandler(sys.stdout)],
        )
        self.logger = logging.getLogger(__MYNAME__)
        if self.args.debug:
            self.logger.setLevel(logging.DEBUG)
            asyncio.get_event_loop().set_debug(True)
        if self.args.allow_cargo_loading:
            self.logger.info("Cargo loading allowed (--allow-cargo-loading): Flight Centre may set "
                             "ZFW, CG and the cargo doors on the ground")

        print(f"frankenpush version {__version__} starting")
        print(f"Connecting to PSX at {self.args.psx_host}:{self.args.psx_port}")
        print(f"Pushing to portal at {self.args.portal_url.rstrip('/')}/ws/push")
        print(f"FRDP peer: {self.args.psx_host}:{self.args.psx_port}")
        print("Press Ctrl+C to stop.")

        async with asyncio.TaskGroup() as self.taskgroup:
            task = self.taskgroup.create_task(self.monitor_coro(), name="Monitor")
            self.tasks.add(task)
        print("All tasks completed.")


if __name__ == '__main__':
    try:
        asyncio.run(Script().run())
    except Exception:  # pylint: disable=broad-exception-caught
        traceback.print_exc()
        input("An error occurred, press Enter to continue...")
    except SystemExit as exc:
        if exc.code not in (None, 0):
            input("Press Enter to continue...")
