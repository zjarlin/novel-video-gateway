"""Unit tests for the QC thresholds in deploy/film_metrics.py.

These cover the two mistakes that cost a re-render already:

* "period-17" was reported for ep4 shot4 purely because lag 17 landed inside 0.70-0.92
  while the autocorrelation was decaying monotonically -- a freeze-then-jump, not a period.
* an i2v head (the sampler leaving its conditioning frame) was reported as a freeze.

The module is named film_metrics; it lives in deploy/, so the test inserts that path.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'deploy'))
import film_metrics as fm  # noqa: E402


def metrics(mean=5.0, stalled_pct=1.0, near_pct=0.0, ac17=None,
            scan=None, steady=None, intervals=200, stall_runs=None):
    mo = {
        "mean_abs_delta": mean, "median_abs_delta": mean * 0.9, "p10": mean * 0.5,
        "p90": mean * 1.5, "near_threshold": 1.5, "near_duplicate_pairs": 0,
        "near_duplicate_pct": near_pct, "stall_fraction": 0.5,
        "stalled_intervals": int(stalled_pct), "stalled_pct": stalled_pct,
        "intervals": intervals, "longest_stall_run": 1,
        "longest_near_duplicate_run": 0, "flat_threshold": 0.25,
        "flat_intervals": 0, "flat_pct": 0.0, "longest_flat_run": 0,
        "stall_runs": stall_runs or [],
    }
    return {
        "frames": {"decoded": intervals + 1, "expected_meta": intervals + 1,
                   "truncated": False, "limited_by_flag": False,
                   "partial_tail_bytes": 0, "fps": 24.0},
        "duplicates": {"consecutive_identical_pairs": 0, "consecutive_identical_pct": 0.0,
                       "longest_identical_run": 0, "distinct_repeated_hashes": 0,
                       "repeated_hash_frames": 0, "excess_copies": 0,
                       "repeated_hash_pairs": 0, "top_groups": []},
        "motion": mo,
        "motion_steady": steady,
        "autocorr": {"lag": 17, "motion_energy": ac17},
        "scan": scan,
        "decode_stderr_tail": "",
    }


class PeriodTest(unittest.TestCase):
    def test_monotonic_decay_is_not_a_period(self):
        # ep4 shot4, measured: 0.71 0.69 0.66 ... straight down.
        scan = [{"lag": l, "motion_energy": v} for l, v in
                ((16, 0.714), (17, 0.687), (18, 0.658))]
        problems, notes = fm.assess(metrics(ac17=0.687, scan=scan))
        self.assertFalse(any(n.startswith(('period-', 'strong-period', 'period-peak'))
                             for n in notes), notes)
        self.assertTrue(any('slow-swing' in n for n in notes), notes)

    def test_no_scan_does_not_assert_a_period(self):
        problems, notes = fm.assess(metrics(ac17=0.75))
        self.assertFalse(any(n.startswith(('period-', 'strong-period', 'period-peak'))
                             for n in notes), notes)

    def test_odd_even_wobble_is_not_a_period(self):
        # ep4 shot1, measured over lags 1..20: 0.67 0.88 0.59 0.87 ... the even lags are
        # uniformly high, so lag 8 = 0.74 is not "above its neighbours" in a meaningful sense.
        vals = [0.67, 0.88, 0.59, 0.87, 0.52, 0.73, 0.45, 0.74, 0.42, 0.65,
                0.35, 0.66, 0.34, 0.57, 0.26, 0.57, 0.28, 0.51, 0.21, 0.51]
        scan = [{"lag": i + 1, "motion_energy": v} for i, v in enumerate(vals)]
        problems, notes = fm.assess(metrics(ac17=0.28, scan=scan, mean=5.4))
        self.assertFalse(any(n.startswith(('period-', 'strong-period', 'period-peak'))
                             for n in notes), notes)

    def test_a_real_local_peak_is_still_reported(self):
        # A real period: lag 17 sits above BOTH of its same-parity neighbours (15 and 19).
        vals = {l: 0.20 for l in range(1, 41)}
        vals.update({15: 0.30, 17: 0.82, 19: 0.28})
        scan = [{"lag": l, "motion_energy": v} for l, v in vals.items()]
        problems, notes = fm.assess(metrics(ac17=0.82, scan=scan))
        self.assertTrue(any(n.startswith(('period-', 'period-peak')) for n in notes), notes)
        self.assertFalse(any(n.startswith('slow-swing') for n in notes), notes)


class MidFreezeTest(unittest.TestCase):
    def test_a_mid_shot_freeze_is_reported_as_such(self):
        # ep4 shot4 measured: 32 intervals from 2.33s to 3.67s, all below 0.5x the median.
        runs = [{"start_interval": 56, "end_interval": 87, "intervals": 32}]
        problems, notes = fm.assess(metrics(stalled_pct=17.9, stall_runs=runs))
        self.assertTrue(any(p.startswith('mid-freeze(2.33s-3.67s') for p in problems), problems)
        # The generic stall line must not double-report the same span.
        self.assertFalse(any(p.startswith('stalls(') for p in problems), problems)

    def test_a_short_mid_stall_is_not_a_freeze(self):
        runs = [{"start_interval": 60, "end_interval": 72, "intervals": 13}]  # 0.54 s
        problems, notes = fm.assess(metrics(stalled_pct=17.9, stall_runs=runs))
        self.assertFalse(any(p.startswith('mid-freeze') for p in problems), problems)

    def test_stall_runs_finds_contiguous_spans(self):
        deltas = [5.0] * 56 + [0.4] * 32 + [5.0] * 20
        runs = fm.stall_runs(deltas, 0.5, 0.25)
        self.assertEqual(len(runs), 1, runs)
        self.assertEqual((runs[0]["start_interval"], runs[0]["intervals"]), (56, 32))


class HeadStallTest(unittest.TestCase):
    def test_head_only_stalls_are_a_note(self):
        steady = {"stalled_pct": 1.0, "skipped_seconds": 0.5}
        problems, notes = fm.assess(metrics(stalled_pct=20.0, steady=steady))
        self.assertEqual(problems, ['ok'], problems)
        self.assertTrue(any('head-stalls' in n for n in notes), notes)

    def test_mid_shot_stalls_are_a_problem(self):
        steady = {"stalled_pct": 19.9, "skipped_seconds": 0.5}
        problems, notes = fm.assess(metrics(stalled_pct=21.2, steady=steady))
        self.assertTrue(any(p.startswith('stalls(') for p in problems), problems)


if __name__ == '__main__':
    unittest.main()
