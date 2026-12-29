"""A protocol-aware PSX router."""
# pylint: disable=invalid-name,too-many-lines,fixme
from __future__ import annotations
import _thread
import argparse
import asyncio
import collections
import hashlib
import hmac
import itertools
import json
import logging
import logging.handlers
import datetime
import math
import os
import pathlib
import random
import re
import secrets
import signal
import statistics
import subprocess
import threading
import string
import sys
import time
import traceback
import uuid
import queue

from frankenrouter import config
from frankenrouter import connection
from frankenrouter import variables
from frankenrouter import routercache
from frankenrouter import navdata
from frankenrouter import orchestration
from frankenrouter import stale_traffic
from frankenrouter import cdumenus
from frankenrouter import crewalertness
from frankenrouter import logcompress
from frankenrouter import seats

from frankenrouter.rules import (
    RulesAction, RulesCode, Rules, START_PRIVATE_WINDOW_S, FLIGHT_CONTROL_INPUT_KEYWORDS)
from frankenrouter.webapi import RouterWebAPI

# Add psxhacks root to sys.path so fw_webui (first-party, at the root) can be imported.
_PSXHACKS = str(pathlib.Path(__file__).parent.parent)
if _PSXHACKS not in sys.path:
    sys.path.insert(0, _PSXHACKS)

import fw_webui as _fw_webui  # noqa: E402  pylint: disable=wrong-import-position
from psxhacks_version import get_version  # noqa: E402  pylint: disable=wrong-import-position

try:
    import win32api as _win32api  # pylint: disable=import-error
    import win32con as _win32con  # pylint: disable=import-error
except ImportError:
    _win32api = None
    _win32con = None


__MYNAME__ = 'frankenrouter'
__MY_DESCRIPTION__ = 'A PSX Router'

__VERSION__ = get_version('frankenrouter', __file__)

# If we have no upstream connection and no cached data, assume this
# version.
PSX_DEFAULT_VERSION = '10.191 NG'

# Buffer size (bytes) for asyncio stream readers (both upstream and client
# connections)
READ_BUFFER_SIZE = 1048576

# How often to perform housekeeping tasks (s)
HOUSEKEEPING_INTERVAL = 10
# Weather-zone writes to Orchestration clients ([filtering] orchestration_names):
# frankenweather's announced delay counts this long, its WxMode feed for a zone this long
ORCHESTRATION_DELAY_STALE_S = 90.0
ORCHESTRATION_FEED_FRESH_S = 15.0   # frankenweather sends CBFEED every 5 s

# Command line options that have been removed. Each is still registered
# with argparse (hidden from --help via SUPPRESS) purely so scripts/configs
# still passing it get a deprecation warning instead of a hard argparse
# failure, rather than being silently accepted or rejected outright.
# When removing a command line option, add it here instead of just
# deleting its add_argument() call.
DEPRECATED_ARGS = [
    ('no_state_cache_file',
     "--no-state-cache-file is deprecated and has no effect."
     " The router cache is now always in-memory only and never persisted to disk."),
    ('use_state_cache',
     "--use-state-cache is deprecated and has no effect."
     " The router cache is now always in-memory only and never persisted to disk."),
    ('state_cache_file',
     "--state-cache-file is deprecated and has no effect."
     " The router cache is now always in-memory only and never persisted to disk."),
    ('forward_please_be_so_kind_and_quit_upstream',
     "--forward-please-be-so-kind-and-quit-upstream is deprecated and has no effect."
     " pleaseBeSoKindAndQuit is always forwarded normally."),
    ('read_buffer_size',
     "--read-buffer-size is deprecated and has no effect."
     " The read buffer size is now a fixed internal value."),
    ('housekeeping_interval',
     "--housekeeping-interval is deprecated and has no effect."
     " The housekeeping interval is now a fixed internal value."),
    ('upstream_interactive',
     "--upstream-interactive is deprecated and has no effect."
     " Edit the config file to change upstream connection details."),
]

# Status display static config
HEADER_LINE_LENGTH = 126

# How often to check the RTT to upstream and client frankenrouters
FRDP_PING_INTERVAL = 5.0

# How often to send FRDP ROUTERINFO (also sent after certain events, e.g router connects to network)
FRDP_ROUTERINFO_INTERVAL = 10.0

# How often to send FRDP SHAREDINFO (also sent after certain events, e.g router connects to network)
FRDP_SHAREDINFO_INTERVAL = 10.0
# A seated sim that disconnects keeps its seat this long (reconnects are common)
SEAT_GRACE_S = 120.0

# A client sending TfcPos at least this often counts as a traffic sender
# (see Frankenrouter._traffic_sender_errors())
TRAFFIC_SENDER_WINDOW_S = 60.0
TRAFFIC_SENDER_MIN_COUNT = 3
# How long the crew alertness monitor's test (PILOT RESPONSE warning and
# sound) stays up, unless crew input clears it first
CREW_ALERTNESS_TEST_S = 30.0
# A slave router shows (ROUTER) in its sim after this long without its master
NO_UPSTREAM_WARNING_S = 10.0
# MastWarnCp/MastWarnFo (Qh114/Qh115) bit for the MASTER WARNING light on
# (PSX sends 128 with a free warning; a push adds 1, and PSX answers 0)
MASTER_WARNING_LIGHT = 128

# Keep 300 seconds of RTT data for the statistics in the status display
FRDP_KEEP_RTT_SAMPLES = 300

# Keep 300 seconds (monitor_task() samples once per second) of CPU
# starvation data for the statistics in the status display
MONITOR_KEEP_SAMPLES = 300

# A PSX main server instance in cruise will generate ~12 messages per
# second (measured during 1.5h flight). Keeping data on the last 10000
# messages will give us 1-15 minutes of data, should be enough.
VARIABLE_STATS_BUFFER_SIZE = 10000

# What to send to PSX to get it to start using its own elevation
# database again, and how long to wait after the last elevation update
# before sending it (seconds)
PSX_RESUME_ELEVATION = "-999999"
PSX_RESUME_ELEVATION_AFTER = 60

# How often to sent master caution if filter status is bad
FILTER_WARNING_INTERVAL = 60


def _enforce_qi201_tfcmode(current):
    """Qi201 (TfcMode) must be 1 (external control) -- vPilot always injects traffic."""
    return None if current == 1 else 1


def _enforce_qs445_atis(current):
    """Qs445 (Atis) must start with "_" (ATIS off); the rest is per-pilot records, untouched."""
    if isinstance(current, str) and current.startswith("_"):
        return None
    rest = current[1:] if isinstance(current, str) and current else ""
    return "_" + rest


def _enforce_qi202_tfcbits(current):
    """Qi202 (TfcBits) bit 1 ("Collision causes damage") must be off.

    With VATSIM traffic it breaks the aircraft out of the blue, even on
    the ground: on 2026-11-03 five PSX instances of a slave sim parked at
    the gate gave the master a cabin explosion, hydraulic leaks, engine
    FOD and compressor stalls at once.
    """
    return current & ~2 if current & 2 else None


# PSX settings a master-sim router must keep at a known-good value,
# regardless of how they got changed (a situ load reverting them is the
# main concern, but this also covers e.g. someone poking at PSX's own
# config UI) -- see _housekeeping_enforce_settings(). Only ever add a
# setting here if it's one we never want to see at anything but this one
# value; this is not a general-purpose config-sync mechanism. Each
# function takes the cache's current value and returns None if it's
# already fine, or the corrected value to write if not.
ENFORCED_SETTINGS = {
    "Qi201": _enforce_qi201_tfcmode,
    "Qs445": _enforce_qs445_atis,
    "Qi202": _enforce_qi202_tfcbits,
}

# How long a connection may sit as "auth pending" (no access and no
# self-announced name) before housekeeping closes and purges it.
AUTH_PENDING_TIMEOUT = 30.0

# How long to wait, before and after loading the known-good situ, around
# [psx] known_good_situ_enabled -- see
# Frankenrouter._load_known_good_situ() and its two callers.
KNOWN_GOOD_SITU_DELAY = 5.0

# Basic Mode (router started with no options and no config file -- the
# double-clicked EXE of a first-time shared cockpit flyer): all setup
# happens on this web page instead of the console. See main().
BASIC_MODE_LISTEN_PORT = 10747
BASIC_MODE_REST_API_PORT = 8747
BASIC_MODE_DEFAULT_UPSTREAM_PORT = 10748
BASIC_MODE_URL = f"http://localhost:{BASIC_MODE_REST_API_PORT}/basicmode/"
BASIC_MODE_ROUTER_NAME = "basicrouter"
# How often listener_task() retries binding the listen port in Basic Mode
# (it's usually busy because the user's PSX main server is still running).
BASIC_MODE_BIND_RETRY_S = 5.0

# The "Description=...^-^-^-^ End of description ^-^-^-^" block in a .situ
# file can be several lines; _load_known_good_situ() skips all of it,
# recognising the end by this exact marker line.
KNOWN_GOOD_SITU_DESCRIPTION_END_MARKER = '^-^-^-^ End of description ^-^-^-^'

# Cache keywords _load_known_good_situ() preserves across its
# self.cache.clear() rather than letting them be wiped. These are
# connection-level protocol fields, not PSX variables -- a .situ file
# never contains them as plain data (confirmed: the only place
# "version" appears in one is the bracketed "[Version 10.195]" header
# line, which is skipped as non-data, same as every other bracketed
# line), so once cleared there is nothing in the situ file to restore
# them. Left genuinely missing, they stay missing until the next
# client connect, at which point client_add_to_network() may paper
# over the gap with a stale fallback (e.g. PSX_DEFAULT_VERSION) instead
# of the real upstream's actual value. Start minimal; only add a
# keyword here if the same problem turns up for it too.
KNOWN_GOOD_SITU_PRESERVE_KEYWORDS = frozenset({'version'})


def _known_good_situ_path():
    """Return the path to the bundled router/known-good.situ file.

    Resolved relative to sys._MEIPASS (the PyInstaller bundle root) when
    frozen -- see frankenrouter.spec's datas -- or relative to this
    script's own directory when run from source.
    """
    if getattr(sys, 'frozen', False):
        base_dir = pathlib.Path(sys._MEIPASS)  # pylint: disable=protected-access,no-member
    else:
        base_dir = pathlib.Path(__file__).resolve().parent
    return base_dir / 'known-good.situ'


# Seconds to wait after all IRSes reach ≥60000 before broadcasting the alignment fix
IRS_ALIGN_FIX_DELAY = 5.0

# Value broadcast to upstream and all clients once IRSes are confirmed aligned
IRS_ALIGN_FIX_VALUE = 'Qs355=102000;102000;102000'

# Display name a client must use to receive the spoofed (rather than true)
# GPS position in outgoing Qs121 messages, when gps_spoofing_egress is enabled.
GPS_SPOOFED_CLIENT_NAME = "PSX SimLink Bridge"

# Named decoy positions cycled through while GPS is jammed (see
# _broadcast_qs121_with_spoofing()). Simply withholding Qs121 during jamming
# would leave the spoofed client's chart position frozen in place, which is
# itself a giveaway that something is wrong, so instead it sees a
# slowly-changing mix of the true position and these decoys.
GPS_JAM_DECOY_POSITIONS = [
    ("Null Island", 0.0, 0.0),
    ("North Pole", 90.0, 0.0),
    ("South Pole", -90.0, 0.0),
    ("Linkoping, Sweden", 58.4109, 15.6216),
    ("Farnborough, UK", 51.2903, -0.7695),
    ("Haarlem, Netherlands", 52.3874, 4.6462),
    ("Punta Arenas, Chile", -53.1638, -70.9171),
]

# How long each GPS jamming decoy position (or the true position) is shown
# before switching to a different one, randomized within this range so it
# doesn't feel mechanical. This is real-world elapsed time (time.perf_counter()),
# deliberately not tied to how often Qs121 happens to be broadcast -- PSX
# sends it at up to 5Hz while moving but only ~1Hz via the keepalive in
# _housekeeping_refresh_qs121() while stationary, so a per-broadcast
# probability would make the dwell time swing wildly with aircraft state.
GPS_JAM_DWELL_MIN_S = 60.0
GPS_JAM_DWELL_MAX_S = 300.0

# Sim event batching: how often to send SIMEVENTS to the network (seconds)
_SIMEVENTS_BATCH_INTERVAL = 10.0
# Maximum number of events to keep in the in-memory log (all routers combined)
_SIMEVENTS_MAX_ALL = 2000

# addon= namespaces originated by psxhacks itself (as opposed to third-party
# addons like vPilot or PSXNETVATSIM). These can carry large payloads (e.g.
# FRANKENWEATHER:WINDSTATE, FRANKENROUTER:SHAREDINFO) that a
# "nolong" client has explicitly said it cannot handle -- see the PSX
# "nolong" keyword and Client.nolong -- so all addon= traffic in these
# namespaces is withheld from such clients, regardless of a given message's
# actual current length.
_NOLONG_FILTERED_ADDONS = frozenset({
    'FRANKENROUTER', 'FRANKENWEATHER', 'FRANKENCDUPROXY', 'FRANKENMSFSBRIDGE',
})


def _is_own_addon_message(line):
    """Return True if line is an addon= message in one of our own namespaces."""
    if not line.startswith('addon='):
        return False
    addon_name = line[len('addon='):].split(':', 1)[0]
    return addon_name in _NOLONG_FILTERED_ADDONS


# Addon client patterns checked on the master router.
# More than one match is always a critical error.
MASTER_ADDON_PATTERNS = [
    r'.*(BA ACARS|BACARS).*',
    r'.*WEATHER.*',
    r'.*TANKER.*',
    # Two CMC-PSX echo each other's MCP push values (VNAV/LOC) in an
    # endless loop, hundreds of messages a second (WorldFlight 2026-11-01)
    r'.*CMC-PSX.*',
]


# Rough local-time-of-day phase at a given longitude, keyed by the local
# solar hour (longitude/15 -- 15 degrees per hour -- offset from UTC) at
# which that phase starts. No timezone database involved, deliberately:
# this is solar time, not civil time, so it ignores DST/zone boundaries
# entirely -- close enough for "what's it like down there right now" at
# a glance. Sorted ascending; "night" appears at both ends to wrap around
# midnight. See Frankenrouter._local_time_phase_str().
_TIME_PHASES = (
    (0.0, "night"),
    (5.0, "early morning"),
    (7.0, "morning"),
    (10.0, "mid-morning"),
    (11.0, "lunchtime"),
    (13.5, "afternoon"),
    (18.0, "evening"),
    (20.0, "late evening"),
    (22.0, "night"),
)


def trimstring(longname, maxlen=11, sep=".."):
    """Shorten string."""
    if not isinstance(longname, str):
        return longname
    if len(longname) <= maxlen:
        return longname
    length = int((maxlen - len(sep)) / 2)
    return longname[:length] + sep + longname[-length:]


class Frankenrouter():  # pylint: disable=too-many-instance-attributes,too-many-public-methods,too-many-statements
    """Replaces the PSX USB subsystem."""

    def __init__(self):
        """Initialize the class."""
        self.uuid = None
        self.args = None
        self.navdata = navdata.UNKNOWN
        # Routers whose unknown navdata the master has logged (_navdata_check())
        self.navdata_unknown_logged: set = set()
        self.config = None
        self.logger = None
        self.traffic_logger = None
        self.simevents_logger = None
        self.variables = None
        self.cache = None
        self.messagequeue_from_upstream = asyncio.Queue(maxsize=0)
        self.messagequeue_from_clients = asyncio.Queue(maxsize=0)
        self.taskgroup = None
        self.shutting_down = False
        self.tasks = set()
        # The toplevel coroutines we will be running
        self.bootstrap_task = 'Router Monitor'
        self.subsystems = {
            'Router Monitor': {
                'func': self.monitor_task,
                'kwargs': {},
            },
            'Client Listener': {
                'func': self.listener_task,
                'kwargs': {},
            },
            'Upstream Connector': {
                'func': self.upstream_connector_task,
                'kwargs': {},
            },
            'Forward From Upstream': {
                'func': self.forwarder_task,
                'kwargs': {
                    'messagequeue': self.messagequeue_from_upstream,
                },
            },
            'Forward From Clients': {
                'func': self.forwarder_task,
                'kwargs': {
                    'messagequeue': self.messagequeue_from_clients,
                },
            },
            'FRDP Sender': {
                'func': self.frdp_send_task,
                'kwargs': {},
            },
            'Status Display': {
                'func': self.status_display_task,
                'kwargs': {},
            },
            'Housekeeping': {
                'func': self.housekeeping_task,
                'kwargs': {},
            },
            'REST API': {
                'func': self.api_task,
                'kwargs': {},
            },
            'Orchestration Delay': {
                'func': self.orchestration_delay_task,
                'kwargs': {},
            },
            'Orchestration Feed': {
                'func': self.orchestration_feed_task,
                'kwargs': {},
            },
        }
        self.clients = {}
        self.upstream = None
        self.upstream_connections = 0
        # Clients that draw PSX's CBs elsewhere ([filtering] orchestration_names):
        # the delay and rate frankenweather last announced (s, Hz,
        # time.perf_counter()), when each zone's CBFEED last came, the drifting
        # zones (zone -> (CBFEED zone, its TimeEarth ms, time.perf_counter() it
        # came, time.perf_counter() first seen)), and the delayed lines for
        # them (time.perf_counter() due, line), sent in order by
        # orchestration_delay_task()
        self._orchestration_delay = (0.0, 5.0, 0.0)
        self._orchestration_feed_at = {}
        self._orchestration_zones = {}
        self._orchestration_accel = 1.0   # PSX's time acceleration, from the CBFEED
        self._orchestration_queue = collections.deque()
        self._orchestration_queued = asyncio.Event()
        # Addon CDU menu prompts registered through us ([filtering] cdu_menu_tracking)
        self.cdu_menus = cdumenus.CduMenus()
        # Crew alertness monitor ([crew_alertness], master only), set up in main()
        self.crew_alertness = None
        self._crew_alertness_sound_sent = 0.0
        # Slave router without its master: since when (monotonic), and
        # whether we've put up the (ROUTER) warning in our sim
        self._upstream_lost_at = None
        self._no_upstream_warning_shown = False
        # sharedinfo field -> the elevation/traffic source sim removed when it
        # left the network, to restore when it's back (_housekeeping_remove_stale_masters)
        self._previous_sources = {}
        # The Test button (web UI, FRDP): PILOT RESPONSE as a warning, with
        # the sound, until crew input or CREW_ALERTNESS_TEST_S: 'pending',
        # then the time it ends
        self._crew_alertness_test = None
        # Latches True once maybe_sync_clock_from_upstream_skew() has
        # tried (successfully or not) for the current upstream
        # connection; reset in reset_after_upstream_connect().
        self._clock_sync_attempted = False
        # True whenever a 'slave' router is about to attempt an upstream
        # connection (including the very first one) without having yet
        # loaded the known-good situ for this disconnected period --
        # see upstream_connector_task() and close_upstream_connection().
        # Only meaningful when [psx] known_good_situ_enabled
        # is set; otherwise never consulted.
        self._known_good_situ_pending = True
        # Set True by a FRDP DISCONNECT_SIM message targeting us (slave only)
        # to make upstream_connector_task sit idle instead of reconnecting.
        # Cleared on a successful reconnect or by the "Reconnect to last
        # upstream" button.
        self.upstream_disabled = False
        self.upstream_disabled_reason = None
        self.upstream_disabled_by = None
        # Basic Mode state (see main() and the /basicmode/ web page).
        # In Basic Mode the upstream starts disabled (idle) until the user
        # presses Connect on the web page.
        self.basic_mode = False
        # Basic Mode keeps the console quiet until the upstream connection
        # is established (data flowing), then switches to the normal
        # console log and status display -- see status_display_task().
        self.basic_mode_console_on = False
        self.console_handler = None
        # Why we are shutting down, for the final console message when it
        # wasn't actually a Ctrl-C (e.g. the web interface's Shutdown
        # button, which raises SIGINT to get the same graceful shutdown)
        self.shutdown_reason = None
        # True when the web API asked for the shutdown (no Enter prompt then)
        self.shutdown_api = False
        # For the web interface, which can't import it from this script
        self.version = __VERSION__
        # Why the listen port could not be bound (None once bound).
        self.listen_error = None
        # Last upstream connection problem, for the Basic Mode page.
        self.upstream_last_error = None
        # Set to wake upstream_connector_task() from its retry backoff
        # immediately (e.g. the user just pressed Connect).
        self.upstream_wakeup = asyncio.Event()
        self.log_traffic_filename = None
        self.start_time = int(time.time())
        self.allowed_clients = {}
        self.proxy_server = None
        self.api_server = None
        self.next_client_id = 1
        self.starttime = time.perf_counter()
        self.status_display_requested = False
        self.frdp_routerinfo_requested = False
        self.frdp_sharedinfo_requested = False
        self.frankenweather_state: dict = None
        # frankenpilot's latest addon=FRANKENPILOT:STATE (the /frankenpilot page)
        self.frankenpilot_state: dict = None
        self.frankenpilot_received_at = 0.0
        self.frankenweather_received_at: float = 0.0
        self.frankenweather_turbstate: dict = None
        self.frankenweather_turbstate_received_at: float = 0.0
        self.frankenweather_windstate: dict = None
        self.frankenweather_windstate_received_at: float = 0.0
        self.frankenweather_sigmetstate: dict = None
        self.frankenweather_sigmetstate_received_at: float = 0.0
        # Latest parsed SIGMET download (FRANKENWEATHER:SIGMETJSON), served
        # on /api/sigmet/latest/json
        self.frankenweather_sigmetjson: dict = None
        self.frankenweather_sigmetjson_received_at: float = 0.0
        self.frankencontrol_status: dict = None
        self.frankencontrol_status_received_at: float = 0.0
        self.upstream_reconnect_requested = False
        self.longest_destination_string = 0
        self.rules = Rules(self)
        self.blocklist = set()
        # Recent new-connection timestamps per source IP, for
        # _check_connection_rate_limit() (see max_new_connections_per_minute_per_ip).
        self._recent_connection_times = {}
        self.session_password = None
        self.observer_session_password = None
        self.observer_mode = False
        self.vpilot_status = None       # our sim's PSX.NET.VPILOT.STATUS (note_vpilot_status())
        self.vpilot_status_at = None
        self.geovr_state = None         # (state, callsign, time) from PSX.NET.VATSIM
        self.vatsim_mode_reported = 'unknown'
        # Seat assignment (seats.py): when a seated sim was last missing (master),
        # and the seat this sim last acted on (slave: SELECT_ACP/layout sent)
        self.seat_missing_since = {}
        self.own_seat_applied = None
        self.seat_acp_sent = set()

        # Sim event log: all_sim_events holds events from this and all remote routers.
        # _simevents_pending accumulates local events not yet broadcast to the network.
        self.all_sim_events = collections.deque(maxlen=_SIMEVENTS_MAX_ALL)
        self._simevents_pending = []
        self._simevents_last_sent = 0.0
        self._sim_events_clients_recorded = set()
        self._simevents_keywords = frozenset()  # set in main() after variables are loaded
        # {key: {'value': str, 'prev': str|None, 'since': perf_counter}}
        # Populated on every MCP window change; housekeeping logs after 5s of stability.
        self._mcp_window_pending = {}

        # IRS alignment fix: timestamp when all three IRSes first reached ≥60000,
        # and whether we have already sent the fix for this alignment cycle.
        self._irs_all_aligned_since = None
        self._irs_fix_sent = False

        # Keep track of when we last sent a filter state warning to EICAS
        self.filter_warning_sent = 0

        # The FRDP protocol version. We bump this every time we make
        # incompatble changes to the FRDP/FRANKENROUTER
        # messages. Routers with a different version will be
        # disconnected from the network.
        self.frdp_version = 1

        # Track when we last started welcoming a client. We can then
        # use this timestamp to e.g filter out variables that some
        # clients might be sensitive to receiving while running
        # normally.
        self.last_client_connected = 0.0

        # Track when we last sent a bang reply (mostly to not complain
        # about forwarding delays since they are expected during a
        # bang reply)
        self.last_bang = 0.0

        # When the aircraft was last repositioned (Rules.note_reposition()),
        # and the elevation spike being dropped (Rules.elevation_spike_check())
        self.last_reposition = 0.0
        self.elev_spike = None

        # Variables that we re-initialize after upstream (re)connection
        self.last_load1 = None
        self.last_load3 = 0.0
        self.variable_stats_buffer = None
        self.routerinfo = None
        self.sharedinfo = None
        self.start_sent_at = None
        self.jettison_resync_sent_at = None
        self.last_frdp_routerinfo = None
        self.last_frdp_sharedinfo = None

        self.reset_after_upstream_connect()

        # Statistics buffer for network write and log performance
        self.message_write_times = collections.deque(maxlen=1000)
        self.log_times = collections.deque(maxlen=1000)

        self.writes_counter = collections.deque(maxlen=60)
        self.message_counter = collections.deque(maxlen=60)

        # Stale traffic fix (temporary vPilot workaround): None = the
        # config's value, else set at runtime on /utils/stale_traffic (not
        # saved), see stale_traffic_limit()
        self.stale_traffic_seconds = None
        self.stale_traffic_last_on = None   # the last value it was switched on with, for the form
        self.stale_traffic_log = collections.deque(maxlen=20)

        # Status of local traffic and elevation ingress filters - safe defaults set
        self.filter_traffic = True
        self.filter_elevation = True

        # Experimental load_marker_pause feature state (see
        # config.performance.load_marker_pause_enabled/_delay and
        # _pause_for_load_marker()). Safe default; actually seeded from
        # config once it is loaded, in main() -- see the comment there.
        self.load_marker_pause_enabled = False
        self.load_marker_pause_delay = 0.1

        # Keep track of our Qs121 keepalive
        self.qs121_keepalive_last_warning = 0.0
        self.qs121_keepalive_flip = False

        # monitor_task()'s per-second delay/starvation samples, for the
        # status display (see print_status()). Not reset at upstream
        # reconnect -- this is about this process/PC's own health, not
        # about any one connection.
        self.monitor_delay_samples = []
        self.monitor_starvation_samples = []

        # Set to True the first time the upstream sends load3 (welcome complete).
        # Never reset after that; used by listener_task to gate client connections.
        self.upstream_ever_welcomed = False

        # GPS spoofing egress feature state (see _update_gps_spoof_state()).
        # Only meaningful/updated while config.psx.gps_spoofing_egress is set.
        self.gps_spoof_active = False
        self.gps_jam_active = False
        self.gps_spoofed_lat = None
        self.gps_spoofed_lon = None
        self.gps_spoofed_alt_ft = None
        self.gps_spoof_bearing_deg = None
        self.gps_spoof_distance_nm = None
        # GPS jamming decoy-position state (see _broadcast_qs121_with_spoofing()
        # and _maybe_switch_gps_jam_mode()). "true" shows the real position;
        # "random" shows a fresh random position rolled when that mode was
        # entered (kept fixed until the next switch); any other string names
        # an entry in GPS_JAM_DECOY_POSITIONS. next_switch_at 0.0 guarantees a
        # switch (away from the "true" default) the first time jamming starts.
        self.gps_jam_mode = "true"
        self.gps_jam_random_lat = 0.0
        self.gps_jam_random_lon = 0.0
        self.gps_jam_next_switch_at = 0.0

    def reset_after_upstream_connect(self):
        """Re-initialize certain variables after upstream connection."""
        self.last_load1 = 0.0
        self.variable_stats_buffer = []
        self.routerinfo = {}
        self.sharedinfo = {
            'master_uuid': None,
            'pilot_flying_simulator': "NO_CONTROL_LOCKS",
            'elevation_source_simulator': "NOSIM",
            'traffic_source_simulator': "NOSIM",
            'seat_left_simulator': seats.NOSIM,
            'seat_right_simulator': seats.NOSIM,
            'errors': [],
        }
        # Track when we last send the start keyword upstream
        self.start_sent_at = 0.0
        # Track when we last sent a "bang" to upstream to resync a
        # PSX-recomputed-but-not-broadcast variable (see rules.py's
        # Qi25 handling in route())
        self.jettison_resync_sent_at = 0.0
        # Track when we last sent FRDP ROUTERINFO and SHAREDINFO
        self.last_frdp_routerinfo = 0.0
        self.last_frdp_sharedinfo = 0.0
        # Give the new connection its own chance to trigger a clock sync.
        self._clock_sync_attempted = False

    def connection_state_changed(self):
        """Run when connection state has changed.

        Used to trigger a status display update, etc.
        """
        self.status_display_requested = asyncio.current_task().get_name()
        self.frdp_routerinfo_requested = asyncio.current_task().get_name()
        self.frdp_sharedinfo_requested = asyncio.current_task().get_name()

    def apply_seat_request(self, seat, sim):
        """Put sim in seat (LEFT/RIGHT/OBSERVER) in SHAREDINFO; master only.

        Return an error string, or None when applied. The master's own sim
        never has a seat (it has no pilot controls). An evicted sim moves to
        the other pilot seat if free, else becomes an observer (seats.assign()).
        """
        if self.config.identity.type != 'master':
            return "only the master router assigns seats"
        if sim == self.config.identity.simulator:
            return f"{sim} is the master sim, which never has a seat"
        left = self.sharedinfo.get('seat_left_simulator', seats.NOSIM)
        right = self.sharedinfo.get('seat_right_simulator', seats.NOSIM)
        try:
            new_left, new_right, evicted, evicted_to = seats.assign(left, right, sim, seat)
        except ValueError as exc:
            return str(exc)
        self.logger.info("SEAT: %s -> %s (left %s -> %s, right %s -> %s%s)",
                         sim, seat, left, new_left, right, new_right,
                         f", evicted {evicted} to {evicted_to}" if evicted else "")
        self._set_seats(new_left, new_right)
        return None

    def _set_seats(self, new_left, new_right):
        """Store new seat occupants in SHAREDINFO, record changes, broadcast."""
        for key, value in (('seat_left_simulator', new_left), ('seat_right_simulator', new_right)):
            prev = self.sharedinfo.get(key, seats.NOSIM)
            if value != prev:
                self.sharedinfo[key] = value
                self.record_sim_event('sharedinfo_change', field=key, value=value, prev=prev)
                self.frdp_sharedinfo_requested = True

    def note_vpilot_status(self, status):
        """Record our own sim's PSX.NET.VPILOT.STATUS (CONNECTED / DISCONNECTED)."""
        old = self.vatsim_connection()
        self.vpilot_status, self.vpilot_status_at = status, time.time()
        new = self.vatsim_connection()
        if new != old:
            self.logger.info("VATSIM: this sim is now %s (vPilot plugin: %s)", new, status)
            self.frdp_routerinfo_requested = True

    def vatsim_connection(self):
        """Return whether this sim's vPilot is connected to VATSIM: online, offline or unknown.

        From the PSX.NET.vPilot plugin's STATUS messages (every 5 s); unknown
        after 30 s without one (plugin not running).
        """
        if self.vpilot_status_at is None or time.time() - self.vpilot_status_at > 30:
            return 'unknown'
        return {'CONNECTED': 'online', 'DISCONNECTED': 'offline'}.get(self.vpilot_status,
                                                                      'unknown')

    def note_geovr_state(self, state, callsign):
        """Record our own sim's PSX.NET.VATSIM state/result (connected/disconnected, callsign)."""
        self.geovr_state = (state, callsign.strip().upper(), time.time())
        new = self.vatsim_mode()
        # Compared with the mode last reported, not recomputed: a FLT NO change
        # between two messages would make "before" already the new mode
        if new != self.vatsim_mode_reported:
            self.vatsim_mode_reported = new
            self.logger.info("VATSIM: this sim's mode is now %s (PSX.NET.VATSIM %s as %s, "
                             "FLT NO %s)", new, state, callsign, self.flight_number())
            self.frdp_routerinfo_requested = True

    def flight_number(self):
        """Return the PSX FMC flight number (FLT NO), upper case, or ''."""
        keyword = self.variables.get_keyword_for_name("FmcFltNo")
        try:
            value = self.cache.get_value(keyword) if keyword else None
        except routercache.RouterCacheException:
            value = None    # not seen yet
        return (value or '').strip().upper().strip('-')

    def vatsim_mode(self):
        """Return how this sim is connected to VATSIM: normal, observer or unknown.

        From PSX.NET.VATSIM's connection state and callsign (its answers to the
        EFB, every 5 s while an EFB runs; unknown after 30 s without one): the
        flight's callsign (FLT NO) = normal; FLT NO plus one letter = observer,
        as VATSIM asks shared-cockpit crew members who aren't the pilot to
        connect; anything else unknown. Never derived from the seat.
        """
        if self.geovr_state is None:
            return 'unknown'
        state, callsign, at = self.geovr_state
        flt = self.flight_number()
        if state != 'connected' or time.time() - at > 30 or not flt:
            return 'unknown'
        if callsign == flt:
            return 'normal'
        if len(callsign) == len(flt) + 1 and callsign.startswith(flt) and callsign[-1].isalpha():
            return 'observer'
        return 'unknown'

    def vatsim_sims(self):
        """Return {simulator name: (connection, mode)} from recent ROUTERINFO (incl. our own).

        Slave sims only: the master sim is never connected to VATSIM.
        """
        sims = {}
        for info in self.routerinfo.values():
            if 'vatsim_connection' in info and info.get('type') != 'master' and \
                    time.time() - info.get('received', 0) < 60:
                sims[info.get('simulator_name')] = (info['vatsim_connection'],
                                                    info.get('vatsim_mode', 'unknown'))
        return sims

    def master_router_version(self):
        """Return the master router's version from its ROUTERINFO (last 2 minutes), or None."""
        for info in self.routerinfo.values():
            if info.get('type') == 'master' and time.time() - info.get('received', 0) < 120:
                return info.get('version')
        return None

    def own_seat(self):
        """Return this router's sim's seat (LEFT/RIGHT/OBSERVER) per SHAREDINFO."""
        return seats.seat_of(self.sharedinfo.get('seat_left_simulator', seats.NOSIM),
                             self.sharedinfo.get('seat_right_simulator', seats.NOSIM),
                             self.config.identity.simulator)

    async def send_seat_to_local_clients(self, seat, layout=True):
        """Tell this sim's own (non-router) clients about its seat.

        PSX.NET.VATSIM's audio control panel (observer = CENTER) and, if
        [seat] send_layout, the PSX layout for the seat. Never to other
        routers: these are per-sim (rules.py also drops SELECT_ACP that
        arrives from another sim).
        """
        local = [c for c in self.clients.values() if not c.is_frankenrouter]
        if not local:
            return
        acp = {'LEFT': 'LEFT', 'RIGHT': 'RIGHT'}.get(seat, 'CENTER')
        peers = [c.peername for c in local]
        await self.client_broadcast(f"addon=PSXNETVATSIM:SELECT_ACP:{acp}", include=peers)
        if layout and self.config.seat.send_layout:
            await self.client_broadcast(f"layout={self.config.seat.layouts[seat]}", include=peers)

    async def _housekeeping_seats(self):
        """Seat housekeeping: the master's reconnect grace, a slave's local seat actions."""
        if self.config.identity.type == 'master':
            left = self.sharedinfo.get('seat_left_simulator', seats.NOSIM)
            right = self.sharedinfo.get('seat_right_simulator', seats.NOSIM)
            connected = {v.get('simulator_name') for v in self.routerinfo.values()
                         if v.get('type') == 'slave'}
            now = time.time()
            keep = set(connected)
            for sim in (left, right):
                if sim == seats.NOSIM:
                    continue
                if sim in connected:
                    self.seat_missing_since.pop(sim, None)
                    continue
                since = self.seat_missing_since.setdefault(sim, now)
                if now - since < SEAT_GRACE_S:
                    keep.add(sim)
            new_left, new_right, vacated = seats.vacate_missing(left, right, keep)
            if vacated:
                for sim in vacated:
                    self.seat_missing_since.pop(sim, None)
                self.logger.info("SEAT: %s gone for %.0f s, seat emptied",
                                 ", ".join(vacated), SEAT_GRACE_S)
                self._set_seats(new_left, new_right)
        elif self.config.identity.type == 'slave' and self.sharedinfo.get('master_uuid'):
            seat = self.own_seat()
            local = [c for c in self.clients.values() if not c.is_frankenrouter]
            if seat != self.own_seat_applied:
                self.logger.info("SEAT: this sim is now %s (was %s)", seat, self.own_seat_applied)
                self.own_seat_applied = seat
                await self.send_seat_to_local_clients(seat)
                self.seat_acp_sent = {c.client_id for c in local}
            else:
                # A client that connected later (e.g. PSX.NET.VATSIM restarted) gets
                # the audio panel too - not the layout, which only follows seat changes
                new = [c for c in local if c.client_id not in self.seat_acp_sent]
                if new:
                    acp = {'LEFT': 'LEFT', 'RIGHT': 'RIGHT'}.get(seat, 'CENTER')
                    await self.client_broadcast(f"addon=PSXNETVATSIM:SELECT_ACP:{acp}",
                                                include=[c.peername for c in new])
                    self.seat_acp_sent |= {c.client_id for c in new}

    def record_sim_event(self, event_type, ts=None, **kwargs):
        """Append a sim event to the local log and the pending broadcast list."""
        if self.config is None:
            return
        event = {
            'ts': ts if ts is not None else time.time(),
            'type': event_type,
            'sim': self.config.identity.simulator,
            'router': self.config.identity.router,
        }
        event.update(kwargs)
        self.all_sim_events.append(event)
        self._simevents_pending.append(event)
        if self.simevents_logger is not None:
            self.simevents_logger.info(self._simevents_log_line(event))

    def record_client_disconnected(self, client, reason):
        """Record client_disconnected for a client whose connection was recorded.

        Only clients with a client_connected event (see
        _sim_events_clients_recorded) get one, so a connection that never
        identified itself (e.g. a port scan) logs neither.
        """
        if self.config.filtering.cdu_menu_tracking:
            if client.is_frankenrouter and not self.routerinfo.get(client.uuid, {}).get(
                    'cdu_menu_tracking'):
                # It won't put them back when it reconnects: leave them
                kept = self.cdu_menus.forget_owner(client.client_id)
                if kept:
                    self.logger.info(
                        "Router %s (%s) disconnected; leaving its %d CDU menu prompt(s), "
                        "since it doesn't track them", client.display_name,
                        client.simulator_name, kept)
            else:
                self.cdu_menus.owner_gone(client.client_id, time.perf_counter())
        if client.client_id not in self._sim_events_clients_recorded:
            return
        self._sim_events_clients_recorded.discard(client.client_id)
        event = {
            'client_name': client.display_name,
            'reason': reason,
            'duration_s': int(time.perf_counter() - client.connected_at),
        }
        if client.is_frankenrouter:
            event['is_frankenrouter'] = True
            event['client_sim'] = client.simulator_name
        self.record_sim_event('client_disconnected', **event)

    async def _send_simevents_if_due(self):
        """Broadcast pending sim events to the network if the batch interval has elapsed."""
        if not self._simevents_pending:
            return
        if time.perf_counter() - self._simevents_last_sent < _SIMEVENTS_BATCH_INTERVAL:
            return
        payload = {
            'sim': self.config.identity.simulator,
            'router': self.config.identity.router,
            'events': self._simevents_pending,
        }
        self._simevents_pending = []
        self._simevents_last_sent = time.perf_counter()
        msg = (f"addon=FRANKENROUTER:{self.frdp_version}"
               f":SIMEVENTS:{json.dumps(payload)}")
        if self.upstream and self.upstream.is_frankenrouter:
            await self.send_to_upstream(msg)
        await self.client_broadcast(msg, exclude_non_frankenrouter=True)
        self.logger.debug("Sent SIMEVENTS batch to network")

    def handle_args(self):  # pylint: disable=too-many-statements
        """Handle command line arguments."""
        parser = argparse.ArgumentParser(
            prog='frankenrouter',
            description='A PSX router',
            formatter_class=argparse.ArgumentDefaultsHelpFormatter,
            epilog='Good luck!')
        parser.add_argument(
            '--config-file', '-f',
            type=pathlib.Path,
            action='store', default="frankenrouter.toml",
            help="The router config file",
        )
        parser.add_argument(
            '--no-basic-mode',
            action='store_true',
            help=(
                "No longer needed (kept for existing scripts): Basic Mode is"
                " only used when the router is started without any options"
                " and there is no config file with the default name."
            ),
        )
        parser.add_argument(
            '--status-interval',
            type=int, action='store', default=60,
            help="How often to print router status to terminal",
        )
        parser.add_argument(
            '--state-cache-file',
            type=str, action='store', default=None,
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--use-state-cache',
            action='store_true',
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--no-state-cache-file',
            action='store_true',
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--forward-please-be-so-kind-and-quit-upstream',
            action='store_true',
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--read-buffer-size',
            type=int, action='store', default=None,
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--housekeeping-interval',
            type=int, action='store', default=None,
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--upstream-interactive',
            action='store_true',
            help=argparse.SUPPRESS,
        )
        parser.add_argument(
            '--debug',
            action='store_true',
            help="Print more debug info. Probably only useful for development.",
        )
        parser.add_argument(
            '--log-traffic',
            action='store_true',
            help=("Deprecated: traffic logging is on by default ([log] traffic = false "
                  "turns it off)")
        )
        parser.add_argument(
            '--log-directory',
            action='store', type=str, default=None,
            help=("Override config file setting for log directory")
        )
        parser.add_argument(
            '--enable-variable-stats',
            action='store_true',
            help="Enable variable stats (experimental)",
        )
        parser.add_argument(
            '--disable-elevation-reset',
            action='store_true',
            help="Do not send Qi198=-9999999 to re-enable the PSX elevation database",
        )
        parser.add_argument(
            '--devel',
            action='store_true',
            help="Development mode: exit on Ctrl-C instead of printing a warning",
        )
        parser.add_argument(
            '--add-fake-error',
            type=str, action='store', default=None, metavar='MSG',
            help="Always include this string in the errors list (for testing).",
        )
        parser.add_argument(
            '--navdata-file',
            type=str, action='store', default=navdata.NAVDATA_FILE, metavar='FILE',
            help=("PSX navdata version file written by the start scripts"
                  f" (default: {navdata.NAVDATA_FILE} in the working directory)"),
        )
        self.args = parser.parse_args()
        for attr, message in DEPRECATED_ARGS:
            if getattr(self.args, attr):
                print(f"WARNING: {message}")

    def get_random_id(self, length=16):
        """Return a random string we can use for FRDP request id."""
        return ''.join(
            random.choices(string.ascii_letters + string.digits, k=length))

    def is_upstream_connected(self):
        """Return True if we are connected to upstream."""
        if self.upstream is not None:
            return True
        return False

    def upstream_data_flowing(self):
        """Return True once the upstream has welcomed us and sent data on this connection."""
        return (self.is_upstream_connected() and self.upstream_ever_welcomed and
                self.upstream.messages_received > 0)

    def get_router_type(self):
        """Return True if we are a slave sim router."""
        if not self.is_upstream_connected():
            return "unknown"
        if self.upstream.is_frankenrouter:
            return "slave"
        return "master"

    def is_sharedinfo_authority(self):
        """Return True if this router owns the SHAREDINFO state (master or standalone)."""
        return self.config.identity.type in ('master', 'standalone')

    def is_client_connected(self, client_addr):
        """Return True if this client is connected."""
        if client_addr in self.clients:
            if self.clients[client_addr].closed:
                return False
            return True
        return False

    def get_filter_status(self):  # pylint: disable=too-many-branches
        """Return filter status for connected routers."""
        filterstatus = {
            'elevation': {
                'enabled': set(),
                'disabled': set(),
            },
            'traffic': {
                'enabled': set(),
                'disabled': set(),
            },
        }

        for router_uuid, routerinfo in self.routerinfo.items():
            # Is this router the master sim router?
            is_mastersim = False
            has_upstream = False
            for this_connection in routerinfo['connections']:
                if this_connection['upstream'] is True:
                    has_upstream = True
                    if this_connection['is_frankenrouter'] is False:
                        # This router's upstream is not a frankenrouter, so it is
                        # likely a master sim
                        is_mastersim = True
            if not has_upstream:
                # Any router without an upstream connection can be
                # considered a master sim in this context.
                is_mastersim = True

            if is_mastersim:
                # If this router is the master sim AND there are other
                # routers in the network, continue
                if len(self.routerinfo) > 1:
                    continue

            if 'filter_elevation' not in routerinfo:
                self.logger.warning("No filter_elevation in routerinfo from %s (%s)",
                                    router_uuid, routerinfo['simulator_name'])
            else:
                if routerinfo['filter_elevation'] is True:
                    filterstatus['elevation']['enabled'].add(routerinfo['simulator_name'])
                if routerinfo['filter_elevation'] is False:
                    filterstatus['elevation']['disabled'].add(routerinfo['simulator_name'])

            if 'filter_traffic' not in routerinfo:
                self.logger.warning("No filter_traffic in routerinfo from %s (%s)",
                                    router_uuid, routerinfo['simulator_name'])
            else:
                if routerinfo['filter_traffic'] is True:
                    filterstatus['traffic']['enabled'].add(routerinfo['simulator_name'])
                if routerinfo['filter_traffic'] is False:
                    filterstatus['traffic']['disabled'].add(routerinfo['simulator_name'])

        return filterstatus

    def print_status(self):  # pylint: disable=too-many-branches, too-many-statements, too-many-locals
        """Print a multi-line status message."""
        # No complicated status output when we're shutting down
        self.logger.info("")
        self.logger.info("-" * HEADER_LINE_LENGTH)
        self.logger.info(
            ("This %s router \"%s\" port %d, %d/%d queue upstream/clients, uptime %d s" +
             ", API port %s, cache=%s"),
            self.config.identity.type, self.config.identity.simulator, self.config.listen.port,
            self.messagequeue_from_upstream.qsize(),
            self.messagequeue_from_clients.qsize(),
            int(time.perf_counter() - self.starttime),
            self.config.listen.rest_api_port, self.cache.get_size(),
        )

        if self.config.listen.rest_api_port is not None:
            shutdown_hint = (f"http://localhost:{self.config.listen.rest_api_port}/shutdown"
                             " or Ctrl-C to shut down cleanly")
        else:
            shutdown_hint = "Ctrl-C to shut down cleanly"
        self.logger.info(
            "Router version %s (navdata %s) with UUID: %s - %s",
            __VERSION__,
            self.navdata,
            trimstring(self.uuid),
            shutdown_hint,
        )
        if self.monitor_delay_samples:
            delay_median = statistics.median(self.monitor_delay_samples)
            delay_max = max(self.monitor_delay_samples)
            starvation_median = statistics.median(self.monitor_starvation_samples)
            starvation_max = max(self.monitor_starvation_samples)
            self.logger.info(
                "Monitor delay median/max: %.1f/%.1f ms "
                "(of which, likely CPU starvation median/max: %.1f/%.1f ms) "
                "over the last %d sample(s)",
                delay_median * 1000, delay_max * 1000,
                starvation_median * 1000, starvation_max * 1000,
                len(self.monitor_delay_samples),
            )
        pilot_flying = self.sharedinfo.get('pilot_flying_simulator', 'unknown')
        own_sim = self.config.identity.simulator
        fc_filter_on = (self.config.identity.type != 'master' and
                        pilot_flying not in ('NO_CONTROL_LOCKS', own_sim))
        self.logger.info(
            "Filters in this router: elevation=%s, traffic=%s, flight controls=%s",
            "on" if self.filter_elevation else "off",
            "on" if self.filter_traffic else "off",
            "on" if fc_filter_on else "off",
        )
        if self.config.psx.gps_spoofing_egress and self.gps_jam_active:
            remaining = max(0.0, self.gps_jam_next_switch_at - time.perf_counter())
            self.logger.info(
                "GPS JAMMING ACTIVE: %s currently seeing decoy position %r"
                " (next switch in ~%.0fs)",
                GPS_SPOOFED_CLIENT_NAME, self.gps_jam_mode, remaining)
        if self.config.psx.gps_spoofing_egress and self.gps_spoof_active:
            self.logger.info(
                "GPS SPOOFING ACTIVE: drift bearing=%.0f° distance=%.1fnm,"
                " spoofed position lat=%.5f lon=%.5f alt=%.0fft",
                self.gps_spoof_bearing_deg, self.gps_spoof_distance_nm,
                self.gps_spoofed_lat, self.gps_spoofed_lon, self.gps_spoofed_alt_ft,
            )
        if self.log_traffic_filename:
            self.logger.info("Logging traffic to %s", self.log_traffic_filename)
        upstreaminfo = "[NO UPSTREAM CONNECTION]"
        if self.is_upstream_connected():
            upstreaminfo = f"upstream is {self.upstream.ip}:{self.upstream.port}"
            if self.upstream.uuid is not None:
                upstreaminfo += f":{trimstring(self.upstream.uuid)}"
            upstreaminfo += f" {self.upstream.display_name} ({self.upstream.access_level})"
            if len(self.upstream.frdp_ping_rtts) > 0:
                # Keep the last N samples
                self.upstream.frdp_ping_rtts = self.upstream.frdp_ping_rtts[-FRDP_KEEP_RTT_SAMPLES:]
                ping_rtt_median = statistics.median(self.upstream.frdp_ping_rtts)
                ping_rtt_max = max(self.upstream.frdp_ping_rtts)
                upstreaminfo = upstreaminfo + f", FRDP RTT median/max: {(ping_rtt_median * 1000):.1f}/{(ping_rtt_max * 1000):.1f} ms"  # pylint: disable=line-too-long
            if self.upstream_connections > 1:
                upstreaminfo = upstreaminfo + f", {self.upstream_connections - 1} reconnections"
        self.logger.info(upstreaminfo)
        self.logger.info(
            "%-34s %-23s %5s %8s %7s %7s %9s %9s %5s",
            f"{len(self.clients)} clients",
            "",
            "Local",
            "",
            "Lines",
            "Lines",
            "Bytes",
            "Bytes",
            "FRDP RTT ms",
        )
        self.logger.info(
            "%2s %-12s %-26s %-15s %5s %8s %7s %7s %9s %9s %5s %5s",
            "id",
            "CID",
            "Name",
            "Client IP",
            "Port",
            "Access",
            "sent",
            "recvd",
            "sent",
            "recvd",
            "median",
            "max",
        )
        for data in self.clients.values():
            ping_rtt_median = "-"
            ping_rtt_max = "-"
            if len(data.frdp_ping_rtts) > 0:
                data.frdp_ping_rtts = data.frdp_ping_rtts[-FRDP_KEEP_RTT_SAMPLES:]
                ping_rtt_median = f"{(1000.0 * statistics.median(data.frdp_ping_rtts)):.1f}"
                ping_rtt_max = f"{(1000.0 * max(data.frdp_ping_rtts)):.1f}"

            if data.display_name_source == 'FRDP IDENT':
                prefix = 'RI:'
            elif data.display_name_source == 'FRDP CLIENTINFO':
                prefix = 'CI:'
            elif data.display_name_source == 'name message':
                prefix = 'N:'
            elif data.display_name_source == 'access config':
                prefix = 'AC:'
            else:
                prefix = ''

            self.logger.info(
                "%2d %-12s %-25s %-15s %5d %8s %7d %7d %9d %9d %5s %5s",
                data.client_id,
                trimstring(data.client_provided_id, maxlen=12),
                trimstring(f"{prefix}{data.display_name}", maxlen=25),
                data.ip,
                data.port,
                data.access_level,
                data.messages_sent,
                data.messages_received,
                data.bytes_sent,
                data.bytes_received,
                ping_rtt_median,
                ping_rtt_max,
            )
        # Print information about other routers in the network
        for routeruuid, info in self.routerinfo.items():  # pylint: disable=too-many-nested-blocks
            if routeruuid != self.uuid:
                clients = 0
                for con in info['connections']:
                    if not con['upstream']:
                        clients += 1
                upstream = None
                for con in info['connections']:
                    if con['upstream']:
                        if con['uuid'] is None:
                            upstream = "non-frankenrouter (probably PSX main server)"
                        else:
                            upstream = f"frankenrouter {con['display_name']}"
                            upstream += f" ({trimstring(con['uuid'])})"
                skew = self._clock_skew(routeruuid, info)
                skew_str = "unknown" if skew is None else f"{skew:+.1f}s"
                self.logger.info(
                    "Remote %s (%s) v%s (navdata %s) in sim %s has %d clients, up %d s"
                    " (data age %.0fs, clock skew %s)",
                    info['router_name'],
                    trimstring(info['uuid']),
                    info.get('version', 'unknown'),
                    info.get('navdata', navdata.UNKNOWN),
                    info['simulator_name'],
                    clients,
                    info['performance']['uptime'],
                    time.time() - info['received'],
                    skew_str,
                )
                if upstream is not None:
                    self.logger.info(
                        "--> upstream connection is %s",
                        upstream)
                for error in info.get('errors', []):
                    self.logger.warning(
                        "ERROR from %s/%s: %s",
                        info['router_name'], info['simulator_name'], error)

        versions = {info.get('version', 'unknown')
                    for uuid, info in self.routerinfo.items()
                    if uuid != self.uuid}
        versions.add(__VERSION__)
        if len(versions) > 1:
            self.logger.warning(
                "Version mismatch across routers in network: %s",
                ', '.join(sorted(versions)))

        self.logger.info("-" * HEADER_LINE_LENGTH)

    async def log_connect_evt(self, peername, clientid=None, disconnect=False):
        """Log connection to optional log file."""
        if not self.config.log.traffic:
            return
        if clientid is None:
            self.traffic_logger.info(
                "%s UPSTREAM %s",
                "DISCONNECT" if disconnect else "CONNECT",
                peername)
        else:
            self.traffic_logger.info(
                "%s client %d %s",
                "DISCONNECT" if disconnect else "CONNECT",
                clientid, peername)

    def variable_stats_add(self, key, endpoint):
        """Store the reception of a variable in the stats buffer."""
        if not self.args.enable_variable_stats:
            return
        self.variable_stats_buffer.append(
            {
                'keyword': key,
                'endpoint': endpoint,
            }
        )

    def log_traffic(self, line, endpoints=None, inbound=True):
        """Write to optional log file."""
        t_start = time.perf_counter()

        def make_clientlist(clients):
            """Make a compact client list from a list of integers."""
            def clientranges(i):
                for _, b in itertools.groupby(enumerate(i), lambda pair: pair[1] - pair[0]):
                    b = list(b)
                    yield b[0][1], b[-1][1]
            out = []
            for clientrange in clientranges(clients):
                if clientrange[0] == clientrange[1]:
                    out.append(f"{clientrange[0]}")
                else:
                    out.append(f"{clientrange[0]}-{clientrange[1]}")
            return ",".join(out)

        if not self.config.log.traffic:
            return
        # Normal traffic data
        if endpoints is None:
            # Data from upstream
            description = "upstream"
        else:
            description = make_clientlist(endpoints)
        direction = 'DATA TO  '
        if inbound:
            direction = 'DATA FROM'
        self.longest_destination_string = max(
            self.longest_destination_string, len(description))
        fmt = f"%s [%-{self.longest_destination_string}s] %s"
        self.traffic_logger.info(fmt, direction, description, line)
        t_log = time.perf_counter() - t_start
        self.log_times.append(t_log)

    async def client_add_to_network(self, client, bang_reply=False):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
        """Add a client to the network.

        Also used to reply to a bang, in that case some information is
        omitted, e.g version.
        """
        if bang_reply:
            self.logger.info(
                "Sending synthetic bang reply to client %s (cache has %d keywords)",
                client.client_id, self.cache.get_size())
        else:
            self.logger.info(
                "Adding client %s to network (cache has %d keywords)",
                client.client_id, self.cache.get_size())
        client.pause_forwarding = True
        start_time = time.perf_counter()
        if bang_reply:
            self.last_bang = start_time
        else:
            self.last_client_connected = start_time

        async def send_if_unsent(key, drain=False):
            """Send key-value to client if not already sent."""
            if not self.cache.has_keyword(key):
                self.logger.info("Keyword %s not in cache, cannot send", key)
                return
            if (
                    client.notify_keywords is not None and key.startswith('Q') and
                    key not in client.notify_keywords
            ):
                self.logger.debug(
                    "Not sending %s to %s: not in its notify list", key, client.peername)
                return
            # No check for notify_filtered_non_q_keywords here: send_if_unsent()
            # is only ever called with 'version'/'layout', Lexicon keys, and
            # Q-code keywords (see the call sites below and in
            # client_add_to_network()'s welcome sequence) -- 'addon'/'cduC'-
            # style keywords are live-only broadcasts, never part of the
            # cache-replayed welcome, so there is nothing to filter here.
            egress_entry = self._egress_blocking_entry(
                self._egress_filter_entries_for_key(key), client)
            if egress_entry is not None:
                if egress_entry.log:
                    self.logger.info(
                        "Egress-filtered %s to %s during welcome (name matches "
                        "egress_name_filter %r)", key, client.display_name, egress_entry.match_name)
                else:
                    self.logger.debug(
                        "Egress-filtered %s to %s during welcome (name matches "
                        "egress_name_filter %r)", key, client.display_name, egress_entry.match_name)
                return
            if (
                    key in self.variables.keywords_with_mode('DELTA') and
                    key not in self.variables.keywords_with_mode('ECON')
            ):
                self.logger.debug(
                    "Not sending pure DELTA variable %s to client", key)
                return
            if key not in client.welcome_keywords_sent:
                try:
                    cached_value = self.cache.get_value(key)
                except routercache.RouterCacheException:
                    self.logger.warning(
                        "%s not found in router cache, client restart might be needed" +
                        " after upstream connection", key)
                    return
                if key in self.variables.keywords_with_mode('INIT_EMPTY'):
                    self.logger.info(
                        "Sending empty variable %s to client", key)
                    cached_value = ""
                line = f"{key}={cached_value}"
                await client.to_stream(line, drain=drain)
                client.welcome_keywords_sent.add(key)
                # Allow other coroutines to run while we're welcoming
                # a client (which can take hundreds of ms)
                if len(client.welcome_keywords_sent) % 100 == 0:
                    await asyncio.sleep(0)
                self.logger.debug("To %s: %s", client.peername, line)

        async def send_line(line, drain=False):
            """Send line unconditionally to client."""
            await client.to_stream(line, drain=drain)
            self.logger.debug("To %s: %s", client.peername, line)

        #
        # See notes_on_psx_router.md for notes on what we send here and why
        #

        if not bang_reply:
            # Send a "fake" client id, rather than the id of the proxy's
            # connection to the PSX main server.
            await send_line(f"id={client.client_id}")

            # Send version and layout. If possible, use cache, if not,
            # make something up. Without at least version, PSX main
            # clients will not connect.
            if not self.cache.has_keyword('version'):
                self.cache.update('version', PSX_DEFAULT_VERSION)
            if not self.cache.has_keyword('layout'):
                self.cache.update('layout', 1)
            for key in [
                    "version", "layout",
            ]:
                await send_if_unsent(key)

            # Send the Lexicon
            for prefix in [
                    "Ls",
                    "Lh",
                    "Li",
            ]:
                for key in self.cache.get_keywords():
                    if key.startswith(prefix):
                        await send_if_unsent(key)

            # This pauses the client. We use drain here to make sure this
            # is not delayed by buffering. See _pause_for_load_marker()
            # for why we also pause briefly around it.
            await self._pause_for_load_marker()
            await send_line("load1", drain=True)
            await self._pause_for_load_marker()

        # Send "start" upstream
        self.logger.debug("Sending start upstream to get fresh data for client")
        client.waiting_for_start_keywords = True
        await self.send_to_upstream("start")
        self.start_sent_at = time.perf_counter()
        all_start_keywords = set(self.variables.keywords_with_mode('START'))
        all_econ_keywords = set(self.variables.keywords_with_mode('ECON'))
        expected_start_keywords = all_start_keywords - all_econ_keywords
        fresh_start_keywords = set()
        while True:
            await asyncio.sleep(0.010)
            for key in expected_start_keywords:
                if self.cache.get_age(key) < 1.0:
                    fresh_start_keywords.add(key)
            missing = len(expected_start_keywords - fresh_start_keywords)
            if missing <= 0:
                self.logger.info("All expected START keywords received, continuing")
                break
            waited = time.perf_counter() - self.start_sent_at
            if waited > 1.0:
                self.logger.warning(
                    "Waited %.1f s for START data, missing %d of %d (%s), continuing anyway",
                    waited, missing,
                    len(expected_start_keywords),
                    expected_start_keywords - fresh_start_keywords)
                break
        client.waiting_for_start_keywords = False

        #
        # Send all other unsent keywords
        #

        if self.cache.get_size() < 10:
            self.logger.warning(
                "Router cache probably not initialized, some clients might misbehave")

        # Loop over the list [ "Qi0", "Qi1", ..., "Qi31" ]
        for keyword in list(map(lambda x: f"Qi{x}", list(range(0, 32)))):
            await send_if_unsent(keyword)

        if not bang_reply:
            await self._pause_for_load_marker()
            await send_line("load2", drain=True)
            await self._pause_for_load_marker()

        for prefix in [
                "Qi",
                "Qh",
                "Qs",
        ]:
            for key in self.variables.sort_psx_keywords(self.cache.get_keywords()):
                if key.startswith(prefix):
                    await send_if_unsent(key)

        if not bang_reply:
            await self._pause_for_load_marker()
            await send_line("load3", drain=True)
            await self._pause_for_load_marker()
            await send_if_unsent("metar", drain=True)
            # Identify ourselves to the client (in case it's another
            # frankenrouter)
            await send_line(f"name=frankenrouter:{self.config.identity.simulator}")

        client.welcome_sent = True
        if not bang_reply:
            client.welcome_done_at = time.perf_counter()
            if client.first_welcome_done_at is None:
                client.first_welcome_done_at = client.welcome_done_at
        welcome_keyword_count = len(client.welcome_keywords_sent)
        client.welcome_keywords_sent = set()
        send_time = max(time.perf_counter() - start_time, 1e-9)  # protect against div by 0
        if not bang_reply:
            self.logger.info(
                "Added client %s in %.1f ms (%d keywords, %.0f/s)",
                client.client_id, send_time * 1000,
                welcome_keyword_count, welcome_keyword_count / send_time)
        else:
            self.logger.info(
                "Sent synthetic bang reply to client %s in %.1f ms (%d keywords, %.0f/s)",
                client.client_id, send_time * 1000,
                welcome_keyword_count, welcome_keyword_count / send_time)
        client.pause_forwarding = False
        delayed = len(client.messages_to_send_after_welcome)
        if delayed > 0:
            self.logger.info(
                "Sending %d delayed messages to client %s now",
                delayed, client.client_id)
            for line in client.messages_to_send_after_welcome:
                await send_line(line)
            client.messages_to_send_after_welcome = []

    async def reset_client_welcome(self, client):
        """Re-run the welcome handshake for an already-connected client.

        client_add_to_network() skips any keyword already in
        client.welcome_keywords_sent, since it is normally only called
        once, at initial connect. Resetting that (and welcome_sent, for
        the same pending-message-queueing protection a real welcome
        gets -- see "When sending a keyword to a client" in
        router/docs/NOTES.md) before calling it again makes it safe to
        re-run: the client gets a full load1 / START variables / load2 /
        rest-of-cache / load3 sequence, exactly as if it had just
        reconnected, without actually dropping its TCP connection.

        See resettable_clients()/reset_client_welcomes() for the
        slave-router-only /utils button that calls this for every
        eligible client -- a self-service recovery path for the
        stuck/diverged-client problem investigated this session (a hard
        reset, whether via a fresh situ load or a reconnect, is what
        actually recovers a client stuck in a persistent bad local
        state; simply re-sending current values, e.g. via bang, does
        not).
        """
        client.welcome_sent = False
        client.welcome_keywords_sent = set()
        # The client writes its startup values again after this welcome
        client.quarantine_restarted_at = time.perf_counter()
        client.quarantine_restores = {}
        await self.client_add_to_network(client)

    async def _housekeeping_auto_reset_clients(self):
        """Reset each PSX main client's welcome once, a while after its first welcome.

        A PSX main client that has just started reacts to its first welcome
        as if it had loaded its own start situ, which overwrites part of
        the welcome in the client: seen 2026-11-03 as DRIVE DISC
        lights on, a wrong standby horizon and IAS, no wind corridor and
        no SIGMETs, in one client or another. It writes some of those
        values for about 8 s after its welcome (most are dropped by the
        post-connect quarantine), others never show on the network. A
        welcome reset after that fixes the client, as the /utils "Reset
        clients" button does. Slave routers only, like that button, and
        only clients on client_reset_whitelist or that look like a PSX main
        client (Rules.detect_psx_main_client()).
        """
        delay = self.config.filtering.client_auto_reset_delay
        if delay <= 0 or self.config.identity.type != 'slave':
            return
        now = time.perf_counter()
        whitelisted = self.config.filtering.client_reset_whitelisted
        due = [client for client in self.resettable_clients()
               if not client.auto_reset_done and client.welcome_done_at is not None
               if now - client.welcome_done_at >= delay
               if client.looks_like_psx_main or whitelisted(client.display_name)]
        for client in due:
            client.auto_reset_done = True
            self.logger.info(
                "Automatic welcome reset of %s, %.0f s after its first welcome",
                client.display_name, now - client.welcome_done_at)
        if due:
            await self.reset_client_welcomes(due)

    def resettable_clients(self):
        """Return locally-connected, non-frankenrouter clients eligible for a welcome reset.

        Used by the slave-router-only /utils/reset_clients page (see
        webapi.py) to list candidates with a checkbox each. Other
        frankenrouters are never included -- resetting a child
        router's own welcome state is a different, cascading operation
        this feature is not meant to trigger. config.filtering.
        client_reset_whitelist (display_name prefixes) only affects which of
        these the page pre-checks by default; the operator can still
        select any other client explicitly, since they can see exactly
        what they are about to reset.
        """
        return [client for client in self.clients.values() if not client.is_frankenrouter]

    async def reset_client_welcomes(self, clients):
        """Reset the welcome handshake for exactly the given clients.

        Intended to be called only from the slave-router-only
        /utils/reset_clients page (see handle_reset_clients_send() in
        webapi.py) -- deliberately local to this one router's own
        clients, not something that bubbles up the router chain the
        way MASTER_BANG does, since it is meant to let one site's own
        pilot recover their own sim.
        """
        clients = list(clients)
        self.logger.info("Resetting %d client welcome(s)", len(clients))
        if clients:
            await asyncio.gather(
                *(self.reset_client_welcome(client) for client in clients),
                return_exceptions=True)

    async def close_client_connection(self, client, clean=True, reason="closed by router"):
        """Close a client connection and remove client data.

        reason goes in the client_disconnected sim event.
        """
        if client.is_closing:
            self.logger.debug("Client connection already closing: %s", client.peername)
            return
        client.is_closing = True
        self.logger.debug("Closing client connection %s cleanly", client.peername)
        # Send "exit" and close connection
        await client.close(clean)
        self.record_client_disconnected(client, reason)
        # Destroy client connection object and log
        await self.log_connect_evt(client.peername, clientid=client.client_id, disconnect=True)
        try:
            del self.clients[client.peername]
        except KeyError:
            pass
        self.logger.info("Client connection %s closed", client.peername)
        self.connection_state_changed()

    async def close_upstream_connection(self):
        """Close an upstream connection."""
        # Work on this connection object throughout: self.upstream can
        # change while we await (another task closing it too, e.g. an
        # upstream change from the web API racing the forwarding task's own
        # close -- that used to crash on self.upstream being None, or a new
        # connection already being made)
        upstream = self.upstream
        if upstream is None:
            self.logger.warning("Tried to close non-existant upstream connection")
            return
        if upstream.is_closing:
            self.logger.debug("Upstream connection already closing: %s", upstream.peername)
            return
        peername = upstream.peername
        # Lets upstream_connector_task() tell our own close (disconnect,
        # reconnect elsewhere) from the upstream dropping the connection
        upstream.is_closing = True
        # Send "exit" and close connection
        await upstream.close()
        self.record_sim_event(
            'upstream_disconnected',
            upstream_host=self.config.upstream.host,
            upstream_port=self.config.upstream.port,
            duration_s=int(time.perf_counter() - upstream.connected_at),
        )
        # Destroy upstream connection object
        await self.log_connect_evt(peername, disconnect=True)
        if self.upstream is upstream:
            self.upstream = None
        # Re-arm the known-good-situ load for the next connection attempt
        # (see upstream_connector_task()) -- this disconnected period
        # hasn't had its own chance at it yet.
        self._known_good_situ_pending = True
        self.logger.info("Closed upstream connection %s", peername)
        self.connection_state_changed()

    async def handle_forced_disconnect(self, from_sim, reason):
        """Act on a FRDP DISCONNECT_SIM message targeting this (edge, slave) router.

        Behavior is controlled by on_forced_disconnect in the [[upstream]]
        config section: "disconnect" (default) leaves us with no upstream
        at all; "switch" immediately falls back to the configured/default
        upstream instead; "ignore" means we don't act on this at all.
        """
        action = self.config.upstream.on_forced_disconnect
        if action == 'ignore':
            self.logger.info(
                "Ignoring forced disconnect from %s (on_forced_disconnect=ignore)", from_sim)
            return
        self.logger.warning(
            "Forcibly disconnected from upstream by %s, reason: %s", from_sim, reason)
        self.upstream_disabled_by = from_sim
        self.upstream_disabled_reason = reason
        self.upstream_disabled = action != 'switch'
        if self.is_upstream_connected():
            await self.close_upstream_connection()
        self.connection_state_changed()

    def _check_connection_rate_limit(self, ip):
        """Return True if `ip` may open another connection right now.

        Tracks each accepted attempt's timestamp per IP in a rolling 60s
        window; once max_new_connections_per_minute_per_ip attempts have
        been seen in that window, further ones are refused until it clears.
        """
        limit = self.config.listen.max_new_connections_per_minute_per_ip
        if not limit:
            return True
        now = time.time()
        window = self._recent_connection_times.setdefault(ip, [])
        window[:] = [t for t in window if now - t < 60.0]
        if len(window) >= limit:
            return False
        window.append(now)
        return True

    async def handle_new_connection_cb(self, reader, writer):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals,too-many-return-statements
        """Handle a new client connection."""
        # asyncio will intentionally not propagate exceptions from a
        # callback (see https://bugs.python.org/issue42526), so we
        # need to wrap the entire function in try-except.
        this_client = None
        try:  # pylint: disable=too-many-nested-blocks

            # Check blocklist first
            this_ip = writer.get_extra_info('peername')[0]
            if this_ip in self.blocklist:
                self.logger.info("Blocking connection from blocked IP %s", this_ip)
                return

            if not self._check_connection_rate_limit(this_ip):
                self.logger.warning(
                    "Rejecting connection from %s: exceeded %d new connections/minute",
                    this_ip, self.config.listen.max_new_connections_per_minute_per_ip)
                writer.close()
                return

            # Create the connection object (which needs our config
            # and a reference to the log function)
            this_client = connection.ClientConnection(
                reader, writer, self)
            this_client.client_id = self.next_client_id
            self.next_client_id += 1
            self.clients[this_client.peername] = this_client
            # Set the name of this auto-generated Task
            asyncio.current_task().set_name(f"Client connection {this_client.peername}")
            self.logger.info("New client connection: %s", this_client.peername)
            await self.log_connect_evt(this_client.peername, clientid=this_client.client_id)

            if self.shutting_down:
                self.logger.warning("Is shutting down, rejecting new connection")
                await this_client.to_stream("shutdown in progress")
                await self.close_client_connection(this_client, clean=False)
                return

            # Get the client's initial access level based on IP
            this_client.update_access_level()

            if self.clients[this_client.peername].access_level == 'blocked':
                self.logger.warning(
                    "Blocked client %s connected, closing connection", this_client.ip)
                await this_client.to_stream("bye now")
                await self.close_client_connection(this_client, clean=False)
                return

            # New client connected, so print status and send FRDP ROUTERINFO
            self.connection_state_changed()

            # Add client to network (send welcome message, etc) if it
            # has access (i.e authenticated based on IP or password)
            if this_client.has_access():
                await self.client_add_to_network(this_client)
            else:
                # Send a challenge so frankenrouter clients can authenticate
                # with a hashed password instead of cleartext.
                nonce = secrets.token_hex(16)
                this_client.auth_nonce = nonce
                await this_client.to_stream(
                    f"addon=FRANKENROUTER:{self.frdp_version}:AUTH_CHALLENGE:{nonce}")

            # Wait for data from client
            while self.is_client_connected(this_client.peername):
                self.logger.debug("Waiting for data from client %s", this_client.peername)
                # We know the protocol is text-based, so we can use
                # readline()
                try:
                    data = await this_client.read_line_from_stream()
                except connection.ConnectionClosed as exc:
                    await self.log_connect_evt(
                        this_client.peername, clientid=this_client.client_id, disconnect=True)
                    self.record_client_disconnected(this_client, "connection lost")
                    del self.clients[this_client.peername]
                    self.logger.warning("Client connection broke (%s) for %s",
                                        exc, this_client.peername)
                    self.connection_state_changed()
                    return
                except Exception:  # pylint: disable=broad-exception-caught
                    msg = f"Unhandled exception: {traceback.format_exc()}"
                    if self.config.identity.stop_minded:
                        raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
                    self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)
                    continue

                if data is None:
                    continue
                t_read_data = time.perf_counter()
                # Put message in queue
                await self.messagequeue_from_clients.put({
                    'payload': data,
                    'received_time': t_read_data,
                    'sender': this_client.peername,
                })
        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            if this_client is None:     # before the connection was set up
                writer.close()
                raise
            self.logger.info(
                "Client %s handler was cancelled, cleanup and exit",
                this_client.peername)
            await self.close_client_connection(this_client, clean=True)
            self.logger.info("Client %s connection closed", this_client.peername)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if this_client is None:
                # Failed while setting it up (e.g. a connection arriving as
                # we shut down): nothing of ours to clean up
                self.logger.warning("New client connection failed during setup: %s", exc)
                writer.close()
                return
            self.logger.critical("Unhandled exception %s in %s handler, shutting down",
                                 exc, this_client.peername)
            self.logger.critical(traceback.format_exc())
            await self.close_client_connection(this_client, clean=True)
            self.connection_state_changed()
            self.logger.info("Connection %s shut down", this_client.peername)
            return
        # END OF handle_new_connection_cb

    async def _pause_for_load_marker(self):
        """Flush every connection's pending write buffer, then pause briefly.

        Called both right before and right after forwarding/sending a
        load1/load2/load3 line to clients -- once from
        client_add_to_network()'s welcome/reset sequence (around each
        of its three drain=True send_line("loadN") calls) and once
        from handle_message()'s generic RulesAction.NORMAL branch
        (around a load1/load2/load3 line forwarded from a live situ
        load on the real PSX Main Server).

        Normal traffic is deliberately batched into as few
        writer.write() calls as possible for throughput (see
        forwarder_task()'s "burst batching" comment) -- but that
        batching can squash the small, natural inter-line gaps a live
        PSX Main Server would have right down to zero, delivering
        load1 and the whole burst of new state right behind it in one
        write() with no gap at all for the receiving client to act on
        load1 (pause the sim) before new data arrives, or for load2/
        load3 to "land" before the next burst starts. Explicitly
        flushing here, so everything batched so far actually reaches
        the wire now rather than whenever the rest of the in-flight
        batch happens to finish, and then pausing, restores some of
        that natural spacing -- at the cost of the situ load/welcome
        taking a little longer overall. In client_add_to_network()'s
        case the marker itself is already sent with drain=True (so
        already flushed immediately regardless), but other clients'
        batched writes still benefit from the explicit flush here.

        Only non-frankenrouter connections (a real PSX Main Client, or
        a real PSX Main Server upstream) are flushed/paused for: a
        frankenrouter child isn't itself a flight simulator and doesn't
        need this gap, and it will apply its own pause when it, in
        turn, relays to its own real endpoints -- pausing here too
        would just stack extra latency on every hop in a multi-router
        chain for no benefit. If every current connection is itself a
        frankenrouter, there is nothing to pause for at all.

        self.load_marker_pause_enabled=False (the default) disables this
        entirely (and skips the flush, which is otherwise harmless but
        pointless).
        """
        if not self.load_marker_pause_enabled:
            return
        plain_clients = [c for c in self.clients.values() if not c.is_frankenrouter]
        plain_upstream = self.is_upstream_connected() and not self.upstream.is_frankenrouter
        if not plain_clients and not plain_upstream:
            return
        for client in plain_clients:
            client.flush_write_buffer()
        if plain_upstream:
            self.upstream.flush_write_buffer()
        await asyncio.sleep(self.load_marker_pause_delay)

    def _egress_filter_entries_for_key(self, key):
        """Return configured egress_name_filter entries whose keyword list covers `key`.

        See config.egress_name_filter / Configuration.md. Returns an
        empty list immediately when unconfigured (the common case), to
        keep this cheap on the hot path. Used by both client_broadcast()
        (ongoing traffic) and client_add_to_network()'s send_if_unsent()
        (the welcome, and any full resend such as a bang reply or
        "Reset clients") so the filter applies everywhere a keyword
        could reach a client, not just live updates.
        """
        if not self.config.egress_name_filter:
            return []
        return [
            entry for entry in self.config.egress_name_filter
            if key in entry.keywords or (
                'ALLNOLONG' in entry.keywords and
                key in self.variables.keywords_with_mode('NOLONG'))
        ]

    @staticmethod
    def _egress_blocking_entry(matching_entries, client):
        """Return the first of `matching_entries` whose match_name matches `client`, if any."""
        return next(
            (entry for entry in matching_entries
             if entry.match_name_re.match(client.display_name)),
            None)

    @staticmethod
    def _gets_frankenrouter_broadcasts(client):
        """Return True if client_broadcast(exclude_non_frankenrouter=True) reaches the client.

        A frankenrouter, or a client subscribed to FRDP (frankencargo, frankenpush): sending to
        it by client id as well would deliver the line twice (2026-11-29: every addon=FRANKENCARGO
        message reached frankencargo twice).
        """
        return bool(client.is_frankenrouter or client.frdp_subscribed)

    async def client_broadcast(
            self, line, exclude=None, include=None,
            islong=False, isonlystart=False,
            key=None, exclude_name_regexp=None,
            exclude_non_frankenrouter=False,
            exclude_other_sim_frankenrouters=False,
            ignore_access=False,
    ):  # pylint: disable=too-many-branches, too-many-arguments, too-many-positional-arguments, too-many-locals, too-many-statements
        """Send a line to connected clients.

        If exclude is provided, send to all connected clients except
        clients in that list.

        If include is provided, send to those clients.

        If a client is busy receiving its welcome message, we save the
        messages we would have sent to it, and then send that once the
        client welcome message has been sent.
        """
        if exclude and include:
            self.logger.critical(
                "client_broadcast called with both include and exclude - not supported")
            return

        # List of client we should send this message to now
        send_to_clients = []
        # List of clients whose messages we should queue for later sending
        queue_to_clients = []

        compiled_regexp = re.compile(exclude_name_regexp) if exclude_name_regexp is not None else None  # pylint: disable=line-too-long

        # The keyword this line carries (if any) -- "Qxxx" for a normal
        # variable, or just the whole line itself for a non-keyvalue
        # control line like "load1" (never matches a real keyword, so
        # harmless). Computed once per broadcast rather than per client;
        # used below by both the egress_name_filter and notify checks.
        message_key = line.partition('=')[0]

        # Per-client-name egress keyword filter (see
        # config.egress_name_filter / Configuration.md): a config-side
        # workaround for clients that cannot be relied on to request PSX's
        # own "nolong" protection themselves (e.g. hardware boards behind
        # a third-party router that doesn't send it), but still need
        # specific keywords withheld. Skipped entirely when unconfigured
        # (the common case) or when this line's keyword isn't filtered
        # for anyone, to keep this cheap on the hot path.
        egress_filter_matches = self._egress_filter_entries_for_key(message_key)

        in_situ_load = False
        now = time.perf_counter()
        if (now - self.last_load1) < (now - self.last_load3):
            in_situ_load = True

        for client in self.clients.values():  # pylint: disable=too-many-nested-blocks
            if client.pause_forwarding:
                self.logger.debug(
                    "Delaying message since forwarding for %s is paused: %s",
                    client.peername, line)
                queue_to_clients.append(client)
                continue
            if compiled_regexp is not None:
                if compiled_regexp.match(client.display_name):
                    self.logger.info(
                        "Not sending %s to %s due to regexp match for %s against %s",
                        line, client.peername, client.display_name, exclude_name_regexp)
                    continue
            if (not (client.is_frankenrouter or client.frdp_subscribed) and
                    exclude_non_frankenrouter):
                self.logger.debug(
                    "Not sending to non-frankenrouter client %s: %s", client.peername, line)
                continue
            if (exclude_other_sim_frankenrouters and client.is_frankenrouter and
                    client.simulator_name != self.config.identity.simulator):
                self.logger.debug(
                    "Not sending to other-sim frankenrouter %s: %s", client.peername, line)
                continue
            if not client.has_access() and not ignore_access:
                self.logger.debug(
                    "Not sending to noaccess client %s", client.peername)
                continue
            if exclude and client.peername in exclude:
                self.logger.debug(
                    "Not sending to excluded client %s", client.peername)
                continue
            if include and client.peername not in include:
                self.logger.debug(
                    "Not sending to non-included client %s", client.peername)
                continue
            if islong and client.nolong:
                self.logger.debug(
                    "Not sending long string to nolong client %s: %s",
                    client.peername, line)
                continue
            if client.nolong and _is_own_addon_message(line):
                self.logger.debug(
                    "Not sending own addon message to nolong client %s: %s",
                    client.peername, line)
                continue
            if egress_filter_matches:
                blocking_entry = self._egress_blocking_entry(egress_filter_matches, client)
                if blocking_entry is not None:
                    if blocking_entry.log:
                        self.logger.info(
                            "Egress-filtered %s to %s (name matches "
                            "egress_name_filter %r): %s",
                            message_key, client.display_name,
                            blocking_entry.match_name, line)
                    else:
                        self.logger.debug(
                            "Egress-filtered %s to %s (name matches "
                            "egress_name_filter %r)",
                            message_key, client.display_name, blocking_entry.match_name)
                    continue
            if (client.notify_keywords is not None and message_key.startswith('Q') and
                    message_key not in client.notify_keywords):
                self.logger.debug(
                    "Not sending %s to %s: not in its notify list",
                    message_key, client.peername)
                continue
            if (client.notify_keywords is not None and
                    message_key in self.config.filtering.notify_filtered_non_q_keywords):
                self.logger.debug(
                    "Not sending %s to %s: notify-filtered non-Q keyword",
                    message_key, client.peername)
                continue
            if isonlystart:
                # A pure START keyword should only be sent to normal
                # clients during the client welcome or when we load a
                # situ.
                self.logger.debug("isonlystart for %s", client.peername)

                if (client.is_frankenrouter and
                        now - client.last_start_relayed_at <= START_PRIVATE_WINDOW_S):
                    # Only forward to a frankenrouter child that has
                    # itself recently asked us to relay a "start"
                    # upstream, i.e. it is currently welcoming one of
                    # its own clients and is expecting this. A
                    # frankenrouter with no such pending request has
                    # no way to know this is meant to stay private -
                    # it would just re-evaluate it against its own
                    # unrelated local state and likely broadcast it to
                    # all of its own clients.
                    pass
                elif client.waiting_for_start_keywords:
                    # Send to clients who are getting welcomed
                    pass
                elif in_situ_load:
                    # Send to clients if load1 seen more recently than
                    # load3, i.e when we're in the middle of a situ
                    # load.
                    self.logger.debug(
                        "In situ load, sending START variable %s to client",
                        key)
                else:
                    self.logger.debug(
                        "Not sending START variable to %s: %s",
                        client.peername, line)
                    continue
            send_to_clients.append(client)

        writes = []
        sent_to_clients = []
        if len(send_to_clients) > 0:
            for client in send_to_clients:
                writes.append(client.to_stream(line, log=False))
                sent_to_clients.append(client.client_id)
            await asyncio.gather(*writes, return_exceptions=True)
        if len(queue_to_clients) > 0:
            for client in queue_to_clients:
                client.messages_to_send_after_welcome.append(line)

        # Log traffic
        if len(sent_to_clients) > 0:
            self.log_traffic(line, sent_to_clients, inbound=False)

    async def send_to_upstream(self, line, client_addr=None):
        """Send a line to upstream."""
        if not self.is_upstream_connected():
            self.logger.debug("Upstream is not connected, discarding data: %s",
                              line)
            return
        await self.upstream.to_stream(line, log=True)
        self.logger.debug("To upstream from %s: %s", client_addr, line)

    def _load_known_good_situ(self):  # pylint: disable=too-many-branches
        """Replace the router's own cache with the bundled known-good situ.

        Opt-in safety net ([psx] known_good_situ_enabled,
        default off). Reads router/known-good.situ, translates each
        friendly name to its Q-code keyword via self.variables, logs a
        warning and skips any name that doesn't resolve, then empties the
        cache and loads the translated values into it -- except for
        KNOWN_GOOD_SITU_PRESERVE_KEYWORDS (currently just 'version') and
        every raw Lexicon entry already in the cache (keys matching
        variables.LEXICON_ENTRY_RE, e.g. "Ls0(E)" -- see
        client_add_to_network()'s "Send the Lexicon" loop, which sends
        exactly these keys to a newly-welcomed client), all of which are
        snapshotted before the clear and restored right after it,
        untouched by the situ file. Confirmed live: without preserving
        the Lexicon entries too, a clear() here wipes them entirely, and
        since a real PSX Main Server only ever sends its Lexicon once (on
        initial connection, or on request via the literal "lexicon"
        command -- see router/docs/NOTES.md), every client welcomed after
        that point gets none at all, with no way to recover until the
        router's own upstream connection itself reconnects. 'version'
        holds whatever the real upstream PSX Main Server actually told us
        in its own welcome message, which we must keep reporting to
        clients regardless of what this bundled, possibly-older situ file
        says -- a stale "[Version ...]" header in it is metadata about the
        file, not something to apply. Returns the translated
        (keyword, value) list, in the file's own order, so a caller can
        also replay it onto a real connection (see
        _inject_known_good_situ_upstream()) without re-parsing the file.

        Only touches our own cache -- does not itself talk to any
        connection. This affects what a client is welcomed with (see
        client_add_to_network()/reset_client_welcome()), not the live
        simulation's actual state; a caller that also wants the real
        upstream PSX Main Server's own state changed must separately call
        _inject_known_good_situ_upstream() with the returned list (see
        listener_task(), the only caller that does). Callers are also
        responsible for resetting any already-connected client that needs
        to see the new values (there usually aren't any yet -- see
        listener_task() and upstream_connector_task(), the only two
        callers of this method).
        """
        path = _known_good_situ_path()
        try:
            text = path.read_text(encoding='utf-8', errors='replace')
        except OSError as exc:
            self.logger.warning("Could not read known-good situ %s: %s", path, exc)
            return []

        translated = []
        unknown_names = []
        in_description = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith('[') and line.endswith(']'):
                continue  # [Aerowinx ...], [Version ...], [End of file]
            if line.startswith('Description='):
                in_description = True
                continue
            if in_description:
                if line == KNOWN_GOOD_SITU_DESCRIPTION_END_MARKER:
                    in_description = False
                continue
            name, sep, value = line.partition('=')
            if not sep:
                continue
            keyword = self.variables.get_keyword_for_name(name)
            if keyword is None:
                unknown_names.append(name)
                continue
            translated.append((keyword, value))

        for name in unknown_names:
            self.logger.warning("Known-good situ: unknown variable name %r, skipping", name)

        preserved = {}
        for keyword in KNOWN_GOOD_SITU_PRESERVE_KEYWORDS:
            if self.cache.has_keyword(keyword):
                preserved[keyword] = self.cache.get_value(keyword)
        for keyword in self.cache.get_keywords():
            if variables.LEXICON_ENTRY_RE.match(keyword):
                preserved[keyword] = self.cache.get_value(keyword)

        self.cache.clear()
        for keyword, value in preserved.items():
            self.cache.update(keyword, value)

        for keyword, value in translated:
            try:
                self.cache.update(keyword, value)
            except routercache.RouterCacheTypeError as exc:
                self.logger.warning("Known-good situ: %s", exc)

        self.logger.info(
            "Loaded known-good situ %s into cache: %d variables (%d unknown name(s) skipped)",
            path, len(translated), len(unknown_names))
        return translated

    async def _inject_known_good_situ_upstream(self, translated):
        """Replay a translated known-good situ onto the real upstream link.

        Only meaningful for a 'master' router, whose upstream connection
        is the actual PSX Main Server -- a slave's upstream is another
        router, and scenario B (upstream_connector_task()) deliberately
        runs this before that connection even exists, so it never calls
        this method.

        Mimics exactly what a real PSX Main Server sends when an
        Instructor loads a situation, confirmed via a live capture
        (`nc` against a real Main Server while loading a situ from the
        Instructor interface): `load1` and `load2` sent back-to-back with
        no variables in between, then every variable as a plain
        Qxxx=value line (already in that format -- this is exactly what
        _load_known_good_situ() already translates friendly names into),
        then `load3`. Sending this same sequence upstream relies on the
        same fact that makes a normal situ load work at all: the real
        server accepts and applies externally-supplied Qi/Qh/Qs state
        from any connected client, including this router.
        """
        self.last_load1 = time.perf_counter()
        await self.send_to_upstream("load1")
        await self.send_to_upstream("load2")
        for keyword, value in translated:
            await self.send_to_upstream(f"{keyword}={value}")
        self.last_load3 = time.perf_counter()
        await self.send_to_upstream("load3")

    async def upstream_connector_task(self, name):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
        """Upstream connector Task."""
        try:  # pylint: disable=too-many-nested-blocks
            reconnect_delay = 1.0
            while True:  # pylint: disable=too-many-nested-blocks
                # Sit idle without reconnecting while a forced disconnect is
                # in effect (see handle_forced_disconnect()); the "Reconnect
                # to last upstream" button clears this flag.
                if self.upstream_disabled:
                    await asyncio.sleep(1.0)
                    continue

                if (self._known_good_situ_pending and
                        self.config.psx.known_good_situ_enabled and
                        self.config.identity.type == 'slave'):
                    if self.upstream is not None:
                        # Should never happen -- by the time we get here
                        # self.upstream is already None, either from
                        # __init__, or from whatever closed the previous
                        # connection before looping back. Checked anyway
                        # since closing the old connection first is a hard
                        # requirement, not just an optimization.
                        self.logger.info(
                            "Closing old upstream connection before loading known-good situ")
                        await self.close_upstream_connection()
                    self.logger.info(
                        "Loading known-good situ before connecting to upstream")
                    self._load_known_good_situ()
                    await self.reset_client_welcomes(self.resettable_clients())
                    self._known_good_situ_pending = False
                    await asyncio.sleep(KNOWN_GOOD_SITU_DELAY)

                # Pause clients when we have no upstream connection
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(
                            self.config.upstream.host,
                            self.config.upstream.port,
                            limit=READ_BUFFER_SIZE,
                        ),
                        # Basic Mode: don't leave a first-timer staring at
                        # "connecting" for ~30 s after a typo in the host
                        timeout=10.0 if self.basic_mode else None,
                    )
                # At least on Windows we get OSError after ~30s if the
                # upstream is down or unreachable (TimeoutError is an
                # OSError too)
                except (ConnectionError, OSError) as exc:
                    self.upstream_last_error = (
                        f"Could not connect to {self.config.upstream.host}:"
                        f"{self.config.upstream.port} ({exc or type(exc).__name__}),"
                        f" retrying in {reconnect_delay:.0f} s")
                    self.logger.warning(
                        "Upstream connection refused, retrying in %.0f s",
                        reconnect_delay,
                    )
                    await self._upstream_backoff(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, 60.0)
                    continue
                except Exception:  # pylint: disable=broad-exception-caught
                    msg = f"Unhandled exception: {traceback.format_exc()}"
                    if self.config.identity.stop_minded:
                        raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
                    self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)
                    await self._upstream_backoff(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, 60.0)
                    continue
                # Disconnect pressed (Basic Mode) while we were still connecting
                if self.upstream_disabled:
                    writer.close()
                    continue
                self.upstream_last_error = None
                # Create the connection object (which needs our config
                # and a reference to the log function)
                self.upstream = connection.UpstreamConnection(
                    reader, writer, self)
                self.upstream_connections += 1
                reconnect_delay = 1.0
                self.logger.info("Connected to upstream: %s", self.upstream.peername)
                await self.log_connect_evt(self.upstream.peername)
                self.record_sim_event(
                    'upstream_connected',
                    upstream_host=self.config.upstream.host,
                    upstream_port=self.config.upstream.port,
                )

                # Remove some information that might have come from another upstream
                self.reset_after_upstream_connect()

                # A successful (re)connection clears any forced-disconnect banner
                self.upstream_disabled_reason = None
                self.upstream_disabled_by = None

                # Enable elevation and traffic filter so we don't accidentally
                # leak data upstream. Especially the elevation injections can be
                # troublesome (aircraft might jump when a slave sim connects
                # if that slavesim manages to send a Qi198 to the master sim.
                # Master and standalone routers never enable these filters since
                # they must always be able to receive and forward elevation/traffic data.
                if self.config.identity.type not in ('master', 'standalone'):
                    self.logger.info("Enabling elevation filter")
                    self.filter_elevation = True
                    self.logger.info("Enabling traffic filter")
                    self.filter_traffic = True

                if self.config.upstream.password or self.basic_mode:
                    # assume upstream is frankenrouter if we use --password,
                    # and always in Basic Mode (only ever used to join a
                    # shared cockpit through the master sim's frankenrouter)
                    self.logger.info("Assuming upstream is frankenrouter")
                    self.upstream.is_frankenrouter = True

                # Send our name (for when we connect to another router)
                await self.send_to_upstream(f"name={self.config.identity.router}:FRANKEN.PY frankenrouter PSX router {self.config.identity.router} in {self.config.identity.simulator} {__VERSION__}")  # pylint: disable=line-too-long
                await self.send_to_upstream(f"clientName={self.config.identity.router}:FRANKEN.PY frankenrouter PSX router {self.config.identity.router} in {self.config.identity.simulator} {__VERSION__}")  # pylint: disable=line-too-long

                # (re)Send demand= for all keywords that any client has demanded
                clients_demand = set()
                for peername, data in self.clients.items():
                    for demand_var in data.demands:
                        self.logger.debug(
                            "Adding demand variable %s from %s to req list",
                            demand_var, peername)
                        clients_demand.add(demand_var)
                for demand_var in clients_demand:
                    self.logger.debug("Sending demand=%s to upstream", demand_var)
                    await self.send_to_upstream(f"demand={demand_var}")

                # Our clients' CDU menu prompts may be gone upstream (PSX
                # restarted, or the master router cleaned them up while we
                # were away), and the addons don't know: register them again
                if self.config.filtering.cdu_menu_tracking:
                    for cdu_line in self.cdu_menus.replay():
                        self.logger.info("Registering CDU menu prompt again upstream: %s",
                                         cdu_line)
                        await self.send_to_upstream(cdu_line)

                # Connection complete, refresh status display and send FRDP ROUTERINFO
                self.connection_state_changed()

                # Wait for and process data from upstream connection
                upstream_messages_read = 0
                while self.is_upstream_connected():
                    # We know the protocol is line-oriented and the lines will
                    # not be too long to handle as a single unit, so we can
                    # read one line at a time.
                    try:
                        data = await self.upstream.read_line_from_stream()
                    except connection.ConnectionClosed as exc:
                        self.logger.info(
                            "Upstream connection broke (%s), reconnecting in %.0f s",
                            exc, reconnect_delay,
                        )
                        if self.is_upstream_connected() and not self.upstream.is_closing:
                            self.upstream_last_error = (
                                "Lost the connection to the master sim, reconnecting")
                            await self.close_upstream_connection()
                        await self._upstream_backoff(reconnect_delay)
                        reconnect_delay = min(reconnect_delay * 2, 60.0)
                        break
                    except Exception:  # pylint: disable=broad-exception-caught
                        msg = f"Unhandled exception: {traceback.format_exc()}"
                        if self.config.identity.stop_minded:
                            raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
                        self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)
                        continue
                    if data is None:
                        continue
                    # Intercept AUTH_FAILED before queuing: by the time
                    # forwarder_task processes the queue the upstream
                    # connection is already closed (self.upstream is None),
                    # so the message would be silently dropped.
                    line_text = data.rstrip(b'\r\n').decode(errors='replace')
                    auth_fail_prefix = (
                        f"addon=FRANKENROUTER:{self.frdp_version}:AUTH_FAILED:")
                    if line_text.startswith(auth_fail_prefix):
                        reason = line_text[len(auth_fail_prefix):]
                        _sep = "!" * 60
                        self.logger.error(_sep)
                        self.logger.error(
                            "FAILED TO CONNECT TO %s:%s DUE TO %s",
                            self.config.upstream.host,
                            self.config.upstream.port,
                            reason)
                        self.logger.error(_sep)
                        await self.close_upstream_connection()
                        if self.basic_mode:
                            # Show it on the web page and let the user fix
                            # the password, rather than exit
                            self.upstream_last_error = (
                                f"The master sim refused the connection: {reason}"
                                " (check the password)")
                            self.upstream_disabled = True
                            break
                        # Let the logging queue drain before printing the prompt
                        await asyncio.sleep(0.5)
                        print("\nPress any key to exit...")
                        try:
                            import msvcrt  # pylint: disable=import-outside-toplevel
                            msvcrt.getch()
                        except ImportError:
                            input()
                        os._exit(1)  # pylint: disable=protected-access
                    t_read_data = time.perf_counter()
                    await self.messagequeue_from_upstream.put({
                        'payload': data,
                        'received_time': t_read_data,
                        'sender': None,
                    })
                    upstream_messages_read += 1
                    # Give other tasks a chance to do something (we
                    # sometimes receive a large chunk of data from
                    # upstream and don't want to block the router
                    # while that is being ingested). Yield every 10
                    # messages.
                    if upstream_messages_read % 10 == 0:
                        await asyncio.sleep(0)

        # Task cleanup: close connection
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, close connection and exit", name)
            self.shutting_down = True  # don't accept new connections
            await self.close_upstream_connection()
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
            await self.close_upstream_connection()
        # End of upstream_connector_task()

    async def _upstream_backoff(self, delay):
        """Sleep before the next upstream connection attempt.

        Returns early if upstream_wakeup is set (e.g. Basic Mode's Connect
        button), so a new host/port is tried at once rather than after
        up to a minute of backoff.
        """
        try:
            await asyncio.wait_for(self.upstream_wakeup.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        self.upstream_wakeup.clear()

    async def basic_mode_connect(self, crew_code, host, port, password):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        """Connect (or reconnect) to a new upstream from the Basic Mode page.

        crew_code becomes our simulator name, which is what the other sims
        in the shared cockpit see.
        """
        self.logger.info(
            "Basic Mode: connect to %s:%d as %s requested", host, port, crew_code)
        self.config.identity.simulator = crew_code
        self.config.upstream.host = host
        self.config.upstream.port = port
        self.config.upstream.password = password or None
        self.upstream_last_error = None
        self.upstream_disabled = False
        if self.is_upstream_connected():
            self.upstream_reconnect_requested = True
        self.upstream_wakeup.set()
        self.connection_state_changed()

    async def basic_mode_disconnect(self):
        """Disconnect from the upstream and stay idle (Basic Mode page)."""
        self.logger.info("Basic Mode: disconnect requested")
        self.upstream_disabled = True
        self.upstream_last_error = None
        if self.is_upstream_connected():
            await self.close_upstream_connection()
        self.connection_state_changed()

    def _abort_proxy_server_clients(self):
        """Force-close any client transports asyncio.Server is still tracking.

        Since Python 3.12, Server.wait_closed() does not return until
        every client-connection task the server spawned has itself
        finished -- not just the listening socket -- but those
        per-connection tasks (handle_new_connection_cb(), one per
        accepted client) are not part of our TaskGroup, so Ctrl-C never
        cancels them. One mid-graceful-close (Connection.close()'s own
        send-exit-then-sleep(0.5)-then-close sequence, e.g. from a
        client that sent "exit" right as we were shutting down) is
        enough to make wait_closed() hang well past our own graceful
        close_client_connection() loop above, which only waits for our
        own bookkeeping (self.clients), not the server's. Server.close()
        alone does not touch already-accepted connections, so call this
        right after it and before wait_closed() to abort every
        transport the server itself still knows about and guarantee
        wait_closed() returns promptly. abort_clients() (added
        alongside close_clients() in Python 3.12) doesn't wait for
        pending writes, which is fine here -- we already tried a clean
        "exit" via our own closures above.
        """
        abort_clients = getattr(self.proxy_server, 'abort_clients', None)
        if abort_clients is not None:
            self.logger.debug("Aborting any still-tracked client transports")
            abort_clients()

    async def listener_task(self, name):  # pylint: disable=too-many-branches
        """Run the client listener."""
        try:
            # Basic Mode: bind the listen port right away, so the web page
            # can tell the user straight after startup if it's busy --
            # almost always because their PSX main server is still running
            # as "The main server" on the same port. Keep retrying, so the
            # page recovers on its own once they stop it. Only binds:
            # start_serving=False means no client can connect until the
            # welcome gate below has opened.
            if self.basic_mode:
                while self.proxy_server is None:
                    try:
                        self.proxy_server = await asyncio.start_server(
                            self.handle_new_connection_cb,
                            port=self.config.listen.port,
                            limit=READ_BUFFER_SIZE,
                            start_serving=False,
                        )
                    except OSError as exc:
                        if self.listen_error is None:
                            self.logger.warning(
                                "Failed to open port %d, retrying every %.0f s: %s",
                                self.config.listen.port, BASIC_MODE_BIND_RETRY_S, exc)
                        self.listen_error = str(exc)
                        await asyncio.sleep(BASIC_MODE_BIND_RETRY_S)
                self.listen_error = None
                self.logger.info("Bound listen port %d", self.config.listen.port)

            # If configured to do so (default), wait until the upstream has
            # sent its welcome (load3) before accepting client connections.
            # This guarantees every client gets a full, fresh variable set.
            # The wait is skipped when:
            #  - no upstream is configured (standalone / master mode), or
            #  - wait_for_upstream_welcome is false in [listen] config.
            # Once the upstream has welcomed us once, the gate stays open even
            # if the upstream later disconnects and reconnects.
            if self.config.upstream is not None and self.config.listen.wait_for_upstream_welcome:
                self.logger.info(
                    "Waiting for upstream welcome before accepting client connections...")
                while not self.upstream_ever_welcomed:
                    await asyncio.sleep(1.0)

            # Opt-in safety net ([psx] known_good_situ_enabled):
            # on a 'master' router, once (at startup only -- there is no
            # "reconnect" equivalent for this case, unlike the slave one in
            # upstream_connector_task()), replace the cache with the bundled
            # known-good situ and push the same situ to the real upstream
            # PSX Main Server, before any client is ever allowed to
            # connect, so the live simulation and the very first welcome
            # every client gets both start from it.
            if (self.config.psx.known_good_situ_enabled and
                    self.config.identity.type == 'master' and
                    self.config.upstream is not None):
                if not self.upstream_ever_welcomed:
                    self.logger.info(
                        "Waiting for upstream welcome before loading known-good situ...")
                    while not self.upstream_ever_welcomed:
                        await asyncio.sleep(1.0)
                await asyncio.sleep(KNOWN_GOOD_SITU_DELAY)
                self.logger.info(
                    "Loading known-good situ and pushing it to the real upstream "
                    "PSX Main Server before accepting client connections")
                translated = self._load_known_good_situ()
                await self._inject_known_good_situ_upstream(translated)
                await asyncio.sleep(KNOWN_GOOD_SITU_DELAY)

            try:
                if self.proxy_server is not None:  # already bound (Basic Mode)
                    await self.proxy_server.start_serving()
                else:
                    self.proxy_server = await asyncio.start_server(
                        self.handle_new_connection_cb,
                        port=self.config.listen.port,
                        limit=READ_BUFFER_SIZE
                    )
            except OSError as exc:
                raise SystemExit(
                    f"Failed to open port {self.config.listen.port}," +
                    " check that you are not already running a router or PSX main server" +
                    f" on port {self.config.listen.port}: {exc}") from exc
            while True:  # wait forever
                await asyncio.sleep(3600.0)
        # Task cleanup: close connections cleanly
        except asyncio.exceptions.CancelledError:
            self.shutting_down = True  # don't accept new connections
            self.logger.info("Proxy server shutting down its client connections")
            closures = []
            for this_client in self.clients.values():
                closures.append(self.close_client_connection(this_client, clean=True))
            await asyncio.gather(*closures)
            await asyncio.sleep(1.0)
            # proxy_server is still None if we were cancelled while waiting
            # for the upstream welcome, before asyncio.start_server() ever ran.
            if self.proxy_server is not None:
                self.logger.info("Proxy server shutting down itself")
                self.proxy_server.close()
                self._abort_proxy_server_clients()
                await self.proxy_server.wait_closed()
                self.proxy_server = None
                self.logger.info("Proxy server shut down")
            self.clients = {}
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
            if self.proxy_server is not None:
                self.proxy_server.close()
                self._abort_proxy_server_clients()
                await self.proxy_server.wait_closed()
                self.proxy_server = None
            self.clients = {}
        # End of listener_task()

    def print_variable_stats(self):
        """Display stats for variables."""
        if not self.args.enable_variable_stats:
            return
        messages_by_keyword = {}
        messages_by_endpoint = {}
        for message in self.variable_stats_buffer:
            if message['keyword'] not in messages_by_keyword:
                messages_by_keyword[message['keyword']] = 0
            messages_by_keyword[message['keyword']] += 1
            if message['endpoint'] not in messages_by_endpoint:
                messages_by_endpoint[message['endpoint']] = 0
            messages_by_endpoint[message['endpoint']] += 1

        self.logger.info("Top-5 received messages by keyword:")
        keywords_sorted = sorted(
            messages_by_keyword.items(),
            key=lambda elem: elem[1], reverse=True)
        for keyword, count in keywords_sorted[:5]:
            self.logger.info("%8s - %6d messages",
                             keyword,
                             count,
                             )

        self.logger.info("Top-5 received messages by endpoint:")
        endpoints_sorted = sorted(
            messages_by_endpoint.items(),
            key=lambda elem: elem[1], reverse=True)
        for endpoint, count in endpoints_sorted[:5]:
            self.logger.info("%32s - %6d messages",
                             "upstream" if endpoint is None else endpoint,
                             count,
                             )

    def print_warnings(self):
        """Print caveat if there are active errors."""
        if self.get_errors():
            self.logger.info("!!! After filter change, errors may remain for up to 60s")

    @staticmethod
    def _worldflight_countdown_str():
        """Return a short countdown string to the next Worldflight start."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        # Worldflight starts at 08:00 AEDT (UTC+11) on the first Sunday in November,
        # which is 21:00 UTC on the preceding Saturday.
        year = now_utc.year
        nov1 = datetime.datetime(year, 11, 1, tzinfo=datetime.timezone.utc)
        days_until_sunday = (6 - nov1.weekday()) % 7  # weekday(): Mon=0 … Sun=6
        first_sunday = nov1 + datetime.timedelta(days=days_until_sunday)
        sat_21z = first_sunday.replace(hour=21, minute=0, second=0, microsecond=0)
        wf_start = sat_21z - datetime.timedelta(days=1)
        if wf_start <= now_utc:
            nov1 = datetime.datetime(year + 1, 11, 1, tzinfo=datetime.timezone.utc)
            days_until_sunday = (6 - nov1.weekday()) % 7
            first_sunday = nov1 + datetime.timedelta(days=days_until_sunday)
            sat_21z = first_sunday.replace(hour=21, minute=0, second=0, microsecond=0)
            wf_start = sat_21z - datetime.timedelta(days=1)
        total_hours = int((wf_start - now_utc).total_seconds() // 3600)
        return f"ttwf={total_hours // 24}dh{total_hours % 24}"

    @staticmethod
    def _local_time_phase_str(lon_deg: float) -> str:
        """Return a rough local-time-of-day phase (e.g. "afternoon") at this longitude."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        local_hour = (now_utc.hour + now_utc.minute / 60.0 + lon_deg / 15.0) % 24.0
        phase = _TIME_PHASES[0][1]
        for start_hour, label in _TIME_PHASES:
            if local_hour < start_hour:
                break
            phase = label
        return phase

    def print_aircraft_status(self):
        """Display a basic aircraft status line to verify sane data."""
        try:
            acft_state = self.cache.get_value('Qs121')
        except routercache.RouterCacheException:
            return

        if acft_state is not None:
            PiBaHeAlTas = acft_state.split(';')
            pitch = math.degrees(float(PiBaHeAlTas[0]) / 100000)  # PSX unit: 1e-5 rad
            bank = math.degrees(float(PiBaHeAlTas[1]) / 100000)  # PSX unit: 1e-5 rad
            heading_true = math.degrees(float(PiBaHeAlTas[2]))
            alt_true_ft = float(PiBaHeAlTas[3]) / 1000
            tas = float(PiBaHeAlTas[4]) / 1000
            lat = math.degrees(float(PiBaHeAlTas[5]))
            lon = math.degrees(float(PiBaHeAlTas[6]))
            self.logger.info(
                "pitch=%.1f bank=%.1f heading=%.0f altitude_true=%.0f"
                " TAS=%.0f lat=%.6f lon=%.6f %s LT: %s",
                pitch, bank, heading_true, alt_true_ft, tas, lat, lon,
                self._worldflight_countdown_str(),
                self._local_time_phase_str(lon)
            )

    def _log_path(self, kind):
        """Return the path of one of our three logs ('router', 'traffic', 'simevents')."""
        return os.path.join(self.config.log.directory, logcompress.log_names(
            self.config.identity.simulator, self.config.identity.router)[kind])

    def _hourly_log_handler(self, path):
        """Return a handler for one of our logs: rotated hourly, gzipped (logcompress.py)."""
        return logcompress.HourlyLogHandler(path, self.config.log.keep_hours, self.logger)

    async def logging_task(self, name):  # pylint: disable=too-many-branches,too-many-locals
        """Handle application logging."""
        try:
            router_log_file = self._log_path('router')
            self.logger = logging.getLogger(__MYNAME__)

            log_queue = queue.Queue(maxsize=0)

            queue_handler = logging.handlers.QueueHandler(log_queue)
            self.logger.addHandler(queue_handler)

            console_formatter = logging.Formatter("%(asctime)s: %(message)s", datefmt="%H:%M:%SZ")
            console_formatter.converter = time.gmtime     # UTC like the log files
            file_formatter = logging.Formatter("%(asctime)s: %(message)s")
            file_formatter.converter = time.gmtime

            console_handler = logging.StreamHandler()
            console_handler.setFormatter(console_formatter)

            file_handler = self._hourly_log_handler(router_log_file)
            file_handler.setFormatter(file_formatter)

            self.logger.setLevel(logging.INFO)
            if self.args.debug:
                self.logger.setLevel(logging.DEBUG)

            # Basic Mode keeps the console quiet until the upstream
            # connection is established (see status_display_task()):
            # until then everything is on the web page, and the full log
            # still goes to the log file.
            self.console_handler = console_handler
            if self.basic_mode:
                console_handler.setLevel(logging.CRITICAL)

            listener = logging.handlers.QueueListener(
                log_queue, console_handler, file_handler, respect_handler_level=True)

            if not self.basic_mode:
                print('Starting logger')
            # start the listener
            listener.start()
            # report the logger is ready
            self.logger.debug("Task %s has initialized logging", name)
            # Every record is flushed to the OS at once; reopening the file
            # every minute also makes Windows show its current size and
            # time, so Explorer and sync tools see a running log. Also
            # compress logs left uncompressed, and purge old ones
            # (keep_hours, keep_gb), in the background.
            ident, logcfg = self.config.identity, self.config.log
            threading.Thread(target=logcompress.tidy_old_logs,
                             args=(logcfg.directory, ident.simulator, ident.router, self.logger),
                             name="compress old logs", daemon=True).start()
            while True:
                await asyncio.sleep(60)
                file_handler.reopen()
                if logcfg.keep_hours or logcfg.keep_gb:
                    await asyncio.to_thread(
                        logcompress.purge_logs, logcfg.directory, ident.simulator, ident.router,
                        logcfg.keep_hours, logcfg.keep_gb * 1e9, self.logger)

        # Keep logger alive until all other tasks have ended (or max
        # 10s), otherwise we won't see the logs from their shutdown.
        except asyncio.exceptions.CancelledError:
            self.logger.info("Logging task waiting for other tasks to exit...")
            logger_cancelled_at = time.perf_counter()
            while True:
                await asyncio.sleep(0.1)
                tasks_ended = set()
                for task in self.tasks:
                    if task.done():
                        tasks_ended.add(task)
                for task in tasks_ended:
                    self.tasks.discard(task)
                if len(self.tasks) <= 1:
                    self.logger.info("Logging task shutting down")
                    await asyncio.sleep(1.0)
                    raise
                self.logger.debug("Logging task delaying shutdown")
                if (time.perf_counter() - logger_cancelled_at) > 10.0:
                    self.logger.info("Logging task gave up waiting, shutting down NOW")
                    await asyncio.sleep(1.0)
                    raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of logging_task()

    async def traffic_logging_task(self, name):
        """Handle traffic logging."""
        try:
            # Rotated every hour like the other logs (logcompress.py)
            self.log_traffic_filename = self._log_path('traffic')

            self.traffic_logger = logging.getLogger(f"{__MYNAME__}-traffic")

            log_queue = queue.Queue(maxsize=0)

            queue_handler = logging.handlers.QueueHandler(log_queue)
            self.traffic_logger.addHandler(queue_handler)

            file_formatter = logging.Formatter("%(asctime)s: %(message)s")
            file_formatter.converter = time.gmtime

            file_handler = self._hourly_log_handler(self.log_traffic_filename)
            file_handler.setFormatter(file_formatter)

            self.traffic_logger.setLevel(logging.DEBUG)

            listener = logging.handlers.QueueListener(log_queue, file_handler)

            try:
                if not self.basic_mode:
                    print('Starting traffic logger')
                # start the listener
                listener.start()
                # report the logger is ready
                self.logger.debug("Task %s has initialized traffic logging", name)
                # See logging_task(): show Windows the current size and time
                while True:
                    await asyncio.sleep(60)
                    file_handler.reopen()
            finally:
                # report the logger is done
                self.logger.debug("Task %s has stopped traffic logging", name)
                # ensure the listener is closed
                listener.stop()
        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of traffic_logging_task()

    def _simevents_log_line(self, event):  # pylint: disable=too-many-return-statements,too-many-locals
        """Format a sim event as a human-readable log line."""
        etype = event.get('type', '?')
        prefix = f"[{event.get('sim', '?')}/{event.get('router', '?')}]"
        if etype == 'var_change':
            key = event.get('key', '?')
            value = event.get('value', '?')
            prev = event.get('prev')
            name = self.variables.get_variable_name(key) if self.variables else key
            source = event.get('source', '')
            prev_str = f' (was: {prev})' if prev is not None else ''
            src_str = f' from {source}' if source else ''
            return f"{prefix} var_change: {name} ({key})={value}{prev_str}{src_str}"
        if etype == 'mcp_window':
            key = event.get('key', '?')
            value = event.get('value', '?')
            prev = event.get('prev')
            name = self.variables.get_variable_name(key) if self.variables else key

            def _spd_disp(v):
                if key == 'Qi32' and v is not None:
                    try:
                        n = int(v)
                        if n > 950:
                            return '---'         # SPD window blanked by AFDS
                        if n >= 400:
                            return f'M{n / 1000:.3f}'  # Mach mode: 780 → M0.780
                        return f'{n} kt'         # IAS mode
                    except (ValueError, TypeError):
                        pass
                return str(v) if v is not None else None

            disp_value = _spd_disp(value)
            disp_prev = _spd_disp(prev)
            prev_str = f' (was: {disp_prev})' if prev is not None else ''
            return f"{prefix} mcp_window: {name} ({key})={disp_value}{prev_str}"
        if etype == 'fma_change':
            thr = event.get('thr') or '-'
            roll = event.get('roll') or '-'
            pitch = event.get('pitch') or '-'
            roll_armed = event.get('roll_armed', '')
            pitch_armed = event.get('pitch_armed', '')
            armed_str = (f' (armed ROL:{roll_armed or "-"} PTH:{pitch_armed or "-"})'
                         if roll_armed or pitch_armed else '')
            return f"{prefix} fma_change: A/T:{thr} ROL:{roll} PTH:{pitch}{armed_str}"
        if etype == 'pnf_mode_change':
            value = event.get('value', 0)
            prev = event.get('prev', 0)
            labels = variables.pnf_mode_labels(value)
            prev_labels = variables.pnf_mode_labels(prev)
            return f"{prefix} pnf_mode_change: {prev_labels} -> {labels}"
        if etype in ('bang', 'start', 'load1', 'load2', 'load3'):
            source = event.get('source', '')
            src_str = f' from {source}' if source else ''
            return f"{prefix} {etype}{src_str}"
        if etype == 'sharedinfo_change':
            field = event.get('field', '?')
            value = event.get('value', '?')
            prev = event.get('prev', '?')
            reason = event.get('reason', '')
            return (f"{prefix} sharedinfo_change: {field}: {prev} -> {value}"
                    f"{' (' + reason + ')' if reason else ''}")
        if etype in ('ingress_filtered', 'egress_filtered'):
            key = event.get('key', '?')
            value = event.get('value', '?')
            name = self.variables.get_variable_name(key) if self.variables else key
            source = event.get('source', '')
            reason = event.get('reason', '')
            src_str = f' from {source}' if source else ''
            return (f"{prefix} {etype}: {name} ({key})={value}{src_str}"
                    f"{': ' + reason if reason else ''}")
        if etype == 'client_connected':
            client_name = event.get('client_name', '?')
            extra = (f" [{event.get('client_sim', '')}]"
                     if event.get('is_frankenrouter', False) else '')
            return f"{prefix} client_connected: {client_name}{extra}"
        if etype == 'client_disconnected':
            client_name = event.get('client_name', '?')
            extra = (f" [{event.get('client_sim', '')}]"
                     if event.get('is_frankenrouter', False) else '')
            return (f"{prefix} client_disconnected: {client_name}{extra}"
                    f" ({event.get('reason', '?')}, connected {event.get('duration_s', '?')} s)")
        if etype == 'upstream_connected':
            return (f"{prefix} upstream_connected: "
                    f"{event.get('upstream_host', '?')}:{event.get('upstream_port', '?')}")
        if etype == 'upstream_disconnected':
            return (f"{prefix} upstream_disconnected: "
                    f"{event.get('upstream_host', '?')}:{event.get('upstream_port', '?')}"
                    f" (connected {event.get('duration_s', '?')} s)")
        return f"{prefix} {etype}: {event}"

    async def simevents_logging_task(self, name):
        """Handle sim events logging to a rotating file."""
        try:
            simevents_log_file = self._log_path('simevents')

            self.simevents_logger = logging.getLogger(f"{__MYNAME__}-simevents")

            log_queue = queue.Queue(maxsize=0)

            queue_handler = logging.handlers.QueueHandler(log_queue)
            self.simevents_logger.addHandler(queue_handler)

            file_formatter = logging.Formatter("%(asctime)s %(message)s")
            file_formatter.converter = time.gmtime

            file_handler = self._hourly_log_handler(simevents_log_file)
            file_handler.setFormatter(file_formatter)

            self.simevents_logger.setLevel(logging.INFO)

            listener = logging.handlers.QueueListener(log_queue, file_handler)

            try:
                if not self.basic_mode:
                    print('Starting simevents logger')
                listener.start()
                self.logger.debug("Task %s has initialized simevents logging to %s",
                                  name, simevents_log_file)
                # See logging_task(): show Windows the current size and time
                while True:
                    await asyncio.sleep(60)
                    file_handler.reopen()
            finally:
                self.logger.debug("Task %s has stopped simevents logging", name)
                listener.stop()
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of simevents_logging_task()

    async def frdp_send_task(self, name):  # pylint: disable=too-many-branches
        """Handle sending FRDP messages."""
        try:
            last_ping = time.perf_counter()
            while True:
                await asyncio.sleep(1.0)
                #
                # FRDP PING
                #
                elapsed_since_ping = time.perf_counter() - last_ping
                if elapsed_since_ping > FRDP_PING_INTERVAL:
                    #
                    # Send FRDP ping to upstream if it is a frankenrouter
                    #
                    if self.get_router_type() == 'slave':
                        frdp_request_id = self.get_random_id()
                        self.logger.debug(
                            "Sending FRDP ping to upstream, request_id is %s",
                            frdp_request_id)
                        await self.send_to_upstream(
                            f"addon=FRANKENROUTER:{self.frdp_version}:PING:{frdp_request_id}")
                        self.upstream.frdp_ping_sent = time.perf_counter()
                        self.upstream.frdp_ping_request_id = frdp_request_id
                    #
                    # Send FRDP ping to any frankenrouter clients
                    #
                    sendto = []
                    for peername, data in self.clients.items():
                        if data.is_frankenrouter:
                            frdp_request_id = self.get_random_id()
                            self.logger.debug(
                                "Sending FRDP ping to client %s, request_id is %s",
                                peername, frdp_request_id)
                            sendto.append(peername)
                            await self.client_broadcast(
                                f"addon=FRANKENROUTER:{self.frdp_version}:PING:{frdp_request_id}",
                                include=[peername])
                            data.frdp_ping_sent = time.perf_counter()
                            data.frdp_ping_request_id = frdp_request_id
                    # Update timestamp
                    last_ping = time.perf_counter()
                else:
                    self.logger.debug("Only %.3f s since ping", elapsed_since_ping)
                #
                # FRDP IDENT
                #
                # We only want to send this upstream if connected to
                # another frankenrouter.
                if self.get_router_type() == 'slave':
                    if not self.upstream.frdp_ident_sent:
                        self.logger.info("Sending FRDP IDENT to upstream")
                        await self.send_to_upstream(f"addon=FRANKENROUTER:{self.frdp_version}:IDENT:{self.config.identity.simulator}:{self.config.identity.router}:{self.uuid}")  # pylint: disable=line-too-long
                        self.upstream.frdp_ident_sent = True
                for peername, data in self.clients.items():
                    if data.is_frankenrouter and not data.frdp_ident_sent:
                        self.logger.info("Sending FRDP IDENT to %s", data.peername)
                        await self.client_broadcast(f"addon=FRANKENROUTER:{self.frdp_version}:IDENT:{self.config.identity.simulator}:{self.config.identity.router}:{self.uuid}",  # pylint: disable=line-too-long
                                                    include=[peername], ignore_access=True)
                        data.frdp_ident_sent = True
                #
                # FRDP AUTH
                #
                # We only want to send this upstream if connected to
                # another frankenrouter.
                if self.get_router_type() == 'slave':
                    if (
                            self.config.upstream.password and
                            not self.upstream.frdp_auth_sent and
                            self.upstream.auth_nonce is not None
                    ):
                        auth_hmac = hmac.new(
                            self.config.upstream.password.encode(),
                            self.upstream.auth_nonce.encode(),
                            hashlib.sha256
                        ).hexdigest()
                        ver = self.frdp_version
                        await self.send_to_upstream(
                            f"addon=FRANKENROUTER:{ver}:AUTH:hmac-sha256:{auth_hmac}")
                        self.upstream.frdp_auth_sent = True
                #
                # FRDP ROUTERINFO
                #
                if (
                        self.frdp_routerinfo_requested or
                        time.perf_counter() - self.last_frdp_routerinfo > FRDP_ROUTERINFO_INTERVAL
                ):
                    await self.send_frdp_routerinfo()
                #
                # FRDP SHAREDINFO
                #
                if (
                        self.frdp_sharedinfo_requested or
                        time.perf_counter() - self.last_frdp_sharedinfo > FRDP_SHAREDINFO_INTERVAL
                ):
                    await self.send_frdp_sharedinfo()

        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of frdp_send_task()

    async def send_frdp_routerinfo(self):
        """Send FRDP ROUTERINFO message."""
        self.frdp_routerinfo_requested = False
        payload = {
            "version": __VERSION__,
            "navdata": self.navdata,
            "timestamp": time.time(),
            "router_name": self.config.identity.router,
            "simulator_name": self.config.identity.simulator,
            "type": self.config.identity.type,
            "uuid": self.uuid,
            "performance": {
                "uptime": int(time.perf_counter() - self.starttime),
            },
            "filter_elevation": self.filter_elevation,
            "filter_traffic": self.filter_traffic,
            "observer_mode": self.observer_mode,
            # Will this router register its clients' CDU menu prompts again
            # after a reconnect? Only then may the router above it remove
            # them when it drops off (see record_client_disconnected())
            "cdu_menu_tracking": self.config.filtering.cdu_menu_tracking,
            "errors": self.get_errors(),
        }
        if self.config.identity.type != 'master':
            # This sim's VATSIM connection per its vPilot plugin. Not for the
            # master sim: it is never connected to VATSIM.
            payload["vatsim_connection"] = self.vatsim_connection()
            payload["vatsim_mode"] = self.vatsim_mode()
        payload['connections'] = []

        conns = list(self.clients.values())
        if self.is_upstream_connected():
            conns.append(self.upstream)

        for con in conns:
            payload['connections'].append({
                "upstream": con.upstream,
                "uuid": con.uuid,
                "client_id": con.client_id,
                "client_provided_id": con.client_provided_id,
                "is_frankenrouter": con.is_frankenrouter,
                "display_name": con.display_name,
                "connected_time": int(time.perf_counter() - con.connected_at),
                "frdp_ping_rtts": con.frdp_ping_rtts[:10],
            })

        payload_json = json.dumps(payload)
        # Store our own routerinfo so we have all the data in the same place
        self.routerinfo[self.uuid] = payload
        # Fake the received timestamp
        self.routerinfo[self.uuid]['received'] = time.time()

        # Send to network (upstream and any connected frankenrouters)
        await self.send_to_upstream(
            f"addon=FRANKENROUTER:{self.frdp_version}:ROUTERINFO:{payload_json}")
        await self.client_broadcast(
            f"addon=FRANKENROUTER:{self.frdp_version}:ROUTERINFO:{payload_json}",
            exclude_non_frankenrouter=True)
        self.last_frdp_routerinfo = time.perf_counter()
        # End of send_frdp_routerinfo()

    async def send_frdp_sharedinfo(self):
        """Send FRDP SHAREDINFO message."""
        self.frdp_sharedinfo_requested = False
        if self.uuid is None:
            self.logger.info("No own UUID, cannot send sharedinfo")
            return
        if self.config.identity.type != 'master':
            self.logger.debug("Not the SHAREDINFO master, not sending")
            return
        payload = {
            "master_uuid": self.uuid,
            "pilot_flying_simulator": self.sharedinfo["pilot_flying_simulator"],
            "elevation_source_simulator": self.sharedinfo["elevation_source_simulator"],
            "traffic_source_simulator": self.sharedinfo["traffic_source_simulator"],
            "seat_left_simulator": self.sharedinfo.get("seat_left_simulator", seats.NOSIM),
            "seat_right_simulator": self.sharedinfo.get("seat_right_simulator", seats.NOSIM),
            "errors": self.get_errors(),
            # Shown on every sim's /efb (Router errors and warnings): e.g.
            # the navdata checks only the master makes
            "warnings": self.get_warnings(),
            "load_marker_pause_enabled": self.load_marker_pause_enabled,
            "load_marker_pause_delay": self.load_marker_pause_delay,
            # The crew alertness monitor, for the slave routers' Utils pages
            "crew_alertness": self.crew_alertness.status(
                time.perf_counter(), self.config.crew_alertness.message),
        }
        payload_json = json.dumps(payload)
        # Store our own sharedinfo so we have all the data in the same place
        self.sharedinfo = payload
        # The master router does NOT update its own filters from SHAREDINFO;
        # its filters are only changed via the elevation/traffic source handlers.
        # Send to network (upstream and any connected frankenrouters)
        self.logger.debug("Sending SHAREDINFO up and downstream")
        await self.send_to_upstream(
            f"addon=FRANKENROUTER:{self.frdp_version}:SHAREDINFO:{payload_json}")
        await self.client_broadcast(
            f"addon=FRANKENROUTER:{self.frdp_version}:SHAREDINFO:{payload_json}",
            exclude_non_frankenrouter=True)
        self.last_frdp_sharedinfo = time.perf_counter()
        # End of send_frdp_sharedinfo()

    def cache_frankenweather_addon(self, line: str) -> None:
        """Parse and cache FRANKENWEATHER STATE/TURBSTATE/WINDSTATE/SIGMET* messages for the UI.

        Assumes only one FRANKENWEATHER instance is ever active on the
        network — frankenweather itself detects and pauses conflicting
        instances (see _note_conflict()/_conflict_paused() in
        frankenweather.py), so the router doesn't need to arbitrate here.
        """
        # line: "addon=FRANKENWEATHER:STATE:<uuid>:<json>"
        # line: "addon=FRANKENWEATHER:TURBSTATE:<uuid>:<json>"
        # line: "addon=FRANKENWEATHER:WINDSTATE:<uuid>:<payload>" (gzip+base64, see fw_webui)
        # line: "addon=FRANKENWEATHER:SIGMETSTATE:<uuid>:<payload>" (same encoding)
        # line: "addon=FRANKENWEATHER:SIGMETJSON:<uuid>:<payload>" (lzma+base64 JSON)
        rest = line[len("addon=FRANKENWEATHER:"):]
        for prefix, data_attr, received_attr, decode in (
                ("STATE:", "frankenweather_state",
                 "frankenweather_received_at", json.loads),
                ("TURBSTATE:", "frankenweather_turbstate",
                 "frankenweather_turbstate_received_at", json.loads),
                ("WINDSTATE:", "frankenweather_windstate",
                 "frankenweather_windstate_received_at", _fw_webui.decode_windstate_payload),
                ("SIGMETSTATE:", "frankenweather_sigmetstate",
                 "frankenweather_sigmetstate_received_at", _fw_webui.decode_windstate_payload),
                ("SIGMETJSON:", "frankenweather_sigmetjson",
                 "frankenweather_sigmetjson_received_at", _fw_webui.decode_lzma_json_payload),
        ):
            if not rest.startswith(prefix):
                continue
            colon = rest.find(':', len(prefix))
            if colon <= len(prefix):
                return
            payload_str = rest[colon + 1:]
            try:
                data = decode(payload_str)
                if prefix == "TURBSTATE:":
                    self._log_turb_profile(data)
                setattr(self, data_attr, data)
                setattr(self, received_attr, time.time())
            except (ValueError, OSError, EOFError) as exc:
                self.logger.warning(
                    "Malformed FRANKENWEATHER %s addon: %s (%s)", prefix[:-1], line[:80], exc)
            return

    def _log_turb_profile(self, turbstate: dict) -> None:
        """Log FrankenWeather's turbulence profile (stable/testing) when first seen or changed.

        At info level, so any log tells which profile was in use
        (FrankenWeather 1.26.0 and later send it in TURBSTATE).
        """
        new = turbstate.get("profile") if isinstance(turbstate, dict) else None
        old = (self.frankenweather_turbstate or {}).get("profile")
        if new is not None and (new != old or self.frankenweather_turbstate is None):
            self.logger.info("FrankenWeather turbulence profile: %s", new)

    def cache_frankencontrol_addon(self, line: str) -> None:
        """Parse and cache a FRANKENCONTROL STATUS addon message for the UI."""
        # line: "addon=FRANKENCONTROL:1:STATUS:<json>"
        rest = line[len("addon=FRANKENCONTROL:"):]
        _version, sep, remainder = rest.partition(':')
        if not sep or not remainder.startswith("STATUS:"):
            return
        payload_str = remainder[len("STATUS:"):]
        try:
            self.frankencontrol_status = json.loads(payload_str)
            self.frankencontrol_status_received_at = time.time()
        except ValueError as exc:
            self.logger.warning(
                "Malformed FRANKENCONTROL STATUS addon: %s (%s)", line[:120], exc)

    def _update_gps_spoof_state(self):
        """Recompute the FMC's possibly-spoofed lat/lon/altitude from cached PSX state.

        Called whenever Qs121 (true position), Qs572 (SpoofingPage), Qs573
        (GpsDrift) or Qi277 (SpoofStatus) changes while gps_spoofing_egress is
        enabled. Qi277==1 means GPS is being jammed: no fix at all reaches the
        FMC, so there is no spoofed position to compute -- instead the spoofed
        client gets a random mix of decoy positions, see
        _broadcast_qs121_with_spoofing() and _maybe_switch_gps_jam_mode().
        Qi277==2 means the scenario is actively spoofing GPS with a coherent
        false position. Any other value means GPS is unaffected.
        """
        try:
            status = int(self.cache.get_value('Qi277'))
        except (routercache.RouterCacheException, ValueError, TypeError):
            status = 0
        self.gps_jam_active = status == 1
        self.gps_spoof_active = status == 2

        if not self.gps_jam_active:
            # Reset so the next jamming episode starts fresh at the true
            # position instead of resuming on whatever decoy was last shown.
            self.gps_jam_mode = "true"
            self.gps_jam_next_switch_at = 0.0

        if not self.gps_spoof_active:
            self.gps_spoofed_lat = None
            self.gps_spoofed_lon = None
            self.gps_spoofed_alt_ft = None
            self.gps_spoof_bearing_deg = None
            self.gps_spoof_distance_nm = None
            return

        try:
            piba = self.cache.get_value('Qs121').split(';')
            true_lat_deg = math.degrees(float(piba[5]))
            true_lon_deg = math.degrees(float(piba[6]))
            true_alt_ft = float(piba[3]) / 1000.0

            spage = self.cache.get_value('Qs572').split(';')
            spoof_to_lat_deg = math.degrees(float(spage[5]))
            spoof_to_lon_deg = math.degrees(float(spage[6]))

            drift = self.cache.get_value('Qs573').split(';')
            dist_nm = float(drift[0])
            alt_dev_ft = float(drift[1])
        except (routercache.RouterCacheException, ValueError, TypeError, IndexError):
            return

        lat, lon, bearing = variables.gps_spoof_erroneous_position(
            true_lat_deg, true_lon_deg, spoof_to_lat_deg, spoof_to_lon_deg, dist_nm)
        self.gps_spoofed_lat = lat
        self.gps_spoofed_lon = lon
        # GpsDrift's altitude field is signed opposite of (spoofed - true): confirmed live
        # with "spoof to altitude"=8000ft and true altitude=157ft giving alt_dev_ft=-7843,
        # so the erroneous altitude is true_alt_ft MINUS alt_dev_ft (157 - (-7843) = 8000).
        self.gps_spoofed_alt_ft = true_alt_ft - alt_dev_ft
        self.gps_spoof_bearing_deg = bearing
        self.gps_spoof_distance_nm = dist_nm

    def _maybe_switch_gps_jam_mode(self):
        """Switch the GPS jamming decoy-position mode once its dwell time has elapsed.

        Gated on real-world elapsed time (see GPS_JAM_DWELL_MIN_S/MAX_S), not
        on how often this is called, so the dwell duration stays the same
        whether Qs121 is arriving at 5Hz (aircraft moving) or ~1Hz (keepalive
        while stationary). Always switches to a mode different from the
        current one. A "random" mode gets a freshly-rolled random position
        only when entered, so it stays fixed for the whole dwell period like
        the named decoys and the true position do.
        """
        now = time.perf_counter()
        if now < self.gps_jam_next_switch_at:
            return
        modes = ["true", "random"] + [name for name, _, _ in GPS_JAM_DECOY_POSITIONS]
        new_mode = random.choice([m for m in modes if m != self.gps_jam_mode])
        self.gps_jam_mode = new_mode
        if new_mode == "random":
            self.gps_jam_random_lat = random.uniform(-90.0, 90.0)
            self.gps_jam_random_lon = random.uniform(-180.0, 180.0)
        dwell_s = random.uniform(GPS_JAM_DWELL_MIN_S, GPS_JAM_DWELL_MAX_S)
        self.gps_jam_next_switch_at = now + dwell_s
        self.logger.info(
            "GPS jamming: decoy position now %r (next switch in ~%.0fs)", new_mode, dwell_s)

    def _gps_jam_position(self, true_lat_deg, true_lon_deg):
        """Return the (lat, lon) degrees to show the spoofed client for the current jam mode."""
        if self.gps_jam_mode == "true":
            return true_lat_deg, true_lon_deg
        if self.gps_jam_mode == "random":
            return self.gps_jam_random_lat, self.gps_jam_random_lon
        for name, lat, lon in GPS_JAM_DECOY_POSITIONS:
            if name == self.gps_jam_mode:
                return lat, lon
        return true_lat_deg, true_lon_deg

    async def _broadcast_qs121_with_spoofing(self, value):
        """Broadcast a Qs121 value, adjusting what GPS_SPOOFED_CLIENT_NAME receives.

        value is the part after "Qs121=" (semicolon-delimited PiBaHeAlTas
        fields). While GPS is being jammed, no fix at all reaches a real FMC
        (and PSX's own drift values stay at zero during jamming, so there is
        no spoofed position to compute) -- withholding Qs121 entirely would
        leave that client's chart position frozen, which is its own tell, so
        instead it sees a slowly-switching mix of the true position and
        several decoys (see _maybe_switch_gps_jam_mode()). While GPS is being
        spoofed, that client instead gets a modified copy with lat/lon/
        altitude replaced by the FMC's currently-believed (spoofed) position.
        All other clients, and this client at any other time, get the true
        value unchanged.
        """
        targets = []
        if self.config.psx.gps_spoofing_egress and (self.gps_jam_active or self.gps_spoof_active):
            targets = [
                client.peername for client in self.clients.values()
                if client.display_name == GPS_SPOOFED_CLIENT_NAME
            ]
        if not targets:
            await self.client_broadcast(f"Qs121={value}")
            return
        if self.gps_jam_active:
            self._maybe_switch_gps_jam_mode()
            if self.gps_jam_mode == "true":
                await self.client_broadcast(f"Qs121={value}")
                return
            try:
                piba = value.split(';')
                true_lat_deg = math.degrees(float(piba[5]))
                true_lon_deg = math.degrees(float(piba[6]))
                true_alt_ft = float(piba[3]) / 1000.0
            except (ValueError, IndexError):
                await self.client_broadcast(f"Qs121={value}")
                return
            jam_lat, jam_lon = self._gps_jam_position(true_lat_deg, true_lon_deg)
            modified_value = variables.build_spoofed_qs121(value, jam_lat, jam_lon, true_alt_ft)
            await asyncio.gather(
                self.client_broadcast(f"Qs121={value}", exclude=targets),
                self.client_broadcast(f"Qs121={modified_value}", include=targets),
            )
            return
        modified_value = variables.build_spoofed_qs121(
            value, self.gps_spoofed_lat, self.gps_spoofed_lon, self.gps_spoofed_alt_ft)
        await asyncio.gather(
            self.client_broadcast(f"Qs121={value}", exclude=targets),
            self.client_broadcast(f"Qs121={modified_value}", include=targets),
        )

    def _find_network_clients_matching(self, pattern):
        """Return list of (simulator_name, display_name) for matching non-router clients."""
        matches = []
        for router in self.routerinfo.values():
            for conn in router.get('connections', []):
                if conn.get('upstream') or conn.get('is_frankenrouter'):
                    continue
                if re.match(pattern, conn.get('display_name', '')):
                    matches.append((router.get('simulator_name', '?'), conn.get('display_name')))
        return matches

    def _direct_rtt(self, router_uuid):
        """Return the most recent FRDP PING RTT (seconds) measured directly to router_uuid.

        Returns None if router_uuid is not a direct neighbour (our
        upstream, or one of our clients) or no PONG has been received
        from it yet. PING/PONG is never forwarded -- see
        handle_addon_frankenrouter_ping() -- so this is only ever
        available one hop away, never for a router several hops away
        whose ROUTERINFO merely passed through us.
        """
        candidates = list(self.clients.values())
        if self.upstream is not None:
            candidates.append(self.upstream)
        for con in candidates:
            if con.uuid == router_uuid and con.frdp_ping_rtts:
                return statistics.median(con.frdp_ping_rtts[-FRDP_KEEP_RTT_SAMPLES:])
        return None

    def _clock_skews(self):
        """Return (display_name, skew_seconds) for every other known router's clock.

        Every FRDP ROUTERINFO already carries the sender's own "timestamp"
        (time.time(), i.e. UTC) -- no separate message type is needed.
        The raw skew is our local clock (self.routerinfo[router_uuid]
        ['received'], stamped the instant that ROUTERINFO arrived -- see
        handle_addon_frankenrouter_routerinfo() in rules.py) minus the
        sender's self-reported timestamp from that same message --
        positive means our clock is ahead of theirs. That raw figure is
        inflated by however long the ROUTERINFO took to reach us, so when
        router_uuid is a direct neighbour we also have a measured FRDP
        PING/PONG round-trip time for (see _direct_rtt()), we subtract
        half of it: assuming the link's delay is roughly symmetric, the
        one-way transit time is ~RTT/2, which is the standard NTP-style
        one-way offset correction. For a router more than one hop away
        we have no RTT to it, so we fall back to the uncorrected raw
        skew.
        """
        skews = []
        for router_uuid, info in self.routerinfo.items():
            if router_uuid == self.uuid:
                continue
            skew = self._clock_skew(router_uuid, info)
            if skew is None:
                continue
            name = info.get('router_name') or router_uuid
            skews.append((name, skew))
        return skews

    def _navdata_check(self):
        """Return (errors, warnings) comparing PSX navdata across all routers."""
        identity = self.config.identity
        routers = [(f"{identity.router}/{identity.simulator}", self.navdata)]
        for router_uuid, info in self.routerinfo.items():
            if router_uuid == self.uuid:
                continue
            name = f"{info.get('router_name') or router_uuid}/{info.get('simulator_name')}"
            routers.append((name, info.get('navdata')))
        errors, warnings, unknown = navdata.check_navdata(routers)
        # Unknown navdata is normal (a sim not started by the start scripts,
        # or an older router): logged once per router, not a warning
        for name in sorted(set(unknown) - self.navdata_unknown_logged):
            self.logger.info("Navdata version of router %s is unknown", name)
        self.navdata_unknown_logged = set(unknown)
        return errors, warnings

    def _clock_skew(self, router_uuid, info):
        """Return the (RTT-corrected, if possible) clock skew in seconds for one router.

        info is this router's entry in self.routerinfo. Returns None if
        info does not (yet) carry both a "timestamp" and a "received"
        field. See _clock_skews() for the full explanation of the
        calculation and its RTT correction.
        """
        if 'received' not in info or 'timestamp' not in info:
            return None
        skew = info['received'] - info['timestamp']
        rtt = self._direct_rtt(router_uuid)
        if rtt is not None:
            skew -= rtt / 2.0
        return skew

    def maybe_sync_clock_from_upstream_skew(self, upstream_uuid):
        """Best-effort: launch the configured clock-sync script, once per upstream connection.

        Called by rules.py's handle_addon_frankenrouter_routerinfo()
        right after storing a freshly-received ROUTERINFO that arrived
        on our own upstream connection -- our one chance to notice a
        skew before a later resync (ours or anyone else's) corrects it
        and hides the problem. self._clock_sync_attempted latches so
        this only ever runs once per connection; reset in
        reset_after_upstream_connect() so a fresh connection gets its
        own chance.

        config.performance.clock_sync_script (empty by default) must be
        set to the local path of start_scripts/sync_clock.ps1 (or an
        equivalent script) for this to do anything -- see that script
        for what actually happens: it self-elevates via UAC and gives
        up after 1 minute if the prompt is never approved, and respects
        its own $ClockSyncEnabled opt-out, so launching it here is
        always fire-and-forget (Popen() returns immediately) and never
        risks blocking the router.
        """
        if self._clock_sync_attempted:
            return
        script = self.config.performance.clock_sync_script
        if not script:
            return
        self._clock_sync_attempted = True
        skew = self._clock_skew(upstream_uuid, self.routerinfo[upstream_uuid])
        if skew is None or abs(skew) <= self.config.performance.clock_skew_warning:
            return
        if sys.platform != 'win32':
            self.logger.debug(
                "Clock skew %+.1fs with upstream, but not on Windows -- not launching %s",
                skew, script)
            return
        self.logger.warning(
            "Clock skew %+.1fs with upstream detected, launching clock sync script %s",
            skew, script)
        try:
            subprocess.Popen(  # pylint: disable=consider-using-with
                ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script])
        except OSError:
            self.logger.warning("Failed to launch clock sync script %s", script, exc_info=True)

    def _traffic_sender_errors(self):
        """Return errors for clients sending traffic (TfcPos) that shouldn't.

        Only one client, on the traffic master sim, should send TfcPos.
        A client counts when it sent at least TRAFFIC_SENDER_MIN_COUNT in
        the last TRAFFIC_SENDER_WINDOW_S (vPilot sends every 5 s), so a PSX
        main client's single write when it connects doesn't count.
        """
        def recent(times):
            count = sum(1 for t in times if now - t < TRAFFIC_SENDER_WINDOW_S)
            return count >= TRAFFIC_SENDER_MIN_COUNT

        now = time.perf_counter()
        errors = []
        clients = list(self.clients.values())
        local = [c.display_name for c in clients
                 if not c.is_frankenrouter and recent(c.traffic_times)]
        if len(local) > 1:
            errors.append(f"More than one client is sending traffic (TfcPos): {', '.join(local)}")
        for con in clients:
            if con.is_frankenrouter and recent(con.traffic_dropped_times):
                errors.append(
                    f"Dropping traffic (TfcPos) from {con.display_name}: its sim"
                    f" is not the traffic master"
                    f" ({self.sharedinfo['traffic_source_simulator']})")
        return errors

    def get_errors(self):  # pylint: disable=too-many-branches,too-many-locals
        """Return errors for this router (sent in FRDP ROUTERINFO)."""
        errors = []
        if self.args.add_fake_error:
            errors.append(self.args.add_fake_error)
        if self.config.filtering.cdu_menu_tracking:
            errors.extend(self.cdu_menus.conflicts())
        conns = list(self.clients.values())
        if self.is_upstream_connected():
            conns.append(self.upstream)
        buf_limit = self.config.performance.write_buffer_critical_limit
        rx_limit = self.config.performance.received_messages_per_second_critical_limit
        tx_limit = self.config.performance.sent_messages_per_second_critical_limit
        now = int(time.time())
        rate_window = 30
        for con in conns:
            # Skip test until connection has been established for more
            # than 60 seconds. We always have a high message rate
            # during the initial welcome message.
            if (time.perf_counter() - con.connected_at) < 60:
                continue
            buf = con.writer.transport.get_write_buffer_size()
            if buf > buf_limit:
                errors.append(
                    f"Write buffer for {con.display_name} is {buf} bytes"
                    f" (limit {buf_limit})")
            rx = sum(
                con.received_stats.get(now - i, {}).get('received_messages', 0)
                for i in range(1, rate_window + 1)
            ) / rate_window
            if rx > rx_limit:
                errors.append(
                    f"Received message rate for {con.display_name} is {rx:.0f}/s"
                    f" ({rate_window}s avg, limit {rx_limit})")
            tx = sum(
                con.sent_stats.get(now - i, {}).get('sent_messages', 0)
                for i in range(1, rate_window + 1)
            ) / rate_window
            if tx > tx_limit:
                errors.append(
                    f"Sent message rate for {con.display_name} is {tx:.0f}/s"
                    f" ({rate_window}s avg, limit {tx_limit})")
        filterstatus = self.get_filter_status()
        if len(filterstatus['elevation']['disabled']) > 1:
            errors.append(
                f"More than one sim is sending MSFS elevation to PSX:"
                f" {filterstatus['elevation']['disabled']}")
        if len(filterstatus['traffic']['disabled']) > 1:
            errors.append(
                f"More than one sim is sending vPilot traffic data:"
                f" {filterstatus['traffic']['disabled']}")
        errors.extend(self._traffic_sender_errors())
        # "No sim is sending" is a network-wide check: only the master sim router
        # has a complete view, so only it should report these errors.
        if self.get_router_type() == 'master':
            if len(filterstatus['elevation']['disabled']) < 1:
                errors.append("No sim is sending MSFS elevation to PSX")
            if len(filterstatus['traffic']['disabled']) < 1:
                errors.append("No sim is sending vPilot traffic data")
            # Clock skew is only a warning (get_warnings()), however large: an
            # error is a red (ROUTER) on every sim's EICAS, and a joining sim
            # an hour off forced a disconnect just before takeoff (2026-11-04)
            errors.extend(self._navdata_check()[0])
            pilots = sorted(sim for sim, (conn, mode) in self.vatsim_sims().items()
                            if conn == 'online' and mode == 'normal')
            if len(pilots) > 1:
                errors.append(f"More than one sim is online on VATSIM (not as observer): "
                              f"{', '.join(pilots)}")
        if self.config.identity.type == 'master':
            errors.extend(self._same_sim_name_errors())
            for pattern in MASTER_ADDON_PATTERNS:
                matches = self._find_network_clients_matching(pattern)
                if len(matches) > 1:
                    errors.append(
                        f"More than one client matching '{pattern}'"
                        f" ({len(matches)} clients in:"
                        f" {', '.join(sim for sim, _ in matches)})")
        return errors

    def _same_sim_name_errors(self):
        """Return an error for each slave router using the master's own simulator name.

        Master only. The routers tell sims apart by [identity] simulator, so a
        slave sim named like the master sim is taken for the master sim: it
        never gets a seat (apply_seat_request()), and per-sim filtering (vPilot
        status, ACP) treats it as the master's own. An easy mistake when one
        person runs a local master and slave (2026-11-11). From the slave
        routers' ROUTERINFO (last 60 s), so routers further down count too.
        """
        own = self.config.identity.simulator
        now = time.time()
        return [f"Slave router {info.get('router_name', '?')} uses the master's simulator "
                f"name {own}: give the slave sim its own [identity] simulator name"
                for uuid, info in sorted(self.routerinfo.items())
                if uuid != self.uuid and info.get('type') == 'slave' and
                info.get('simulator_name') == own and now - info.get('received', 0) < 60]

    def get_warnings(self):  # pylint: disable=too-many-branches,too-many-locals
        """Return warnings for this router (printed locally, not sent in ROUTERINFO)."""
        warnings = []
        conns = list(self.clients.values())
        if self.is_upstream_connected():
            conns.append(self.upstream)
        perf = self.config.performance
        now = int(time.time())
        rate_window = 30
        for con in conns:
            if (time.perf_counter() - con.connected_at) < 60:
                continue
            rx = sum(
                con.received_stats.get(now - i, {}).get('received_messages', 0)
                for i in range(1, rate_window + 1)
            ) / rate_window
            if perf.received_messages_per_second_warning_limit < rx \
                    <= perf.received_messages_per_second_critical_limit:
                warnings.append(
                    f"Received message rate for {con.display_name} is {rx:.0f}/s"
                    f" ({rate_window}s avg,"
                    f" limit {perf.received_messages_per_second_warning_limit})")
            tx = sum(
                con.sent_stats.get(now - i, {}).get('sent_messages', 0)
                for i in range(1, rate_window + 1)
            ) / rate_window
            if perf.sent_messages_per_second_warning_limit < tx \
                    <= perf.sent_messages_per_second_critical_limit:
                warnings.append(
                    f"Sent message rate for {con.display_name} is {tx:.0f}/s"
                    f" ({rate_window}s avg,"
                    f" limit {perf.sent_messages_per_second_warning_limit})")
        if self.get_router_type() == 'master':
            for name, skew in self._clock_skews():
                if abs(skew) > perf.clock_skew_warning:
                    warnings.append(
                        f"Router {name}'s clock is off by {skew:+.1f}s"
                        f" (limit {perf.clock_skew_warning:.0f}s)")
            warnings.extend(self._navdata_check()[1])
            sims = self.vatsim_sims()
            pilots = sorted(sim for sim, (conn, mode) in sims.items()
                            if conn == 'online' and mode == 'normal')
            offline = sorted(sim for sim, (conn, _) in sims.items() if conn == 'offline')
            if pilots and offline:
                warnings.append(f"{', '.join(pilots)} online on VATSIM, but "
                                f"{', '.join(offline)} not connected")
        checks = self.config.check
        if checks is None:
            return warnings
        for check in checks:
            count = 0
            if check.checktype == 'is_frankenrouter':
                for client in self.clients.values():
                    if client.is_frankenrouter:
                        count += 1
                if check.limit_min and count < check.limit_min:
                    warnings.append(f"Too few ({count}) frankenrouter clients")
                if check.limit_max and count > check.limit_max:
                    warnings.append(f"Too many ({count}) frankenrouter clients")
            elif check.checktype == 'name_regexp':
                regexp = check.regexp
                for client in self.clients.values():
                    if re.match(regexp, client.display_name):
                        count += 1
                if check.limit_min and count < check.limit_min:
                    warnings.append(f"Too few ({count}) clients matching {regexp}")
                if check.limit_max and count > check.limit_max:
                    warnings.append(f"Too many ({count}) clients matching {regexp}")
        return warnings

    def print_client_errors(self):
        """Print current router errors and warnings."""
        for error in self.get_errors():
            self.logger.warning("ERROR: %s", error)
        for warning in self.get_warnings():
            self.logger.warning("WARNING: %s", warning)

    async def status_display_task(self, name):
        """Status display Task."""
        try:
            last_display = 0.0
            while True:
                await asyncio.sleep(1.0)
                if self.basic_mode and not self.basic_mode_console_on:
                    if not self.upstream_data_flowing():
                        continue
                    # Connected: from now on, show the normal console log
                    # and status display (and keep showing them even if the
                    # connection drops later).
                    self.basic_mode_console_on = True
                    if self.console_handler is not None:
                        self.console_handler.setLevel(logging.NOTSET)
                    self.logger.info(
                        "Connected to the master sim - showing the router's normal"
                        " console output from now on (the Basic Mode web page at %s"
                        " keeps working)", BASIC_MODE_URL)
                    self.status_display_requested = name
                display = False
                if self.status_display_requested:
                    display = True
                    self.logger.debug(
                        "Status display refresh requested by %s",
                        self.status_display_requested)
                if time.perf_counter() - last_display > self.args.status_interval:
                    display = True
                if display:
                    self.print_status()
                    last_display = time.perf_counter()
                    self.status_display_requested = False
                    self.print_client_errors()
                    self.print_aircraft_status()
                    self.print_warnings()
                    self.print_variable_stats()
        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of status_display_task()

    def _housekeeping_disable_filters_if_standalone(self):
        """Disable elevation and traffic filter for standalone router.

        If we have an upstream and it's been connected for long
        enough, we can check sharedinfo. If there is no filter data in
        sharedinfo, we know we are not part of a shared cockpit setup,
        and we can then disable the filters.
        """
        if self.is_upstream_connected():
            if self.upstream.is_frankenrouter:
                # We are not standalone, do nothing
                return
            if self.config.identity.type == 'master':
                # We are a designated sharedinfo master, ensure filters off
                if self.filter_elevation:
                    self.logger.info("Standalone or master sim - elevation filter disabled")
                    self.filter_elevation = False
                    self.status_display_requested = True
                if self.filter_traffic:
                    self.logger.info("Standalone or master sim - traffic filter disabled")
                    self.filter_traffic = False
                    self.status_display_requested = True
            # Try to autodetect a standalone router (but not
            # configured as a master sim router):
            #
            # If we have an upstream connection that is not identified
            # a frankenrouter and we have been connected for long
            # enough, assume we are connected to a PSX main server,
            # i.e standalone router.
            upstream_connection_time = time.perf_counter() - self.upstream.connected_at
            if upstream_connection_time > FRDP_SHAREDINFO_INTERVAL:
                if self.filter_elevation:
                    self.logger.info("Standalone or master sim - elevation filter disabled")
                    self.filter_elevation = False
                    self.status_display_requested = True
                if self.filter_traffic:
                    self.logger.info("Standalone or master sim - traffic filter disabled")
                    self.filter_traffic = False
                    self.status_display_requested = True

    def _housekeeping_check_router_type(self):
        """Enforce router type consistency once upstream identity is known.

        If the upstream has identified itself as a frankenrouter, this router
        is a slave.  Update type from 'unknown' to 'slave', or shut down if
        the configured type is incompatible (master/standalone cannot have a
        frankenrouter upstream).
        """
        if not self.is_upstream_connected() or not self.upstream.is_frankenrouter:
            return
        if self.config.identity.type in ('unknown', 'slave'):
            if self.config.identity.type == 'unknown':
                self.logger.info(
                    "Upstream is a frankenrouter; setting identity.type to 'slave'")
                self.config.identity.type = 'slave'
                self.status_display_requested = True
        else:
            raise SystemExit(
                f"Upstream is a frankenrouter but identity.type is "
                f"'{self.config.identity.type}' — expected 'slave' or 'unknown'. "
                f"Check your config file.")

    async def _housekeeping_enforce_settings(self):
        """Correct any ENFORCED_SETTINGS entry that has drifted from its expected value.

        Master-sim-router only: a situ load (or someone poking at PSX's
        own config UI) can silently revert one of these; a slave or
        standalone router has no authority to override what the real PSX
        session actually has. Runs every housekeeping tick
        (HOUSEKEEPING_INTERVAL, currently 10s), well under the "check at
        least every 30s" requirement -- no separate subscription/change
        hook is needed since this cadence already satisfies it.
        """
        if self.get_router_type() != 'master':
            return
        for key, check in ENFORCED_SETTINGS.items():
            if key == "Qi202" and not self.config.psx.collision_damage_off:
                continue  # [psx] collision_damage_off = false: testing only
            try:
                current = self.cache.get_value(key)
            except routercache.RouterCacheException:
                continue  # not seen yet -- nothing to correct
            corrected = check(current)
            if corrected is not None:
                self.logger.info(
                    "%s drifted (%r), resetting to %r", key, current, corrected)
                self.cache.update(key, corrected)
                # PSX doesn't echo a client's write back, so the clients
                # (and the slave sims' PSX instances behind them) get the
                # corrected value from us
                await asyncio.gather(
                    self.send_to_upstream(f"{key}={corrected}"),
                    self.client_broadcast(f"{key}={corrected}"),
                )

    async def _housekeeping_enable_psx_elevation_database(self):
        """Switch back to PSX's internal elevation database.

        If no sim is injecting elevation data into the network, we
        should switch back to PSX's internal elevation database.

        If no one is injecting elevation data into the network. Only
        do this on the master sim router, i.e a router whose upstream
        is connected but not a frankenrouter.
        """
        if self.get_router_type() == 'master':
            try:
                time_since_elevation_injection = self.cache.get_age("Qi198")
                if time_since_elevation_injection > PSX_RESUME_ELEVATION_AFTER:
                    if self.args.disable_elevation_reset:
                        self.logger.info(
                            "PSX elevation not reset due --disable-elevation-reset")
                    else:
                        self.logger.warning(
                            "Qi198 not seen in %d s, enabling PSX elevation database",
                            PSX_RESUME_ELEVATION_AFTER
                        )
                        self.cache.update("Qi198", PSX_RESUME_ELEVATION)
                        await self.send_to_upstream(f"Qi198={PSX_RESUME_ELEVATION}")
            except routercache.RouterCacheException:
                # No Qi198 in cache yet
                pass

    async def _housekeeping_enable_master_caution(self):  # pylint: disable=too-many-branches
        """Send master caution if errors detected.

        Only do this check on the master sim router, and only once the upstream
        connection has completed its initial welcome (load1/load2/load3). Before
        that, self.routerinfo hasn't been repopulated with even our own fresh
        entry yet, so every check below looks like "no sim is sending
        elevation/vPilot data" -- a guaranteed false positive on every
        (re)connect. Worse, if that false positive writes Qs418=FRANKENROUTER to
        upstream while its own resync is still in flight, the resync's own
        (stale) Qs418 value can land moments later and silently overwrite our
        write in the cache -- which then permanently desyncs the "else" branch's
        `mcmessage == message` clear check below, since the cache never again
        reads back exactly what we sent. Real incident: a router restart during
        a 50+-client mass-reconnect left a "FRANKENROUTER" caution stuck for the
        rest of the session, because this exact race fired on the very first
        housekeeping tick after reconnecting.
        """
        if not self.upstream_ever_welcomed:
            return
        # A slave router only knows its upstream is a frankenrouter after
        # the first FRDP PING (or name), so for the first seconds after
        # connecting get_router_type() says "master": without the config
        # check a slave could write (ROUTER) to the master sim on joining
        # (seen 2026-10-30).
        if self.config.identity.type != 'slave' and self.get_router_type() == 'master':
            # Parenthesized rather than a bare word so this doesn't look like
            # a genuine Boeing master caution message on the EICAS.
            message = "(ROUTER)"
            filterstatus = self.get_filter_status()
            state_ok = True
            if len(filterstatus['elevation']['disabled']) > 1:
                state_ok = False
            if len(filterstatus['elevation']['disabled']) < 1:
                state_ok = False
            if len(filterstatus['traffic']['disabled']) > 1:
                state_ok = False
            if len(filterstatus['traffic']['disabled']) < 1:
                state_ok = False
            for ri_uuid, info in self.routerinfo.items():
                if info.get('errors'):
                    self.logger.warning(
                        "Router %s (%s) reports errors: %s",
                        info.get('router_name', ri_uuid),
                        info.get('simulator_name', '?'),
                        info['errors'])
                    state_ok = False
            try:
                mcmessage = self.cache.get_value("Qs418")
            except routercache.RouterCacheException:
                mcmessage = ""
            if not state_ok:
                time_since_warning = time.perf_counter() - self.filter_warning_sent
                if time_since_warning > FILTER_WARNING_INTERVAL:
                    # Send master caution
                    # Qs418="FreeMsgW"; Mode=ECON; Min=0; Max=16;
                    self.logger.warning(
                        "One or more routers has an error, sending FRANKENROUTER MC")
                    self.filter_warning_sent = time.perf_counter()
                    self.cache.update("Qs418", message)
                    await self.send_to_upstream(f"Qs418={message}")
                    await self.client_broadcast(f"Qs418={message}")
            else:
                self.filter_warning_sent = 0
                if mcmessage == message:
                    # Clear message (but not any other master caution we might have)
                    self.logger.warning("All routers error-free, clearing MC")
                    self.cache.update("Qs418", "")
                    await self.send_to_upstream("Qs418=")
                    await self.client_broadcast("Qs418=")
                    self.connection_state_changed()

    def _housekeeping_remove_stale_masters(self):
        """Remove a stale elevation or traffic master, and give it back if it returns.

        When the elevation or traffic master sim is no longer on the network
        (no ROUTERINFO from it), remove it from sharedinfo at once (so the
        missing-source error shows), but remember it: if it comes back while
        the role is still unassigned, it gets the role back (WorldFlight 2026:
        a slave's internet dropped twice, and its crew had to claim the roles
        again each time). Assigning the role to another sim forgets it.
        """
        present = {router['simulator_name'] for router in self.routerinfo.values()}
        for field, what in (('elevation_source_simulator', 'elevation'),
                            ('traffic_source_simulator', 'traffic')):
            source = self.sharedinfo[field]
            previous = self._previous_sources.get(field)
            if source == "NOSIM" and previous in present:
                del self._previous_sources[field]
                self.logger.info("Restoring %s master %s (back on the network)", what, previous)
                self._set_source(field, previous, "NOSIM", 'previous master back')
            elif source != "NOSIM" and source not in present:
                self._previous_sources[field] = source
                self.logger.info("Removing stale %s master %s (will be restored if it comes back)",
                                 what, source)
                self._set_source(field, "NOSIM", source, 'stale master removed')
            elif source != "NOSIM" and previous is not None:
                del self._previous_sources[field]       # someone else has the role now

    def _set_source(self, field, value, prev, reason):
        """Set an elevation/traffic source in sharedinfo, tell the network, record it."""
        self.sharedinfo[field] = value
        self.frdp_sharedinfo_requested = True
        self.record_sim_event('sharedinfo_change', field=field, value=value, prev=prev,
                              reason=reason)

    def _housekeeping_log_unnamed_clients(self):
        """Record client_connected for clients that haven't sent a name within 30 seconds."""
        for client in list(self.clients.values()):
            if client.client_id in self._sim_events_clients_recorded:
                continue
            if time.perf_counter() - client.connected_at < 30.0:
                continue
            self._sim_events_clients_recorded.add(client.client_id)
            conn_ts = time.time() - (time.perf_counter() - client.connected_at)
            self.record_sim_event('client_connected', ts=conn_ts,
                                  client_name=client.peername)

    async def _housekeeping_purge_stale_auth_pending(self):
        """Close and remove connections stuck as 'auth pending' too long.

        A connection shows as 'auth pending' when it has no access
        level yet and hasn't announced a name (see
        ClientConnection.update_access_level() in connection.py). A
        real client authenticates or identifies itself within
        seconds; one that doesn't is either misbehaving or abandoned
        (e.g. a stale scanner connection), so close it once it has sat
        unauthenticated for AUTH_PENDING_TIMEOUT seconds. Already-closed
        connections are purged separately, unconditionally, by the
        "Remove closed client connections" step in housekeeping_task().
        """
        for client in list(self.clients.values()):
            if client.display_name != 'auth pending':
                continue
            if client.closed or client.is_closing:
                continue
            if time.perf_counter() - client.connected_at <= AUTH_PENDING_TIMEOUT:
                continue
            self.logger.warning(
                "Closing connection %s, stuck as 'auth pending' for over %d s",
                client.peername, AUTH_PENDING_TIMEOUT)
            await self.close_client_connection(client, clean=False)

    async def _crew_alertness_activity(self, sender, line):
        """Pass a Qh write from a client to the crew alertness monitor."""
        key = line.split('=', 1)[0]
        if not self.crew_alertness.activity(key, time.perf_counter()):
            return
        if self.config.crew_alertness.mode == 'debug':
            self.logger.info("Crew alertness: activity %s (%s) from %s",
                             line, self.variables.get_variable_name(key), sender.display_name)
        level = self.crew_alertness.cleared_by_activity()
        if level:
            await self._crew_alertness_message(
                level, None, f"crew activity: {line} from {sender.display_name}")
        elif isinstance(self._crew_alertness_test, float):
            self._crew_alertness_test = None
            await self._crew_alertness_message(
                'W', None, f"test ended by crew activity: {line}")

    async def _crew_alertness_message(self, old, new, reason):
        """Move the crew alertness EICAS message from level old to level new (None = none).

        Levels are 'A', 'C', 'W' (FreeMsgA/C/W). A level's message is only
        cleared if it still shows our text.
        """
        text = self.config.crew_alertness.message
        names = {'A': 'advisory', 'C': 'caution', 'W': 'warning'}
        if new:
            self.logger.info("Crew alertness: %r %s (%s)", text, names[new], reason)
        else:
            self.logger.info("Crew alertness: clearing %r %s (%s)", text, names[old], reason)
        self.record_sim_event('crew_alertness', level=new or 'clear', reason=reason)
        updates = []
        if old:
            key = crewalertness.FREE_MSG_KEYWORDS[old]
            try:
                current = self.cache.get_value(key)
            except routercache.RouterCacheException:
                current = ""
            if current == text:
                updates.append((key, ""))
        if new:
            updates.append((crewalertness.FREE_MSG_KEYWORDS[new], text))
        for key, value in updates:
            self.cache.update(key, value)
            await self.send_to_upstream(f"{key}={value}")
            await self.client_broadcast(f"{key}={value}")
        self.frdp_sharedinfo_requested = True     # slave routers' Utils pages
        if new:
            await self._crew_alertness_sound()

    async def _crew_alertness_sound(self):
        """Broadcast the configured alert sound message (e.g. PSX Sounds), if any."""
        sound = self.config.crew_alertness.sound
        if sound:
            self._crew_alertness_sound_sent = time.perf_counter()
            await self.client_broadcast(sound)

    async def _housekeeping_crew_alertness(self):
        """Raise, escalate or clear the crew alertness alert (crewalertness.py), master only."""
        cam = self.crew_alertness
        if cam is None or self.config.identity.type != 'master':
            return
        try:
            airborne = str(self.cache.get_value("Qi257")) == "0"     # OnGround
        except routercache.RouterCacheException:
            airborne = False
        if airborne and self.config.crew_alertness.stop_when_paused:
            # Paused or motion freeze (SimPaused 2 or 1): like the ground,
            # the timer stops (it measures wall clock time, for the people)
            try:
                airborne = str(self.cache.get_value("Qi129")) in ("0", "")
            except routercache.RouterCacheException:
                pass
        try:
            # PiBaHeAlTas: pitch;bank;heading;altitude (1/1000 ft);...
            altitude = int(str(self.cache.get_value("Qs121")).split(';')[3]) / 1000
        except (routercache.RouterCacheException, IndexError, ValueError):
            altitude = None
        now = time.perf_counter()
        await self._crew_alertness_test_tick(now)
        old = cam.level
        change = cam.tick(now, airborne, altitude)
        if change == 'clear':
            if not cam.enabled:
                why = "monitor turned off"
            elif not airborne:
                why = "on the ground or paused"
            else:
                why = f"below {cam.min_altitude} ft"
            await self._crew_alertness_message(old, None, why)
        elif change:
            await self._crew_alertness_message(
                old, change, f"no crew activity for {cam.idle(now) / 60:.0f} min in {cam.phase}")
        elif cam.level and self.config.crew_alertness.sound_repeat:
            if now - self._crew_alertness_sound_sent >= self.config.crew_alertness.sound_repeat:
                await self._crew_alertness_sound()

    async def _crew_alertness_test_tick(self, now):
        """Show a requested test warning, or take it down when its time is up."""
        if self._crew_alertness_test == 'pending':
            self._crew_alertness_test = None
            if self.crew_alertness.level is None:    # a real alert is up: no test
                self._crew_alertness_test = now + CREW_ALERTNESS_TEST_S
                await self._crew_alertness_message(None, 'W', "test")
        elif self._crew_alertness_test is not None and now >= self._crew_alertness_test:
            self._crew_alertness_test = None
            if self.crew_alertness.level is None:
                await self._crew_alertness_message('W', None, "test over")

    async def _housekeeping_no_upstream_warning(self):
        """On a slave router, put up (ROUTER) in our own sim while we have no master.

        Without the master connection the sim gets no data (it seems frozen),
        and the master's own (ROUTER) warning can't reach it. After
        NO_UPSTREAM_WARNING_S without upstream we show the warning
        (FreeMsgW, Qs418) to our own clients; crews know to look at the
        router console then. When we're connected again the master's welcome
        sends its own Qs418, which replaces ours.
        """
        if self.config.identity.type != 'slave':
            return
        if self.is_upstream_connected():
            self._upstream_lost_at = None
            self._no_upstream_warning_shown = False
            return
        now = time.perf_counter()
        if self._upstream_lost_at is None:
            self._upstream_lost_at = now
        if self._no_upstream_warning_shown or now - self._upstream_lost_at < NO_UPSTREAM_WARNING_S:
            return
        self._no_upstream_warning_shown = True
        self.logger.warning(
            "No connection to the master sim for %.0f s: showing (ROUTER) in this sim",
            now - self._upstream_lost_at)
        # What PSX's main server would send for it: the text, the free
        # warning (id 0) in the EicasW list, and both MASTER WARNING lights
        # (bit 128); a PSX main client shows only what's in the list
        eicasw = [i for i in str(self._cached("Qs130")).split(';') if i]
        if '0' not in eicasw:
            eicasw.insert(0, '0')
        await self._send_to_clients("Qs418", "(ROUTER)")
        for key in ("Qh114", "Qh115"):      # MastWarnCp, MastWarnFo
            await self._send_to_clients(key, self._cached_int(key) | MASTER_WARNING_LIGHT)
        await self._send_to_clients("Qs130", ';'.join(eicasw) + ';')
        # EicasMsgPaging: its 3rd field follows the number of warnings (PSX
        # sent 0;0;1;0;0 with its own (ROUTER)); then EicasMsgUpd (DELTA),
        # which PSX sends with every change to the message lists
        paging = (str(self._cached("Qs135")) or "0;0;0;0;0").split(';')
        paging += ['0'] * (5 - len(paging))
        paging[2] = str(len(eicasw))
        await self._send_to_clients("Qs135", ';'.join(paging))
        await self.client_broadcast("Qi138=1")

    async def _no_upstream_master_warning_push(self, line):
        """Without the master, a MASTER WARNING push in our sim turns both lights off."""
        _, _, value = line.partition("=")
        try:
            pushed = int(value) & 1
        except ValueError:
            return
        if not pushed:
            return
        for k in ("Qh114", "Qh115"):
            await self._send_to_clients(k, self._cached_int(k) & ~(MASTER_WARNING_LIGHT | 1))

    def _cached(self, key, default=""):
        try:
            return self.cache.get_value(key)
        except routercache.RouterCacheException:
            return default

    def _cached_int(self, key):
        try:
            return int(self._cached(key, 0))
        except (TypeError, ValueError):
            return 0

    async def _send_to_clients(self, key, value):
        """Set a value in the cache and send it to all our clients (not upstream)."""
        self.cache.update(key, value)
        await self.client_broadcast(f"{key}={value}")

    def set_crew_alertness(self, enabled, source):
        """Turn the crew alertness monitor on or off (master only); not saved."""
        if self.config.identity.type != 'master':
            return
        self.crew_alertness.enabled = enabled
        self.logger.info("Crew alertness monitor turned %s (%s)", "on" if enabled else "off",
                         source)
        self.frdp_sharedinfo_requested = True

    def test_crew_alertness(self, source):
        """Show PILOT RESPONSE as a warning, with the sound, as a test (master only)."""
        if self.config.identity.type != 'master':
            return
        self.logger.info("Crew alertness monitor test (%s)", source)
        self._crew_alertness_test = 'pending'     # shown by the housekeeping task

    async def request_crew_alertness(self, command, source):
        """Crew alertness monitor 'on', 'off' or 'test': here on the master, else ask upstream."""
        if self.config.identity.type == 'master':
            if command == 'test':
                self.test_crew_alertness(source)
            else:
                self.set_crew_alertness(command == 'on', source)
        elif self.config.identity.type == 'slave':
            self.logger.info("Asking the master router for crew alertness monitor %s (%s)",
                             command, source)
            await self.send_to_upstream(
                f"addon=FRANKENROUTER:{self.frdp_version}:CREW_ALERTNESS:{command}")

    async def _housekeeping_cdu_menus(self):
        """Clean up CDU menu prompts whose addon disconnected (see cdumenus.py)."""
        timeout = self.config.filtering.cdu_menu_stale_timeout
        if not self.config.filtering.cdu_menu_tracking or not timeout:
            return
        if not self.is_upstream_connected():
            return      # keep them until there's somewhere to send the cleanup
        for (claim, cdu, pos, line, restored) in self.cdu_menus.due(time.perf_counter(), timeout):
            where = cdumenus.position_name(cdu, pos)
            if restored is None:
                self.logger.warning(
                    "Removing stale %s prompt %r: %s disconnected over %s s ago",
                    where, claim.text, claim.owner, timeout)
            else:
                self.logger.warning(
                    "Replacing stale %s prompt %r (%s disconnected over %s s ago) with %r from %s",
                    where, claim.text, claim.owner, timeout, restored.text, restored.owner)
            await self.send_to_upstream(line)

    def _cdu_menu_update(self, sender, line):
        """Record a cduX= message from a client; log a new conflict.

        Returns the line to send upstream instead of this one, or None (see
        CduMenus.update()).
        """
        key, _, value = line.partition('=')
        if sender.is_frankenrouter:
            owner = f"sim {sender.simulator_name} (router {sender.display_name})"
            program = f"router:{sender.simulator_name}"
        else:
            owner = f"{sender.display_name} in {self.config.identity.simulator}"
            program = sender.client_provided_id or ''
        conflict, instead = self.cdu_menus.update(key, value, sender.client_id, owner, program)
        if conflict:
            self.logger.warning("CDU menu conflict: %s", conflict)
        if instead:
            self.logger.info("%s removed its CDU menu prompt; showing the other addon's again: %s",
                             owner, instead)
        return instead

    def _housekeeping_mcp_window(self):
        """Log pending MCP window values that have been stable for more than 5 seconds."""
        if self.config.identity.type not in ('master', 'standalone'):
            return
        if self.last_load1 > self.last_load3:
            return
        now = time.perf_counter()
        logged = [k for k, p in self._mcp_window_pending.items() if now - p['since'] > 5.0]
        for key in logged:
            pending = self._mcp_window_pending.pop(key)
            if pending['value'] == pending['prev']:
                continue  # knob returned to its original value — no net change
            if key == 'Qi32':
                # McpWdoSpd > 950 means the SPD window is blanked (AFDS controls speed).
                # Suppress oscillations that stay within the blanked range.
                try:
                    val = int(pending['value'])
                    prev_val = int(pending['prev']) if pending['prev'] is not None else val
                    if val > 950 and prev_val > 950:
                        continue
                except (ValueError, TypeError):
                    pass
            self.record_sim_event(
                'mcp_window', key=key,
                value=pending['value'], prev=pending['prev'])

    async def _housekeeping_refresh_qs121(self):
        """Re-broadcast Qs121 when PSX stops sending it (aircraft stationary).

        PSX sends Qs121 at 5 Hz while moving but stops when stationary. Slave
        routers still need it at a steady rate, so we re-send the cached value
        when it has not been updated for more than 1 s.

        PSX main clients may ignore an identical Qs121 value. We alternate ±1
        unit (1e-5 rad, 0.0006 deg) on bank (index 1) so each keepalive is unique while remaining
        physically imperceptible on a stationary aircraft.
        """
        if self.config.identity.type not in ['master', 'standalone']:
            return
        if not self.config.psx.qs121_keepalive:
            return
        if not self.cache.has_keyword('Qs121'):
            return
        age = self.cache.get_age('Qs121')
        if age <= 1.0:
            return
        # Qi257 (OnGround): the ±1-unit (1e-5 rad) bank wobble is imperceptible for a
        # stationary aircraft on the ground, but the same trick applied to
        # an airborne (but momentarily motionless, e.g. frozen/paused)
        # aircraft is not a safe assumption. Qi257==1 means on the ground,
        # so only proceed when that's confirmed - not just "not known to
        # be airborne" - so an unknown/not-yet-cached Qi257 inhibits too.
        qi257 = self.cache.get_value('Qi257') if self.cache.has_keyword('Qi257') else None
        if qi257 != 1:
            self.logger.warning(
                "Qs121 keepalive inhibited: aircraft not confirmed on ground (Qi257=%s), "
                "no Qs121 seen in %.1fs",
                qi257, age)
            return
        parts = self.cache.get_value('Qs121').split(';')
        delta = 1 if self.qs121_keepalive_flip else -1
        self.qs121_keepalive_flip = not self.qs121_keepalive_flip
        parts[1] = str(int(parts[1]) + delta)
        value = ';'.join(parts)
        time_since_warning = time.perf_counter() - self.qs121_keepalive_last_warning
        if time_since_warning > 60.0:
            self.logger.info(
                "No Qs121 seen in %.1fs, re-sending keepalive (normal when stationary)",
                age)
            self.qs121_keepalive_last_warning = time.perf_counter()
        await self._broadcast_qs121_with_spoofing(value)

    async def _housekeeping_check_write_buffers(self):
        """Disconnect clients whose write buffer exceeds 50% of the high water mark."""
        for client in list(self.clients.values()):
            if client.is_closing:
                continue
            transport = client.writer.transport
            _, high = transport.get_write_buffer_limits()
            buf = transport.get_write_buffer_size()
            if buf > high // 2:
                self.logger.warning(
                    "!!! Write buffer for %s is %d bytes"
                    " (50%% of high water mark %d) - forcibly disconnecting",
                    client.display_name, buf, high)
                self.status_display_requested = True
                await self.close_client_connection(client, clean=False)

    async def _housekeeping_irs_align_fix(self):
        """Broadcast IRS_ALIGN_FIX_VALUE when any IRS hits 60000 and all are above 59000."""
        if not self.config.psx.irs_align_fix:
            return
        now = time.perf_counter()
        any_just_aligned = False
        if self.cache.has_keyword('Qs355'):
            try:
                parts = [int(p) for p in self.cache.get_value('Qs355').split(';')]
                any_just_aligned = (
                    any(p == 60000 for p in parts) and
                    all(p > 59000 for p in parts)
                )
            except (ValueError, AttributeError):
                pass
        if not any_just_aligned:
            self._irs_all_aligned_since = None
            self._irs_fix_sent = False
            return
        if self._irs_all_aligned_since is None:
            self._irs_all_aligned_since = now
        if self._irs_fix_sent:
            return
        if now - self._irs_all_aligned_since >= IRS_ALIGN_FIX_DELAY:
            self.logger.info(
                "IRS alignment fix: IRS alignment detected (Qs355=%s),"
                " broadcasting %s",
                self.cache.get_value('Qs355'), IRS_ALIGN_FIX_VALUE)
            await self.send_to_upstream(IRS_ALIGN_FIX_VALUE)
            await self.client_broadcast(IRS_ALIGN_FIX_VALUE)
            self.cache.update('Qs355', '102000;102000;102000')
            self._irs_fix_sent = True

    def orchestration_delay_s(self):
        """Return the delay (s) for weather-zone writes to Orchestration clients.

        frankenweather announces it in every FRANKENWEATHER:WXMODES message
        (at least every 30 s); none for ORCHESTRATION_DELAY_STALE_S: 0.
        """
        delay, _, at = self._orchestration_delay
        if time.perf_counter() - at > ORCHESTRATION_DELAY_STALE_S:
            return 0.0
        return delay

    def orchestration_feed_fresh(self, zone):
        """Return True while frankenweather's WxMode feed for zone (None: any zone) is current."""
        if zone is None:
            return any(self.orchestration_feed_fresh(z) for z in list(self._orchestration_feed_at))
        at = self._orchestration_feed_at.get(zone)
        return at is not None and time.perf_counter() - at < ORCHESTRATION_FEED_FRESH_S

    def stale_traffic_fix(self, sender, line):
        """Return the TfcPos line from sender with frozen vPilot targets dead-reckoned or removed.

        Temporary workaround, opt-in: see stale_traffic.py and [filtering]
        stale_traffic_dead_reckon_seconds. Lines from other clients, or
        with the filter off, are returned unchanged. The traffic log
        keeps vPilot's original line (DATA FROM), and shows what we sent
        on (DATA TO).
        """
        seconds = self.stale_traffic_limit()
        if not seconds or sender.is_frankenrouter or self.filter_traffic:
            # (filter_traffic: not the traffic master's sim, its traffic is dropped anyway)
            return line
        if not self.is_stale_traffic_client(sender):
            return line
        if sender.stale_traffic is None:
            sender.stale_traffic = stale_traffic.StaleTrafficFilter(dead_reckon_s=seconds)
            self.logger.warning("Stale traffic filter (temporary vPilot workaround) on for %s: "
                                "frozen targets dead-reckoned for up to %s s, then removed",
                                sender.display_name, seconds)
        sender.stale_traffic.dead_reckon_s = seconds
        value, logs = sender.stale_traffic.process(line.split('=', 1)[1], time.monotonic())
        for text in logs:
            self.logger.warning("%s (from %s)", text, sender.display_name)
            self.stale_traffic_log.append(f"{time.strftime('%H:%M:%S', time.gmtime())}Z {text}")
        return 'Qs450=' + value

    def stale_traffic_limit(self):
        """Return the stale traffic fix's dead-reckoning limit in seconds (0: off)."""
        if self.stale_traffic_seconds is None:
            return self.config.filtering.stale_traffic_dead_reckon_seconds
        return self.stale_traffic_seconds

    def is_stale_traffic_client(self, client):
        """Return True if client is one the stale traffic fix applies to (its vPilot plugin)."""
        names = self.config.filtering.stale_traffic_client_names
        return (not client.is_frankenrouter and
                (client.client_provided_id in names or client.display_name in names))

    def set_stale_traffic_seconds(self, seconds):
        """Change the stale traffic fix at runtime (0: off; not saved to the config)."""
        prev = self.stale_traffic_limit()
        self.stale_traffic_seconds = seconds
        if seconds == prev:
            return
        self.logger.warning("Stale traffic filter changed via /utils: %s (was %s)",
                            f"{seconds:g} s" if seconds else "off",
                            f"{prev:g} s" if prev else "off")
        self.stale_traffic_log.append(
            f"{time.strftime('%H:%M:%S', time.gmtime())}Z Changed via /utils: "
            f"{f'{seconds:g} s' if seconds else 'off'} (was {f'{prev:g} s' if prev else 'off'})")
        if not seconds:
            # Off: forget every client's state, traffic passes untouched from now on
            for client in self.clients.values():
                client.stale_traffic = None

    def stale_traffic_status(self):  # pylint: disable=too-many-locals
        """Return the stale traffic fix's state for /utils/stale_traffic.

        slots: the 7 TfcPos slots, nearest first, as vPilot sent them and
        what the fix did with each (from the filter while it's on, else
        from the cached TfcPos, all "not filtered").
        """
        own = None
        try:
            fields = str(self.cache.get_value('Qs121')).split(';')
            own = (float(fields[5]), float(fields[6]))
        except (routercache.RouterCacheException, ValueError, IndexError):
            pass

        def describe(info):
            """Return one table row for a slot (a StaleTrafficFilter.last_slots entry)."""
            lat, lon, out_lat, out_lon = info['lat'], info['lon'], info['out_lat'], info['out_lon']
            row = {'pos': stale_traffic.pos_text(lat, lon), 'alt_ft': round(info['alt_ft']),
                   'state': info['state'], 'frozen_s': round(info['frozen_s']),
                   'range_nm': None, 'bearing': None, 'out_pos': None, 'moved_nm': None}
            if out_lat is not None:
                row['out_pos'] = stale_traffic.pos_text(out_lat, out_lon)
                row['moved_nm'] = round(stale_traffic.distance_nm(lat, lon, out_lat, out_lon), 2)
            if own:
                row['range_nm'] = round(stale_traffic.distance_nm(own[0], own[1], lat, lon), 1)
                row['bearing'] = round(
                    math.degrees(stale_traffic.course_rad(own[0], own[1], lat, lon)) % 360)
            return row

        clients = []
        for client in self.clients.values():
            if not self.is_stale_traffic_client(client):
                continue
            dr, removed = client.stale_traffic.counts() if client.stale_traffic else (0, 0)
            last = client.stale_traffic.last_slots if client.stale_traffic else []
            slots = [describe(i) for i in last]
            clients.append({'name': client.display_name, 'dead_reckoned': dr,
                            'removed': removed, 'slots': slots})
        cached = []
        try:
            f = str(self.cache.get_value('Qs450')).strip().rstrip(';').split(';')
            for i in range(0, len(f) - 3, 4):
                lat, lon = float(f[i]), float(f[i + 1])
                if lat or lon:
                    alt_ft = float(f[i + 2]) / 10.0
                    cached.append(describe({'lat': lat, 'lon': lon, 'alt_ft': alt_ft,
                                            'state': 'not filtered', 'frozen_s': 0.0,
                                            'out_lat': lat, 'out_lon': lon}))
        except (routercache.RouterCacheException, ValueError):
            pass
        return {
            'cached_slots': cached,
            'seconds': self.stale_traffic_limit(),
            'config_seconds': self.config.filtering.stale_traffic_dead_reckon_seconds,
            'applies': not self.filter_traffic,
            'client_names': list(self.config.filtering.stale_traffic_client_names),
            'clients': clients,
            'log': list(self.stale_traffic_log),
        }

    def orchestration_peernames(self, exclude=None):
        """Return the peernames of the local clients named in [filtering] orchestration_names."""
        names = set(self.config.filtering.orchestration_names)
        return [c.peername for c in self.clients.values()
                if c.display_name in names and not c.is_frankenrouter and c.peername != exclude]

    def orchestration_egress_needed(self, zone):
        """Return True if a write for weather zone (None: TimeEarth) needs the Orchestration filter.

        A weather-zone write: while frankenweather announces a delay, or
        feeds that zone. TimeEarth: while it feeds any zone (they get its).
        """
        if zone is None:
            if not self.orchestration_feed_fresh(None):
                return False
        elif self.orchestration_delay_s() <= 0.0 and not self.orchestration_feed_fresh(zone):
            return False
        return bool(self.orchestration_peernames())

    def orchestration_enqueue(self, line):
        """Send line to the Orchestration clients after the current delay."""
        self._orchestration_queue.append((time.perf_counter() + self.orchestration_delay_s(), line))
        self._orchestration_queued.set()

    def orchestration_cbfeed(self, feed):
        """Take a FRANKENWEATHER:CBFEED: the delay and rate, and each drifting zone's CB."""
        now = time.perf_counter()
        self._orchestration_delay = (feed['delay_s'], feed['rate_hz'], now)
        self._orchestration_accel = feed['accel']
        for zone, entry in feed['zones'].items():
            first = self._orchestration_zones.get(zone, (None, None, None, now))[3]
            if not self.orchestration_feed_fresh(zone):
                first = now
            self._orchestration_feed_at[zone] = now
            self._orchestration_zones[zone] = (entry, feed['time_earth_ms'], now, first)

    def orchestration_feed_lines(self, now):  # pylint: disable=too-many-locals
        """Return the lines the Orchestration clients get now: TimeEarth, then each zone's WxMode.

        Each drifting zone's CB as it was the delay ago (where PSX's radar
        shows it), drawn at the PSX clock sent with it: a client that uses
        the last TimeEarth it got still draws it there. A zone starts the
        delay after its first CBFEED, like its other weather-zone writes.
        """
        delay = self.orchestration_delay_s()
        zones = [(zone, data) for zone, data in sorted(self._orchestration_zones.items())
                 if self.orchestration_feed_fresh(zone) and now - data[3] >= delay]
        if not zones:
            return []
        te_keyword = self.variables.get_keyword_for_name("TimeEarth")
        # The PSX clock now, run on from the newest CBFEED's (at PSX's time
        # acceleration); the delay (real seconds, like PSX's radar lag) is
        # that much more sim time
        accel = self._orchestration_accel
        _, base_ms, base_at, _ = max((data for _, data in zones), key=lambda d: d[2])
        time_earth_ms = int(base_ms + (now - base_at) * 1000.0 * accel)
        lines = [f"{te_keyword}={time_earth_ms}"] if te_keyword else []
        for zone, (entry, msg_ms, _, _) in zones:
            keyword = self.variables.get_keyword_for_name(f"WxMode{zone}")
            if keyword:
                elapsed_s = (time_earth_ms - msg_ms) / 1000.0 - delay * accel
                mode = orchestration.wxmode_for(entry, time_earth_ms, elapsed_s)
                lines.append(f"{keyword}={mode}")
        return lines

    async def orchestration_feed_task(self, name):
        """Send the Orchestration clients each drifting zone's WxMode, rate_hz times a second."""
        try:
            while True:
                _, rate_hz, _ = self._orchestration_delay
                await asyncio.sleep(1.0 / min(max(rate_hz, 1.0), 20.0))
                if not self._orchestration_zones:
                    continue
                for zone in [z for z in self._orchestration_zones
                             if not self.orchestration_feed_fresh(z)]:
                    del self._orchestration_zones[zone]   # frankenweather stopped feeding it
                peernames = self.orchestration_peernames()
                if not peernames:
                    continue
                for line in self.orchestration_feed_lines(time.perf_counter()):
                    await self.client_broadcast(line, include=peernames)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down", exc, name)
            self.logger.critical(traceback.format_exc())

    async def orchestration_delay_task(self, name):
        """Send the delayed weather-zone lines to the Orchestration clients, in order."""
        try:
            while True:
                if not self._orchestration_queue:
                    self._orchestration_queued.clear()
                    await self._orchestration_queued.wait()
                    continue
                due, line = self._orchestration_queue[0]
                wait = due - time.perf_counter()
                if wait > 0:
                    await asyncio.sleep(min(wait, 1.0))
                    continue
                self._orchestration_queue.popleft()
                peernames = self.orchestration_peernames()
                if peernames:
                    await self.client_broadcast(line, include=peernames)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down", exc, name)
            self.logger.critical(traceback.format_exc())

    async def housekeeping_task(self, name):  # pylint: disable=too-many-branches,too-many-locals,too-many-statements
        """Miscellaneous housekeeping Task."""
        try:  # pylint: disable=too-many-nested-blocks
            last_run = 0.0
            while True:
                await asyncio.sleep(0.5)
                await self._housekeeping_refresh_qs121()
                await self._housekeeping_check_write_buffers()
                await self._housekeeping_irs_align_fix()
                self._housekeeping_mcp_window()
                await self._housekeeping_cdu_menus()
                await self._housekeeping_crew_alertness()
                await self._housekeeping_no_upstream_warning()
                await self._housekeeping_seats()
                await self._housekeeping_auto_reset_clients()
                if time.perf_counter() - last_run > HOUSEKEEPING_INTERVAL:
                    last_run = time.perf_counter()
                    self.logger.debug("Performing housekeeping")
                    if (self.config.upstream is not None and
                            self.config.listen.wait_for_upstream_welcome and
                            not self.upstream_ever_welcomed):
                        _sep = "*" * 60
                        self.logger.warning(_sep)
                        self.logger.warning(
                            "NOT ACCEPTING CLIENT CONNECTIONS YET — waiting for "
                            "upstream welcome from %s:%s",
                            self.config.upstream.host, self.config.upstream.port)
                        self.logger.warning(_sep)

                    # Call housekeeping functions
                    self._housekeeping_check_router_type()
                    self._housekeeping_disable_filters_if_standalone()
                    await self._housekeeping_purge_stale_auth_pending()
                    await self._housekeeping_enable_psx_elevation_database()
                    await self._housekeeping_enforce_settings()
                    await self._housekeeping_enable_master_caution()
                    self._housekeeping_remove_stale_masters()
                    self._housekeeping_log_unnamed_clients()
                    await self._send_simevents_if_due()

                    # Do some minor housekeeping that does not need separate functions

                    # Trim variable stats buffer
                    if self.args.enable_variable_stats:
                        len_before = len(self.variable_stats_buffer)
                        self.variable_stats_buffer = (
                            self.variable_stats_buffer[-VARIABLE_STATS_BUFFER_SIZE:])
                        len_after = len(self.variable_stats_buffer)
                        if len_after < len_before:
                            self.logger.info(
                                "Housekeeping trimmed variable stats buffer from %d to %d",
                                len_before, len_after)

                    # Remove old routerinfo entries
                    remove = set()
                    for key, value in self.routerinfo.items():
                        age = time.time() - value['received']
                        if age > 2 * FRDP_ROUTERINFO_INTERVAL:
                            self.logger.info("Removing old routerinfo entry with age %d: %s/%s",
                                             age, value['simulator_name'], value['router_name'])
                            remove.add(key)
                    for key in remove:
                        del self.routerinfo[key]

                    # Remove closed client connections
                    clients_to_purge = []
                    for peername, this_client in self.clients.items():
                        if this_client.closed:
                            clients_to_purge.append(peername)
                    for peername in clients_to_purge:
                        self.logger.info("Housekeeping removed disconnected client %s", peername)
                        self.record_client_disconnected(self.clients[peername], "connection lost")
                        del self.clients[peername]

                    # Trim client stats buffers
                    now = time.time()
                    for peername, this_client in self.clients.items():
                        for bucket in list(this_client.received_stats):
                            bucket_age = now - bucket
                            if bucket_age > 60:
                                del this_client.received_stats[bucket]
                        for bucket in list(this_client.sent_stats):
                            bucket_age = now - bucket
                            if bucket_age > 60:
                                del this_client.sent_stats[bucket]

                    # Drop per-IP connection-rate-limit windows once they're
                    # empty (the window itself already self-prunes entries
                    # older than 60s on each check; this just reclaims the
                    # now-unused IP keys instead of keeping them forever).
                    for ip in list(self._recent_connection_times):
                        window = self._recent_connection_times[ip]
                        window[:] = [t for t in window if now - t < 60.0]
                        if not window:
                            del self._recent_connection_times[ip]

        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of housekeeping_task()

    async def handle_message(self, sender, msg):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
        """Handle a message.

        sender is a reference to a ConnectionClient or ConnectionUpstream object

        msg is a PSX network message from the queue (dict)
        """
        # Human-readable sender description
        sender_hr = "upstream" if sender.upstream else sender.peername

        # Extract the line without line separators (any combo of \n and \r)
        line = msg['payload'].rstrip(b'\r\n').decode()

        self.logger.debug("Message from %s: %s", sender_hr, line)
        sender.from_stream(line)

        # The router's own web UI needs FRANKENCONTROL's status cached
        # regardless of how the line below ends up being routed/forwarded
        # (unlike FRANKENWEATHER's equivalent, which is only cached from
        # inside the FRANKENWEATHER_FILTERED branch further down, this one
        # has no forwarding restriction to piggyback on, so it's checked
        # unconditionally here instead).
        if line.startswith("addon=FRANKENCONTROL:"):
            self.cache_frankencontrol_addon(line)

        # Add message to bucket for this second
        now = int(time.time())
        if len(self.message_counter) == 0:
            self.message_counter.appendleft({
                'second': now,
                'count': 0
            })
        elif self.message_counter[0]['second'] != now:
            self.message_counter.appendleft({
                'second': now,
                'count': 0
            })
        self.message_counter[0]['count'] += 1

        # Capture the cached value BEFORE rules.route() updates the cache, so we can
        # detect changes for sim event logging.
        _simevent_key = None
        _simevent_prev = None
        _mcp_key = None
        _mcp_prev = None
        _afds_prev_fma = None
        _pnf_mode_prev = None
        if '=' in line:
            _line_key = line.split('=', 1)[0]
            if not sender.upstream and not sender.is_frankenrouter:
                if _line_key in self._simevents_keywords:
                    _simevent_key = _line_key
                    try:
                        _simevent_prev = self.cache.get_value(_simevent_key)
                    except routercache.RouterCacheException:
                        pass  # first time seeing this key — prev stays None
            if _line_key in variables.SIMEVENTS_MCP_WINDOW_KEYS:
                _mcp_key = _line_key
                try:
                    _mcp_prev = self.cache.get_value(_mcp_key)
                except routercache.RouterCacheException:
                    pass
            if _line_key == 'Qs434':
                try:
                    _afds_prev_fma = variables.parse_afds_fma(
                        self.cache.get_value('Qs434'))
                except routercache.RouterCacheException:
                    pass
            if _line_key == 'Qi217':
                try:
                    _pnf_mode_prev = int(self.cache.get_value('Qi217'))
                except (routercache.RouterCacheException, ValueError):
                    pass

        if line.startswith('Qs450=') and not sender.upstream:
            line = self.stale_traffic_fix(sender, line)

        (action, code, message, extra_data) = self.rules.route(line, sender)

        if (self._no_upstream_warning_shown and not sender.upstream and
                line.startswith(('Qh114=', 'Qh115=')) and not self.is_upstream_connected()):
            await self._no_upstream_master_warning_push(line)

        if (line.startswith('Qh') and not sender.upstream and
                self.crew_alertness is not None and self.crew_alertness.enabled and
                action not in (RulesAction.DROP, RulesAction.DISCONNECT)):
            await self._crew_alertness_activity(sender, line)

        if (self.config.filtering.cdu_menu_tracking and not sender.upstream and
                line.startswith(cdumenus.CDU_KEYWORDS) and
                action not in (RulesAction.DROP, RulesAction.DISCONNECT)):
            instead = self._cdu_menu_update(sender, line)
            if instead:
                await self.send_to_upstream(instead)
                action = RulesAction.DROP

        if (self.config.psx.gps_spoofing_egress and '=' in line and
                line.split('=', 1)[0] in ('Qs121', 'Qs572', 'Qs573', 'Qi277')):
            self._update_gps_spoof_state()

        # Record a var_change event if a monitored key changed from a downstream client,
        # but not during a situ load (last_load1 more recent than last_load3).
        if (_simevent_key is not None and
                action not in (RulesAction.DROP, RulesAction.DISCONNECT) and
                self.last_load1 <= self.last_load3):
            _simevent_new = line.split('=', 1)[1]
            if str(_simevent_prev) != _simevent_new:
                self.record_sim_event(
                    'var_change',
                    key=_simevent_key,
                    value=_simevent_new,
                    prev=str(_simevent_prev) if _simevent_prev is not None else None,
                    source=sender.display_name,
                )

        # Track MCP window value changes (master/standalone only, not during situ load).
        # A pending entry is kept and logged by _housekeeping_mcp_window() after 5s of
        # stability, so rapid knob-turns are debounced and only the final value is logged.
        if (_mcp_key is not None and
                action not in (RulesAction.DROP, RulesAction.DISCONNECT) and
                self.last_load1 <= self.last_load3 and
                self.config.identity.type in ('master', 'standalone')):
            _mcp_new = line.split('=', 1)[1]
            if str(_mcp_prev) != _mcp_new:
                _existing = self._mcp_window_pending.get(_mcp_key)
                _orig_prev = (_existing['prev'] if _existing
                              else (str(_mcp_prev) if _mcp_prev is not None else None))
                self._mcp_window_pending[_mcp_key] = {
                    'value': _mcp_new, 'prev': _orig_prev, 'since': time.perf_counter()
                }

        # Record FMA mode changes from Qs434 (master/standalone only, not during situ load).
        if (_afds_prev_fma is not None and
                action not in (RulesAction.DROP, RulesAction.DISCONNECT) and
                self.last_load1 <= self.last_load3 and
                self.config.identity.type in ('master', 'standalone')):
            _new_fma = variables.parse_afds_fma(line.split('=', 1)[1])
            if _new_fma is not None and _new_fma != _afds_prev_fma:
                self.record_sim_event(
                    'fma_change',
                    thr=_new_fma[0], roll=_new_fma[1], pitch=_new_fma[2],
                    roll_armed=_new_fma[3], pitch_armed=_new_fma[4],
                    prev_thr=_afds_prev_fma[0], prev_roll=_afds_prev_fma[1],
                    prev_pitch=_afds_prev_fma[2], prev_roll_armed=_afds_prev_fma[3],
                    prev_pitch_armed=_afds_prev_fma[4],
                )

        # Record PNF mode changes from Qi217 (master/standalone only, not during situ load).
        if (_pnf_mode_prev is not None and
                action not in (RulesAction.DROP, RulesAction.DISCONNECT) and
                self.last_load1 <= self.last_load3 and
                self.config.identity.type in ('master', 'standalone')):
            try:
                _pnf_mode_new = int(line.split('=', 1)[1])
                if _pnf_mode_new != _pnf_mode_prev:
                    self.record_sim_event('pnf_mode_change',
                                          value=_pnf_mode_new, prev=_pnf_mode_prev)
            except (ValueError, IndexError):
                pass

        # Take actions based on RulesCode
        if code == RulesCode.POST_CONNECT_QUARANTINE:
            if extra_data and 'reply' in extra_data:
                await self.client_broadcast(extra_data['reply'], include=[sender.peername])
        elif code == RulesCode.FRDP_PING:
            # Send reply given by rules.route()
            if sender.upstream:
                await self.send_to_upstream(extra_data['reply'], sender.peername)
            else:
                await self.client_broadcast(extra_data['reply'], include=[sender.peername])
                # Inform the connecting frankenrouter of its access level (on change only)
                _access_map = {'full': 'crew', 'observer': 'observer'}
                _level = _access_map.get(sender.access_level, 'unknown')
                if _level != sender.frdp_last_sent_access_level:
                    await self.client_broadcast(
                        f"addon=FRANKENROUTER:{self.frdp_version}:ACCESS_LEVEL:{_level}",
                        include=[sender.peername])
                    sender.frdp_last_sent_access_level = _level
            self.logger.debug(
                "Got FRDP PING message from %s, sending PONG: %s",
                sender_hr, extra_data['reply'])
        elif code == RulesCode.FRDP_PONG:
            frdp_rtt = extra_data['frdp_rtt']
            self.logger.debug(
                "Got FRDP PONG message from %s: %s",
                sender_hr, line)
            # Store RTT unless we're in a situation that we know innduce high RTT
            dolog = True
            if sender.upstream and not self.is_upstream_connected():
                dolog = False
            if self.is_upstream_connected():
                time_since_connected = time.perf_counter() - self.upstream.connected_at
                if time_since_connected < 5.0:
                    dolog = False
            if time.perf_counter() - self.last_client_connected < 5.0:
                dolog = False
            if dolog:
                sender.frdp_ping_rtts.append(frdp_rtt)
                if frdp_rtt > self.config.performance.frdp_rtt_warning:
                    self.logger.warning("SLOW: FRDP RTT to %s is %.6f s", sender_hr, frdp_rtt)
        elif code == RulesCode.FRDP_MY_CONTROLS:
            self.logger.info(
                "Got FRDP MY_CONTROLS message from %s: %s",
                sender_hr, line)
            message = f"addon=FRANKENROUTER:{self.frdp_version}:FLIGHTCONTROLS"
            message += f":{self.config.identity.simulator}"
            await self.send_to_upstream(message, sender.peername)
        elif code == RulesCode.FRDP_ALL_CONTROL_LOCKS:
            self.logger.info(
                "Got FRDP ALL_CONTROL_LOCKS message from %s: %s",
                sender_hr, line)
            message = f"addon=FRANKENROUTER:{self.frdp_version}:FLIGHTCONTROLS:ALL_CONTROL_LOCKS"
            await self.send_to_upstream(message, sender.peername)
        elif code == RulesCode.FRDP_NO_CONTROL_LOCKS:
            self.logger.info(
                "Got FRDP NO_CONTROL_LOCKS message from %s: %s",
                sender_hr, line)
            message = f"addon=FRANKENROUTER:{self.frdp_version}:FLIGHTCONTROLS:NO_CONTROL_LOCKS"
            await self.send_to_upstream(message, sender.peername)
        elif code == RulesCode.FRDP_FLIGHTCONTROLS:
            self.logger.info(
                "Got FRDP FLIGHTCONTROLS message from %s: %s",
                sender_hr, line)
            await self.send_to_upstream(extra_data['message'])
            await self.client_broadcast(extra_data['message'])
        elif code == RulesCode.FRDP_ELEVATION_SOURCE:
            self.logger.info(
                "Got FRDP ELEVATION_SOURCE message from %s: %s",
                sender_hr, line)
        elif code == RulesCode.FRDP_SEAT:
            self.logger.info(
                "Got FRDP SEAT message from %s: %s",
                sender_hr, line)
        elif code == RulesCode.FRDP_TRAFFIC_SOURCE:
            self.logger.info(
                "Got FRDP TRAFFIC_SOURCE message from %s: %s",
                sender_hr, line)
        elif code == RulesCode.FRDP_CREW_ALERTNESS:
            if extra_data and 'command' in extra_data:
                await self.request_crew_alertness(
                    extra_data['command'],
                    f"asked by {sender.display_name} in {sender.simulator_name}")
            else:
                self.logger.info("Got FRDP CREW_ALERTNESS from %s: %s", sender_hr, line)
        elif code == RulesCode.FRDP_MASTER_BANG:
            self.logger.info(
                "Got FRDP MASTER_BANG message from %s: %s",
                sender_hr, line)
            if action == RulesAction.DROP:
                # We're the SHAREDINFO authority (the one actually connected
                # to the real PSX Main Server) -- act on it here. Otherwise
                # rules.py already set action=UPSTREAM_ONLY, which forwards
                # this same message on toward the real authority generically;
                # nothing extra to do on this router in that case.
                self.logger.info("Global BANG requested -- sending bang upstream")
                await self.send_to_upstream("bang")
        elif code == RulesCode.FRDP_IDENT:
            self.logger.debug(
                "Got FRDP IDENT message from %s: %s",
                sender_hr, line)
            if (sender.is_frankenrouter and
                    sender.client_id not in self._sim_events_clients_recorded):
                self._sim_events_clients_recorded.add(sender.client_id)
                conn_ts = time.time() - (time.perf_counter() - sender.connected_at)
                self.record_sim_event('client_connected', ts=conn_ts,
                                      client_name=sender.display_name,
                                      is_frankenrouter=True,
                                      client_sim=sender.simulator_name)
            # If IDENT received from client, send FRDP JOIN to network and include our own UUID
            if not sender.upstream:
                message = f"addon=FRANKENROUTER:{self.frdp_version}:JOIN"
                message += f":{sender.simulator_name}:{sender.router_name}:{sender.uuid}"
                message += f":{self.uuid}"
                await self.send_to_upstream(message, sender.peername)
                await self.client_broadcast(message, exclude=[sender.peername])
                # Since we won't get our own JOIN, we need to trigger this here
                self.connection_state_changed()
        elif code == RulesCode.FRDP_JOIN:
            # A new router has joined the network
            self.connection_state_changed()
        elif code == RulesCode.FRDP_SUBSCRIBE:
            self.logger.info(
                "Got FRDP SUBSCRIBE message from %s: %s",
                sender_hr, line)
            # Re-trigger broadcasts now that this client wants them; the
            # initial connection_state_changed() at connect time fires
            # before this, so exclude_non_frankenrouter broadcasts would
            # have skipped it (see handle_name()'s newly_identified for
            # the same idiom).
            self.connection_state_changed()
            # Tell this client (only) which router and sim it is directly on:
            # ROUTERINFO from every sim reaches every subscriber, so it can't
            # reliably find "its own" there (all frankenusbs share client id USB)
            if not sender.upstream and not sender.is_frankenrouter:
                youareon = json.dumps({
                    "simulator_name": self.config.identity.simulator,
                    "router_name": self.config.identity.router,
                    "type": self.config.identity.type,
                    "uuid": self.uuid,
                })
                await self.client_broadcast(
                    f"addon=FRANKENROUTER:{self.frdp_version}:YOUAREON:{youareon}",
                    include=[sender.peername])
        elif code == RulesCode.LOAD1:
            self.logger.info(
                "Got load1 message from %s "
                "(load_marker_pause_enabled=%s, load_marker_pause_delay=%.3f)",
                sender_hr, self.load_marker_pause_enabled, self.load_marker_pause_delay)
            self._mcp_window_pending.clear()
            if not sender.upstream and not sender.is_frankenrouter:
                self.record_sim_event('load1', source=sender.display_name)
        elif code == RulesCode.LOAD2:
            self.logger.info(
                "Got load2 message from %s "
                "(load_marker_pause_enabled=%s, load_marker_pause_delay=%.3f)",
                sender_hr, self.load_marker_pause_enabled, self.load_marker_pause_delay)
            if not sender.upstream and not sender.is_frankenrouter:
                self.record_sim_event('load2', source=sender.display_name)
        elif code == RulesCode.LOAD3:
            self.logger.info(
                "Got load3 message from %s "
                "(load_marker_pause_enabled=%s, load_marker_pause_delay=%.3f)",
                sender_hr, self.load_marker_pause_enabled, self.load_marker_pause_delay)
            if sender.upstream and not self.upstream_ever_welcomed:
                self.upstream_ever_welcomed = True
                self.logger.info("Upstream welcome complete; client listener may start")
            if not sender.upstream and not sender.is_frankenrouter:
                self.record_sim_event('load3', source=sender.display_name)
        elif code == RulesCode.START:
            self.logger.info("Got start message from %s", sender_hr)
            if not sender.upstream and not sender.is_frankenrouter:
                self.record_sim_event('start', source=sender.display_name)
        elif code == RulesCode.PBSKAQ:
            self.logger.info("Got pleaseBeSoKindAndQuit message from %s", sender_hr)
        elif code == RulesCode.EXIT:
            self.logger.info("Got exit message from %s, closing connection", sender_hr)
            if sender.upstream:
                await self.close_upstream_connection()
            else:
                await self.close_client_connection(sender, reason="client exit")
        elif code == RulesCode.KEYVALUE_NORMAL:
            self.logger.debug("Got normal key-value from %s: %s", sender_hr, line)
        elif code == RulesCode.KEYVALUE_FILTERED_INGRESS:
            self.logger.info(
                "Keyword update from %s dropped due to ingress filter (%s): %s",
                sender_hr, message, line)
            if not sender.upstream and not sender.is_frankenrouter and '=' in line:
                _fi_key, _fi_val = line.split('=', 1)
                # Flight control inputs are never event-logged, filtered or
                # not - see FLIGHT_CONTROL_INPUT_KEYWORDS.
                if _fi_key not in FLIGHT_CONTROL_INPUT_KEYWORDS:
                    self.record_sim_event(
                        'ingress_filtered',
                        key=_fi_key, value=_fi_val,
                        reason=message,
                        source=sender.display_name,
                    )
            # Flight-control-input filtering drops this ingress-side only:
            # the sender's own local PSX instance has already applied the
            # change (moved the throttle, armed the speedbrake, etc.) since
            # that happens locally regardless of what reaches the network.
            # Send its own last-known-authoritative value straight back so
            # that sim's controls snap back in sync, instead of silently
            # drifting from what everyone else actually sees.
            resync_key = (extra_data or {}).get('resync_key')
            if resync_key:
                try:
                    resync_value = self.cache.get_value(resync_key)
                except routercache.RouterCacheException:
                    resync_value = None
                if resync_value is not None:
                    await sender.to_stream(f"{resync_key}={resync_value}")
        elif code == RulesCode.KEYVALUE_FILTERED_INGRESS_SILENT:
            self.logger.debug(
                "Keyword update from %s dropped silently due to ingress filter (%s): %s",
                sender_hr, message, line)
        elif code == RulesCode.KEYVALUE_FILTER_EGRESS:
            self.logger.debug(
                "Keyword update from %s needs egress filtering (%s): %s",
                sender_hr, extra_data, line)
        elif code == RulesCode.NOLONG:
            self.logger.info("Got nolong from %s, toggled nolong flag", sender_hr)
        elif code == RulesCode.MESSAGE_INVALID:
            self.logger.warning("Got invalid message (%s): %s", message, line)
        elif code == RulesCode.FRDP_CLIENTINFO:
            self.logger.debug("Got FRDP CLIENTINFO: %s", line)
        elif code == RulesCode.FRDP_ROUTERINFO:
            self.logger.debug("Got FRDP ROUTERINFO: %s", line)
        elif code == RulesCode.FRDP_FLIGHTINFO:
            self.logger.debug("Ignored obsolete FRDP FLIGHTINFO")
        elif code == RulesCode.FRDP_AUTH_CHALLENGE:
            nonce = (extra_data or {}).get('nonce')
            sender.auth_nonce = nonce
            self.logger.info("Received AUTH_CHALLENGE from upstream, stored nonce")
        elif code == RulesCode.FRDP_AUTH_FAIL:
            reason = message or "invalid password"
            _sep = "!" * 60
            self.logger.warning(_sep)
            self.logger.warning(
                "LOGIN FAILED FROM %s (%s) DUE TO %s",
                sender.ip, sender.display_name, reason)
            self.logger.warning(_sep)
            await sender.to_stream(
                f"addon=FRANKENROUTER:{self.frdp_version}:AUTH_FAILED:{reason}",
                drain=True)
            await self.close_client_connection(sender, clean=False)
        elif code == RulesCode.FRDP_AUTH_OK:
            self.logger.info("Client %s successfully authenticated: %s", sender_hr, line)
            await self.client_add_to_network(sender)
        elif code == RulesCode.FRDP_AUTH_ALREADY_HAS_ACCESS:
            self.logger.warning(
                "Client %s successfully authenticated but already has access: %s",
                sender_hr, line)
        elif code == RulesCode.FRDP_ACCESS_LEVEL:
            self.logger.debug(
                "Upstream access level: '%s'", sender.access_level)
        elif code == RulesCode.FRDP_NO_QUARANTINE:
            self.logger.warning(
                "Client %s is exempt from the post-connect quarantine (FRDP NO_QUARANTINE)",
                sender_hr)
        elif code == RulesCode.NAME_FROM_FRANKENROUTER:
            self.logger.info("Client %s is a frankenrouter: %s", sender_hr, line)
            if (sender.client_id not in self._sim_events_clients_recorded and
                    sender.simulator_name != 'unknown sim'):
                self._sim_events_clients_recorded.add(sender.client_id)
                conn_ts = time.time() - (time.perf_counter() - sender.connected_at)
                self.record_sim_event('client_connected', ts=conn_ts,
                                      client_name=sender.display_name,
                                      is_frankenrouter=True,
                                      client_sim=sender.simulator_name)
            # else: defer until FRDP_IDENT arrives with the actual simulator name
        elif code == RulesCode.NAME_LEARNED:
            self.logger.info("Client name learned: %s: %s", sender_hr, line)
            if sender.client_id not in self._sim_events_clients_recorded:
                self._sim_events_clients_recorded.add(sender.client_id)
                conn_ts = time.time() - (time.perf_counter() - sender.connected_at)
                self.record_sim_event('client_connected', ts=conn_ts,
                                      client_name=sender.display_name)
        elif code == RulesCode.NAME_REJECTED:
            self.logger.warning("Ignoring name change from frankenrouter %s: %s", sender_hr, line)
        elif code == RulesCode.NONPSX:
            self.logger.warning("Non-PSX keyword forwarded from %s: %s", sender_hr, line)
        elif code == RulesCode.NOWRITE:
            self.logger.debug("Dropping message from non-write client %s: %s", sender_hr, line)
        elif code == RulesCode.DEMAND:
            self.logger.debug("Got demand= message from %s: %s", sender_hr, line)
        elif code == RulesCode.ADDON_FORWARDED:
            self.logger.log(logging.INFO if self.config.log.unknown_addons else logging.DEBUG,
                            "Non-frankenrouter addon message from %s forwarded: %s",
                            sender_hr, line)
        elif code == RulesCode.ADDON_FORWARDED_KNOWN:
            self.logger.debug("Known addon message from %s forwarded: %s",
                              sender_hr, line)
        elif code == RulesCode.FRANKENCARGO_FILTERED:
            self.logger.debug("FRANKENCARGO addon message from %s filtered: %s",
                              sender_hr, line[:200])
        elif code == RulesCode.FRANKENWEATHER_FILTERED:
            self.logger.debug("FRANKENWEATHER addon message from %s filtered: %s",
                              sender_hr, line)
            # The router's own web UI needs this cached regardless of who
            # the message actually gets forwarded to (see rules.py's
            # handle_addon() FRANKENWEATHER case).
            self.cache_frankenweather_addon(line)
        elif code == RulesCode.PTT:
            if extra_data and 'synthetic_ground_handling_line' in extra_data:
                synthetic_line = extra_data['synthetic_ground_handling_line']
                exclude_sim = extra_data['exclude_simulator']
                self.logger.info(
                    "PTT from %s filtered; synthesizing for PSX.NET.Orchestration: %s",
                    sender_hr, synthetic_line)
                # Same distribution as a real addon=GROUND.HANDLING message
                # (see the 'ground_handling_forward' FILTER handling below)
                # -- every frankenrouter plus locally-connected clients on
                # the allowlist -- except any frankenrouter still in the
                # sim the PTT came from, since that sim already got the
                # real native PTT and doesn't need the substitute.
                allowed_names = set(self.config.filtering.ground_handling_forward_names)
                matching_peernames = [
                    c.peername for c in self.clients.values()
                    if c.display_name in allowed_names]
                tasks = [self.client_broadcast(
                    synthetic_line,
                    exclude=[
                        c.peername for c in self.clients.values()
                        if c.is_frankenrouter and c.simulator_name == exclude_sim],
                    exclude_non_frankenrouter=True)]
                if matching_peernames:
                    tasks.append(self.client_broadcast(synthetic_line, include=matching_peernames))
                if (self.is_upstream_connected() and self.upstream.is_frankenrouter and
                        self.upstream.simulator_name != exclude_sim):
                    tasks.append(self.send_to_upstream(synthetic_line))
                await asyncio.gather(*tasks)
        elif code == RulesCode.AGAIN:
            self.logger.info("Keyword again from %s forwarded: %s", sender_hr, line)
        elif code == RulesCode.BANG:
            self.logger.info("Sending synthetic bang reply to %s", sender_hr)
            await self.client_add_to_network(sender, bang_reply=True)
            if not sender.upstream and not sender.is_frankenrouter:
                self.record_sim_event('bang', source=sender.display_name)
        elif code == RulesCode.PARKING_BRAKE_FORCE_RELEASE:
            self.logger.info("Forcing parking brake release due to %s (%s)",
                             sender_hr, message)
            for line in ['Qs357=1000;1000', 'Qh397=0']:
                await asyncio.gather(
                    self.send_to_upstream(line),
                    self.client_broadcast(line),
                )
                await asyncio.sleep(0.2)
            self.cache.update('Qh397', 0)

        elif code == RulesCode.JETTISON_MLW_CHANGED:
            self.logger.info(
                "Qi25 (jettison MLW config) changed from %s: %s - "
                "sending bang to upstream to get PSX's authoritative "
                "Qh274 (jettison selector) value", sender_hr, line)
            self.jettison_resync_sent_at = time.perf_counter()
            await self.send_to_upstream("bang")

        elif code == RulesCode.OBSERVER_MODE:
            self.logger.debug(
                "Observer mode: dropped key-value from %s: %s", sender_hr, line)
        elif code == RulesCode.FRDP_SIMEVENTS:
            self.logger.debug("Got FRDP SIMEVENTS from %s", sender_hr)
        elif code == RulesCode.FRDP_DISCONNECT_SIM:
            disconnect_data = (extra_data or {}).get('disconnect_sim')
            if disconnect_data:
                await self.handle_forced_disconnect(
                    disconnect_data['from_sim'], disconnect_data['reason'])

        # Take action
        if action == RulesAction.DROP:
            # No action needed
            pass
        elif action == RulesAction.DISCONNECT:
            if sender.upstream:
                self.logger.critical(
                    "Upstream router version mismatch, disconnecting %s", sender_hr)
                await self.close_upstream_connection()
            else:
                self.logger.critical(
                    "Client router version mismatch, disconnecting %s", sender_hr)
                await self.close_client_connection(sender)
        elif action == RulesAction.UPSTREAM_ONLY:
            self.logger.debug("sending to upstream only: %s", line)
            await self.send_to_upstream(line, sender.peername)
        elif action == RulesAction.NORMAL:
            self.logger.debug("sending normally: %s", line)
            is_load_marker = code in (RulesCode.LOAD1, RulesCode.LOAD2, RulesCode.LOAD3)
            if is_load_marker:
                await self._pause_for_load_marker()
            if sender.upstream:
                if line.startswith('Qs121='):
                    await self._broadcast_qs121_with_spoofing(line.split('=', 1)[1])
                else:
                    await self.client_broadcast(line)
            else:
                await asyncio.gather(
                    self.send_to_upstream(line, sender.peername),
                    self.client_broadcast(line, exclude=[sender.peername]),
                )
            if is_load_marker:
                await self._pause_for_load_marker()

        elif action == RulesAction.FILTER:
            # There are several different types of filtering:
            # - nolong: do not send NOLONG variables to clients is nolong=True
            # - start: do not send unless the client has requested START variables
            # - endpoint_name_regexp: do not send if endpoint name matches
            # - frankenweather_forward: only send to frankenrouters and clients
            #   whose client_provided_id matches (see below)
            # - ground_handling_forward: only send to frankenrouters and clients
            #   whose display_name is in the given list (see below)
            # Only one filter type will be given by the ruleset.
            if 'nolong' in extra_data:
                self.logger.debug("sending with islong: %s", line)
                if sender.upstream:
                    await self.client_broadcast(line, islong=True)
                else:
                    await asyncio.gather(
                        self.send_to_upstream(line, sender.peername),
                        self.client_broadcast(line, exclude=[sender.peername], islong=True),
                    )
            elif 'start' in extra_data:
                self.logger.debug("sending with isonlystart: %s", line)
                if sender.upstream:
                    await self.client_broadcast(
                        line, isonlystart=True, key=extra_data['key'])
                else:
                    await asyncio.gather(
                        self.send_to_upstream(line, sender.peername),
                        self.client_broadcast(line, exclude=[sender.peername],
                                              isonlystart=True, key=extra_data['key']),
                    )
            elif 'endpoint_name_regexp' in extra_data:
                self.logger.debug("sending with name regexp filter: %s", line)
                regex = extra_data['endpoint_name_regexp']
                if sender.upstream:
                    await self.client_broadcast(line, exclude_name_regexp=regex)
                else:
                    await asyncio.gather(
                        self.send_to_upstream(line, sender.peername),
                        self.client_broadcast(line, exclude=[sender.peername],
                                              exclude_name_regexp=regex),
                    )
            elif 'exclude_non_frankenrouter' in extra_data:
                self.logger.debug("sending with exclude_non_frankenrouter: %s", line)
                if sender.upstream:
                    await self.client_broadcast(line, exclude_non_frankenrouter=True)
                else:
                    await asyncio.gather(
                        self.send_to_upstream(line, sender.peername),
                        self.client_broadcast(line, exclude=[sender.peername],
                                              exclude_non_frankenrouter=True),
                    )
            elif 'exclude_other_sim_frankenrouters' in extra_data:
                self.logger.debug("sending with exclude_other_sim_frankenrouters: %s", line)
                own_sim = self.config.identity.simulator
                upstream_is_other_sim = (
                    self.is_upstream_connected() and
                    self.upstream.is_frankenrouter and
                    self.upstream.simulator_name != own_sim)
                if sender.upstream:
                    await self.client_broadcast(
                        line, exclude_other_sim_frankenrouters=True)
                else:
                    tasks = [self.client_broadcast(
                        line, exclude=[sender.peername],
                        exclude_other_sim_frankenrouters=True)]
                    if not upstream_is_other_sim:
                        tasks.append(self.send_to_upstream(line, sender.peername))
                    await asyncio.gather(*tasks)
            elif 'frankenweather_forward' in extra_data:
                self.logger.debug("sending with frankenweather_forward: %s", line)
                ids = {extra_data['frankenweather_forward'], *extra_data.get('forward_ids', ())}
                matching_peernames = [
                    c.peername for c in self.clients.values()
                    if c.client_provided_id in ids and c.peername != sender.peername and
                    not self._gets_frankenrouter_broadcasts(c)]
                if sender.upstream:
                    tasks = [self.client_broadcast(line, exclude_non_frankenrouter=True)]
                    if matching_peernames:
                        tasks.append(self.client_broadcast(line, include=matching_peernames))
                    await asyncio.gather(*tasks)
                else:
                    tasks = [self.client_broadcast(
                        line, exclude=[sender.peername], exclude_non_frankenrouter=True)]
                    if matching_peernames:
                        tasks.append(self.client_broadcast(line, include=matching_peernames))
                    if self.is_upstream_connected() and self.upstream.is_frankenrouter:
                        tasks.append(self.send_to_upstream(line, sender.peername))
                    await asyncio.gather(*tasks)
            elif 'orchestration_cbfeed' in extra_data:
                # frankenweather's drifting CBs: to the other frankenrouters as
                # they are; our own Orchestration clients get WxModes from them
                # (orchestration_feed_task())
                self.orchestration_cbfeed(extra_data['orchestration_cbfeed'])
                ids = set(extra_data.get('forward_ids', ()))   # ... and these clients
                extra = [c.peername for c in self.clients.values()
                         if ids and c.client_provided_id in ids and
                         c.peername != sender.peername and
                         not self._gets_frankenrouter_broadcasts(c)]
                if sender.upstream:
                    tasks = [self.client_broadcast(line, exclude_non_frankenrouter=True)]
                else:
                    tasks = [self.client_broadcast(
                        line, exclude=[sender.peername], exclude_non_frankenrouter=True)]
                    if self.is_upstream_connected() and self.upstream.is_frankenrouter:
                        tasks.append(self.send_to_upstream(line, sender.peername))
                if extra:
                    tasks.append(self.client_broadcast(line, include=extra))
                await asyncio.gather(*tasks)
            elif 'orchestration_egress' in extra_data:
                # A weather-zone write: everyone now, Orchestration clients late
                # (a drifting zone's WxMode not at all: they get the feed)
                zone_info = extra_data['orchestration_egress']
                late = self.orchestration_peernames(exclude=sender.peername)
                if sender.upstream:
                    await self.client_broadcast(line, exclude=late + [sender.peername])
                else:
                    await asyncio.gather(
                        self.send_to_upstream(line, sender.peername),
                        self.client_broadcast(line, exclude=late + [sender.peername]),
                    )
                fed = zone_info['zone'] is None or (   # TimeEarth: from the feed
                    zone_info['wxmode'] and self.orchestration_feed_fresh(zone_info['zone']))
                if late and not fed:
                    self.orchestration_enqueue(line)
            elif 'own_sim_only' in extra_data:
                own = self.config.identity.simulator
                peers = [c.peername for c in self.clients.values()
                         if c.peername != sender.peername and
                         (not c.is_frankenrouter or c.simulator_name == own)]
                tasks = [self.client_broadcast(line, include=peers)] if peers else []
                if not sender.upstream and self.is_upstream_connected() and (
                        not self.upstream.is_frankenrouter or
                        self.upstream.simulator_name == own):
                    tasks.append(self.send_to_upstream(line, sender.peername))
                await asyncio.gather(*tasks)
            elif 'frankenrouters_only' in extra_data:
                self.logger.debug("sending with frankenrouters_only: %s", line[:80])
                ids = set(extra_data.get('forward_ids', ()))   # ... and these clients
                extra = [c.peername for c in self.clients.values()
                         if ids and c.client_provided_id in ids and
                         c.peername != sender.peername and
                         not self._gets_frankenrouter_broadcasts(c)]
                if sender.upstream:
                    tasks = [self.client_broadcast(line, exclude_non_frankenrouter=True)]
                else:
                    tasks = [self.client_broadcast(
                        line, exclude=[sender.peername], exclude_non_frankenrouter=True)]
                    if self.is_upstream_connected() and self.upstream.is_frankenrouter:
                        tasks.append(self.send_to_upstream(line, sender.peername))
                if extra:
                    tasks.append(self.client_broadcast(line, include=extra))
                await asyncio.gather(*tasks)
            elif 'ground_handling_forward' in extra_data:
                self.logger.debug("sending with ground_handling_forward: %s", line)
                allowed_names = set(extra_data['ground_handling_forward'])
                ids = set(extra_data.get('forward_ids', ()))
                matching_peernames = [
                    c.peername for c in self.clients.values()
                    if (c.display_name in allowed_names or c.client_provided_id in ids) and
                    c.peername != sender.peername and not self._gets_frankenrouter_broadcasts(c)]
                if sender.upstream:
                    tasks = [self.client_broadcast(line, exclude_non_frankenrouter=True)]
                    if matching_peernames:
                        tasks.append(self.client_broadcast(line, include=matching_peernames))
                    await asyncio.gather(*tasks)
                else:
                    tasks = [self.client_broadcast(
                        line, exclude=[sender.peername], exclude_non_frankenrouter=True)]
                    if matching_peernames:
                        tasks.append(self.client_broadcast(line, include=matching_peernames))
                    if self.is_upstream_connected() and self.upstream.is_frankenrouter:
                        tasks.append(self.send_to_upstream(line, sender.peername))
                    await asyncio.gather(*tasks)
            else:
                self.logger.critical(
                    "RulesAction.FILTER but no known filter type in extra_data: %s: %s",
                    extra_data, line)
                # A safe fallback is to send to all
                await self.send_to_upstream(line, sender.peername)
                await self.client_broadcast(line, exclude=[sender.peername])

    async def forwarder_task(self, messagequeue, name):  # pylint: disable=too-many-branches,too-many-statements
        """Read messages from the queue and forward them."""
        try:
            while True:
                try:
                    message = await messagequeue.get()
                except asyncio.QueueShutDown:
                    raise SystemExit("Message queue has been shut down, this shuld not happen")  # pylint: disable=raise-missing-from

                # Drain any further messages already queued (burst batching).
                # This lets us send one write() per connection per batch rather
                # than one per message, which is the main source of latency when
                # a CDU addon sends a full screen refresh.
                batch = [message]
                try:
                    while True:
                        batch.append(messagequeue.get_nowait())
                except (asyncio.QueueEmpty, asyncio.QueueShutDown):
                    pass

                # Enable write buffering on all connections active at batch
                # start.  Snapshot the list so connections that appear or
                # disappear mid-batch are handled correctly.
                connections_to_flush = list(self.clients.values())
                if self.is_upstream_connected():
                    connections_to_flush.append(self.upstream)
                for conn in connections_to_flush:
                    conn.buffering = True

                batch_dequeue_time = time.perf_counter()
                max_queuetime = 0.0
                slowest_sender = batch[0]['sender']

                for message in batch:
                    queuetime = batch_dequeue_time - message['received_time']
                    if queuetime > max_queuetime:
                        max_queuetime = queuetime
                        slowest_sender = message['sender']
                    if message['sender'] is None:
                        if self.is_upstream_connected():
                            await self.handle_message(self.upstream, message)
                        else:
                            self.logger.warning(
                                "Dropping message from upstream - no longer connected: %s",
                                message)
                    else:
                        if message['sender'] in self.clients:
                            await self.handle_message(self.clients[message['sender']], message)
                        else:
                            self.logger.warning(
                                "Dropping message from %s - no longer connected: %s",
                                message['sender'], message)

                # Flush all write buffers: one write() per connection for the
                # entire batch.  Connections closed during processing have
                # already flushed themselves via close(); this is a no-op for
                # them.
                for conn in connections_to_flush:
                    conn.flush_write_buffer()

                # One warning per batch rather than per message
                batch_totaltime = time.perf_counter() - batch[0]['received_time']
                print_delay_warning = False
                if (
                        batch_totaltime > self.config.performance.total_delay_warning or
                        max_queuetime > self.config.performance.queue_time_warning
                ):
                    print_delay_warning = True
                # Do not warn about delay if we just connected to upstream.
                if self.is_upstream_connected():
                    if time.perf_counter() - self.upstream.connected_at < 5.0:
                        print_delay_warning = False
                # Do not warn about delay if a load1 was just sent
                if time.perf_counter() - self.last_load1 < 5.0:
                    print_delay_warning = False
                # Do not warn about delay if a client just connected
                if time.perf_counter() - self.last_client_connected < 5.0:
                    print_delay_warning = False
                # Do not warn about delay if we just sent a bang reply
                if time.perf_counter() - self.last_bang < 5.0:
                    print_delay_warning = False
                if print_delay_warning:
                    self.logger.warning(
                        "WARNING: forwarding batch of %d from %s took %.1f ms total"
                        " (%.1f ms max queue time, qsize=%d)",
                        len(batch),
                        "upstream" if slowest_sender is None else slowest_sender,
                        batch_totaltime * 1000,
                        max_queuetime * 1000,
                        messagequeue.qsize())
        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of forwarder_task()

    async def api_task(self, name):
        """REST API Task."""
        await RouterWebAPI(self).run(name)

    async def monitor_task(self, name):  # pylint: disable=too-many-branches,too-many-statements,too-many-locals
        """Monitor the other coroutines and restart as needed."""
        try:  # pylint: disable=too-many-nested-blocks
            while True:
                # Measure the time it takes to sleep 1.0s. If it takes
                # a lot longer, the router is overloaded. time.process_time()
                # only ticks while this process is actually scheduled to
                # run, so it lets us split the overrun into "this PC
                # wasn't giving us any CPU at all" (process_time barely
                # moved while wall-clock time kept going -- another
                # process, or thermal throttling, starving the whole
                # machine) versus "we were running the whole time" (a
                # busy second of real traffic, or something blocking
                # inside our own event loop). process_time() covers the
                # whole 1s+overrun interval, not just the overrun itself,
                # so a busy-but-not-starved second (lots of real work,
                # zero starvation) can still show substantial CPU time
                # here -- starvation is a lower bound, not an exact
                # figure. Samples are kept (not just threshold-exceeding
                # ones) so the status display can show a running
                # median/max, not just whatever last tripped the warning.
                startsleep = time.perf_counter()
                startcpu = time.process_time()
                await asyncio.sleep(1.0)
                delay = time.perf_counter() - startsleep - 1.0
                cpu_used = time.process_time() - startcpu
                starvation = max(0.0, delay - cpu_used)
                self.monitor_delay_samples.append(delay)
                self.monitor_delay_samples = self.monitor_delay_samples[-MONITOR_KEEP_SAMPLES:]
                self.monitor_starvation_samples.append(starvation)
                self.monitor_starvation_samples = (
                    self.monitor_starvation_samples[-MONITOR_KEEP_SAMPLES:])
                if delay > self.config.performance.monitor_delay_warning:
                    self.logger.info(
                        "Monitor delay is %.1f ms (%.1f ms likely CPU starvation,"
                        " %.1f ms this process was itself running)",
                        delay * 1000, starvation * 1000, cpu_used * 1000)

                self.logger.debug("%s checking for running and ended tasks", name)
                running = []
                tasks_ended = set()
                for task in self.tasks:
                    done = task.done()
                    if done:
                        tasks_ended.add(task)
                        # A Task is done when the wrapped coroutine
                        # either returned a value, raised an
                        # exception, or the Task was cancel
                        self.logger.info("Task %s is done", task.get_name())
                        try:
                            task.result()
                        except asyncio.InvalidStateError:
                            self.logger.info("--> in invalid state, result not available")
                        except asyncio.CancelledError:
                            self.logger.info("--> has been cancelled")
                        except Exception:  # pylint: disable=broad-exception-caught
                            msg = f"Unhandled exception: {traceback.format_exc()}"
                            if self.config.identity.stop_minded:
                                raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from, line-too-long
                            self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)  # pylint: disable=line-too-long
                        else:
                            exc = task.exception()
                            if exc is not None:
                                self.logger.info("--> ended with exception: %s", exc)
                    else:
                        # self.logger.debug("Task %s running", task.get_name())
                        running.append(task.get_name())
                self.logger.debug(
                    "Found %d tasks in any state, %d running: %s",
                    len(self.tasks), len(running), running)

                # Remove ended tasks from self.tasks
                for task in tasks_ended:
                    self.logger.debug("Removing %s from task list", task)
                    self.tasks.discard(task)
                self.logger.debug("Tasks after cleanup: %d", len(self.tasks))

                # Ensure the expected tasks are running
                if not asyncio.current_task().cancelled():
                    for taskname, properties in self.subsystems.items():
                        if 'start' in properties:
                            if properties['start'] is False:
                                continue
                        if taskname not in running:
                            self.logger.info("%s not running, starting it", taskname)
                            thistask = self.taskgroup.create_task(
                                properties['func'](
                                    name=taskname,
                                    **properties['kwargs']
                                ), name=taskname)
                            self.tasks.add(thistask)
                            self.logger.debug("Started %s, now has %d tasks",
                                              taskname, len(self.tasks))

                # Restart upstream connection if requested
                if self.upstream_reconnect_requested:
                    self.logger.info("Reconnecting to upstream...")
                    await self.close_upstream_connection()
                    self.upstream_reconnect_requested = False

        # Standard Task cleanup
        except asyncio.exceptions.CancelledError:
            self.logger.info("Task %s was cancelled, cleanup and exit", name)
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.logger.critical("Unhandled exception %s in %s, shutting down",
                                 exc, name)
            self.logger.critical(traceback.format_exc())
        # End of monitor_task()

    async def main(self):  # pylint: disable=too-many-branches,too-many-statements
        """Start the proxy."""
        self.handle_args()

        # Basic Mode: the router was started with no options at all (the
        # first-time shared cockpit flyer double-clicking the EXE) and there
        # is no config file with the default name. Everything else is done
        # on the /basicmode/ web page. Any command line option means the
        # user knows what they are doing, so a missing config file is then
        # an error rather than a reason to fall back to Basic Mode.
        if not os.path.exists(self.args.config_file):
            if len(sys.argv) > 1:
                raise SystemExit(
                    f"Configuration file {self.args.config_file} not found. "
                    "(Start the router without any options to use Basic Mode.)")
            self.basic_mode = True
            self.config = config.RouterConfig()
            self.config.listen.port = BASIC_MODE_LISTEN_PORT
            # The REST API serves the Basic Mode page, and also allows for
            # elevation filter control
            self.config.listen.rest_api_port = BASIC_MODE_REST_API_PORT
            # No upstream until the user enters one on the web page
            self.config.upstream.host = ""
            self.config.upstream.port = BASIC_MODE_DEFAULT_UPSTREAM_PORT
            self.upstream_disabled = True
            # The simulator name is the user's crew code, entered on the
            # web page along with the master sim details (see
            # basic_mode_connect()); nothing is sent anywhere before that.
            self.config.identity.simulator = "BASIC"
            self.config.identity.router = BASIC_MODE_ROUTER_NAME
            # Basic Mode always joins someone else's shared cockpit as a
            # slave sim -- set from the start rather than only once the
            # upstream identifies itself as a frankenrouter, so other sims
            # list us as a slave sim from our very first ROUTERINFO.
            self.config.identity.type = 'slave'
            # Enable filtering of MSFS elevation data by default
            self.filter_elevation = True
        else:
            # Read the config file
            try:
                self.config = config.RouterConfig(self.args.config_file)
            except config.RouterConfigError as exc:
                raise SystemExit(
                    f"Failed to load config file {self.args.config_file}: {exc}") from exc

        # Override with command line options
        if self.args.log_traffic:
            print("WARNING: --log-traffic is deprecated and does nothing: traffic logging is on "
                  "by default ([log] traffic = false in the config file turns it off)", flush=True)

        if self.args.log_directory is not None:
            self.config.log.directory = self.args.log_directory

        # Set our UUID (based on hostid and listen port as we want it
        # to be stable but unique even if we run multiple routers on
        # the same host). We will always use just the hex version of
        # the UUID, so store that.
        self.uuid = uuid.uuid3(
            uuid.NAMESPACE_DNS,
            str(uuid.getnode()) + str(self.config.listen.port)).hex
        # self.uuid = str(uuid.getnode()) + str(self.config.listen.port)

        # Other things we need to set based on the config
        if self.config.listen.rest_api_port is None:
            self.subsystems['REST API']['start'] = False

        # Master and standalone routers never filter elevation, traffic, or flight controls.
        if self.config.identity.type in ('master', 'standalone'):
            self.filter_elevation = False
            self.filter_traffic = False

        # Experimental load_marker_pause feature: only a 'master' router
        # gets its initial on/off+delay from config -- a 'slave' router
        # always boots with it off and only ever learns the current
        # network-wide state from an incoming FRDP SHAREDINFO message
        # (see handle_addon_frankenrouter_sharedinfo() in rules.py); a
        # 'standalone' router can never have it enabled at all (enforced
        # in RouterConfig's identity.type cross-check at load time).
        if self.config.identity.type == 'master':
            self.load_marker_pause_enabled = self.config.performance.load_marker_pause_enabled
            self.load_marker_pause_delay = self.config.performance.load_marker_pause_delay

        # Get information from Variables.txt
        self.variables = variables.Variables(self.config, vfilepath=self.config.psx.variables)
        self._simevents_keywords = self.variables.keywords_for_simevents()

        cam_conf = self.config.crew_alertness
        ignore, unknown = crewalertness.resolve_ignore(
            list(crewalertness.IGNORE_BUILTIN) + cam_conf.ignore,
            self.variables.get_keyword_for_name)
        for name in unknown:
            self.logger.warning("Config: [crew_alertness] ignore: unknown variable %s", name)
        self.crew_alertness = crewalertness.CrewAlertness(
            cam_conf.mode != 'off' and self.config.identity.type == 'master',
            [m * 60 for m in cam_conf.cruise_minutes],
            [m * 60 for m in cam_conf.descent_minutes], ignore, cam_conf.min_altitude)

        for name in self.config.quarantine.variables:
            if not name.endswith('*') and self.variables.get_keyword_for_name(name) is None:
                self.logger.warning("Config: [quarantine.variables]: unknown variable %s", name)

        # Initialize the router cache
        self.cache = routercache.RouterCache()

        if self.args.debug:
            print(f"config: identity/simulator = {self.config.identity.simulator}")
            print(f"config: identity/router = {self.config.identity.router}")
            print(f"config: listen/port = {self.config.listen.port}")
            print(f"config: listen/rest_api_port = {self.config.listen.rest_api_port}")
            print(f"config: log/traffic = {self.config.log.traffic}")
            print(f"config: log/directory = {self.config.log.directory}")
            print(f"config: psx/variables = {self.config.psx.variables}")
            i = 0
            for rule in self.config.access:
                try:
                    print(f"config: access/{i}/display_name = {rule.display_name}")
                    print(f"config: access/{i}/match_ip = {rule.match_ip}")
                    print(f"config: access/{i}/is_frankenrouter = {rule.is_frankenrouter}")
                except AttributeError as exc:
                    print(f"Missing attribute - continuing: {exc}")
                i += 1
            i = 0
            for rule in self.config.check:
                try:
                    print(f"config: check/{i}/checktype = {rule.checktype}")
                    print(f"config: check/{i}/regexp = {rule.regexp}")
                    print(f"config: check/{i}/limit_min = {rule.limit_min}")
                    print(f"config: check/{i}/limit_max = {rule.limit_max}")
                except AttributeError as exc:
                    print(f"Missing attribute - continuing: {exc}")
                i += 1

        # Start the Monitor task
        try:
            async with asyncio.TaskGroup() as self.taskgroup:
                # Initialize logging
                task = self.taskgroup.create_task(
                    self.logging_task(name="Logging"), name="Logging")
                self.tasks.add(task)
                await asyncio.sleep(0)
                print(f"frankenrouter version {__VERSION__} starting")
                self.navdata, problem = navdata.load_navdata(self.args.navdata_file)
                if problem is not None and not os.path.exists(self.args.navdata_file):
                    # Normal without the start scripts
                    self.logger.info("%s", problem)
                elif problem is not None:
                    self.logger.warning("%s", problem)
                else:
                    self.logger.info("PSX navdata: %s", self.navdata)
                if self.basic_mode:
                    config_path = os.path.abspath(self.args.config_file)
                    print(
                        f"\nNo config file found ({config_path}), so the router"
                        " is running in BASIC MODE.\n"
                        "This is normal and not an error: Basic Mode is all you"
                        " need to join a shared cockpit.\n"
                        f"\nOpen {BASIC_MODE_URL} in your web browser to get started.\n")

                if self.config.log.traffic:
                    # Initialize traffic logging
                    task = self.taskgroup.create_task(
                        self.traffic_logging_task(
                            name="Traffic Logging"), name="Traffic Logging")
                    self.tasks.add(task)
                    await asyncio.sleep(0)

                # Initialize sim events logging (always active)
                task = self.taskgroup.create_task(
                    self.simevents_logging_task(
                        name="SimEvents Logging"), name="SimEvents Logging")
                self.tasks.add(task)
                await asyncio.sleep(0)

                # Start the Monitor task
                task = self.taskgroup.create_task(
                    self.subsystems[self.bootstrap_task]['func'](name=self.bootstrap_task),
                    name=self.bootstrap_task)
                self.tasks.add(task)
                self.logger.info("%s started", self.bootstrap_task)
        except asyncio.CancelledError:  # instead of KeyboardInterrupt
            print("Router stopped.")
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            msg = f"Unhandled exception: {traceback.format_exc()}"
            if self.config.identity.stop_minded:
                raise SystemExit(f"{msg}\nRouter is stop-minded so shutting down now")  # pylint: disable=raise-missing-from
            self.logger.critical("%s\nRouter is go-minded so trying to continue", msg)

        self.logger.info("All tasks ended, shutting down")


def _install_ctrl_c_guard():
    """Replace Ctrl-C with a warning; keep the router running."""
    def _handler(signum, frame):  # pylint: disable=unused-argument
        sys.stderr.write(
            "\n\nUSE WEB INTERFACE OR TASK MANAGER/KILL TO STOP ROUTER\n\n")
        sys.stderr.flush()

    signal.signal(signal.SIGINT, _handler)


def _install_sigterm_handler():
    """Make SIGTERM trigger the same graceful shutdown as Ctrl-C/the web UI's Shutdown button.

    Unlike SIGINT, Python installs no default handler for SIGTERM that raises a
    catchable exception -- left alone, a SIGTERM (e.g. `kill <pid>`, a process
    manager or systemd stop) would just kill the process outright, skipping the
    "exit" messages and clean socket closures that listener_task()/
    upstream_connector_task() send on cancellation. Raising KeyboardInterrupt
    directly here (rather than resetting SIGINT to signal.SIG_DFL and
    re-raising it, which was tried and confirmed NOT to work -- SIG_DFL means
    "let the OS terminate the process", not "raise KeyboardInterrupt"; only
    signal.default_int_handler does that) gets the same asyncio.run()
    cancellation path as a real Ctrl-C, regardless of --devel/the Ctrl-C guard
    above (that guard only touches SIGINT, never SIGTERM). Not effective
    against a forceful kill -9/Task Manager "End Task" (SIGKILL/
    TerminateProcess) -- those are not catchable by any process, by design.
    """
    def _handler(signum, frame):  # pylint: disable=unused-argument
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handler)


def _install_windows_console_handler():
    """On Windows, make closing the console window/logoff/system shutdown shut down gracefully.

    Windows delivers those as CTRL_CLOSE_EVENT/CTRL_LOGOFF_EVENT/CTRL_SHUTDOWN_EVENT
    through a console control mechanism that's completely separate from POSIX
    signals -- Python's signal module never sees them (it only maps
    CTRL_C_EVENT/CTRL_BREAK_EVENT to SIGINT/SIGBREAK), so neither the SIGINT nor
    the SIGTERM handling above catches the X button on the console window. This
    needs pywin32 (a no-op, not an error, if it's not installed -- matches
    frankenprint.py's win32print handling).

    win32api calls the registered handler on a Windows-created worker thread, not
    the main thread, so `raise KeyboardInterrupt` here (as SIGTERM does above)
    would only affect that worker thread and accomplish nothing: _thread.interrupt_main()
    is the correct primitive to request a KeyboardInterrupt on the *main* thread
    from another thread -- the same thing CPython itself uses internally to
    deliver Ctrl-C. Windows gives the handler roughly 5 seconds before forcibly
    terminating the process regardless of what we do, so this is a best-effort
    grace window, not a guarantee.
    """
    if sys.platform != 'win32' or _win32api is None:
        return

    def _handler(ctrl_type):
        if ctrl_type in (
                _win32con.CTRL_CLOSE_EVENT,
                _win32con.CTRL_LOGOFF_EVENT,
                _win32con.CTRL_SHUTDOWN_EVENT,
        ):
            _thread.interrupt_main()
            return True
        return False

    _win32api.SetConsoleCtrlHandler(_handler, True)


if __name__ == '__main__':
    _install_sigterm_handler()
    _install_windows_console_handler()
    if '--devel' not in sys.argv:
        _install_ctrl_c_guard()
    the_router = None
    clean_exit = False  # nothing to read: close without the Enter prompt
    try:
        the_router = Frankenrouter()
        try:
            asyncio.run(the_router.main())
        except KeyboardInterrupt:
            print(f"Shut down {the_router.shutdown_reason or 'due to ^C'}")
        except SystemExit as exc:
            # Code 0 comes only from --help (argparse); every other exit
            # carries an error message (or argparse's code 2) to read.
            if exc.code == 0:
                clean_exit = True
            elif exc.code is not None:
                print(exc.code)
        except Exception:  # pylint: disable=broad-exception-caught
            traceback.print_exc()
    finally:
        # A shutdown asked for over the web API (the Shutdown button or a
        # start script's POST /api/shutdown/yes) closes the window by
        # itself: nobody is at the console to press Enter. Crashes, Ctrl-C
        # and the like still wait, so the message can be read. --help
        # (clean_exit) closes by itself too.
        api_shutdown = the_router is not None and the_router.shutdown_api
        if '--devel' not in sys.argv and not api_shutdown and not clean_exit:
            input("Exited, press Enter to continue")
