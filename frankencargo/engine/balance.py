"""Weights, CG and limits: fuel by the fuelling order, %MAC, the CG envelope and whether the aircraft stays on its
nose gear on the ground (a 747 freighter loaded aft first sits on its tail; a nose wheel tiedown holds it down)."""


def fuel_tanks(ac, total):
    """{tank: kg} for this much fuel, filled in the aircraft's order (each stage's tanks equally)."""
    cap = {t["tank"]: t["kg"] for t in ac.tanks}
    got = {t: 0.0 for t in cap}
    left = max(0.0, float(total))
    for stage in ac.fuel_order:
        while left > 1e-6:
            open_ = [t for t in stage if cap[t] - got[t] > 1e-6]
            if not open_:
                break
            step = min(min(cap[t] - got[t] for t in open_), left / len(open_))
            for t in open_:
                got[t] += step
            left -= step * len(open_)
    return got


def fuel_moment(ac, total):
    """The fuel's moment by the tank arms -- physical, for the ground checks (see weigh_psx)."""
    arm = {t["tank"]: t["arm"] for t in ac.tanks}
    return sum(kg * arm[t] for t, kg in fuel_tanks(ac, total).items())


def fuel_shift(ac, tanks):
    """How far the fuel ({tank: kg}) moves the CG, % MAC: PSX adds a shift per tank group that depends only on that
    group's kg, whatever the ZFW and its CG (psxhacks' stack measurements, 2026-11-27) -- so Flight Centre does too, and
    its CG with fuel is PSX's. Unknown tanks count as the centre tank."""
    if not tanks:
        return 0.0
    group_of = {t: g for g, (ts, _) in ac.fuel_shift.items() for t in ts}
    kg = {}
    for t, x in tanks.items():
        g = group_of.get(t, "CWT")
        kg[g] = kg.get(g, 0.0) + x
    return sum(_interp(ac.fuel_shift[g][1], x) for g, x in kg.items() if g in ac.fuel_shift and x > 0)


def fuel_breakpoints(ac, a, b):
    """The fuel loads between a and b where the CG's course changes (a tank filling up), plus a and b: checking these
    checks every fuel load in between (the CG moves in a straight line between them)."""
    lo, hi = sorted((max(0.0, a), max(0.0, b)))
    out, total = {lo, hi}, 0.0
    cap = {t["tank"]: t["kg"] for t in ac.tanks}
    got = {t: 0.0 for t in cap}
    for stage in ac.fuel_order:
        while True:
            open_ = [t for t in stage if cap[t] - got[t] > 1e-6]
            if not open_:
                break
            step = min(cap[t] - got[t] for t in open_)
            for t in open_:
                got[t] += step
            total += step * len(open_)
            if lo < total < hi:
                out.add(total)
    return sorted(out)


def psx_cg_pct(ac, zfw_kg, zfw_pct, tanks):
    """The CG to write into PSX's TrueCg: PSX takes it as the CG with the fuel aboard now and works its ZFW CG out
    from it -- the ZFW CG plus the fuel's shift (fuel_shift; {tank: kg}, frankenpush's fuel_kg)."""
    return zfw_pct + fuel_shift(ac, tanks)


def zfw_pct_from_gross(ac, zfw_kg, gross_pct, tanks):
    """The ZFW CG (%MAC) behind a CG with fuel -- what PSX reports (TrueCg) -- given the fuel tank by tank; the inverse
    of psx_cg_pct."""
    return gross_pct - fuel_shift(ac, tanks)


def weigh(ac, cargo, fuel):
    """(weight kg, CG arm) of the aircraft with this cargo -- [(kg, arm), ...] -- and fuel."""
    w = ac.dow_kg + fuel + sum(kg for kg, _ in cargo)
    m = ac.dow_kg * ac.dow_arm + fuel_moment(ac, fuel) + sum(kg * arm for kg, arm in cargo)
    return w, m / w


def weigh_psx(ac, cargo, fuel, tanks=None):
    """(weight kg, CG arm) as PSX -- and so its FMC, for the take-off trim -- works it out: the ZFW CG plus the fuel's
    shift (fuel_shift). For the take-off CG and its limits; the ground checks (nose gear, tail tip) stay physical
    (weigh): PSX's shift doesn't depend on the weight, the real aircraft's balance does, and PSX never tips. tanks
    ({tank: kg}, PSX's own when known): the shift from where the fuel really is, not the fill order's model
    (psxhacks, MACRO 2026-11-29: reserves full and M2/M3 70 % -- the model put 1.7 % MAC forward of PSX's TOW CG)."""
    zw, zarm = weigh(ac, cargo, 0)
    if fuel <= 0:
        return zw, zarm
    return zw + fuel, ac.arm_of_pct(ac.pct_mac(zarm) + fuel_shift(ac, tanks or fuel_tanks(ac, fuel)))


def nose_gear_kg(ac, w, arm):
    """The nose gear's share of the weight (negative: the tail is on the ground)."""
    return w * (ac.main_arm - arm) / (ac.main_arm - ac.nose_arm)


def ground_check(ac, w, arm, tiedown=False, jack=False):
    """None if the aircraft stands safely on its nose gear (or the tiedown holds it), else why not. jack: a nose gear
    jack is under the nose axle (unloading with no safe order otherwise): the forward ground limit is relaxed."""
    nose = nose_gear_kg(ac, w, arm)
    if nose > ac.max_nose_kg and not jack:
        return "NOSE GEAR OVERLOADED: %s KG (MAX %s)" % ("{:,}".format(round(nose)), "{:,}".format(ac.max_nose_kg))
    if ac.pct_mac(arm) < ac.fwd_ground_pct and not jack:
        return "CG %.1f%% MAC FORWARD OF THE GROUND LIMIT %.1f" % (ac.pct_mac(arm), ac.fwd_ground_pct)
    if tiedown:
        if nose < -ac.tiedown_max:
            return "TAIL TIP: NOSE TIEDOWN OVERLOADED (%.0f KG UP)" % -nose
        return None
    if nose < ac.min_nose_share * w:
        return "TAIL TIP RISK: NOSE GEAR %.0f KG (MIN %.0f)" % (nose, ac.min_nose_share * w)
    return None


def aft_ground_arm(ac, w, tiedown=False):
    """The aft-most CG arm safe on the ground at this weight."""
    span = ac.main_arm - ac.nose_arm
    if tiedown:
        return ac.main_arm + ac.tiedown_max * span / w
    return ac.main_arm - ac.min_nose_share * span


def fwd_ground_arm(ac, w):
    """The forward-most CG arm on the ground at this weight: the forward ground limit, or the nose gear's maximum load
    if that bites first."""
    span = ac.main_arm - ac.nose_arm
    return max(ac.arm_of_pct(ac.fwd_ground_pct), ac.main_arm - ac.max_nose_kg * span / w)


def _interp(table, w):
    if w <= table[0][0]:
        return table[0][1]
    for (w0, v0), (w1, v1) in zip(table, table[1:]):
        if w <= w1:
            return v0 + (v1 - v0) * (w - w0) / (w1 - w0)
    return table[-1][1]


def limits(ac, kind, w):
    env = ac.envelope[kind]
    return _interp(env["fwd"], w), _interp(env["aft"], w)


NEAR_LIMIT_PCT = 2.0      # (Mats) a CG closer than this to a limit gets a caution: an overweight ULD nobody spotted
                          # could take it out


def near_limit(ac, kind, w, arm, margin=NEAR_LIMIT_PCT):
    """A caution if the kind's ("zfw"/"tow") CG is inside its limits but within margin % MAC of one, else None."""
    pct = ac.pct_mac(arm)
    fwd, aft = limits(ac, kind, w)
    if fwd <= pct < fwd + margin:
        return "%s CG %.1f %%MAC NEAR FWD LIMIT %.1f" % ("TOW" if kind == "tow" else "ZFW", pct, fwd)
    if aft - margin < pct <= aft:
        return "%s CG %.1f %%MAC NEAR AFT LIMIT %.1f" % ("TOW" if kind == "tow" else "ZFW", pct, aft)
    return None


def envelope_check(ac, kind, w, arm):
    """None if within the kind's ("zfw"/"tow") weight and CG limits, else why not."""
    top = ac.mzfw if kind == "zfw" else ac.mtow
    if w > top + 0.5:
        return "%s %.0f KG OVER MAX %.0f" % (kind.upper(), w, top)
    pct = ac.pct_mac(arm)
    fwd, aft = limits(ac, kind, w)
    if pct < fwd - 1e-9:
        return "%s CG %.1f%% MAC FORWARD OF LIMIT %.1f" % (kind.upper(), pct, fwd)
    if pct > aft + 1e-9:
        return "%s CG %.1f%% MAC AFT OF LIMIT %.1f" % (kind.upper(), pct, aft)
    return None
