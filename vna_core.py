"""
vna_core.py - Non-GUI core for the LibreVNA sweep logger.

Talks to LibreVNA-GUI (which must be running and connected to the VNA):
  * SCPI server (default TCP 19542) - optional, used to read/apply sweep settings
  * Streaming server (default TCP 19001 = calibrated VNA data) - every measured
    point is pushed as one JSON line the moment the GUI receives it. Each point
    is timestamped on arrival with a high-resolution monotonic clock.

Data is written to CSV one complete sweep at a time (flushed to disk after
every sweep, so a crash loses at most the sweep in progress).
"""

from __future__ import annotations

import cmath
import csv
import datetime as _dt
import json
import math
import os
import queue
import socket
import threading
import time
from dataclasses import dataclass, field

DEFAULT_SCPI_PORT = 19542
DEFAULT_STREAM_PORT = 19001  # 19000 = raw, 19001 = calibrated, 19002 = de-embedded


# --------------------------------------------------------------------------
# SCPI client
# --------------------------------------------------------------------------
class ScpiError(Exception):
    pass


class ScpiClient:
    """Minimal line-based SCPI client for the LibreVNA-GUI TCP server."""

    def __init__(self, host: str = "localhost", port: int = DEFAULT_SCPI_PORT,
                 timeout: float = 2.0):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock: socket.socket | None = None
        self._buf = b""
        self._lock = threading.Lock()

    def connect(self):
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            raise ScpiError(
                f"Cannot reach LibreVNA-GUI SCPI server at {self.host}:{self.port} ({e}). "
                "Is LibreVNA-GUI running with the SCPI server enabled?") from e
        self.sock.settimeout(self.timeout)
        self._buf = b""

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def cmd(self, command: str):
        with self._lock:
            self._send(command)

    def query(self, command: str, timeout: float | None = None) -> str:
        with self._lock:
            self._send(command)
            return self._readline(timeout)

    def _send(self, command: str):
        if not self.sock:
            raise ScpiError("SCPI not connected")
        self.sock.sendall(command.encode("ascii") + b"\n")

    def _readline(self, timeout: float | None) -> str:
        deadline = time.monotonic() + (timeout or self.timeout)
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScpiError("Timed out waiting for SCPI response")
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise ScpiError("Timed out waiting for SCPI response")
            if not chunk:
                raise ScpiError("SCPI connection closed by LibreVNA-GUI")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("ascii", errors="replace").strip()

    # ---- convenience -----------------------------------------------------
    def identify(self) -> str:
        return self.query("*IDN?")

    def device(self) -> str:
        return self.query(":DEV:CONN?")

    def read_sweep_settings(self) -> dict:
        """Best-effort read of the current sweep settings (None where unsupported)."""
        q = {
            "start_hz": ":VNA:FREQuency:START?",
            "stop_hz": ":VNA:FREQuency:STOP?",
            "points": ":VNA:ACQuisition:POINTS?",
            "ifbw_hz": ":VNA:ACQuisition:IFBW?",
            "power_dbm": ":VNA:STIMulus:LVL?",
            "averages": ":VNA:ACQuisition:AVG?",
        }
        out = {}
        for k, cmd in q.items():
            try:
                out[k] = float(self.query(cmd))
            except (ScpiError, ValueError):
                out[k] = None
        return out

    def apply_sweep_settings(self, start_hz: float, stop_hz: float, points: int,
                             ifbw_hz: float, power_dbm: float, averages: int = 1):
        self.cmd(":DEV:MODE VNA")
        self.cmd(":VNA:SWEEP FREQUENCY")
        self.cmd(f":VNA:STIMulus:LVL {power_dbm:g}")
        self.cmd(f":VNA:ACQuisition:IFBW {ifbw_hz:g}")
        self.cmd(f":VNA:ACQuisition:AVG {int(averages)}")
        self.cmd(f":VNA:ACQuisition:POINTS {int(points)}")
        self.cmd(f":VNA:FREQuency:START {start_hz:.0f}")
        self.cmd(f":VNA:FREQuency:STOP {stop_hz:.0f}")
        # *ESR? reports command errors (bit 0x20 = command error, 0x10 = execution)
        try:
            esr = int(self.query("*ESR?"))
            if esr & 0x3C:
                raise ScpiError(f"LibreVNA-GUI reported an error applying settings (ESR={esr})")
        except ValueError:
            pass


# --------------------------------------------------------------------------
# Stream parsing
# --------------------------------------------------------------------------
@dataclass
class StreamPoint:
    point_num: int
    x: float                  # frequency in Hz (or time in s for zero-span)
    x_name: str               # "frequency" or "time"
    values: dict[str, complex]


def parse_stream_object(obj: dict) -> StreamPoint | None:
    """Turn one decoded JSON object from the streaming server into a StreamPoint.

    Accepts measurements either nested ({"measurements": {"S11_real": .., "S11_imag": ..}})
    or flat at top level ({"S11_real": .., ...}). Returns None for non-VNA data.
    """
    if not isinstance(obj, dict) or "pointNum" not in obj:
        return None
    if "frequency" in obj:
        x_name, x = "frequency", obj["frequency"]
    elif "time" in obj:
        x_name, x = "time", obj["time"]
    else:
        return None
    meas = obj.get("measurements")
    if not isinstance(meas, dict):
        meas = obj
    values: dict[str, complex] = {}
    for key, re_val in meas.items():
        if key.endswith("_real"):
            base = key[:-5]
            im_val = meas.get(base + "_imag")
            if im_val is None:
                continue
            try:
                values[base] = complex(float(re_val), float(im_val))
            except (TypeError, ValueError):
                continue
        elif isinstance(re_val, (list, tuple)) and len(re_val) == 2 and meas is not obj:
            try:
                values[key] = complex(float(re_val[0]), float(re_val[1]))
            except (TypeError, ValueError):
                continue
    if not values:
        return None
    return StreamPoint(int(obj["pointNum"]), float(x), x_name, values)


def _param_sort_key(name: str):
    # S11, S12, S21, S22 ... then anything else alphabetically
    return (0 if name.startswith("S") and name[1:].isdigit() else 1, name)


def to_db(z: complex) -> float:
    a = abs(z)
    return 20.0 * math.log10(a) if a > 0 else float("-inf")


def to_deg(z: complex) -> float:
    return math.degrees(cmath.phase(z))


def probe_stream(host: str, port: int, seconds: float = 2.0) -> dict:
    """Listen on the stream for a few seconds and report what arrives."""
    out = {"bytes": 0, "lines": 0, "points": 0, "first_line": "", "params": set(),
           "max_point": None}
    sock = socket.create_connection((host, port), timeout=2)
    sock.settimeout(0.2)
    buf = b""
    t_end = time.monotonic() + seconds
    try:
        while time.monotonic() < t_end:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            out["bytes"] += len(chunk)
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                ln = ln.strip()
                if not ln:
                    continue
                out["lines"] += 1
                if not out["first_line"]:
                    out["first_line"] = ln[:300].decode("utf-8", "replace")
                try:
                    pt = parse_stream_object(json.loads(ln))
                except ValueError:
                    pt = None
                if pt:
                    out["points"] += 1
                    out["params"].update(pt.values)
                    out["max_point"] = max(out["max_point"] or 0, pt.point_num)
    finally:
        sock.close()
    return out


# --------------------------------------------------------------------------
# Recorder
# --------------------------------------------------------------------------
@dataclass
class RecorderConfig:
    host: str = "localhost"
    stream_port: int = DEFAULT_STREAM_PORT
    csv_path: str = "librevna_sweeps.csv"
    wait_for_new_sweep: bool = True     # discard the partial sweep in progress at Start
    finish_sweep_on_stop: bool = True   # Stop finishes the current sweep first
    max_sweeps: int = 0                 # 0 = unlimited
    max_duration_s: float = 0.0         # 0 = unlimited
    expected_points: int | None = None  # from SCPI if known; otherwise learned
    write_db_phase: bool = True         # also write |S| dB and phase columns
    metadata: dict = field(default_factory=dict)


@dataclass
class _Sweep:
    index: int
    rows: list = field(default_factory=list)   # (pn, x, t_perf, values)


class SweepRecorder(threading.Thread):
    """Background thread: reads the stream, groups points into sweeps, writes CSV.

    Events posted to `events` (a queue.Queue) as tuples:
      ("log", str)
      ("status", str)
      ("sweep", dict)   # summary + data of a finished sweep (for plotting)
      ("done", dict)    # final summary
      ("error", str)
    """

    def __init__(self, cfg: RecorderConfig, events: queue.Queue | None = None):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.events = events or queue.Queue()
        self._stop_req = threading.Event()
        self._force_stop = threading.Event()
        # state
        self.sweeps_written = 0
        self.points_written = 0
        self.points_seen = 0
        self._current: _Sweep | None = None
        self._last_pn: int | None = None
        self._rec_started = False
        self._expected = cfg.expected_points
        self._learned_points: int | None = None
        self._params: list[str] | None = None
        self._x_name = "frequency"
        self._csv_file = None
        self._writer = None
        self._finished = False
        self.t0_perf = 0.0
        self.t0_wall = 0.0

    # ---- control from GUI thread -----------------------------------------
    def request_stop(self):
        """Graceful stop (finishes current sweep if configured)."""
        if self.cfg.finish_sweep_on_stop and not self._stop_req.is_set():
            self._stop_req.set()
            self._post("status", "Stopping after the current sweep completes...")
        else:
            self.force_stop()

    def force_stop(self):
        self._stop_req.set()
        self._force_stop.set()

    # ---- helpers ---------------------------------------------------------
    def _post(self, kind, payload):
        self.events.put((kind, payload))

    def _wall(self, t_perf: float) -> float:
        return self.t0_wall + (t_perf - self.t0_perf)

    def _iso(self, t_perf: float) -> str:
        return _dt.datetime.fromtimestamp(self._wall(t_perf)).astimezone().isoformat(
            timespec="microseconds")

    # ---- main loop -------------------------------------------------------
    def run(self):
        sock = None
        try:
            self.t0_perf = time.perf_counter()
            self.t0_wall = time.time()
            try:
                sock = socket.create_connection((self.cfg.host, self.cfg.stream_port), timeout=3)
            except OSError as e:
                raise RuntimeError(
                    f"Cannot connect to the LibreVNA-GUI streaming server at "
                    f"{self.cfg.host}:{self.cfg.stream_port} ({e}).\n"
                    "Enable it in LibreVNA-GUI: Preferences > Streaming Servers "
                    "(VNA calibrated data, port 19001).") from e
            sock.settimeout(0.1)
            self._open_csv()
            self._post("log", f"Connected to stream {self.cfg.host}:{self.cfg.stream_port}")
            self._post("log", f"Writing {self.cfg.csv_path}")
            self._post("status", "Waiting for the start of a new sweep..."
                       if self.cfg.wait_for_new_sweep else "Recording...")

            buf = b""
            last_data = time.perf_counter()
            warned_idle = False
            bytes_rx = lines_rx = parsed_rx = 0
            first_line_logged = False
            warned_unparsed = False
            t_loop0 = time.perf_counter()
            while not self._finished:
                if self._force_stop.is_set():
                    self._finalize_current(complete=False, reason="stopped by user")
                    break
                if (self._stop_req.is_set() and self._current is None and self._rec_started):
                    break  # graceful stop requested between sweeps
                if self._stop_req.is_set() and not self._rec_started:
                    break
                try:
                    chunk = sock.recv(262144)
                except socket.timeout:
                    idle = time.perf_counter() - last_data
                    if idle > 5 and not warned_idle:
                        if bytes_rx == 0:
                            self._post("error",
                                f"Connected to port {self.cfg.stream_port}, but LibreVNA-GUI has sent "
                                "NOTHING on it. Check: (1) the VNA is actually sweeping (continuous, "
                                "not single/hold) and LibreVNA-GUI is in VNA mode; (2) the stream "
                                "type enabled on this port in Preferences matches (try the raw "
                                "stream, 19000); (3) the trace on screen is updating.")
                            self._post("status", "No data on the stream port - see log")
                        else:
                            self._post("status", "No data from LibreVNA-GUI for 5 s - is the sweep running?")
                        warned_idle = True
                    if self._stop_req.is_set() and idle > 3:
                        self._finalize_current(complete=False, reason="no data while stopping")
                        break
                    self._check_duration()
                    continue
                t_arrival = time.perf_counter()
                if not chunk:
                    self._post("error", "Streaming connection closed by LibreVNA-GUI")
                    self._finalize_current(complete=False, reason="stream closed")
                    break
                last_data = t_arrival
                bytes_rx += len(chunk)
                if warned_idle:
                    warned_idle = False
                    self._post("status", "Recording...")
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    lines_rx += 1
                    if not first_line_logged:
                        first_line_logged = True
                        self._post("log", "First stream message: " +
                                   line[:300].decode("utf-8", "replace"))
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    pt = parse_stream_object(obj)
                    if pt is None:
                        continue
                    parsed_rx += 1
                    self._on_point(pt, t_arrival)
                    if self._finished:
                        break
                if (not warned_unparsed and parsed_rx == 0 and lines_rx >= 20
                        and time.perf_counter() - t_loop0 > 2):
                    warned_unparsed = True
                    self._post("error",
                        f"Receiving data ({lines_rx} messages) but none are VNA points - this "
                        "port is probably a spectrum-analyzer stream. Use the VNA stream.")
                if (not self._rec_started and parsed_rx > 0 and not warned_unparsed
                        and time.perf_counter() - t_loop0 > 10):
                    warned_unparsed = True
                    self._post("error", f"Got {parsed_rx} points but never saw a sweep restart "
                               "(pointNum 0). Untick 'Start on a fresh sweep' and try again.")
                self._check_duration()
        except Exception as e:  # report to GUI
            self._post("error", str(e))
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
            self._close_csv()
            self._post("done", {
                "sweeps": self.sweeps_written,
                "points": self.points_written,
                "csv_path": self.cfg.csv_path,
                "elapsed_s": time.perf_counter() - self.t0_perf,
            })

    def _check_duration(self):
        if (self.cfg.max_duration_s > 0 and not self._stop_req.is_set()
                and time.perf_counter() - self.t0_perf >= self.cfg.max_duration_s):
            self._post("log", "Duration limit reached")
            self.request_stop() if self.cfg.finish_sweep_on_stop else self.force_stop()

    # ---- sweep state machine --------------------------------------------
    def _on_point(self, pt: StreamPoint, t: float):
        self.points_seen += 1
        pn = pt.point_num
        boundary = self._last_pn is not None and pn <= self._last_pn

        if self._current is not None and boundary:
            # Point counter wrapped: previous sweep ended
            self._finalize_current(complete=True)
            if self._finished:
                return

        if self._current is None:
            if self._stop_req.is_set() and self._rec_started:
                self._finished = True
                return
            if not self._rec_started and self.cfg.wait_for_new_sweep and not (pn == 0 or boundary):
                self._last_pn = pn
                return
            if self._rec_started and pn != 0 and not boundary:
                # tail of an already-finalized sweep (expected point count too small)
                self._last_pn = pn
                return
            self._rec_started = True
            self._current = _Sweep(index=self.sweeps_written + 1)
            if self.sweeps_written == 0:
                self._post("status", "Recording...")

        self._x_name = pt.x_name
        self._current.rows.append((pn, pt.x, t, pt.values))
        self._last_pn = pn

        n_exp = self._expected or self._learned_points
        if n_exp and pn >= n_exp - 1:
            self._finalize_current(complete=True)

    def _finalize_current(self, complete: bool, reason: str = ""):
        sw = self._current
        self._current = None
        if sw is None or not sw.rows:
            return
        n = len(sw.rows)
        if complete and self._expected is None:
            self._learned_points = max(self._learned_points or 0, sw.rows[-1][0] + 1)
        n_exp = self._expected or self._learned_points
        if complete and n_exp and n < n_exp:
            complete = False
            reason = reason or f"only {n} of {n_exp} points"
        self._write_sweep(sw, complete)
        t_first, t_last = sw.rows[0][2], sw.rows[-1][2]
        xs = [r[1] for r in sw.rows]
        data = {p: [r[3].get(p) for r in sw.rows] for p in (self._params or [])}
        self._post("sweep", {
            "index": sw.index,
            "points": n,
            "complete": complete,
            "duration_s": t_last - t_first,
            "start_iso": self._iso(t_first),
            "x_name": self._x_name,
            "x": xs,
            "data": data,
            "total_points": self.points_written,
            "elapsed_s": t_last - self.t0_perf,
        })
        if not complete:
            self._post("log", f"Sweep {sw.index} saved as PARTIAL ({n} points; {reason})")
        if self._stop_req.is_set():
            self._finished = True
        elif self.cfg.max_sweeps and self.sweeps_written >= self.cfg.max_sweeps:
            self._post("log", f"Sweep limit ({self.cfg.max_sweeps}) reached")
            self._finished = True

    # ---- CSV ------------------------------------------------------------
    def _open_csv(self):
        d = os.path.dirname(os.path.abspath(self.cfg.csv_path))
        os.makedirs(d, exist_ok=True)
        self._csv_file = open(self.cfg.csv_path, "w", newline="", encoding="utf-8")
        meta = dict(self.cfg.metadata)
        meta.update({
            "recording_start": _dt.datetime.fromtimestamp(self.t0_wall).astimezone().isoformat(),
            "stream": f"{self.cfg.host}:{self.cfg.stream_port}",
            "csv_file": os.path.basename(self.cfg.csv_path),
            "columns": {
                "sweep": "sweep number (1-based)",
                "point": "point index within sweep (from LibreVNA pointNum)",
                "timestamp": "local wall-clock time the point arrived at this PC (ISO 8601, us)",
                "t_rel_s": "seconds since Start was pressed (monotonic clock)",
                "t_in_sweep_s": "seconds since the first point of this sweep",
                "frequency_Hz": "stimulus frequency (time_s in zero-span mode)",
                "<P>_re/<P>_im": "complex S-parameter, real/imag",
                "<P>_dB/<P>_deg": "20log10|S| and phase in degrees",
                "complete": "1 if the sweep finished normally, 0 if cut short",
            },
        })
        with open(os.path.splitext(self.cfg.csv_path)[0] + "_meta.json", "w",
                  encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

    def _write_sweep(self, sw: _Sweep, complete: bool):
        if self._params is None:
            names = set()
            for r in sw.rows:
                names.update(r[3].keys())
            self._params = sorted(names, key=_param_sort_key)
            xcol = "frequency_Hz" if self._x_name == "frequency" else "time_s"
            header = ["sweep", "point", "timestamp", "t_rel_s", "t_in_sweep_s", xcol]
            for p in self._params:
                header += [f"{p}_re", f"{p}_im"]
                if self.cfg.write_db_phase:
                    header += [f"{p}_dB", f"{p}_deg"]
            header.append("complete")
            self._writer = csv.writer(self._csv_file)
            self._writer.writerow(header)
            self._post("log", "Parameters in stream: " + ", ".join(self._params))
        complete = "1" if complete else "0"
        t_first = sw.rows[0][2]
        rows = []
        for pn, x, t, vals in sw.rows:
            row = [sw.index, pn, self._iso(t), f"{t - self.t0_perf:.6f}",
                   f"{t - t_first:.6f}", f"{x:.6f}" if self._x_name == "time" else f"{x:.0f}"]
            for p in self._params:
                z = vals.get(p)
                if z is None:
                    row += ["", ""] + (["", ""] if self.cfg.write_db_phase else [])
                    continue
                row += [repr(z.real), repr(z.imag)]
                if self.cfg.write_db_phase:
                    row += [f"{to_db(z):.6f}", f"{to_deg(z):.6f}"]
            row.append(complete)
            rows.append(row)
        self._writer.writerows(rows)
        self._csv_file.flush()
        try:
            os.fsync(self._csv_file.fileno())
        except OSError:
            pass
        self.sweeps_written += 1
        self.points_written += len(rows)

    def _close_csv(self):
        if self._csv_file:
            try:
                self._csv_file.close()
            except OSError:
                pass
            self._csv_file = None
