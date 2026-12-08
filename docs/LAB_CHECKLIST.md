# Lab acceptance checklist

Run on the lab PC with the real LibreVNA before handing a new version to students.
Tick each item; note anything unexpected and attach the log file (**Log file** button).

## Install
- [ ] Download `LibreVNA_Sweep_Logger.exe` from the release (or Actions artifact) onto a PC
      without Python. It starts. If SmartScreen appears, *More info > Run anyway* works.
- [ ] Windows light mode: native light look. Switch Windows to dark mode, restart the logger:
      dark look and dark title bar. Text is sharp at 100 % and 150 % display scaling, and
      Start/Stop are visible without scrolling at the smallest window size.

## Connection
- [ ] LibreVNA-GUI closed: section 1 shows *Not found*; Test connection says it is not running.
- [ ] Start LibreVNA-GUI without a VNA: LibreVNA-GUI green, VNA *Not connected*.
- [ ] Connect the VNA: serial shown. Section 2 shows the sweep settings set in LibreVNA-GUI
      (for example 46-56 MHz, 501 points). Change a setting in LibreVNA-GUI: section 2 follows
      within about 3 s.
- [ ] No calibration active, calibrated stream: Calibration shows *None loaded*; Start refuses
      with the calibration message. With the raw stream (19000) it records.
- [ ] Calibration active: Test connection shows *OK, 501 points, S11 S21 S22* (whatever traces
      are enabled).
- [ ] Single button pressed in LibreVNA-GUI: Start refuses with the Single sweep message.

## Recording
- [ ] Record 5 minutes. State goes Waiting, then Recording; sweep count, points, elapsed time
      and the latest minimum update; the tracker plot follows the resonance.
- [ ] Mark three events: one with a label (`salt 1 g`), one empty, one by pressing Enter.
      They appear in the list and as lines on the tracker.
- [ ] Edit Notes during the recording.
- [ ] Stop: it finishes the sweep. Show file opens Explorer with the CSV selected.
- [ ] Open the CSV: columns as in `docs/CSV_FORMAT.md`, `event` last, three rows with event
      labels, every sweep 501 rows with `complete` = 1. The meta file has the settings, notes
      (edited text), the three events with sweep/point, and an end time.
- [ ] Load it in the analysis notebook: f0 / Q results look like earlier runs (for example
      `Salt_20261201_120447.csv`).
- [ ] Start and Stop now quickly: the last sweep is kept with `complete` = 0.

## Things going wrong
- [ ] Start again with the same file name within the same second, or rename an old file to the
      next name: the new file gets ` (1)`; the old one is untouched.
- [ ] While recording, change the number of points in LibreVNA-GUI: a `settings changed: ...`
      event appears in the window and the CSV; later sweeps have the new length and are complete.
- [ ] While recording, open the CSV in Excel: recording continues (check the sweep count keeps
      rising and the file has all sweeps after Stop).
- [ ] While recording, close LibreVNA-GUI: the logger stops with a plain message; the completed
      sweeps are in the file; the meta file has `stopped_by_error`.
- [ ] Output folder on a nearly full USB stick (or a read-only folder): a plain message; the file
      holds every sweep before the failure.
- [ ] Averaging set to 4 in LibreVNA-GUI: a warning about running averages at Start.
- [ ] Long run: at least 1 hour (ideally the length of a real lab session); memory use in Task
      Manager stays flat; no gaps in `sweep` numbers.

## Log file
- [ ] **Log file** opens `%APPDATA%\LibreVNA Sweep Logger\logs` with the log selected; it shows
      the version, the connections, the recording settings, the events and any errors.
