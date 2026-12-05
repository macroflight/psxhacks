"""The real-time loading of a finished plan: a pure state machine (a JSON-able dict) moved on by `tick`, which
returns what happened. Flight Centre's side (web/routes_cargo.py) ticks it, keeps it, logs the events, prints to the
crew and moves PSX's weights.

Doors used open (only those), the loaders drive up, then each door works through its queue (the plan's order) in
parallel: a ULD rolls in, then is secured -- the floor locks for a plain ULD, extra straps and chains for outsize
loads, vehicles, heavy machinery. A door only starts a load if every combination of what's under way could finish
without the aircraft leaving its ground limits. Hiccups: a ULD that doesn't show up (the rest re-planned around it; if
that isn't safe, loading waits for a decision), one stuck in the door, a loader breaking down, a weight discrepancy.
Offloading: the loads in the way come off first (nearest the door first), then the one wanted, then the others go back.
Times are simulated seconds; `speed` runs them faster (testing)."""
import itertools

from frankencargo.engine import balance, model, sequence

OPEN_S = {"nose": (150, 210), "side": (90, 140), "FWD": (40, 70), "AFT": (40, 70), "BULK": (25, 40)}
# (a real loadmaster, via Mats) the ground crew opens the lower doors at once, as L1 opens; the loadmaster opens L1,
# walks back to the main deck cargo door and opens it, and only once it's working goes forward to the nose door
WALK_TO_SIDE_S = (60, 150)
NOSE_JACK_KG = 22680                # (Boeing WBM) a load over 50,000 lb through the nose door: a nose gear jack first
NOSE_JACK_S = (480, 780)
# (Mats) unloading with no order that keeps the CG within the ground limits: the ground crew first puts a nose gear jack
# under the nose axle (CG too far forward) or arranges a temporary nose wheel tiedown (too far aft, none at the
# airport), then unloads with that limit relaxed
TEMP_TIEDOWN_S = (1500, 2700)
SUPPORT_NAMES = {"jack": "A NOSE GEAR JACK UNDER THE NOSE AXLE", "tiedown": "A TEMPORARY NOSE WHEEL TIEDOWN"}
WALK_TO_NOSE_S = (90, 180)
LOADER_S = {"nose": (240, 420), "side": (240, 420), "FWD": (120, 200), "AFT": (120, 200), "BULK": (60, 120)}
CLOSE_S = {"nose": (150, 210), "side": (90, 140), "FWD": (40, 70), "AFT": (40, 70), "BULK": (25, 40)}
DOOR_NAMES = {"nose": "NOSE DOOR", "side": "MAIN DECK CARGO DOOR", "FWD": "FWD CARGO DOOR", "AFT": "AFT CARGO DOOR",
              "BULK": "BULK DOOR"}
NO_SHOW = 0.04
STUCK = 0.05
LOADER_BREAKS = 0.015
REPAIR_S = (600, 1200)              # a mechanic fixing a broken loader
REPLACEMENT_S = 480                 # bringing up a replacement loader instead
WEIGHT_OFF = 0.03                   # a ULD's weight differs from its paperwork, spotted at the door (mostly heavier)
PAPERWORK = 0.02                    # ... or found later in the paperwork, with the ULD already aboard (heavier)
PAPERWORK_S = (300, 2400)
EXTRA = 0.025                       # (Mats) per ULD in position: Load Control asks the crew to take extra pallets
EXTRA_ARRIVE_S = (300, 900)         # ... which reach the ramp this long after they're accepted

# (Mats) two selectors per loading: the cargo handling team's experience (handling problems and their pace) and how
# often the cargo itself causes trouble; each scales the chances above
CREWS = {"rookie": {"factor": 2.5, "pace": 1.2, "title": "CONAIR Trainee Loadmaster with ramp apprentices",
                    "lm": "TRAINEE LOADMASTER"},
         "normal": {"factor": 1.0, "pace": 1.0, "title": "CONAIR Flight Loadmaster with ramp agents",
                    "lm": "FLIGHT LOADMASTER"},
         "experienced": {"factor": 0.3, "pace": 0.9, "title": "CONAIR Senior Loadmaster with the A-team",
                         "lm": "SENIOR LOADMASTER"}}
TROUBLE = {"few": 0.3, "normal": 1.0, "many": 2.5}
HANDLING_ODDS = ("STUCK", "LOADER_BREAKS", "JAMMED", "DAMAGE", "FIND_LASHED", "FIND_PLAIN")
CARGO_ODDS = ("NO_SHOW", "WEIGHT_OFF", "PAPERWORK", "HOLD", "EXTRA")


TRACE_MAX = 3000                    # (Mats: diagnose logic problems from the log alone) the newest trace entries kept


def trace(st, what, **data):
    """A line of the loading's diagnostic trace (st["trace"], in the downloadable log): what was decided, with the
    numbers behind it, at simulated time t."""
    tr = st.setdefault("trace", [])
    tr.append(dict(t=round(st.get("t", 0.0), 1), k=what, **data))
    if len(tr) > TRACE_MAX:
        del tr[:len(tr) - TRACE_MAX]


def _trace_once(st, key, what, **data):
    """trace(), but not again while the same thing keeps happening (a door waiting tick after tick)."""
    last = st.setdefault("_tr_last", {})
    sig = repr(sorted(data.items()))
    if last.get(key) != sig:
        last[key] = sig
        trace(st, what, **data)


def _odds(st, name):
    """A hiccup's chance for this loading: the module's base figure (tests set it) times its selector's factor."""
    base = globals()[name]
    if name in HANDLING_ODDS:
        base *= CREWS.get(st.get("crew"), CREWS["normal"])["factor"]
    elif name in CARGO_ODDS:
        base *= TROUBLE.get(st.get("trouble"), 1.0)
    return min(1.0, base)


def _pace(st):
    """The handling team's pace: times are multiplied by it."""
    return CREWS.get(st.get("crew"), CREWS["normal"])["pace"]
LATE_S = (600, 1500)
SPEEDS = (1, 2, 5, 10, 30, 60)
# Tie-down teams on the main deck (Mats: lashing goes on at several positions while the next ULD comes in); each
# lower hold door has its own one. A team secures one load at a time; a door waits rather than bring in a ULD that
# would have to stand unsecured behind a full backlog.
DEFAULT_TEAMS = 2
TEAMS = (1, 2, 3, 4)


def _group(door):
    return "main" if door in ("nose", "side") else door


def _teams(st, group):
    return st.get("teams", DEFAULT_TEAMS) if group == "main" else 1


def _u(rng, lo_hi):
    return rng.uniform(*lo_hi)


def move_s(ld, deck, rng):
    """Rolling a ULD in (or out) and into its position."""
    if ld["uld"] == "BULK":
        return 90 + ld["kg"] / 500.0 * 100 * rng.uniform(0.8, 1.2)
    if ld["uld"] == "AKE":
        return rng.uniform(60, 100)
    if deck != "main":
        return rng.uniform(90, 160)
    if ld["uld"] == "OUT":
        return rng.uniform(420, 780)
    if ld["uld"] == "PGA":
        return rng.uniform(180, 270)
    return rng.uniform(110, 200)


def secure_s(ld, rng):
    """Securing it: the floor locks, or tie-downs (Mats: outsize loads and some cargo need extra ones)."""
    if ld["uld"] == "OUT":
        return rng.uniform(600, 1200)
    extra = {"RMD": (480, 900), "HEA": (360, 720), "MACH": (300, 600), "AVI": (240, 420)}.get(ld["code"])
    if extra:
        return rng.uniform(*extra)
    if ld["uld"] == "BULK":
        return rng.uniform(60, 180)                     # nets
    if ld.get("h", 0) >= 110:
        return rng.uniform(90, 180)
    return rng.uniform(30, 60)


def _mode(result):
    r = result.get("restriction")
    return {None: "any", "before": "before", "after": "after", "before_or_after": "after"}.get(r, "any")


def _items(result, plan):
    by = {ld["id"]: ld for ld in plan["loads"]}
    return {i: {"id": i, "kg": by[i]["kg"], "arm": c["arm"], "cells": [tuple(x) for x in c.get("cells", [])],
                "deck": c["deck"], "late": model.late(by[i]), "doors": list(c.get("doors") or [])}
            for i, c in result["placed"].items()}


def _initial_doors(rng, queues):
    """The doors' first states and what PSX is asked for: lower doors opening at once; the main deck cargo door when
    the loadmaster gets there from L1; the nose door after the main deck door is working (or, without it, from L1)."""
    doors, psx = {}, {"entry_1l": "open"}
    for d, q in queues.items():
        x = {"state": "opening", "until": _u(rng, OPEN_S[d]), "queue": q, "job": None, "loader": False}
        if d == "side" or (d == "nose" and "side" not in queues):
            x.update(state="closed", until=None, open_at=_u(rng, WALK_TO_SIDE_S))
        elif d == "nose":
            x.update(state="closed", until=None, after_side=True)
        doors[d] = x
        psx[d] = "opening" if x["state"] == "opening" else "closed"
    return doors, psx


LADDER_ARM = 490     # (Mats's photos) the upper deck ladder just aft of L1, ~STA 490, straight across: foot by the LH side, top inboard


LADDER_AREA_IN = 130  # (the positions around the ladder: main deck loads centred within this of it -- B1 and C)


def ladder(result, plan, st):
    """(Mats) the upper deck ladder: down when L1 opens and until the ground crew starts moving a main deck ULD past it
    (in through the side door to a position forward of it, or through the nose door to one aft of it; out the same way
    when unloading); then up -- nobody between the upper and main decks -- until no more ULDs must pass it and, loading,
    the positions around it (`LADDER_AREA_IN`) are filled and strapped down; then down again (flight deck access, the
    loadsheet handed over, the main deck reached in flight)."""
    items = _items(result, plan) if result else {}
    doors = st.get("doors") or {}

    def passes(i, door):
        it = items.get(i)
        return bool(it and it["deck"] == "main" and (it["arm"] < LADDER_ARM if door == "side" else it["arm"] > LADDER_ARM))

    moving, left, ever = False, False, set()
    for name, d in doors.items():
        if name not in ("side", "nose"):
            continue
        ever |= {i for i in items if passes(i, name)}
        if d.get("job") and passes(d["job"]["id"], name):
            moving = True
        for i in [(d.get("next") or {}).get("id")] + [q["id"] if isinstance(q, dict) else q for q in d.get("queue", [])]:
            left = left or passes(i, name)
    if moving:
        return "up"
    aboard = set(st.get("aboard") or [])
    if st.get("unload"):
        started = any(i not in aboard for i in ever)      # (one has come out past it: it went up)
        return "up" if started and left else "down"
    started = any(i in aboard for i in ever)              # (one has gone in past it: it went up)
    if not started:
        return "down"
    securing = st.get("securing") or {}
    area_open = any(it["deck"] == "main" and abs(it["arm"] - LADDER_ARM) <= LADDER_AREA_IN and
                    (i not in aboard or i in securing) for i, it in items.items()
                    if i not in (st.get("missing") or []) and i not in (st.get("offloaded") or []))
    return "up" if left or area_open else "down"


def all_ids(result):
    """Every placed load: cargo already aboard at the start (multi-stop: through cargo, not in the order) first, then
    the loading order."""
    order = result.get("order") or []
    placed = result.get("placed") or {}
    return sorted((i for i in placed if i not in order), key=lambda i: placed[i]["arm"]) + list(order)


def start(ac, plan, result, now, rng, speed=1, open_doors=()):
    """A new loading state for a finished plan (result: sequence.check_plan's, with cells: see routes). Multi-stop:
    loads marked "aboard" (through cargo from the last leg) are aboard from the start and aren't loaded. open_doors:
    cargo doors still open from the unloading just before (Mats: loading straight after it), their loaders in place;
    one this loading doesn't use is closed."""
    doors = {}
    # (Mats, 2026-11-28: rehandling allowed in the plan) cargo aboard in a new load's way comes off first, nearest its
    # door first, and goes back in with the order
    items = _items(result, plan) if result.get("rehandle") else {}
    for j in sorted(result.get("rehandle") or [], key=lambda j: len(sequence.path(ac, items[j], result["doors"][j]))):
        doors.setdefault(result["doors"][j], []).append({"id": j, "dir": "out"})
    for i in result["order"]:
        d = result["doors"][i]
        doors.setdefault(d, [])
        doors[d].append(i)
    door_st, psx = _initial_doors(rng, doors)
    for d in open_doors:
        if d in door_st:
            door_st[d].update(state="open", until=None, loader=True)
            door_st[d].pop("open_at", None)
            door_st[d].pop("after_side", None)
            psx[d] = "open"
        elif d in DOOR_NAMES:
            psx[d] = "closed"
    st = {"phase": "opening", "t": 0.0, "wall": now, "speed": speed if speed in SPEEDS else 1, "mode": _mode(result),
          "doors": door_st,
          "aboard": {}, "kg": {}, "missing": [], "offloaded": [], "late": {}, "lmc": [], "decision": None,
          "teams": DEFAULT_TEAMS, "securing": {},
          "psx_doors": psx, "finished_at": None}
    for ld in plan["loads"]:
        if ld.get("aboard") and ld["id"] in result.get("placed", {}):
            st["aboard"][ld["id"]] = True
            st["kg"][ld["id"]] = ld["kg"]
    return st


def already_loaded(ac, plan, result, now, rng, speed=1, teams=None):
    """A finished loading's state for a plan that was loaded before Flight Centre took over (Mats: the flight moved
    from another master sim, or only the approach and landing are flown): everything in the plan aboard, doors
    closed, at the planned weights -- only the unloading at the destination is left."""
    st = start(ac, plan, result, now, rng, speed)
    for d in st["doors"].values():
        d.update(state="closed", until=None, queue=[], job=None, loader=False)
        d.pop("open_at", None)
        d.pop("after_side", None)
    st.update(phase="done", finished_at=0.0, aboard={i: True for i in all_ids(result)},
              teams=teams if teams in TEAMS else DEFAULT_TEAMS, loaded_elsewhere=True,
              psx_doors=dict({d: "closed" for d in st["doors"]}, entry_1l="closed"))
    return st


def _cargo(st, items):
    return [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in st["aboard"]]


def _safe(ac, plan, st, items, extra_in=(), extra_out=()):
    """None if the aircraft is safe on the ground with what's aboard, plus/minus these, at the fuel loads that matter
    (every combination of the jobs under way finishing or not), else why not."""
    if st.get("strut"):
        return None                     # (a tail support strut is fitted: it can't tip)
    if st.get("unload"):
        fuels = _unload_fuels(ac, plan, st)
    else:
        fuels = sequence._fuels(ac, plan, st["mode"], False)
    if not st.get("unload") and st["mode"] == "after" and not any(d["queue"] or d["job"] for d in st["doors"].values()):
        fuels = sequence._fuels(ac, plan, "any", True)
    aboard = list(zip(st["aboard"], _cargo(st, items)))
    ins, outs = list(extra_in), [i for i in dict.fromkeys(extra_out) if i in st["aboard"]]
    # (psxhacks' fuzzing, 2026-11-28) the loads going out too: one still on its way out while another is already off
    # (two or three doors working at once) put the CG forward of the ground limit, unchecked
    for m in range(len(outs) + 1):
        for gone in itertools.combinations(outs, m):
            base = [c for i, c in aboard if i not in gone]
            for n in range(len(ins) + 1):
                for combo in itertools.combinations(ins, n):
                    cargo = base + [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in combo]
                    for f in fuels:
                        w, arm = balance.weigh(ac, cargo, f)
                        p = balance.ground_check(ac, w, arm, *_ground(plan, st))
                        if p:
                            return p
    return None


def _severity(ac, plan, st, cargo, fuels):
    """How far outside the ground limits, summed over these fuel loads (0: safe): nose gear kg short of the minimum
    (or past the tiedown), kg over its maximum, and the CG forward of the limit (1,000 per % MAC)."""
    tiedown, jack = _ground(plan, st)
    out = 0.0
    for f in fuels:
        w, arm = balance.weigh(ac, cargo, f)
        nose = balance.nose_gear_kg(ac, w, arm)
        if not jack:
            out += max(0.0, nose - ac.max_nose_kg) + 1000 * max(0.0, ac.fwd_ground_pct - ac.pct_mac(arm))
        out += max(0.0, -ac.tiedown_max - nose) if tiedown else max(0.0, ac.min_nose_share * w - nose)
    return out


def _better(ac, plan, st, items, i, direction):
    """Already unsafe now: would this job, done, leave the aircraft less unsafe (the jobs under way not counted)?"""
    if st.get("strut"):
        return False
    fuels = _unload_fuels(ac, plan, st) if st.get("unload") else sequence._fuels(ac, plan, st["mode"], False)
    now = list(zip(st["aboard"], _cargo(st, items)))
    base = [c for _, c in now]
    worse = _severity(ac, plan, st, base, fuels)
    if worse <= 0:
        return False
    after = [c for x, c in now if x != i] if direction == "out" else \
        base + [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"])]
    return _severity(ac, plan, st, after, fuels) < worse


def _in_the_way(ac, st, items, i, door, direction=None):
    """(psxhacks' fuzzing, 2026-11-28) what's aboard between this ULD and its door now -- the doors work their queues
    side by side, so one door's next may still be waiting behind a ULD another door hasn't got to yet (P15 came off by
    the side door past PIPE1, aboard in the doorway and due off by the nose door)."""
    p = sequence.path(ac, items[i], door)
    if not p:
        return []
    # (psxhacks' campaign, seed 92) one rolling in through another door counts at its place too: P01-2 came in by the
    # side door past PIPE1, still on its way in through the nose door to cells in P01-2's way
    moving = {d["job"]["id"]: n for n, d in st.get("doors", {}).items() if d.get("job") and d["job"]["dir"] == "in"}
    out = {j for j in set(st["aboard"]) | set(moving) if j != i and j in items and
           items[j]["deck"] == items[i]["deck"] and set(items[j]["cells"]) & p}
    # (seed 173) nor may its place be in the way of one still rolling in through another door: PIPE1 started in through
    # the nose door to PL while P03, rolling in from the side door, still had to pass PL
    mine = set(items[i]["cells"])
    out |= {j for j, n in moving.items() if j != i and j in items and n != door and
            items[j]["deck"] == items[i]["deck"] and mine & sequence.path(ac, items[j], n)}
    if direction == "in":
        # (psxhacks' campaign 16, seed 773) nor in the way of one due off next through another door: P12 was to come
        # off by the side door (found heavier in the paperwork) while it opened again, and the nose door rolled PIPE1
        # into the side doorway meanwhile -- P12 then waited for ever behind it
        for n, d in st.get("doors", {}).items():
            if n == door:
                continue
            lead = [d["job"]] if d.get("job") and d["job"]["dir"] == "out" else []
            for x in d.get("queue", []):
                if not (isinstance(x, dict) and x["dir"] == "out"):
                    break
                lead.append(x)
            out |= {x["id"] for x in lead if x["id"] != i and x["id"] in items and x["id"] in st["aboard"] and
                    items[x["id"]]["deck"] == items[i]["deck"] and mine & sequence.path(ac, items[x["id"]], n)}
    return sorted(out)


def _ground(plan, st):
    """(tiedown, jack) for the ground checks: the airport's nose wheel tiedown, or an unloading's support once in
    place (a temporary tiedown, a nose gear jack)."""
    sup = st.get("support") or {}
    ready = sup.get("ready", False)
    return (bool(plan["tiedown"]) or (ready and sup.get("kind") == "tiedown"), ready and sup.get("kind") == "jack")


def _under_way(st):
    """(loads coming in, loads going out) of the jobs under way."""
    ins, outs = [], []
    for d in st["doors"].values():
        j = d["job"]
        if j:
            (ins if j["dir"] == "in" else outs).append(j["id"])
    return ins, outs


def tick(ac, plan, result, st, now, rng, paused=False, psx_doors=None):
    """Moves the loading on to wall-clock `now`; returns [(kind, text)] -- kinds: "info", "door", "load", "hiccup",
    "lmc", "decision", "done", "crew" (also for the printer). psx_doors: when PSX moves the doors itself (frankenpush),
    what it reports ({door: "open"/"closed"/...}): a door then only counts as open or closed once PSX says so."""
    ev = []
    dt = max(0.0, now - st["wall"]) * st["speed"]
    st["wall"] = now
    st["_psx_doors"] = psx_doors
    if st["phase"] == "done" and not paused and inspection_busy(st):
        # loading done: only the crew's inspection and the ground crew's fixes go on
        st["t"] += dt
        _inspect_tick(result, st, {ld["id"]: ld for ld in plan["loads"]}, rng, ev)
        st["_ev_times"] = [st["t"]] * len(ev)
        return ev
    dec = st.get("decision")
    if dec and dec.get("kind") == "stuck" and not {"leave", "wait"} & set(dec.get("options", [])):
        st["decision"] = None               # (a stuck loading from before re-sequencing existed: look again)
    if paused or st["phase"] in ("done", "aborted"):
        return ev
    items = _items(result, plan)
    by = {ld["id"]: ld for ld in plan["loads"]}
    # move time on in steps, so a long tick still handles every event in order
    end = st["t"] + dt
    times = []                              # each event's simulated time (st["_ev_times"]: for real-time stamps)

    def mark():
        times.extend([st["t"]] * (len(ev) - len(times)))

    def start_jobs():
        # a question to the crew holds up only new ULDs (Mats): what's under way -- moves, tie-downs, doors, repairs,
        # late ULDs arriving -- goes on meanwhile; with "the loadmaster decides" it's answered at once
        nonlocal items, by
        if st["decision"] and st.get("auto"):
            ev.extend(auto_decide(ac, plan, result, st, rng))
            # (psxhacks' fuzzing, 2026-11-28) the answer may have added loads (extra pallets accepted) or moved them:
            # X1 was in the queues but not in this tick's items/by -- KeyError in the re-plan, every tick
            items, by = _items(result, plan), {ld["id"]: ld for ld in plan["loads"]}
        # (Mats) "Pause loading": no new ULD is started (nor staged); what's under way finishes, the doors stay open
        if not st["decision"] and not st.get("hold"):
            _start_jobs(ac, plan, result, st, items, by, rng, ev)
            if st["decision"] and st.get("auto"):
                ev.extend(auto_decide(ac, plan, result, st, rng))
                items, by = _items(result, plan), {ld["id"]: ld for ld in plan["loads"]}
    start_jobs()
    # (psxhacks' fuzzing, 2026-11-28) a door may be done now with nothing timed to come (an answer emptied its queue:
    # "leave it behind"): _step, and so the door closing, only runs at a timed event -- the loading never ended
    _maybe_close(st, rng, ev)
    mark()
    while st["phase"] not in ("done", "aborted"):
        nxt = _next_time(st)
        if nxt is None or nxt > end:
            st["t"] = end
            break
        st["t"] = max(st["t"], nxt)
        _step(ac, plan, result, st, items, by, rng, ev)
        if not st.get("unload"):
            _auto_inspect(st, rng, ev)
            if inspection_busy(st):
                _inspect_tick(result, st, by, rng, ev)
        mark()
        if st["phase"] == "done":
            break
        start_jobs()
        mark()
    st["_ev_times"] = times
    return ev


AUTO_WAIT_S = 1800                  # (the loadmaster decides) a delayed ULD is waited for if it's due within this


def auto_decide(ac, plan, result, st, rng):
    """(Mats: the crew went to make some food) the loadmaster's own choice for the pending question -- never an abort:
    a delayed ULD loaded last if a re-plan allows, else waited for if due soon, else left behind; a no-show the load
    can't do without waited for; a ULD that can't go on safely left behind."""
    dec = st.get("decision")
    if not dec:
        return []
    opts = dec.get("options", [])
    if dec["kind"] == "delayed":
        soon = (dec.get("eta") or 0) - st["t"] <= AUTO_WAIT_S
        choice = "last" if "last" in opts else ("wait" if soon or "leave" not in opts else "leave")
    elif dec["kind"] == "stuck":
        # (still stuck with the support in place: waiting changes nothing -- the loadmaster never aborts (Mats): the
        # question is left to the crew)
        choice = "leave" if "leave" in opts else (None if dec.get("after_support") else "wait")
    elif dec["kind"] == "heavy":
        choice = None if dec.get("arrival") else "takeoff"   # (unsafe at the destination without it: the crew's call)
    elif dec["kind"] == "overweight":
        choice = None if dec.get("arrival") else "leave"     # (unsafe at the destination without it: the crew's call)
    elif dec["kind"] == "extra":
        choice = "decline" if dec["offer"]["rehandle"] else "accept"      # (no delay for them)
    elif dec["kind"] == "fuel":
        choice = "continue" if "continue" in opts else "fuel_back"
    else:
        choice = "wait" if "wait" in opts else None
    if choice is None:
        return []
    words = {"last": "LOAD IT LAST", "wait": "WAIT FOR IT", "leave": "LEAVE IT BEHIND", "takeoff": "TAKE IT OFF",
             "accept": "ACCEPT THEM", "decline": "DECLINE THEM", "continue": "CONTINUE WITH THE NEW FUEL",
             "fuel_back": "THE OLD PLANNED FUEL BACK", "abort": "ABORT (STILL NOT SAFE WITH THE SUPPORT IN PLACE)"}.get(
                 choice, choice.upper())
    lm = CREWS.get(st.get("crew"), CREWS["normal"])["lm"]
    trace(st, "loadmaster_decided", kind=dec["kind"], about=dec["id"], choice=choice, options=opts)
    return [("info", "LOADMASTER DECIDED (%s): %s -- %s" % (lm, dec["id"], words))] + \
        decide(ac, plan, result, st, choice, rng)


def _next_time(st):
    ts = []
    for d in st["doors"].values():
        if d.get("until") is not None:
            ts.append(d["until"])
        if d.get("open_at") is not None:
            ts.append(d["open_at"])
        if d["job"] and d["job"].get("until") is not None:
            ts.append(d["job"]["until"])
    for t in st["late"].values():
        ts.append(t)
    for x in st.get("securing", {}).values():
        if x["until"] is not None:
            ts.append(x["until"])
    for x in st.get("untying", {}).values():
        ts.append(x["until"])
    for d in st["doors"].values():
        if d.get("broken"):
            ts.append(d["broken"]["until"])
    ts += list(st.get("holds", {}).values())
    ts += [at for at, _ in st.get("paperwork", {}).values()]
    sup = st.get("support")
    if sup and not sup.get("ready"):
        ts.append(sup["until"])             # (psxhacks' campaign, seed 51: a tiedown never got "in place" otherwise)
    if st.get("side_started") and any(d.get("after_side") for d in st["doors"].values()):
        ts.append(st["t"])                  # (psxhacks' campaign, seed 64: the nose door waited for a _step that never
                                            # came -- every door blocked, nothing timed)
    ins = st.get("inspection") or {}
    if ins.get("state") == "inspecting" and ins.get("until") is not None:
        ts.append(ins["until"])
    ts += [f["until"] for f in ins.get("findings", []) if f.get("state") == "fixing" and f.get("until") is not None]
    return min(ts) if ts else None


def _limit_issue(ac, result, by, i, kg):
    """(psxhacks' campaign, seed 6) a ULD found heavier: over its position's limit (or its ULD's rating) where it
    stands? -- it was flown at CR with 5,590 kg where the limit is 4,808."""
    rating = ac.ulds.get(by[i]["uld"], {}).get("max_kg")
    if rating and kg > rating:
        return "OVER ITS ULD'S MAXIMUM GROSS WEIGHT (%s KG)" % "{:,}".format(rating)
    names = result["placed"][i]["positions"]
    for x in names:
        if kg / len(names) > ac.positions[x].max_kg + 0.5:
            return "OVER THE LIMIT OF POSITION %s (%s KG)" % (x, "{:,}".format(ac.positions[x].max_kg))
    return None


def _paperwork(ac, plan, result, st, items, by, ev):
    """Paperwork checks due now: a ULD aboard is heavier than declared -- an LMC; if that makes the aircraft unsafe on
    the ground or over the MZFW, the crew is asked: take it off again, or abort."""
    t = st["t"]
    for i, (at, kg) in list(st.get("paperwork", {}).items()):
        if at > t:
            continue
        del st["paperwork"][i]
        if i not in st["aboard"]:
            continue
        old = st["kg"].get(i, by[i]["kg"])
        st["kg"][i] = kg
        st["lmc"].append({"id": i, "kg": kg - old, "why": "WEIGHT (PAPERWORK)"})
        trace(st, "paperwork", id=i, old=old, new=kg)
        ev.append(("lmc", "LOAD CONTROL: PAPERWORK CHECK -- %s WEIGHS %s KG, NOT %s AS DECLARED (LMC %+d KG)" % (
            i, "{:,}".format(kg), "{:,}".format(old), kg - old)))
        ins, outs = _under_way(st)
        # (psxhacks' campaign, seed 29) with what's on its way in or out too: SARC1 still rolling in, P02-2 found 830 kg
        # heavier at SR looked safe -- and once SARC1 was in, the nose gear was under its minimum for half an hour
        p = _limit_issue(ac, result, by, i, kg) or _safe(ac, plan, st, items, extra_in=ins, extra_out=outs)
        if not p and weights(ac, plan, result, st)["zfw_kg"] > ac.mzfw:
            p = "ZFW OVER THE MAXIMUM"
        if p and not st["decision"]:
            arr = _arrival_issue(ac, plan, result, st, by, i)     # (seed 153: taken off, the arrival was unsafe)
            st["decision"] = {"kind": "heavy", "id": i, "why": p, "arrival": arr,
                              "text": "%s IS HEAVIER THAN DECLARED, AND NOW %s. %sTAKE IT OFF AGAIN, OR ABORT?" % (
                                  i, p, ("WITHOUT IT THE AIRCRAFT WOULD NOT BE SAFE ON THE GROUND AT ITS DESTINATION "
                                         "(%s). " % arr) if arr else ""),
                              "options": ["takeoff", "abort"]}
            ev.append(("decision", st["decision"]["text"]))


def _step(ac, plan, result, st, items, by, rng, ev):
    t = st["t"]
    sup = st.get("support")
    if sup and not sup.get("ready") and not st.get("unload") and t >= sup["until"]:
        sup["ready"] = True                 # (unloading: _untie sees to it)
        ev.append(("info", "%s IS IN PLACE: LOADING GOES ON" % SUPPORT_NAMES[sup["kind"]][2:]))
    if st.get("paperwork") and not st.get("unload"):
        _paperwork(ac, plan, result, st, items, by, ev)
    for i, at in list(st["late"].items()):
        if at <= t:
            del st["late"][i]
            ev.append(("hiccup", "%s HAS ARRIVED AT THE AIRCRAFT" % i))
    side = st["doors"].get("side")
    for name, d in st["doors"].items():
        if d.get("after_side") and (st.get("side_started") or (side and side["state"] == "open" and side["loader"]
                                                             and not side["queue"])):
            d["after_side"] = False                 # (the main deck door is working: now the nose door)
            d["open_at"] = t + _u(rng, WALK_TO_NOSE_S)
        if d["state"] == "closed" and d.get("open_at") is not None and d["open_at"] <= t:
            d["open_at"] = None
            d["state"], d["until"] = "opening", t + _u(rng, OPEN_S[name])
            st["psx_doors"][name] = "opening"
            ev.append(("door", "LOADMASTER AT THE %s: OPENING IT" % DOOR_NAMES[name]))
            continue
        if d.get("until") is not None and d["until"] <= t:
            psx = (st.get("_psx_doors") or {}).get(name) if st.get("_psx_doors") is not None else None
            if st.get("_psx_doors") is not None and d["state"] in ("opening", "closing") and \
                    psx != ("open" if d["state"] == "opening" else "closed"):
                d["until"] = t + 5                      # (PSX hasn't got there yet: look again shortly)
                if not d.get("psx_wait"):
                    d["psx_wait"] = True
                    ev.append(("door", "WAITING FOR PSX: %s %s" % (DOOR_NAMES[name], "OPENING" if d["state"] ==
                                                                   "opening" else "CLOSING")))
                continue
            d["psx_wait"] = False
            d["until"] = None
            if d["state"] == "opening":
                d["state"], d["until"] = "open", t + _u(rng, LOADER_S[name])
                st["psx_doors"][name] = "open"
                ev.append(("door", "%s OPEN" % DOOR_NAMES[name]))
            elif d["state"] == "open" and not d["loader"]:
                d["loader"] = True
                ev.append(("door", "LOADER IN POSITION AT THE %s" % DOOR_NAMES[name]))
            elif d["state"] == "closing":
                d["state"] = "closed"
                st["psx_doors"][name] = "closed"
                ev.append(("door", "%s CLOSED" % DOOR_NAMES[name]))
        b = d.get("broken")
        if b and b["until"] <= t:
            d["broken"] = None
            ev.append(("hiccup", ("REPLACEMENT LOADER IN POSITION AT THE %s" if b.get("replacement") else
                                  "LOADER AT THE %s REPAIRED") % DOOR_NAMES[name]))
        j = d["job"]
        if j and j.get("until") is not None and j["until"] <= t:
            i = j["id"]
            if j["dir"] == "in":
                # in position: the door is free for the next ULD, a tie-down team secures this one meanwhile
                d["job"] = None
                st["aboard"][i] = True
                st.setdefault("securing", {})[i] = {"group": _group(name), "door": name, "until": None}
                w = weights(ac, plan, result, st)
                trace(st, "in_position", id=i, door=name, at="+".join(result["placed"][i]["positions"]),
                      zfw=w["zfw_kg"], zfw_pct=w["zfw_pct"], aboard=len(st["aboard"]))
                # (not while unloading: a rehandled ULD going back in -- nobody answers an offer there)
                if not st.get("unload") and not st.get("extra_asked") and not st["decision"] and \
                        rng.random() < _odds(st, "EXTRA"):
                    _ask_extra(ac, plan, result, st, items, by, rng, ev)
                if not st.get("unload") and i not in st.get("paperwork", {}) and \
                        not any(x["id"] == i and x["why"] == "WEIGHT (PAPERWORK)" for x in st["lmc"]) and \
                        rng.random() < _odds(st, "PAPERWORK"):        # (once per ULD: not again when rehandled)
                    # (Mats) someone checks the paperwork later: it's heavier than declared
                    kg0 = st["kg"].get(i, by[i]["kg"])
                    st.setdefault("paperwork", {})[i] = [t + _u(rng, PAPERWORK_S),
                                                         int(round(kg0 * (1 + rng.uniform(0.05, 0.25)) / 10) * 10)]
                extra = by[i]["uld"] == "OUT" or by[i]["code"] in ("RMD", "HEA", "MACH")
                ev.append(("load", "%s IN POSITION AT %s, %s" % (i, "+".join(result["placed"][i]["positions"]),
                                                                "EXTRA TIE-DOWNS" if extra else "SECURING")))
            elif j["stage"] == "untie":
                j["stage"], j["until"], j["since"] = "move", t + move_s(by[i], items[i]["deck"], rng) * _pace(st), t
            elif st.get("unload") and j.get("final"):   # (unloading: off the aircraft and handed over)
                d["job"] = None
                st["aboard"].pop(i, None)
                w = weights(ac, plan, result, st)
                trace(st, "off", id=i, door=name, zfw=w["zfw_kg"], zfw_pct=w["zfw_pct"], aboard=len(st["aboard"]))
                st["untied"].pop(i, None)
                st["off"].append({"id": i, "door": name, "t": t})
                ev.append(("load", "%s OFF THROUGH THE %s (%s KG)" % (i, DOOR_NAMES[name], "{:,}".format(
                    st["kg"].get(i, by[i]["kg"])))))
                if rng.random() < _odds(st, "DAMAGE"):
                    what = rng.choice(DAMAGES)
                    st["damage"].append({"id": i, "text": what})
                    ev.append(("hiccup", "%s: %s -- NOTED ON THE UNLOADING REPORT" % (i, what)))
            else:                                       # (out, rolled off the aircraft)
                d["job"] = None
                st["aboard"].pop(i, None)
                if j.get("final"):
                    st["offloaded"].append(i)
                    st["lmc"].append({"id": i, "kg": -st["kg"].get(i, by[i]["kg"]), "why": "OFFLOADED"})
                    ev.append(("lmc", "%s OFFLOADED (LMC -%s KG)" % (i, "{:,}".format(st["kg"].get(i, by[i]["kg"])))))
                else:
                    st.get("untied", {}).pop(i, None)
                    ev.append(("load", "%s OFF (IN THE WAY), GOES BACK IN LATER" % i))
    if st.get("unload"):
        _untie_done(st, by, rng, ev)
    _secure(st, by, result, rng, ev)
    _maybe_close(st, rng, ev)


def _secure(st, by, result, rng, ev):
    """Tie-down teams: finished ones done, free teams start on the next load waiting to be secured."""
    t = st["t"]
    sec = st.setdefault("securing", {})
    for i, x in list(sec.items()):
        if x["until"] is not None and x["until"] <= t:
            del sec[i]
            ev.append(("load", "%s LOADED AT %s (%s KG), SECURED" % (i, "+".join(result["placed"][i]["positions"]),
                                                                    "{:,}".format(st["kg"].get(i, by[i]["kg"])))))
    for i, x in sec.items():
        if x["until"] is None:
            busy = sum(1 for y in sec.values() if y["group"] == x["group"] and y["until"] is not None)
            if busy < _teams(st, x["group"]):
                x["until"] = t + secure_s(by[i], rng) * _pace(st)


def _door_idle(st, name, d):
    """Tell whether an open door has nothing more to do: its loader in place, nothing queued, moving or secured."""
    return d["state"] == "open" and d["loader"] and not d["queue"] and not d["job"] and not d.get("next") and \
        not st["late"] and not st["decision"] and not any(x["door"] == name for x in st.get("securing", {}).values())


def _maybe_close(st, rng, ev):
    """Close the doors that are done; the loading or unloading is done once every door is.

    (Mats) unloading with the next leg loaded straight after: the doors in st["keep_open"] stay open, loader in place,
    for it."""
    keep = set(st.get("keep_open") or ()) if st.get("unload") else set()
    for name, d in st["doors"].items():
        if d["state"] == "closed" and d["queue"] and d.get("open_at") is None and not d.get("after_side"):
            # (psxhacks' fuzzing, 2026-11-28) something for a door already closed -- a late ULD re-planned to it --:
            # the loadmaster has it opened again (it closed with P11 in its queue and the loading never ended)
            d["open_at"] = st["t"]
            ev.append(("door", "%s TO BE OPENED AGAIN FOR %s" % (DOOR_NAMES[name], ", ".join(
                (x["id"] if isinstance(x, dict) else x) for x in d["queue"]))))
        if name not in keep and _door_idle(st, name, d):
            d["state"], d["until"], d["loader"] = "closing", st["t"] + _u(rng, CLOSE_S[name]) + 60, False
            st["psx_doors"][name] = "closing"
            ev.append(("door", "LOADER CLEAR, %s CLOSING" % DOOR_NAMES[name]))
    if all((d["state"] == "closed" and not d["queue"] and d.get("open_at") is None and not d.get("after_side")) or
           (name in keep and _door_idle(st, name, d)) for name, d in st["doors"].items()) and st["phase"] != "done":
        st["phase"], st["finished_at"] = "done", st["t"]
        # every cargo door closed at the end, also those this load didn't use but were open (stack test, 2026-11-24)
        kept = [name for name, d in st["doors"].items() if name in keep and d["state"] == "open"]
        for name in DOOR_NAMES:
            if name not in kept:
                st["psx_doors"][name] = "closed"
        st["kept_open"] = kept
        doors = ("ALL CARGO DOORS CLOSED" if not kept else
                 "LEFT OPEN FOR THE NEXT LOADING: " + ", ".join(DOOR_NAMES[d] for d in kept))
        ev.append(("done", ("UNLOADING AT %s COMPLETE, %s" % (st["stop"], doors) if st.get("stop") else
                            "UNLOADING COMPLETE, " + doors) if st.get("unload") else
                   "LOADING COMPLETE, ALL CARGO DOORS CLOSED"))


def _start_jobs(ac, plan, result, st, items, by, rng, ev):
    """Each idle door with its loader in place starts its next load, if safe."""
    if st["phase"] == "opening" and any(d["loader"] for d in st["doors"].values()):
        st["phase"] = "loading"
    if st.get("unload"):
        _untie(st, by, rng, ev)
    blocked = []
    rank = model.stop_rank(plan) if not st.get("unload") else {}
    for name, d in st["doors"].items():
        if d["state"] != "open" or not d["loader"]:
            continue
        if d["job"]:
            _stage_next(ac, plan, result, st, items, by, rng, ev, name, d, rank)
            if st["decision"]:
                return
            continue
        staged = d.pop("next", None)
        if not d["queue"] and not staged:
            continue
        nxt = staged["id"] if staged else d["queue"][0]
        i, direction = (nxt["id"], nxt["dir"]) if isinstance(nxt, dict) else (nxt, "in")
        if staged:
            pass                                # (looked at already, waiting at the door on the loader)
        elif direction == "in" and isinstance(nxt, dict) and (i in st["aboard"] or i in st["missing"] or
                                                              i in st["offloaded"]):
            d["queue"].pop(0)               # (a "back in" for a ULD that's aboard already, or left behind: nothing to do)
            continue
        elif direction == "in" and i in st["late"]:
            continue
        elif direction == "in" and _later_first(st, rank, name, i):
            continue                    # (multi-stop: cargo for later stops still to come at another door goes in first)
        elif st.get("unload") and direction == "out" and i not in st["untied"]:
            continue                                # (unloading: its tie-downs aren't off yet)
        elif direction == "in" and i not in st["aboard"] and i not in st["kg"] and not _arrived(st, i):
            # first look at it: hiccups decided as it reaches the door
            if rng.random() < _odds(st, "NO_SHOW") and not st.get("late_once", {}).get(i):
                _no_show(ac, plan, result, st, items, by, rng, ev, i)
                return
            if _weigh_in(ac, plan, result, st, by, rng, ev, i):
                return                              # (too heavy for its place: the crew is asked)
        ins, outs = _under_way(st)
        way = _in_the_way(ac, st, items, i, name, direction)
        p = ("%s IN THE WAY" % " ".join(way)) if way else \
            _safe(ac, plan, st, items, extra_in=ins + ([i] if direction == "in" else []),
                  extra_out=outs + ([i] if direction == "out" else []))
        if p and not way and _better(ac, plan, st, items, i, direction):
            # (psxhacks' fuzzing, 2026-11-28) already unsafe (a ULD found heavier in the paperwork): every job was
            # blocked, the fix too -- one that leaves the aircraft less unsafe goes ahead
            _trace_once(st, name, "unsafe_but_better", id=i, door=name, dir=direction, why=p)
            p = None
        if p:
            if staged:
                d["queue"].insert(0, i)         # (it can't go in safely now: back in the queue, the usual way)
            blocked.append((name, i, p))
            _trace_once(st, name, "blocked", id=i, door=name, why=p, in_=ins, out=outs, aboard=len(st["aboard"]))
            continue
        if direction == "in":
            g = _group(name)
            backlog = sum(1 for x in st.get("securing", {}).values() if x["group"] == g)
            if backlog > _teams(st, g):
                if staged:
                    d["next"] = staged          # (still waiting at the door on the loader)
                _trace_once(st, name, "teams_busy", id=i, door=name, securing=sorted(st.get("securing", {})),
                            teams=_teams(st, g))
                continue                            # (every team busy and one waiting: no more unsecured ULDs yet)
        if not staged:
            d["queue"].pop(0)
        dur = move_s(by[i], items[i]["deck"], rng) * _pace(st)
        head = 0.0                              # (a staged ULD is at the door already: that part of its move is done)
        if staged:
            dur = staged["full"]
            t0 = max(st["t"], staged["ready_at"])
            head = INSIDE_AT.get(name, INSIDE_AT_LOWER) * dur - (t0 - st["t"])
        extra = ""
        if items[i]["deck"] == "main" and rng.random() < _odds(st, "STUCK"):
            dur += rng.uniform(300, 900)
            extra = " -- STUCK IN THE DOOR, IT WILL TAKE A WHILE"
        broken = None
        wait = 0.0                              # (before it starts moving)
        if name == "nose" and st["kg"].get(i, by[i]["kg"]) > NOSE_JACK_KG and not st.get("nose_jack"):
            # (Boeing's WBM) a nose gear jack snugged up under the axle jack point before a load over 50,000 lb
            st["nose_jack"] = True
            wait = _u(rng, NOSE_JACK_S)
            dur += wait
            extra = " -- FIRST A NOSE GEAR JACK IS POSITIONED UNDER THE AXLE (OVER 50,000 LB)"
        if rng.random() < _odds(st, "LOADER_BREAKS"):
            repair = rng.uniform(*REPAIR_S)
            dur += repair
            broken = {"since": st["t"], "until": st["t"] + repair, "replacement": False}
            extra = " -- THE LOADER HAS BROKEN DOWN, A MECHANIC IS ON THE WAY (ABOUT %d MIN)" % round(repair / 60)
        if direction == "out" and not st.get("unload"):   # (untied first, at its position; then rolled out)
            st.get("securing", {}).pop(i, None)
            dur = secure_s(by[i], rng) * 0.5 * _pace(st)
        unload_move = direction == "out" and st.get("unload")
        d["job"] = {"id": i, "dir": direction, "stage": "move" if direction == "in" or unload_move else "untie",
                    "until": st["t"] + dur - head, "since": st["t"] + wait - head,
                    "final": isinstance(nxt, dict) and nxt.get("final", False)}
        d["broken"] = broken
        if name == "side":
            st["side_started"] = True       # (now the loadmaster can go forward to the nose door)
        trace(st, "job", id=i, door=name, dir=direction, staged=bool(staged), dur=round(dur), since=round(d["job"]["since"], 1),
              until=round(d["job"]["until"], 1), hiccup=extra.strip(" -") or None, aboard=len(st["aboard"]),
              kg=st["kg"].get(i, by[i]["kg"]), arm=items[i]["arm"])
        st.setdefault("_tr_last", {}).pop(name, None)
        ev.append(("load" if not extra else "hiccup", "%s %s %s%s" % (
            i, "COMING IN THROUGH THE" if direction == "in" else "COMING OUT THROUGH THE", DOOR_NAMES[name], extra)))
    side = st["doors"].get("side")
    if any(b[0] == "side" for b in blocked) and side and not side["job"] and not st.get("side_started") and \
            any(d.get("after_side") for d in st["doors"].values()):
        # (psxhacks' fuzzing) the main deck door's next ULD can't go: the loadmaster goes on to the nose door rather
        # than wait there for ever (forward cargo may be what makes it safe)
        st["side_started"] = True
    preparing = any(d["queue"] and (d["state"] != "open" or not d["loader"]) for d in st["doors"].values())
    if blocked and not preparing and not any(d["job"] for d in st["doors"].values()) and not st["late"]:
        name, i, p = blocked[0]
        # the doors work in parallel, so the loading drifts from the planned order: first re-sequence what's left from
        # what's aboard now, as a loadmaster would (Mats: CAR3 "nose gear overloaded" froze a loading) -- once per state
        sig = sorted(st["aboard"])
        rest = _rest(st, None)
        heads = [d["queue"][:1] for d in st["doors"].values()]
        if st.get("_reseq") != sig and rest and _replan(ac, plan, result, st, items, rest) and \
                [d["queue"][:1] for d in st["doors"].values()] != heads:
            st["_reseq"] = sig                  # (once per state: a new order that changes what goes next)
            trace(st, "resequenced", stuck=i, why=p, heads_before=heads,
                  queues={n: [x if not isinstance(x, dict) else x["id"] + ":" + x["dir"] for x in dd["queue"]]
                          for n, dd in st["doors"].items()})
            ev.append(("hiccup", "%s CAN'T GO NEXT (%s): THE REST OF THE LOAD RE-SEQUENCED" % (i, p)))
            st.setdefault("replans", []).append("RE-SEQUENCED DURING LOADING (%s COULDN'T GO NEXT)" % i)
            return
        st["_reseq"] = sig
        if st.get("support") and not st["support"].get("ready"):
            return                              # (the support is on its way: nothing to ask until it's in place)
        trace(st, "stuck", id=i, why=p, blocked=[list(b) for b in blocked], aboard=sorted(st["aboard"]))
        if st.get("unload"):
            # (psxhacks' fuzzing, seed 82) unloading: "leave it behind / offload" means nothing here (it asked for
            # ever) -- as at the start, the ground crew arranges a nose gear jack (too far forward) or a temporary
            # nose wheel tiedown (too far aft), once; still stuck after that: wait (look again) or abort
            kind = "jack" if "FORWARD" in p or "NOSE GEAR OVERLOADED" in p else "tiedown"
            if not st.get("support") and not (kind == "tiedown" and plan["tiedown"]):
                dur = _u(rng, NOSE_JACK_S if kind == "jack" else TEMP_TIEDOWN_S)
                text = "%s CAN'T COME OFF SAFELY NOW (%s): FIRST %s IS ARRANGED (ABOUT %d MIN), THEN UNLOADING GOES ON" % (
                    i, p, SUPPORT_NAMES[kind], round(dur / 60))
                st["support"] = {"kind": kind, "until": st["t"] + dur, "ready": False, "why": p, "text": text}
                trace(st, "support", kind=kind, why=p, until=round(st["t"] + dur, 1))
                ev.append(("hiccup", text))
                return
            st["decision"] = {"kind": "stuck", "id": i, "why": p,
                              "after_support": bool((st.get("support") or {}).get("ready")) or bool(
                                  kind == "tiedown" and plan["tiedown"]),
                              "text": "UNLOADING CAN'T GO ON SAFELY: %s NEXT WOULD GIVE %s -- AND NO OTHER ORDER WORKS. "
                                      "WAIT (THE GROUND CREW LOOKS AGAIN) OR ABORT?" % (i, p),
                              "options": ["wait", "abort"]}
            ev.append(("decision", st["decision"]["text"]))
            return
        head = st["doors"][name]["queue"][:1]
        way = _in_the_way(ac, st, items, i, name) if i in st["aboard"] else []
        if way and _rehandle_way(ac, st, items, name, way):
            ev.append(("hiccup", "TAKING %s OFF: %s IN THE WAY -- %s COME%s OFF FIRST AND GO%s BACK IN AFTERWARDS" % (
                i, " ".join(way), " ".join(way), "S" if len(way) == 1 else "", "ES" if len(way) == 1 else "")))
            trace(st, "rehandle_way", id=i, door=name, way=way)
            return
        if (head and isinstance(head[0], dict) and head[0].get("dir") == "out") or i in st["aboard"]:
            # (psxhacks' campaign, seed 419) a ULD coming off (rehandled out of the way, or offloaded): "leave it
            # behind" did nothing for it and the question came back at once, for ever
            kind = "jack" if "FORWARD" in p or "NOSE GEAR OVERLOADED" in p else "tiedown"
            if not way and ("TAIL TIP" in p or "FORWARD" in p or "NOSE GEAR OVERLOADED" in p):
                if not st.get("support") and not (kind == "tiedown" and plan["tiedown"]):
                    # (psxhacks' campaign, seeds 51/38) as when unloading: a nose gear jack or a temporary nose wheel
                    # tiedown first -- waiting changed nothing, and it asked for ever
                    dur = _u(rng, NOSE_JACK_S if kind == "jack" else TEMP_TIEDOWN_S)
                    text = "%s CAN'T COME OFF SAFELY NOW (%s): FIRST %s IS ARRANGED (ABOUT %d MIN), THEN LOADING GOES ON" % (
                        i, p, SUPPORT_NAMES[kind], round(dur / 60))
                    st["support"] = {"kind": kind, "until": st["t"] + dur, "ready": False, "why": p, "text": text}
                    trace(st, "support", kind=kind, why=p, until=round(st["t"] + dur, 1))
                    ev.append(("hiccup", text))
                    return
            st["decision"] = {"kind": "stuck", "id": i, "why": p,
                              "after_support": bool((st.get("support") or {}).get("ready")) or bool(
                                  "TAIL TIP" in p and plan["tiedown"]),
                              "text": "LOADING CAN'T GO ON SAFELY: TAKING %s OFF NEXT WOULD GIVE %s -- AND NO OTHER "
                                      "ORDER WORKS. WAIT (THE GROUND CREW LOOKS AGAIN), OFFLOAD SOMETHING (CHOOSE IN "
                                      "THE OFFLOAD LIST) OR ABORT?" % (i, p),
                              "options": ["wait", "offload", "abort"]}
            ev.append(("decision", st["decision"]["text"]))
            return
        st["decision"] = {"kind": "stuck", "id": i, "why": p,
                          "text": "LOADING CAN'T GO ON SAFELY: %s NEXT WOULD GIVE %s -- AND NO OTHER ORDER WORKS. "
                                  "LEAVE IT BEHIND, OFFLOAD SOMETHING (CHOOSE IN THE OFFLOAD LIST) OR ABORT?" % (i, p),
                          "options": ["leave", "offload", "abort"]}
        ev.append(("decision", st["decision"]["text"]))


def _extra_offer(ac, plan, result, st, items, rng):
    """(Mats) 1-2 extra pallets Load Control could ask the crew to take -- never anything impossible: free positions
    (nothing still to be loaded in their way; ULDs aboard in the way come off and go back in), within the MZFW and the
    ZFW CG limits, safe on the ground at any fuel. {loads, places, rehandle} or None."""
    from frankencargo.engine import fit
    used = set()
    for i, c in result["placed"].items():
        if i not in st["missing"] and i not in st["offloaded"]:
            used |= {tuple(x) for x in c["cells"]}
    pending = {i for i in result["placed"] if i not in st["aboard"] and i not in st["missing"] and i not in st["offloaded"]}
    pending_cells = {tuple(x) for i in pending for x in result["placed"][i]["cells"]}
    aboard_cells = {tuple(x): i for i in st["aboard"] for x in result["placed"][i]["cells"]}
    n = rng.choice((1, 1, 2))
    ids = []
    k = 1
    while len(ids) < n:
        if "X%d" % k not in by_ids(plan):
            ids.append("X%d" % k)
        k += 1
    goods = rng.choice((("GEN", "Express freight"), ("GEN", "Spare parts (AOG)"), ("TEXT", "Garments"),
                        ("GEN", "Electronics")))
    loads, places, rehandle = [], {}, set()
    for i in ids:
        ld = model.clean_load(ac, {"id": i, "uld": "PMC", "kg": rng.randrange(1500, 4200, 10), "h": 96,
                                   "code": goods[0], "desc": goods[1] + " (last minute)"})
        best = None
        for c in fit.candidates(ac, ld):
            cells = {tuple(x) for x in c["cells"]}
            if c["deck"] != "main" or cells & used:
                continue
            for door in [d for d in c["doors"] if d in ("side", "nose")]:
                p = sequence.path(ac, {"cells": list(cells)}, door)
                if p & pending_cells:
                    continue                    # (something still to be loaded would be in its way)
                blockers = {aboard_cells[x] for x in p if x in aboard_cells}
                score = (len(blockers), door != "side", c["arm"])
                if best is None or score < best[0]:
                    best = (score, c, door, blockers)
        if best is None:
            return None
        _, c, door, blockers = best
        used |= {tuple(x) for x in c["cells"]}
        loads.append(ld)
        places[i] = (c, door)
        rehandle |= blockers
    # the end state with them: within the limits, safe on the ground at any fuel
    cargo = [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in list(st["aboard"]) + sorted(pending)]
    cargo += [(ld["kg"], places[ld["id"]][0]["arm"]) for ld in loads]
    w, arm = balance.weigh(ac, cargo, 0)
    if balance.envelope_check(ac, "zfw", w, arm):
        return None
    for f in balance.fuel_breakpoints(ac, plan["fuel_remaining"], plan["fuel_planned"]):
        fw, farm = balance.weigh(ac, cargo, f)
        if balance.ground_check(ac, fw, farm, plan["tiedown"]):
            return None
    return {"loads": loads, "places": places, "rehandle": sorted(rehandle)}


def by_ids(plan):
    return {ld["id"] for ld in plan["loads"]}


def _ask_extra(ac, plan, result, st, items, by, rng, ev):
    st["extra_asked"] = True
    offer = _extra_offer(ac, plan, result, st, items, rng)
    trace(st, "extra_offer", offer=None if not offer else {
        "loads": [(ld["id"], ld["kg"]) for ld in offer["loads"]],
        "at": {i: (c["positions"], d) for i, (c, d) in offer["places"].items()}, "rehandle": offer["rehandle"]})
    if not offer:
        return
    kg = sum(ld["kg"] for ld in offer["loads"])
    where = ", ".join("+".join(offer["places"][ld["id"]][0]["positions"]) for ld in offer["loads"])
    text = "LOAD CONTROL: CAN YOU TAKE %d MORE PALLET%s (%s KG) AT %s?%s THEY'RE ABOUT 5-15 MIN AWAY." % (
        len(offer["loads"]), "S" if len(offer["loads"]) > 1 else "", "{:,}".format(kg), where,
        (" %s WOULD HAVE TO COME OFF AND GO BACK IN." % ", ".join(offer["rehandle"])) if offer["rehandle"] else "")
    st["decision"] = {"kind": "extra", "id": offer["loads"][0]["id"], "text": text, "options": ["accept", "decline"],
                      "offer": {"loads": offer["loads"], "rehandle": offer["rehandle"],
                                "places": {i: {"c": _stored(c), "doors": c["doors"], "door": d}
                                           for i, (c, d) in offer["places"].items()}}}
    ev.append(("decision", text))


def restore_missing(ac, plan, result, st):
    """Loads the result places but the plan lacks -- extra pallets whose plan wasn't saved with the result (live plan
    24, 2026-11-27: it stopped the loader at every start) -- put back into the plan as PMCs with the weight their LMC
    or placement says. Returns their ids."""
    have = {ld["id"] for ld in plan.get("loads", [])}
    lmc = {x["id"]: x["kg"] for x in st.get("lmc") or [] if isinstance(x, dict) and "id" in x and "kg" in x}
    fixed = []
    for i, pl in sorted(((result or {}).get("placed") or {}).items()):
        if i in have:
            continue
        kg = lmc.get(i) or round(pl.get("per_pos_kg", 0) * max(1, len(pl.get("positions") or [])))
        plan.setdefault("loads", []).append(model.clean_load(ac, {"id": i, "uld": "PMC", "kg": kg, "h": 96,
                                                                  "code": "GEN", "desc": "Extra pallet (last minute)"}))
        fixed.append(i)
    return fixed


def _accept_extra(ac, plan, result, st, rng):
    """The extra pallets accepted: into the plan and the result, on their way to the ramp, last in their door's queue
    -- what's in their way off first and back in after them."""
    offer = st["decision"]["offer"]
    ev = []
    for ld in offer["loads"]:
        i = ld["id"]
        pl = offer["places"][i]
        plan["loads"].append(ld)
        result["placed"][i] = dict(pl["c"], doors=pl["doors"])
        result["doors"][i] = pl["door"]
        result.setdefault("order", []).append(i)
        st["late"][i] = st["t"] + _u(rng, EXTRA_ARRIVE_S)
        st.setdefault("late_once", {})[i] = True
        st["lmc"].append({"id": i, "kg": ld["kg"], "why": "EXTRA (LAST MINUTE)"})
    by_door = {}
    for ld in offer["loads"]:
        by_door.setdefault(offer["places"][ld["id"]]["door"], []).append(ld["id"])
    for door, ids in by_door.items():
        if door not in st["doors"]:             # (a door this loading hasn't used: the loadmaster goes and opens it)
            st["doors"][door] = {"state": "closed", "until": None, "queue": [], "job": None, "loader": False,
                                 "open_at": st["t"] + _u(rng, WALK_TO_SIDE_S)}
            st["psx_doors"][door] = "closed"
        d = st["doors"][door]
        blockers = [j for j in offer["rehandle"] if result["doors"].get(j) == door]
        # (psxhacks' campaign, seed 76) in the order they can come out: P07 at A2 went first with P18 at A1 in its way
        its = _items(result, plan)
        blockers = _way_out_order(ac, its, door, blockers, lambda j: len(sequence.path(ac, its[j], door)))
        d["queue"] += [{"id": j, "dir": "out"} for j in blockers] + list(ids) + \
            [{"id": j, "dir": "in"} for j in reversed(blockers)]
        if d["state"] in ("closed", "closing") and d.get("open_at") is None:
            d["state"], d["until"], d["loader"] = "opening", st["t"] + _u(rng, OPEN_S[door]), False
            st["psx_doors"][door] = "opening"
    st["phase"] = "loading" if st["phase"] == "done" else st["phase"]
    st["decision"], st["_result_changed"], st["_plan_changed"] = None, True, True
    ev.append(("lmc", "EXTRA PALLETS ACCEPTED: %s (LMC +%s KG)%s" % (
        ", ".join(ld["id"] for ld in offer["loads"]), "{:,}".format(sum(ld["kg"] for ld in offer["loads"])),
        ("; FIRST " + ", ".join(offer["rehandle"]) + " COME OFF AND GO BACK IN") if offer["rehandle"] else "")))
    return ev


def _later_first(st, rank, name, i):
    """(Multi-stop) cargo for later stops next at another door goes in before this one. Only another door's next ULD
    counts (psxhacks' fuzzing, 2026-11-28: looking at whole queues, two doors each waited for later-stop cargo behind
    the other's next one, and the loading stood still for ever, silently)."""
    if len(set(rank.values())) < 2:
        return False
    for other, od in st["doors"].items():
        if other == name:
            continue
        nx = (od.get("next") or {}).get("id") or (od["queue"][0] if od["queue"] else None)
        nx = nx["id"] if isinstance(nx, dict) else nx
        if nx is not None and nx not in st["late"] and rank.get(nx, 0) > rank.get(i, 0) and \
                od["state"] == "open" and od["loader"]:
            return True
    return False


def _stage_next(ac, plan, result, st, items, by, rng, ev, name, d, rank):
    """(Mats, after real loaders: two platforms, continuous cycles) while a ULD rolls in, the loader brings up the next
    one and holds it at the door: it goes in once the one before is in position -- one ULD moving inside at a time.
    Loading only; the first look at it (a no-show, a weight) happens here."""
    j = d["job"]
    if st.get("unload") or j["dir"] != "in" or j.get("stage") != "move" or d.get("next") or not d["queue"]:
        return
    nxt = d["queue"][0]
    if isinstance(nxt, dict) or nxt in st["late"] or _later_first(st, rank, name, nxt):
        return
    if j.get("since") is None or j["until"] <= j["since"] or \
            (st["t"] - j["since"]) / (j["until"] - j["since"]) < INSIDE_AT.get(name, INSIDE_AT_LOWER):
        return                                  # (the one before hasn't cleared the door yet)
    i = nxt
    if i not in st["aboard"] and i not in st["kg"] and not _arrived(st, i):
        if rng.random() < _odds(st, "NO_SHOW") and not st.get("late_once", {}).get(i):
            _no_show(ac, plan, result, st, items, by, rng, ev, i)
            return
        if _weigh_in(ac, plan, result, st, by, rng, ev, i):
            return                                  # (asked: it stays first in the queue, not on the loader)
    d["queue"].pop(0)
    full = move_s(by[i], items[i]["deck"], rng) * _pace(st)
    d["next"] = {"id": i, "full": full, "ready_at": st["t"] + INSIDE_AT.get(name, INSIDE_AT_LOWER) * full}
    trace(st, "staged", id=i, door=name, behind=j["id"], full=round(full), ready_at=round(d["next"]["ready_at"], 1))
    ev.append(("load", "%s ON THE LOADER, RAISED TO THE %s (%s STILL MOVING IN)" % (i, DOOR_NAMES[name], j["id"])))


def _arrival_issue(ac, plan, result, st, by, i):
    """(psxhacks' campaign, seed 153) what leaving i behind does at the destination: the cargo the loading will end
    with, without i, on the ground at any fuel up to the planned (the landing fuel isn't known) -- a problem only if
    the aircraft would have been safe with i. None if fine."""
    items = _items(result, plan)
    gone = set(st["missing"]) | set(st["offloaded"])
    final = [x for x in all_ids(result) if x not in gone]
    fuels = balance.fuel_breakpoints(ac, 0, plan["fuel_planned"])
    tiedown = bool(plan.get("tiedown"))

    def cargo(ids):
        return [(st["kg"].get(x, by[x]["kg"]), items[x]["arm"]) for x in ids if x in items]
    for f in fuels:                         # (at a fuel where it was safe with i, and isn't without)
        without = sequence._check(ac, cargo([x for x in final if x != i]), [f], tiedown)[1]
        if without and not sequence._check(ac, cargo(final), [f], tiedown)[1]:
            return "%s WITH %s KG FUEL" % (without, "{:,}".format(round(f)))
    return None


def _weigh_in(ac, plan, result, st, by, rng, ev, i):
    """(Mats) the ground crew's look at a ULD as it reaches the door: mostly heavier than the paperwork says, now and
    then -- an LMC. Too heavy for its place (its position's limit, its ULD's rating): the crew is asked, leave it
    behind or abort (psxhacks' campaign, seeds 35/153: SARC1 weighed 18,330 kg went to GL+HL anyway, 9,165 kg a
    position over the wing where the limit is 8,210 -- staged on the loader, the check was missed). True if asked."""
    if rng.random() >= _odds(st, "WEIGHT_OFF"):
        st["kg"][i] = st["kg"].get(i, by[i]["kg"])
        return False
    f = rng.uniform(0.05, 0.20) if rng.random() < 0.75 else -rng.uniform(0.03, 0.08)
    st["kg"][i] = int(round(by[i]["kg"] * (1 + f) / 10) * 10)
    diff = st["kg"][i] - by[i]["kg"]
    st["lmc"].append({"id": i, "kg": diff, "why": "WEIGHT"})
    ev.append(("lmc", "GROUND CREW: %s %s -- WEIGHED %s KG, NOT %s AS DECLARED (LMC %+d KG)" % (
        i, "LOOKS HEAVY" if diff > 0 else "SEEMS LIGHT", "{:,}".format(st["kg"][i]), "{:,}".format(by[i]["kg"]), diff)))
    over = _limit_issue(ac, result, by, i, st["kg"][i])
    if not over or st["decision"]:
        return False
    arr = _arrival_issue(ac, plan, result, st, by, i)
    st["decision"] = {"kind": "overweight", "id": i, "why": over, "arrival": arr,
                      "text": "%s WEIGHS %s KG: %s AT %s. %sLEAVE IT BEHIND, OR ABORT?" % (
                          i, "{:,}".format(st["kg"][i]), over, "+".join(result["placed"][i]["positions"]),
                          ("WITHOUT IT THE AIRCRAFT WOULD NOT BE SAFE ON THE GROUND AT ITS DESTINATION (%s). " % arr)
                          if arr else ""),
                      "options": ["leave", "abort"]}
    ev.append(("decision", st["decision"]["text"]))
    return True


def _drop_from_queues(st, i):
    """Takes every queue entry for this ULD away -- plain ones and jobs ({id, dir}: a rehandled one's "back in"),
    psxhacks' campaign, seed 478: left behind, its "back in" job stayed and the question came back for ever. True if
    any was there."""
    found = False
    for d in st["doors"].values():
        q = [x for x in d["queue"] if (x["id"] if isinstance(x, dict) else x) != i]
        found = found or len(q) != len(d["queue"])
        d["queue"] = q
    return found


def _arrived(st, i):
    return st.get("late_once", {}).get(i, False)


DELAYED_SHARE = 0.6              # of the ULDs not there when their turn comes: on their way (the rest: not coming)


def _rest(st, i):
    return [x for d in st["doors"].values() for x in d["queue"] if not isinstance(x, dict) and x != i]


def _order_for(ac, plan, result, st, items, rest):
    before = sequence.precedence(ac, [items[x] for x in rest], {x: result["doors"][x] for x in rest})
    order, why = sequence.find_order(ac, plan, [items[x] for x in rest], before, st["mode"], base=_cargo(st, items))
    if order is None:
        st["_why"] = why
    return order


def change_fuel(ac, plan, result, st, kg):
    """(Mats) the planned fuel changed during loading: the ULDs still to come re-ordered for the new fuel range (the
    order was only safe for the fuel the plan assumed); if no safe order is left, or the take-off weight/CG goes out of
    limits, the crew decides (decision "fuel": continue -- only when the order is safe --, the old fuel back, offload
    something, abort). Returns events."""
    kg = round(kg)
    old = plan["fuel_planned"]
    if kg == old:
        return []
    plan["fuel_planned"] = kg
    st["_plan_changed"] = st["_result_changed"] = True
    trace(st, "fuel_planned", old=old, new=kg)
    ev = [("info", "PLANNED FUEL CHANGED: %s -> %s KG" % (format(old, ","), format(kg, ",")))]
    return ev + _fuel_recheck(ac, plan, result, st, old)


def _fuel_recheck(ac, plan, result, st, old):
    ev = []
    items = _items(result, plan)
    rest = _rest(st, None)
    pending = [d["job"]["id"] for d in st["doors"].values() if d["job"] and d["job"].get("dir", "in") == "in"]
    pending += [d["next"]["id"] for d in st["doors"].values() if d.get("next")]
    base = _cargo(st, items) + [(items[i]["kg"], items[i]["arm"]) for i in pending
                                if i in items and i not in st["aboard"]]
    problems = []
    if rest:
        before = sequence.precedence(ac, [items[x] for x in rest], {x: result["doors"][x] for x in rest})
        order, why = sequence.find_order(ac, plan, [items[x] for x in rest], before, st["mode"], base=base)
        if order is None:
            problems.append("NO SAFE LOADING ORDER LEFT FOR THE ULDS STILL TO COME (%s)" % why)
        else:
            changed = order != rest
            _set_queues(st, result, order)
            ev.append(("info", "LOADING ORDER RECHECKED FOR THE NEW FUEL" + (": RE-SEQUENCED" if changed else ": UNCHANGED")))
            if changed:
                st.setdefault("replans", []).append("RE-SEQUENCED DURING LOADING (PLANNED FUEL CHANGED)")
    else:
        p = _safe(ac, plan, st, items)
        if p:
            problems.append(p)
    # the take-off weight and CG with everything still meant to go
    gone = set(st["missing"]) | set(st["offloaded"])
    cargo = [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in items if i not in gone]
    tw, ta = balance.weigh_psx(ac, cargo, plan["fuel_planned"])
    if result.get("final"):
        result["final"].update(tow_kg=round(tw), tow_pct=round(ac.pct_mac(ta), 2),
                               tow_limits=[round(x, 1) for x in balance.limits(ac, "tow", tw)])
    issues = sequence.fuel_issues(ac, plan, result)
    if plan.get("fuel_ok") == [plan.get("fuel_remaining") or 0, plan["fuel_planned"]]:
        issues = []                             # (the crew already continued with this fuel)
    st["decision"] = None if (st.get("decision") or {}).get("kind") == "fuel" else st.get("decision")
    if problems or issues:
        opts = ([] if problems else ["continue"]) + ["fuel_back"] + (["offload"] if problems else []) + ["abort"]
        text = "WITH %s KG PLANNED FUEL: %s. %s" % (
            format(plan["fuel_planned"], ","), "; ".join(problems + issues),
            ("CHANGE THE FUEL BACK (%s KG), OFFLOAD SOMETHING (CHOOSE IN THE OFFLOAD LIST) OR ABORT?" if problems else
             "CONTINUE ANYWAY, CHANGE THE FUEL BACK (%s KG) OR ABORT?") % format(old, ","))
        st["decision"] = {"kind": "fuel", "id": "FUEL", "old": old, "text": text, "options": opts}
        ev.append(("decision", text))
    return ev


def _set_queues(st, result, order):
    for x in order:                     # (a re-plan may use a door this loading hasn't: the loadmaster goes and opens it)
        if result["doors"][x] not in st["doors"]:
            st["doors"][result["doors"][x]] = {"state": "closed", "until": None, "queue": [], "job": None,
                                               "loader": False, "open_at": st["t"]}
            st["psx_doors"][result["doors"][x]] = "closed"
    for name, d in st["doors"].items():
        keep = [x for x in d["queue"] if isinstance(x, dict)]
        d["queue"] = keep + [x for x in order if result["doors"][x] == name]


def _stored(c):
    return {"positions": list(c["positions"]), "deck": c["deck"], "arm": round(c["arm"], 1),
            "per_pos_kg": round(c["per_pos_kg"]), "cells": [list(x) for x in c["cells"]]}


def _clear_door(ac, c, blocked, prefer=None):
    """The door a placement can be loaded (or unloaded) through with nothing of `blocked` (cells) in its path:
    `prefer` if clear, else the nearest clear one; None if none is clear."""
    from frankencargo.engine import fit
    ways = c.get("doors") or [] if c["deck"] == "main" else [c["deck"]]
    clear = [d for d in ways if not (sequence.path(ac, {"cells": [tuple(x) for x in c["cells"]]}, d) & blocked)]
    if prefer in clear:
        return prefer
    near = lambda d: min(x[1] for x in c["cells"]) if d == "nose" else fit.door_distance(ac, c)
    return min(clear, key=near) if clear else None


def _plan_last(ac, plan, result, st, items, by, i):
    """Can late ULD i be loaded last -- at its own position, or swapped with a not-yet-loaded ULD of the same shape
    nearer its door -- with nothing in its way then and every step safe? The re-plan (JSON), or None."""
    from frankencargo.engine import fit
    rest = _rest(st, i)
    gone = set(st["missing"]) | set(st["offloaded"])
    cur = result["placed"][i]
    cand_i = fit.candidates(ac, by[i])
    own = next((c for c in cand_i if sorted(c["positions"]) == sorted(cur["positions"])), None)
    options = [(None, dict(cur, doors=(own or {}).get("doors") or [result["doors"][i]]) if cur["deck"] == "main" else
                dict(cur, doors=[cur["deck"]]), None)]
    swaps = []
    for j in rest:
        pj = result["placed"][j]
        ci = next((c for c in cand_i if sorted(c["positions"]) == sorted(pj["positions"])), None)
        cj = next((c for c in fit.candidates(ac, by[j]) if sorted(c["positions"]) == sorted(cur["positions"])), None)
        if ci and cj:
            swaps.append((fit.door_distance(ac, ci), j, ci, cj))
    options += [(j, ci, cj) for _, j, ci, cj in sorted(swaps, key=lambda x: x[0])]
    for j, ci, cj in options[:8]:
        placed = {x: result["placed"][x] for x in result["placed"] if x != i and x not in gone}
        doors = dict(result["doors"])
        if j is not None:
            # (psxhacks, 2026-11-28) the swapped ULD's door must have a clear way past the cargo already aboard (the
            # nose position given "side" took L5 through 8 cars and the PMCs): the one i used there, else the nearest
            aboard = {tuple(c) for x in st["aboard"] if x in placed for c in placed[x]["cells"]}
            dj = _clear_door(ac, cj, aboard, prefer=result["doors"][i])
            if dj is None:
                continue
            placed[j], doors[j] = _stored(cj), dj
        others = {tuple(c) for x in placed for c in placed[x]["cells"]}
        di = _clear_door(ac, ci, others, prefer=result["doors"][j] if j is not None else result["doors"][i])
        if di is None:
            continue                                     # (something would stand in its way at the end)
        its = {x: dict(items[x], arm=placed[x]["arm"], cells=[tuple(c) for c in placed[x]["cells"]]) for x in rest}
        before = sequence.precedence(ac, list(its.values()), {x: doors[x] for x in rest})
        order, _ = sequence.find_order(ac, plan, list(its.values()), before, st["mode"], base=_cargo(st, items))
        if order is None:
            continue
        everything = _cargo(st, items) + [(its[x]["kg"], its[x]["arm"]) for x in rest] + \
            [(st["kg"].get(i, by[i]["kg"]), ci["arm"])]
        _, p = sequence._check(ac, everything, sequence._fuels(ac, plan, "any", True), plan["tiedown"])
        if p:
            continue
        return {"swap": j, "pi": _stored(ci) if j is not None else cur, "di": di,
                "pj": _stored(cj) if j is not None else None, "dj": doors.get(j) if j is not None else None,
                "order": order}
    return None


def _no_show(ac, plan, result, st, items, by, rng, ev, i):
    """A ULD isn't there when its turn comes: delayed (the loadmaster decides: wait, load it last, leave it) or not
    coming (can the rest go on without it?)."""
    rest = _rest(st, i)
    if rng.random() < DELAYED_SHARE:
        eta = st["t"] + _u(rng, LATE_S)
        last = _plan_last(ac, plan, result, st, items, by, i)
        leave = _order_for(ac, plan, result, st, items, rest) is not None
        trace(st, "delayed", id=i, eta=round(eta, 1), plan_last=(
            {"to": last["pi"]["positions"], "swap": last["swap"], "swap_to": (last.get("pj") or {}).get("positions"),
             "order": last.get("order")} if last else None), leave_possible=leave)
        st["decision"] = {"kind": "delayed", "id": i, "eta": eta, "plan_last": last,
                          "text": "%s IS DELAYED, EXPECTED IN ABOUT %d MIN. WAIT FOR IT%s%s?" % (
                              i, round((eta - st["t"]) / 60), ", LOAD IT LAST (RE-PLAN)" if last else "",
                              ", LEAVE IT BEHIND" if leave else ""),
                          "options": ["wait"] + (["last"] if last else []) + (["leave"] if leave else []) +
                                     ["abort"]}
        ev.append(("decision", st["decision"]["text"]))
        return
    # (psxhacks' campaign, seed 153) the rest may be safe to load, but not at the destination -- landing with less fuel:
    # then the crew decides, as when the rest isn't safe (checked before the queues are re-ordered without it)
    arr = _arrival_issue(ac, plan, result, st, by, i)
    if arr:
        ok, st["_why"] = False, "AT THE DESTINATION: " + arr
    else:
        ok = _replan(ac, plan, result, st, items, rest)
    trace(st, "no_show", id=i, rest_safe=ok, why=st.get("_why") if not ok else None)
    if ok:
        _drop_from_queues(st, i)
        st["missing"].append(i)
        st["lmc"].append({"id": i, "kg": -by[i]["kg"], "why": "NO SHOW"})
        ev.append(("lmc", "%s DID NOT SHOW UP. LOAD PLAN RECHECKED: CG STAYS WITHIN LIMITS WITHOUT IT, LOADING GOES "
                          "ON (LMC -%s KG)" % (i, "{:,}".format(by[i]["kg"]))))
    else:
        st["decision"] = {"kind": "no_show", "id": i,
                          "text": "%s DID NOT SHOW UP, AND WITHOUT IT THE LOAD ISN'T SAFE (%s). WAIT FOR IT, OR "
                                  "OFFLOAD/ABORT?" % (i, st.pop("_why", "CG")),
                          "options": ["wait", "offload", "abort"]}
        ev.append(("decision", st["decision"]["text"]))


def _replan(ac, plan, result, st, items, rest):
    """Re-orders what's still to come (ids) from what's aboard now; True and the queues set, or False."""
    before = sequence.precedence(ac, [items[i] for i in rest], {i: result["doors"][i] for i in rest})
    base = _cargo(st, items)
    order, why = sequence.find_order(ac, plan, [items[i] for i in rest], before, st["mode"], base=base)
    if order is None:
        st["_why"] = why
        return False
    for d in st["doors"].values():
        keep = [x for x in d["queue"] if isinstance(x, dict)]
        d["queue"] = keep + [x for x in order if result["doors"][x] == _door_of(st, d)]
    return True


def _door_of(st, d):
    for name, x in st["doors"].items():
        if x is d:
            return name


def decide(ac, plan, result, st, action, rng, ids=None):
    """The user's answer to a pending decision, or an offload asked for at any time: returns events."""
    ev = []
    dec = st["decision"]
    trace(st, "answer", action=action, ids=list(ids or []), kind=(dec or {}).get("kind"), about=(dec or {}).get("id"))
    if action == "wait" and dec and dec["kind"] in ("no_show", "delayed"):
        i = dec["id"]
        st["late"][i] = dec.get("eta") or st["t"] + _u(rng, LATE_S)
        st.setdefault("late_once", {})[i] = True
        st["decision"] = None
        ev.append(("hiccup", "WAITING FOR %s: IT'S ON ITS WAY" % i))
    elif action == "last" and dec and dec["kind"] == "delayed" and dec.get("plan_last"):
        i, pl = dec["id"], dec["plan_last"]
        result["placed"][i], result["doors"][i] = pl["pi"], pl["di"]
        text = "RE-PLANNED: %s GOES TO %s AND IS LOADED LAST, WHEN IT ARRIVES" % (i, "+".join(pl["pi"]["positions"]))
        if pl["swap"] is not None:
            result["placed"][pl["swap"]], result["doors"][pl["swap"]] = pl["pj"], pl["dj"]
            text += "; %s MOVES TO %s" % (pl["swap"], "+".join(pl["pj"]["positions"]))
        _set_queues(st, result, pl["order"] + [i])
        st.setdefault("replans", []).append(text.replace("RE-PLANNED: ", "").replace(", WHEN IT ARRIVES", " (DELAYED)"))
        st["late"][i] = dec["eta"]
        st.setdefault("late_once", {})[i] = True
        st["decision"], st["_result_changed"] = None, True
        ev.append(("lmc", text))
    elif action == "wait" and dec and dec["kind"] == "stuck":
        st["decision"], st["_reseq"] = None, None
        ev.append(("info", "WAITING: THE GROUND CREW LOOKS AGAIN"))
    elif action == "accept" and dec and dec["kind"] == "extra":
        ev += _accept_extra(ac, plan, result, st, rng)
    elif action == "decline" and dec and dec["kind"] == "extra":
        st["decision"] = None
        ev.append(("info", "EXTRA PALLETS DECLINED"))
    elif action == "takeoff" and dec and dec["kind"] == "heavy":
        ev += offload(ac, plan, result, st, [dec["id"]], rng)
        st["decision"] = None
    elif action == "leave" and dec and dec["kind"] == "stuck":
        # (it can't be loaded safely now): not loaded, an LMC; the rest goes on
        ev += offload(ac, plan, result, st, [dec["id"]], rng)
        st["decision"] = None
    elif action == "leave" and dec and dec["kind"] == "overweight":
        i = dec["id"]
        by = {ld["id"]: ld for ld in plan["loads"]}
        order = _order_for(ac, plan, result, st, _items(result, plan), _rest(st, i))
        if order is not None:
            _set_queues(st, result, order)
        _drop_from_queues(st, i)
        st["missing"].append(i)
        st["lmc"].append({"id": i, "kg": -st["kg"].get(i, by[i]["kg"]), "why": "OVER THE POSITION LIMIT, LEFT BEHIND"})
        st["decision"] = None
        ev.append(("lmc", "%s LEFT BEHIND (TOO HEAVY FOR ITS POSITION) (LMC -%s KG)" % (
            i, "{:,}".format(st["kg"].get(i, by[i]["kg"])))))
    elif action == "leave" and dec and dec["kind"] == "delayed":
        i = dec["id"]
        by = {ld["id"]: ld for ld in plan["loads"]}
        order = _order_for(ac, plan, result, st, _items(result, plan), _rest(st, i))
        if order is not None:
            _set_queues(st, result, order)
            st["missing"].append(i)
            st["lmc"].append({"id": i, "kg": -by[i]["kg"], "why": "DELAYED, LEFT BEHIND"})
            st["decision"] = None
            ev.append(("lmc", "%s LEFT BEHIND (DELAYED) (LMC -%s KG)" % (i, "{:,}".format(by[i]["kg"]))))
    elif action == "continue" and dec and dec["kind"] == "fuel" and "continue" in dec["options"]:
        plan["fuel_ok"] = [plan.get("fuel_remaining") or 0, plan["fuel_planned"]]
        st["decision"], st["_plan_changed"], st["_result_changed"] = None, True, True
        ev.append(("info", "CREW CONTINUES WITH %s KG PLANNED FUEL" % format(plan["fuel_planned"], ",")))
    elif action == "fuel_back" and dec and dec["kind"] == "fuel":
        st["decision"] = None
        ev += change_fuel(ac, plan, result, st, dec["old"])
    elif action == "replace_loader":
        for name in (ids or []):
            d = st["doors"].get(name)
            b = d and d.get("broken")
            if not b or b.get("replacement"):
                continue
            new_until = st["t"] + REPLACEMENT_S
            if new_until < b["until"]:
                saved = b["until"] - new_until
                b.update(until=new_until, replacement=True)
                if d["job"]:
                    d["job"]["until"] -= saved
                ev.append(("hiccup", "REPLACEMENT LOADER ORDERED FOR THE %s (ABOUT %d MIN)" % (
                    DOOR_NAMES[name], round(REPLACEMENT_S / 60))))
            else:
                ev.append(("hiccup", "THE %s'S LOADER IS NEARLY REPAIRED: NO REPLACEMENT NEEDED" % DOOR_NAMES[name]))
    elif action == "abort":
        st["phase"], st["decision"] = "aborted", None
        for name in DOOR_NAMES:                       # (the cargo stays where it is, the doors are closed)
            st["psx_doors"][name] = "closed"
        ev.append(("done", "LOADING ABORTED"))
    elif action == "offload":
        ev += offload(ac, plan, result, st, ids or [], rng)
        if dec and dec["kind"] == "fuel" and ids:
            ev += _fuel_recheck(ac, plan, result, st, dec["old"])      # (is it safe now?)
    return ev


def _rehandle_way(ac, st, items, door, way):
    """A ULD coming off finds cargo aboard in its way (it came in after the offload was planned): that comes off
    first, ahead of the door's outgoing ULDs, and goes back in after theirs go back in. False if it can't (not all
    aboard, already scheduled, or it can't use this door)."""
    d = st["doors"][door]
    q = d["queue"]
    k1 = 0
    while k1 < len(q) and isinstance(q[k1], dict) and q[k1]["dir"] == "out":
        k1 += 1
    # (psxhacks' campaign, seed 367) one in the way already due off later (offloaded itself, further back in the queue):
    # it comes off now instead, with the others going out
    late = [n for n in range(k1, len(q)) if isinstance(q[n], dict) and q[n]["dir"] == "out" and q[n]["id"] in way]
    if late and k1:
        q = d["queue"] = q[:k1] + [q[n] for n in late] + [x for n, x in enumerate(q) if n >= k1 and n not in late]
        k1 += len(late)
    head_outs = [x["id"] for x in q[:k1]]
    if way and all(j in head_outs[1:] for j in way):
        # already coming off, but after the one they're in the way of: the outgoing ones re-ordered so each can come
        # out (and back in the other way round) -- psxhacks' campaign, seed 76
        order = _way_out_order(ac, items, door, head_outs, lambda j: len(sequence.path(ac, items[j], door)))
        if order == head_outs:
            return False
        jobs = {x["id"]: x for x in q[:k1]}
        rest = list(q[k1:])
        idx = [n for n, x in enumerate(rest) if isinstance(x, dict) and x["dir"] == "in" and x["id"] in jobs]
        back = [j for j in reversed(order) if j in {rest[n]["id"] for n in idx}]
        for n, j in zip(idx, back):                 # (back in the other way round, where they were in the queue)
            rest[n] = {"id": j, "dir": "in"}
        d["queue"] = [jobs[j] for j in order] + rest
        return True
    pending = {x["id"] for x in q if isinstance(x, dict)} | ({d["job"]["id"]} if d["job"] else set())
    if not all(j in st["aboard"] and j not in pending and (door in items[j]["doors"] or not items[j]["doors"])
               for j in way):
        return False
    order = _way_out_order(ac, items, door, way, lambda j: len(sequence.path(ac, items[j], door)))
    k2 = k1
    while k2 < len(q) and isinstance(q[k2], dict) and q[k2]["dir"] == "in":
        k2 += 1
    d["queue"] = [{"id": j, "dir": "out"} for j in order] + q[:k2] + \
        [{"id": j, "dir": "in"} for j in reversed(order)] + q[k2:]
    return True


def _way_out_order(ac, items, door, ids, near):
    """These ULDs in the order they can come out through the door: one standing in another's way first (psxhacks'
    campaign, seed 419: 'nearest the door first' by path length took P01 out before P11, which was in its way -- the
    loading asked for ever); among the free ones the nearest first."""
    left, out = set(ids), []
    paths = {j: sequence.path(ac, items[j], door) for j in left}
    while left:
        free = [j for j in left if not any(set(items[k]["cells"]) & paths[j] for k in left if k != j)]
        j = min(free or left, key=lambda x: (near(x), x))
        out.append(j)
        left.discard(j)
    return out


def offload(ac, plan, result, st, ids, rng):
    """Takes these loads off (aboard, or still to come: then just not loaded): whatever stands between them and their
    door comes off first, nearest the door first, and goes back in afterwards -- once per door for all of them (Mats:
    offloading several behind one pallet took it off and put it back once for each, then brought it in again while it
    was aboard: counted twice, "nose gear overloaded"); nothing already on its way out is scheduled again."""
    ev = []
    items = _items(result, plan)
    by = {ld["id"]: ld for ld in plan["loads"]}
    per_door = {}
    for i in dict.fromkeys(ids):
        if i not in items or i in st["offloaded"] or i in st["missing"]:
            if i not in st["aboard"] and _drop_from_queues(st, i):
                ev.append(("info", "%s IS NOT GOING BACK IN" % i))     # (seed 478: its "back in" job asked for ever)
            continue
        door = result["doors"][i]
        d = st["doors"][door]
        if i not in st["aboard"]:
            _drop_from_queues(st, i)
            st["missing"].append(i)
            st["lmc"].append({"id": i, "kg": -by[i]["kg"], "why": "OFFLOADED"})
            ev.append(("lmc", "%s WON'T BE LOADED (LMC -%s KG)" % (i, "{:,}".format(by[i]["kg"]))))
            continue
        per_door.setdefault(door, []).append(i)
    for door, targets in per_door.items():
        d = st["doors"][door]
        pending = {x["id"] for x in d["queue"] if isinstance(x, dict)}
        coming = set()
        if d["job"]:
            if d["job"]["dir"] == "in":
                coming.add(d["job"]["id"])      # (rolling in now: aboard in a moment -- it may be in the way, too)
            else:
                pending.add(d["job"]["id"])
        if d.get("next"):
            nx = d.pop("next")["id"]               # (staged on the loader: back into the queue first)
            if nx not in targets:
                d["queue"].insert(0, nx)
        targets = [i for i in targets if i not in pending]
        if not targets:
            continue
        # what stands in a target's way -- and in that one's way, and so on -- comes off
        blockers, todo = set(), list(targets)
        while todo:
            p = sequence.path(ac, items[todo.pop()], door)
            new = {j for j in set(st["aboard"]) | coming if j not in targets and j not in pending and
                   j not in blockers and result["doors"].get(j) == door and set(items[j]["cells"]) & p}
            blockers |= new
            todo += sorted(new)
        near = lambda j: len(sequence.path(ac, items[j], door))        # noqa: E731
        blockers = _way_out_order(ac, items, door, blockers, near)
        targets = sorted(targets, key=near)
        jobs = [{"id": j, "dir": "out"} for j in blockers] + [{"id": i, "dir": "out", "final": True} for i in targets] + \
               [{"id": j, "dir": "in"} for j in reversed(blockers)]
        d["queue"] = jobs + d["queue"]
        if d["state"] in ("closed", "closing"):
            d["state"], d["until"], d["loader"] = "opening", st["t"] + _u(rng, OPEN_S[door]), False
            st["psx_doors"][door] = "opening"
            st["phase"] = "loading"
            ev.append(("door", "%s OPENING AGAIN TO OFFLOAD %s" % (DOOR_NAMES[door], ", ".join(targets))))
        ev.append(("hiccup", "OFFLOADING %s%s" % (", ".join(targets), (": FIRST " + ", ".join(blockers) +
                                                                    " MUST COME OFF") if blockers else "")))
    if ev:
        st["decision"] = None
    return ev


TIP_TEXT = ("THE AIRCRAFT HAS SAT DOWN ON ITS TAIL. THE HEAD OF LOAD CONTROL HAS INVITED YOU TO TEA. THERE WILL BE NO "
            "BISCUITS. THE FLIGHT IS CANCELLED.")


def tipped(ac, plan, result, st, fuel_kg):
    """Is the aircraft on its tail now, with what's aboard and this much fuel really on board (None: unknown)?"""
    if fuel_kg is None or st.get("strut"):
        return False
    w, arm = balance.weigh(ac, _cargo(st, _items(result, plan)), fuel_kg)
    # (psxhacks' fuzzing, 2026-11-28) with a nose wheel tiedown (the airport's, or a temporary one in place) the tail
    # only comes down once the tiedown can't hold it: a CG the loading allowed counted as a tip
    hold = ac.tiedown_max if _ground(plan, st)[0] else 0
    return balance.nose_gear_kg(ac, w, arm) < -hold


# -- the crew's cargo inspection (Mats): after loading, the crew walks the main deck; it may spot a loose strap or a
# lock not engaged, which the ground crew then fixes, one at a time.
INSPECT_S = (300, 600)
FIX_S = (300, 900)
FIND_LASHED = 0.15                  # per load with extra tie-downs (vehicles, outsize, heavy, machinery)
FIND_PLAIN = 0.03                   # per plain ULD (floor locks)
LASHED_FINDINGS = ("REAR STRAP LOOSE", "A CHAIN NOT TENSIONED", "A TIE-DOWN RING HOOK NOT SEATED",
                   "STRAP RUBBING ON A SHARP EDGE", "WHEEL CHOCK MISSING", "LASHING BELOW THE REQUIRED ANGLE")
PLAIN_FINDINGS = ("AFT LOCK NOT ENGAGED", "SIDE LOCK NOT FULLY UP", "NET HOOK UNHOOKED", "CONTOUR EXCEEDED, A CARTON PROUD")


# -- unloading (phase 2): at the destination everything comes off; teams untie ahead, the doors roll out untied
# loads only, in an order that never sits the aircraft on its tail with the fuel actually on board
UNTIE_FACTOR = 0.6
JAMMED = 0.04                       # a lock or a strap that won't come free: longer
HOLD = 0.015                        # a customs / agricultural hold: the ULD stays aboard a while
HOLD_S = (600, 1500)
DAMAGE = 0.02                       # damage found as it comes off: noted
DAMAGES = ("TORN NET", "BENT PALLET BASE", "PUNCTURED CARTON", "WET CARGO (LEAKING CONTAINER)", "BROKEN STRAP",
           "CRUSHED CORNER")


def _unload_fuels(ac, plan, st):
    f = st.get("fuel_actual")
    if f is None:                                   # (not known: any fuel up to the planned)
        return balance.fuel_breakpoints(ac, 0, plan["fuel_planned"])
    return [f]


def start_unload(ac, plan, result, loaded, now, rng, speed=1, fuel_kg=None, teams=None, leg=None, also_off=()):
    """An unloading state for what a finished loading put aboard (its state `loaded`); (state, None), or (None, why).
    leg (multi-stop, an intermediate stop: 1 = the first): only the loads for that stop come off; through cargo in
    their way comes off and goes back in afterwards (rehandled), the rest stays aboard."""
    by = {ld["id"]: ld for ld in plan["loads"]}
    items = _items(result, plan)
    aboard = [i for i in all_ids(result) if i in loaded.get("aboard", {})]
    kg = {i: loaded.get("kg", {}).get(i, by[i]["kg"]) for i in aboard}
    off = set(aboard)
    if leg is not None:
        rank = model.stop_rank(plan)
        # (Trips) also through cargo the next leg moved elsewhere: off here, loaded again there
        off = {i for i in aboard if rank.get(i) == leg or i in set(also_off)}
    fuels = _unload_fuels(ac, plan, {"fuel_actual": fuel_kg})
    tied = plan["tiedown"] and not loaded.get("strut")
    loaded_by = {i: result["doors"][i] for i in aboard}
    best = _unload_doors(ac, by, items, aboard, loaded_by)

    def attempt(door_of, tiedown, jack):
        out = set(off)
        while True:                                 # (what's in the way of anything coming out comes out too)
            more = {j for j in aboard if j not in out and any(
                set(items[j]["cells"]) & sequence.path(ac, items[i], door_of[i]) for i in out
                if items[i]["deck"] == items[j]["deck"])}
            if not more:
                break
            out |= more
        its = [dict(items[i], kg=kg[i], door=door_of[i]) for i in aboard if i in out]
        stay = [(kg[i], items[i]["arm"]) for i in aboard if i not in out]
        order, why = sequence.find_unload_order(ac, plan, its, fuels, tiedown, base=stay, jack=jack)
        return order, why, [i for i in aboard if i in out and i not in off]

    # (psxhacks, 2026-11-28) the doors they came in by, else whichever door each can use with the least in its way (a
    # nose position loaded by the side door needn't wait for everything between it and that door)
    tries = [(loaded_by, tied, False, None)] + ([(best, tied, False, None)] if best != loaded_by else [])
    order = None
    for door_of, tiedown, jack, support in tries:
        order, why, rehandle = attempt(door_of, tiedown, jack)
        if order is not None:
            break
    first_why = why
    if order is None:
        # (Mats) no safe order as it stands: a nose gear jack (too far forward) or, at an airport without one, a
        # temporary nose wheel tiedown (too far aft) -- it takes time, then the limit is relaxed
        kinds = ["jack", "tiedown"] if "FORWARD" in why or "NOSE GEAR OVERLOADED" in why else ["tiedown", "jack"]
        for kind in kinds:
            if kind == "tiedown" and plan["tiedown"]:
                continue
            for door_of, _, _, _ in tries:
                order, why, rehandle = attempt(door_of, tiedown=tied or kind == "tiedown", jack=kind == "jack")
                if order is not None:
                    support = kind
                    break
            if order is not None:
                break
    if order is None:
        return None, first_why
    doors = {}
    for i in order:
        doors.setdefault(door_of[i], []).append({"id": i, "dir": "out", "final": i in off})
    for i in reversed(order):                       # (rehandled ones back in, the last out first in)
        if i in rehandle:
            doors[door_of[i]].append({"id": i, "dir": "in"})
    if not doors:
        return None, "NOTHING TO COME OFF HERE"
    order = [i for i in order if i in off]
    door_st, psx = _initial_doors(rng, doors)
    st = {"unload": True, "phase": "opening", "t": 0.0, "wall": now, "speed": speed if speed in SPEEDS else 1,
          "mode": "unload", "fuel_actual": fuel_kg, "order": order,
          "doors": door_st,
          "aboard": {i: True for i in aboard}, "kg": kg, "missing": [], "offloaded": [], "late": {}, "lmc": [],
          "decision": None, "teams": teams if teams in TEAMS else DEFAULT_TEAMS, "securing": {},
          "untying": {}, "untied": {}, "holds": {}, "off": [], "damage": [], "held_once": {},
          "psx_doors": psx, "finished_at": None,
          "strut": loaded.get("strut", False), "rehandle": rehandle,
          "stop": model.plan_stops(plan)[leg] if leg is not None else None}
    if support:
        dur = _u(rng, NOSE_JACK_S if support == "jack" else TEMP_TIEDOWN_S)
        st["support"] = {"kind": support, "until": dur, "ready": False, "why": first_why,
                         "text": "NO SAFE UNLOADING ORDER AS IT STANDS (%s): FIRST %s IS ARRANGED (ABOUT %d MIN), THEN "
                                 "UNLOADING GOES ON" % (first_why, SUPPORT_NAMES[support], round(dur / 60))}
    return st, None


def _unload_doors(ac, by, items, aboard, loaded_by):
    """{id: door} for unloading: on the main deck, of the doors a ULD can use, the one with the fewest others aboard
    in its way (the one it came in by when that's as good)."""
    from frankencargo.engine import fit
    out = dict(loaded_by)
    for i in aboard:
        if items[i]["deck"] != "main" or not all(k in by[i] for k in ("l", "w", "h")):
            continue
        ways = fit.main_doors(ac, by[i])
        if len(ways) < 2:
            continue
        cost = lambda d: (sum(1 for j in aboard if j != i and items[j]["deck"] == "main" and
                              set(items[j]["cells"]) & sequence.path(ac, items[i], d)), d != loaded_by[i])
        out[i] = min(ways, key=cost)
    return out


def _untie(st, by, rng, ev):
    """Free teams start untying the next loads due off, door by door in order (not held ones) -- once the support
    (a nose gear jack, a temporary tiedown) is in place, when one is needed."""
    t = st["t"]
    sup = st.get("support")
    if sup and not sup.get("ready"):
        if t < sup["until"]:
            return
        sup["ready"] = True
        ev.append(("info", "%s IS IN PLACE: UNLOADING GOES ON" % SUPPORT_NAMES[sup["kind"]][2:]))
    for name, d in st["doors"].items():
        g = _group(name)
        for q in d["queue"]:
            i = q["id"] if isinstance(q, dict) else q
            if isinstance(q, dict) and q.get("dir") == "in":
                continue                            # (a rehandled one going back in)
            if i in st["untied"] or i in st["untying"] or i in st["holds"]:
                continue
            busy = sum(1 for x in st["untying"].values() if x["group"] == g)
            if busy >= _teams(st, g):
                break
            dur = secure_s(by[i], rng) * UNTIE_FACTOR * _pace(st)
            jam = rng.random() < _odds(st, "JAMMED")
            if jam:
                dur += rng.uniform(300, 900)
                ev.append(("hiccup", "%s: A LOCK WON'T COME FREE -- IT WILL TAKE A WHILE" % i))
            st["untying"][i] = {"group": g, "until": t + dur}


def _untie_done(st, by, rng, ev):
    t = st["t"]
    for i, at in list(st["holds"].items()):
        if at <= t:
            del st["holds"][i]
            st["untied"][i] = True
            ev.append(("hiccup", "%s RELEASED BY CUSTOMS" % i))
    for i, x in list(st["untying"].items()):
        if x["until"] <= t:
            del st["untying"][i]
            if rng.random() < _odds(st, "HOLD") and not st["held_once"].get(i) and i not in st.get("rehandle", ()):
                st["held_once"][i] = True
                st["holds"][i] = t + _u(rng, HOLD_S)
                ev.append(("hiccup", "%s HELD BY CUSTOMS -- IT STAYS ABOARD FOR NOW (ABOUT %d MIN)" % (
                    i, round((st["holds"][i] - t) / 60))))
            else:
                st["untied"][i] = True


def _auto_inspect(st, rng, ev):
    """(Mats) the crew's inspection starts by itself as soon as the last ULD is strapped down."""
    if (st.get("inspection") or {}).get("state", "none") != "none" or not st["aboard"] or st["late"] or \
            st.get("securing") or any(d["queue"] or d["job"] or d.get("next") for d in st["doors"].values()):
        return
    ins = st.setdefault("inspection", {"state": "none", "findings": [], "rounds": 0})
    ins["state"], ins["until"] = "inspecting", st["t"] + _u(rng, INSPECT_S)
    ins["rounds"] = ins.get("rounds", 0) + 1
    ev.append(("inspect", "LAST ULD SECURED: THE CREW IS INSPECTING THE MAIN DECK CARGO AND TIE-DOWNS"))


def sheet_ready(st):
    """The loading's side of the final loadsheet: the inspection done and nothing it found still open."""
    return not inspection_busy(st) and not any(f["state"] != "fixed" for f in (st.get("inspection") or {}).get(
        "findings", []))


def inspection_busy(st):
    ins = st.get("inspection") or {}
    return ins.get("state") == "inspecting" or any(f["state"] == "fixing" for f in ins.get("findings", []))


def _lashed(ld):
    return ld["uld"] == "OUT" or ld["code"] in ("RMD", "HEA", "MACH")


def inspect(plan, result, st, rng):
    """The crew starts walking the main deck (loading must be done). Returns events."""
    ins = st.setdefault("inspection", {"state": "none", "findings": [], "rounds": 0})
    if st["phase"] != "done" or inspection_busy(st):
        return []
    ins["state"], ins["until"] = "inspecting", st["t"] + _u(rng, INSPECT_S)
    ins["rounds"] = ins.get("rounds", 0) + 1
    return [("inspect", "THE CREW IS INSPECTING THE MAIN DECK CARGO AND TIE-DOWNS")]


def fix(st, rng, ids=None):
    """The ground crew fixes these findings (all open ones without ids), one after another. Returns events."""
    ins = st.get("inspection") or {}
    ev, at = [], st["t"]
    for f in ins.get("findings", []):
        if f["state"] == "fixing":
            at = max(at, f["until"])
    for n, f in enumerate(ins.get("findings", [])):
        if f["state"] == "open" and (ids is None or n in ids or f["id"] in (ids or [])):
            f["since"] = at                     # (when they get to it: the floor plan shows them there)
            at += _u(rng, FIX_S)
            f["state"], f["until"] = "fixing", at
            ev.append(("inspect", "GROUND CREW CALLED BACK TO FIX %s: %s" % (f["id"], f["text"])))
    return ev


def _inspect_tick(result, st, by, rng, ev):
    ins = st.get("inspection") or {}
    t = st["t"]
    if ins.get("state") == "inspecting" and t >= ins["until"]:
        ins["state"] = "done"
        found = []
        for i in all_ids(result):
            if i not in st["aboard"] or result["placed"][i]["deck"] != "main":
                continue
            if any(f["id"] == i and f["state"] != "fixed" for f in ins["findings"]):
                continue
            p = _odds(st, "FIND_LASHED" if _lashed(by[i]) else "FIND_PLAIN")
            if rng.random() < p:
                text = rng.choice(LASHED_FINDINGS if _lashed(by[i]) else PLAIN_FINDINGS)
                f = {"id": i, "pos": "+".join(result["placed"][i]["positions"]), "text": text, "state": "open"}
                ins["findings"].append(f)
                found.append(f)
        if found:
            ev.append(("inspect", "CARGO INSPECTION: %d FINDING%s -- %s" % (
                len(found), "S" if len(found) > 1 else "", "; ".join("%s AT %s: %s" % (f["id"], f["pos"], f["text"])
                                                                     for f in found))))
            if st.get("auto"):
                # (Mats) the loadmaster decides: everything found is fixed at once
                lm = CREWS.get(st.get("crew"), CREWS["normal"])["lm"]
                ev.append(("info", "LOADMASTER DECIDED (%s): FIX THEM ALL" % lm))
                ev.extend(fix(st, rng))
        else:
            ev.append(("inspect", "CARGO INSPECTION: ALL CARGO AND TIE-DOWNS SATISFACTORY"))
    for f in ins.get("findings", []):
        if f["state"] == "fixing" and t >= f["until"]:
            f["state"] = "fixed"
            ev.append(("inspect", "FIXED: %s AT %s (%s)" % (f["id"], f["pos"], f["text"])))


# PSX's take-off stab trim (its FMC's TAKEOFF REF, PSX 10.195 freighter; psxhacks' stack, 2026-11-27): units by gross
# weight (t) and take-off CG (% MAC), shown in 0.5 steps; flaps 10 and 20 the same. 250 t at CG 12 showed no trim: our
# extrapolation (7.5).
STAB_TRIM = [
    (250, [(12, 7.5), (24, 4.5), (33, 2.0)]),
    (280, [(12, 8.0), (24, 5.0), (33, 2.5)]),
    (300, [(12, 8.0), (16, 7.0), (20, 6.0), (24, 5.0), (28, 4.0), (31, 3.5), (33, 3.0)]),
    (310, [(12, 8.5), (24, 5.5), (33, 3.0)]),
    (330, [(12, 8.5), (24, 5.5), (33, 3.0)]),
    (350, [(12, 9.0), (24, 6.0), (33, 3.5)]),
    (370, [(12, 9.0), (24, 6.0), (33, 3.5)]),
    (390, [(12, 9.0), (16, 8.0), (20, 7.0), (24, 6.0), (28, 5.0), (31, 4.5), (33, 4.0)]),
]


def _interp(x, pts):
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return pts[-1][1]


def stab_trim_units(pct_mac, tow_kg=None):
    """The take-off stab trim PSX's FMC gives for this CG and gross weight (`STAB_TRIM`, held at its edges; no weight:
    the heaviest row), rounded to 0.5 like the FMC -- for the loadsheet; the FMC's TAKEOFF REF figure is the one to use."""
    t = 390.0 if tow_kg is None else tow_kg / 1000.0
    rows = [(w, _interp(pct_mac, pts)) for w, pts in STAB_TRIM]
    return round(_interp(t, rows) * 2) / 2


def report(ac, plan, result, st):
    """What happened, for the LIR's loading report and the loadsheet: deviations from the plan, the inspection."""
    by = {ld["id"]: ld for ld in plan["loads"]}
    dev = []
    for lmc in st.get("lmc", []):
        dev.append("%s %s (%+d KG)" % (lmc["id"], {"NO SHOW": "NOT LOADED: DID NOT SHOW UP",
                                                    "DELAYED, LEFT BEHIND": "NOT LOADED: DELAYED, LEFT BEHIND",
                                                    "OFFLOADED": "OFFLOADED",
                                                    "WEIGHT": "WEIGHT DIFFERS FROM THE PLAN"}.get(lmc["why"], lmc["why"]),
                                           lmc["kg"]))
    dev += st.get("replans", [])
    if st.get("loaded_elsewhere"):
        dev.insert(0, "LOADED BEFORE FLIGHT CENTRE TOOK OVER (UNLOADING ONLY): AS PLANNED")
    ins = st.get("inspection") or {}
    found = ins.get("findings", [])
    return {"deviations": dev, "inspected": ins.get("state") == "done" or bool(ins.get("rounds")),
            "findings": found, "open_findings": [f for f in found if f["state"] != "fixed"],
            "strut": bool(st.get("strut")), "aboard": [i for i in all_ids(result) if i in st.get("aboard", {})],
            "kg": {i: st.get("kg", {}).get(i, by[i]["kg"]) for i in by}}


# (Mats) a ULD on the move counts as aboard from the moment it passes the door (and no longer once it's out): how far
# through a move it passes the door -- the floor plan's moving outline has the same stages (cargo.js animPose)
INSIDE_AT = {"side": 0.25, "nose": 0.2}
INSIDE_AT_LOWER = 0.35


def door_arm(ac, door):
    """Where a door is along the aircraft (inches): the side door's, a hold door's row; the nose door at the nose; the
    bulk door its own station."""
    if door == "nose":
        return ac.decks["main"]["rows"][0]["arm"] - 63
    if door == "BULK" and ac.bulk["door"].get("arm"):
        return ac.bulk["door"]["arm"]
    deck = {"side": "main"}.get(door, door)
    return ac.decks[deck]["rows"][ac.decks[deck]["door_row"]]["arm"]


def moving_cargo(ac, plan, result, st):
    """{id: (kg, arm)} of ULDs on the move that are inside the aircraft now, where they are: coming in, past the door
    and rolling to their position; going out, rolling to the door (one going out that's past the door: arm None, it
    no longer counts). Untying doesn't count here (it's still in its place)."""
    items = _items(result, plan)
    out = {}
    for name, d in st["doors"].items():
        j = d.get("job")
        if not j or j.get("stage") != "move" or j["id"] not in items or j.get("since") is None or j["until"] <= j["since"]:
            continue
        f = min(1.0, max(0.0, (st["t"] - j["since"]) / (j["until"] - j["since"])))
        ins = INSIDE_AT.get(name, INSIDE_AT_LOWER)
        kg, arm = st["kg"].get(j["id"], items[j["id"]]["kg"]), items[j["id"]]["arm"]
        if j["dir"] == "out":
            f = 1 - f
        if f < ins:
            out[j["id"]] = (kg, None)
        else:
            da = door_arm(ac, name)
            out[j["id"]] = (kg, da + (arm - da) * (f - ins) / (1 - ins))
    return out


def weights(ac, plan, result, st):
    """{"zfw_kg", "zfw_pct", "payload_kg"} of what's aboard now -- a ULD coming in counts once it's through the door,
    one going out until it's through it, where it is on its way (moving_cargo)."""
    items = _items(result, plan)
    moving = moving_cargo(ac, plan, result, st) if st.get("doors") else {}
    cargo = [(st["kg"].get(i, items[i]["kg"]), items[i]["arm"]) for i in st["aboard"] if i not in moving]
    cargo += [(kg, arm) for kg, arm in moving.values() if arm is not None]
    w, arm = balance.weigh(ac, cargo, 0)
    return {"zfw_kg": round(w), "zfw_pct": round(ac.pct_mac(arm), 2), "payload_kg": round(w - ac.dow_kg)}


class _Mid:
    """An rng giving the middle of every range (the expected times) and no hiccups."""
    def uniform(self, a, b):
        return (a + b) / 2.0

    def random(self):
        return 1.0

    def choice(self, seq):
        return seq[0]


def remaining_s(plan, result, st, ac=None):
    """Expected simulated seconds until loading is complete (doors closed), from where it stands; None when done or
    aborted. A dry run: a copy of the loading played to the end with average times and no hiccups."""
    if st["phase"] in ("done", "aborted"):
        return None
    import copy
    from frankencargo.engine import aircraft
    ac = ac or aircraft.load()
    sim = copy.deepcopy({k: v for k, v in st.items() if not k.startswith("_")})
    sim.update(decision=None, speed=1, wall=0.0, late={})
    sim["_psx_doors"] = None
    t0, mid, wall = sim["t"], _Mid(), 0.0
    while sim["phase"] not in ("done", "aborted") and wall < 12 * 3600:
        wall += 300
        tick(ac, plan, result, sim, wall, mid)
        if sim["decision"]:                    # (it would need someone to decide: estimate as if it didn't)
            sim["decision"] = None
    return sim["t"] - t0 + max([at - st["t"] for at in st["late"].values()] + [0])


def progress(st, result):
    total = len(all_ids(result)) - len(st["missing"])
    return {"aboard": len(st["aboard"]), "total": total}


def nose_jack(plan, result, st=None):
    """(Boeing's WBM) the ids of loads through the nose door over 50,000 lb: a nose gear jack under the axle for them."""
    by = {ld["id"]: ld for ld in plan["loads"]}
    kg = (st or {}).get("kg", {})
    return [i for i, d in (result.get("doors") or {}).items()
            if d == "nose" and i in by and kg.get(i, by[i]["kg"]) > NOSE_JACK_KG]


def by_destination(plan, st):
    """(Multi-stop) [(stop, kg aboard for it, ULDs)] in route order; [] for a flight with one destination."""
    stops = model.plan_stops(plan)
    if len(stops) < 3:
        return []
    kg = st.get("kg", {})
    rank = model.stop_rank(plan)
    out = []
    for k in range(1, len(stops)):
        ids = [ld["id"] for ld in plan["loads"] if ld["id"] in st.get("aboard", {}) and rank.get(ld["id"]) == k]
        if plan.get("stops") and not ids and k > 1:
            continue                        # (a Planned Flight: only the stops something goes to, and its ARR)
        out.append((model.stop_label(plan, k),
                    round(sum(kg.get(i, next(x["kg"] for x in plan["loads"] if x["id"] == i)) for i in ids)), len(ids)))
    return out if len(out) > 1 else []


def loadsheet(ac, plan, result, st, tail="", when="", unit="kg"):
    """The final loadsheet for PSX's printer: lines of at most 40 characters."""
    w = weights(ac, plan, result, st)
    from frankencargo.engine import aircraft as _ac
    U, u = unit.upper(), (lambda kg: "{:,}".format(_ac.in_unit(kg, unit)))     # (Mats: kg or lb)
    items = _items(result, plan)
    fuel = st.get("sheet_fuel", plan["fuel_planned"])           # (the fuel really on board when it's known)
    tw, ta = balance.weigh_psx(ac, _cargo(st, items), fuel, st.get("sheet_tanks"))   # (as PSX's FMC sees it)
    lines = ["LOADSHEET FINAL", "%s %s B744F %s" % (plan.get("flight") or "", plan.get("route") or "", tail),
             "PAYLOAD  %7s %s  ULD %d" % (u(w["payload_kg"]), U, len(st["aboard"])),
             ] + (["SUPRNMRY %d (%s %s, IN THE ZFW)" % (plan["suprnmry"], u(plan["suprnmry"] * 100), U)]
                  if plan.get("suprnmry") else []) + [
             "ZFW      %7s MAX %s" % (u(w["zfw_kg"]), u(ac.mzfw)),
             "ZFW CG   %5.1f %%MAC" % w["zfw_pct"],
             "FUEL     %7s (%s)" % (u(fuel), "ON BOARD" if "sheet_fuel" in st else "PLANNED"),
             "TOW      %7s  CG %4.1f %%MAC" % (u(tw), ac.pct_mac(ta))]
    # (Mats) a CG near the envelope's edge: a caution (take-off limits are estimates)
    for c in (balance.near_limit(ac, "zfw", w["zfw_kg"], ac.arm_of_pct(w["zfw_pct"])), balance.near_limit(ac, "tow", tw, ta)):
        if c:
            lines.append("CAUTION " + c)
    for lmc in st["lmc"]:
        lines.append("LMC %s %+d %s %s" % (lmc["id"], _ac.in_unit(lmc["kg"], unit), U, lmc["why"]))
    dg = {}
    for ld in plan["loads"]:
        if ld.get("dg") and ld["id"] in st["aboard"]:
            dg.setdefault(ld["dg"], []).append(ld["id"])
    for k, v in dg.items():
        lines.append("NOTOC %s %d PCS" % (k, len(v)))
    first_off = [i for i in all_ids(result) if i in st["aboard"] and items[i]["late"]]
    if first_off:
        lines.append("OFFLOAD FIRST: " + " ".join(first_off))
    for stop, kg, n in by_destination(plan, st):
        lines.append("FOR %-4s %7s %s  ULD %d" % (stop, u(kg), U, n))
    from frankencargo.engine import climate
    lines += climate.requirements(plan, result)["lines"]
    if plan.get("tiedown"):
        lines.append("REMOVE NOSE WHEEL TIEDOWN")
    if nose_jack(plan, result, st):
        lines.append("REMOVE NOSE GEAR JACK")
    if st.get("strut"):
        lines.append("REMOVE TAIL SUPPORT STRUT")
    lines.append("DOORS CLOSED %s" % when)
    return [x[:40] for x in lines]
