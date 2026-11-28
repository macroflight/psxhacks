"""The aircraft frankencargo loads: the simulated 747-400F (engine/virtual.py) or PSX (step 3).

Both look the same to the loader: `state` with what the aircraft reports (the field names Flight
Centre's cargo loader used for frankenpush's telemetry), and `send(msg)` taking the messages Flight
Centre sent frankenpush -- `{"type": "cargo_state", "zfw_kg", "cg_pct_mac", "doors"}` and
`{"type": "psx_print", "text"}`. So the ported loader logic stays as it was, and only the link
knows the aircraft.
"""
import textwrap
import time
import unicodedata

from frankencargo.engine import aircraft, virtual  # pylint: disable=no-name-in-module

PRINTER_WIDTH = 40                  # PSX's printer: 40 characters a line
_ASCII_SPELLINGS = str.maketrans({"Æ": "AE", "Ø": "O", "Œ": "OE", "Ð": "D", "Þ": "TH", "Ł": "L"})


def printer_text(text):
    r"""Make text as PSX's printer takes it.

    Upper case ASCII, no "^" (frankenprint's line break), lines wrapped at PRINTER_WIDTH, joined
    with "\n".
    """
    text = str(text or "").upper().translate(_ASCII_SPELLINGS)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = "".join(ch if ch.isprintable() and ch != "^" else " " for ch in line)
        lines.extend(textwrap.wrap(line.strip(), PRINTER_WIDTH) or [""])
    return "\n".join(lines)


def frame(lines, heading="LOADMASTER"):
    """Put printer lines between a "= HEADING =" rule and a plain one.

    As Flight Centre printed them.
    """
    text = printer_text("\n".join(lines))
    return "\n".join(["", f" {heading} ".center(PRINTER_WIDTH, "="), "", text, "",
                      "=" * PRINTER_WIDTH, ""])


class AircraftState:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """What the aircraft reports (None: not known)."""

    def __init__(self):
        """Start with nothing known."""
        self.connected = False
        self.tail_number = None
        self.is_freighter = None
        self.weight_unit = None
        self.on_ground = None
        self.parking_brake = None
        self.engines_running = None
        self.beacon_on = None
        self.cargo_loading_allowed = False
        self.cargo_cg_writable = False
        self.cargo_power_ok = None
        self.cargo_power_text = None
        self.cargo_doors = None
        self.zfw_kg = None
        self.cg_pct_mac = None          # PSX's TrueCg: the CG with the fuel aboard
        self.gross_weight_kg = None
        self.fuel_kg = None             # {tank: kg}
        self.updated_at = 0.0


class VirtualLink:
    """The simulated 747-400F: switches, a fuel truck, doors, a printer.

    Saved with the Trip ({"v", "log"}).
    """

    simulated = True

    def __init__(self, saved=None, tail="N744SIM"):
        """Make a new simulated aircraft, or resume the one saved with the Trip."""
        self.state = AircraftState()
        self.v = virtual.new(aircraft.load(), 0.0, time.time())
        self.log = []
        if saved and saved.get("v"):
            self.v = saved["v"]
            self.v["t"] = time.time()                 # (no catching up on the time we were down)
            self.log = list(saved.get("log") or [])
        self.tail = tail
        self.apply()

    def saved(self):
        """Return what goes into the Trip file."""
        return {"v": self.v, "log": self.log[-50:]}

    def apply(self):
        """Copy the simulated aircraft's telemetry into state."""
        for k, x in virtual.telemetry(aircraft.load(), self.v).items():
            setattr(self.state, k, x)
        self.state.connected, self.state.is_freighter = True, True
        self.state.tail_number = self.tail
        self.state.updated_at = time.time()

    def fuel_total(self):
        """Return the fuel aboard (kg)."""
        return self.v["fuel_kg"]

    def send(self, msg):
        """Pass a message (cargo_state, psx_print) to the simulated aircraft."""
        virtual.receive(self.v, msg)
        self.apply()
        return True

    def tick(self, now, speed=1):
        """Move the doors, APU and fuel truck on: return texts for the log.

        The fuel truck works at the loading's time acceleration (speed).
        """
        out = virtual.tick(aircraft.load(), self.v, now, speed)
        for text in out:
            self.log.append({"t": now, "text": text})
        del self.log[:-200]
        self.apply()
        return out

    def control(self, action, kg=None, pct=None):
        """Work a switch (or the fuel truck, or a ZFW and CG set like BACARS).

        Return the log text, or None.
        """
        now = time.time()
        if action == "zfw":
            text = virtual.set_zfw(self.v, kg, pct)
        elif action == "refuel":
            text = virtual.refuel(self.v, kg)
        else:
            text = virtual.control(self.v, action, now, kg)
        if text:
            self.log.append({"t": now, "text": text})
            del self.log[:-200]
        self.apply()
        return text

    def view(self):
        """Return the simulated aircraft for the web UI, with its recent log."""
        return dict(virtual.view(aircraft.load(), self.v), log=self.log[-40:])
