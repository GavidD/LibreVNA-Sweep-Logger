"""Tests for vna_core. Run from the repository root:  python -m unittest discover tests -v

No hardware needed: the tests use a replayed stream (tests/replay.py) and the simulated
LibreVNA-GUI (dev/fake_librevna.py), started on free local ports.
"""
import csv
import json
import logging
import math
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from replay import N_POINTS, ReplayServer, point, reference_lines  # noqa: E402
from vna_core import (RecorderConfig, ScpiClient, ScpiError, StreamFormatError,  # noqa: E402
                      SweepRecorder, describe_os_error, parse_stream_object, unique_csv_path)

logging.getLogger("librevna_logger").addHandler(logging.NullHandler())
logging.getLogger("librevna_logger").propagate = False

GOLDEN = os.path.join(HERE, "golden", "reference_v1.0.csv")
TIME_COLS = {"timestamp", "t_rel_s", "t_in_sweep_s"}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def by_sweep(rows):
    out = OrderedDict()
    for r in rows:
        out.setdefault(int(r["sweep"]), []).append(r)
    return out


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get())
    return out


class TmpDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def record(self, lines, name="run.csv", start=None, **cfg):
        """Record a replayed stream. `start(rec)` runs right after the recorder starts."""
        srv = ReplayServer(lines, hold_open=cfg.pop("hold_open", 0.3))
        q = queue.Queue()
        cfg.setdefault("expected_points", N_POINTS)
        rec = SweepRecorder(RecorderConfig(host="127.0.0.1", stream_port=srv.port,
                                           csv_path=os.path.join(self.tmp, name), **cfg), q)
        rec.start()
        if start:
            start(rec)
        rec.join(20)
        self.assertFalse(rec.is_alive(), "recorder did not finish")
        return rec, drain(q)


class TestGolden(TmpDirTest):
    def test_data_columns_match_v1_0(self):
        rec, _ = self.record(reference_lines(), max_sweeps=3)
        new, old = read_csv(rec.cfg.csv_path), read_csv(GOLDEN)
        self.assertEqual(len(new), len(old))
        old_cols = list(old[0])
        self.assertEqual(list(new[0])[:len(old_cols)], old_cols, "columns renamed or reordered")
        self.assertEqual(list(new[0])[len(old_cols):], ["event"])
        for a, b in zip(new, old):
            for c in old_cols:
                if c not in TIME_COLS:
                    self.assertEqual(a[c], b[c], f"column {c}, sweep {a['sweep']} point {a['point']}")
            self.assertEqual(a["event"], "")

    def test_timestamps_consistent(self):
        rec, _ = self.record(reference_lines(), max_sweeps=3)
        rows = read_csv(rec.cfg.csv_path)
        t = [float(r["t_rel_s"]) for r in rows]
        self.assertEqual(t, sorted(t))
        for sw in by_sweep(rows).values():
            self.assertEqual(float(sw[0]["t_in_sweep_s"]), 0.0)
            t0 = float(sw[0]["t_rel_s"])
            for r in sw:
                self.assertAlmostEqual(float(r["t_rel_s"]) - t0, float(r["t_in_sweep_s"]), places=5)


class TestRobustness(TmpDirTest):
    def test_null_values_kept_as_nan(self):
        lines = [point(i, 1) for i in range(N_POINTS)]
        lines[5] = point(5, 1, measurements={"S21_real": None, "S21_imag": None,
                                             "S11_real": 0.1, "S11_imag": 0.2})
        rec, _ = self.record(lines + [point(0, 2)], wait_for_new_sweep=False)
        rows = read_csv(rec.cfg.csv_path)
        self.assertEqual(len(rows), N_POINTS)
        self.assertEqual({r["complete"] for r in rows}, {"1"})
        self.assertTrue(math.isnan(float(rows[5]["S21_re"])))
        self.assertTrue(math.isnan(float(rows[5]["S21_dB"])))
        self.assertEqual(rows[5]["S22_re"], "")  # parameter missing from that message

    def test_bad_point_is_skipped_and_recording_continues(self):
        lines = [point(i, 1) for i in range(N_POINTS)]
        lines[7] = point(7, 1, frequency=None)
        lines += ["this is not json"]
        lines += [point(i, 2) for i in range(N_POINTS)]
        rec, events = self.record(lines + [point(0, 3)], wait_for_new_sweep=False)
        sweeps = by_sweep(read_csv(rec.cfg.csv_path))
        self.assertEqual(len(sweeps[1]), N_POINTS - 1)
        self.assertEqual(sweeps[1][0]["complete"], "0")
        self.assertEqual(len(sweeps[2]), N_POINTS)
        self.assertEqual(sweeps[2][0]["complete"], "1")
        self.assertEqual(rec.malformed, 2)
        self.assertTrue(any(k == "warning" for k, _ in events))

    def test_existing_file_is_never_overwritten(self):
        path = os.path.join(self.tmp, "run.csv")
        with open(path, "w") as f:
            f.write("earlier data\n")
        rec1, ev = self.record(reference_lines(), max_sweeps=1)
        rec2, _ = self.record(reference_lines(), max_sweeps=1)
        with open(path) as f:
            self.assertEqual(f.read(), "earlier data\n")
        self.assertEqual(os.path.basename(rec1.cfg.csv_path), "run (1).csv")
        self.assertEqual(os.path.basename(rec2.cfg.csv_path), "run (2).csv")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "run (1)_meta.json")))
        self.assertIn(("file", rec1.cfg.csv_path), ev)

    def test_unique_path_checks_meta_file_too(self):
        path = os.path.join(self.tmp, "a.csv")
        open(os.path.join(self.tmp, "a_meta.json"), "w").close()
        self.assertEqual(unique_csv_path(path), os.path.join(self.tmp, "a (1).csv"))

    def test_longer_sweeps_are_reported_not_silently_dropped(self):
        lines = [point(i, 1) for i in range(N_POINTS)] + [point(i, 2) for i in range(N_POINTS + 5)]
        rec, events = self.record(lines + [point(0, 3)], wait_for_new_sweep=False)
        self.assertEqual(rec.dropped, 5)
        self.assertTrue(any(k == "warning" and "longer" in p for k, p in events))
        with open(os.path.splitext(rec.cfg.csv_path)[0] + "_meta.json") as f:
            self.assertEqual(json.load(f)["points_not_recorded_sweep_too_long"], 5)

    def test_set_expected_points_records_full_longer_sweeps(self):
        n2 = N_POINTS + 10
        rec = SweepRecorder(RecorderConfig(csv_path=os.path.join(self.tmp, "x.csv"),
                                           expected_points=N_POINTS, wait_for_new_sweep=False))
        rec.t0_wall, rec.t0_perf = time.time(), 0.0   # normally set by run()
        rec._open_csv()
        self.addCleanup(rec._close_csv)
        t = 0.0

        def feed(lines):
            nonlocal t
            for ln in lines:
                t += 0.001
                rec._on_point(parse_stream_object(json.loads(ln)), t)

        feed([point(i, 1) for i in range(N_POINTS)])
        rec.set_expected_points(n2)          # as the GUI does when SCPI reports new settings
        feed([point(i, 2) for i in range(n2)])
        rec._close_csv()
        sweeps = by_sweep(read_csv(rec.cfg.csv_path))
        self.assertEqual(len(sweeps[1]), N_POINTS)
        self.assertEqual(len(sweeps[2]), n2)
        self.assertEqual(rec.dropped, 0)

    def test_parse(self):
        self.assertIsNone(parse_stream_object([1, 2]))
        self.assertIsNone(parse_stream_object({"pointNum": 0, "frequency": 1e6,
                                               "measurements": {"PORT1": -40.0}}))  # SA stream
        pt = parse_stream_object(json.loads(point(3, 1)))
        self.assertEqual((pt.point_num, pt.x_name), (3, "frequency"))
        self.assertEqual(sorted(pt.values), ["S11", "S21", "S22"])
        pt = parse_stream_object({"pointNum": 0, "time": 0.5, "measurements":
                                  {"S21_real": 1, "S21_imag": 0}})
        self.assertEqual(pt.x_name, "time")
        flat = parse_stream_object({"pointNum": 1, "frequency": 2e6, "S21_real": 1, "S21_imag": 2})
        self.assertEqual(flat.values["S21"], complex(1, 2))
        for bad in ({"frequency": None}, {"pointNum": "x"}, {"pointNum": -1}, {"pointNum": 1.5}):
            obj = json.loads(point(0, 1))
            obj.update(bad)
            with self.assertRaises(StreamFormatError):
                parse_stream_object(obj)

    def test_disk_full_message_is_plain(self):
        import errno
        text = describe_os_error(OSError(errno.ENOSPC, "No space left on device"), "x.csv")
        self.assertIn("disk is full", text)
        self.assertIn("saved", text)


class TestEvents(TmpDirTest):
    def test_event_goes_to_first_point_after_marking(self):
        lines = reference_lines()
        marked = {}

        def mark(rec):
            time.sleep(0.03)
            marked["ev"] = rec.add_event("salt, 1 g")
            time.sleep(0.01)
            rec.add_event("")
            rec.set_notes("changed notes")

        rec, events = self.record(lines, max_sweeps=3, start=mark)
        rows = read_csv(rec.cfg.csv_path)
        hits = [r for r in rows if r["event"]]
        # Points can arrive in one burst (common on Windows); then both land on one row.
        labels = [lbl for r in hits for lbl in r["event"].split("; ")]
        self.assertEqual(labels, ["salt, 1 g", "event 2"])
        ev = marked["ev"]
        self.assertGreaterEqual(float(hits[0]["t_rel_s"]), ev["t_rel_s"])
        prev = rows[rows.index(hits[0]) - 1]
        self.assertLessEqual(float(prev["t_rel_s"]), ev["t_rel_s"] + 1e-6)  # arrived before the press
        with open(os.path.splitext(rec.cfg.csv_path)[0] + "_meta.json") as f:
            meta = json.load(f)
        self.assertEqual(meta["events"][0]["label"], "salt, 1 g")
        self.assertEqual(meta["events"][0]["sweep"], int(hits[0]["sweep"]))
        self.assertEqual(meta["events"][0]["point"], int(hits[0]["point"]))
        self.assertEqual(meta["notes"], "changed notes")
        self.assertIn("recording_end", meta)
        self.assertEqual([p["n"] for k, p in events if k == "event"][:1], [1])

    def test_event_after_last_point_stays_in_meta(self):
        lines = [point(i, 1) for i in range(N_POINTS)] + [point(0, 2)]

        def mark_late(rec):
            while rec.sweeps_written < 1:
                time.sleep(0.005)
            time.sleep(0.05)              # stream is now silent
            rec.add_event("too late")
            rec.force_stop()

        rec, _ = self.record(lines, wait_for_new_sweep=False, hold_open=2, start=mark_late)
        rows = read_csv(rec.cfg.csv_path)
        self.assertFalse(any(r["event"] for r in rows))
        with open(os.path.splitext(rec.cfg.csv_path)[0] + "_meta.json") as f:
            meta = json.load(f)
        self.assertEqual(meta["events"][-1]["label"], "too late")
        self.assertIsNone(meta["events"][-1]["sweep"])


class TestWithFakeLibreVNA(TmpDirTest):
    """Against dev/fake_librevna.py (SCPI + streaming), like the GUI uses it."""

    @classmethod
    def setUpClass(cls):
        cls.scpi_port, cls.stream_port = free_port(), free_port()
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "dev", "fake_librevna.py"), "--points", "101",
             "--scpi-port", str(cls.scpi_port), "--stream-port", str(cls.stream_port)],
            stdout=subprocess.DEVNULL)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.scpi_port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.kill()
        cls.proc.wait()

    def scpi(self):
        c = ScpiClient("127.0.0.1", self.scpi_port)
        c.connect()
        self.addCleanup(c.close)
        return c

    def run_mode(self, mode):
        st = self.scpi().read_sweep_settings()
        q = queue.Queue()
        cfg = RecorderConfig(host="127.0.0.1", stream_port=self.stream_port,
                             csv_path=os.path.join(self.tmp, f"{mode}.csv"),
                             max_sweeps=3 if mode == "limit" else 0,
                             expected_points=None if mode == "learn" else int(st["points"]))
        rec = SweepRecorder(cfg, q)
        rec.start()
        if mode in ("stop", "learn"):
            time.sleep(0.5)
            rec.request_stop()
        elif mode == "force":
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (
                    rec.sweeps_written >= 1 and rec._current is not None
                    and len(rec._current.rows) >= 10):
                time.sleep(0.001)
            rec.force_stop()
        rec.join(15)
        self.assertFalse(rec.is_alive())
        return rec, by_sweep(read_csv(rec.cfg.csv_path))

    def assert_full(self, sweeps, n=101):
        for k, sw in sweeps.items():
            self.assertEqual([int(r["point"]) for r in sw], list(range(n)), f"sweep {k}")
            self.assertEqual({r["complete"] for r in sw}, {"1"})

    def test_scpi(self):
        c = self.scpi()
        info = c.identify()
        self.assertEqual(info["serial"], "FAKE0001")
        self.assertTrue(info["gui_version"].startswith("1.6"))
        self.assertEqual(c.read_state(), {"calibration": "SOLT_12", "single_sweep": False})
        c.apply_sweep_settings(46e6, 56e6, 101, 1000, -10, 1)
        st = c.read_sweep_settings()
        self.assertEqual((st["start_hz"], st["stop_hz"], st["points"]), (46e6, 56e6, 101))

    def test_limit(self):
        rec, sweeps = self.run_mode("limit")
        self.assertEqual(len(sweeps), 3)
        self.assert_full(sweeps)

    def test_graceful_stop_finishes_sweep(self):
        rec, sweeps = self.run_mode("stop")
        self.assertGreaterEqual(len(sweeps), 1)
        self.assert_full(sweeps)

    def test_learn_point_count(self):
        rec, sweeps = self.run_mode("learn")
        self.assertGreaterEqual(len(sweeps), 1)
        self.assert_full(sweeps)

    def test_force_stop_keeps_partial(self):
        rec, sweeps = self.run_mode("force")
        last = list(sweeps.values())[-1]
        self.assertEqual(last[0]["complete"], "0")
        self.assertLess(len(last), 101)


class TestScpiTimeout(unittest.TestCase):
    def test_timeout_closes_connection(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        def accept_and_ignore():
            conn, _ = srv.accept()
            time.sleep(1)
            conn.close()

        threading.Thread(target=accept_and_ignore, daemon=True).start()
        c = ScpiClient("127.0.0.1", srv.getsockname()[1], timeout=0.3)
        c.connect()
        with self.assertRaises(ScpiError):
            c.query("*IDN?")
        self.assertFalse(c.connected)
        srv.close()


if __name__ == "__main__":
    unittest.main()
