# LibreVNA Sweep Logger

A Windows program that records **every sweep** from a [LibreVNA](https://github.com/jankae/LibreVNA)
to CSV, with a **timestamp on every point**, and lets you mark events (for example "salt added")
during the run. Built for time-resolved resonator measurements in a teaching lab.

**Students:** read [docs/QUICKSTART.md](docs/QUICKSTART.md). This README is for whoever
maintains the setup.

## Download

Get `LibreVNA_Sweep_Logger.exe` from the repository's **Releases** page, or from the latest run
on the **Actions** tab (artifact `LibreVNA_Sweep_Logger`). It is a single file: no Python or
other installation needed. Windows 10 or 11, 64-bit.

## Requirements

- **LibreVNA-GUI 1.6.x.** The stream format and SCPI commands were checked against the
  LibreVNA-GUI source (`streamingserver.cpp`, `vna.cpp`, version 1.6.5, November 2026).
  Older versions are untested; the logger shows a warning if the version is not 1.6.
- In LibreVNA-GUI: SCPI server on (port 19542) and at least one VNA streaming server on
  (19000 raw, 19001 calibrated, 19002 de-embedded). Streaming servers are off by default and
  only start when LibreVNA-GUI starts, so restart it after enabling one.
- The **calibrated** stream sends nothing unless a calibration is active. The logger checks
  this over SCPI before recording.

## How it works

```
LibreVNA --USB--> LibreVNA-GUI --TCP 19000/19001/19002, one JSON line per point--> recorder thread --> CSV + meta.json
                               \--TCP 19542 SCPI <--> settings, calibration state, change detection
```

- `vna_core.py` (no GUI code): SCPI client, stream parser, and the `SweepRecorder` thread.
  Points are timestamped on arrival (`perf_counter`, mapped once to wall-clock time at Start)
  and grouped into sweeps by LibreVNA's `pointNum`. Each completed sweep is written, flushed and
  fsynced before the next one is collected.
- `librevna_logger.py`: the tkinter window. All SCPI and stream tests run in a background
  worker, so the window never freezes. It polls LibreVNA-GUI every 3 s to show the VNA's real
  settings, and while recording adds an event to the file if the settings change.

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). File format:
[docs/CSV_FORMAT.md](docs/CSV_FORMAT.md). Analysis notes: [docs/ANALYSIS.md](docs/ANALYSIS.md).

## Where things are stored

| What | Where |
|---|---|
| Data | The folder chosen in the window (default `Documents\LibreVNA_logs`) |
| Settings (last folder, stream, options) | `%APPDATA%\LibreVNA Sweep Logger\settings.json` |
| Log file (5 rotating files of 2 MB) | `%APPDATA%\LibreVNA Sweep Logger\logs\librevna_sweep_logger.log` |

The log records start-up details, every connection, each recording's settings, events, warnings,
and full tracebacks for unexpected errors. The **Log file** button opens its folder.

## Development

Run from source with Python 3.9 or newer (python.org installer, which includes tkinter):

```bash
python librevna_logger.py
```

Without hardware, start the simulated LibreVNA-GUI first and use host `localhost`:

```bash
python dev/fake_librevna.py
```

Options: `--points 501`, `--point-ms 1`, `--no-cal` (reports no active calibration),
`--flat` (flat JSON keys). Changing settings through SCPI while it runs (or with Apply to VNA)
changes the stream, which is how mid-run settings changes can be tested.

Tests (no hardware, about 5 s):

```bash
python -m unittest discover tests -v
```

They include a **golden check**: `tests/golden/reference_v1.0.csv` was recorded with the
original v1.0 code from a fixed stream (`tests/replay.py`), and every data column must still
match it exactly. Do not regenerate it unless the data format is meant to change.

`dev/make_synthetic_csv.py` writes a large synthetic CSV for testing analysis notebooks.

## Building the exe

- **GitHub:** every push runs `.github/workflows/build-windows.yml` on a Windows runner: tests,
  then PyInstaller. Download the exe from the run's artifacts.
- **Locally on Windows:** double-click `build_windows.bat`. It runs the tests, creates `.venv`,
  installs the pinned PyInstaller from `requirements.txt` and writes
  `dist\LibreVNA_Sweep_Logger.exe`.

### Making a release

1. Run through [docs/LAB_CHECKLIST.md](docs/LAB_CHECKLIST.md) on the lab PC.
2. Set `APP_VERSION` in `librevna_logger.py` (for example `1.1.0`) and commit.
3. Tag and push: `git tag v1.1.0` then `git push origin v1.1.0`.
4. The workflow checks the tag matches `APP_VERSION`, builds, and publishes a GitHub release with
   the exe and the quick start.

## Known limitations

- Timestamps are when data reaches the PC: a few ms after measurement, through USB and
  LibreVNA-GUI. Points that arrive in one network read share a timestamp.
- With averaging above 1, LibreVNA-GUI streams a running average: each recorded sweep is the
  mean of the last N sweeps, which smooths changes over N sweeps. The logger warns at Start.
- A sweep's length is taken from SCPI at Start. If the point count is changed during a
  recording, the logger notices within about 3 s, adds an event and switches to the new
  length; points beyond the old length in the sweeps before that are not recorded and are
  counted in the log and meta file. Changing the range without the point count is only marked
  by the event. Start a new recording after changing settings.
- The set of S-parameters is fixed by the first sweep of a recording.
- If LibreVNA-GUI closes or restarts, recording stops (all completed sweeps are kept); press
  Start again for a new file.
- Power sweeps and the spectrum analyzer mode are not supported. Zero span is recorded with a
  `time_s` column instead of `frequency_Hz`.
- The theme follows the Windows light/dark setting at start-up.
- Windows Defender sometimes flags one-file PyInstaller programs. Building with
  `build_windows.bat` on the lab PC usually avoids it.

## Layout

| Path | Purpose |
|---|---|
| `librevna_logger.py` | The window |
| `vna_core.py` | SCPI client, stream parser, recorder and CSV writer |
| `tests/` | Unit and end-to-end tests, golden reference CSV |
| `dev/fake_librevna.py` | Simulated LibreVNA-GUI (SCPI + stream) |
| `dev/make_synthetic_csv.py` | Synthetic data for analysis code |
| `docs/` | Quick start, lab acceptance checklist, CSV format, architecture, analysis notes |
| `build_windows.bat`, `.github/workflows/build-windows.yml` | Builds |
