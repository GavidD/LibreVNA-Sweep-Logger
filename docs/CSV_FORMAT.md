# CSV format

One row per measured point. Each recording writes `<name>_YYYYMMDD_HHMMSS.csv` and
`<name>_YYYYMMDD_HHMMSS_meta.json`. If either already exists, ` (1)`, ` (2)`, ... is added to the
name; files are never overwritten.

## Columns

| Column | Unit | Meaning |
|---|---|---|
| `sweep` | | Sweep number, starting at 1 |
| `point` | | Point index within the sweep (LibreVNA's `pointNum`) |
| `timestamp` | | Local wall-clock time the point arrived at this PC, ISO 8601 with microseconds and UTC offset |
| `t_rel_s` | s | Seconds since Start was pressed (monotonic clock) |
| `t_in_sweep_s` | s | Seconds since the first point of this sweep |
| `frequency_Hz` | Hz | Stimulus frequency. In zero span this column is `time_s` instead |
| `<P>_re`, `<P>_im` | linear | Complex S-parameter `<P>` (for example `S21_re`, `S21_im`) |
| `<P>_dB`, `<P>_deg` | dB, degrees | $20\log_{10}\lvert S\rvert$ and phase. Can be switched off in the window |
| `complete` | | `1` for a full sweep; `0` if it was cut short (Stop now) or points were missing |
| `event` | | Empty, or the label of an event marked at or just before this point (added in 1.1.0) |

The column order is fixed; `event` is always last. The set of S-parameters is whatever the
streaming server sends (enable S11, S21 and S22 traces in LibreVNA-GUI), and is fixed by the
first sweep. The header is written with the first sweep, so the file is empty until then.

`nan` in an S-parameter column means LibreVNA-GUI sent no valid number for that point (it writes
NaN as `null`). The point is kept so the sweep stays aligned with the others.

## Events

An event marked in the window is written in the `event` column of the **first point that
arrives after the button was pressed**, so its `timestamp` and `t_rel_s` are within one point
interval (about 1 ms) of the press. Several events on the same point are joined with `; `.
An empty label is saved as `event 1`, `event 2`, ... If LibreVNA-GUI's sweep settings change
during a recording, the logger adds an event `settings changed: ...` by itself.

```python
df = pd.read_csv(path, dtype={"event": "string"})
events = df[df["event"].notna()][["sweep", "point", "t_rel_s", "event"]]
```

## Header example

```
sweep,point,timestamp,t_rel_s,t_in_sweep_s,frequency_Hz,S11_re,S11_im,S11_dB,S11_deg,S21_re,S21_im,S21_dB,S21_deg,S22_re,S22_im,S22_dB,S22_deg,complete,event
```

## Meta file

`_meta.json` is written at Start, updated when events are marked, and completed at Stop:

- `app`: logger name and version; `log_file`: where the log is.
- `notes`: the Notes field (edits during the recording are saved).
- `librevna_gui`: `*IDN?` reply, GUI version and VNA serial.
- `vna_settings`: start, stop, points, IF bandwidth, power and averaging read over SCPI at Start
  (`null` if SCPI was not available).
- `vna_state`: active calibration and whether Single sweep was on.
- `options`: Start/Stop options and limits used.
- `units`, `columns`: what each column means.
- `events`: every event with label, timestamp, `t_rel_s`, and the `sweep` / `point` it was written
  to (`null` if it was marked after the last point).
- At Stop: `recording_start`, `recording_end`, `sweeps_written`, `points_written`,
  `incomplete_sweeps`, `skipped_messages` (unreadable stream messages),
  `points_not_recorded_sweep_too_long`, and `stopped_by_error` (the error text, or `null`).

## Write behaviour

Rows are written one **completed sweep** at a time, then flushed and fsynced. A crash or power
cut loses at most the sweep in progress. A sweep cut short with Stop now is still written, with
`complete = 0`.

## Timestamps

`timestamp` and `t_rel_s` are taken when the data reaches this PC: add a few milliseconds of USB
and LibreVNA-GUI delay when comparing with another clock. Points that arrive in the same network
read share a timestamp.
