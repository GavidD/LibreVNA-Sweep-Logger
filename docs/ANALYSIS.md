# Analysing the CSV

## Load and split into sweeps

```python
import numpy as np, pandas as pd

df = pd.read_csv("sweeps_20261124_101500.csv", parse_dates=["timestamp"],
                 dtype={"event": "string"})
if "event" not in df:                              # files from version 1.0
    df["event"] = pd.Series(pd.NA, index=df.index, dtype="string")
events = df.loc[df["event"].notna(), ["sweep", "t_rel_s", "event"]]
df = df[df["complete"] == 1]                       # drop sweeps cut short or missing points
sweeps = {k: g.sort_values("point") for k, g in df.groupby("sweep")}

g = sweeps[1]
f_hz = g["frequency_Hz"].to_numpy(float)
s21_db = g["S21_dB"].to_numpy(float)
t = g["t_rel_s"].mean()                            # time of this sweep, seconds since Start
```

## Fit a resonance in each sweep

For a resonance near $f_0$ with loaded quality factor $Q_L$, the magnitude of a transmission peak is well described by

$$\lvert S_{21}\rvert = \frac{A}{\sqrt{1 + \left(2Q_L\,(f/f_0 - 1)\right)^2}} + c .$$

```python
from scipy.optimize import curve_fit

def lorentz_Q(f, A, f0, Q, c):                     # f and f0 in MHz
    return A / np.sqrt(1 + (2*Q*(f/f0 - 1))**2) + c

def fit_sweep(g):
    f = g["frequency_Hz"].to_numpy(float) / 1e6
    m = 10 ** (g["S21_dB"].to_numpy(float) / 20)
    fpk = f[m.argmax()]
    p, cov = curve_fit(lorentz_Q, f, m, p0=[m.max(), fpk, 100, 0],
                       bounds=([0, fpk - 3, 5, 0], [2*m.max(), fpk + 3, 5000, m.max()]))
    return dict(t_s=g["t_rel_s"].mean(), f0_MHz=p[1], QL=p[2])

res = pd.DataFrame([fit_sweep(g) for g in sweeps.values()], index=list(sweeps))
res.plot(x="t_s", y=["f0_MHz"], style=".")
```

## Unloaded Q from S11 and S22

With S11 and S22 in the file, divide each reflection magnitude by a polynomial baseline fitted away from the resonance. The depth $\gamma$ of the remaining dip gives the coupling

$$\beta = \frac{1-\gamma}{1+\gamma},\qquad Q_0 = Q_L\,(1+\beta_1+\beta_2).$$

The baseline needs enough points away from the peak, so sweep a span of at least about five times the resonance width.

## Waterfall

If every sweep uses the same frequency grid, stack S21 into a 2D array and use `pcolormesh(freq_MHz, t, S21_dB)` to see the resonance move and broaden over time.

## Splitting a run into steps

Events marked during the run (a salt addition, a temperature change) are in the `event` column,
on the first point after the button was pressed, and in the meta file. Number the steps by
counting events up to each sweep:

```python
ev_t = events["t_rel_s"].to_numpy()
res["step"] = np.searchsorted(ev_t, res["t_s"], side="right")   # 0 before the first event
```

Average only the last few minutes of each step so the data has settled. An event that starts
with `settings changed:` was added by the logger itself; sweeps on either side of it may have a
different frequency grid.

## Averaging

If LibreVNA-GUI averaging was above 1 (`vna_settings.averages` in the meta file), each recorded
sweep is the running mean of the last N sweeps, so a sudden change shows up spread over N sweeps
and consecutive sweeps are not independent.
