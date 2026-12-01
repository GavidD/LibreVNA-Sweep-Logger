"""
LibreVNA Sweep Logger - GUI

Records every sweep streamed by LibreVNA-GUI to CSV, with a per-point arrival
timestamp, and shows the live trace plus a resonance tracker.

Requires LibreVNA-GUI to be running and connected to the VNA, with the
"VNA calibrated data" streaming server enabled (Preferences > Streaming Servers).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import queue
import sys
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from vna_core import (DEFAULT_SCPI_PORT, DEFAULT_STREAM_PORT, RecorderConfig,
                      ScpiClient, ScpiError, SweepRecorder, probe_stream, to_db, to_deg)

APP_NAME = "LibreVNA Sweep Logger"
APP_VERSION = "1.0"
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".librevna_sweep_logger.json")

C = dict(
    bg="#111418", panel="#1a1e25", panel2="#222833", border="#2b3240",
    fg="#e7eaf0", muted="#8a93a5", accent="#4c9dff", accent_dim="#2f5f9a",
    green="#2fbf71", green_dim="#1f7a4a", red="#e5484d", red_dim="#8e2c2f",
    amber="#f5a524", grid="#262c38", axis="#4a5265",
)
FONT = ("Segoe UI", 10)
FONT_SMALL = ("Segoe UI", 9)
FONT_BOLD = ("Segoe UI Semibold", 10)
FONT_TITLE = ("Segoe UI Semibold", 11)
FONT_BIG = ("Segoe UI Semibold", 18)
MONO = ("Consolas", 9)

STREAM_CHOICES = {
    "19001 - VNA calibrated": 19001,
    "19000 - VNA raw (uncalibrated)": 19000,
    "19002 - VNA de-embedded": 19002,
}
PLOT_MODES = ["Magnitude (dB)", "Phase (deg)", "Real", "Imag"]


# ---------------------------------------------------------------------------
# Small plotting widget (pure tkinter, no matplotlib needed)
# ---------------------------------------------------------------------------
def nice_ticks(lo: float, hi: float, n: int = 6):
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return []
    if hi - lo <= 0:
        lo, hi = lo - 1, hi + 1
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if (hi - lo) / step <= n:
            break
    t = math.ceil(lo / step) * step
    out = []
    while t <= hi + step * 1e-9:
        out.append(round(t, 12))
        t += step
    return out


def fmt_tick(v: float) -> str:
    if v == 0:
        return "0"
    a = abs(v)
    if a >= 1e4 or a < 1e-3:
        return f"{v:.3g}"
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return s


class Plot(tk.Canvas):
    def __init__(self, master, title="", xlabel="", ylabel="", **kw):
        super().__init__(master, bg=C["panel"], highlightthickness=0, **kw)
        self.title, self.xlabel, self.ylabel = title, xlabel, ylabel
        self.series = []        # (xs, ys, color, width)
        self.marker = None      # (x, y, text)
        self.placeholder = "Waiting for data..."
        self.bind("<Configure>", lambda e: self.redraw())

    def set_data(self, series, xlabel=None, ylabel=None, title=None, marker=None):
        self.series = series
        self.marker = marker
        if xlabel is not None:
            self.xlabel = xlabel
        if ylabel is not None:
            self.ylabel = ylabel
        if title is not None:
            self.title = title
        self.redraw()

    def redraw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 50 or h < 50:
            return
        L, R, T, B = 64, 16, 30, 40
        self.create_text(12, 14, text=self.title, anchor="w", fill=C["fg"], font=FONT_BOLD)
        pts = [(x, y) for xs, ys, *_ in self.series for x, y in zip(xs, ys)
               if x is not None and y is not None and math.isfinite(x) and math.isfinite(y)]
        if not pts:
            self.create_text(w / 2, h / 2, text=self.placeholder, fill=C["muted"], font=FONT)
            return
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        if x1 == x0:
            x0, x1 = x0 - 0.5, x1 + 0.5
        pad = (y1 - y0) * 0.08 or 0.5
        y0, y1 = y0 - pad, y1 + pad
        pw, ph = w - L - R, h - T - B

        def X(v):
            return L + (v - x0) / (x1 - x0) * pw

        def Y(v):
            return T + (1 - (v - y0) / (y1 - y0)) * ph

        for t in nice_ticks(x0, x1, max(2, pw // 90)):
            if x0 <= t <= x1:
                self.create_line(X(t), T, X(t), T + ph, fill=C["grid"])
                self.create_text(X(t), T + ph + 6, text=fmt_tick(t), anchor="n",
                                 fill=C["muted"], font=FONT_SMALL)
        for t in nice_ticks(y0, y1, max(2, ph // 45)):
            if y0 <= t <= y1:
                self.create_line(L, Y(t), L + pw, Y(t), fill=C["grid"])
                self.create_text(L - 6, Y(t), text=fmt_tick(t), anchor="e",
                                 fill=C["muted"], font=FONT_SMALL)
        self.create_rectangle(L, T, L + pw, T + ph, outline=C["axis"])
        self.create_text(L + pw / 2, h - 6, text=self.xlabel, anchor="s",
                         fill=C["muted"], font=FONT_SMALL)
        self.create_text(L + 4, T - 4, text=self.ylabel, anchor="sw",
                         fill=C["muted"], font=FONT_SMALL)

        for xs, ys, color, width in self.series:
            coords, segs = [], []
            for x, y in zip(xs, ys):
                if x is None or y is None or not (math.isfinite(x) and math.isfinite(y)):
                    if len(coords) >= 4:
                        segs.append(coords)
                    coords = []
                    continue
                coords += [X(x), Y(y)]
            if len(coords) >= 4:
                segs.append(coords)
            elif len(coords) == 2:
                cx, cy = coords
                self.create_oval(cx - 2, cy - 2, cx + 2, cy + 2, fill=color, outline="")
            for s in segs:
                self.create_line(*s, fill=color, width=width)
        if self.marker:
            mx, my, txt = self.marker
            if math.isfinite(mx) and math.isfinite(my):
                self.create_oval(X(mx) - 4, Y(my) - 4, X(mx) + 4, Y(my) + 4,
                                 outline=C["amber"], width=2)
                self.create_text(L + pw - 6, T + 8, text=txt, anchor="ne",
                                 fill=C["amber"], font=FONT_SMALL)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("1280x820")
        root.minsize(1050, 680)
        root.configure(bg=C["bg"])
        self._set_icon()

        self.events: queue.Queue = queue.Queue()
        self.recorder: SweepRecorder | None = None
        self.scpi: ScpiClient | None = None
        self.rec_start_wall = None
        self.stop_pressed = False

        self.history = []        # last few sweeps for overlay: (x, data)
        self.tracker = []        # (elapsed_s, {param: (f_min, f_max)})
        self.params: list[str] = []
        self.last_sweep_info = None
        self.points_total = 0
        self.sweeps_total = 0

        self._init_vars()
        self._style()
        self._build()
        self._load_config()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(50, self._poll)
        root.after(250, self._tick)

    # ---- setup ------------------------------------------------------------
    def _set_icon(self):
        try:
            base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
            ico = os.path.join(base, "icon.ico")
            if os.path.exists(ico):
                self.root.iconbitmap(ico)
        except Exception:
            pass

    def _init_vars(self):
        V = tk.StringVar
        self.v_host = V(value="localhost")
        self.v_scpi_port = V(value=str(DEFAULT_SCPI_PORT))
        self.v_stream = V(value=next(iter(STREAM_CHOICES)))
        self.v_start = V(value="1000")
        self.v_stop = V(value="3000")
        self.v_points = V(value="501")
        self.v_ifbw = V(value="1000")
        self.v_power = V(value="-10")
        self.v_folder = V(value=os.path.join(os.path.expanduser("~"), "Documents", "LibreVNA_logs"))
        self.v_prefix = V(value="sweeps")
        self.v_notes = V(value="")
        self.v_wait = tk.BooleanVar(value=True)
        self.v_finish = tk.BooleanVar(value=True)
        self.v_dbphase = tk.BooleanVar(value=True)
        self.v_max_sweeps = V(value="0")
        self.v_max_min = V(value="0")
        self.v_param = V(value="")
        self.v_mode = V(value=PLOT_MODES[0])
        self.v_track = V(value="Minimum (dip)")
        self.v_overlay = tk.BooleanVar(value=True)
        self.v_status = V(value="Idle")
        self.v_conn = V(value="SCPI: not connected")

    def _style(self):
        s = ttk.Style(self.root)
        s.theme_use("clam")
        s.configure(".", background=C["bg"], foreground=C["fg"], font=FONT,
                    fieldbackground=C["panel2"], bordercolor=C["border"],
                    lightcolor=C["border"], darkcolor=C["border"], troughcolor=C["panel2"])
        s.configure("Card.TFrame", background=C["panel"])
        s.configure("TFrame", background=C["bg"])
        s.configure("Card.TLabel", background=C["panel"], foreground=C["fg"])
        s.configure("Muted.TLabel", background=C["panel"], foreground=C["muted"], font=FONT_SMALL)
        s.configure("Title.TLabel", background=C["panel"], foreground=C["fg"], font=FONT_TITLE)
        s.configure("Status.TLabel", background=C["panel2"], foreground=C["muted"], font=FONT_SMALL,
                    padding=(10, 4))
        s.configure("TEntry", fieldbackground=C["panel2"], foreground=C["fg"],
                    insertcolor=C["fg"], padding=4)
        s.map("TEntry", fieldbackground=[("disabled", C["panel"])],
              foreground=[("disabled", C["muted"])])
        s.configure("TCombobox", fieldbackground=C["panel2"], foreground=C["fg"],
                    background=C["panel2"], arrowcolor=C["fg"], padding=3)
        s.map("TCombobox", fieldbackground=[("readonly", C["panel2"])],
              foreground=[("readonly", C["fg"])], selectbackground=[("readonly", C["panel2"])],
              selectforeground=[("readonly", C["fg"])])
        self.root.option_add("*TCombobox*Listbox.background", C["panel2"])
        self.root.option_add("*TCombobox*Listbox.foreground", C["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", C["accent_dim"])
        s.configure("TCheckbutton", background=C["panel"], foreground=C["fg"])
        s.map("TCheckbutton", background=[("active", C["panel"])],
              indicatorcolor=[("selected", C["accent"]), ("!selected", C["panel2"])])
        s.configure("TButton", background=C["panel2"], foreground=C["fg"], padding=(10, 5),
                    borderwidth=0)
        s.map("TButton", background=[("active", C["border"]), ("disabled", C["panel"])],
              foreground=[("disabled", C["muted"])])
        for name, col, dim in (("Start", C["green"], C["green_dim"]),
                               ("Stop", C["red"], C["red_dim"])):
            s.configure(f"{name}.TButton", background=col, foreground="#ffffff",
                        font=("Segoe UI Semibold", 12), padding=(10, 10))
            s.map(f"{name}.TButton", background=[("active", dim), ("disabled", C["panel2"])],
                  foreground=[("disabled", C["muted"])])

    def _card(self, parent, title):
        f = ttk.Frame(parent, style="Card.TFrame", padding=(14, 10, 14, 12))
        f.pack(fill="x", pady=(0, 10))
        ttk.Label(f, text=title, style="Title.TLabel").grid(row=0, column=0, columnspan=4,
                                                            sticky="w", pady=(0, 6))
        f.columnconfigure(1, weight=1)
        return f

    def _row(self, card, r, label, widget, unit=None):
        ttk.Label(card, text=label, style="Card.TLabel").grid(row=r, column=0, sticky="w",
                                                              padx=(0, 8), pady=3)
        widget.grid(row=r, column=1, sticky="ew", pady=3)
        if unit:
            ttk.Label(card, text=unit, style="Muted.TLabel").grid(row=r, column=2, sticky="w",
                                                                  padx=(6, 0))

    def _build(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        left = ttk.Frame(outer, width=350)
        left.pack(side="left", fill="y", padx=(0, 12))
        left.pack_propagate(False)
        right = ttk.Frame(outer)
        right.pack(side="left", fill="both", expand=True)

        # --- connection
        c = self._card(left, "Connection")
        self._row(c, 1, "Host", ttk.Entry(c, textvariable=self.v_host))
        self._row(c, 2, "SCPI port", ttk.Entry(c, textvariable=self.v_scpi_port, width=8))
        self._row(c, 3, "Stream", ttk.Combobox(c, textvariable=self.v_stream, state="readonly",
                                               values=list(STREAM_CHOICES)))
        bf = ttk.Frame(c, style="Card.TFrame")
        bf.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        ttk.Button(bf, text="Connect / Test", command=self.on_connect).pack(side="left")
        ttk.Label(bf, textvariable=self.v_conn, style="Muted.TLabel").pack(side="left", padx=8)

        # --- sweep settings
        c = self._card(left, "Sweep settings (optional)")
        self.sweep_entries = []
        for r, (lbl, var, unit) in enumerate((("Start", self.v_start, "MHz"),
                                              ("Stop", self.v_stop, "MHz"),
                                              ("Points", self.v_points, ""),
                                              ("IF bandwidth", self.v_ifbw, "Hz"),
                                              ("Power", self.v_power, "dBm")), start=1):
            e = ttk.Entry(c, textvariable=var, width=10)
            self.sweep_entries.append(e)
            self._row(c, r, lbl, e, unit)
        bf = ttk.Frame(c, style="Card.TFrame")
        bf.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.btn_read = ttk.Button(bf, text="Read from VNA", command=self.on_read_settings)
        self.btn_read.pack(side="left")
        self.btn_apply = ttk.Button(bf, text="Apply to VNA", command=self.on_apply_settings)
        self.btn_apply.pack(side="left", padx=6)

        # --- recording
        c = self._card(left, "Recording")
        ff = ttk.Frame(c, style="Card.TFrame")
        ttk.Entry(ff, textvariable=self.v_folder).pack(side="left", fill="x", expand=True)
        ttk.Button(ff, text="...", width=3, command=self.on_browse).pack(side="left", padx=(4, 0))
        self._row(c, 1, "Folder", ff)
        self._row(c, 2, "File prefix", ttk.Entry(c, textvariable=self.v_prefix))
        self._row(c, 3, "Notes", ttk.Entry(c, textvariable=self.v_notes))
        self._row(c, 4, "Max sweeps", ttk.Entry(c, textvariable=self.v_max_sweeps, width=8),
                  "0 = no limit")
        self._row(c, 5, "Max time", ttk.Entry(c, textvariable=self.v_max_min, width=8),
                  "min, 0 = none")
        ttk.Checkbutton(c, text="Start on a fresh sweep (skip partial)",
                        variable=self.v_wait).grid(row=6, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Checkbutton(c, text="Stop finishes the current sweep",
                        variable=self.v_finish).grid(row=7, column=0, columnspan=3, sticky="w", pady=2)
        ttk.Checkbutton(c, text="Also write dB / phase columns",
                        variable=self.v_dbphase).grid(row=8, column=0, columnspan=3, sticky="w", pady=2)

        bf = ttk.Frame(left)
        bf.pack(fill="x", pady=(2, 0))
        self.btn_start = ttk.Button(bf, text="▶  START", style="Start.TButton",
                                    command=self.on_start)
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 5))
        self.btn_stop = ttk.Button(bf, text="■  STOP", style="Stop.TButton",
                                   command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", fill="x", expand=True, padx=(5, 0))
        self.btn_open = ttk.Button(left, text="Open output folder", command=self.on_open_folder)
        self.btn_open.pack(fill="x", pady=(8, 0))

        # --- stats tiles
        tiles = ttk.Frame(right)
        tiles.pack(fill="x", pady=(0, 10))
        self.tile_vars = {}
        for i, (key, label) in enumerate((("state", "STATE"), ("sweeps", "SWEEPS"),
                                          ("points", "POINTS"), ("elapsed", "ELAPSED"),
                                          ("sweep_time", "LAST SWEEP"))):
            f = tk.Frame(tiles, bg=C["panel"], padx=14, pady=8)
            f.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            tiles.columnconfigure(i, weight=1)
            tk.Label(f, text=label, bg=C["panel"], fg=C["muted"], font=FONT_SMALL).pack(anchor="w")
            v = tk.StringVar(value="-")
            lab = tk.Label(f, textvariable=v, bg=C["panel"], fg=C["fg"], font=FONT_BIG)
            lab.pack(anchor="w")
            self.tile_vars[key] = (v, lab)
        self._set_state("IDLE", C["muted"])

        # --- plot controls
        pc = tk.Frame(right, bg=C["panel"], padx=10, pady=6)
        pc.pack(fill="x")
        tk.Label(pc, text="Trace", bg=C["panel"], fg=C["muted"], font=FONT_SMALL).pack(side="left")
        self.cb_param = ttk.Combobox(pc, textvariable=self.v_param, state="readonly", width=8)
        self.cb_param.pack(side="left", padx=(6, 14))
        tk.Label(pc, text="Show", bg=C["panel"], fg=C["muted"], font=FONT_SMALL).pack(side="left")
        ttk.Combobox(pc, textvariable=self.v_mode, state="readonly", width=15,
                     values=PLOT_MODES).pack(side="left", padx=(6, 14))
        tk.Label(pc, text="Track", bg=C["panel"], fg=C["muted"], font=FONT_SMALL).pack(side="left")
        ttk.Combobox(pc, textvariable=self.v_track, state="readonly", width=14,
                     values=["Minimum (dip)", "Maximum (peak)"]).pack(side="left", padx=(6, 14))
        ttk.Checkbutton(pc, text="Overlay previous sweeps", variable=self.v_overlay
                        ).pack(side="left")
        for v in (self.v_param, self.v_mode, self.v_track, self.v_overlay):
            v.trace_add("write", lambda *a: self._redraw_plots())

        # --- plots
        self.plot = Plot(right, title="Latest sweep", xlabel="Frequency", height=330)
        self.plot.pack(fill="both", expand=True, pady=(2, 10))
        self.track_plot = Plot(right, title="Resonance tracker",
                               xlabel="Elapsed time (s)", ylabel="Frequency of minimum",
                               height=170)
        self.track_plot.pack(fill="x", pady=(0, 10))

        # --- log
        lf = tk.Frame(right, bg=C["panel"])
        lf.pack(fill="x")
        self.log_text = tk.Text(lf, height=6, bg=C["panel"], fg=C["muted"], font=MONO,
                                relief="flat", padx=10, pady=6, wrap="word",
                                insertbackground=C["fg"], highlightthickness=0)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(lf, command=self.log_text.yview)
        sb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=sb.set, state="disabled")
        self.log_text.tag_configure("err", foreground=C["red"])
        self.log_text.tag_configure("ok", foreground=C["green"])

        ttk.Label(self.root, textvariable=self.v_status, style="Status.TLabel",
                  anchor="w").pack(fill="x", side="bottom")

    # ---- helpers ------------------------------------------------------------
    def log(self, msg, tag=None):
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {msg}\n", tag)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_state(self, text, color):
        v, lab = self.tile_vars["state"]
        v.set(text)
        lab.configure(fg=color)

    def _stream_port(self) -> int:
        return STREAM_CHOICES.get(self.v_stream.get(), DEFAULT_STREAM_PORT)

    def _ensure_scpi(self, quiet=False) -> bool:
        if self.scpi and self.scpi.connected:
            return True
        try:
            self.scpi = ScpiClient(self.v_host.get().strip(), int(self.v_scpi_port.get()))
            self.scpi.connect()
            idn = self.scpi.identify()
            dev = self.scpi.device()
            self.v_conn.set(f"SCPI: {dev}")
            if not quiet:
                self.log(f"SCPI connected: {idn} | device: {dev}", "ok")
            if dev.strip().lower().startswith("not connected"):
                self.log("LibreVNA-GUI is running but no VNA is connected to it.", "err")
            return True
        except (ScpiError, ValueError, OSError) as e:
            self.scpi = None
            self.v_conn.set("SCPI: not connected")
            if not quiet:
                self.log(str(e), "err")
            return False

    # ---- actions ------------------------------------------------------------
    def on_connect(self):
        if self.scpi:
            self.scpi.close()
            self.scpi = None
        ok = self._ensure_scpi()
        port = self._stream_port()
        self.v_status.set(f"Listening to stream port {port} for 2 s...")
        self.root.update_idletasks()
        try:
            r = probe_stream(self.v_host.get().strip(), port, 2.0)
            if r["points"]:
                self.log(f"Stream OK on port {port}: {r['points']} points in 2 s, "
                         f"parameters {', '.join(sorted(r['params']))}, "
                         f"highest pointNum {r['max_point']}", "ok")
            elif r["bytes"] == 0:
                self.log(f"Stream port {port} is open but NOTHING arrived in 2 s. Make sure the "
                         "VNA is sweeping continuously in VNA mode, and that the stream enabled "
                         "on this port is a VNA stream (try 19000 raw).", "err")
                ok = False
            else:
                self.log(f"Stream port {port} sends data, but not VNA points. First message: "
                         f"{r['first_line']}", "err")
                ok = False
        except OSError as e:
            self.log(f"Streaming server NOT reachable on port {self._stream_port()} ({e}). "
                     "Enable it in LibreVNA-GUI: Preferences > Streaming Servers.", "err")
            ok = False
        self.v_status.set("Ready" if ok else "Check connection - see log")

    def on_read_settings(self):
        if not self._ensure_scpi():
            return
        st = self.scpi.read_sweep_settings()
        if st.get("start_hz") is not None:
            self.v_start.set(f"{st['start_hz'] / 1e6:g}")
        if st.get("stop_hz") is not None:
            self.v_stop.set(f"{st['stop_hz'] / 1e6:g}")
        if st.get("points") is not None:
            self.v_points.set(str(int(st["points"])))
        if st.get("ifbw_hz") is not None:
            self.v_ifbw.set(f"{st['ifbw_hz']:g}")
        if st.get("power_dbm") is not None:
            self.v_power.set(f"{st['power_dbm']:g}")
        self.log("Read sweep settings from VNA: " +
                 ", ".join(f"{k}={v:g}" for k, v in st.items() if v is not None))

    def on_apply_settings(self):
        try:
            start = float(self.v_start.get()) * 1e6
            stop = float(self.v_stop.get()) * 1e6
            pts = int(self.v_points.get())
            ifbw = float(self.v_ifbw.get())
            pwr = float(self.v_power.get())
        except ValueError:
            messagebox.showerror(APP_NAME, "Sweep settings must be numbers.")
            return
        if stop <= start or pts < 2:
            messagebox.showerror(APP_NAME, "Stop must be above Start and Points >= 2.")
            return
        if not self._ensure_scpi():
            return
        try:
            self.scpi.apply_sweep_settings(start, stop, pts, ifbw, pwr)
            self.log(f"Applied: {start/1e6:g}-{stop/1e6:g} MHz, {pts} pts, IFBW {ifbw:g} Hz, "
                     f"{pwr:g} dBm", "ok")
        except (ScpiError, OSError) as e:
            self.log(f"Apply failed: {e}", "err")

    def on_browse(self):
        d = filedialog.askdirectory(initialdir=self.v_folder.get() or os.path.expanduser("~"))
        if d:
            self.v_folder.set(d)

    def on_open_folder(self):
        d = self.v_folder.get()
        if os.path.isdir(d):
            if sys.platform.startswith("win"):
                os.startfile(d)  # noqa
            else:
                import subprocess
                subprocess.Popen(["xdg-open" if sys.platform.startswith("linux") else "open", d])

    def on_start(self):
        if self.recorder and self.recorder.is_alive():
            return
        try:
            max_sweeps = int(self.v_max_sweeps.get() or 0)
            max_s = float(self.v_max_min.get() or 0) * 60
        except ValueError:
            messagebox.showerror(APP_NAME, "Max sweeps / max time must be numbers.")
            return
        folder = self.v_folder.get().strip()
        prefix = "".join(ch for ch in (self.v_prefix.get().strip() or "sweeps")
                         if ch not in '\\/:*?"<>|')
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(folder, f"{prefix}_{stamp}.csv")

        expected = None
        meta = {"app": f"{APP_NAME} {APP_VERSION}", "notes": self.v_notes.get()}
        if self._ensure_scpi(quiet=True):
            st = self.scpi.read_sweep_settings()
            meta["vna_settings"] = st
            if st.get("points"):
                expected = int(st["points"])
            try:
                meta["vna_device"] = self.scpi.device()
            except ScpiError:
                pass
        else:
            self.log("SCPI not available - sweep length will be learned from the data.")

        cfg = RecorderConfig(
            host=self.v_host.get().strip(), stream_port=self._stream_port(), csv_path=path,
            wait_for_new_sweep=self.v_wait.get(), finish_sweep_on_stop=self.v_finish.get(),
            max_sweeps=max_sweeps, max_duration_s=max_s, expected_points=expected,
            write_db_phase=self.v_dbphase.get(), metadata=meta)

        # reset display
        self.history.clear()
        self.tracker.clear()
        self.points_total = self.sweeps_total = 0
        self.last_sweep_info = None
        for k in ("sweeps", "points"):
            self.tile_vars[k][0].set("0")
        self.tile_vars["elapsed"][0].set("0:00")
        self.tile_vars["sweep_time"][0].set("-")
        self.plot.placeholder = "Waiting for the first complete sweep..."
        self._redraw_plots()

        self.recorder = SweepRecorder(cfg, self.events)
        self.rec_start_wall = time.time()
        self.stop_pressed = False
        self.recorder.start()
        self._save_config()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal", text="■  STOP")
        for e in self.sweep_entries:
            e.configure(state="disabled")
        self.btn_apply.configure(state="disabled")
        self._set_state("ARMED", C["amber"])
        self.log(f"Recording to {path}")

    def on_stop(self):
        if not self.recorder:
            return
        if not self.stop_pressed and self.v_finish.get():
            self.stop_pressed = True
            self.recorder.request_stop()
            self.btn_stop.configure(text="■  STOP NOW")
            self._set_state("STOPPING", C["amber"])
        else:
            self.recorder.force_stop()

    def _recording_finished(self, summary):
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled", text="■  STOP")
        for e in self.sweep_entries:
            e.configure(state="normal")
        self.btn_apply.configure(state="normal")
        self._set_state("IDLE", C["muted"])
        self.log(f"Saved {summary['sweeps']} sweeps / {summary['points']} points to "
                 f"{summary['csv_path']}", "ok")
        self.v_status.set(f"Last file: {summary['csv_path']}")
        self.rec_start_wall = None

    # ---- event loop -----------------------------------------------------------
    def _poll(self):
        redraw = False
        try:
            while True:
                kind, p = self.events.get_nowait()
                if kind == "log":
                    self.log(p)
                elif kind == "status":
                    self.v_status.set(p)
                    if p.startswith("Recording"):
                        self._set_state("RECORDING", C["green"])
                elif kind == "error":
                    self.log(p, "err")
                    self.v_status.set("Error - see log")
                elif kind == "sweep":
                    self._on_sweep(p)
                    redraw = True
                elif kind == "done":
                    self._recording_finished(p)
        except queue.Empty:
            pass
        if redraw:
            self._redraw_plots()
        self.root.after(50, self._poll)

    def _tick(self):
        if self.rec_start_wall is not None:
            s = int(time.time() - self.rec_start_wall)
            h, rem = divmod(s, 3600)
            m, sec = divmod(rem, 60)
            self.tile_vars["elapsed"][0].set(f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}")
        self.root.after(250, self._tick)

    def _on_sweep(self, p):
        self.sweeps_total = p["index"]
        self.points_total = p["total_points"]
        self.tile_vars["sweeps"][0].set(str(self.sweeps_total))
        self.tile_vars["points"][0].set(f"{self.points_total:,}")
        self.tile_vars["sweep_time"][0].set(f"{p['duration_s']:.2f} s")
        self.last_sweep_info = p
        if p["data"] and set(p["data"]) != set(self.params):
            self.params = list(p["data"])
            self.cb_param.configure(values=self.params)
            if self.v_param.get() not in self.params:
                self.v_param.set("S21" if "S21" in self.params else self.params[0])
        self.history.append((p["x"], p["data"], p["complete"]))
        del self.history[:-6]
        if p["complete"]:
            ext = {}
            for name, vals in p["data"].items():
                mags = [abs(z) if z is not None else None for z in vals]
                good = [(m, x) for m, x in zip(mags, p["x"]) if m is not None]
                if good:
                    ext[name] = (min(good)[1], max(good)[1])
            self.tracker.append((p["elapsed_s"], ext))
        self.v_status.set(f"Sweep {p['index']} saved ({p['points']} points, started "
                          f"{p['start_iso'][11:23]})")

    def _yvals(self, vals):
        mode = self.v_mode.get()
        out = []
        for z in vals:
            if z is None:
                out.append(None)
            elif mode.startswith("Mag"):
                out.append(to_db(z))
            elif mode.startswith("Phase"):
                out.append(to_deg(z))
            elif mode == "Real":
                out.append(z.real)
            else:
                out.append(z.imag)
        return out

    def _redraw_plots(self):
        param = self.v_param.get()
        if not self.history or param not in self.history[-1][1]:
            self.plot.set_data([])
            self.track_plot.set_data([])
            return
        x_last = self.history[-1][0]
        xmax = max(abs(v) for v in x_last) if x_last else 1
        x_name = (self.last_sweep_info or {}).get("x_name", "frequency")
        if x_name == "time":
            scale, xl = 1.0, "Time (s)"
        elif xmax >= 1e9:
            scale, xl = 1e-9, "Frequency (GHz)"
        elif xmax >= 1e6:
            scale, xl = 1e-6, "Frequency (MHz)"
        else:
            scale, xl = 1e-3, "Frequency (kHz)"
        series = []
        hist = self.history if self.v_overlay.get() else self.history[-1:]
        n = len(hist)
        for i, (xs, data, _c) in enumerate(hist):
            if param not in data:
                continue
            latest = i == n - 1
            color = C["accent"] if latest else _blend(C["accent"], C["panel"], 0.8 - 0.5 * i / max(n - 1, 1))
            series.append(([x * scale for x in xs], self._yvals(data[param]), color,
                           2 if latest else 1))
        # marker at tracked extremum of latest sweep
        marker = None
        xs, data, _ = self.history[-1]
        mags = [(abs(z), j) for j, z in enumerate(data[param]) if z is not None]
        if mags:
            pick_min = self.v_track.get().startswith("Min")
            _, j = min(mags) if pick_min else max(mags)
            yv = self._yvals([data[param][j]])[0]
            if yv is not None:
                marker = (xs[j] * scale, yv,
                          f"{'min' if pick_min else 'max'} |{param}| @ {xs[j] * scale:.6g} "
                          f"{xl.split('(')[-1].rstrip(')')}")
        self.plot.set_data(series, xlabel=xl, ylabel=f"{param}  {self.v_mode.get()}",
                           title=f"Latest sweep (#{self.sweeps_total})", marker=marker)

        idx = 0 if self.v_track.get().startswith("Min") else 1
        tx = [t for t, ext in self.tracker if param in ext]
        ty = [ext[param][idx] * scale for t, ext in self.tracker if param in ext]
        unit = xl.split("(")[-1].rstrip(")")
        self.track_plot.set_data(
            [(tx, ty, C["amber"], 2)],
            ylabel=f"{'Min' if idx == 0 else 'Max'} |{param}| frequency ({unit})",
            title="Resonance tracker (per complete sweep)")

    # ---- config ------------------------------------------------------------
    _SAVE = ("v_host", "v_scpi_port", "v_stream", "v_start", "v_stop", "v_points", "v_ifbw",
             "v_power", "v_folder", "v_prefix", "v_wait", "v_finish", "v_dbphase",
             "v_max_sweeps", "v_max_min", "v_mode", "v_track")

    def _save_config(self):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump({k: getattr(self, k).get() for k in self._SAVE}, f, indent=1)
        except OSError:
            pass

    def _load_config(self):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                d = json.load(f)
            for k, v in d.items():
                if k in self._SAVE:
                    getattr(self, k).set(v)
        except (OSError, ValueError, tk.TclError):
            pass

    def on_close(self):
        if self.recorder and self.recorder.is_alive():
            if not messagebox.askyesno(APP_NAME, "Recording is in progress. Stop and quit?\n"
                                                 "(Completed sweeps are already saved.)"):
                return
            self.recorder.force_stop()
            self.recorder.join(3)
        self._save_config()
        if self.scpi:
            self.scpi.close()
        self.root.destroy()


def _blend(c1, c2, t):
    """Mix colour c1 toward c2 by fraction t (0 = c1, 1 = c2)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def main():
    if sys.platform.startswith("win"):
        try:  # crisp text on high-DPI displays
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
