"""
Cup IDs follow the Arduino's numbering: by level, bottom-left cup
is 0, left to right along a row, then the next row up. Cups are
numbered when racked and again after every rearrangement.

    cd software && python3 -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from game_engine import GameEngine  # noqa: E402
from layouts import rack_layouts  # noqa: E402


def level_ordered(positions):
    """True if ids run bottom row first, left to right in a row."""

    keys = [(round(p.y, 3), round(p.x, 3)) for p in positions]
    return keys == sorted(keys)


class LayoutOrderTest(unittest.TestCase):
    def test_every_layout_is_in_level_order(self):
        for name, offsets in rack_layouts.items():
            keys = [(round(p.dy, 3), round(p.dx, 3)) for p in offsets]
            with self.subTest(layout=name):
                self.assertEqual(keys, sorted(keys))

    def test_triangle_10_rows(self):
        offsets = rack_layouts["triangle_10"]
        rows = [[0, 1, 2, 3], [4, 5, 6], [7, 8], [9]]

        for row in rows:
            dys = {round(offsets[i].dy, 3) for i in row}
            self.assertEqual(len(dys), 1)

            dxs = [offsets[i].dx for i in row]
            self.assertEqual(dxs, sorted(dxs))

        bottoms = [offsets[row[0]].dy for row in rows]
        self.assertEqual(bottoms, sorted(bottoms))


class EngineCupIdTest(unittest.TestCase):
    def assert_level_ids(self, engine):
        """Active IDs are the formation spots, in level order."""

        spots = engine.formation_positions
        self.assertEqual(sorted(spots), list(range(len(spots))))
        self.assertTrue(level_ordered(
            [spots[i] for i in sorted(spots)]
        ))

        for cup_id, position in engine.active.items():
            self.assertEqual(position, spots[cup_id])

    def test_racked_formations_numbered_by_level(self):
        for formation in ("triangle_10", "triangle_6"):
            with self.subTest(formation=formation):
                engine = GameEngine(start_formation=formation)
                self.assert_level_ids(engine)
                self.assertEqual(
                    sorted(engine.active),
                    list(range(len(engine.active))),
                )

    def test_hit_cup_leaves_gap(self):
        engine = GameEngine(start_formation="triangle_6")
        engine.execute(engine.plan_cup_removal(2))

        self.assertEqual(sorted(engine.active), [0, 1, 3, 4, 5])
        self.assertEqual(list(engine.parked), [2])
        self.assert_level_ids(engine)

    def test_rearrangement_renumbers_cups(self):
        engine = GameEngine(start_formation="triangle_6")
        engine.execute(engine.plan_cup_removal(0))
        engine.execute(engine.plan_rearrangement("backpack_kid_5"))

        self.assertEqual(engine.layout_name, "backpack_kid_5")
        self.assertEqual(sorted(engine.active), [0, 1, 2, 3, 4])
        self.assert_level_ids(engine)

        # The parked cup is numbered after the active ones.
        self.assertEqual(list(engine.parked), [5])
        self.assertEqual(
            [c for c in engine.occupancy.values() if c is not None],
            [5],
        )

        snapshot = engine.snapshot()
        ids = [cup["id"] for cup in snapshot["cups"]]
        self.assertEqual(len(ids), len(set(ids)))

        for cup in snapshot["cups"]:
            if cup["status"] == "active":
                self.assertEqual(cup["formation_index"], cup["id"])

        self.assertEqual(
            [spot["cup_id"] for spot in snapshot["spots"]],
            [spot["index"] for spot in snapshot["spots"]],
        )

    def test_triangle_10_down_to_triangle_6(self):
        engine = GameEngine(start_formation="triangle_10")

        for cup_id in (9, 8, 7, 0):
            engine.execute(engine.plan_cup_removal(cup_id))

        engine.execute(engine.plan_rearrangement("triangle_6"))

        self.assertEqual(sorted(engine.active), list(range(6)))
        self.assert_level_ids(engine)
        self.assertEqual(sorted(engine.parked), [6, 7, 8, 9])

        # New IDs drive the next removal: cup 1 is triangle_6's
        # middle bottom cup.
        engine.execute(engine.plan_cup_removal(1))
        self.assertNotIn(1, engine.active)
        self.assertIn(1, engine.parked)


if __name__ == "__main__":
    unittest.main()
