# LibreVNA Sweep Logger — notes for Claude Code

Windows GUI (tkinter) that records every LibreVNA sweep to CSV with a per-point timestamp and
event markers. Used in a UBCO split-ring-resonator lab (S11/S21/S22 while adding salt; f0, Q_L,
Q_0 and coupling analysed in Jupyter). Students with little coding experience run it.
GitHub: https://github.com/GavidD/LibreVNA-Sweep-Logger (branch `main`).

## Layout
- `vna_core.py` — no GUI code. `ScpiClient` (port 19542; a timeout closes the connection),
  `parse_stream_object` (format checked against LibreVNA-GUI `streamingserver.cpp`),
  `probe_stream`, `SweepRecorder` thread (groups points into sweeps by `pointNum` wrap, writes
  one finished sweep at a time with flush + fsync, places event markers, writes the meta file).
- `librevna_logger.py` — window. One worker thread runs all SCPI calls; SCPI polled every 3 s to
  show the VNA's settings and detect changes while recording. Theme follows Windows light/dark.
  Settings and a rotating log in `%APPDATA%\LibreVNA Sweep Logger`.
- `tests/` — `python -m unittest discover tests -v`. `tests/golden/reference_v1.0.csv` was
  recorded with the original v1.0 code; data columns must keep matching it.
- `dev/fake_librevna.py` — simulated LibreVNA-GUI (SCPI + stream); `--no-cal`, `--points`.
- `docs/QUICKSTART.md` (students), `README.md` (maintainers), `docs/CSV_FORMAT.md`,
  `docs/ARCHITECTURE.md`, `docs/ANALYSIS.md`.
- `build_windows.bat`, `.github/workflows/build-windows.yml` — tests, then PyInstaller one-file
  exe; tag `vX.Y.Z` matching `APP_VERSION` publishes a release.

## Commands
- Run: `python librevna_logger.py` (with `python dev/fake_librevna.py` for no hardware, host localhost)
- Tests: `python -m unittest discover tests -v`
- GUI screenshots on Linux: `xvfb-run` with a Python that has tkinter (`/usr/bin/python3.12` in the
  cloud container after `apt-get install python3-tk`).

## CSV columns
`sweep, point, timestamp, t_rel_s, t_in_sweep_s, frequency_Hz,` then for each S-parameter
`<P>_re, <P>_im, <P>_dB, <P>_deg`, then `complete`, then `event` (added in 1.1.0).
Downstream notebooks rely on these names and order: never rename or reorder; new columns go last.

## LibreVNA-GUI facts (from its source, 1.6.5)
- Streaming servers are off by default and only start when LibreVNA-GUI starts.
- The calibrated stream (19001) sends nothing unless a calibration is active
  (`:VNA:CALibration:ACTIVE?` returns `None`).
- Averaging N streams a running mean of the last N sweeps.
- Unknown SCPI queries get no reply at all (only the ESR error bit is set).

## Known gaps
- Not run on real hardware since 1.1.0; the exe and GitHub workflow not yet run on Windows.
- Changing the range (not the point count) mid-run is only marked by an event.
- No automatic reconnect if LibreVNA-GUI restarts; recording stops cleanly.

## Conventions
- Keep `vna_core.py` free of GUI imports.
- Do not change how data is captured or computed without evidence and a golden-test check.
- Timestamps: perf_counter at arrival, mapped once to wall clock at Start.
- Never lose data: write per completed sweep, flush and fsync; never overwrite files
  (exclusive create, ` (n)` suffix).
- Messages to the user say what happened and what to do next; details go to the log file.
- Ask before pushing to GitHub or creating tags/releases.
