"""Where each load goes: every placement a load could take (its footprint over the rows and lanes, the contour, the
doors it can come in by, the positions' weight limits), then a search that places them all, heavy loads near the
CG target, pinned ones where they're pinned.

A placement: {"positions": [names], "deck", "cells": [(deck, row, lane)], "arm", "doors": ["nose"/"side"/"FWD"/
"AFT"/"BULK"], "per_pos_kg"}."""
import math
import threading
import time

from frankencargo.engine import balance, model

TARGET_ZFW_PCT = 24.0     # (Mats: mid-envelope, maybe slightly aft -- less fuel burn -- away from both edges, so an
                          # overweight ULD nobody spotted doesn't take the aircraft out of limits)
LATE_MOVE_PCT = 3.0       # last on/first off loads stay by their door unless the ZFW CG is further than this off target
MAX_NODES = 40000


def _rows_needed(length, row_len):
    return max(1, math.ceil((length - 2) / row_len))


def main_doors(ac, ld):
    """The main deck doors this load can come in by."""
    s, n = ac.side_door, ac.nose_door
    l, w, h = ld["l"], ld["w"], ld["h"]
    out = []
    if h <= n["height"] and w <= n["width"] and l <= n.get("max_len", 99999):
        out.append("nose")
    across, along = min(l, w), max(l, w)
    if h <= s["height"] and across <= s["width"] and (
            along <= side_max_len(ac, across) or (across <= s["thin"] and h <= s["thin"] and along <= s["thin_max_len"])):
        out.append("side")
    return out


def side_max_len(ac, across):
    """The longest load of this width the side door takes: it comes in sideways and must turn inside, so the wider
    it is the shorter it must be -- max_len up to a pallet's width (96 in), down to a pallet's length (125 in) at the
    door's full width. An approximation of Boeing's door loadability charts (not public)."""
    s = ac.side_door
    if across <= 96:
        return s["max_len"]
    return s["max_len"] - (across - 96) * (s["max_len"] - 125) / (s["width"] - 96)


def candidates(ac, ld):
    """Every placement for this load (unsorted). None for one heavier than its ULD may be (its max gross weight)."""
    out = []
    uld = ld["uld"]
    rating = ac.ulds.get(uld, {}).get("max_kg")
    if rating and ld["kg"] > rating:
        return []
    if uld == "BULK":
        p = ac.positions[ac.bulk["pos"]]
        return [{"positions": [p.name], "deck": "BULK", "cells": [], "arm": p.arm, "doors": ["BULK"],
                 "per_pos_kg": ld["kg"]}]
    if uld == "AKE":
        for p in ac.positions.values():
            if p.kind == "ake" and ld["kg"] <= p.max_kg:
                out.append({"positions": [p.name], "deck": p.deck, "cells": list(p.cells), "arm": p.arm,
                            "doors": [p.deck], "per_pos_kg": ld["kg"]})
        return out
    l, w, h = ld["l"], ld["w"], ld["h"]
    # main deck
    doors = main_doors(ac, ld)
    deck = ac.decks["main"]
    rows = deck["rows"]
    n = _rows_needed(l, deck["row_len"])
    if doors and n <= len(rows):
        for s in range(len(rows) - n + 1):
            span = rows[s:s + n]
            if h > min(r["height"] for r in span):
                continue
            has_single = any(r["single"] for r in span)
            lanes = ["C"] if has_single else (["L", "R"] if w <= deck["lane_width"] else ["C"])
            for lane in lanes:
                if lane == "C":
                    width = min(ac.positions[r["positions"]["C"]].width if r["single"] else deck["centre_width"]
                                for r in span)
                else:
                    width = deck["lane_width"]
                if w > width:
                    continue
                names, cells = [], []
                for i, r in enumerate(span, s):
                    if r["single"]:
                        names.append(r["positions"]["C"])
                        cells += [("main", i, "L"), ("main", i, "R")]
                    elif lane == "C":
                        names += [r["positions"]["L"], r["positions"]["R"]]
                        cells += [("main", i, "L"), ("main", i, "R")]
                    else:
                        names.append(r["positions"][lane])
                        cells.append(("main", i, lane))
                per = ld["kg"] / len(names)
                if any(per > ac.positions[x].max_kg for x in names):
                    continue
                out.append({"positions": names, "deck": "main", "cells": cells,
                            "arm": sum(ac.positions[x].arm for x in names) / len(names), "doors": list(doors),
                            "per_pos_kg": per})
    # lower deck: pallets across the hold, their short side through the door
    lo = ac.lower
    across, along = max(l, w), min(l, w)
    if h <= lo["height"] and along <= lo["door"]["width"] and h <= lo["door"]["height"] and across <= lo["lane_width"]:
        for hold in ("FWD", "AFT"):
            deck = ac.decks[hold]
            rows = deck["rows"]
            n = _rows_needed(along, deck["row_len"])
            for s in range(len(rows) - n + 1):
                span = rows[s:s + n]
                if any(r.get("ake") for r in span):
                    continue
                names = [r["positions"]["C"] for r in span]
                per = ld["kg"] / len(names)
                if any(per > ac.positions[x].max_kg for x in names):
                    continue
                out.append({"positions": names, "deck": hold, "cells": [(hold, i, "C") for i in range(s, s + n)],
                            "arm": sum(ac.positions[x].arm for x in names) / len(names), "doors": [hold],
                            "per_pos_kg": per})
    return out


def why_not(ac, ld):
    """Why a load has no placement at all."""
    rating = ac.ulds.get(ld["uld"], {}).get("max_kg")
    if rating and ld["kg"] > rating:
        return "HEAVIER THAN A%s %s MAY BE (MAX %s KG)" % ("N" if ld["uld"][0] in "AEIOU" else "", ld["uld"],
                                                          "{:,}".format(rating))
    if ld["uld"] in ("BULK", "AKE"):
        return "TOO HEAVY FOR ITS POSITION"
    if not main_doors(ac, ld):
        return "TOO BIG FOR ANY DOOR (%dx%dx%d IN)" % (ld["l"], ld["w"], ld["h"])
    if ld["h"] > max(r["height"] for r in ac.decks["main"]["rows"]):
        return "TOO TALL (MAX %d IN)" % max(r["height"] for r in ac.decks["main"]["rows"])
    return "TOO HEAVY OR TOO BIG FOR THE POSITIONS"


def door_distance(ac, c):
    """How many rows a placement is from its deck's door (main deck: the side door; bulk: 0)."""
    if c["deck"] == "BULK" or not c["cells"]:
        return 0
    d = ac.decks[c["deck"]]["door_row"]
    return min(abs(x[1] - d) for x in c["cells"])


def exit_distance(ac, c, nose_bias=0):
    """How many rows a placement is from the nearest door it can use (the nose door counts from the front, nose_bias
    rows nearer)."""
    if c["deck"] == "BULK" or not c["cells"]:
        return 0
    d = door_distance(ac, c)
    if c["deck"] == "main" and "nose" in c["doors"]:
        d = min(d, min(x[1] for x in c["cells"]) - nose_bias)
    return d


NOSE_BIASES = (0, 2, 1, 3)


def suffix_errors(ac, placed, by, rank, target_pct=None):
    """(Multi-stop) the ZFW CG's distance from the target (inches) for the cargo aboard on each leg."""
    last = max(rank.values(), default=1)
    tgt = ac.arm_of_pct(target_pct if target_pct is not None else TARGET_ZFW_PCT)
    out = []
    for k in sorted(set(rank.get(i, last) for i in placed)) or [1]:
        ids = [i for i in placed if rank.get(i, last) >= k]
        w = ac.dow_kg + sum(by[i]["kg"] for i in ids)
        m = ac.dow_kg * ac.dow_arm + sum(by[i]["kg"] * placed[i]["arm"] for i in ids)
        out.append(abs(m / w - tgt))
    return out


_PATHS = {}


def _path(ac, c, door):
    key = (tuple(map(tuple, c["cells"])), door)
    if key not in _PATHS:
        from frankencargo.engine import sequence
        if len(_PATHS) > 20000:
            _PATHS.clear()
        _PATHS[key] = sequence.path(ac, {"cells": [tuple(x) for x in c["cells"]]}, door)
    return _PATHS[key]


def _aboard_in_way(ac, c, walls):
    """How many of these cells (the cargo aboard) stand in the way of a placement through its best door."""
    if c["deck"] == "BULK":
        return 0
    ds = [d for d in c["doors"] if d in ("nose", "side", "FWD", "AFT")]
    return min((len(_path(ac, c, d) & walls) for d in ds), default=0)


def stuck(ac, ci, cells):
    """True if a load at ci has some of these cells (what stays aboard longer) in its way whichever door it uses."""
    ds = [d for d in ci["doors"] if d in ("nose", "side", "FWD", "AFT")]
    return bool(ds) and ci["deck"] != "BULK" and all(_path(ac, ci, d) & cells for d in ds)


def stuck_count(ac, placed, rank):
    """Multi-stop: how many placed loads ({id: placement}) are stuck behind cargo for a later stop."""
    last = max(rank.values(), default=1)
    later = {}
    for r in set(rank.values()):
        later[r] = {tuple(x) for j, c in placed.items() if rank.get(j, last) > r for x in c["cells"]}
    return sum(1 for i, c in placed.items() if rank.get(i, last) < last and stuck(ac, c, later[rank.get(i, last)]))


def nose_only(c):
    return c["deck"] == "main" and c["doors"] == ["nose"]


def nose_path(c):
    """The main deck cells ahead of a placement, in its lanes (what a nose-door load passes)."""
    a = min(x[1] for x in c["cells"])
    lanes = {x[2] for x in c["cells"]}
    return {("main", r, ln) for r in range(a) for ln in lanes}


def target_arm(ac, cargo_kg, target_pct=None):
    """The cargo's CG arm that would put the ZFW CG at target_pct (TARGET_ZFW_PCT by default)."""
    pct = target_pct if target_pct is not None else TARGET_ZFW_PCT
    if cargo_kg <= 0:
        return ac.arm_of_pct(pct)
    zfw = ac.dow_kg + cargo_kg
    return (ac.arm_of_pct(pct) * zfw - ac.dow_kg * ac.dow_arm) / cargo_kg


def fit(ac, loads, rank=None, target_pct=None, late_policy=None, rehandle=False, max_nodes=None):
    """{"placed": {load id: placement}, "unplaced": {load id: reason}}. rank (multi-stop): {load id: the leg it comes
    off after} -- loads for an earlier stop go nearest the doors, placed first, so the through cargo isn't in their
    way; how many of them go to the nose end rather than by the side door is tried a few ways (NOSE_BIASES), keeping
    the one where every leg's cargo balances best. target_pct: the ZFW CG to aim at (TARGET_ZFW_PCT; the planner's
    forward/aft CG buttons aim elsewhere). rehandle (Mats, 2026-11-28): cargo already aboard may be in a new load's way
    (it comes off and goes back on), when nowhere reachable is left -- reachable places still come first."""
    rank = rank or {}
    if len(set(rank.values())) < 2:
        return _fit(ac, loads, rank, 0, target_pct, late_policy, rehandle, max_nodes)
    by = {ld["id"]: ld for ld in loads}
    best = None
    for bias in NOSE_BIASES:
        f = _fit(ac, loads, rank, bias, target_pct, late_policy, rehandle, max_nodes)
        e = suffix_errors(ac, f["placed"], by, rank, target_pct)
        score = (len(f["unplaced"]), stuck_count(ac, f["placed"], rank), max(e) > 2 * ac.mac / 100, sum(e))
        if best is None or score < best[0]:
            best = (score, f)
        if score[:3] == (0, 0, False):
            break                           # (every leg within 2 % MAC of the target: good enough)
        if out_of_time():
            break
    return best[1]


_budget = threading.local()     # (per thread: the loader checks plans in worker threads side by side)


def set_deadline(t):
    """Searches stop at this time.monotonic() (None: no limit) and use the best found so far -- check_plan's budget
    (psxhacks' campaign, finding 5b: an overfull Trip leg took minutes). Returns the previous one."""
    old = getattr(_budget, "t", None)
    _budget.t = t
    return old


def deadline():
    return getattr(_budget, "t", None)


def out_of_time():
    t = getattr(_budget, "t", None)
    return t is not None and time.monotonic() > t


class _Placed(dict):
    """{load id: placement} keeping, as it changes, the cells taken per rank and by cargo aboard, so _fit's in_way
    needn't work them out again for every candidate (psxhacks' campaign, finding 5). ver counts the changes."""

    def __init__(self, rank=None, last=1, aboard_ids=()):
        super().__init__()
        self.ver, self.rank, self.last, self.aboard_ids = 0, rank or {}, last, set(aboard_ids)
        self.by_rank, self.aboard, self.aboard_cells = {}, frozenset(), set()

    def _add(self, k, v):
        cells = set(map(tuple, v["cells"]))
        self.by_rank.setdefault(self.rank.get(k, self.last), set()).update(cells)
        if k in self.aboard_ids:
            self.aboard, self.aboard_cells = self.aboard | {k}, self.aboard_cells | cells

    def _drop(self, k):
        v = super().__getitem__(k)
        cells = set(map(tuple, v["cells"]))
        self.by_rank[self.rank.get(k, self.last)] -= cells
        if k in self.aboard_ids:
            self.aboard, self.aboard_cells = self.aboard - {k}, self.aboard_cells - cells

    def __setitem__(self, k, v):
        self.ver += 1
        if k in self:
            self._drop(k)
        super().__setitem__(k, v)
        self._add(k, v)

    def __delitem__(self, k):
        self.ver += 1
        self._drop(k)
        super().__delitem__(k)

    def clear(self):
        self.ver += 1
        super().clear()
        self.by_rank, self.aboard, self.aboard_cells = {}, frozenset(), set()

    def pop(self, k, *d):
        if k in self:
            v = self[k]
            del self[k]
            return v
        return d[0] if d else super().pop(k)

    def update(self, *a, **kw):
        for k, v in dict(*a, **kw).items():
            self[k] = v


def _fit(ac, loads, rank, nose_bias, target_pct=None, late_policy=None, rehandle=False, max_nodes=None):
    rank = rank or {}
    last = max(rank.values(), default=1)

    def early(ld):
        return rank.get(ld["id"], last) < last
    cands = {}
    unplaced = {}
    total = sum(ld["kg"] for ld in loads)
    tgt = target_arm(ac, total, target_pct)
    for ld in loads:
        cs = candidates(ac, ld)
        if ld.get("pin"):
            want = set(ld["pin"].split("+"))
            # one position: the load covers it (a PGA clicked at its first row); several: exactly those
            cs = [c for c in cs if (want <= set(c["positions"]) if len(want) == 1 else set(c["positions"]) == want)]
            if not cs:
                unplaced[ld["id"]] = "DOES NOT FIT AT %s" % ld["pin"]
                continue
        if not cs:
            unplaced[ld["id"]] = why_not(ac, ld)
            continue
        if model.late(ld) or early(ld):
            # last on, first off (or off at an earlier stop): as near a door as it goes
            cs.sort(key=lambda c: (exit_distance(ac, c, nose_bias) if early(ld) else door_distance(ac, c), abs(c["arm"] - tgt),
                                   c["positions"]))
        elif nose_only(c0 := cs[0]) and all(nose_only(c) for c in cs):
            # in by the nose door: as far forward as it goes, so nothing loaded by the side door is in its way
            cs.sort(key=lambda c: (min(x[1] for x in c["cells"]), c["positions"]))
        else:
            # heavy ones near the target
            cs.sort(key=lambda c: (abs(c["arm"] - tgt) * ld["kg"] / 1000.0 + 50 * (len(c["positions"]) - 1),
                                   c["positions"]))
        cands[ld["id"]] = cs
    if rehandle:
        # (rehandling allowed) places walled in by the cargo aboard only after every reachable one
        walls = {tuple(x) for ld in loads if ld.get("aboard") and ld["id"] in cands for x in cands[ld["id"]][0]["cells"]}
        for ld in loads:
            if not ld.get("aboard") and ld["id"] in cands and walls:
                # (and among those, the fewest cargo aboard in the way: less to rehandle)
                cands[ld["id"]].sort(key=lambda c: (c["deck"] != "BULK" and stuck(ac, c, walls),
                                                    _aboard_in_way(ac, c, walls)))
    todo = sorted((ld for ld in loads if ld["id"] in cands),
                  key=lambda ld: (not ld.get("pin"), not nose_only(cands[ld["id"]][0]), rank.get(ld["id"], last),
                                  not model.late(ld), -len(cands[ld["id"]][0]["positions"]), len(cands[ld["id"]]),
                                  -ld["kg"]))
    bulk_max = ac.positions[ac.bulk["pos"]].max_kg
    best = {"placed": {}}
    nodes = [0]
    used = set()
    bulk = [0.0]
    placed = _Placed(rank, last, {x["id"] for x in loads if x.get("aboard")})
    ahead = []                      # cells ahead of nose-only loads: no side-door-only load there

    def blocked(c):
        if c["deck"] != "main" or "nose" in c["doors"]:
            return False
        return any(x in z for z in ahead for x in c["cells"])

    multi = len(set(rank.values())) > 1
    aboard_ids = {x["id"] for x in loads if x.get("aboard")}

    # (psxhacks' campaign, finding 5: one preset on a Trip leg took minutes, in_way rebuilding these sets for every
    # candidate) what's placed, by rank and aboard, worked out once per change of `placed` (its version), not per call
    snap = {"ver": -1}
    stuck_aboard = {}
    ways = {}

    def view():
        if snap["ver"] != placed.ver:
            snap.update(ver=placed.ver, by_rank=placed.by_rank, later={}, aboard=placed.aboard,
                        aboard_cells=placed.aboard_cells)
        return snap

    def later(v, r):
        if r not in v["later"]:
            v["later"][r] = set().union(*[cs for rr, cs in v["by_rank"].items() if rr > r])
        return v["later"][r]

    def way_of(c):
        k = id(c)
        if k not in ways:
            ways[k] = (c, set().union(*[_path(ac, c, d) for d in c["doors"] if d in ("nose", "side", "FWD", "AFT")]))
        return ways[k][1]

    def in_way(ld, c):
        """Multi-stop: here it would stand in the way of a load already placed for an earlier stop, or be stuck
        behind one for a later stop -- or (the next leg) behind cargo already aboard, which can't move."""
        if ld.get("pin"):
            return False                # (pinned where the crew wants it: a rehandling warning, not refused)
        v = view()
        if aboard_ids and not rehandle and v["aboard_cells"]:
            k = (id(c), v["aboard"])
            if k not in stuck_aboard:
                stuck_aboard[k] = (c, stuck(ac, c, v["aboard_cells"]))
            if stuck_aboard[k][1]:
                return True
        if not multi:
            return False
        r = rank.get(ld["id"], last)
        # (rehandle "loose": cargo aboard may come off for it at its stop too -- psxhacks' campaign, seed 10 leg 2:
        # room left only behind through cargo, nothing offered; check_plan tries it when the strict way finds nothing)
        lat = later(v, r) - v["aboard_cells"] if rehandle == "loose" else later(v, r)
        if stuck(ac, c, lat):
            return True
        mine = set(map(tuple, c["cells"]))
        for j, cj in placed.items():
            rj = rank.get(j, last)
            # (only one whose way out this place touches can become stuck by it)
            if rj < r and mine & way_of(cj) and not (rehandle == "loose" and j in aboard_ids) and \
                    stuck(ac, cj, mine | later(v, rj)):
                return True
        return False

    # (psxhacks: a plan with room only behind the cargo aboard searched its whole node budget, every bias, before the
    # rehandle offer -- 7 s of each check) a bound: the cells the loads still to place need at least can't be more
    # than the free cells any of them could still take (behind the cargo aboard: none, unless rehandling)
    fixed = {}
    for ld in todo:
        if ld.get("aboard") and len(cands[ld["id"]]) == 1:
            fixed[ld["id"]] = {tuple(x) for x in cands[ld["id"]][0]["cells"]}
    wall = set().union(*fixed.values()) if (not rehandle and len(fixed) == len(aboard_ids)) else set()
    room, need = set(), [0] * (len(todo) + 1)
    for n in range(len(todo) - 1, -1, -1):
        ld = todo[n]
        cs = cands[ld["id"]]
        if any(c["deck"] == "BULK" for c in cs):
            need[n] = need[n + 1]
            continue
        ok = [c for c in cs if ld.get("pin") or ld["id"] in fixed or not wall or not stuck(ac, c, wall)]
        need[n] = need[n + 1] + min((len(c["cells"]) for c in ok), default=0)
        for c in ok:
            room.update(tuple(x) for x in c["cells"])

    late = [False]

    def go(k):
        nodes[0] += 1
        if len(placed) > len(best["placed"]):
            best["placed"] = dict(placed)
        if k == len(todo):
            return True
        if need[k] > len(room) - len(used & room):
            return False
        if nodes[0] > (max_nodes or MAX_NODES) or late[0] or (nodes[0] & 255 == 0 and out_of_time()):
            # (psxhacks 2026-11-29) once out of time, every node gives up -- not just the one that looked:
            # the others went on searching, and preset_around took 40-80 s on its 35 s budget
            late[0] = True
            return False
        ld = todo[k]
        for c in cands[ld["id"]]:
            if c["deck"] == "BULK":
                if bulk[0] + ld["kg"] > bulk_max:
                    continue
                bulk[0] += ld["kg"]
                placed[ld["id"]] = c
                if go(k + 1):
                    return True
                bulk[0] -= ld["kg"]
                del placed[ld["id"]]
                continue
            if any(x in used for x in c["cells"]) or blocked(c) or in_way(ld, c):
                continue
            used.update(c["cells"])
            placed[ld["id"]] = c
            if nose_only(c):
                ahead.append(nose_path(c))
            if go(k + 1):
                return True
            if nose_only(c):
                ahead.pop()
            used.difference_update(c["cells"])
            del placed[ld["id"]]
        return False

    if not go(0):
        # no complete placement: greedily place what we can, the rest is reported
        used.clear()
        ahead.clear()
        bulk[0] = 0.0
        placed.clear()
        for ld in todo:
            for c in cands[ld["id"]]:
                if c["deck"] == "BULK":
                    if bulk[0] + ld["kg"] <= bulk_max:
                        bulk[0] += ld["kg"]
                        placed[ld["id"]] = c
                        break
                elif not any(x in used for x in c["cells"]) and not blocked(c) and not in_way(ld, c):
                    used.update(c["cells"])
                    placed[ld["id"]] = c
                    if nose_only(c):
                        ahead.append(nose_path(c))
                    break
            else:
                walled = aboard_ids and any(c["deck"] != "BULK" and not any(x in used for x in c["cells"]) and
                                            not blocked(c) for c in cands[ld["id"]])
                unplaced[ld["id"]] = "NO ROOM REACHABLE PAST THE CARGO ABOARD" if walled else "NO ROOM LEFT"
    by = {ld["id"]: ld for ld in loads}
    _balance(ac, placed, cands, by, ahead, blocked, rank=rank, target_pct=target_pct)
    if not rank or len(set(rank.values())) <= 1:
        # (FTECH1, 2026-11-27: 13 perishables/mail by the aft side door, ZFW CG 31 %) still far off target: the last
        # on/first off loads may move too -- their place by the door matters less than the CG
        w, arm = balance.weigh(ac, cargo_list(placed, loads), 0)
        tgt = target_pct if target_pct is not None else TARGET_ZFW_PCT
        if late_policy != "door" and abs(ac.pct_mac(arm) - tgt) > LATE_MOVE_PCT:
            before = {i: c["positions"] for i, c in placed.items() if model.late(by[i])}
            _balance(ac, placed, cands, by, ahead, blocked, rank=rank, target_pct=target_pct, late_ok=True)
            moved = sorted(i for i, p in before.items() if placed[i]["positions"] != p)
            return {"placed": dict(placed), "unplaced": unplaced, "late_moved": moved}
    return {"placed": dict(placed), "unplaced": unplaced, "late_moved": []}


def _balance(ac, placed, cands, by, ahead, blocked, rounds=200, rank=None, target_pct=None, late_ok=False):
    """Move loads (not pinned or nose-only ones) to free places, or swap two of the same shape, while that brings the
    ZFW CG nearer the target. Multi-stop: the cargo left aboard after each stop too (the through cargo alone near the
    target, so it's safe on the ground while it goes on first, and while the stop's cargo comes off, and the next leg
    is in limits even if nothing is added), and never so that a load gets stuck behind cargo for a later stop."""
    rank = rank or {}
    last = max(rank.values(), default=1)
    tgt = ac.arm_of_pct(target_pct if target_pct is not None else TARGET_ZFW_PCT)
    ranks = sorted(set(rank.get(i, last) for i in placed)) or [1]
    # per suffix (what's aboard from leg k on: rank >= k): its weight and moment with the empty aircraft
    W = {k: ac.dow_kg + sum(by[i]["kg"] for i in placed if rank.get(i, last) >= k) for k in ranks}
    M = {k: ac.dow_kg * ac.dow_arm + sum(by[i]["kg"] * c["arm"] for i, c in placed.items() if rank.get(i, last) >= k)
         for k in ranks}
    used = {x for c in placed.values() for x in c["cells"]}
    movable = [i for i, c in placed.items() if not by[i].get("pin") and not nose_only(c) and c["deck"] != "BULK"
               and (late_ok or not model.late(by[i]))]
    multi = len(set(rank.values())) > 1
    # (Mats, 2026-11-28: "insane that it first places a ULD there and then complains that it cannot be loaded") never
    # moved where cargo already aboard (the next leg's through cargo, which can't move) is in its way at every door
    aboard = {tuple(x) for i, c in placed.items() if by[i].get("aboard") for x in c["cells"]}

    def walled(c):
        return bool(aboard) and stuck(ac, c, aboard)

    def bad(where):
        """Multi-stop: how many loads are stuck behind cargo for a later stop with these placements changed."""
        return stuck_count(ac, dict(placed, **where), rank) if multi else 0

    def errs(dm=None):
        """Each suffix's CG error (inches) with these moment changes ({id: kg x arm change})."""
        out = []
        for k in ranks:
            m = M[k] + sum(d for i, d in (dm or {}).items() if rank.get(i, last) >= k)
            out.append(abs(m / W[k] - tgt))
        return out

    def cost(dm=None):
        return sum(errs(dm))

    for _ in range(rounds):
        if max(errs()) < 2.0:
            return
        err = cost()
        best = None
        for i in movable:
            cur = placed[i]
            kg = by[i]["kg"]
            free = used - set(cur["cells"])
            for c in cands[i]:
                if c is cur or c["deck"] == "BULK" or any(x in free for x in c["cells"]) or blocked(c) or walled(c):
                    continue
                e = cost({i: kg * (c["arm"] - cur["arm"])})
                if e < err - 0.5 and (best is None or e < best[0]) and bad({i: c}) <= bad({i: cur}):
                    best = (e, "move", i, c)
            for j in movable:
                if j <= i:
                    continue
                cj = placed[j]
                if sorted(cj["positions"]) == sorted(cur["positions"]):
                    continue
                ci2 = next((c for c in cands[i] if c["positions"] == cj["positions"]), None)
                cj2 = next((c for c in cands[j] if c["positions"] == cur["positions"]), None)
                if ci2 is None or cj2 is None or walled(ci2) or walled(cj2):
                    continue
                e = cost({i: by[i]["kg"] * (ci2["arm"] - cur["arm"]), j: by[j]["kg"] * (cj2["arm"] - cj["arm"])})
                if e < err - 0.5 and (best is None or e < best[0]) and \
                        bad({i: ci2, j: cj2}) <= bad({i: cur, j: cj}):
                    best = (e, "swap", i, j, ci2, cj2)
        if best is None:
            return
        moves = [(best[2], best[3])] if best[1] == "move" else [(best[2], best[4]), (best[3], best[5])]
        if best[1] == "move":
            used.difference_update(placed[best[2]]["cells"])
            used.update(best[3]["cells"])
        for i, c in moves:
            d = by[i]["kg"] * (c["arm"] - placed[i]["arm"])
            for k in ranks:
                if rank.get(i, last) >= k:
                    M[k] += d
        for i, c in moves:
            placed[i] = c


def cargo_list(placed, loads):
    """[(kg, arm), ...] of the placed loads."""
    by = {ld["id"]: ld for ld in loads}
    return [(by[i]["kg"], c["arm"]) for i, c in placed.items()]


def zfw(ac, placed, loads):
    return balance.weigh(ac, cargo_list(placed, loads), 0)
