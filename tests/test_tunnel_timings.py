from pathlib import Path
import runpy
import unittest


def metrics(n, total, delivered, start=123, method="tools/call"):
    lines = [f"process_start_time_seconds {start}"]
    for phase, latency in (("enqueue_to_response", total), ("poll_to_response", delivered)):
        for field, value in (("sum", latency), ("count", n)):
            labels = f'latency_type="{phase}",tunnel_id="private",request_method="{method}"'
            lines.append(f'command_end_to_end_latency_milliseconds_{field}{{{labels}}} {value}')
    return "\n".join(lines)


class ManualTimings(unittest.TestCase):
    def setUp(self):
        script = runpy.run_path(str(Path(__file__).resolve().parents[1] / "deploy" / "tunnel_timings.py"))
        self.parse = script["snapshot"]
        self.compare = script["compare"]
        self.before = self.parse(metrics(1, 210, 110))

    def test_counts_and_time_deltas_only(self):
        other = metrics(1, 50, 20, method="initialize")
        after = self.parse(metrics(3, 810, 430) + "\n" + other)
        self.assertNotIn("private", repr(after))
        self.assertEqual(self.compare(self.before, after),
                         [("initialize", 1, 30, 20, 50), ("tools/call", 2, 140, 160, 300)])
        self.assertEqual(self.compare(after, after), [])
        self.assertEqual(self.parse(metrics(1, 1, 1, method="other"))[1], {})

    def test_process_or_counter_reset_and_unpaired_results(self):
        for bad in [metrics(2, 300, 140, start=456), metrics(0, 0, 0), metrics(2, 220, 210),
                    metrics(2, 300, 120).rsplit(" ", 1)[0] + " 3", metrics(1, 211, 110)]:
            with self.assertRaises(ValueError):
                self.compare(self.before, self.parse(bad))

    def test_incomplete_and_nonfinite_samples_fail(self):
        for bad in ["", metrics(.5, 3, 1), metrics(2, "nan", 1), metrics(1, 1, 1).rsplit("\n", 1)[0]]:
            with self.assertRaises(ValueError):
                self.parse(bad)
