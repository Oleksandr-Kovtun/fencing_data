import unittest

from state import CompetitionState


class StateTest(unittest.TestCase):

    def test_names_are_part_of_state_and_broadcast(self):
        st = CompetitionState()
        q = st.add_listener()
        st.set_names(left_name="Kovtun", left_nat="UKR", bogus="x")
        event, data = q.get_nowait()
        self.assertEqual(event, "state")
        self.assertEqual(data["names"]["left_name"], "Kovtun")
        self.assertEqual(data["names"]["right_name"], "RIGHT")
        self.assertNotIn("bogus", st.get_names())

    def test_full_listener_keeps_receiving_latest(self):
        st = CompetitionState()
        q = st.add_listener()
        for i in range(200):
            st.broadcast("state", {"i": i})
        self.assertIn(q, st._listeners)          # not silently dropped
        items = []
        while not q.empty():
            items.append(q.get_nowait()[1]["i"])
        self.assertEqual(items[-1], 199)


if __name__ == "__main__":
    unittest.main()
