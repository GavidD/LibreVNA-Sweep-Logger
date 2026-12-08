"""
Recording core for the LibreVNA Sweep Logger. No GUI code, so it can be tested headless.

LibreVNA-GUI must be running and connected to the VNA. Two of its TCP servers are used:
  * SCPI (default port 19542): optional, reads and applies sweep settings.
  * Streaming server (19000 raw, 19001 calibrated, 19002 de-embedded): one JSON line per
    measured point, sent as soon as LibreVNA-GUI has it. Format, from LibreVNA-GUI
    streamingserver.cpp:
      {"pointNum": 0, "frequency": 4.6e7, "dBm": -10, "Z0": 50,
       "measurements": {"S11_real": .., "S11_imag": .., "S21_real": .., ...}}
    In zero span "time" (s) replaces "frequency" and "dBm".

Each point is timestamped on arrival. Completed sweeps are written to CSV one at a time,
then flushed and fsynced, so a crash loses at most the sweep in progress.
"""

from __future__ import annotations

import cmath
import csv
import datetime as _dt
import errno
import json
import logging
import math
import os
import queue
import socket
import threading
import time
from dataclasses import dataclass, field

DEFAULT_SCPI_PORT = 19542
DEFAULT_STREAM_PORT = 19001

log = logging.getLogger("librevna_logger")


# --------------------------------------------------------------------------
# SCPI client
# --------------------------------------------------------------------------
class ScpiError(Exception):
    pass


class ScpiClient:
    """Line-based SCPI client for the LibreVNA-GUI TCP server.

    LibreVNA-GUI sends nothing back for a query it does not understand, so a timeout
    usually means an unsupported command. After any timeout the connection is closed:
    a late reply left in the socket would otherwise be read as the answer to the next
    query.
    """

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
                f"LibreVNA-GUI is not answering on {self.host}:{self.port}. Start LibreVNA-GUI, "
                "and check Window > Preferences > SCPI Server: Enable server, port "
                f"{self.port}. ({e})") from e
        self._buf = b""
        log.info("SCPI connected to %s:%s", self.host, self.port)

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            log.info("SCPI connection closed")
        self.sock = None

    @property
    def connected(self) -> bool:
        return self.sock is not None

    def cmd(self, command: str):
        with self._lock:
            self._send(command)
        log.debug("SCPI > %s", command)

    def query(self, command: str, timeout: float | None = None) -> str:
        with self._lock:
            self._send(command)
            try:
                reply = self._readline(timeout)
            except ScpiError:
                self.close()
                raise
        log.debug("SCPI > %s  < %s", command, reply)
        return reply

    def _send(self, command: str):
        if not self.sock:
            raise ScpiError("Not connected to LibreVNA-GUI (SCPI).")
        try:
            self.sock.sendall(command.encode("ascii") + b"\n")
        except OSError as e:
            self.close()
            raise ScpiError(f"Lost the SCPI connection to LibreVNA-GUI ({e}).") from e

    def _readline(self, timeout: float | None) -> str:
        deadline = time.monotonic() + (timeout or self.timeout)
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScpiError("LibreVNA-GUI did not answer a SCPI query in time.")
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise ScpiError("LibreVNA-GUI did not answer a SCPI query in time.")
            except OSError as e:
                raise ScpiError(f"Lost the SCPI connection to LibreVNA-GUI ({e}).") from e
            if not chunk:
                raise ScpiError("LibreVNA-GUI closed the SCPI connection.")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("ascii", errors="replace").strip()

    # ---- convenience -----------------------------------------------------
    def identify(self) -> dict:
        """*IDN? is "LibreVNA,LibreVNA-GUI,<serial or Not connected>,<GUI version>"."""
        raw = self.query("*IDN?")
        parts = [p.strip() for p in raw.split(",")]
        serial = parts[2] if len(parts) > 2 else ""
        return {
            "idn": raw,
            "gui_version": parts[3] if len(parts) > 3 else "",
            "serial": "" if serial.lower().startswith("not connected") else serial,
        }

    def read_sweep_settings(self) -> dict:
        """Current sweep settings. A value is None if LibreVNA-GUI did not report it."""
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
            except ValueError:
                out[k] = None
        return out

    def read_state(self) -> dict:
        """Calibration in use ("None" if none) and whether single-sweep mode is on."""
        out = {"calibration": None, "single_sweep": None}
        out["calibration"] = self.query(":VNA:CALibration:ACTIVE?")
        out["single_sweep"] = self.query(":VNA:ACQuisition:SINGLE?").upper() == "TRUE"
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
        # *ESR? bits: 0x20 command error, 0x10 execution error, 0x08 device error, 0x04 query error
        try:
            esr = int(self.query("*ESR?"))
        except ValueError:
            return
        if esr & 0x3C:
            raise ScpiError("LibreVNA-GUI rejected one of the settings (check the values are "
                            f"within the VNA's range). ESR={esr}")


# --------------------------------------------------------------------------
# Stream parsing
# --------------------------------------------------------------------------
class RecorderError(RuntimeError):
    """An expected reason for recording to stop; the message says what to do."""


class StreamFormatError(ValueError):
    """A VNA stream message that cannot be used (missing or invalid pointNum/frequency)."""


@dataclass
class StreamPoint:
    point_num: int
    x: float                  # frequency in Hz (or time in s for zero span)
    x_name: str               # "frequency" or "time"
    values: dict[str, complex]


def _num(v) -> float:
    """JSON number -> float. LibreVNA-GUI writes NaN as null; that becomes NaN again."""
    if v is None:
        return math.nan
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan


def parse_stream_object(obj) -> StreamPoint | None:
    """Turn one decoded JSON message into a StreamPoint.

    Returns None for messages that are not VNA points (e.g. a spectrum-analyzer stream).
    Raises StreamFormatError for a VNA point whose pointNum or frequency/time is unusable.
    Invalid S-parameter values are kept as NaN so the point is not lost.
    Accepts the nested "measurements" object LibreVNA-GUI sends, and flat
    "S21_real"/"S21_imag" keys at the top level.
    """
    if not isinstance(obj, dict) or "pointNum" not in obj:
        return None
    meas = obj.get("measurements")
    if not isinstance(meas, dict):
        meas = obj
    values: dict[str, complex] = {}
    for key in meas:
        if key.endswith("_real"):
            base = key[:-5]
            values[base] = complex(_num(meas[key]), _num(meas.get(base + "_imag")))
    if not values:
        return None
    if "frequency" in obj:
        x_name, x = "frequency", obj["frequency"]
    elif "time" in obj:
        x_name, x = "time", obj["time"]
    else:
        raise StreamFormatError("no frequency or time")
    try:
        pn = obj["pointNum"]
        if isinstance(pn, bool) or float(pn) != int(pn) or int(pn) < 0:
            raise ValueError
        pn = int(pn)
        x = float(x)
        if not math.isfinite(x):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise StreamFormatError(f"invalid pointNum or {x_name}") from None
    return StreamPoint(pn, x, x_name, values)


def _param_sort_key(name: str):
    # S11, S12, S21, S22 ... then anything else alphabetically
    return (0 if name.startswith("S") and name[1:].isdigit() else 1, name)


def to_db(z: complex) -> float:
    a = abs(z)
    if a > 0:
        return 20.0 * math.log10(a)
    return float("-inf") if a == 0 else math.nan


def to_deg(z: complex) -> float:
    return math.degrees(cmath.phase(z))


def probe_stream(host: str, port: int, seconds: float = 2.0) -> dict:
    """Listen on the stream for a few seconds and report what arrives.

    Raises OSError if the port cannot be opened.
    """
    out = {"bytes": 0, "lines": 0, "points": 0, "malformed": 0, "first_line": "",
           "params": set(), "max_point": None}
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
                    out["malformed"] += 1
                    continue
                if pt:
                    out["points"] += 1
                    out["params"].update(pt.values)
                    out["max_point"] = max(out["max_point"] or 0, pt.point_num)
    finally:
        sock.close()
    log.info("Stream probe %s:%s: %s", host, port,
             {k: (sorted(v) if isinstance(v, set) else v) for k, v in out.items()})
    return out


def describe_os_error(e: OSError, path: str = "") -> str:
    """Plain-language description of a file error, with what to do next."""
    where = f" ({path})" if path else ""
    if e.errno == errno.ENOSPC:
        return (f"The disk is full{where}. Recording stopped; every sweep up to the last "
                "completed one is saved. Free some space or choose another folder, then "
                "press Start to begin a new file.")
    if isinstance(e, PermissionError) or e.errno in (errno.EACCES, errno.EPERM):
        return (f"Windows refused to write the file{where}. It may be open in another "
                "program (close Excel), or the folder may be read-only. Completed sweeps "
                "already saved are kept.")
    if e.errno == errno.ENOENT:
        return f"The folder does not exist and could not be created{where}."
    return f"Could not write the file{where}: {e.strerror or e}."


def meta_path_for(csv_path: str) -> str:
    return os.path.splitext(csv_path)[0] + "_meta.json"


def unique_csv_path(path: str) -> str:
    """`path`, or `name (1).csv`, `name (2).csv`, ... if it or its meta file already exists."""
    base, ext = os.path.splitext(path)
    cand, n = path, 0
    while os.path.exists(cand) or os.path.exists(meta_path_for(cand)):
        n += 1
        cand = f"{base} ({n}){ext}"
    return cand


def _write_json_atomic(path: str, data: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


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
      ("file", str)     # actual CSV path, once it is created
      ("log", str)
      ("warning", str)
      ("status", str)
      ("sweep", dict)   # summary + data of a finished sweep (for plotting)
      ("event", dict)   # an event marker was written to the CSV
      ("done", dict)    # final summary
      ("error", str)
    """

    def __init__(self, cfg: RecorderConfig, events: queue.Queue | None = None):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.events = events or queue.Queue()
        self._stop_req = threading.Event()
        self._force_stop = threading.Event()
        self._ev_lock = threading.Lock()
        # state
        self.sweeps_written = 0
        self.points_written = 0
        self.partial_sweeps = 0
        self.points_seen = 0
        self.malformed = 0
        self.dropped = 0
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
        self._pending_events: list[dict] = []   # marked, not yet written to a row
        self.event_log: list[dict] = []          # every marker, for the meta file
        self._meta_dirty = False
        self._meta_path = ""
        self.error: str | None = None
        self.t0_perf = 0.0
        self.t0_wall = 0.0

    # ---- control from GUI thread -----------------------------------------
    def request_stop(self):
        """Graceful stop (finishes current sweep if configured)."""
        if self.cfg.finish_sweep_on_stop and not self._stop_req.is_set():
            self._stop_req.set()
            self._post("status", "Stopping after the current sweep completes...")
            log.info("Stop requested (finish current sweep)")
        else:
            self.force_stop()

    def force_stop(self):
        log.info("Stop now requested")
        self._stop_req.set()
        self._force_stop.set()

    def add_event(self, label: str) -> dict:
        """Mark an event now. It is written to the `event` column of the first point that
        arrives from this moment on, and listed in the meta file."""
        t = time.perf_counter()
        label = " ".join(str(label).split())  # one line, no tabs
        with self._ev_lock:
            n = len(self.event_log) + 1
            ev = {"n": n, "label": label or f"event {n}", "t_perf": t,
                  "timestamp": self._iso(t), "t_rel_s": round(t - self.t0_perf, 6),
                  "sweep": None, "point": None}
            self.event_log.append(ev)
            self._pending_events.append(ev)
            self._meta_dirty = True
        log.info("Event %d marked: %s", ev["n"], ev["label"])
        return ev

    def set_notes(self, notes: str):
        with self._ev_lock:
            self.cfg.metadata["notes"] = notes
            self._meta_dirty = True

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
                raise RecorderError(
                    f"Could not connect to LibreVNA-GUI's data stream on port "
                    f"{self.cfg.stream_port}. In LibreVNA-GUI open Window > Preferences > "
                    "Streaming Servers, tick Enabled for the VNA stream on this port, press OK, then "
                    f"close and reopen LibreVNA-GUI (the setting only takes effect after a "
                    f"restart). ({e})") from e
            sock.settimeout(0.1)
            self._open_csv()
            self._post("log", f"Connected to the data stream on port {self.cfg.stream_port}")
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
                                f"Connected to port {self.cfg.stream_port}, but LibreVNA-GUI is "
                                "not sending any data on it. Check that: (1) the VNA is sweeping "
                                "continuously (Single button not pressed) and the trace is updating; "
                                "(2) for the calibrated stream (19001) a calibration is loaded "
                                "and active - without one LibreVNA-GUI sends nothing on that "
                                "port; otherwise use the raw stream (19000).")
                            self._post("status", "No data on the stream - see the log")
                        else:
                            self._post("warning", "No data from LibreVNA-GUI for 5 s. Is the "
                                       "sweep still running?")
                            self._post("status", "No data for 5 s - is the sweep running?")
                        log.warning("No stream data for 5 s (bytes so far %d)", bytes_rx)
                        warned_idle = True
                    if self._stop_req.is_set() and idle > 3:
                        self._finalize_current(complete=False, reason="no data while stopping")
                        break
                    self._check_duration()
                    self._flush_meta_if_dirty()
                    continue
                t_arrival = time.perf_counter()
                if not chunk:
                    raise RecorderError(
                        "LibreVNA-GUI closed the data connection (was it closed or restarted?). "
                        "Recording stopped; all completed sweeps are saved. Start LibreVNA-GUI "
                        "again and press Start to record into a new file.")
                last_data = t_arrival
                bytes_rx += len(chunk)
                if warned_idle:
                    warned_idle = False
                    self._post("status", "Recording...")
                    log.info("Stream data resumed")
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    lines_rx += 1
                    if not first_line_logged:
                        first_line_logged = True
                        log.info("First stream message: %s", line[:300].decode("utf-8", "replace"))
                    try:
                        pt = parse_stream_object(json.loads(line))
                    except ValueError as e:  # includes JSON errors and StreamFormatError
                        self._on_malformed(line, e)
                        continue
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
                        f"Data is arriving on port {self.cfg.stream_port}, but it is not VNA "
                        "data (probably a spectrum-analyzer stream). Choose a VNA stream.")
                if (not self._rec_started and parsed_rx > 0 and not warned_unparsed
                        and time.perf_counter() - t_loop0 > 10):
                    warned_unparsed = True
                    self._post("error", f"Got {parsed_rx} points but never saw a new sweep "
                               "begin. Untick 'Start on a fresh sweep' and try again.")
                self._check_duration()
                self._flush_meta_if_dirty()
        except RecorderError as e:
            self.error = str(e)
            log.error("Recording stopped: %s", e)
            self._post("error", self.error)
        except OSError as e:
            self.error = describe_os_error(e, self.cfg.csv_path)
            log.exception("Recording stopped by a file error")
            self._post("error", self.error)
        except Exception as e:
            self.error = str(e)
            log.exception("Recording stopped")
            self._post("error", self.error)
        finally:
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
            self._close_csv()
            summary = {
                "sweeps": self.sweeps_written,
                "points": self.points_written,
                "partial_sweeps": self.partial_sweeps,
                "malformed": self.malformed,
                "dropped": self.dropped,
                "events": len(self.event_log),
                "csv_path": self.cfg.csv_path,
                "elapsed_s": time.perf_counter() - self.t0_perf,
                "error": self.error,
            }
            log.info("Recording finished: %s", summary)
            self._post("done", summary)

    def _on_malformed(self, line: bytes, e: Exception):
        self.malformed += 1
        text = line[:300].decode("utf-8", "replace")
        if self.malformed <= 10:
            log.warning("Skipped unusable stream message (%s): %s", e, text)
        if self.malformed == 1:
            self._post("warning", "LibreVNA-GUI sent a data point that could not be read "
                       f"({e}); it was skipped and its sweep will be marked incomplete. "
                       "Further cases are counted in the log file.")

    def _check_duration(self):
        if (self.cfg.max_duration_s > 0 and not self._stop_req.is_set()
                and time.perf_counter() - self.t0_perf >= self.cfg.max_duration_s):
            self._post("log", "Time limit reached")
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
                self._on_dropped_tail(pn)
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

    def _on_dropped_tail(self, pn: int):
        """A point arrived after its sweep was closed at the expected length: the sweep is
        longer than expected (settings changed). It cannot be written; count and report it."""
        self.dropped += 1
        if self.dropped == 1 or self.dropped % 1000 == 0:
            n_exp = self._expected or self._learned_points
            self._post("warning", f"Sweeps are now longer than {n_exp} points (were the sweep "
                       f"settings changed?). Points beyond {n_exp} are not recorded: "
                       f"{self.dropped} so far. Stop and start a new recording to record "
                       "the full sweep.")
            log.warning("Dropped point %d beyond expected length %s (total %d)", pn, n_exp,
                        self.dropped)

    def set_expected_points(self, n: int | None):
        """Use a new sweep length from the next sweep on (e.g. after a settings change)."""
        log.info("Expected points per sweep: %s -> %s", self._expected, n)
        self._expected = n
        self._learned_points = None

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
        events = self._write_sweep(sw, complete)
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
        for ev in events:
            self._post("event", dict(ev))
        log.debug("Sweep %d written: %d points, complete=%s", sw.index, n, complete)
        if not complete:
            self.partial_sweeps += 1
            self._post("log", f"Sweep {sw.index} saved as incomplete ({n} points; {reason})")
            log.info("Sweep %d incomplete: %d points (%s)", sw.index, n, reason)
        if self._stop_req.is_set():
            self._finished = True
        elif self.cfg.max_sweeps and self.sweeps_written >= self.cfg.max_sweeps:
            self._post("log", f"Sweep limit ({self.cfg.max_sweeps}) reached")
            self._finished = True

    # ---- CSV and meta file ---------------------------------------------------
    def _open_csv(self):
        d = os.path.dirname(os.path.abspath(self.cfg.csv_path))
        os.makedirs(d, exist_ok=True)
        path = unique_csv_path(self.cfg.csv_path)
        while True:
            try:
                self._csv_file = open(path, "x", newline="", encoding="utf-8")
                break
            except FileExistsError:  # created by someone else in the meantime
                path = unique_csv_path(path)
        if path != self.cfg.csv_path:
            log.info("%s already exists; writing %s instead", self.cfg.csv_path, path)
        self.cfg.csv_path = path
        self._meta_path = meta_path_for(path)
        log.info("Writing %s", path)
        self._post("file", path)
        self._write_meta()

    def _meta(self, final: bool = False) -> dict:
        meta = dict(self.cfg.metadata)
        meta.update({
            "recording_start": _dt.datetime.fromtimestamp(self.t0_wall).astimezone().isoformat(),
            "stream": f"{self.cfg.host}:{self.cfg.stream_port}",
            "csv_file": os.path.basename(self.cfg.csv_path),
            "options": {
                "start_on_fresh_sweep": self.cfg.wait_for_new_sweep,
                "stop_finishes_sweep": self.cfg.finish_sweep_on_stop,
                "max_sweeps": self.cfg.max_sweeps,
                "max_duration_s": self.cfg.max_duration_s,
                "expected_points": self.cfg.expected_points,
            },
            "units": {"frequency_Hz": "Hz", "time_s": "s", "t_rel_s": "s", "t_in_sweep_s": "s",
                      "<P>_re/<P>_im": "linear, dimensionless", "<P>_dB": "dB",
                      "<P>_deg": "degrees"},
            "columns": {
                "sweep": "sweep number (1-based)",
                "point": "point index within sweep (from LibreVNA pointNum)",
                "timestamp": "local wall-clock time the point arrived at this PC (ISO 8601, us)",
                "t_rel_s": "seconds since Start was pressed (monotonic clock)",
                "t_in_sweep_s": "seconds since the first point of this sweep",
                "frequency_Hz": "stimulus frequency (time_s in zero-span mode)",
                "<P>_re/<P>_im": "complex S-parameter, real/imag (nan if LibreVNA-GUI sent no value)",
                "<P>_dB/<P>_deg": "20log10|S| and phase in degrees",
                "complete": "1 if the sweep finished normally, 0 if cut short or points missing",
                "event": "event marker label on the first point after the marker was set, else empty",
            },
            "events": [{k: v for k, v in ev.items() if k != "t_perf"} for ev in self.event_log],
        })
        if final:
            meta.update({
                "recording_end": _dt.datetime.now().astimezone().isoformat(),
                "sweeps_written": self.sweeps_written,
                "points_written": self.points_written,
                "incomplete_sweeps": self.partial_sweeps,
                "skipped_messages": self.malformed,
                "points_not_recorded_sweep_too_long": self.dropped,
                "stopped_by_error": self.error,
            })
        return meta

    def _write_meta(self, final: bool = False):
        with self._ev_lock:
            self._meta_dirty = False
            meta = self._meta(final)
        _write_json_atomic(self._meta_path, meta)

    def _flush_meta_if_dirty(self):
        if self._meta_dirty and self._meta_path:
            self._write_meta()

    def _take_events(self, t: float) -> str:
        """Labels of all pending events marked at or before time t (removed from pending)."""
        with self._ev_lock:
            due = [ev for ev in self._pending_events if ev["t_perf"] <= t]
            if not due:
                return "", []
            self._pending_events = [ev for ev in self._pending_events if ev["t_perf"] > t]
            self._meta_dirty = True
        return "; ".join(ev["label"] for ev in due), due

    def _write_sweep(self, sw: _Sweep, complete: bool) -> list:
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
            header += ["complete", "event"]
            self._writer = csv.writer(self._csv_file)
            self._writer.writerow(header)
            self._post("log", "S-parameters in the stream: " + ", ".join(self._params))
            log.info("CSV header: %s", ",".join(header))
        complete = "1" if complete else "0"
        t_first = sw.rows[0][2]
        rows, written_events = [], []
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
            label, due = self._take_events(t)
            for ev in due:
                ev["sweep"], ev["point"] = sw.index, pn
            written_events += due
            row += [complete, label]
            rows.append(row)
        self._writer.writerows(rows)
        self._csv_file.flush()
        os.fsync(self._csv_file.fileno())
        self.sweeps_written += 1
        self.points_written += len(rows)
        return written_events

    def _close_csv(self):
        if self._csv_file:
            try:
                self._csv_file.close()
            except OSError as e:
                log.error("Closing CSV failed: %s", e)
            self._csv_file = None
        if self._meta_path:
            with self._ev_lock:
                for ev in self._pending_events:
                    log.warning("Event %d (%s) was marked after the last recorded point; it is "
                                "only in the meta file", ev["n"], ev["label"])
                self._pending_events.clear()
            try:
                self._write_meta(final=True)
            except OSError as e:
                log.error("Could not write the final meta file: %s", e)
                self._post("error", describe_os_error(e, self._meta_path))
