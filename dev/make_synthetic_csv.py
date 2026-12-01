"""Synthetic CSV in the exact column layout of the LibreVNA Sweep Logger (S11, S21, S22)."""
import numpy as np, datetime as dt
rng = np.random.default_rng(1)
n_pts, dt_pt = 501, 0.0012
f = np.linspace(327e6, 335e6, n_pts)
t0 = dt.datetime(2026, 11, 24, 10, 15, 0, tzinfo=dt.timezone(dt.timedelta(hours=-7)))
cols = ["sweep","point","timestamp","t_rel_s","t_in_sweep_s","frequency_Hz"]
for p in ("S11","S21","S22"): cols += [f"{p}_re",f"{p}_im",f"{p}_dB",f"{p}_deg"]
cols.append("complete")
rows=[]; t=0.5
n_sw = 400
for k in range(1, n_sw+1):
    # salt added at 5, 10, 15 min -> Q drops in steps; f0 drifts slowly
    step = int(t // 300)
    QL = [400, 330, 250, 170][min(step,3)]
    f0 = 331.1e6 + 2e3*np.sin(t/200)
    x = f/f0 - 1
    h = 1/(1+2j*QL*x)                       # resonance (complex)
    s21 = 0.02*h*np.exp(-1j*f/3e7)
    b = 0.01                                 # weak coupling
    s11 = 0.97*np.exp(-1j*f/4e7)*(1 - 2*b*h*0.5) * (1 + 0.01*np.sin(f/2e6))
    s22 = 0.96*np.exp(-1j*f/5e7)*(1 - 2*b*h*0.5)
    for j in range(n_pts):
        tp = t + j*dt_pt
        ts = (t0 + dt.timedelta(seconds=tp)).isoformat(timespec="microseconds")
        row=[k,j,ts,f"{tp:.6f}",f"{j*dt_pt:.6f}",f"{f[j]:.0f}"]
        for s in (s11,s22) if False else (s11,s21,s22):
            z = s[j] + 1e-4*(rng.normal()+1j*rng.normal())
            z = complex(z); row += [repr(z.real),repr(z.imag),f"{20*np.log10(abs(z)):.6f}",f"{np.degrees(np.angle(z)):.6f}"]
        row.append(1); rows.append(row)
    t += n_pts*dt_pt + 0.5
import csv
with open("sweeps_synth.csv","w",newline="") as fh:
    w=csv.writer(fh); w.writerow(cols); w.writerows(rows)
print(len(rows), "rows; duration", round(t), "s")
