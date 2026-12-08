# LibreVNA Sweep Logger — notes for Claude Code

Windows GUI (tkinter) that records every LibreVNA sweep to CSV with a per-point timestamp.
GitHub: https://github.com/GavidD/LibreVNA-Sweep-Logger (branch `main`).

## Layout
- `vna_core.py` — no GUI code. `ScpiClient` (SCPI, port 19542), `parse_stream_object` / `probe_stream`
  (newline-delimited JSON from the streaming servers 19000 raw / 19001 calibrated / 19002 de-embedded),
  `RecorderConfig`, `SweepRecorder` (thread; groups points into sweeps by `pointNum` wrap, writes one
  finished sweep at a time with flush + fsync).
- `librevna_logger.py` — tkinter GUI (dark theme, canvas plots, Start/Stop, Connect/Test, SCPI read/apply).
  Talks to the recorder thread through a queue. Settings saved to `~/.librevna_sweep_logger.json`.
- `dev/fake_librevna.py` — simulated LibreVNA-GUI (SCPI + stream) for testing without hardware.
- `dev/test_core.py` — end-to-end recorder tests against the fake server.
- `dev/make_synthetic_csv.py` — synthetic resonator CSV for analysis work.
- `docs/CSV_FORMAT.md`, `docs/ARCHITECTURE.md`, `docs/ANALYSIS.md` — format, design, analysis notes.
- `build_windows.bat`, `.github/workflows/build-windows.yml` — PyInstaller one-file .exe; the workflow
  builds on push/PR and attaches the .exe to a GitHub release on `v*` tags.

## Commands
- Run: `python librevna_logger.py`
- Tests: start `python dev/fake_librevna.py` in one terminal, then `python dev/test_core.py [out.csv] [limit|stop|learn|force]`
- Fake VNA also works with the GUI: run it, then Connect to 127.0.0.1
- Build .exe (Windows): `build_windows.bat`

## CSV columns
`sweep, point, timestamp, t_rel_s, t_in_sweep_s, frequency_Hz,` then for each S-parameter
`<P>_re, <P>_im, <P>_dB, <P>_deg`, then `complete` (1 = full sweep, 0 = cut short by STOP NOW).
Downstream analysis notebooks rely on these names; do not rename them.

## Known gaps / unverified
- The streaming JSON format was written from docs and not fully checked against LibreVNA source;
  the parser accepts both a `measurements` dict and flat `S21_real`/`S21_imag` keys.
- The GUI was only exercised with a stubbed tkinter; the .exe and the GitHub workflow were never run.
- Real runs have since been recorded with it (e.g. Salt_20261201_120447.csv for the SRR salt series).
- An earlier "stuck on waiting" report led to the diagnostics in `probe_stream`; the root cause was
  never confirmed (likely the calibrated streaming server not enabled in Window → Preferences).

## Conventions
- Keep `vna_core.py` free of GUI imports so it stays testable headless.
- Timestamps: perf_counter at arrival, mapped once to wall clock at Start.
- Never lose data: write per completed sweep, flush and fsync.
