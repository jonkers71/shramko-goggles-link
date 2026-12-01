"""Deterministic transport samples, independent of VideoToolbox or network timing."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'eyepiece-pc'))
from eyepiece_pc import SendRates


class SendRatesTests(unittest.TestCase):
    def test_static_motion_scene_cut_and_partial_tail(self):
        rates = SendRates(10.0)
        for i in range(100):
            rates.add(1000, i == 0, 0.0001)
        self.assertIsNone(rates.sample(10.99))
        static = rates.sample(11.0)
        self.assertAlmostEqual(static['bitrate_mbps'], 0.8)
        self.assertEqual(static['sample_idrs'], 1)
        for _ in range(100):
            rates.add(40_000, False, 0.0002)
        moving = rates.sample(12.25)
        self.assertAlmostEqual(moving['bitrate_mbps'], 25.6)
        self.assertEqual(moving['send_fps'], 80)
        rates.add(3_000_000, True, 0.010)
        rates.add(7_000_000, False, 0.020)
        cut = rates.sample(13.25)
        self.assertEqual(cut['bitrate_mbps'], 80)
        self.assertEqual(cut['peak_mbps'], 80)
        self.assertEqual(cut['max_send_ms'], 20)
        rates.add(20_000_000, True, 0.1)
        self.assertIsNone(rates.sample(13.5))
        final = rates.average(3.5)
        self.assertEqual(final['payload_bytes'], 34_100_000)
        self.assertAlmostEqual(final['average_mbps'], 34_100_000 * 8 / 3.5 / 1e6)
        self.assertEqual(final['peak_mbps'], 80)

    def test_short_session_has_average_but_no_valid_peak(self):
        rates = SendRates(0)
        rates.add(1000, True, 0)
        self.assertIsNone(rates.sample(0.1))
        self.assertIsNone(rates.average(0.1)['peak_mbps'])
        self.assertAlmostEqual(rates.average(0.1)['average_mbps'], 0.08)
