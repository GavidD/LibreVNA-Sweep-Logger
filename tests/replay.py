"""Deterministic stream used by the tests and by the golden-output check.

`reference_lines()` is a fixed sequence of LibreVNA-GUI stream messages in the
real format (see LibreVNA-GUI streamingserver.cpp). `ReplayServer` serves any
list of lines on a free local port, one connection, then closes.
"""
import json
import math
import socket
import threading
import time

N_POINTS = 21


def point(i, sweep, **override):
    f = 46e6 + 10e6 * i / (N_POINTS - 1)
    f0 = 50e6 + 0.1e6 * sweep
    h = 1 / complex(1, 2 * 150 * (f / f0 - 1))
    meas = {}
    for name, z in (("S11", 0.9 - 0.3 * h), ("S21", 0.02 * h * complex(math.cos(f / 3e7), -math.sin(f / 3e7))),
                    ("S22", 0.95 - 0.25 * h)):
        meas[name + "_real"] = z.real
        meas[name + "_imag"] = z.imag
    msg = {"pointNum": i, "frequency": f, "dBm": -10.0, "Z0": 50.0, "measurements": meas}
    msg.update(override)
    return json.dumps(msg)


def reference_lines():
    """Tail of a sweep (skipped by 'start on a fresh sweep'), then 3 full sweeps."""
    lines = [point(i, 0) for i in range(15, N_POINTS)]
    for s in (1, 2, 3):
        lines += [point(i, s) for i in range(N_POINTS)]
    return lines


class ReplayServer:
    def __init__(self, lines, delay=0.0005, hold_open=1.0):
        self.lines, self.delay, self.hold_open = lines, delay, hold_open
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        conn, _ = self.srv.accept()
        try:
            for ln in self.lines:
                conn.sendall(ln.encode() + b"\n")
                time.sleep(self.delay)
            time.sleep(self.hold_open)
        except OSError:
            pass
        finally:
            conn.close()
            self.srv.close()
