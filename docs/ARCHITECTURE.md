# Architecture

```
LibreVNA --USB--> LibreVNA-GUI --TCP 19000/19001/19002 (JSON lines)--> SweepRecorder thread --> CSV, meta.json
                               \--TCP 19542 (SCPI) <--> worker thread (ScpiClient)
Tk window <-- one event queue -- SweepRecorder, worker
```

## Modules

- **`vna_core.py`** has no GUI code.
  - `ScpiClient`: line-based SCPI. Reads `*IDN?`, sweep settings, active calibration and
    single-sweep state; applies sweep settings. LibreVNA-GUI does not answer unknown queries, so
    a timeout closes the connection (a late reply would otherwise be read as the next answer).
  - `parse_stream_object`: one JSON line to a `StreamPoint`. Returns `None` for non-VNA data,
    raises `StreamFormatError` for a VNA point with an unusable `pointNum` or frequency, and keeps
    `null` S-parameter values as NaN.
  - `probe_stream`: listens for 2 s and reports what arrives (Test connection).
  - `SweepRecorder`: thread that reads the stream, groups points into sweeps, writes the CSV and
    meta file, and places event markers.
- **`librevna_logger.py`** is the window. One background worker runs every SCPI call and the
  stream test, one at a time; results come back through the same queue as recorder events, which
  the window polls every 50 ms. Plots are drawn on a canvas (no matplotlib).

## Stream message

From LibreVNA-GUI `streamingserver.cpp`: one newline-terminated JSON object per point, with
`pointNum`, `frequency` and `dBm` (or `time` in zero span), `Z0`, and a `measurements` object
with `<name>_real` / `<name>_imag`. The calibrated stream is only fed while a calibration is
active (`vna.cpp`, `VNA::NewDatapoint`). With averaging, each streamed point is the running mean
of the last N sweeps at that point.

## Sweep boundaries

A new sweep starts when `pointNum` stops increasing (it wraps back down). If the point count is
known (from SCPI, or learned from the first full sweep), a sweep is also closed as soon as its
last point arrives, so it is written without waiting for the next sweep. Points that arrive
after their sweep was closed (the sweep is longer than expected) are counted and reported. When
the window sees the point count change over SCPI, it calls `set_expected_points`.

## Events

`add_event` stores the press time (`perf_counter`). When a sweep is written, each row takes the
labels of all pending events marked at or before its arrival time, so an event lands on the
first point that arrived after the press. The meta file is rewritten (atomically) after events.

## Stop behaviour

- **Graceful stop:** finish the sweep in progress, write it, end.
- **Force stop:** write the sweep in progress as incomplete (`complete = 0`).
- **Limits:** max sweeps ends right after that sweep is written; max time follows the
  "Stop finishes the current sweep" option.
- **Errors** (stream closed, disk full, file locked) end the recording with a plain-language
  message; everything written so far stays on disk, and the meta file records the error.

## Files

The CSV is opened with exclusive create (`"x"`), so an existing file can never be replaced.
Settings and logs live in `%APPDATA%\LibreVNA Sweep Logger` (`~/.config/librevna-sweep-logger`
elsewhere). Settings from version 1.0 (`~\.librevna_sweep_logger.json`) are read if no new
settings file exists.

## Theme

At start-up the window reads `AppsUseLightTheme` from the registry. Light: the native `vista`
ttk theme. Dark: `clam` with a dark palette and a dark title bar. Fonts come from Tk's named
system fonts; sizes and plot margins follow the display scaling.

## Build

PyInstaller bundles both modules and `icon.ico` into one windowed exe
(`build_windows.bat` locally, the GitHub workflow in CI). Version: `APP_VERSION` in
`librevna_logger.py`; release tags must match it.
