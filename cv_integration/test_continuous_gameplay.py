import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import numpy as np

from continuous_gameplay import GameplayStream, save_events


class GameplayTests(unittest.TestCase):
    def test_timeout_ends_unconfirmed_attempt_without_marking_miss(self):
        detector=Mock();detector.update.return_value=None
        game=GameplayStream(detector,attempt_seconds=8.)
        frame=np.zeros((20,20,3),np.uint8)
        game.begin_throw(frame,0.)
        game.update(frame,.1,1)
        game.update(frame,8.,2)
        self.assertFalse(game.active)
        self.assertEqual(game.events[-1]['type'],'no_confirmation')
        self.assertEqual(game.events[-1]['reason'],'attempt_timeout')
        self.assertEqual(detector.update.call_count,1)

    def setUp(self):
        self.detector = Mock()
        self.detector.update.return_value = None
        self.game = GameplayStream(self.detector)
        self.frame = np.zeros((20, 20, 3), np.uint8)

    def test_retained_ball_cannot_publish_duplicate_without_new_throw(self):
        decision = {"result": "make", "event": {"opening_id": 3}}
        self.detector.update.return_value = decision
        self.game.begin_throw(self.frame, 0.)
        first = self.game.update(self.frame, .1, 1)
        for i in range(2, 102):
            self.assertIsNone(self.game.update(self.frame, i * .1, i))
        self.assertEqual(first["throw_id"], 1)
        self.assertIs(self.game.display_result, first)
        self.assertEqual(self.detector.update.call_count, 1)
        self.assertFalse(self.game.active)

    def test_retrieval_frames_ignored_then_second_throw_scores(self):
        self.detector.update.return_value = {"result": "make"}
        self.game.begin_throw(self.frame, 0.)
        self.game.update(self.frame, .1, 1)
        self.game.update(self.frame, .2, 2)
        self.game.begin_throw(self.frame, .2)
        self.assertIsNone(self.game.display_result)
        second = self.game.update(self.frame, .3, 3)
        self.assertEqual(second["throw_id"], 2)
        self.assertEqual(self.detector.reset_shot.call_count, 2)

    def test_unconfirmed_attempt_ends_without_inventing_a_miss(self):
        self.game.begin_throw(self.frame, 0.)
        self.game.update(self.frame, .1, 1)
        self.game.end_throw(.2)
        self.assertEqual(self.game.events[-1]["type"], "no_confirmation")
        self.assertEqual(self.game.display_result["type"], "no_confirmation")
        self.assertFalse(self.game.active)
        self.game.begin_throw(self.frame, .3)
        self.assertEqual(self.game.throw_id, 2)
        self.assertTrue(self.game.active)

    def test_cannot_restart_an_active_throw(self):
        self.game.begin_throw(self.frame, 0.)
        with self.assertRaises(ValueError):
            self.game.begin_throw(self.frame, .1)

    def test_rejects_nonmonotonic_frames_even_while_waiting(self):
        self.game.update(self.frame, .1, 1)
        with self.assertRaises(ValueError):
            self.game.update(self.frame, .1, 2)
        with self.assertRaises(ValueError):
            self.game.update(self.frame, .2, 1)

    def test_rack_changes_are_published_only_between_throws(self):
        scanner = Mock()
        scanner.observe.return_value = [{"cup_id": 0}]
        game = GameplayStream(self.detector, rack_scanner=scanner)
        game.begin_throw(self.frame, .1)
        game.update(self.frame, .2, 1)
        scanner.clear_candidate.assert_called_once()
        scanner.observe.assert_not_called()
        self.detector.refresh_rack.assert_not_called()
        game.end_throw(.3)
        game.update(self.frame, .4, 2)
        self.detector.refresh_rack.assert_called_once_with(self.frame, .4, [{"cup_id": 0}])
        self.assertEqual(game.events[-1]["type"], "rack_updated")
        self.assertEqual(game.throw_id, 1)

    def test_saved_payloads_include_only_confirmed_makes_in_order(self):
        self.game.events.extend([
            {"type": "decision", "decision": {"result": "make", "event": {"opening_id": 0}}},
            {"type": "decision", "decision": {"result": "miss", "event": {}}},
            {"type": "decision", "decision": {"result": "uncertain", "event": {"opening_id": 4}}},
            {"type": "no_confirmation"},
            {"type": "rack_updated"},
            {"type": "decision", "decision": {"result": "make", "event": {"opening_id": 8}}},
        ])
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            save_events(folder, self.game)
            save_events(folder, self.game)
            payloads = json.loads((folder / "make_events.json").read_text())
        self.assertEqual(payloads, [{"event": "make", "cup_id": 0}, {"event": "make", "cup_id": 8}])


if __name__ == "__main__":
    unittest.main()
