"""frankencargo's shared-cockpit protocol: messages, the election, STATE/DELTA."""
import unittest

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


if __name__ == "__main__":
    unittest.main()
