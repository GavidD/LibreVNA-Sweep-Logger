"""End-to-end test of vna_core against fake_librevna (run fake server first)."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import csv, queue, sys, time
from vna_core import RecorderConfig, SweepRecorder, ScpiClient

out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/test.csv"
mode = sys.argv[2] if len(sys.argv) > 2 else "limit"

s = ScpiClient("127.0.0.1"); s.connect()
print("IDN", s.identify(), "DEV", s.device())
s.apply_sweep_settings(1e9, 3e9, 101, 1000, -10)
st = s.read_sweep_settings(); print("settings", st)

q = queue.Queue()
cfg = RecorderConfig(host="127.0.0.1", csv_path=out,
                     max_sweeps=3 if mode == "limit" else 0,
                     expected_points=int(st["points"]) if mode != "learn" else None)
r = SweepRecorder(cfg, q); r.start()
if mode in ("stop", "learn"):
    time.sleep(0.5); r.request_stop()
if mode == "force":
    time.sleep(0.25); r.force_stop()
r.join(15)
evs = []
while not q.empty():
    evs.append(q.get())
for k, p in evs:
    print(k, {kk: vv for kk, vv in p.items() if kk not in ("x", "data")} if isinstance(p, dict) else p)

rows = list(csv.DictReader(open(out)))
print("rows", len(rows), "cols", list(rows[0].keys()))
by = {}
for row in rows:
    by.setdefault(row["sweep"], []).append(row)
for k, v in by.items():
    pts = [int(x["point"]) for x in v]
    print("sweep", k, "n", len(v), "first", pts[0], "last", pts[-1], "monotonic", pts == sorted(pts),
          "complete", set(x["complete"] for x in v), "dt", v[-1]["t_in_sweep_s"])
print(rows[0])
