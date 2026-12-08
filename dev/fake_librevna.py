"""
fake_librevna.py - Stand-in for LibreVNA-GUI, for testing the logger without hardware.

Serves:
  * SCPI on 19542 (a handful of commands)
  * VNA streaming JSON on 19001, one line per point, with a resonance dip in S21
    that slowly drifts (so you can see sweeps changing over time).

Run:  python dev/fake_librevna.py [--points 201] [--point-ms 1] [--flat] [--no-cal]
"""

import argparse
import cmath
import json
import math
import random
import socket
import threading
import time

state = {"start": 46e6, "stop": 56e6, "points": 201, "ifbw": 1000.0, "lvl": -10.0, "avg": 1,
         "cal": "SOLT_12"}
clients: list[socket.socket] = []
lock = threading.Lock()


def scpi_handler(conn):
    buf = b""
    esr = 0
    with conn:
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                c = line.decode().strip()
                u = c.upper()
                reply = None
                if u == "*IDN?":
                    reply = "LibreVNA,LibreVNA-GUI,FAKE0001,1.6.5"
                elif u == ":VNA:CALIBRATION:ACTIVE?":
                    reply = state["cal"]
                elif u == ":VNA:ACQUISITION:SINGLE?":
                    reply = "FALSE"
                elif u in (":DEV:CONN?", ":DEVICE:CONNECT?"):
                    reply = "FAKE0001"
                elif u == "*ESR?":
                    reply, esr = str(esr), 0
                elif u.endswith("?"):
                    key = {":VNA:FREQUENCY:START?": "start", ":VNA:FREQUENCY:STOP?": "stop",
                           ":VNA:ACQUISITION:POINTS?": "points", ":VNA:ACQUISITION:IFBW?": "ifbw",
                           ":VNA:STIMULUS:LVL?": "lvl", ":VNA:ACQUISITION:AVG?": "avg"}.get(u)
                    reply = str(state[key]) if key else "ERROR"
                else:
                    parts = c.split()
                    if len(parts) == 2:
                        k = {":VNA:FREQUENCY:START": "start", ":VNA:FREQUENCY:STOP": "stop",
                             ":VNA:ACQUISITION:POINTS": "points", ":VNA:ACQUISITION:IFBW": "ifbw",
                             ":VNA:STIMULUS:LVL": "lvl", ":VNA:ACQUISITION:AVG": "avg"}.get(parts[0].upper())
                        if k:
                            state[k] = int(parts[1]) if k in ("points", "avg") else float(parts[1])
                if reply is not None:
                    conn.sendall(reply.encode() + b"\n")


def serve(port, handler=None):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen()
    while True:
        conn, _ = srv.accept()
        if handler:
            threading.Thread(target=handler, args=(conn,), daemon=True).start()
        else:
            with lock:
                clients.append(conn)


def streamer(point_s, flat):
    t0 = time.time()
    while True:
        n = state["points"]
        f0 = 50e6 + 0.5e6 * math.sin((time.time() - t0) / 20)
        for i in range(n):
            f = state["start"] + (state["stop"] - state["start"]) * i / max(n - 1, 1)
            q = 200
            s21 = 1 / (1 + 2j * q * (f - f0) / f0) * 0.8 + (random.gauss(0, 0.002) + 1j * random.gauss(0, 0.002))
            s21 = 0.95 - s21 * 0.9
            s11 = 0.3 * cmath.exp(-1j * f / 2e8)
            meas = {"S11_real": s11.real, "S11_imag": s11.imag,
                    "S21_real": s21.real, "S21_imag": s21.imag}
            obj = {"pointNum": i, "frequency": f, "dBm": state["lvl"], "Z0": 50.0}
            if flat:
                obj.update(meas)
            else:
                obj["measurements"] = meas
            msg = (json.dumps(obj) + "\n").encode()
            with lock:
                for c in clients[:]:
                    try:
                        c.sendall(msg)
                    except OSError:
                        clients.remove(c)
            time.sleep(point_s)
        time.sleep(0.02)  # retrace


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scpi-port", type=int, default=19542)
    ap.add_argument("--stream-port", type=int, default=19001)
    ap.add_argument("--points", type=int, default=201)
    ap.add_argument("--point-ms", type=float, default=1.0)
    ap.add_argument("--flat", action="store_true", help="flat JSON instead of nested 'measurements'")
    ap.add_argument("--no-cal", action="store_true", help="report no active calibration")
    a = ap.parse_args()
    state["points"] = a.points
    if a.no_cal:
        state["cal"] = "None"
    threading.Thread(target=serve, args=(a.scpi_port, scpi_handler), daemon=True).start()
    threading.Thread(target=serve, args=(a.stream_port,), daemon=True).start()
    print(f"Fake LibreVNA: SCPI :{a.scpi_port}, stream :{a.stream_port}. Ctrl+C to quit.")
    streamer(a.point_ms / 1000, a.flat)
