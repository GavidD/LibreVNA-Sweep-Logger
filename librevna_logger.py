"""
LibreVNA Sweep Logger - GUI.

Records every sweep streamed by LibreVNA-GUI to CSV with a per-point arrival timestamp,
shows the latest sweep and a resonance tracker, and lets you mark events during a run.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import logging.handlers
import math
import os
import platform
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

from vna_core import (DEFAULT_SCPI_PORT, RecorderConfig, ScpiClient, ScpiError, SweepRecorder,
                      probe_stream, to_db, to_deg)

APP_NAME = "LibreVNA Sweep Logger"
APP_VERSION = "1.1.0"
SUPPORTED_GUI = "LibreVNA-GUI 1.6"

log = logging.getLogger("librevna_logger")

STREAM_CHOICES = {
    "19001 - calibrated": 19001,
    "19000 - raw (uncalibrated)": 19000,
    "19002 - de-embedded": 19002,
}
PLOT_MODES = ["Magnitude (dB)", "Phase (deg)", "Real", "Imaginary"]
TRACK_MODES = ["Minimum", "Maximum"]
SCPI_POLL_MS = 3000


# ---------------------------------------------------------------------------
# Files: settings and log
# ---------------------------------------------------------------------------
def app_data_dir() -> str:
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, APP_NAME)
    return os.path.join(os.path.expanduser("~"), ".config", "librevna-sweep-logger")


CONFIG_PATH = os.path.join(app_data_dir(), "settings.json")
OLD_CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".librevna_sweep_logger.json")
LOG_DIR = os.path.join(app_data_dir(), "logs")
LOG_PATH = os.path.join(LOG_DIR, "librevna_sweep_logger.log")


def setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=5,
                                             encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(threadName)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(h)
    root.setLevel(logging.INFO)
    log.info("=" * 70)
    log.info("%s %s starting", APP_NAME, APP_VERSION)
    log.info("Python %s, Tk %s, %s, frozen=%s", platform.python_version(), tk.TkVersion,
             platform.platform(), getattr(sys, "frozen", False))
    log.info("Settings: %s", CONFIG_PATH)


# ---------------------------------------------------------------------------
# Theme: follow the Windows light/dark setting
# ---------------------------------------------------------------------------
LIGHT = dict(bg="#f3f3f3", panel="#ffffff", field="#ffffff", fg="#1b1b1b", muted="#5f6368",
             border="#c8c8c8", grid="#e6e6e6", axis="#8a8a8a", trace="#1565c0",
             track="#c75000", event="#7b1fa2", good="#1e7d32", bad="#c62828", warn="#a15c00",
             select="#cce4f7")
DARK = dict(bg="#202020", panel="#2b2b2b", field="#323232", fg="#e8e8e8", muted="#a0a0a0",
            border="#454545", grid="#3a3a3a", axis="#7a7a7a", trace="#64a8ff",
            track="#ffab40", event="#ce93d8", good="#66bb6a", bad="#ef5350", warn="#ffb74d",
            select="#264f78")


def windows_uses_dark_mode() -> bool:
    if not sys.platform.startswith("win"):
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def set_dark_title_bar(root: tk.Tk):
    """Ask Windows 10 (1809+) / 11 for a dark title bar."""
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        on = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE, and its pre-20H1 value
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), 4) == 0:
                return
    except (AttributeError, OSError) as e:
        log.info("Dark title bar not available: %s", e)


# ---------------------------------------------------------------------------
# Plot widget (tkinter canvas, no matplotlib)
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
    if abs(v) >= 1e4 or abs(v) < 1e-3:
        return f"{v:.3g}"
    return f"{v:.4f}".rstrip("0").rstrip(".")


class Plot(tk.Canvas):
    def __init__(self, master, pal, fonts, scale, title="", xlabel="", ylabel="", **kw):
        super().__init__(master, bg=pal["panel"], highlightthickness=1,
                         highlightbackground=pal["border"], **kw)
        self.pal, self.fonts, self.s = pal, fonts, scale
        self.title, self.xlabel, self.ylabel = title, xlabel, ylabel
        self.series = []        # (xs, ys, color, width)
        self.marker = None      # (x, y, text)
        self.vlines = []        # (x, label)
        self.placeholder = "No data yet"
        self.bind("<Configure>", lambda e: self.redraw())

    def set_data(self, series, xlabel=None, ylabel=None, title=None, marker=None, vlines=()):
        self.series, self.marker, self.vlines = series, marker, list(vlines)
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
        if w < 80 or h < 60:
            return
        s, pal, f = self.s, self.pal, self.fonts
        L, R, T, B = 70 * s, 14 * s, 26 * s, 38 * s
        self.create_text(8 * s, 13 * s, text=self.title, anchor="w", fill=pal["fg"], font=f["bold"])
        pts = [(x, y) for xs, ys, *_ in self.series for x, y in zip(xs, ys)
               if x is not None and y is not None and math.isfinite(x) and math.isfinite(y)]
        if not pts:
            self.create_text(w / 2, h / 2, text=self.placeholder, fill=pal["muted"], font=f["normal"])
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

        for t in nice_ticks(x0, x1, max(2, int(pw // (90 * s)))):
            if x0 <= t <= x1:
                self.create_line(X(t), T, X(t), T + ph, fill=pal["grid"])
                self.create_text(X(t), T + ph + 4 * s, text=fmt_tick(t), anchor="n",
                                 fill=pal["muted"], font=f["small"])
        for t in nice_ticks(y0, y1, max(2, int(ph // (40 * s)))):
            if y0 <= t <= y1:
                self.create_line(L, Y(t), L + pw, Y(t), fill=pal["grid"])
                self.create_text(L - 5 * s, Y(t), text=fmt_tick(t), anchor="e",
                                 fill=pal["muted"], font=f["small"])
        self.create_rectangle(L, T, L + pw, T + ph, outline=pal["axis"])
        self.create_text(L + pw / 2, h - 4 * s, text=self.xlabel, anchor="s",
                         fill=pal["muted"], font=f["small"])
        self.create_text(12 * s, T + ph / 2, text=self.ylabel, angle=90, anchor="center",
                         fill=pal["muted"], font=f["small"])

        for vx, label in self.vlines:
            if x0 <= vx <= x1:
                self.create_line(X(vx), T, X(vx), T + ph, fill=pal["event"], dash=(4, 3))
                self.create_text(X(vx) + 3 * s, T + 3 * s, text=label, anchor="nw",
                                 fill=pal["event"], font=f["small"])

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
            for seg in segs:
                self.create_line(*seg, fill=color, width=width)
        if self.marker:
            mx, my, txt = self.marker
            if math.isfinite(mx) and math.isfinite(my):
                r = 4 * s
                self.create_oval(X(mx) - r, Y(my) - r, X(mx) + r, Y(my) + r,
                                 outline=pal["track"], width=2)
                self.create_text(L + pw, 13 * s, text=txt, anchor="e",
                                 fill=pal["track"], font=f["small"])


# ---------------------------------------------------------------------------
# Scrollable frame for the left column
# ---------------------------------------------------------------------------
class ScrollFrame(ttk.Frame):
    def __init__(self, master, bg, **kw):
        super().__init__(master, **kw)
        self.canvas = tk.Canvas(self, highlightthickness=0, bg=bg)
        self.sb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self._win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.sb.grid(row=0, column=1, sticky="ns")
        self.sb.grid_remove()
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.inner.bind("<Configure>", self._update)
        self.canvas.bind("<Configure>", self._update)
        self.bind_all("<MouseWheel>", self._wheel, add="+")

    def _update(self, _e=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self.canvas.itemconfigure(self._win, width=self.canvas.winfo_width())
        need = self.inner.winfo_reqheight() > self.canvas.winfo_height()
        if need and not self.sb.winfo_manager():
            self.sb.grid()
        elif not need and self.sb.winfo_manager():
            self.sb.grid_remove()
            self.canvas.yview_moveto(0)

    def _wheel(self, e):
        if self.sb.winfo_manager() and str(e.widget).startswith(str(self)):
            self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(f"{APP_NAME} {APP_VERSION}")
        self.dark = windows_uses_dark_mode()
        self.pal = DARK if self.dark else LIGHT
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(int(1280 * self.scale), sw - 40)}x{min(int(800 * self.scale), sh - 80)}")
        root.minsize(int(900 * self.scale), int(560 * self.scale))
        self._set_icon()

        self.events: queue.Queue = queue.Queue()
        self.jobs: queue.Queue = queue.Queue()
        self.job_busy = False
        threading.Thread(target=self._worker, name="scpi-worker", daemon=True).start()

        self.recorder: SweepRecorder | None = None
        self.scpi: ScpiClient | None = None
        self.scpi_info: dict = {}
        self.vna_state: dict = {}
        self.state_supported = True
        self.vna_settings: dict = {}     # last values read from the VNA
        self.rec_settings: dict = {}     # values when recording started (change detection)
        self.stream_ok: bool | None = None
        self.mode = "idle"               # idle | starting | recording | stopping
        self.rec_start_wall = None
        self.csv_path = ""
        self.loading_fields = False
        self.fields_dirty = False

        self.history = []        # last few sweeps for overlay: (x, data, complete)
        self.tracker = []        # (elapsed_s, {param: (x_at_min, x_at_max)})
        self.event_marks = []    # (elapsed_s, label) for the tracker plot
        self.params: list[str] = []
        self.last_sweep_info = None

        self._init_vars()
        self._style()
        self._build()
        self._load_config()
        self._set_state("Idle", "muted")
        self._update_controls()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.report_callback_exception = self._on_tk_error
        if self.dark:
            set_dark_title_bar(root)
        root.after(50, self._poll)
        root.after(250, self._tick)
        root.after(300, self._scpi_poll)

    # ---- setup ------------------------------------------------------------
    def _set_icon(self):
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        ico = os.path.join(base, "icon.ico")
        if sys.platform.startswith("win") and os.path.exists(ico):
            self.root.iconbitmap(ico)

    def _init_vars(self):
        V = tk.StringVar
        self.v_host = V(value="localhost")
        self.v_scpi_port = V(value=str(DEFAULT_SCPI_PORT))
        self.v_stream = V(value=next(iter(STREAM_CHOICES)))
        self.sweep_vars = {k: V(value="") for k in ("start", "stop", "points", "ifbw", "power", "avg")}
        self.v_folder = V(value=os.path.join(os.path.expanduser("~"), "Documents", "LibreVNA_logs"))
        self.v_prefix = V(value="sweeps")
        self.v_notes = V(value="")
        self.v_wait = tk.BooleanVar(value=True)
        self.v_finish = tk.BooleanVar(value=True)
        self.v_dbphase = tk.BooleanVar(value=True)
        self.v_max_sweeps = V(value="0")
        self.v_max_min = V(value="0")
        self.v_event = V(value="")
        self.v_param = V(value="")
        self.v_mode = V(value=PLOT_MODES[0])
        self.v_track = V(value=TRACK_MODES[0])
        self.v_overlay = tk.BooleanVar(value=True)
        self.v_status = V(value="Ready")
        self.v_file = V(value="No file yet")
        self.v_next = V(value="")
        self.v_gui = V(value="Looking for LibreVNA-GUI...")
        self.v_vna = V(value="-")
        self.v_cal = V(value="-")
        self.v_streamst = V(value="Not tested")
        self.v_sweepnote = V(value="Not read yet")

    def _style(self):
        pal = self.pal
        base = tkfont.nametofont("TkDefaultFont")
        size = base.actual("size")
        fam = base.actual("family")
        self.fonts = {
            "normal": base,
            "small": tkfont.Font(family=fam, size=max(size - 1, 7)),
            "bold": tkfont.Font(family=fam, size=size, weight="bold"),
            "value": tkfont.Font(family=fam, size=size + 5, weight="bold"),
            "mono": tkfont.nametofont("TkFixedFont"),
        }
        s = ttk.Style(self.root)
        native_light = sys.platform.startswith("win") and not self.dark
        if native_light and "vista" in s.theme_names():
            s.theme_use("vista")
        else:
            s.theme_use("clam")
            s.configure(".", background=pal["bg"], foreground=pal["fg"],
                        fieldbackground=pal["field"], bordercolor=pal["border"],
                        lightcolor=pal["border"], darkcolor=pal["border"],
                        troughcolor=pal["bg"], selectbackground=pal["select"],
                        selectforeground=pal["fg"], insertcolor=pal["fg"])
            s.map(".", foreground=[("disabled", pal["muted"])],
                  fieldbackground=[("disabled", pal["bg"])])
            s.configure("TButton", background=pal["field"], padding=(8, 3))
            s.map("TButton", background=[("active", pal["select"]), ("disabled", pal["bg"])])
            s.map("TCombobox", fieldbackground=[("readonly", pal["field"])],
                  foreground=[("readonly", pal["fg"])],
                  selectbackground=[("readonly", pal["field"])],
                  selectforeground=[("readonly", pal["fg"])])
            s.map("TCheckbutton", background=[("active", pal["bg"])],
                  indicatorcolor=[("selected", pal["trace"]), ("!selected", pal["field"])])
            s.configure("Treeview", background=pal["field"], fieldbackground=pal["field"])
            s.configure("Treeview.Heading", background=pal["bg"])
            self.root.option_add("*TCombobox*Listbox.background", pal["field"])
            self.root.option_add("*TCombobox*Listbox.foreground", pal["fg"])
            self.root.option_add("*TCombobox*Listbox.selectBackground", pal["select"])
            self.root.option_add("*TCombobox*Listbox.selectForeground", pal["fg"])
        self.root.configure(bg=pal["bg"])
        s.configure("Section.TLabelframe.Label", font=self.fonts["bold"])
        for name, col in (("Good", "good"), ("Bad", "bad"), ("Warn", "warn"), ("Muted", "muted")):
            s.configure(f"{name}.TLabel", foreground=pal[col])
        s.configure("Value.TLabel", font=self.fonts["value"])
        s.configure("Caption.TLabel", foreground=pal["muted"], font=self.fonts["small"])
        s.configure("Big.TButton", font=self.fonts["bold"], padding=(10, 6))

    def _section(self, parent, title):
        f = ttk.Labelframe(parent, text=title, style="Section.TLabelframe", padding=(10, 6, 10, 8))
        f.pack(fill="x", pady=(0, 8), padx=(0, 4))
        f.columnconfigure(1, weight=1)
        return f

    def _row(self, sec, r, label, widget, unit=None):
        ttk.Label(sec, text=label).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=2)
        widget.grid(row=r, column=1, sticky="ew", pady=2)
        if unit:
            ttk.Label(sec, text=unit).grid(row=r, column=2, sticky="w", padx=(6, 0))

    def _build(self):
        pal = self.pal
        status = ttk.Frame(self.root, padding=(8, 3))
        status.pack(side="bottom", fill="x")
        ttk.Separator(self.root).pack(side="bottom", fill="x")
        ttk.Label(status, textvariable=self.v_status).pack(side="left")
        ttk.Button(status, text="Log file", command=self.on_open_log).pack(side="right")
        self.btn_open = ttk.Button(status, text="Show file", command=self.on_open_folder)
        self.btn_open.pack(side="right", padx=(0, 6))
        ttk.Label(status, textvariable=self.v_file, style="Muted.TLabel").pack(side="right", padx=8)

        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill="both", expand=True)
        left_col = ttk.Frame(outer, width=int(350 * self.scale))
        left_col.pack(side="left", fill="y")
        left_col.pack_propagate(False)
        record_box = ttk.Frame(left_col)
        record_box.pack(side="bottom", fill="x")
        left_box = ScrollFrame(left_col, bg=pal["bg"])
        left_box.pack(side="top", fill="both", expand=True)
        left = left_box.inner
        right = ttk.Frame(outer)
        right.pack(side="left", fill="both", expand=True, padx=(8, 0))

        # 1. Connection
        c = self._section(left, "1. Connection")
        self.e_host = ttk.Entry(c, textvariable=self.v_host, width=16)
        self._row(c, 0, "Host", self.e_host)
        self.cb_stream = ttk.Combobox(c, textvariable=self.v_stream, state="readonly",
                                      values=list(STREAM_CHOICES), width=22)
        self._row(c, 1, "Data stream", self.cb_stream)
        self.lbl_gui = ttk.Label(c, textvariable=self.v_gui, wraplength=int(210 * self.scale))
        self._row(c, 2, "LibreVNA-GUI", self.lbl_gui)
        self.lbl_vna = ttk.Label(c, textvariable=self.v_vna, wraplength=int(210 * self.scale))
        self._row(c, 3, "VNA", self.lbl_vna)
        self.lbl_cal = ttk.Label(c, textvariable=self.v_cal, wraplength=int(210 * self.scale))
        self._row(c, 4, "Calibration", self.lbl_cal)
        self.lbl_stream = ttk.Label(c, textvariable=self.v_streamst, wraplength=int(210 * self.scale))
        self._row(c, 5, "Stream", self.lbl_stream)
        self.btn_test = ttk.Button(c, text="Test connection", command=self.on_test)
        self.btn_test.grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # 2. Sweep
        c = self._section(left, "2. Sweep (from the VNA)")
        self.sweep_entries = []
        for r, (key, lbl, unit) in enumerate((("start", "Start", "MHz"), ("stop", "Stop", "MHz"),
                                               ("points", "Points", ""), ("ifbw", "IF bandwidth", "Hz"),
                                               ("power", "Power", "dBm"), ("avg", "Averaging", "sweeps"))):
            e = ttk.Entry(c, textvariable=self.sweep_vars[key], width=12)
            self.sweep_entries.append(e)
            self._row(c, r, lbl, e, unit)
            self.sweep_vars[key].trace_add("write", self._on_field_edit)
        ttk.Label(c, textvariable=self.v_sweepnote, style="Caption.TLabel",
                  wraplength=int(280 * self.scale)).grid(row=6, column=0, columnspan=3, sticky="w",
                                                         pady=(4, 0))
        bf = ttk.Frame(c)
        bf.grid(row=7, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.btn_apply = ttk.Button(bf, text="Apply to VNA", command=self.on_apply_settings)
        self.btn_apply.pack(side="left")
        self.btn_reload = ttk.Button(bf, text="Discard changes", command=self.on_reload)
        self.btn_reload.pack(side="left", padx=6)

        # 3. Output
        c = self._section(left, "3. Output")
        ff = ttk.Frame(c)
        self.e_folder = ttk.Entry(ff, textvariable=self.v_folder, width=14)
        self.e_folder.pack(side="left", fill="x", expand=True)
        self.btn_browse = ttk.Button(ff, text="Browse...", command=self.on_browse)
        self.btn_browse.pack(side="left", padx=(4, 0))
        self._row(c, 0, "Folder", ff)
        self.e_prefix = ttk.Entry(c, textvariable=self.v_prefix)
        self._row(c, 1, "File name", self.e_prefix)
        ttk.Label(c, textvariable=self.v_next, style="Caption.TLabel").grid(
            row=2, column=1, columnspan=2, sticky="w")
        self._row(c, 3, "Notes", ttk.Entry(c, textvariable=self.v_notes))
        self.e_max_sweeps = ttk.Entry(c, textvariable=self.v_max_sweeps, width=8)
        self._row(c, 4, "Stop after", self.e_max_sweeps, "sweeps (0 = no limit)")
        self.e_max_min = ttk.Entry(c, textvariable=self.v_max_min, width=8)
        self._row(c, 5, "Stop after", self.e_max_min, "minutes (0 = no limit)")
        self.chk = []
        for r, (txt, var) in enumerate((("Start on a fresh sweep (skip the partial one)", self.v_wait),
                                        ("Stop finishes the current sweep", self.v_finish),
                                        ("Write dB and phase columns", self.v_dbphase)), start=6):
            cb = ttk.Checkbutton(c, text=txt, variable=var)
            cb.grid(row=r, column=0, columnspan=3, sticky="w", pady=1)
            self.chk.append(cb)
        for v in (self.v_prefix, self.v_folder):
            v.trace_add("write", lambda *a: self._update_next_name())
        self.v_notes.trace_add("write", self._on_notes_edit)

        # 4. Record (always visible)
        c = self._section(record_box, "4. Record")
        c.pack_configure(pady=(4, 0))
        bf = ttk.Frame(c)
        bf.grid(row=0, column=0, columnspan=3, sticky="ew")
        bf.columnconfigure((0, 1), weight=1, uniform="b")
        self.btn_start = ttk.Button(bf, text="Start recording", style="Big.TButton",
                                    command=self.on_start)
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.btn_stop = ttk.Button(bf, text="Stop", style="Big.TButton", command=self.on_stop)
        self.btn_stop.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        ttk.Label(c, text="Event marker (label is optional)").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(10, 2))
        ef = ttk.Frame(c)
        ef.grid(row=2, column=0, columnspan=3, sticky="ew")
        self.e_event = ttk.Entry(ef, textvariable=self.v_event)
        self.e_event.pack(side="left", fill="x", expand=True)
        self.e_event.bind("<Return>", lambda e: self.on_mark_event())
        self.btn_mark = ttk.Button(ef, text="Mark event", command=self.on_mark_event)
        self.btn_mark.pack(side="left", padx=(4, 0))
        self.ev_tree = ttk.Treeview(c, columns=("time", "label"), show="headings", height=3)
        self.ev_tree.heading("time", text="Time")
        self.ev_tree.heading("label", text="Event")
        self.ev_tree.column("time", width=int(70 * self.scale), stretch=False)
        self.ev_tree.column("label", width=int(180 * self.scale))
        self.ev_tree.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(6, 0))

        # readouts
        tiles = ttk.Frame(right)
        tiles.pack(fill="x", pady=(0, 6))
        self.tile_vars = {}
        for i, (key, label) in enumerate((("state", "State"), ("sweeps", "Sweeps"),
                                          ("points", "Points"), ("elapsed", "Elapsed"),
                                          ("sweep_time", "Sweep time"), ("latest", "Latest"))):
            f = ttk.Frame(tiles, padding=(10, 2))
            f.grid(row=0, column=i, sticky="w")
            tiles.columnconfigure(i, weight=1 if key != "latest" else 3)
            ttk.Label(f, text=label, style="Caption.TLabel").pack(anchor="w")
            v = tk.StringVar(value="-")
            lab = ttk.Label(f, textvariable=v, style="Value.TLabel")
            lab.pack(anchor="w")
            self.tile_vars[key] = (v, lab)

        # plot controls
        pc = ttk.Frame(right)
        pc.pack(fill="x", pady=(0, 4))
        ttk.Label(pc, text="Trace").pack(side="left")
        self.cb_param = ttk.Combobox(pc, textvariable=self.v_param, state="readonly", width=6)
        self.cb_param.pack(side="left", padx=(4, 12))
        ttk.Label(pc, text="Show").pack(side="left")
        ttk.Combobox(pc, textvariable=self.v_mode, state="readonly", width=15,
                     values=PLOT_MODES).pack(side="left", padx=(4, 12))
        ttk.Label(pc, text="Track").pack(side="left")
        ttk.Combobox(pc, textvariable=self.v_track, state="readonly", width=9,
                     values=TRACK_MODES).pack(side="left", padx=(4, 12))
        ttk.Checkbutton(pc, text="Show previous sweeps", variable=self.v_overlay).pack(side="left")
        for v in (self.v_param, self.v_mode, self.v_track, self.v_overlay):
            v.trace_add("write", lambda *a: self._redraw_plots())

        pw = ttk.Panedwindow(right, orient="vertical")
        pw.pack(fill="both", expand=True)
        self.plot = Plot(pw, pal, self.fonts, self.scale, title="Latest sweep", xlabel="Frequency",
                         height=int(300 * self.scale))
        self.track_plot = Plot(pw, pal, self.fonts, self.scale, title="Resonance tracker",
                               xlabel="Time since start (s)", height=int(160 * self.scale))
        lf = ttk.Frame(pw)
        self.log_text = tk.Text(lf, height=5, bg=pal["panel"], fg=pal["fg"], font=self.fonts["mono"],
                                relief="flat", padx=8, pady=4, wrap="word", highlightthickness=1,
                                highlightbackground=pal["border"], insertbackground=pal["fg"])
        self.log_text.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(lf, command=self.log_text.yview)
        sb.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=sb.set, state="disabled")
        self.log_text.tag_configure("err", foreground=pal["bad"])
        self.log_text.tag_configure("warn", foreground=pal["warn"])
        self.log_text.tag_configure("ok", foreground=pal["good"])
        pw.add(self.plot, weight=3)
        pw.add(self.track_plot, weight=2)
        pw.add(lf, weight=1)

    # ---- helpers ------------------------------------------------------------
    def msg(self, text, tag=None):
        """Show a message in the window and write it to the log file."""
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {text}\n", tag)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        level = {"err": logging.ERROR, "warn": logging.WARNING}.get(tag, logging.INFO)
        log.log(level, "UI: %s", text)

    def _set_state(self, text, color):
        v, lab = self.tile_vars["state"]
        v.set(text)
        lab.configure(foreground=self.pal[color])

    def _stream_port(self) -> int:
        return STREAM_CHOICES.get(self.v_stream.get(), 19001)

    def _update_next_name(self):
        prefix = self._clean_prefix()
        self.v_next.set(f"{prefix}_YYYYMMDD_HHMMSS.csv")

    def _clean_prefix(self):
        return "".join(ch for ch in (self.v_prefix.get().strip() or "sweeps")
                       if ch not in '\\/:*?"<>|')

    def _update_controls(self):
        idle = self.mode == "idle"
        rec = self.mode in ("recording", "stopping")
        conn = bool(self.scpi and self.scpi.connected)

        def en(w, on):
            w.state(["!disabled"] if on else ["disabled"])

        for w in (self.e_host, self.btn_test, self.e_folder, self.btn_browse, self.e_prefix,
                  self.e_max_sweeps, self.e_max_min, *self.chk):
            en(w, idle)
        en(self.cb_stream, idle)
        if idle:
            self.cb_stream.state(["readonly"])
        for e in self.sweep_entries:
            en(e, idle and conn)
        en(self.btn_apply, idle and conn and self.fields_dirty and not self.job_busy)
        en(self.btn_reload, idle and conn and self.fields_dirty)
        en(self.btn_start, idle)
        en(self.btn_stop, rec)
        en(self.btn_mark, rec)
        en(self.e_event, rec)
        en(self.btn_open, bool(self.csv_path) or os.path.isdir(self.v_folder.get()))

    # ---- background SCPI worker --------------------------------------------
    def _worker(self):
        while True:
            fn, done = self.jobs.get()
            try:
                res, err = fn(), None
            except Exception as e:  # handed to the GUI thread, which reports it
                res, err = None, e
                if not isinstance(e, (ScpiError, OSError)):
                    log.exception("Background task failed")
            self.events.put(("job", (done, res, err)))

    def _run_bg(self, fn, done):
        self.job_busy = True
        self.jobs.put((fn, done))

    def _scpi_connect_and_read(self, host, port):
        """Runs in the worker. Connects if needed and reads everything shown in sections 1-2."""
        if not (self.scpi and self.scpi.connected and self.scpi.host == host):
            if self.scpi:
                self.scpi.close()
            self.scpi = ScpiClient(host, port)
            self.scpi.connect()
            self.scpi_info = self.scpi.identify()
            log.info("LibreVNA-GUI: %s", self.scpi_info["idn"])
        else:
            self.scpi_info = self.scpi.identify()
        out = {"info": dict(self.scpi_info), "settings": self.scpi.read_sweep_settings()}
        if self.state_supported:
            try:
                out["state"] = self.scpi.read_state()
            except ScpiError:
                log.warning("This LibreVNA-GUI does not answer calibration/single-sweep queries")
                self.state_supported = False
                out["state"] = {}
                self.scpi.connect()
        return out

    def _scpi_poll(self):
        """Keep sections 1-2 in step with LibreVNA-GUI, and watch for setting changes while recording."""
        if not self.job_busy and self.mode in ("idle", "recording", "stopping"):
            try:
                host, port = self.v_host.get().strip(), int(self.v_scpi_port.get())
            except ValueError:
                host, port = self.v_host.get().strip(), DEFAULT_SCPI_PORT
            self._run_bg(lambda: self._scpi_connect_and_read(host, port), self._on_scpi_read)
        self.root.after(SCPI_POLL_MS, self._scpi_poll)

    def _on_scpi_read(self, res, err):
        was_connected = bool(self.scpi_info) and self.v_gui.get().startswith("Connected")
        if err:
            if self.scpi:
                self.scpi.close()
            self.v_gui.set("Not found. Start LibreVNA-GUI (Preferences > SCPI Server: "
                           f"Enable server, port {self.v_scpi_port.get()}).")
            self.lbl_gui.configure(style="Bad.TLabel")
            self.v_vna.set("-")
            self.v_cal.set("-")
            self.lbl_vna.configure(style="TLabel")
            self.lbl_cal.configure(style="TLabel")
            if was_connected:
                self.msg(f"Lost contact with LibreVNA-GUI: {err}", "warn")
            self._update_controls()
            return
        info, st, state = res["info"], res["settings"], res.get("state", {})
        ver = info.get("gui_version") or "?"
        self.v_gui.set(f"Connected (version {ver})")
        self.lbl_gui.configure(style="Good.TLabel")
        if not was_connected:
            self.msg(f"Connected to LibreVNA-GUI {ver}", "ok")
            if ver != "?" and not ver.startswith("1.6"):
                self.msg(f"This logger was checked against {SUPPORTED_GUI}.x; you have {ver}. "
                         "If recording misbehaves, check the log file.", "warn")
        if info.get("serial"):
            self.v_vna.set(f"Connected, serial {info['serial']}")
            self.lbl_vna.configure(style="Good.TLabel")
        else:
            self.v_vna.set("Not connected. In LibreVNA-GUI use Device > Connect to.")
            self.lbl_vna.configure(style="Bad.TLabel")
        cal = state.get("calibration")
        if cal is None:
            self.v_cal.set("Unknown")
            self.lbl_cal.configure(style="TLabel")
        elif cal.lower() == "none":
            self.v_cal.set("None loaded")
            self.lbl_cal.configure(style="Warn.TLabel" if self._stream_port() != 19001 else "Bad.TLabel")
        else:
            self.v_cal.set(cal)
            self.lbl_cal.configure(style="Good.TLabel")
        self.vna_state = state
        self._show_vna_settings(st)
        if self.mode in ("recording", "stopping"):
            self._check_settings_change(st)
        self._update_controls()

    def _show_vna_settings(self, st):
        self.vna_settings = st
        if self.fields_dirty or self.mode != "idle":
            return
        fmt = {
            "start": lambda v: f"{v / 1e6:.6f}".rstrip("0").rstrip("."),
            "stop": lambda v: f"{v / 1e6:.6f}".rstrip("0").rstrip("."),
            "points": lambda v: str(int(v)),
            "ifbw": lambda v: f"{v:g}",
            "power": lambda v: f"{v:g}",
            "avg": lambda v: str(int(v)),
        }
        keys = {"start": "start_hz", "stop": "stop_hz", "points": "points", "ifbw": "ifbw_hz",
                "power": "power_dbm", "avg": "averages"}
        self.loading_fields = True
        for k, sk in keys.items():
            v = st.get(sk)
            self.sweep_vars[k].set(fmt[k](v) if v is not None else "")
        self.loading_fields = False
        note = f"Read from the VNA at {dt.datetime.now():%H:%M:%S}."
        if (st.get("averages") or 1) > 1:
            note += (f" Averaging is {int(st['averages'])}: each recorded sweep is the running "
                     f"average of the last {int(st['averages'])} sweeps.")
        if self.vna_state.get("single_sweep"):
            note += (" LibreVNA-GUI is in Single sweep mode; release the Single button to "
                     "record continuously.")
        self.v_sweepnote.set(note)

    def _check_settings_change(self, st):
        keys = ("start_hz", "stop_hz", "points", "ifbw_hz", "power_dbm", "averages")
        if not self.rec_settings or all(st.get(k) is None for k in keys):
            return
        changed = [k for k in keys if st.get(k) != self.rec_settings.get(k)]
        if not changed or not self.recorder:
            return
        desc = self._describe_settings(st)
        self.recorder.add_event(f"settings changed: {desc}")
        if "points" in changed and st.get("points"):
            self.recorder.set_expected_points(int(st["points"]))
        self.msg(f"Sweep settings changed during recording ({desc}). An event was added to "
                 "the file. Sweeps after this point may have a different length or range.", "warn")
        self.rec_settings = dict(st)

    @staticmethod
    def _describe_settings(st):
        def g(k, scale=1.0, f="{:g}"):
            v = st.get(k)
            return "?" if v is None else f.format(v * scale)
        return (f"{g('start_hz', 1e-6)}-{g('stop_hz', 1e-6)} MHz, {g('points', f='{:.0f}')} pts, "
                f"IFBW {g('ifbw_hz')} Hz, {g('power_dbm')} dBm, avg {g('averages', f='{:.0f}')}")

    def _on_field_edit(self, *_):
        if self.loading_fields:
            return
        self.fields_dirty = True
        self.v_sweepnote.set("Edited. Press Apply to VNA to send these settings, or "
                             "Discard changes to show the VNA's values again.")
        self._update_controls()

    def _on_notes_edit(self, *_):
        if self.recorder and self.recorder.is_alive():
            self.recorder.set_notes(self.v_notes.get())

    # ---- actions ------------------------------------------------------------
    def on_test(self):
        port = self._stream_port()
        host = self.v_host.get().strip()
        self.v_streamst.set("Listening for 2 s...")
        self.lbl_stream.configure(style="TLabel")
        self.v_status.set(f"Testing the data stream on port {port}...")
        self.btn_test.state(["disabled"])

        def job():
            return probe_stream(host, port, 2.0)

        def done(r, err):
            self.btn_test.state(["!disabled"] if self.mode == "idle" else ["disabled"])
            self.v_status.set("Ready")
            ok = False
            if err and not (self.scpi and self.scpi.connected):
                self.v_streamst.set("LibreVNA-GUI not found")
                self.msg("LibreVNA-GUI does not seem to be running on this PC. Start it, connect "
                         "the VNA, then test again.", "err")
            elif err:
                self.v_streamst.set(f"Port {port} closed")
                self.msg(f"The data stream on port {port} is not open. In LibreVNA-GUI open "
                         "Window > Preferences > Streaming Servers, tick Enabled for the VNA "
                         "stream on this port, press OK, then close and reopen LibreVNA-GUI.", "err")
            elif r["points"]:
                ok = True
                n = (r["max_point"] or 0) + 1
                self.v_streamst.set(f"OK, {n} points, {' '.join(sorted(r['params']))}")
                self.msg(f"Data stream OK on port {port}: {r['points']} points in 2 s "
                         f"({', '.join(sorted(r['params']))}).", "ok")
                if r["malformed"]:
                    self.msg(f"{r['malformed']} messages could not be read; see the log file.", "warn")
            elif r["bytes"] == 0:
                self.v_streamst.set("Open, but no data")
                why = ("A calibration must be loaded and active for the calibrated stream; "
                       "otherwise choose the raw stream (19000). "
                       if port == 19001 else "")
                self.msg(f"Port {port} is open but no data arrived in 2 s. {why}Also check that "
                         "the VNA is sweeping continuously (Single button not pressed) and the "
                         "trace is updating.", "err")
            else:
                self.v_streamst.set("Not VNA data")
                self.msg(f"Port {port} is sending data, but not VNA points (probably a spectrum "
                         f"analyzer stream). First message: {r['first_line'][:120]}", "err")
            self.stream_ok = ok
            self.lbl_stream.configure(style="Good.TLabel" if ok else "Bad.TLabel")
            self._update_controls()

        self._run_bg(job, done)

    def on_reload(self):
        self.fields_dirty = False
        self._show_vna_settings(self.vna_settings)
        self._update_controls()

    def on_apply_settings(self):
        try:
            v = {k: float(self.sweep_vars[k].get()) for k in self.sweep_vars}
        except ValueError:
            messagebox.showerror(APP_NAME, "All sweep settings must be numbers.")
            return
        start, stop = v["start"] * 1e6, v["stop"] * 1e6
        pts, avg = int(v["points"]), int(v["avg"])
        if stop <= start or pts < 2 or avg < 1:
            messagebox.showerror(APP_NAME, "Stop must be above Start, Points at least 2 and "
                                           "Averaging at least 1.")
            return

        def job():
            self.scpi.apply_sweep_settings(start, stop, pts, v["ifbw"], v["power"], avg)
            return self.scpi.read_sweep_settings()

        def done(st, err):
            if err:
                self.msg(f"Could not apply the settings: {err}", "err")
                return
            self.fields_dirty = False
            self.msg(f"Applied to the VNA: {self._describe_settings(st)}", "ok")
            self._show_vna_settings(st)
            self._update_controls()

        self._run_bg(job, done)

    def on_browse(self):
        d = filedialog.askdirectory(initialdir=self.v_folder.get() or os.path.expanduser("~"))
        if d:
            self.v_folder.set(os.path.normpath(d))
            self._save_config()

    def _reveal(self, path, select=False):
        if sys.platform.startswith("win"):
            if select:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            else:
                os.startfile(path)  # noqa: S606
        else:
            target = os.path.dirname(path) if select else path
            subprocess.Popen(["xdg-open" if sys.platform.startswith("linux") else "open", target])

    def on_open_folder(self):
        if self.csv_path and os.path.exists(self.csv_path):
            self._reveal(self.csv_path, select=True)
        elif os.path.isdir(self.v_folder.get()):
            self._reveal(self.v_folder.get())

    def on_open_log(self):
        for h in logging.getLogger().handlers:
            h.flush()
        self._reveal(LOG_PATH, select=True)

    def on_start(self):
        if self.mode != "idle":
            return
        try:
            max_sweeps = int(self.v_max_sweeps.get() or 0)
            max_s = float(self.v_max_min.get() or 0) * 60
            if max_sweeps < 0 or max_s < 0:
                raise ValueError
        except ValueError:
            messagebox.showerror(APP_NAME, "'Stop after' must be whole numbers of sweeps and "
                                           "minutes (0 = no limit).")
            return
        folder = self.v_folder.get().strip()
        if not folder:
            messagebox.showerror(APP_NAME, "Choose an output folder first (section 3).")
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Cannot use the folder\n{folder}\n\n{e.strerror}. "
                                           "Choose another folder.")
            return
        if not (self.scpi and self.scpi.connected) and self.v_gui.get().startswith("Not found"):
            if not messagebox.askyesno(APP_NAME, "LibreVNA-GUI was not found on this PC, so "
                                       "there is probably nothing to record. Start anyway?"):
                return
        self.mode = "starting"
        self._set_state("Starting", "warn")
        self._update_controls()
        self.v_status.set("Reading the VNA settings...")
        connected = bool(self.scpi and self.scpi.connected)

        def job():
            if not connected:
                return None
            st = self.scpi.read_sweep_settings()
            state = self.scpi.read_state() if self.state_supported else {}
            return st, state

        def done(res, err):
            st, state = res if res else ({}, {})
            if err:
                self.msg(f"Could not read the sweep settings ({err}); the sweep length will be "
                         "learned from the data.", "warn")
            elif not connected:
                self.msg("LibreVNA-GUI's SCPI server is not reachable, so the VNA settings are "
                         "not saved with this file and the sweep length is learned from the data.",
                         "warn")
            if state.get("single_sweep"):
                self._abort_start("LibreVNA-GUI is in Single sweep mode, so only one sweep would "
                                  "be recorded. Release the Single button in LibreVNA-GUI and "
                                  "press Start again.")
                return
            cal = state.get("calibration")
            if cal and cal.lower() == "none" and self._stream_port() == 19001:
                self._abort_start("No calibration is active in LibreVNA-GUI, and without one it "
                                  "sends nothing on the calibrated stream (19001). Load and "
                                  "activate a calibration (Calibration menu), or choose the raw "
                                  "stream (19000) in section 1.")
                return
            self._begin_recording(folder, max_sweeps, max_s, st, state)

        self._run_bg(job, done)

    def _abort_start(self, text):
        self.mode = "idle"
        self._set_state("Idle", "muted")
        self.v_status.set("Not started")
        self.msg(text, "err")
        messagebox.showerror(APP_NAME, text)
        self._update_controls()

    def _begin_recording(self, folder, max_sweeps, max_s, st, state):
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(folder, f"{self._clean_prefix()}_{stamp}.csv")
        meta = {
            "app": f"{APP_NAME} {APP_VERSION}",
            "notes": self.v_notes.get(),
            "librevna_gui": dict(self.scpi_info) if st else None,
            "vna_settings": st or None,
            "vna_state": state or None,
            "log_file": LOG_PATH,
        }
        expected = int(st["points"]) if st.get("points") else None
        cfg = RecorderConfig(
            host=self.v_host.get().strip(), stream_port=self._stream_port(), csv_path=path,
            wait_for_new_sweep=self.v_wait.get(), finish_sweep_on_stop=self.v_finish.get(),
            max_sweeps=max_sweeps, max_duration_s=max_s, expected_points=expected,
            write_db_phase=self.v_dbphase.get(), metadata=meta)
        log.info("Start: %s", {k: v for k, v in cfg.__dict__.items() if k != "metadata"})
        log.info("VNA settings at start: %s; state: %s", st, state)
        if (st.get("averages") or 1) > 1:
            self.msg(f"Averaging is {int(st['averages'])}: each recorded sweep is the running "
                     f"average of the last {int(st['averages'])} sweeps.", "warn")

        self.history.clear()
        self.tracker.clear()
        self.event_marks.clear()
        self.ev_tree.delete(*self.ev_tree.get_children())
        self.last_sweep_info = None
        for k in ("sweeps", "points"):
            self.tile_vars[k][0].set("0")
        self.tile_vars["elapsed"][0].set("0:00")
        self.tile_vars["sweep_time"][0].set("-")
        self.tile_vars["latest"][0].set("-")
        self.plot.placeholder = "Waiting for the first complete sweep..."
        self._redraw_plots()

        self.rec_settings = dict(st)
        self.recorder = SweepRecorder(cfg, self.events)
        self.rec_start_wall = time.time()
        self.recorder.start()
        self.mode = "recording"
        self._save_config()
        self.btn_stop.configure(text="Stop")
        self._set_state("Waiting", "warn")
        self._update_controls()

    def on_stop(self):
        if not self.recorder:
            return
        if self.mode == "recording" and self.v_finish.get():
            self.mode = "stopping"
            self.recorder.request_stop()
            self.btn_stop.configure(text="Stop now")
            self._set_state("Stopping", "warn")
            self.msg("Stopping after this sweep. Press Stop now to cut it short (it is kept "
                     "and marked incomplete).")
        else:
            self.recorder.force_stop()

    def on_mark_event(self):
        if not (self.recorder and self.recorder.is_alive()):
            return
        label = self.v_event.get().strip() or f"event {len(self.recorder.event_log) + 1}"
        ev = self.recorder.add_event(label)
        self.v_event.set("")
        t = dt.datetime.now().strftime("%H:%M:%S")
        self.ev_tree.insert("", "end", iid=str(ev["n"]), values=(t, label))
        self.ev_tree.see(str(ev["n"]))
        self.event_marks.append((ev["t_rel_s"], label))
        self.msg(f"Event marked: {label}")
        self._redraw_plots()
        self.e_event.focus_set()

    def _recording_finished(self, summary):
        self.mode = "idle"
        self.btn_stop.configure(text="Stop")
        self._set_state("Idle", "muted")
        self.rec_start_wall = None
        self.rec_settings = {}
        tag = "err" if summary.get("error") else "ok"
        if summary["sweeps"] == 0:
            self.msg("Nothing was recorded." + (f" The empty file {summary['csv_path']} can be "
                     "deleted." if os.path.exists(summary["csv_path"]) else ""), "warn")
        else:
            text = f"Saved {summary['sweeps']} sweeps ({summary['points']:,} points)"
            if summary["partial_sweeps"]:
                text += f", {summary['partial_sweeps']} marked incomplete"
            if summary["events"]:
                text += f", {summary['events']} events"
            self.msg(f"{text} to {summary['csv_path']}", tag)
        if summary["dropped"]:
            self.msg(f"{summary['dropped']} points were not recorded because sweeps became longer "
                     "than expected after a settings change.", "warn")
        if summary["malformed"]:
            self.msg(f"{summary['malformed']} unreadable messages from LibreVNA-GUI were skipped "
                     "(details in the log file).", "warn")
        self.v_status.set("Stopped because of an error - see the messages" if summary.get("error")
                          else "Recording finished")
        self.fields_dirty = False
        self._show_vna_settings(self.vna_settings)
        self._update_controls()

    # ---- event loop -----------------------------------------------------------
    def _poll(self):
        redraw = False
        try:
            while True:
                kind, p = self.events.get_nowait()
                if kind == "job":
                    done, res, err = p
                    self.job_busy = False
                    done(res, err)
                elif kind == "log":
                    self.msg(p)
                elif kind == "warning":
                    self.msg(p, "warn")
                elif kind == "status":
                    self.v_status.set(p)
                    if p.startswith("Recording") and self.mode == "recording":
                        self._set_state("Recording", "good")
                elif kind == "error":
                    self.msg(p, "err")
                    self.v_status.set("Problem - see the messages")
                elif kind == "file":
                    self.csv_path = p
                    self.v_file.set(p)
                elif kind == "sweep":
                    self._on_sweep(p)
                    redraw = True
                elif kind == "event":
                    if self.ev_tree.exists(str(p["n"])):
                        self.ev_tree.set(str(p["n"]), "label", p["label"])
                    else:  # automatic event (settings change)
                        self.ev_tree.insert("", "end", iid=str(p["n"]),
                                            values=(p["timestamp"][11:19], p["label"]))
                        self.event_marks.append((p["t_rel_s"], f"E{p['n']}"))
                        redraw = True
                    log.info("Event %d written at sweep %s point %s", p["n"], p["sweep"], p["point"])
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
        self.tile_vars["sweeps"][0].set(str(p["index"]))
        self.tile_vars["points"][0].set(f"{p['total_points']:,}")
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
                good = [(abs(z), x) for z, x in zip(vals, p["x"])
                        if z is not None and math.isfinite(abs(z))]
                if good:
                    ext[name] = (min(good)[1], max(good)[1])
            self.tracker.append((p["elapsed_s"], ext))
        if self.mode == "recording":
            self._set_state("Recording", "good")
        self.v_status.set(f"Sweep {p['index']} saved ({p['points']} points"
                          f"{'' if p['complete'] else ', incomplete'})")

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
        marks = [(t, lbl if len(lbl) <= 18 else lbl[:17] + "...") for t, lbl in self.event_marks]
        if not self.history or param not in self.history[-1][1]:
            self.plot.set_data([])
            self.track_plot.set_data([], vlines=marks)
            return
        x_last = self.history[-1][0]
        xmax = max(abs(v) for v in x_last) if x_last else 1
        x_name = (self.last_sweep_info or {}).get("x_name", "frequency")
        if x_name == "time":
            scale, unit = 1.0, "s"
        elif xmax >= 1e9:
            scale, unit = 1e-9, "GHz"
        elif xmax >= 1e6:
            scale, unit = 1e-6, "MHz"
        else:
            scale, unit = 1e-3, "kHz"
        xl = f"Time ({unit})" if x_name == "time" else f"Frequency ({unit})"
        series = []
        hist = self.history if self.v_overlay.get() else self.history[-1:]
        n = len(hist)
        for i, (xs, data, _c) in enumerate(hist):
            if param not in data:
                continue
            latest = i == n - 1
            color = (self.pal["trace"] if latest else
                     _blend(self.pal["trace"], self.pal["panel"], 0.8 - 0.5 * i / max(n - 1, 1)))
            series.append(([x * scale for x in xs], self._yvals(data[param]), color,
                           2 if latest else 1))
        marker = None
        xs, data, _ = self.history[-1]
        mags = [(abs(z), j) for j, z in enumerate(data[param])
                if z is not None and math.isfinite(abs(z))]
        pick_min = self.v_track.get() == "Minimum"
        if mags:
            mag, j = min(mags) if pick_min else max(mags)
            yv = self._yvals([data[param][j]])[0]
            if yv is not None:
                marker = (xs[j] * scale, yv,
                          f"{'min' if pick_min else 'max'} |{param}| at {xs[j] * scale:.6g} {unit}")
            self.tile_vars["latest"][0].set(f"{to_db(data[param][j]):.2f} dB at "
                                            f"{xs[j] * scale:.6g} {unit}")
        self.plot.set_data(series, xlabel=xl, ylabel=f"{param} {self.v_mode.get()}",
                           title=f"Sweep {(self.last_sweep_info or {}).get('index', '')}",
                           marker=marker)

        idx = 0 if pick_min else 1
        tx = [t for t, ext in self.tracker if param in ext]
        ty = [ext[param][idx] * scale for t, ext in self.tracker if param in ext]
        self.track_plot.set_data(
            [(tx, ty, self.pal["track"], 2)],
            ylabel=f"{'Min' if pick_min else 'Max'} |{param}| ({unit})",
            title="Resonance tracker (complete sweeps)", vlines=marks)

    # ---- settings file ---------------------------------------------------------
    _SAVE = ("v_host", "v_scpi_port", "v_stream", "v_folder", "v_prefix", "v_wait", "v_finish",
             "v_dbphase", "v_max_sweeps", "v_max_min", "v_mode", "v_track", "v_overlay")

    def _save_config(self):
        try:
            os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump({k: getattr(self, k).get() for k in self._SAVE}, f, indent=1)
        except OSError as e:
            log.warning("Could not save settings to %s: %s", CONFIG_PATH, e)

    def _load_config(self):
        path = CONFIG_PATH if os.path.exists(CONFIG_PATH) else OLD_CONFIG_PATH
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                for k, v in d.items():
                    if k in self._SAVE:
                        getattr(self, k).set(v)
                if self.v_stream.get() not in STREAM_CHOICES:
                    port = "".join(ch for ch in self.v_stream.get()[:5] if ch.isdigit())
                    match = [c for c in STREAM_CHOICES if c.startswith(port)] if port else []
                    self.v_stream.set(match[0] if match else next(iter(STREAM_CHOICES)))
                if self.v_track.get() not in TRACK_MODES:
                    self.v_track.set(TRACK_MODES[0] if "Min" in self.v_track.get() else TRACK_MODES[1])
                if self.v_mode.get() not in PLOT_MODES:
                    self.v_mode.set(PLOT_MODES[0])
                log.info("Loaded settings from %s", path)
            except (OSError, ValueError, tk.TclError) as e:
                log.warning("Ignoring unreadable settings file %s: %s", path, e)
        self._update_next_name()

    def _on_tk_error(self, exc, val, tb):
        log.error("Unexpected error in the window", exc_info=(exc, val, tb))
        messagebox.showerror(APP_NAME, f"Something went wrong: {val}\n\nRecording (if running) "
                                       f"continues. Details are in the log file:\n{LOG_PATH}")

    def on_close(self):
        if self.recorder and self.recorder.is_alive():
            if not messagebox.askyesno(APP_NAME, "Recording is in progress. Stop and quit?\n"
                                                 "(Completed sweeps are already saved.)"):
                return
            self.recorder.force_stop()
            self.recorder.join(5)
        self._save_config()
        if self.scpi:
            self.scpi.close()
        log.info("Closed")
        self.root.destroy()


def _blend(c1, c2, t):
    """Mix colour c1 toward c2 by fraction t (0 = c1, 1 = c2)."""
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def main():
    setup_logging()
    if sys.platform.startswith("win"):
        try:  # sharp text with display scaling
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError) as e:
            log.info("DPI awareness not set: %s", e)
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
