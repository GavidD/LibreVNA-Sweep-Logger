"""Record the reference stream with the current vna_core and save the CSV.

Run once before changing how data is captured; test_recorder.py then checks
that every data column still matches. Usage: python tests/make_golden.py OUT.csv
"""
import os
import queue
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from replay import N_POINTS, ReplayServer, reference_lines  # noqa: E402
from vna_core import RecorderConfig, SweepRecorder  # noqa: E402

srv = ReplayServer(reference_lines())
cfg = RecorderConfig(host="127.0.0.1", stream_port=srv.port, csv_path=sys.argv[1],
                     expected_points=N_POINTS, max_sweeps=3)
rec = SweepRecorder(cfg, queue.Queue())
rec.start()
rec.join(20)
print("sweeps", rec.sweeps_written, "points", rec.points_written)
