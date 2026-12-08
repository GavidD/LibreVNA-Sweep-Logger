"""Write a synthetic CSV in the logger's exact column layout, for testing analysis code.

A resonance near 331 MHz with S11, S21 and S22; salt is "added" at 5, 10 and 15 minutes
(Q drops in steps, with an event marker on the first point after each addition).
Needs numpy. Usage: python dev/make_synthetic_csv.py [out.csv]
"""
import csv
import datetime as dt
import sys

import numpy as np

out = sys.argv[1] if len(sys.argv) > 1 else "sweeps_synth.csv"
rng = np.random.default_rng(1)
n_pts, dt_pt = 501, 0.0012
f = np.linspace(327e6, 335e6, n_pts)
t0 = dt.datetime(2026, 11, 24, 10, 15, 0, tzinfo=dt.timezone(dt.timedelta(hours=-8)))
cols = ["sweep", "point", "timestamp", "t_rel_s", "t_in_sweep_s", "frequency_Hz"]
for p in ("S11", "S21", "S22"):
    cols += [f"{p}_re", f"{p}_im", f"{p}_dB", f"{p}_deg"]
cols += ["complete", "event"]

rows, t, n_sw = [], 0.5, 400
pending = [300.0, 600.0, 900.0]  # salt additions, s since start
for k in range(1, n_sw + 1):
    step = int(t // 300)
    QL = [400, 330, 250, 170][min(step, 3)]
    f0 = 331.1e6 + 2e3 * np.sin(t / 200)
    h = 1 / (1 + 2j * QL * (f / f0 - 1))
    s21 = 0.02 * h * np.exp(-1j * f / 3e7)
    b = 0.01  # weak coupling
    s11 = 0.97 * np.exp(-1j * f / 4e7) * (1 - b * h) * (1 + 0.01 * np.sin(f / 2e6))
    s22 = 0.96 * np.exp(-1j * f / 5e7) * (1 - b * h)
    for j in range(n_pts):
        tp = t + j * dt_pt
        ts = (t0 + dt.timedelta(seconds=tp)).isoformat(timespec="microseconds")
        row = [k, j, ts, f"{tp:.6f}", f"{j * dt_pt:.6f}", f"{f[j]:.0f}"]
        for s in (s11, s21, s22):
            z = complex(s[j] + 1e-4 * (rng.normal() + 1j * rng.normal()))
            row += [repr(z.real), repr(z.imag), f"{20 * np.log10(abs(z)):.6f}",
                    f"{np.degrees(np.angle(z)):.6f}"]
        event = ""
        if pending and tp >= pending[0]:
            event = f"salt {4 - len(pending)}"
            pending.pop(0)
        rows.append(row + [1, event])
    t += n_pts * dt_pt + 0.5

with open(out, "w", newline="") as fh:
    w = csv.writer(fh)
    w.writerow(cols)
    w.writerows(rows)
print(f"{out}: {len(rows)} rows, {round(t)} s")
