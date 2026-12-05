"""frankencargo's shared-cockpit protocol: messages, the election, STATE/DELTA."""
import threading
import unittest
from unittest import mock

from frankencargo import cluster, trip as trip_mod

A = "00000000-0000-4000-8000-000000000001"     # (the lowest)
B = "00000000-0000-4000-8000-000000000002"
C = "00000000-0000-4000-8000-000000000003"


class TestMessages(unittest.TestCase):
    """Encoding and parsing."""

    def test_blob_round_trip_and_compression(self):
        """Check blobs round-trip and big ones get compressed."""
        small = {"a": 1}
        self.assertTrue(cluster.encode(small).startswith("j"))
        big = {"events": [{"id": i, "text": "LOADING STARTED"} for i in range(500)]}
        blob = cluster.encode(big)
        self.assertTrue(blob.startswith("z"))
        self.assertEqual(cluster.decode(blob), big)

    def test_parse(self):
        """Check message parsing."""
        self.assertEqual(cluster.parse(cluster.message(A, "HELLO", "j{}")), (A, "HELLO", "j{}"))
        self.assertIsNone(cluster.parse("not-a-uuid:HELLO:x"))
        self.assertIsNone(cluster.parse(A + ":BOGUS:x"))


class TestElection(unittest.TestCase):
    """Who runs the cargo."""

    def test_alone_becomes_active_after_a_minute(self):
        """Check a lone instance becomes active after a minute."""
        e = cluster.Election(B, now=0)
        self.assertIsNone(e.tick(now=30))
        self.assertEqual(e.role, "unknown")
        self.assertEqual(e.tick(now=61), "active")

    def test_sees_an_active_one(self):
        """Check an instance follows an active one while it is heard."""
        e = cluster.Election(A, now=0)
        self.assertEqual(e.heard(C, {"role": "active"}, now=5), "passive")
        self.assertIsNone(e.tick(now=40))                      # (C heard 35 s ago: still active)
        self.assertEqual(e.tick(now=66), "active")             # (C silent for over a minute: gone)

    def test_lowest_takes_over_when_the_active_goes(self):
        """Check the lowest uuid takes over when the active goes."""
        a, b = cluster.Election(A, now=0), cluster.Election(B, now=0)
        for e, other in ((a, B), (b, A)):
            e.heard(other, {"role": "unknown"}, now=1)
            e.heard(C, {"role": "active"}, now=2)
        self.assertEqual((a.role, b.role), ("passive", "passive"))
        for t in range(3, 61, 10):              # (A and B keep saying hello, C has gone)
            a.heard(B, {"role": "passive"}, now=t)
            b.heard(A, {"role": "passive"}, now=t)
        self.assertIsNone(a.tick(now=61))                      # (C heard 59 s ago)
        self.assertEqual(a.tick(now=63), "active")
        self.assertIsNone(b.tick(now=63))                      # (A is lower)
        self.assertEqual(b.heard(A, {"role": "active"}, now=63), None)
        self.assertEqual(b.role, "passive")

    def test_any_message_keeps_the_active(self):
        """Check any message keeps the active one alive."""
        e = cluster.Election(B, now=0)
        e.heard(A, {"role": "active"}, now=1)
        for t in range(31, 200, 30):                           # (only its STATE/DELTA, no HELLO)
            e.seen(A, now=t)
            self.assertIsNone(e.tick(now=t + 29))
        self.assertEqual(e.role, "passive")

    def test_two_actives_the_higher_gives_way(self):
        """Check the higher of two actives gives way."""
        e = cluster.Election(B, now=0)
        e.tick(now=61)
        self.assertEqual(e.role, "active")
        self.assertIsNone(e.heard(C, {"role": "active"}, now=62))     # (C is higher: we stay)
        self.assertEqual(e.heard(A, {"role": "active"}, now=63), "passive")


class TestDuplicateId(unittest.TestCase):
    """Another frankencargo with our uuid: we take a new one."""

    def test_our_own_id_heard_takes_a_new_one(self):
        """Check a message under our own uuid gives us a new uuid, kept by the app."""
        class App:  # pylint: disable=too-few-public-methods
            """Just enough of frankencargo's App."""

            psx_link = None
            saved = []

            def uuid_changed(self, me):
                """Note the new uuid."""
                self.saved.append(me)

        app = App()
        node = cluster.Node(app, A)
        node.received(cluster.message(A, "HELLO", cluster.encode({"role": "active", "seq": 1})))
        self.assertNotEqual(node.me, A)
        self.assertEqual((node.election.me, app.saved), (node.me, [node.me]))
        # (the other one, still on A, is now heard as a peer)
        node.election.heard(A, {"role": "active", "seq": 1})
        self.assertIn(A, node.election.peers)


class TestStateAndDelta(unittest.TestCase):
    """A passive's Trip follows the active's through STATE and DELTA."""

    def test_delta_follows_and_clock_alone_is_no_change(self):
        """Check DELTAs follow on and a clock alone is no change."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        snap = cluster.Snapshot()
        passive = cluster.apply_state(cluster.decode(cluster.encode(snap.full(t.data))))
        self.assertIsNone(snap.delta(t.data))
        t.flight(1)["loading"] = {"t": 10.0, "wall": 1.0, "phase": "loading", "trace": [1, 2, 3]}
        t.log(1, "info", "LOADING STARTED")
        d = cluster.decode(cluster.encode(snap.delta(t.data)))
        self.assertIn("flight1", d["set"])
        self.assertNotIn("trace", d["set"]["flight1"]["loading"])
        self.assertTrue(cluster.apply_delta(passive, d))
        self.assertEqual([e["text"] for e in passive["flights"][0]["events"]], ["LOADING STARTED"])
        self.assertEqual(passive["seq"], t.seq)
        t.flight(1)["loading"]["t"] = 20.0                       # (only the clock)
        self.assertIsNone(snap.delta(t.data))
        t.flight(1)["loading"]["phase"] = "done"
        t.changed()
        d = snap.delta(t.data)
        self.assertEqual(d["set"]["flight1"]["loading"]["t"], 20.0)
        stale = dict(d, base=d["base"] - 5)
        # (doesn't follow on: wait for a STATE)
        self.assertFalse(cluster.apply_delta(passive, stale))
        self.assertTrue(cluster.apply_delta(passive, d))

    def test_fuel_figures_alone_are_no_change(self):
        """Check the fuel on board moving is no DELTA, the fuelling's state changing is."""
        t = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        t.flight(1)["loading"] = {"t": 1.0, "wall": 1.0, "phase": "loading",
                                  "fuel": {"state": "unknown", "ref": 30516, "kg": 30516,
                                           "rise_at": None}}
        snap = cluster.Snapshot()
        snap.full(t.data)
        fuel = t.flight(1)["loading"]["fuel"]
        fuel["kg"], fuel["ref"] = 30508, 30508                   # (the APU burning fuel)
        self.assertIsNone(snap.delta(t.data))
        fuel["kg"], fuel["ref"], fuel["rise_at"], fuel["state"] = 32000, 32000, 5.0, "fuelling"
        d = snap.delta(t.data)
        self.assertEqual(d["set"]["flight1"]["loading"]["fuel"]["kg"], 32000)


class _Link:  # pylint: disable=too-few-public-methods
    """The PSX link as Node uses it: what it would send."""

    def __init__(self):
        """Start connected, nothing sent."""
        self.state = type("S", (), {"connected": True})()
        self.sent = []

    def send_addon(self, payload):
        """Note a message's kind."""
        self.sent.append(payload.split(":")[1])


class _App:  # pylint: disable=too-few-public-methods
    """Just enough of frankencargo's App for Node.tick()."""

    def __init__(self):
        """A new Trip, a PSX link."""
        self.trip = trip_mod.Trip(trip_mod.new_trip("ESSA-EHAM-KJFK"))
        self.loader = type("L", (), {"lock": threading.Lock()})()
        self.psx_link = _Link()
        self.name, self.version = "TEST", "0"

    def set_role(self, role):
        """(roles are set on the election in these tests)"""


class TestSharingOnlyWithListeners(unittest.TestCase):
    """The active one sends STATE and DELTA only while another frankencargo is heard."""

    def tick(self, node, now):
        """Run node.tick() at the time now; return the kinds it sent."""
        link = node.app.psx_link
        link.sent = []
        with mock.patch.object(cluster.time, "time", return_value=now):
            node.tick()
        return link.sent

    def test_alone_only_hellos_then_a_state_for_a_newcomer(self):
        """Check a lone active one sends HELLOs only; a passive turning up gets a STATE at once."""
        node = cluster.Node(_App(), A)
        node.election.role = "active"
        sent = []
        for now in range(1000, 1300):
            node.app.trip.log(1, "info", f"LINE {now}")       # (a change every second)
            sent += self.tick(node, now)
        self.assertEqual(set(sent), {"HELLO"})
        self.assertEqual(len(sent), 6)                        # (at the start, then each minute)
        with mock.patch.object(cluster.time, "time", return_value=1300):
            node.received(cluster.message(B, "HELLO", cluster.encode(
                {"role": "unknown", "seq": 0})))
        self.assertEqual(self.tick(node, 1300), ["HELLO", "STATE"])     # (who's active, first)
        node.app.trip.log(1, "info", "LINE")
        self.assertEqual(self.tick(node, 1302), ["DELTA"])
        # B goes silent: after LISTENERS_S nothing but HELLOs again
        quiet = 1300 + cluster.LISTENERS_S + 1
        node.app.trip.log(1, "info", "LINE")
        self.assertNotIn("DELTA", self.tick(node, quiet) + self.tick(node, quiet + 1))
        # ... and when it's back (known: no newcomer), it gets a STATE before any DELTA
        with mock.patch.object(cluster.time, "time", return_value=quiet + 10):
            node.received(cluster.message(B, "HELLO", cluster.encode(
                {"role": "passive", "seq": node.app.trip.seq})))
        node.app.trip.log(1, "info", "LINE")
        self.assertEqual(self.tick(node, quiet + 10), ["HELLO", "STATE"])

    def test_state_every_state_s_with_a_listener(self):
        """Check a listened-to active one repeats the STATE every STATE_S, not every minute."""
        node = cluster.Node(_App(), A)
        node.election.role = "active"
        sent = []
        for now in range(1000, 1030 + 2 * int(cluster.STATE_S)):
            if now % 60 == 0:
                node.election.heard(B, {"role": "passive", "seq": 0}, now=now)
            sent += self.tick(node, now)
        self.assertEqual(sent.count("STATE"), 3)


if __name__ == "__main__":
    unittest.main()
