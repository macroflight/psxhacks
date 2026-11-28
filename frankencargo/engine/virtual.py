"""A simulated 747-400F standing in for PSX + frankenpush (Mats: test the whole loading on Flight Centre). It takes
the same `cargo_state` messages frankenpush would, and reports what frankenpush would: door states, whether the doors
and cargo handling system have power, ZFW, CG, fuel. Its electrics start cold and dark: a ground power unit plugged in
(external power AVAIL) or the APU running (its generator AVAIL) powers the doors and the cargo handling system --
Mats's rule, as frankenpush reports it (psxhacks 2026-11-24: any ExtPow/ApuGen AVAIL light, on the ground). A fuel truck
can refuel it at any time -- also when the plan says not to, so the CG can be watched going wrong. Plain dict state."""
from frankencargo.engine import balance

DOOR_MOVE_S = {"nose": 45, "side": 30, "lower_fwd": 20, "lower_aft": 20, "bulk": 15, "entry_1l": 8}
NO_POWER_NEEDED = ("entry_1l",)     # (the passenger door opens by hand)
APU_START_S = 90
REFUEL_KG_S = 1000 / 60.0            # a hydrant dispenser: about a tonne a minute
MAX_PRINTOUTS = 30


def new(ac, fuel_kg=0.0, now=0.0):
    return {"t": now, "ext_power": "off", "apu": "off", "apu_until": None, "apu_gen": False,
            "doors": {d: {"state": "closed", "until": None, "want": "closed"} for d in DOOR_MOVE_S},
            "zfw_kg": float(ac.dow_kg), "cg_pct_mac": round(ac.pct_mac(ac.dow_arm), 2), "fuel_kg": float(fuel_kg),
            "refuel_to": None, "printouts": [], "tipped": False,
            # parked at the origin: on the ground, brake set, engines off, beacon off
            "on_ground": True, "parking_brake": True, "engines": 0, "beacon": False, "flight_until": None,
            "arrival_fuel": None}


def power_ok(v):
    if v["ext_power"] == "available" or v["apu"] == "running":
        return True, None
    if v["apu"] == "starting":
        return False, "APU STARTING"
    return False, "NO GROUND POWER OR APU"


FLIGHT_S = 60                       # (the simulated flight: longer than the loader's AIRBORNE_S)


def control(v, action, now, arrival_fuel=None):
    """A switch on the simulated aircraft: ext_on/ext_off, apu_start/apu_stop, gen_on/gen_off, refuel <kg>,
    refuel_stop. Returns a text for the log, or None if nothing changed."""
    if action == "ext_on" and v["ext_power"] != "available":
        v["ext_power"] = "available"
        return "GROUND POWER UNIT PLUGGED IN: EXTERNAL POWER AVAIL"
    if action == "ext_off" and v["ext_power"] == "available":
        v["ext_power"] = "off"
        return "GROUND POWER UNIT DISCONNECTED"
    if action == "apu_start" and v["apu"] == "off":
        v["apu"], v["apu_until"] = "starting", now + APU_START_S
        return "APU STARTING"
    if action == "apu_stop" and v["apu"] != "off":
        v["apu"], v["apu_until"], v["apu_gen"] = "off", None, False
        return "APU SHUT DOWN"
    if action == "gen_on" and not v["apu_gen"]:
        v["apu_gen"] = True
        return "APU GENERATOR ON"
    if action == "gen_off" and v["apu_gen"]:
        v["apu_gen"] = False
        return "APU GENERATOR OFF"
    if action == "aft_cg" and not v.get("strut"):
        # (Mats: a button to try the tail tip) a pallet breaks loose and rolls aft
        v["forced_tip"] = True
        return "AFT-CG EVENT: AN UNLOCKED PALLET HAS ROLLED AFT"
    if action == "fly" and v.get("on_ground", True) and not v.get("flight_until"):
        # (Mats: try the whole round trip) engines started, beacon on, off we go; the flight takes FLIGHT_S
        v.update(on_ground=False, parking_brake=False, engines=4, beacon=True, flight_until=now + FLIGHT_S,
                 arrival_fuel=arrival_fuel)
        for d in v["doors"].values():
            d["want"] = "closed"
        return "ENGINES STARTED, BEACON ON -- AIRBORNE FOR THE DESTINATION"
    if action == "brake_on" and not v.get("parking_brake"):
        v["parking_brake"] = True
        return "PARKING BRAKE SET"
    if action == "brake_off" and v.get("parking_brake"):
        v["parking_brake"] = False
        return "PARKING BRAKE RELEASED"
    if action == "engines_off" and v.get("engines"):
        v["engines"] = 0
        return "ALL ENGINES SHUT DOWN"
    if action == "engines_on" and not v.get("engines"):
        v["engines"] = 4
        return "ENGINES STARTED"
    if action == "beacon_off" and v.get("beacon"):
        v["beacon"] = False
        return "BEACON OFF"
    if action == "beacon_on" and not v.get("beacon"):
        v["beacon"] = True
        return "BEACON ON"
    if action == "refuel_stop" and v["refuel_to"] is not None:
        v["refuel_to"] = None
        return "REFUELLING STOPPED AT %s KG" % "{:,}".format(round(v["fuel_kg"]))
    return None


def set_zfw(v, zfw_kg, zfw_pct):
    """Like BACARS or a crew typing in a loadsheet: PSX's ZFW and ZFW CG set straight away (to try a made-up load for
    an aircraft already flying)."""
    v["zfw_kg"], v["cg_pct_mac"] = float(zfw_kg), round(float(zfw_pct), 2)
    return "ZFW SET TO %s KG, ZFW CG %.1f %% MAC (LIKE BACARS)" % ("{:,}".format(round(zfw_kg)), zfw_pct)


def refuel(v, to_kg):
    to_kg = max(0.0, min(200000.0, float(to_kg)))
    if abs(to_kg - v["fuel_kg"]) < 1:
        return None
    v["refuel_to"] = to_kg
    return "FUEL TRUCK CONNECTED: %s TO %s KG" % ("REFUELLING" if to_kg > v["fuel_kg"] else "DEFUELLING",
                                                 "{:,}".format(round(to_kg)))


def receive(v, msg):
    """A message Flight Centre sends to "the sim": cargo_state (weights, CG, doors wanted), psx_print."""
    if msg.get("type") == "cargo_state":
        # like PSX: the CG written is the CG with the fuel aboard; the ZFW CG is worked out from it
        from frankencargo.engine import aircraft
        ac = aircraft.load()
        zfw = float(msg["zfw_kg"])
        tanks = balance.fuel_tanks(ac, v["fuel_kg"])
        v["zfw_kg"] = zfw
        v["cg_pct_mac"] = round(balance.zfw_pct_from_gross(ac, zfw, float(msg["cg_pct_mac"]), tanks), 2)
        for d, want in (msg.get("doors") or {}).items():
            if d in v["doors"]:
                v["doors"][d]["want"] = "open" if want in ("open", "opening") else "closed"
    elif msg.get("type") == "psx_print":
        v["printouts"].append({"t": v["t"], "text": msg.get("text", "")})
        del v["printouts"][:-MAX_PRINTOUTS]


def tick(ac, v, now, speed=1):
    """Moves doors, the APU and the fuel truck on; returns texts for the log. speed: the loading's time acceleration
    (Mats: the fuel truck works at it too)."""
    out = []
    dt = max(0.0, now - v["t"])
    v["t"] = now
    if v.get("flight_until") and now >= v["flight_until"]:
        # landed at the destination, taxiing in: the crew sets the brake, shuts down, beacon off
        v.update(on_ground=True, flight_until=None)
        if v.get("arrival_fuel") is not None:
            v["fuel_kg"] = float(v["arrival_fuel"])
        out.append("LANDED AT THE DESTINATION -- TAXIING IN (SET THE PARKING BRAKE, SHUT DOWN, BEACON OFF)")
    if v["apu"] == "starting" and v["apu_until"] is not None and now >= v["apu_until"]:
        v["apu"], v["apu_until"] = "running", None
        out.append("APU RUNNING")
    ok_power, _ = power_ok(v)
    v["doors"].setdefault("entry_1l", {"state": "closed", "until": None, "want": "closed"})
    for name, d in list(v["doors"].items()):
        ok = ok_power or name in NO_POWER_NEEDED
        if d["state"] in ("open", "closed") and d["want"] != d["state"]:
            if ok:
                d["state"], d["until"] = "moving", now + DOOR_MOVE_S[name]
                out.append("%s DOOR %s" % (name.upper().replace("_", " "), "OPENING" if d["want"] == "open"
                                           else "CLOSING"))
        elif d["state"] == "moving" and ok and now >= d["until"]:
            d["state"], d["until"] = d["want"], None
            out.append("%s DOOR %s" % (name.upper().replace("_", " "), d["state"].upper()))
        elif d["state"] == "moving" and not ok:
            d["until"] = (d["until"] or now) + dt                   # (no power: the door stops where it is)
    if v["refuel_to"] is not None:
        step = REFUEL_KG_S * dt * max(1, speed or 1)
        if abs(v["refuel_to"] - v["fuel_kg"]) <= step:
            v["fuel_kg"], v["refuel_to"] = v["refuel_to"], None
            out.append("FUELLING COMPLETE: %s KG ON BOARD" % "{:,}".format(round(v["fuel_kg"])))
        else:
            v["fuel_kg"] += step if v["refuel_to"] > v["fuel_kg"] else -step
    g = gross(ac, v)
    if g["tipped"] and not v["tipped"]:
        out.append("THE AIRCRAFT HAS SAT DOWN ON ITS TAIL!")
    elif v["tipped"] and not g["tipped"]:
        out.append("THE NOSE GEAR IS BACK ON THE GROUND")
    v["tipped"] = g["tipped"]
    return out


def gross(ac, v):
    """Gross weight, its CG and the nose gear load, with the fuel on board."""
    zarm = ac.arm_of_pct(v["cg_pct_mac"])
    w = v["zfw_kg"] + v["fuel_kg"]
    arm = (v["zfw_kg"] * zarm + balance.fuel_moment(ac, v["fuel_kg"])) / w          # (physical: nose gear, tail tip)
    nose = balance.nose_gear_kg(ac, w, arm)
    strut = v.get("strut", False)
    tiedown = v.get("tiedown", False)       # (held down by a nose wheel tiedown, up to what it can take)
    # (the CG reported is PSX's -- ZFW CG plus the fuel's shift -- like PSX's TrueCg)
    psx = v["cg_pct_mac"] + balance.fuel_shift(ac, balance.fuel_tanks(ac, v["fuel_kg"]))
    return {"weight_kg": round(w), "cg_pct_mac": round(psx, 2), "nose_gear_kg": round(nose),
            "tipped": (nose < (-ac.tiedown_max if tiedown else 0) or v.get("forced_tip", False)) and not strut,
            "tip_risk": not strut and balance.ground_check(ac, w, arm, tiedown) is not None,
            "strut": strut, "max_nose_kg": ac.max_nose_kg, "nose_overloaded": nose > ac.max_nose_kg,
            "aft_limit_pct": round(ac.pct_mac(balance.aft_ground_arm(ac, w, tiedown)), 2)}


def telemetry(ac, v):
    """What frankenpush would report, as SimState fields."""
    ok, why = power_ok(v)
    g = gross(ac, v)
    return {"on_ground": v.get("on_ground", True), "parking_brake": v.get("parking_brake", True),
            "engines_running": v.get("engines", 0), "beacon_on": v.get("beacon", False),
            "cargo_loading_allowed": True, "cargo_cg_writable": True, "cargo_power_ok": ok, "cargo_power_text": why,
            "cargo_doors": {d: x["state"] for d, x in v["doors"].items()}, "zfw_kg": v["zfw_kg"],
            "cg_pct_mac": g["cg_pct_mac"], "gross_weight_kg": g["weight_kg"],      # (like PSX: the CG with fuel)
            "fuel_kg": {k: round(x) for k, x in balance.fuel_tanks(ac, v["fuel_kg"]).items()}}


def view(ac, v):
    ok, why = power_ok(v)
    return {"on_ground": v.get("on_ground", True), "parking_brake": v.get("parking_brake", True),
            "engines": v.get("engines", 0), "beacon": v.get("beacon", False), "flying": bool(v.get("flight_until")),
            "ext_power": v["ext_power"], "apu": v["apu"], "apu_gen": v["apu_gen"], "power_ok": ok, "power_why": why,
            "doors": {d: x["state"] for d, x in v["doors"].items()},
            "doors_want": {d: x["want"] for d, x in v["doors"].items()},
            "zfw_kg": round(v["zfw_kg"]), "zfw_pct": v["cg_pct_mac"], "fuel_kg": round(v["fuel_kg"]),
            "refuel_to": v["refuel_to"], "gross": gross(ac, v), "printouts": v["printouts"][-10:]}
