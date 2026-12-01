# Architecture

```
LibreVNA hardware --USB--> LibreVNA-GUI --TCP 19000/19001/19002 (JSON lines)--> SweepRecorder thread --> CSV
                                         \--TCP 19542 (SCPI)-----------------> ScpiClient (settings only)
Tk GUI  <-- queue of events (log / status / sweep / done / error) -- SweepRecorder
```

## Modules

- **`vna_core.py`** has no GUI code and can be imported on its own.
  - `ScpiClient`: line-based SCPI over TCP. Reads and applies sweep settings.
  - `parse_stream_object`: turns one JSON line into a `StreamPoint`. It accepts a nested `measurements` object or flat `S21_real` / `S21_imag` keys.
  - `probe_stream`: listens for a few seconds and reports what arrives (used by Connect / Test).
  - `SweepRecorder`: a thread that reads the stream, groups points into sweeps and writes the CSV.
- **`librevna_logger.py`** is the tkinter GUI. It owns a `SweepRecorder`, polls its event queue every 50 ms, and draws the plots on a small canvas widget. No matplotlib dependency.

## Stream message

LibreVNA-GUI sends one newline-terminated JSON object per point. For VNA data the keys are `pointNum`, `frequency` (or `time` in zero-span), `dBm`, `Z0` and a nested `measurements` object whose keys are `<name>_real` and `<name>_imag`.

## Sweep boundaries

A new sweep starts when `pointNum` stops increasing (it wraps back down). If the point count is known (from SCPI, or learned from the first full sweep), a sweep is also closed as soon as its last point arrives, so the CSV is written without waiting for the next sweep to begin.

## Stop behaviour

- **Graceful stop:** the recorder finishes the sweep in progress, writes it, then ends.
- **Force stop:** the sweep in progress is written as partial (`complete = 0`).
- **Limits:** reaching max sweeps ends the run right after that sweep is written. Max duration follows the "Stop finishes the current sweep" setting.

## Build

PyInstaller bundles `librevna_logger.py` and `vna_core.py` into a single windowed exe with `icon.ico`. `build_windows.bat` does it locally and the GitHub workflow does the same on a Windows runner.
