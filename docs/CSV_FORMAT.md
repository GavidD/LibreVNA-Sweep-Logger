# CSV format

One row per measured point. A run produces `prefix_YYYYMMDD_HHMMSS.csv` plus `prefix_YYYYMMDD_HHMMSS_meta.json`.

## Columns

| Column | Meaning |
|---|---|
| `sweep` | Sweep number, starting at 1 |
| `point` | Point index within the sweep (LibreVNA's `pointNum`) |
| `timestamp` | Local wall-clock time the point arrived at this PC, ISO 8601 with microseconds and UTC offset |
| `t_rel_s` | Seconds since START was pressed (monotonic clock) |
| `t_in_sweep_s` | Seconds since the first point of this sweep |
| `frequency_Hz` | Stimulus frequency. In zero-span mode this column is `time_s` instead |
| `<P>_re`, `<P>_im` | Complex S-parameter `<P>` (for example `S21_re`, `S21_im`) |
| `<P>_dB`, `<P>_deg` | $20\log_{10}\lvert S\rvert$ and phase in degrees. Can be switched off in the GUI |
| `complete` | `1` for a full sweep, `0` if it was cut short or points were missing |

The set of S-parameters follows whatever the streaming server sends, so enable the ones you need (for example S11, S21 and S22) in LibreVNA-GUI. The header is written together with the first sweep, so the file is empty until the first sweep completes.

## Header example

```
sweep,point,timestamp,t_rel_s,t_in_sweep_s,frequency_Hz,S11_re,S11_im,S11_dB,S11_deg,S21_re,S21_im,S21_dB,S21_deg,S22_re,S22_im,S22_dB,S22_deg,complete
```

## Metadata file

`_meta.json` holds the app version, your notes, the recording start time, the stream address, the VNA settings read over SCPI (start, stop, points, IF bandwidth, power, averages) when SCPI was available, and a description of each column.

## Write behaviour

Rows are written one **completed sweep** at a time and flushed to disk (`fsync`) after each. The file does not grow point by point and is not held until Stop. If a sweep is cut short with STOP NOW, its rows are still written with `complete = 0`.

## Timestamps

`timestamp` and `t_rel_s` are taken when the bytes reach this PC. Add a few milliseconds of USB and LibreVNA-GUI delay when comparing with another clock. Points that arrive in the same network packet share a timestamp.
