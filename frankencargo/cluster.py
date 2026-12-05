"""frankencargo in a shared cockpit: discovery, election and the Trip shared over PSX's network.

Covers discovery, the active/passive election and the Trip shared over PSX's network. Every
frankencargo sends addon messages on its PSX connection (frankenrouters pass them on to the other
sims):

    addon=FRANKENCARGO:<uuid>:<kind>:<payload>

- HELLO {"role", "seq", "name", "version", "trip"}: at start, every HELLO_S, and at once when the
  role changes. A standalone frankencargo sends it too (frankenpush refuses Flight Centre's cargo
  while it hears one).
- STATE <blob>: the active's whole Trip (trimmed: see broadcast_view), at once to a newcomer and
  every STATE_S.
- DELTA <blob>: what changed since its last STATE/DELTA, at once but at most once a second
  (DELTA_MIN_S): the parts of the Trip that changed, a flight's new log lines. A loading's clock
  alone moving on is no change: each passive moves it on itself for the floor plan's animation (the
  "start events": a ULD's move has its start and end in the loading state). Nor is the fuel on
  board alone (the fuelling watch's figures, CLOCK_FUEL_KEYS): it moves with every few kg the APU
  or the engines burn, and each change sent the whole flight again (MACRO 2026-12-05).
- STATE and DELTA only while another frankencargo has been heard within LISTENERS_S: nobody else
  needs them (frankenpush only listens for HELLOs). A lone active one sent a 13 kB STATE a minute
  and a 3 kB DELTA every few seconds for nothing (MACRO 2026-12-05: 2.2 MB in 100 minutes).
- ACTION {"id", "kind", "leg", "body", "by"}: a passive's button press, for the active to carry out.
- RESULT {"id", "ok", "error", "notice"}: the active's answer (the change itself comes with the
  next DELTA).
- UPLOAD <blob> {"id", "trip", "by", "title"}: from frankenpush, for Flight Centre
  (Mats 2026-11-29): a Trip for the STANDBY slot. Every frankencargo keeps it; only
  frankencargo's own page makes it the active Trip. Its <uuid> is frankenpush's own (one per run).
- UPLOADED {"id", "ok", "error", "name"}: the answer, from the one that runs the cargo.

A <blob> is "j" + JSON, or "z" + base64(zlib(JSON)) when that's at least a quarter smaller.

Election: a frankencargo starts as "unknown". Seeing an active one, it becomes passive. When no
active one has been heard for ELECTION_S, the one with the lowest UUID among those heard within
ELECTION_S (itself included) becomes active and says so at once. An active one hearing another
active one with a lower UUID becomes passive at once. Every instance keeps the Trip (the active's
broadcasts) and saves it; one that becomes active resumes from the highest Trip `seq` it holds.
"""
import asyncio
import base64
import copy
import json
import logging
import time
import uuid
import zlib

log = logging.getLogger(__name__)

HELLO_S = 60.0
STATE_S = 300.0                 # (a newcomer gets one at once: this is only the safety net)
DELTA_MIN_S = 1.0
LISTENERS_S = 3 * HELLO_S       # another frankencargo heard this lately: STATE and DELTA are sent
ELECTION_S = 60.0
ACTION_TIMEOUT_S = 180.0        # (a planner press -- a preset, Fill -- can search for minutes)
EVENTS_SENT = 200               # a flight's newest log lines in a STATE
ROLES = ("unknown", "active", "passive", "standalone")
KINDS = ("HELLO", "STATE", "DELTA", "ACTION", "RESULT", "UPLOAD", "UPLOADED")
CLOCK_KEYS = ("t", "wall", "_ev_times")   # a loading's clock: moved on by every passive itself
CLOCK_FUEL_KEYS = ("kg", "ref", "rise_at")   # the fuelling watch's figures: no change on their own


def new_uuid():
    """Return a new random UUID string."""
    return str(uuid.uuid4())


def encode(obj):
    """Encode as JSON, compressed if that saves at least a quarter."""
    text = json.dumps(obj, separators=(",", ":"), default=str)
    packed = base64.b64encode(zlib.compress(text.encode("utf-8"), 6)).decode("ascii")
    return "z" + packed if len(packed) < 0.75 * len(text) else "j" + text


def decode(blob):
    """Decode a blob made by encode()."""
    if blob.startswith("z"):
        return json.loads(zlib.decompress(base64.b64decode(blob[1:])).decode("utf-8"))
    if blob.startswith("j"):
        return json.loads(blob[1:])
    raise ValueError("not a frankencargo blob")


def message(me, kind, payload):
    """Return the text after addon=FRANKENCARGO: for one message."""
    return f"{me}:{kind}:{payload}"


def parse(text):
    """Return (uuid, kind, payload) of the text after addon=FRANKENCARGO:, or None."""
    parts = text.split(":", 2)
    if len(parts) != 3 or parts[1] not in KINDS:
        return None
    try:
        uuid.UUID(parts[0])
    except ValueError:
        return None
    return parts[0], parts[1], parts[2]


def _strip_clock(st):
    """Return a loading state without its clock (moved on by each passive) and fuel figures."""
    if not isinstance(st, dict):
        return st
    out = {k: v for k, v in st.items() if k not in CLOCK_KEYS and k != "trace"}
    if isinstance(st.get("fuel"), dict):
        out["fuel"] = {k: v for k, v in st["fuel"].items() if k not in CLOCK_FUEL_KEYS}
    if isinstance(st.get("unload_st"), dict):
        out["unload_st"] = _strip_clock(st["unload_st"])
    return out


def flight_view(f):
    """Return a flight as broadcast.

    That is without its log (sent as new lines) and the loading's diagnostic trace.
    """
    out = {k: v for k, v in f.items() if k not in ("events", "_rx")}
    st = f.get("loading")
    if isinstance(st, dict):
        st = dict(st)
        st.pop("trace", None)
        if isinstance(st.get("unload_st"), dict):
            st["unload_st"] = {k: v for k, v in st["unload_st"].items() if k != "trace"}
        out["loading"] = st
    return out


def broadcast_view(data):
    """Return the whole Trip as a STATE carries it.

    Flights without their trace, the newest EVENTS_SENT log lines.
    """
    out = {k: v for k, v in data.items() if k != "flights"}
    out["flights"] = []
    for f in data["flights"]:
        x = flight_view(f)
        x["events"] = f["events"][-EVENTS_SENT:]
        out["flights"].append(x)
    return out


class Snapshot:
    """What the active sent last, to work out a DELTA."""

    def __init__(self):
        """Start with nothing sent."""
        self.parts = {}                 # part name -> JSON of it (without the loading clock)
        self.last_event = {}            # leg -> the last log line id sent
        self.seq = None

    @staticmethod
    def _parts(data):
        parts = {"trip": data["trip"], "aircraft": data["aircraft"],
                 "simulated": data.get("simulated"),
                 "printer_off": data.get("printer_off"), "virtual": data.get("virtual")}
        for f in data["flights"]:
            v = flight_view(f)
            if isinstance(v.get("loading"), dict):
                v["loading"] = _strip_clock(v["loading"])
            parts[f"flight{int(f['leg'])}"] = v
        return {k: json.dumps(v, sort_keys=True, separators=(",", ":"), default=str)
                for k, v in parts.items()}

    def full(self, data):
        """Return a STATE: the whole Trip; the snapshot starts from it."""
        self.parts = self._parts(data)
        self.last_event = {f["leg"]: (f["events"][-1]["id"] if f["events"] else 0)
                           for f in data["flights"]}
        self.seq = data.get("seq")
        return broadcast_view(data)

    def delta(self, data):
        """Return a DELTA, or None if nothing changed but the clocks.

        A DELTA is {"seq", "base", "set": {part: value}, "events": {leg: [lines]}, "flights": n}.
        """
        parts = self._parts(data)
        changed = [k for k, v in parts.items() if self.parts.get(k) != v]
        events = {}
        for f in data["flights"]:
            new = [e for e in f["events"] if e["id"] > self.last_event.get(f["leg"], 0)]
            if new:
                events[str(f["leg"])] = new
        if not changed and not events and len(parts) == len(self.parts):
            return None
        out = {"seq": data.get("seq"), "base": self.seq, "set": {}, "events": events,
               "flights": len(data["flights"])}
        by_leg = {f"flight{int(f['leg'])}": f for f in data["flights"]}
        for k in changed:
            if k in by_leg:
                # (with its clock: the passive starts from it)
                out["set"][k] = flight_view(by_leg[k])
            else:
                out["set"][k] = data.get(k)
        self.parts = parts
        for leg, lines in events.items():
            self.last_event[int(leg)] = lines[-1]["id"]
        self.seq = data.get("seq")
        return out


def apply_state(state):
    """Return a passive's Trip data from a STATE (log lines as sent)."""
    data = copy.deepcopy(state)
    for f in data["flights"]:
        f.setdefault("events", [])
        f["next_event"] = 1 + max([e["id"] for e in f["events"]] or [0])
    data["_received"] = time.time()
    return data


def apply_delta(data, delta, max_events=5000):
    """Apply a DELTA to a passive's Trip data (in place).

    Return True, or False if it doesn't follow on (a STATE is needed: the passive waits for the
    next one).
    """
    if (data is None or delta.get("base") != data.get("seq") or
            delta.get("flights") != len(data["flights"])):
        return False
    for k, v in delta["set"].items():
        if k.startswith("flight"):
            leg = int(k[len("flight"):])
            events = data["flights"][leg - 1].get("events", [])
            data["flights"][leg - 1] = dict(v, events=events)
        else:
            data[k] = v
    for leg, lines in delta["events"].items():
        f = data["flights"][int(leg) - 1]
        f["events"] = (f.get("events") or []) + lines
        del f["events"][:-max_events]
        f["next_event"] = 1 + f["events"][-1]["id"]
    data["seq"] = delta["seq"]
    data["_received"] = time.time()
    return True


class Election:
    """The role of this frankencargo among those heard on the network."""

    def __init__(self, me, now=None):
        """Start as "unknown"."""
        self.me = me
        self.role = "unknown"
        self.started = time.time() if now is None else now
        self.peers = {}                 # uuid -> {"role", "seq", "name", "version", "at"}
        self.active_at = None           # when an active one (not us) was last heard

    def heard(self, who, hello, now=None):
        """Handle a HELLO from another frankencargo: return our new role if changed, else None."""
        now = time.time() if now is None else now
        if who == self.me or not isinstance(hello, dict):
            return None
        self.peers[who] = dict(hello, at=now)
        if hello.get("role") == "active":
            self.active_at = now
            if self.role == "unknown" or (self.role == "active" and who < self.me):
                self.role = "passive"
                return self.role
        return None

    def seen(self, who, now=None):
        """Note any message from another frankencargo: it's still there.

        An active one's STATE/DELTA counts too.
        """
        now = time.time() if now is None else now
        p = self.peers.get(who)
        if p is not None:
            p["at"] = now
            if p.get("role") == "active":
                self.active_at = now

    def listeners(self, now=None):
        """Return how many other frankencargos (not standalone) were heard within LISTENERS_S."""
        now = time.time() if now is None else now
        return sum(1 for p in self.peers.values()
                   if p.get("role") != "standalone" and now - p["at"] < LISTENERS_S)

    def active_peer(self, now=None):
        """Return the uuid of the active frankencargo heard within ELECTION_S (not us), or None."""
        now = time.time() if now is None else now
        live = [u for u, p in self.peers.items()
                if p.get("role") == "active" and now - p["at"] < ELECTION_S]
        return min(live) if live else None

    def tick(self, now=None):  # pylint: disable=too-many-return-statements
        """Run once a second: return the new role if ours changes, else None."""
        now = time.time() if now is None else now
        if self.role == "active":
            return None
        if self.active_peer(now) is not None:
            if self.role == "unknown":
                self.role = "passive"
                return self.role
            return None
        quiet_since = self.active_at if self.active_at is not None else self.started
        if now - quiet_since < ELECTION_S:
            return None
        # no active one for ELECTION_S: the lowest uuid among those heard lately takes over
        live = [u for u, p in self.peers.items()
                if now - p["at"] < ELECTION_S and p.get("role") != "standalone"]
        if all(self.me < u for u in live):
            self.role = "active"
            return self.role
        if self.role == "unknown":
            self.role = "passive"           # (another one, lower, should take over: we watch)
            return self.role
        return None


class Node:  # pylint: disable=too-many-instance-attributes
    """Represent this frankencargo on the network.

    Its role, its HELLOs, the Trip it shares or follows, the actions.

    app: frankencargo.App (trip, loader, psx_link, web port, set_role()). Messages arrive on the
    event loop (the PSX link's addon handler); tick() runs there once a second.
    """

    def __init__(self, app, me, standalone=False):
        """Set up the node for app with our uuid me."""
        self.app = app
        self.me = me
        self.standalone = standalone
        self.election = Election(me)
        if standalone:
            self.election.role = "standalone"
        self.snapshot = Snapshot()
        self.hello_at = -1e9
        self.state_at = -1e9
        self.delta_at = -1e9
        self.state_asked = False         # a newcomer heard: the active sends a STATE at once
        self.alone = True                # (active) no other frankencargo heard lately: no STATE
        # action id -> asyncio.Future (a passive's forwarded actions)
        self.waiting = {}
        # (passive) a DELTA didn't follow on: wait for the next STATE
        self.need_state = True
        self.handed_to = None            # (passive) the active one we sent our newer Trip to

    @property
    def role(self):
        """Return our role."""
        return self.election.role

    def new_identity(self, kind="?"):
        """Take a new uuid: another frankencargo was heard with ours."""
        old, self.me = self.me, new_uuid()
        self.election.me = self.me
        self.election.peers.pop(old, None)
        log.error("frankencargo: another frankencargo uses our id %s (heard its %s): taking a new "
                  "id, %s. Two frankencargos must not share a Trip file or its .uuid file.",
                  old[:8], kind, self.me[:8])
        saver = getattr(self.app, "uuid_changed", None)
        if saver is not None:
            saver(self.me)
        self.hello_at = -1e9            # (say hello under the new id at once)

    # -- sending ---------------------------------------------------------------------------

    def send(self, kind, payload):
        """One addon=FRANKENCARGO message on the PSX network (nothing without a PSX connection)."""
        link = self.app.psx_link
        if link is not None:
            link.send_addon(message(self.me, kind, payload))

    def hello(self):
        """Say who we are (only counted as said once the PSX connection is up)."""
        link = self.app.psx_link
        if link is None or not link.state.connected:
            return
        self.hello_at = time.time()
        t = self.app.trip
        self.send("HELLO", encode({"role": self.role, "seq": t.seq, "name": self.app.name,
                                   "version": self.app.version, "trip": t.data["trip"]["id"]}))

    def send_state(self):
        """Send a STATE (the whole Trip)."""
        self.state_at = self.delta_at = time.time()
        self.state_asked = False
        with self.app.loader.lock:
            view = self.snapshot.full(self.app.trip.data)
        self.send("STATE", encode(view))

    def send_delta(self, force=False):
        """Send the changes since the last STATE/DELTA, at most once a second.

        force: an action's, at once.
        """
        now = time.time()
        if not force and now - self.delta_at < DELTA_MIN_S:
            return
        with self.app.loader.lock:
            d = self.snapshot.delta(self.app.trip.data)
        if d is not None:
            self.delta_at = now
            self.send("DELTA", encode(d))

    # -- the once-a-second work ------------------------------------------------------------

    def tick(self):
        """Do the once-a-second work."""
        now = time.time()
        if self.role in ("unknown", "passive"):
            new = self.election.tick(now)
            if new:
                self.app.set_role(new)
        if now - self.hello_at >= HELLO_S:
            self.hello()
        if self.role == "active":
            if self.state_at < 0:
                # (STATE and HELLO half a minute apart; once)
                self.hello_at = now - HELLO_S / 2
                self.state_at = 0.0
            if self.election.listeners(now) == 0:
                # nobody to share the Trip with: when one turns up, it gets a STATE first
                self.alone = True
                return
            if self.alone or self.state_asked or now - self.state_at >= STATE_S:
                if self.alone or self.state_asked:
                    # (a newcomer follows only the active one it has heard: our HELLO first, or it
                    # drops the STATE and waits STATE_S for the next; stack B 2026-12-05)
                    self.hello()
                self.alone = False
                self.send_state()
            else:
                self.send_delta()

    # -- receiving -------------------------------------------------------------------------

    def received(self, text):
        """Handle an addon=FRANKENCARGO message (the text after the prefix)."""
        m = parse(text)
        if m is None:
            return
        who, kind, payload = m
        if who == self.me:
            # No router or PSX sends our own messages back to us: another frankencargo has our
            # uuid (a copied cache folder; or the same uuid file). Each would take the other's
            # messages for its own echo, and both run the cargo. We take a new uuid.
            self.new_identity(kind)
            return
        self.election.seen(who)
        try:
            body = decode(payload)
        except (ValueError, zlib.error) as e:
            log.warning("frankencargo: a %s from %s couldn't be read: %s", kind, who[:8], e)
            return
        if kind == "HELLO":
            self._hello(who, body)
        elif kind == "UPLOAD" and isinstance(body, dict):
            self._upload(body)
        elif kind in ("STATE", "DELTA") and self.role in ("passive", "unknown"):
            older = isinstance(body, dict) and (body.get("seq") or 0) < self.app.trip.seq
            if who == self.election.active_peer() and not (self.handed_to == who and older):
                # (an older one from where we sent ours: it'll take ours)
                self.app.follow(kind, body)
        elif kind == "STATE" and self.role == "active" and isinstance(body, dict):
            # a passive one holds a newer Trip than ours (we were just elected with an older or new
            # one): we carry on from it
            if (body.get("seq") or 0) > self.app.trip.seq:
                log.warning("frankencargo: %s holds a newer Trip (state %s, ours %s): "
                            "carrying on from it",
                            who[:8], body.get("seq"), self.app.trip.seq)
                self.app.adopt(body)
                self.state_asked = True
        elif kind == "ACTION" and self.role == "active" and isinstance(body, dict):
            self.app.carry_out(who, body)
        elif kind == "RESULT" and isinstance(body, dict):
            fut = self.waiting.pop(body.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(body)

    def _upload(self, body):
        """Keep Flight Centre's Trip in the standby slot; the one running the cargo answers."""
        ok, error = self.app.standby_received(body)
        if self.role in ("active", "standalone"):
            self.send("UPLOADED", encode({"id": body.get("id"), "ok": ok, "error": error,
                                          "name": self.app.name}))

    def _hello(self, who, body):
        if not isinstance(body, dict):
            return
        known = who in self.election.peers
        if self.standalone:
            if body.get("role") in ("active", "standalone"):
                log.warning("frankencargo: another one (%s, %s) runs the cargo on this network "
                            "too: only one frankencargo may load an aircraft",
                            body.get("name"), body.get("role"))
            return
        new = self.election.heard(who, body)
        if (body.get("role") == "active" and self.role == "passive" and
                self.app.trip.seq > (body.get("seq") or 0) and self.handed_to != who):
            # the active one has an older Trip than ours: it gets ours (the newest state carries on)
            self.handed_to = who
            log.warning("frankencargo: the active one (%s) has an older Trip (state %s, ours %s): "
                        "sending it ours",
                        body.get("name"), body.get("seq"), self.app.trip.seq)
            with self.app.loader.lock:
                view = broadcast_view(self.app.trip.data)
            self.send("STATE", encode(view))
        if body.get("role") == "standalone":
            log.warning("frankencargo: a standalone frankencargo (%s) runs on this network: "
                        "it and this one would both load the aircraft", body.get("name"))
        if new:
            self.app.set_role(new)
        if self.role == "active" and (not known or body.get("role") == "unknown"):
            self.state_asked = True          # (a newcomer: it gets the Trip at once)

    # -- a passive's actions ---------------------------------------------------------------

    def forward(self, action):
        """Send an action to the active one; returns a Future for its RESULT."""
        fut = asyncio.get_running_loop().create_future()
        self.waiting[action["id"]] = fut
        self.send("ACTION", encode(action))
        return fut

    def result(self, action_id, ok, error=None, extra=None):
        """Send the active's answer to an action (after the DELTA with its change)."""
        self.send_delta(force=True)
        self.send("RESULT", encode(dict(extra or {}, id=action_id, ok=ok, error=error)))
