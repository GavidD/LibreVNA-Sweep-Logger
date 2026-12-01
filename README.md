# LibreVNA Sweep Logger

A small Windows-friendly GUI that records **every sweep** from a [LibreVNA](https://github.com/jankae/LibreVNA) to CSV, with a **timestamp on every data point**. Press Start and Stop to control recording. It also plots the latest sweep and tracks the resonance frequency over time.

Built for time-resolved resonator work (for example a split-ring resonator while salt dissolves into water), where you want $f_0$ and $Q$ against time rather than a single snapshot.

> **Status:** tested end to end against a simulated LibreVNA-GUI (`dev/fake_librevna.py`). Feedback from real hardware runs is welcome, so please open an issue if the stream format or timing differs from what is described here.

## How it works

LibreVNA-GUI stays in charge of the hardware. The logger connects to two of its TCP servers:

| Server | Default port | Used for |
|---|---|---|
| SCPI | 19542 | Optional. Reads or applies sweep settings and learns the point count. |
| Streaming (VNA data) | 19000 raw, 19001 calibrated, 19002 de-embedded | Required. Sends each measured point as JSON as soon as the GUI receives it. |

Each point is timestamped when it arrives at the PC, using a high-resolution monotonic clock. Points are grouped into sweeps with LibreVNA's `pointNum` counter. A finished sweep is written to disk and flushed straight away, so a crash loses at most the sweep in progress.

## Quick start

1. **LibreVNA-GUI:** connect and calibrate the VNA, switch to VNA mode, and let it sweep continuously (not single sweep).
2. **LibreVNA-GUI → Window → Preferences:** enable the SCPI server (on by default) and the **VNA calibrated data** streaming server.
3. Run the logger (`LibreVNA_Sweep_Logger.exe`, or `python librevna_logger.py`).
4. Click **Connect / Test**. It listens to the stream for 2 s and reports what it sees.
5. Choose an output folder, then press **START**. Press **STOP** to finish.

### Controls

- **START:** waits for a fresh sweep by default, so the first sweep in the file is never partial.
- **STOP:** finishes the current sweep first. Press again (**STOP NOW**) to cut it short; that sweep is kept with `complete = 0`.
- **Max sweeps / Max time:** stop automatically.
- **Read from VNA / Apply to VNA:** read or set start/stop, points, IF bandwidth and power over SCPI.
- **Notes:** free text saved in the `_meta.json` file next to the CSV.

## Output

Each run writes two files into the chosen folder:

- `prefix_YYYYMMDD_HHMMSS.csv`: one row per point.
- `prefix_YYYYMMDD_HHMMSS_meta.json`: VNA settings, notes, start time and column descriptions.

See [docs/CSV_FORMAT.md](docs/CSV_FORMAT.md) for every column and [docs/ANALYSIS.md](docs/ANALYSIS.md) for loading and fitting the data.

## Download or build the Windows .exe

- **From GitHub:** the workflow in `.github/workflows/build-windows.yml` builds the exe on every push. Open the Actions tab, pick the latest run, and download the `LibreVNA_Sweep_Logger` artifact. Pushing a tag such as `v1.0` also attaches the exe to a GitHub release.
- **On your own PC:** install Python 3.9 or newer from python.org, then double-click `build_windows.bat`. The result is `dist\LibreVNA_Sweep_Logger.exe`, a single file that needs no Python on the target PC.

Running from source needs nothing beyond the Python standard library (tkinter ships with the python.org Windows installer).

## Repository layout

| Path | Purpose |
|---|---|
| `librevna_logger.py` | The GUI application |
| `vna_core.py` | SCPI client, stream parser, sweep recorder and CSV writer (no GUI code) |
| `build_windows.bat` | Local PyInstaller build |
| `.github/workflows/build-windows.yml` | Cloud build of the exe |
| `icon.ico` | Application icon |
| `dev/fake_librevna.py` | Simulated LibreVNA-GUI (SCPI + stream) for testing without hardware |
| `dev/test_core.py` | End-to-end test of the recorder against the simulator |
| `dev/make_synthetic_csv.py` | Writes a synthetic logger CSV for testing analysis code |
| `docs/` | CSV format, architecture and analysis notes |

## Testing without hardware

```
python dev/fake_librevna.py        # simulated LibreVNA-GUI with a drifting S21 resonance
python librevna_logger.py          # host = localhost, then Connect / Test and Start
python dev/test_core.py out.csv limit    # scripted recorder test (modes: limit, stop, learn, force)
```

`python dev/fake_librevna.py --flat` sends the alternative JSON layout (flat `S21_real` keys instead of a nested `measurements` object). The parser accepts both.

## Timing notes

- Timestamps record when each point **reached this PC**. That includes USB and LibreVNA-GUI forwarding delay, typically a few milliseconds and roughly constant. Relative timing within and between sweeps is reliable to about that level.
- If several points arrive in one TCP packet they share a timestamp.

## Troubleshooting

- **"Cannot connect to the streaming server":** the streaming server is not enabled in LibreVNA-GUI, or the port doesn't match the stream you picked.
- **Port connects but "NOTHING arrived":** LibreVNA-GUI isn't sending data. Check that it is connected to the VNA, in VNA mode, and sweeping continuously with the trace updating. Try the raw stream (19000).
- **"Data arriving, but not VNA points":** the port is a spectrum-analyzer stream. Use a VNA stream.
- **Never starts recording:** untick *Start on a fresh sweep* and try again.
- **Windows Defender flags the exe:** a common false positive for PyInstaller one-file builds. Building it yourself with the `.bat` usually avoids it.
- **Averaging above 1:** check a short test file first, because averaging may change what the stream sends per sweep.
- **Excel locks the CSV while it is open:** copy the file and open the copy while recording.

## Contributing

Issues and pull requests are welcome. Run `python dev/test_core.py` against the simulator before submitting changes to `vna_core.py`.
