"""
MiniTCI — a small simplified SDR radio for Thetis headless TCI ports.

Connects to RX1..RX8 (ws://127.0.0.1:50001..50008). Live panadapter +
waterfall from the IQ stream, receiver audio out, band/mode/filter/VFO
control, S-meter, and PTT transmit using the PC microphone via TCI.

Requires: numpy, sounddevice, websockets, Pillow
  python3 -m pip install numpy sounddevice websockets pillow

Run:  python3 MiniTCI.py
"""

import asyncio
import base64
import collections
import io
import json
import os
import time
import socket
import queue
import struct
import threading
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

import numpy as np
import sounddevice as sd
import websockets

try:
    from PIL import Image, ImageTk
    PIL_OK = True
except ImportError:
    PIL_OK = False

# ---------------------------------------------------------------- config

HOST = "127.0.0.1"
PORT_MIN, PORT_MAX = 50001, 50008
OUT_RATE = 48000
MIC_RATE = 48000
MIC_MIN = -40          # Thetis mic gain range (mic_gain_min / mic_gain_max)
MIC_MAX = 10
TUNE_TONE_AMP = 0.2    # fixed tune tone, -14 dBFS (WSJT-X drive convention)
TX_AUDIO_RATE = 48000   # TX audio stream rate (negotiated with the server)

BANDS = [  # name, default MHz, suggested mode
    ("160m", 1.850, "LSB"),
    ("80m",  3.600, "LSB"),
    ("60m",  5.3585, "USB"),
    ("40m",  7.060, "LSB"),
    ("30m", 10.116, "USB"),
    ("20m", 14.074, "USB"),
    ("17m", 18.100, "USB"),
    ("15m", 21.074, "USB"),
    ("12m", 24.920, "USB"),
    ("10m", 28.400, "USB"),
    ("6m",  50.313, "USB"),
    ("2m", 144.200, "USB"),
    ("70cm", 432.200, "USB"),
]

# Non-overlapping frequency ranges per band (lo MHz, hi MHz). 60m is a narrow,
# region-dependent allocation (UK 5.2585-5.4065, US 5.332-5.405, EU 5.3515-5.3665);
# the wide window covers all three without spilling into 80m or 40m.
BAND_RANGES = {
    "160m": (1.800, 2.000),
    "80m":  (3.500, 3.800),
    "60m":  (5.3515, 5.3665),
    "40m":  (7.000, 7.300),
    "30m":  (10.100, 10.150),
    "20m":  (14.000, 14.350),
    "17m":  (18.068, 18.168),
    "15m":  (21.000, 21.450),
    "12m":  (24.890, 24.990),
    "10m":  (28.000, 29.700),
    "6m":   (50.000, 54.000),
    "2m":   (144.000, 148.000),
    "70cm": (430.000, 440.000),
}

# Thetis DSPMode order/names (enums.cs), restricted to what the TCI
# modulation handler accepts on 50001 (lsb usb dsb am sam fm cw cwl cwu digl digu)
MODES = ["LSB", "USB", "DSB", "CWL", "CWU", "FM", "AM", "DIGU", "DIGL", "SAM", "DRM", "SPEC"]
# Branch H1: filter presets aligned with Thetis (console.cs InitFilterPresets).
# SSB/DIGL-family: Thetis F1..F10 (label, low, high) - low edge 100 Hz from
# carrier, high = width. DIGU/DIGL centre on the click-tune offset (1500/2210).
# CW centres on cw_pitch (600). AM/SAM symmetric. Values are Thetis's F-button
# table verbatim so MiniTCI's width dropdown matches Thetis's F-buttons.

THETIS_SSB = [("5.0k", 5100), ("4.4k", 4500), ("3.8k", 3900), ("3.3k", 3400),
              ("2.9k", 3000), ("2.7k", 2800), ("2.4k", 2500), ("2.1k", 2200),
              ("1.8k", 1900), ("1.0k", 1100)]          # (label, hi-edge), lo=100

THETIS_DIG = [("3.0k", 1500), ("2.5k", 1250), ("2.0k", 1000), ("1.5k", 750),
              ("1.0k", 500), ("800", 400), ("600", 300), ("300", 150),
              ("150", 75), ("75", 38)]                  # half-widths around offset

THETIS_CW = [("1.0k", 500), ("800", 400), ("600", 300), ("500", 250),
             ("400", 200), ("250", 125), ("150", 75), ("100", 50),
             ("50", 25), ("25", 13)]                    # half-widths around pitch

THETIS_AM = [("20k", 10000), ("18k", 9000), ("16k", 8000), ("12k", 6000),
             ("10k", 5000), ("9.0k", 4500), ("8.0k", 4000), ("7.0k", 3500),
             ("6.0k", 3000), ("5.0k", 2500)]            # half-widths, symmetric

DIGU_OFFSET = 1500    # Thetis digu_click_tune_offset default
DIGL_OFFSET = 2210    # Thetis digl_click_tune_offset default
CW_PITCH = 600        # Thetis cw_pitch default

def _thetis_filter(mode, idx):
    """(low, high) for mode's idx-th preset (0-based, idx 4 = F5 default)."""
    if mode == "USB":
        return (100, THETIS_SSB[idx][1])
    if mode == "LSB":
        return (-THETIS_SSB[idx][1], -100)
    if mode == "DIGU":
        d = DIGU_OFFSET
        return (d - THETIS_DIG[idx][1], d + THETIS_DIG[idx][1])
    if mode == "DIGL":
        d = DIGL_OFFSET
        return (-d - THETIS_DIG[idx][1], -d + THETIS_DIG[idx][1])
    if mode == "CWU":
        return (CW_PITCH - THETIS_CW[idx][1], CW_PITCH + THETIS_CW[idx][1])
    if mode == "CWL":
        return (-CW_PITCH - THETIS_CW[idx][1], -CW_PITCH + THETIS_CW[idx][1])
    # AM / SAM symmetric (Thetis AM table); FM follows the deviation
    if mode == "FM":
        # 5k deviation -> ~7.5k half-width, 2.5k -> ~3.75k (Thetis FM)
        half = 7500 if idx < 5 else 3750
        return (-half, half)
    if mode in ("AM", "SAM"):
        half = THETIS_AM[idx][1]
        return (-half, half)
    if mode == "DRM":
        # DRM occupies +/-5 kHz around the dial, same window as AM. Thetis
        # internally applies 7000..17000 relative to its -12 kHz-shifted DDS,
        # which is the same physical passband; the client shows it in the
        # dial-relative frame.
        return (-5000, 5000)
    if mode == "SPEC":
        # Thetis SPEC: filters disabled, SpectrumPreFilter = full band.
        # The client draws the full DDC span; the server does not filter.
        return None
    return (100, 3000)

# width dropdown: Thetis F-button labels for the widest table (SSB), shared
# across modes; index selects the row in each mode's table
BW_PRESETS = [t[0] for t in THETIS_SSB]

# Thetis comboAGC order and casing - used by BOTH the VFO A and the SubVFOA
# AGC dropdowns. Each receiver has its own AGC (WDSP channel per VFO).
AGC_UI_NAMES = ["Fixed", "Long", "Slow", "Med", "Fast", "Custom"]

def _filter_for_mode_width(mode, width_label):
    try:
        idx = BW_PRESETS.index(width_label)
    except ValueError:
        idx = 4
    return _thetis_filter(mode, idx)

# Thetis panafall background: the skin's picDisplay.png (IK3VIG Special)
PAN_BG_IMAGE_B64 = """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
AAAAAElFTkSuQmCC"""

C = {"bg": "#e8eaf0", "panel": "#f5f6f9", "fg": "#1a1f29", "dim": "#5a6474",
     "green": "#1a7f37", "tune": "#b45309", "red": "#c0392b", "grid": "#d0d5dd",
     "pan_bg": "#0a3d4a", "pan_grid": "#0a6a80", "pan_trace": "#c8e0f0",
     "pan_filt_lo": "#ff3030", "pan_filt_hi": "#ffd050"}

CANVAS_W = 1400
PAN_H = 168
WF_H = 84


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def list_output_devices():
    devs = []
    try:
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0:
                devs.append((i, d["name"], int(d["default_samplerate"])))
    except Exception:
        pass
    return devs


def list_input_devices():
    devs = []
    try:
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0:
                devs.append((i, d["name"], int(d["max_input_channels"])))
    except Exception:
        pass
    return devs


def resample(x, new_len):
    """Linear resample 1-D array to new_len samples."""
    if new_len <= 0 or len(x) == 0:
        return np.zeros(max(0, new_len), dtype=np.float32)
    pos = np.linspace(0, len(x) - 1, new_len)
    i0 = pos.astype(np.int32)
    i1 = np.minimum(i0 + 1, len(x) - 1)
    frac = (pos - i0).astype(np.float32)
    return (x[i0] * (1 - frac) + x[i1] * frac).astype(np.float32)


# ================================================================ TCI client

class TciClient:
    """Owns the websocket; runs an asyncio loop on a daemon thread."""

    def __init__(self, port):
        self.port = port
        self.running = False
        self.loop = None
        self._oq = None
        self.last_frame_ts = 0.0
        self._streaming = False          # asyncio queue, created on the ws thread
        self.on_text = None
        self.on_audio = None
        self.on_iq = None
        self.on_chrono = None
        self.on_state = None

    def start(self, on_text, on_audio, on_iq, on_state, on_chrono):
        self.on_text, self.on_audio = on_text, on_audio
        self.on_iq, self.on_state = on_iq, on_state
        self.on_chrono = on_chrono
        self.running = True
        threading.Thread(target=self._thread_main, daemon=True).start()

    def stop(self):
        self.running = False
        if self.loop and self._oq is not None:
            self.loop.call_soon_threadsafe(self._oq.put_nowait, "__close__")

    def send(self, cmd):
        if self.loop and self._oq is not None:
            self.loop.call_soon_threadsafe(self._oq.put_nowait, cmd)

    def send_binary(self, data):
        if self.loop and self._oq is not None:
            self.loop.call_soon_threadsafe(self._oq.put_nowait, data)

    # ---- ws thread ----
    def _thread_main(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._run())

    async def _run(self):
        import websockets
        uri = f"ws://{HOST}:{self.port}/"
        try:
            async with websockets.connect(
                    uri, max_size=None,
                    ping_interval=None,        # lib keepalive disabled: its ping/pong
                                               # path deadlocks under our 750fps stream
                                               # (raw-socket client survives 90s+/108MB,
                                               # lib client dies at 45s - every time)
                    max_queue=8192,
                    close_timeout=5) as ws:
                self._oq = asyncio.Queue()
                self.on_state("connected")
                self.last_frame_ts = time.time()
                tasks = [asyncio.create_task(self._reader(ws)),
                         asyncio.create_task(self._writer(ws)),
                         asyncio.create_task(self._watchdog(ws))]
                done, pending = await asyncio.wait(tasks,
                    return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                await asyncio.sleep(0.05)
        except Exception as e:
            self.on_text({"__error__": str(e)})
        finally:
            self.on_state("disconnected")

    async def _reader(self, ws):
        try:
            async for msg in ws:
                self.last_frame_ts = time.time()
                self._dispatch(msg)
        except Exception as e:
            self.on_text({"__error__": f"reader: {type(e).__name__}: {e}"})

    async def _watchdog(self, ws):
        """Our own liveness check: streaming servers send constantly; if nothing
        arrives for 10s, the connection is dead - close it so the UI reconnects."""
        while True:
            await asyncio.sleep(2)
            if getattr(self, "last_frame_ts", 0) and \
               time.time() - self.last_frame_ts > 10.0 and \
               getattr(self, "_streaming", False):
                self.on_text({"__error__": "watchdog: no data for 10s - closing"})
                try:
                    await ws.close()
                except Exception:
                    pass
                return

    def _dispatch(self, msg):
        if isinstance(msg, str):
            for cmd in msg.split(";"):
                cmd = cmd.strip()
                if not cmd:
                    continue
                if ":" in cmd:
                    k, v = cmd.split(":", 1)
                    self.on_text({k.strip().lower(): v.strip()})
                else:
                    self.on_text({cmd.strip().lower(): ""})
        elif isinstance(msg, bytes) and len(msg) >= 64:
            ftype = struct.unpack("<I", msg[24:28])[0]
            rate = struct.unpack("<I", msg[4:8])[0]
            chans = struct.unpack("<I", msg[28:32])[0]
            length = struct.unpack("<i", msg[20:24])[0]
            data = np.frombuffer(msg[64:], dtype="<f4")
            if ftype == 1:                     # RX audio
                n = min(length, len(data))
                if chans == 2:
                    n -= n % 2
                self.on_audio(data[:n], rate, chans)
            elif ftype == 0 and len(data) >= 16:   # IQ
                n = min(length, len(data)); n -= n % 2
                self.on_iq(data[:n], rate)
            elif ftype == 3:                       # TX chrono
                self.on_chrono(length, rate)

    async def _writer(self, ws):
        while True:
            cmd = await self._oq.get()
            try:
                if cmd == "__close__":
                    await ws.close()
                    return
                await ws.send(cmd)
            except Exception:
                return


# ================================================================ panadapter

class PanFall(tk.Canvas):
    """Spectrum (top PAN_H px) + scrolling waterfall (below)."""

    DB_TOP = 5.0
    DB_BOT = -115.0

    def __init__(self, master):
        super().__init__(master, width=CANVAS_W, height=PAN_H + WF_H,
                         bg="#0a0f16", highlightthickness=0)
        self.rate = 96000.0      # IQ data sample rate (from stream header)
        self.span = 96000.0      # display span in Hz (zoom) - independent of rate
        self.center_hz = 0.0     # display window center (absolute RF)
        self.data_center_hz = 0.0  # frequency the IQ data is centered on (=DDC/VFO)
        self.cw_shift_hz = 0.0     # grid label shift for CW pitch (Thetis parity)
        self.sub_cw_shift_hz = 0.0
        self.vfo_hz = 0.0
        self.filt = (100, 2900)
        # Branch H1: sub VFO B cursor (blue) + its filter passband
        self.sub_hz = 0.0       # absolute; 0 = hidden
        self.sub_filt = (150, 2800)
        self.tx_window_fn = None  # app supplies (tx_hz, filter_low, filter_high)
        self.rx_tag_fn = None     # H2: app supplies [(hz, filt, "RX"), ...] for RX tags
        self._bg_rgb = None        # Thetis skin background, built on first draw
        self.ct_mode = 0           # Thetis ClickTuneMode: 0 off, 1 yellow RX, 2 blue sub
        self.ct_x = -1             # mouse X of the long click-tune cursor, -1 hidden
        self.hover_edge = None     # (group, which) filter edge under the mouse
        self.filter_edges_enabled = False  # no filter handles without a session
        self.ct_hline = False              # P0: horizontal click-tune line (Thetis ShowCTHLine)
        self.y_zero = 0.0        # user offset in dB (Quisk graph_y_zero analogue)
        self.y_scale = 42.0      # dB of graph headroom above the floor
        self.wf_gamma = 1.0      # waterfall intensity (lower = brighter)
        self._wf_img = np.zeros((WF_H, CANVAS_W, 3), dtype=np.uint8)
        self._wf_img[:] = (0, 0, 0)  # Quisk: pure black waterfall background
        self._ready = None
        self._ready_ys = None
        self._photo = None
        self._col = None
        self._pil = PIL_OK

    def set_ct_cursor(self, mode, x, y=None):
        """Thetis long cursor: yellow (ClickTuneMode.VFOA) or blue (VFOB)."""
        self.ct_mode = int(mode or 0)
        try:
            self.ct_x = int(x)
        except (TypeError, ValueError):
            self.ct_x = -1
        if y is not None:
            try:
                self.ct_y = int(y)
            except (TypeError, ValueError):
                self.ct_y = -1
        elif self.ct_mode == 0:
            self.ct_y = -1
        self._draw_ct_crosshair()

    def _draw_filter_edges(self):
        """Thetis filter edges: thin lines, the hovered/dragged edge brighter."""
        self.delete("filt_edge")
        if not self.filter_edges_enabled or not self.center_hz:
            return
        edges = []
        if self.vfo_hz:
            edges.append(("main", "low", self.vfo_hz + self.filt[0]))
            edges.append(("main", "high", self.vfo_hz + self.filt[1]))
        if self.sub_hz:
            edges.append(("sub", "low", self.sub_hz + self.sub_filt[0]))
            edges.append(("sub", "high", self.sub_hz + self.sub_filt[1]))
        for group, which, freq in edges:
            x = self.f2x(freq)
            if -1 <= x <= CANVAS_W + 1:
                hot = self.hover_edge == (group, which)
                self.create_line(x, 0, x, PAN_H,
                                 fill="#ffffff" if hot else "#909090",
                                 width=2 if hot else 1,
                                 tags=("filt_edge",))

    def _draw_ct_crosshair(self):
        self.delete("ct_cross")
        if self.ct_mode and 0 <= self.ct_x <= CANVAS_W:
            colour = "#ffff00" if self.ct_mode == 1 else "#0000ff"
            self.create_line(self.ct_x, 0, self.ct_x, PAN_H + WF_H,
                             fill=colour, width=1, tags=("ct_cross",))
            cy = getattr(self, "ct_y", -1)
            if getattr(self, "ct_hline", False) and 0 <= cy <= PAN_H:
                self.create_line(0, cy, CANVAS_W, cy,
                                 fill=colour, width=1, tags=("ct_cross",))

    def _background_rgb(self):
        """Thetis panadapter background: the skin's picDisplay.png, stretched to
        the display (chkMaintainBackgroundAspectRatio is off in the station)."""
        bg = self._bg_rgb
        if bg is None:
            try:
                raw = base64.b64decode(PAN_BG_IMAGE_B64)
                img = Image.open(io.BytesIO(raw)).convert("RGB")
                img = img.resize((CANVAS_W, PAN_H), Image.LANCZOS)
                bg = np.asarray(img, dtype=np.uint8).copy()
            except Exception:
                bg = np.zeros((PAN_H, CANVAS_W, 3), dtype=np.uint8)
                bg[:] = (2, 30, 48)
            self._bg_rgb = bg
        return bg

    def f2x(self, f):
        return (f - self.center_hz) / self.span * CANVAS_W + CANVAS_W / 2

    def x2f(self, x):
        return (x - CANVAS_W / 2) / CANVAS_W * self.span + self.center_hz

    def shift_waterfall(self, df_hz):
        """Slide the ENTIRE stored waterfall (past rows included) by the pixel
        delta of a frequency change, like Thetis: when the VFO moves +df, every
        row's content moves -df*px, so past data stays coherent with the axis.
        The exposed edge is filled by repeating the last column (smear) until
        real data replaces it."""
        # accumulate fractional pixels so slow tuning (50 Hz wheel steps < 1 px
        # at 96k span) still slides the history smoothly instead of jumping
        self._wf_shift_acc = getattr(self, "_wf_shift_acc", 0.0) \
            + (-df_hz / max(1.0, self.span) * CANVAS_W)
        px = int(self._wf_shift_acc)
        self._wf_shift_acc -= px
        if px == 0 or abs(px) >= CANVAS_W:
            if abs(px) >= CANVAS_W:
                self._wf_img[:] = 0
            return
        wf = self._wf_img
        if px > 0:
            edge = wf[:, :1]          # leftmost column repeats into the void
            wf[:, px:] = wf[:, :-px]
            wf[:, :px] = edge
        else:
            edge = wf[:, -1:]
            wf[:, :px] = wf[:, -px:]
            wf[:, px:] = edge

    def update(self, iq, data_center=None):
        n = len(iq) // 2
        if n < 32:
            return
        z = iq[0:2 * n:2].astype(np.float32) + 1j * iq[1:2 * n:2].astype(np.float32)
        w = np.hanning(n).astype(np.float32)
        spec = np.fft.fftshift(np.fft.fft(z * w))
        db = (20 * np.log10(np.abs(spec) / n + 1e-10)).astype(np.float32)
        # Branch G S-meter: peak level WITHIN the receiver passband (offset around
        # the VFO), so out-of-passband junk doesn't move the needle.
        self.peak_dbfs = -140.0
        self._last_db = db          # Branch H1/B7: kept for double-click peak search
        if self.center_hz and self.vfo_hz:
            lo_f = self.vfo_hz + self.filt[0] - self.center_hz
            hi_f = self.vfo_hz + self.filt[1] - self.center_hz
            i1 = int(lo_f / self.rate * len(db)) + len(db) // 2
            i2 = int(hi_f / self.rate * len(db)) + len(db) // 2
            i1, i2 = max(0, min(i1, len(db) - 1)), max(0, min(i2, len(db)))
            if i2 > i1:
                self.peak_dbfs = float(db[i1:i2].max())

        # map each canvas column to its frequency within the DISPLAY span,
        # then sample the full-rate FFT spectrum at that frequency (handles zoom)
        bin_f = (np.arange(len(db)) - len(db) / 2) / len(db) * self.rate   # Hz/bin
        # Thetis model: display centered on the VFO; spectrum + waterfall share
        # the same frame and mapping. Each block is tagged with the DDC center
        # it was captured at (dc_tag). In CTUN mode the display center stays
        # fixed while the DDC follows the VFO, so blocks are placed at their
        # true absolute position (offset = dc_tag - center); in normal mode the
        # offset is zero (center == DDC) and rows are purely relative.
        dc_tag = data_center if data_center else self.center_hz
        disp_rel = (np.arange(CANVAS_W) / CANVAS_W - 0.5) * self.span
        col = np.interp(disp_rel, bin_f, db).astype(np.float32)
        off = int(round((dc_tag - self.center_hz) / max(1.0, self.span) * CANVAS_W))
        if off:
            col = np.roll(col, off)
            # Branch H1 fix: columns outside the delivered DDC band have no live
            # data in CTUN (display span == DDC rate). Keep the LAST KNOWN value
            # per column (frozen spectrum) instead of smearing the edge column
            # across the uncovered region - that smear looked like a broken
            # waterfall half.
            prev_col = getattr(self, "_col_prev_raw", None)
            if prev_col is not None and len(prev_col) == len(col):
                if off > 0:
                    col[:off] = prev_col[:off]
                else:
                    col[off:] = prev_col[off:]
        self._col_prev_raw = col.copy()
        # smooth with a small gaussian kernel (sigma ~1.2 px) to remove stair-steps
        k = np.exp(-0.5 * (np.arange(-2, 3) / 0.9) ** 2)
        k /= k.sum()
        # edge-padded convolve (zero padding would inject 0 dB ghosts at the edges)
        col = np.convolve(np.pad(col, 2, mode="edge"), k, mode="valid").astype(np.float32)
        # 2-frame EMA per bin (video averaging) - kills waterfall speckle while
        # keeping the spectrum trace responsive (Quisk peak_hold analogue)
        prev = getattr(self, "_col_prev", None)
        if prev is not None and len(prev) == len(col):
            col = 0.5 * prev + 0.5 * col
        self._col_prev = col
        self._col = col

        # adaptive contrast: track the noise floor and stretch the display
        # range around it (like Thetis does) so weak signals stay visible
        floor = float(np.percentile(col, 10))
        if getattr(self, "_floor", None) is None:
            self._floor = floor   # first frame: no smoothing (avoid garbage init)
        else:
            self._floor = 0.8 * self._floor + 0.2 * floor
        # waterfall range covers the noise envelope (p95-p10) so speckle stays dark
        p95 = float(np.percentile(col, 95))
        self._wfrange = max(20.0, (p95 - floor) + 8.0)
        # Quisk-style y_zero/y_scale: user slider shifts the zero point (dB)
        # relative to the auto noise floor; y_scale sets the dB span shown
        lo = self._floor - 18.0 + self.y_zero
        hi = self._floor + self.y_scale + self.y_zero
        norm = np.clip((col - lo) / (hi - lo), 0, 1)
        # waterfall gets its own softer normalization: noise sits in the dark
        # blue/purple zone (Quisk waterfall_y_zero/y_scale behavior).
        # wnorm: 0 at noise floor, 1.0 at ~+48 dB above floor. Quisk palette:
        # 0=black, 0.14=blue-purple, 0.29=purple, 0.43=magenta-pink,
        # 0.57=orange, 0.71=light green, 0.86=yellow, 1.0=white
        # Thetis waterfall AGC: the noise floor is the low threshold, the palette
        # spans a fixed 40 dB above it (station: low -120, high -80 dBm).
        wnorm = np.clip((col - self._floor) / 40.0, 0.0, 1.0)
        wnorm = np.power(wnorm, getattr(self, "wf_gamma", 1.0))   # intensity slider
        self._norm_lo, self._norm_hi = lo, hi

        self._wf_img = np.roll(self._wf_img, 1, axis=0)   # newest at top
        self._wf_img[0] = self._cmap(wnorm)               # low freq left (same order as spectrum)
        self._draw()

    # Thetis-style high-contrast palette: black -> deep blue -> cyan ->
    # green -> yellow -> red -> white (like the Thetis waterfall)
    _CMAP_CACHE = None

    @classmethod
    def _build_cmap(cls):
        if cls._CMAP_CACHE is not None:
            return cls._CMAP_CACHE
        # Thetis 'Enhanced' waterfall palette (display.cs, ColorScheme.enhanced):
        # background -> blue -> blue-green -> green -> red-green -> red ->
        # red-blue -> purple (192,124,255). Reproduced piecewise, exactly.
        lut = np.zeros((256, 3), dtype=np.uint8)
        for i in range(256):
            p = i / 255.0
            if p < 2.0 / 9.0:                       # black -> blue
                lp = p / (2.0 / 9.0)
                c = (0.0, 0.0, lp * 255.0)
            elif p < 3.0 / 9.0:                     # blue -> blue-green
                lp = (p - 2.0 / 9.0) / (1.0 / 9.0)
                c = (0.0, lp * 255.0, 255.0)
            elif p < 4.0 / 9.0:                     # blue-green -> green
                lp = (p - 3.0 / 9.0) / (1.0 / 9.0)
                c = (0.0, 255.0, (1.0 - lp) * 255.0)
            elif p < 5.0 / 9.0:                     # green -> red-green
                lp = (p - 4.0 / 9.0) / (1.0 / 9.0)
                c = (lp * 255.0, 255.0, 0.0)
            elif p < 7.0 / 9.0:                     # red-green -> red
                lp = (p - 5.0 / 9.0) / (2.0 / 9.0)
                c = (255.0, (1.0 - lp) * 255.0, 0.0)
            elif p < 8.0 / 9.0:                     # red -> red-blue
                lp = (p - 7.0 / 9.0) / (1.0 / 9.0)
                c = (255.0, 0.0, lp * 255.0)
            else:                                   # red-blue -> purple
                lp = (p - 8.0 / 9.0) / (1.0 / 9.0)
                c = ((0.75 + 0.25 * (1.0 - lp)) * 255.0, lp * 255.0 * 0.5, 255.0)
            lut[i] = np.clip(c, 0, 255).astype(np.uint8)
        cls._CMAP_CACHE = lut
        return lut

    @classmethod
    def _cmap(cls, v):
        lut = cls._build_cmap()
        idx = np.clip((v * 255).astype(np.int32), 0, 255)
        return lut[idx]

    def _draw(self):
        """Compute numpy arrays only (called from any thread). Tk-safe."""
        col = getattr(self, "_col", None)
        if col is None:
            return
        pan = self._background_rgb().copy()
        lo = getattr(self, "_norm_lo", self.DB_BOT)
        hi = getattr(self, "_norm_hi", self.DB_TOP)
        ys = (PAN_H - 1 - np.clip(
            (col - lo) / max(1e-6, hi - lo) * (PAN_H - 1),
            0, PAN_H - 1)).astype(np.int32)
        xs_all = np.arange(CANVAS_W)

        # Thetis grid: faint white vertical lines (minor/major) and 10 dB
        # horizontals. Grid colour is white with a low alpha in the display.
        def _line_rgb(a):
            return (255.0 * a)
        if self.center_hz:
            px_per_hz = CANVAS_W / max(1.0, self.span)
            cand = [100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000]
            lstep = next((c for c in cand if c * px_per_hz >= 60), 100000)
            tick = max(1, lstep // 5)
            f0 = self.center_hz - self.span / 2
            f1 = self.center_hz + self.span / 2
            tt = int(np.floor(f0 / tick)) * tick
            while tt <= f1:
                x = int(round(self.f2x(tt)))
                if 0 <= x < CANVAS_W:
                    a = 0.16 if tt % lstep == 0 else 0.055
                    pan[:, x] = (pan[:, x].astype(np.float32) * (1.0 - a)
                                 + _line_rgb(a)).astype(np.uint8)
                tt += tick
        f = np.ceil(lo / 10.0) * 10.0
        while f < hi:
            gy = int(PAN_H - 1 - (f - lo) / max(1e-6, hi - lo) * (PAN_H - 1))
            if 0 <= gy < PAN_H:
                pan[gy, :] = (pan[gy, :].astype(np.float32) * 0.94
                              + _line_rgb(0.06)).astype(np.uint8)
            f += 10.0

        # Thetis passband fills: RX filter translucent white, SUB filter blue.
        def _tint(x1c, x2c, rgb, alpha):
            x1c = max(0, int(x1c))
            x2c = min(CANVAS_W, int(x2c))
            if x2c > x1c:
                region = pan[:, x1c:x2c].astype(np.float32)
                colr = np.array(rgb, dtype=np.float32)
                pan[:, x1c:x2c] = (region * (1.0 - alpha)
                                   + colr * alpha).astype(np.uint8)
        if self.center_hz and self.sub_hz:
            _tint(self.f2x(self.sub_hz + self.sub_filt[0]),
                  self.f2x(self.sub_hz + self.sub_filt[1]),
                  (0, 0, 255), 0.25)
        if self.center_hz and self.vfo_hz:
            _tint(self.f2x(self.vfo_hz + self.filt[0]),
                  self.f2x(self.vfo_hz + self.filt[1]),
                  (255, 255, 255), 0.22)

        # P0: TX passband tint (gold) on the panafall. The normal view fills its
        # TX window; the two yellow edge lines remain in _draw_overlays.
        if self.center_hz and self.tx_window_fn:
            try:
                _tw = self.tx_window_fn()
            except Exception:
                _tw = None
            if _tw:
                _thz, _tlo, _thi = _tw
                _tint(self.f2x(_thz + _tlo), self.f2x(_thz + _thi),
                      (255, 205, 40), 0.16)

        # Thetis data: translucent blue fill from the bottom up to the white
        # data line (data fill ARGB 128,0,0,255; data line white).
        fill_rgb = np.array((0, 0, 255), dtype=np.float32)
        fill_a = 128.0 / 255.0
        below = np.arange(PAN_H, dtype=np.int32)[:, None] >= ys[None, :]
        pan[below] = (pan[below].astype(np.float32) * (1.0 - fill_a)
                      + fill_rgb * fill_a).astype(np.uint8)
        yy = np.clip(ys, 0, PAN_H - 1)
        pan[yy, xs_all] = (255, 255, 255)

        # finished composite (pan + waterfall); UI thread blits it
        self._ready = np.vstack([pan, self._wf_img])
        self._ready_ys = ys

    def _blit(self):
        """Main-thread only: convert finished arrays to PhotoImage + draw overlays."""
        arr = getattr(self, "_ready", None)
        if arr is None:
            return
        self.delete("all")
        if self._pil:
            self._photo = ImageTk.PhotoImage(Image.fromarray(arr))
            self.create_image(0, 0, image=self._photo, anchor="nw")
        self._draw_overlays()

    def _draw_overlays(self):
        """Thetis-style overlays: gold frequency labels top and bottom, gold dB
        labels on the left, dark axis strip, yellow TX crosshairs, red zero/tuning
        line and LightSkyBlue sub line."""
        lo = getattr(self, "_norm_lo", self.DB_BOT)
        hi = getattr(self, "_norm_hi", self.DB_TOP)
        label_colour = "#b8b800"
        # dB labels at the 10 dB grid lines (Thetis grid_text colour, dimmed)
        step = 10.0
        f = np.ceil(lo / step) * step
        while f < hi:
            gy = int(PAN_H - 1 - (f - lo) / max(1e-6, hi - lo) * (PAN_H - 1))
            if 14 <= gy <= PAN_H - 6:
                self.create_text(3, gy - 7, anchor="nw", text=f"{f:.0f}",
                                 fill=label_colour, font=("Segoe UI", 7))
            f += step
        # ---- P0: band edges from the client band table (normal-view parity) ----
        if self.center_hz and self.span:
            f_lo = self.center_hz - self.span / 2.0
            f_hi = self.center_hz + self.span / 2.0
            for bname, (mlo, mhi) in BAND_RANGES.items():
                blo, bhi = mlo * 1e6, mhi * 1e6
                if bhi < f_lo or blo > f_hi:
                    continue
                for edge in (blo, bhi):
                    if f_lo <= edge <= f_hi:
                        ex = self.f2x(edge)
                        self.create_line(ex, 0, ex, PAN_H, fill="#c79a00",
                                         dash=(2, 3), width=1, tags=("bandedge",))
                if f_lo <= blo <= f_hi:
                    bx = self.f2x(blo)
                    self.create_text(min(max(bx + 3, 2), CANVAS_W - 44), 18,
                                     text=bname, anchor="nw", fill="#d8b000",
                                     font=("Segoe UI", 7, "bold"), tags=("bandedge",))
        # ---- X axis strip between graph and waterfall (dark, gold text) ----
        axis_y = PAN_H
        self.create_rectangle(0, axis_y, CANVAS_W, axis_y + 18,
                              fill="#021a28", outline="")
        self.create_line(0, axis_y, CANVAS_W, axis_y, fill="#000000")
        self.create_line(0, axis_y + 18, CANVAS_W, axis_y + 18, fill="#000000")
        px_per_hz = CANVAS_W / max(1.0, self.span)
        cand = [100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000]
        lstep = next((c for c in cand if c * px_per_hz >= 60), 100000)
        if self.center_hz:
            f0 = self.center_hz - self.span / 2
            f1 = self.center_hz + self.span / 2
            tick = max(1, lstep // 5)
            start = int(np.floor(f0 / tick)) * tick
            tt = start
            while tt <= f1:
                x = self.f2x(tt)
                if 0 <= x <= CANVAS_W:
                    major = (tt % lstep == 0)
                    mid = (not major and tt % (lstep // 2) == 0)
                    ln = 8 if major else (5 if mid else 3)
                    self.create_line(x, axis_y + 18 - ln, x, axis_y + 18,
                                     fill=label_colour)
                    if major and 12 <= x <= CANVAS_W - 12:
                        # Thetis shifts the displayed scale by CWPitch in CW
                        # modes (getCWSideToneShift), so the signal you hear is
                        # labelled at the dial frequency. Below 1 kHz tick
                        # spacing, print decimals instead of rounding every
                        # tick to the same whole kHz.
                        label_hz = tt + self.cw_shift_hz
                        if lstep >= 1000:
                            lab = str(int(round(label_hz / 1000.0)))
                        else:
                            lab = f"{label_hz / 1000.0:.3f}"
                        self.create_text(x, axis_y + 2, text=lab,
                                         fill=label_colour,
                                         font=("Segoe UI", 8))
                        # Thetis repeats the scale at the top of the spectrum
                        self.create_text(x, 2, text=lab,
                                         fill=label_colour,
                                         font=("Segoe UI", 8), anchor="n")
                tt += tick
            cx = self.f2x(self.center_hz)
            if 0 <= cx <= CANVAS_W:
                self.create_line(cx, axis_y, cx, axis_y + 12,
                                 fill=label_colour, width=3)
        # ---- TX window: two yellow crosshairs (Thetis TX filter lines) ----
        if self.center_hz:
            try:
                tx = self.tx_window_fn() if self.tx_window_fn else None
            except Exception:
                tx = None
            if tx:
                tx_hz, tx_lo, tx_hi = tx
                for edge in (tx_hz + tx_lo, tx_hz + tx_hi):
                    x = self.f2x(edge)
                    if 0 <= x <= CANVAS_W:
                        self.create_line(x, 0, x, PAN_H, fill="#ffff00", width=2)
        # ---- zero/tuning lines: red main, LightSkyBlue sub ----
        if self.center_hz:
            if self.sub_hz:
                xs = self.f2x(self.sub_hz)
                if 0 <= xs <= CANVAS_W:
                    self.create_line(xs, 0, xs, PAN_H + WF_H,
                                     fill="#87cefa", width=2)
            # The red line is the VFO/dial crosshair, NOT the CW pitch/zero
            # point: in CWL the passband is below the dial, in CWU above it, so
            # the dial line sits OUTSIDE the CW filter window (Thetis normal
            # window parity). The shifted grid still labels the heard signal at
            # the dial frequency.
            x = self.f2x(self.vfo_hz)
            if 0 <= x <= CANVAS_W:
                self.create_line(x, 0, x, PAN_H + WF_H,
                                 fill="#ff0000", width=1)
                self.create_line(x, PAN_H + 18, x, PAN_H + WF_H,
                                 fill="#ff4040", width=1)
        # ---- Thetis filter edges + click-tune long cursor ----
        self._draw_filter_edges()
        # ---- H2: RX window tags (Thetis uses the same small green RX tag; the
        # TX tag is a Thetis normal/full-window feature and is not drawn here) ----
        try:
            _rtags = self.rx_tag_fn() if self.rx_tag_fn else []
        except Exception:
            _rtags = []
        for _rhz, _rfilt, _rlabel in _rtags:
            try:
                _rx1 = self.f2x(_rhz + _rfilt[0])
                _rx2 = self.f2x(_rhz + _rfilt[1])
                _rl, _rr = min(_rx1, _rx2), max(_rx1, _rx2)
                if _rr < 0 or _rl > CANVAS_W:
                    continue
                _rx = (max(0.0, _rl) + min(float(CANVAS_W), _rr)) / 2.0
                self.create_text(_rx, 8, text=_rlabel, anchor="n", fill="#137a35",
                                 font=("Segoe UI", 7, "bold"))
            except Exception:
                pass
        self._draw_ct_crosshair()


# ================================================================ app

def smeter_units(dbm):
    """Thetis's own dBm to S-unit mapping, Common.SMeterFromDBM.

    S9 spans -96 to -90 dBm, S9+20 spans -76 to -66, and each S-unit below S9 is
    6 dB, so S1 is -144 to -138 and S0 is -144 and below. Mirrored exactly so the
    two applications label the same signal the same way.
    """
    if dbm is None:
        return "idle"
    if dbm <= -144.0:
        return "S0"
    if dbm <= -138.0:
        return "S1"
    for n in range(2, 10):
        lo = -144.0 + (n - 1) * 6.0
        if dbm <= lo + 6.0:
            return f"S{n}"
    if dbm <= -86.0:
        return "S9+5"
    if dbm <= -80.0:
        return "S9+10"
    if dbm <= -76.0:
        return "S9+15"
    if dbm <= -66.0:
        return "S9+20"
    if dbm <= -56.0:
        return "S9+30"
    if dbm <= -46.0:
        return "S9+40"
    return "S9+50"


class Smeter(tk.Canvas):
    """Analog S-meter in Thetis's units, one instance per DSP channel.

    Thetis meters every DSP channel separately (WDSP RXA_S_PK / RXA_S_AV), so VFO
    A and the sub each get their own bar and show the same numbers Thetis shows.
    The scale is Thetis's: the bar runs from -147 dBm at the left to -43 dBm at
    the right, S9 sits at -93 dBm and one S-unit is 6 dB.
    """

    DB_FLOOR = -147.0        # left end, S0 and below
    DB_CEIL = -43.0          # right end, S9+50
    S9_DBM = -93.0
    P20_DBM = -69.0          # Thetis S9+20

    def __init__(self, master, width=330, height=56, label="S", readout_w=118):
        super().__init__(master, width=width + readout_w, height=height, bg=C["panel"],
                         highlightthickness=0)
        self._x0, self._x1, self._y = 8, width - 8, 24
        self._label = label
        self._peak_db = None
        self._s9 = self.f2x(self.S9_DBM)
        self._p20 = self.f2x(self.P20_DBM)

        def _blend(rgb, a):
            w = (0xa8, 0xd8, 0xea)                      # water tint #a8d8ea
            return "#%02x%02x%02x" % tuple(int(c * (1.0 - a) + w[i] * a)
                                           for i, c in enumerate(rgb))

        y = self._y
        self.create_rectangle(self._x0, y - 11, self._s9, y, fill="#3fa34d", outline="")
        self.create_rectangle(self._s9, y - 11, self._p20, y, fill="#e0a63a", outline="")
        self.create_rectangle(self._p20, y - 11, self._x1, y, fill="#c0392b", outline="")
        self.create_rectangle(self._x0, y - 11, self._x1, y, fill="", outline="#8a8a8a")
        self._fill_g = self.create_rectangle(self._x0, y - 11, self._x0, y,
                                            fill=_blend((0x3f, 0xa3, 0x4d), 0.5), outline="")
        self._fill_a = self.create_rectangle(self._x0, y - 11, self._x0, y,
                                            fill=_blend((0xe0, 0xa6, 0x3a), 0.5), outline="")
        self._fill_r = self.create_rectangle(self._x0, y - 11, self._x0, y,
                                            fill=_blend((0xc0, 0x39, 0x2b), 0.5), outline="")
        self._needle = self.create_line(self._x0, y - 11, self._x0, y,
                                        fill="#1a1f29", width=2)
        self._peak = self.create_line(self._x0, y - 11, self._x0, y,
                                      fill="#ffffff", width=3)
        # S1..S9 at 6 dB steps, then the Thetis +10 and +20 marks
        for n in range(1, 10):
            x = self.f2x(-144.0 + n * 6.0)
            self.create_line(x, y - 11, x, y - 16, fill="#444444")
            self.create_text(x, y - 23, text=str(n), fill="#333333",
                             font=("Segoe UI", 8, "bold"))
        for dbm, lab in ((-79.0, "+10"), (-69.0, "+20")):
            x = self.f2x(dbm)
            self.create_line(x, y - 11, x, y - 16, fill="#444444")
            self.create_text(x, y - 23, text=lab, fill="#8a4a10",
                             font=("Segoe UI", 8, "bold"))
        self._lbl_item = self.create_text(self._x0 - 2, y - 18, text=label, fill="#444444",
                         font=("Segoe UI", 7, "bold"))
        # the numeric reading sits BESIDE the bar, level with it
        self._txt = self.create_text(self._x1 + 10, y, text="idle", anchor="w",
                                     fill=C["fg"], font=("Consolas", 12, "bold"))
    def set_label(self, label):
        """Receiver name on the bar (RX1, SubRX2, ...): follows the TRX/port."""
        self._label = label
        self.itemconfig(self._lbl_item, text=label)

    def f2x(self, dbm):
        frac = clamp((dbm - self.DB_FLOOR) / (self.DB_CEIL - self.DB_FLOOR), 0.0, 1.0)
        return self._x0 + frac * (self._x1 - self._x0)

    def set_level(self, dbm):
        """dbm = signal level in dBm, or None for idle (no measurement)."""
        if dbm is None:
            self._peak_db = None
            self.coords(self._needle, self._x0, self._y - 11, self._x0, self._y)
            self.coords(self._peak, self._x0, self._y - 11, self._x0, self._y)
            for fill in (self._fill_g, self._fill_a, self._fill_r):
                self.coords(fill, self._x0, self._y - 11, self._x0, self._y)
            self.itemconfig(self._txt, text=f"{self._label} idle" if self._label else "idle",
                            fill=C["dim"])
            return
        db = clamp(float(dbm), self.DB_FLOOR, 0.0)
        x = self.f2x(db)
        y_top, y_bot = self._y - 11, self._y
        # translucent "water" fill rises with the signal, zone colours show through
        xg = min(x, self._s9)
        self.coords(self._fill_g, self._x0, y_top, xg, y_bot)
        if x > self._s9:
            self.coords(self._fill_a, self._s9, y_top, min(x, self._p20), y_bot)
        else:
            self.coords(self._fill_a, self._s9, y_top, self._s9, y_bot)
        if x > self._p20:
            self.coords(self._fill_r, self._p20, y_top, x, y_bot)
        else:
            self.coords(self._fill_r, self._p20, y_top, self._p20, y_bot)
        self.coords(self._needle, x, y_top, x, y_bot)
        # peak hold: rises instantly, decays slowly
        pk = db if self._peak_db is None else max(db, self._peak_db - 0.4)
        self._peak_db = clamp(pk, self.DB_FLOOR, 0.0)
        px = self.f2x(self._peak_db)
        self.coords(self._peak, px, y_top, px, y_bot)
        self.itemconfig(self._txt, text=f"{smeter_units(db)}  {db:.0f} dBm",
                        fill=C["fg"])


class MiniTCI(tk.Tk):
    # H1: MiniTCI's AGC names <-> Thetis TCI agc_mode tokens. These mirror
    # TCIServer's agcModeToTciMode/tciModeToAgcMode EXACTLY (FIXD = "off",
    # MED = "normal") - they are the contract for the bi-directional sync.
    AGC_MODES_TCI = {"Fixed": "off", "Long": "long", "Slow": "slow",
                     "Med": "normal", "Fast": "fast", "Custom": "custom"}
    AGC_MODES_FROM_TCI = {"off": "Fixed", "fixd": "Fixed", "fixed": "Fixed",
                          "long": "Long", "slow": "Slow",
                          "normal": "Med", "med": "Med", "medium": "Med",
                          "fast": "Fast", "custom": "Custom"}

    def __init__(self):
        super().__init__()
        self.title("MiniTCI — simplified Thetis radio")
        self.configure(bg="#cfd4dd")
        self.resizable(False, False)   # fixed-size transceiver panel

        self.client = None
        self.connected = False
        self.ptt = False
        self.freq_hz = 14_074_000
        self.mode = "USB"
        # Branch H1: VFO B / subrx state
        self.sub_hz = 0                    # set at connect: A + 2 kHz (band-correct)
        self.sub_mode = "USB"
        self.sub_filt = (150, 2800)
        self.sub_enabled = False
        self.rx2_enabled = None           # console RX2 state (banner / rx_enable echo)
        self._sub_awaiting_read = False   # a vfoasub: read is in flight
        self.split = False
        self.tx_vfo = "A"                # which VFO the TX checkbox shows
        self.rx_noise = {"nr": False, "anf": False, "nb": False, "bin": False}
        self.sub_noise = {"nr": False, "anf": False, "snb": False, "bin": False}
        self.rx_nr_mode = 0          # 0 off, 1..4 = NR1..NR4 (Thetis cycle)
        self.sub_nr_mode = 0
        self.noise_btns = {}
        self.audio_sel = "main"          # main | sub | both
        self._agc_busy = False            # H1: guard against echo loops
        self._agc_gain_busy = False
        self._mode_busy = False           # H1: modulation echo guard
        self._submode_busy = False        # SubVFOA mode echo guard
        self._sub_agc_busy = False        # SubVFOA AGC echo guards
        self._sub_agc_gain_busy = False
        self._sub_place = 1000            # place under the pointer, sub readout
        self.ddc_center_hz = self.freq_hz  # hardware centre frequency (DDS)
        self.volume = 0.25
        self.mic_gain = 1.0            # client-side unity; Thetis applies the mic gain
        self.dexp_threshold = -40      # console gate threshold we keep untouched
        self._vox_keyed = False        # VOX owns the current transmission
        self._vox_above_at = 0.0
        self.smeter = -140.0
        self.rx_meter_levels = {}      # DSP channel -> dBm, from rx_channel_sensors
        self.tx_mic_dbm = None         # Thetis's own microphone reading, TX only
        self.tx_tail_s = 0.35
        self.tuning = False
        self.tune_active = False      # Thetis's TUN state
        self._key_false_since = None  # when the server last reported RX while keyed
        self._key_requested = False   # local intent: we asked the server to key
        self.tune_phase = 0.0
        self.tune_sample_pos = 0
        self.tune_amp = TUNE_TONE_AMP
        self.tune_drive_pct = 30      # console transmit power during Tune
        self.mic_stream = None
        self.tx_audio_q = collections.deque(maxlen=64)
        self.chrono_reqs = collections.deque()
        self.chrono_lock = threading.Lock()
        self.mic_lock = threading.Lock()
        self.mic_blocks = 0            # mic callbacks since PTT
        self.tx_underruns = 0          # chronos answered without enough mic data
        self._tx_audio_sent = 0
        self._tx_prefilled = False     # mic prebuffer reached for this transmission
        self.mic_rate = None           # rate the mic device really opened at
        self.tx_pos = 0
        self._iq_acc_bytes = bytearray()
        self._iq_new_bytes = 0
        self._iq_fft_samples = 8192     # adaptive: 8192 .. 131072
        self._iq_hop_samples = 4096     # new samples between FFT updates
        self._span_pct = 100.0          # 0 = minimum span, 100 = full rate
        self._pan_offset_hz = 0.0       # display centre offset from the DDC centre
        self._tci_dds_raw_hz = 0.0      # last dds value as sent over TCI
        self._tci_dds_actual_hz = 0.0   # physical DDC centre after CW-pitch removal
        self.tx_filter_raw = (100.0, 2900.0)  # TCI sends abs(low), abs(high)
        # P0: capability model. Default full TCI so pre-existing test harnesses
        # and local editing behave as the 50001 server; toggle_conn sets the real
        # port class (50001 vs headless) at connect time.
        self._is_full_tci = True

        # ---- P0: normal-window parity state ----
        self.rx_af_db = 0.0                # rx_volume channel 0 (dB)
        self.mute_on = False
        self.sql_on = False
        self.sql_level = -80
        self.rit_on = False
        self.rit_hz = 0
        self.xit_on = False
        self.xit_hz = 0
        self.rx_preamp_att = 0             # 0 = preamp on, -10..-50 = attenuation
        self.rx_step_att_on = False
        self.rx_step_att = 0
        self.rx_apf_on = False
        self.rx_nf_on = False
        self.vfo_lock_on = False
        self.vfo_sync_on = False
        self.server_band = ""
        self._band_busy = False
        self.tx_filter_entries = (100.0, 2900.0)
        self.tx_profiles = []
        self.tx_profile = ""
        self.mon_on = False
        self.mon_db = -20.0
        self.tx_rms_w = 0.0
        self.tx_peak_w = 0.0
        self.tx_swr = 1.0
        # P2: TX VFO selection (the normal view's four TX ticks) and the
        # authoritative TX frequency read back from the server.
        self.tx_source_family = 0          # 0 = A side, 1 = B side
        self.tx_source_sub = False         # True = sub VFO tick
        self.tx_freq_hz = None             # last tx_frequency echo
        self.tx_band = ""                  # e.g. "40m" from tx_frequency_ex
        self._tx_freq_echo_hz = None
        self.rx_meter_avg = {}
        self.rx_meter_peak = {}
        self.tune_step_hz = 50
        self._preamp_busy = False
        self._txf_updating = False

        self.audio_blocks = collections.deque()
        self.audio_pos = 0
        self.out_stream = None
        self._iq_q = queue.Queue(maxsize=8)
        self.text_q = queue.Queue()
        self.iq_q = queue.Queue(maxsize=4)

        self._build_ui()
        self._bind_slider_wheel()
        self.logprint(f"--- MiniTCI session {time.strftime('%Y-%m-%d %H:%M:%S')} "
                      f"(local; the server's TCI log runs on UTC) ---")
        # size the window exactly to the widgets (no dead space)
        self.update_idletasks()
        self.geometry("")
        self._audio_reopen_requested = False
        self._audio_wd_last = 0.0
        self._last_audio_write_ok = 0.0
        self._audio_open_attempt = 0.0
        self._audio_reopen_log_at = 0.0
        self._spawned_server_pid = None
        self._server_starting = False
        self._server_ui_last = 0.0
        self._load_settings()
        self._open_output()
        self.after(50, self._poll_safe)
        self._bind_settings_autosave()
        self.protocol("WM_DELETE_WINDOW", self._on_app_close)

    # ---------------- settings persistence ----------------
    SETTINGS_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                                 "MiniTCI", "settings.json")

    def _settings_snapshot(self):
        return {
            "freq": self.freq_hz,
            "mode": self.mode_var.get(),
            "filt": [int(self.pan.filt[0]), int(self.pan.filt[1])] if getattr(self.pan, "filt", None) else None,
            "band": self.band_var.get(),
            "sub_hz": self.sub_hz,
            "sub_mode": self.sub_mode,
            "sub_filt": [self.sub_filt[0], self.sub_filt[1]],
            "sub_filtw": self.sub_filtw_var.get(),
            "sub_agc_mode": self.sub_agc_var.get(),
            "sub_agc_gain": self.sub_agc_gain_var.get(),
            "balance": self.bal_var.get(),
            "sub_enabled": self.sub_enabled,
            "split": self.split,
            "audio_sel": self.audio_sel,
            "volume": self.vol_var.get(),
            "mic_gain": 1.0,          # client-side gain fixed; Thetis applies the mic gain
            "agc_mode": self.agc_var.get(),
            "agc_gain": self.agc_gain_var.get(),
            "y_zero": self.yzero_var.get(),
            "y_scale": self.yscale_var.get(),
            "span_pct": getattr(self, "_span_pct", 100.0),
            "pan_offset": getattr(self, "_pan_offset_hz", 0.0),
            "wf_gain": self.wf_gain_var.get(),
            "ctun": self.ctun_var.get(),
            "txdsp": {k: int(round(float(v["var"].get()))) for k, v in self.txdsp.items()},
            "dexp_on": bool(self.dexp_on),
            "tx_tail_ms": int(self.tx_tail_s * 1000),
            "tune_drive": int(self.tune_drive_pct),
            "out_dev": self.out_dev_var.get(),
            "in_dev": self.in_dev_var.get(),
            "host": getattr(self, "host_var", None).get() if hasattr(self, "host_var") else None,
            "band_stacks": getattr(self, "_band_stacks", {}),
            "scenes": getattr(self, "_scenes", {}),
            "rx_af_db": float(getattr(self, "rx_af_db", 0.0)),
            "mute": bool(getattr(self, "mute_on", False)),
            "sql": [bool(getattr(self, "sql_on", False)), int(getattr(self, "sql_level", -80))],
            "rit": [bool(getattr(self, "rit_on", False)), int(getattr(self, "rit_hz", 0))],
            "xit": [bool(getattr(self, "xit_on", False)), int(getattr(self, "xit_hz", 0))],
            "preamp_att": int(getattr(self, "rx_preamp_att", 0)),
            "step_att": [bool(getattr(self, "rx_step_att_on", False)), int(getattr(self, "rx_step_att", 0))],
            "apf_nf": [bool(getattr(self, "rx_apf_on", False)), bool(getattr(self, "rx_nf_on", False))],
            "vfo_lock": bool(getattr(self, "vfo_lock_on", False)),
            "vfo_sync": bool(getattr(self, "vfo_sync_on", False)),
            "mon": [bool(getattr(self, "mon_on", False)), float(getattr(self, "mon_db", -20.0))],
            "tune_step_hz": int(getattr(self, "tune_step_hz", 50)),
        }

    def _save_settings(self, *_):
        try:
            # keep the current band's stack fresh so returning to it later works
            self._band_stack_save()
        except Exception:
            pass
        try:
            os.makedirs(os.path.dirname(self.SETTINGS_PATH), exist_ok=True)
            with open(self.SETTINGS_PATH, "w") as f:
                json.dump(self._settings_snapshot(), f, indent=1)
        except OSError:
            pass

    def _load_settings(self):
        try:
            with open(self.SETTINGS_PATH) as f:
                s = json.load(f)
        except (OSError, ValueError):
            return
        try:
            if s.get("freq"):
                self.freq_hz = int(s["freq"])
                self._fmt_freq()
                self.pan.vfo_hz = self.freq_hz
                self.pan.center_hz = self.freq_hz
            for key, var in (("mode", self.mode_var), ("agc_mode", self.agc_var),
                             ("out_dev", self.out_dev_var), ("in_dev", self.in_dev_var)):
                if s.get(key):
                    val = s[key]
                    if key == "mode":
                        # migrate legacy names (NFM->FM); drop unknown modes
                        val = {"NFM": "FM"}.get(val, val)
                        if val not in MODES:
                            val = "USB"
                    elif key == "agc_mode":
                        # migrate OFF->Fixed (Thetis FIXD); drop unknown
                        val = {"OFF": "Fixed", "FIXED": "Fixed",
                               "MED": "Med", "FAST": "Fast",
                               "SLOW": "Slow", "LONG": "Long"}.get(val, val)
                        if val not in ("Fixed", "Long", "Slow", "Med", "Fast", "Custom"):
                            val = "Med"
                    var.set(val)
            for key, var in (("volume", self.vol_var),
                             ("agc_gain", self.agc_gain_var), ("y_zero", self.yzero_var),
                             ("y_scale", self.yscale_var), ("span_pct", self.span_var),
                             ("wf_gain", self.wf_gain_var)):
                if s.get(key) is not None:
                    var.set(float(s[key]))
            if s.get("span_pct") is not None:
                self._span_pct = float(s["span_pct"])
            if s.get("pan_offset") is not None:
                self._pan_offset_hz = float(s["pan_offset"])
            # span/pan are applied once the server publishes its IQ rate, so the
            # saved absolute pan offset is not clamped against a fallback rate
            # agc_auto checkbox removed (AGC state = mode dropdown)
            if s.get("ctun") is not None:
                self.ctun_var.set(bool(s["ctun"]))
            if s.get("dexp_on") is not None:
                self._dexp_set(bool(s["dexp_on"]))
            for key, val in (s.get("txdsp") or {}).items():
                if key in getattr(self, "txdsp", {}):
                    try:
                        self._txdsp_set(key, int(val))
                    except (ValueError, TypeError):
                        pass
            if s.get("tune_drive") is not None:
                self._apply_tune_drive(int(s["tune_drive"]))
            if s.get("tx_tail_ms") is not None:
                self.tx_tail_s = max(0.0, min(10.0, float(s["tx_tail_ms"]) / 1000.0))
                self.txtail_var.set(int(self.tx_tail_s * 1000))
            if s.get("host") and hasattr(self, "host_var"):
                self.host_var.set(s["host"])
            # Branch H1 restore
            if s.get("sub_hz"):
                self.sub_hz = int(s["sub_hz"])
            if s.get("sub_mode"):
                self.sub_mode = s["sub_mode"]
                self.submode_var.set(self.sub_mode)
            if s.get("sub_filt"):
                fl, fh = int(s["sub_filt"][0]), int(s["sub_filt"][1])
                if fh - fl >= 200 and fh > 0:      # sanity: ignore stale half-width values
                    self.sub_filt = (fl, fh)
            if s.get("balance") is not None:
                self.bal_var.set(float(s["balance"]))
            if s.get("filt"):
                try:
                    fl, fh = int(s["filt"][0]), int(s["filt"][1])
                    if fh - fl >= 200:
                        self.pan.filt = (float(fl), float(fh))
                        self._filter_entries_set(self.pan.filt)
                except (ValueError, TypeError, IndexError):
                    pass
            # H1: DRM and SPEC have FIXED filters (set by Thetis SetRX1Mode).
            # A persisted edge pair for them is always stale - it was written by
            # an older build with different defaults (a file carrying DRM
            # 7000..10000 restored +10000 and the user saw the wrong DRM window).
            # Force the mode's definition instead of trusting the file.
            try:
                fixed = _thetis_filter(self.mode_var.get(), 4)
                if self.mode_var.get() == "DRM" or fixed is None:
                    self.pan.filt = fixed if fixed is not None else (-48000.0, 48000.0)
                    self._filter_entries_set(self.pan.filt)
                    self._sync_filtw_slider(self.pan.filt)
            except (ValueError, TypeError, AttributeError):
                pass
            if s.get("sub_agc_mode"):
                val = {"OFF": "Fixed", "FIXED": "Fixed", "MED": "Med", "FAST": "Fast",
                       "SLOW": "Slow", "LONG": "Long"}.get(str(s["sub_agc_mode"]).upper(),
                                                           s["sub_agc_mode"])
                if val in AGC_UI_NAMES:
                    self._sub_agc_busy = True
                    try:
                        self.sub_agc_var.set(val)
                    finally:
                        self._sub_agc_busy = False
            if s.get("sub_agc_gain") is not None:
                self.sub_agc_gain_var.set(float(s["sub_agc_gain"]))
                self._update_sub_agc_gain_label()
            # ---- P0 extras restore (the server query on connect is authoritative) ----
            try:
                if s.get("rx_af_db") is not None:
                    self.rx_af_db = max(-60.0, min(0.0, float(s["rx_af_db"])))
                    self.rx_af_var.set(self.rx_af_db)
                    self._update_rx_af_label()
                if s.get("mute") is not None:
                    self._set_mute(bool(s["mute"]))
                if isinstance(s.get("sql"), (list, tuple)) and len(s["sql"]) >= 2:
                    self.sql_on = bool(s["sql"][0])
                    self.sql_var.set(self.sql_on)
                    self.sql_level = max(-140, min(0, int(s["sql"][1])))
                    self.sql_level_var.set(self.sql_level)
                    self._update_sql_label()
                if isinstance(s.get("rit"), (list, tuple)) and len(s["rit"]) >= 2:
                    self.rit_on = bool(s["rit"][0])
                    self.rit_var.set(self.rit_on)
                    self.rit_hz = int(s["rit"][1])
                    self._set_rit_entry()
                if isinstance(s.get("xit"), (list, tuple)) and len(s["xit"]) >= 2:
                    self.xit_on = bool(s["xit"][0])
                    self.xit_var.set(self.xit_on)
                    self.xit_hz = int(s["xit"][1])
                    self._set_xit_entry()
                if s.get("preamp_att") is not None:
                    self.rx_preamp_att = min([0, -10, -20, -30, -40, -50],
                                             key=lambda a: abs(a - int(s["preamp_att"])))
                    self._preamp_busy = True
                    try:
                        self.preamp_var.set(str(self.rx_preamp_att))
                    finally:
                        self._preamp_busy = False
                if isinstance(s.get("step_att"), (list, tuple)) and len(s["step_att"]) >= 2:
                    self.rx_step_att_on = bool(s["step_att"][0])
                    self.step_att_var.set(self.rx_step_att_on)
                    self.rx_step_att = max(0, min(31, int(s["step_att"][1])))
                    self._set_step_att_entry()
                if isinstance(s.get("apf_nf"), (list, tuple)) and len(s["apf_nf"]) >= 2:
                    self.rx_apf_on = bool(s["apf_nf"][0])
                    self.rx_nf_on = bool(s["apf_nf"][1])
                    self._paint_toggle_btn(self.apf_btn, self.rx_apf_on)
                    self._paint_toggle_btn(self.nf_btn, self.rx_nf_on)
                if s.get("vfo_lock") is not None:
                    self.vfo_lock_on = bool(s["vfo_lock"])
                    self._paint_toggle_btn(self.vfo_lock_btn, self.vfo_lock_on)
                if s.get("vfo_sync") is not None:
                    self.vfo_sync_on = bool(s["vfo_sync"])
                    self._paint_toggle_btn(self.vfo_sync_btn, self.vfo_sync_on)
                if isinstance(s.get("mon"), (list, tuple)) and len(s["mon"]) >= 2:
                    self.mon_on = bool(s["mon"][0])
                    self.mon_var.set(self.mon_on)
                    self.mon_db = max(-60.0, min(0.0, float(s["mon"][1])))
                    self.mon_vol_var.set(self.mon_db)
                    self._update_mon_label()
                if s.get("tune_step_hz") is not None:
                    self.tune_step_hz = max(1, int(s["tune_step_hz"]))
                    self.tune_step_var.set(str(self.tune_step_hz))
            except (ValueError, TypeError, tk.TclError):
                pass
            # the sub's passband: edges are the truth, the slider follows
            self._sub_filter_entries_set(self.sub_filt)
            self._sub_sync_filtw_slider(self.sub_filt)
            self.pan.sub_filt = self.sub_filt
            if s.get("sub_enabled") is not None:
                self.sub_enabled = bool(s["sub_enabled"])
            if s.get("split") is not None:
                self.split = bool(s["split"])
            if s.get("audio_sel"):
                self.audio_sel = s["audio_sel"].lower()
                try:
                    self.audiosel_var.set(self.audio_sel.capitalize())
                except (tk.TclError, AttributeError):
                    pass
            self._band_stacks = s.get("band_stacks") or {}
            self._sanitize_band_stacks()      # heal stacks poisoned by old builds
            self._scenes = s.get("scenes") or {}
            self._scenes_loaded = True
            for idx in range(4):
                if str(idx) in self._scenes:
                    self.scene_btns[idx].config(text=self._scenes[str(idx)].get("name", f"Scene {idx+1}"))
            # align the band selector with the restored frequency (the freq is
            # the source of truth; the band dropdown must not lie)
            band_from_freq = self._band_for_freq(self.freq_hz)
            if band_from_freq:
                self._loading = True
                try:
                    self.band_var.set(band_from_freq)
                finally:
                    self._loading = False
                self._band_stack_current = band_from_freq
            self._sub_refresh_ui()
        except (KeyError, ValueError, tk.TclError):
            pass

    def _bind_slider_wheel(self):
        """Bind mouse wheel to every ttk.Scale: wheel up = increase, down =
        decrease. Default step is 2% of range (Shift = fine 0.5%); sliders can
        pass an explicit step/fine step and an on_change callback.

        IMPORTANT: setting a ttk.Scale's variable does NOT fire its -command,
        so a wheel move would only move the knob and never reach the radio.
        The handler therefore invokes on_change explicitly."""
        def wheel(scale, var, lo, hi, on_change=None, step=None, fine=None):
            def handler(e):
                if scale.instate(["disabled"]):
                    return "break"          # disabled (mode-dependent) = inert
                rng = hi - lo
                if (e.state & 0x0001) and fine is not None:
                    st = fine
                elif step is not None:
                    st = step
                else:
                    st = rng * (0.005 if (e.state & 0x0001) else 0.02)
                d = st if getattr(e, "delta", 120) > 0 else -st
                newv = min(hi, max(lo, var.get() + d))
                if newv == var.get():
                    return "break"
                var.set(newv)
                if on_change is not None:
                    on_change(newv)
                return "break"
            scale.bind("<MouseWheel>", handler)
            scale.bind("<Button-4>", handler)
            scale.bind("<Button-5>", handler)
        for scale, var, lo, hi, cb, step, fine in (
                (self.vol_scale if hasattr(self, "vol_scale") else None,
                 self.vol_var, 0, 100, None, None, None),

                (self.agc_gain_scale, self.agc_gain_var, -20, 120,
                 self._agc_gain_changed, 1.0, 1.0),
                (getattr(self, "filtw_scale", None), self.filtw_var, 10, 20000,
                 self._filtw_changed, 100.0, 10.0),      # fine tuning in Hz
                (getattr(self, "sub_filtw_scale", None), self.sub_filtw_var, 10, 20000,
                 self._sub_filtw_changed, 100.0, 10.0),  # SubVFOA, same steps
                (getattr(self, "sub_agc_gain_scale", None), self.sub_agc_gain_var,
                 -20, 120, self._sub_agc_gain_changed, 1.0, 1.0),
                (self.yzero_scale if hasattr(self, "yzero_scale") else None,
                 self.yzero_var, -40, 40, None, None, None),
                (self.yscale_scale if hasattr(self, "yscale_scale") else None,
                 self.yscale_var, 20, 90, None, None, None),
                (self.span_scale if hasattr(self, "span_scale") else None,
                 self.span_var, 0, 100, None, None, None),
                (self.pan_scale if hasattr(self, "pan_scale") else None,
                 self.pan_view_var, 0, 100, None, None, None),
                (self.wf_scale if hasattr(self, "wf_scale") else None,
                 self.wf_gain_var, 0, 100, None, None, None),
                (getattr(self, "rx_af_scale", None), self.rx_af_var, -60, 0,
                 self._rx_af_changed, 0.5, 0.1),
                (getattr(self, "sql_scale", None), self.sql_level_var, -140, 0,
                 self._sql_level_changed, 1.0, 1.0),
                (getattr(self, "mon_scale", None), self.mon_vol_var, -60, 0,
                 self._mon_volume_changed, 0.5, 0.1)):
            if scale is not None:
                wheel(scale, var, lo, hi, cb, step, fine)
        # TX DSP sliders: wheel = 1 dB, and the value is sent immediately
        for key, d in getattr(self, "txdsp", {}).items():
            def mk(k):
                def handler(e):
                    if d["scale"].instate(["disabled"]):
                        return "break"
                    self._txdsp_wheel(k, getattr(e, "delta", 120))
                    return "break"
                return handler
            h = mk(key)
            d["scale"].bind("<MouseWheel>", h)
            d["scale"].bind("<Button-4>", h)
            d["scale"].bind("<Button-5>", h)

    def _bind_settings_autosave(self):
        # save on every user-visible change (traces already registered for vars;
        # add a global save on mouse release / focus out via periodic snapshot)
        def poll_save():
            try:
                snap = self._settings_snapshot()
            except Exception:
                snap = None
            if snap != getattr(self, "_last_snap", None):
                self._last_snap = snap
                self._save_settings()
            self.after(1500, poll_save)
        self.after(1500, poll_save)

    # ---------------- build UI ----------------
    # ---------------- build UI ----------------
    # Grouping approved by the user: one titled section per owner.
    #   1 GENERAL   connection, audio routing, link state
    #   2 DISPLAY   panafall and its adjust sliders, shared by both receivers
    #   3 VFO A     RX1, reception
    #   4 SubVFOA   SubRX1, same presentation as VFO A, its own DSP chain
    #   5 TX        transmission only
    #   6 LOG       status
    def _section(self, parent, title, expand=False, side=None):
        f = ttk.LabelFrame(parent, text=title, style="Sec.TLabelframe")
        f.pack(fill="both" if expand else "x", expand=expand, side=side,
               padx=8, pady=(3, 1), anchor="n")
        return f

    def _row(self, parent, top=3):
        r = ttk.Frame(parent)
        r.pack(fill="x", padx=6, pady=(top, 0))
        return r

    def _build_ui(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("TFrame", background=C["panel"])
        s.configure("TLabel", background=C["panel"], foreground=C["fg"])
        s.configure("TButton", background="#dfe3ea", foreground="#111111")
        s.configure("TCombobox", fieldbackground="#ffffff", background=C["panel"],
                    foreground="#000000", arrowcolor="#1a1f29")
        s.configure("TCombobox.Listbox", fieldbackground="#ffffff",
                    background="#ffffff", foreground="#111111")
        s.configure("Sec.TLabelframe", background=C["panel"], borderwidth=1,
                    relief="solid")
        s.configure("Sec.TLabelframe.Label", background=C["panel"],
                    foreground="#3a4254", font=("Segoe UI", 9, "bold"))
        self.option_add("*TCombobox*Listbox.background", "#ffffff")
        self.option_add("*TCombobox*Listbox.foreground", "#111111")
        self.option_add("*TCombobox*Listbox.selectBackground", "#cce4ff")
        self.option_add("*TCombobox*Listbox.selectForeground", "#000000")
        s.map("TButton", background=[("active", "#c8cfda")])
        # Radio power: a ttk button like its neighbours, with the state carried by
        # the colour (green = on) rather than by a longer caption, which clipped.
        s.map("PowerOff.TButton", background=[("active", "#c8cfda")])

        # ========================= 1 GENERAL =========================
        # Connection and audio routing: the only controls that act on the
        # program rather than on one receiver or on the transmitter.
        self.sec_general = self._section(self, "1 · GENERAL — CONNECTION")
        g1 = self._row(self.sec_general)
        ttk.Label(g1, text="Receiver:").pack(side="left")
        self.rx_var = tk.StringVar(value="50001 (full TCI)")

        # H2: 50002 is NOT the console's RX2. It is a headless front-end with its
        # own state that happens to share RX2's DDC/WDSP channel; the console's own
        # RX2 is reached through 50001 TRX 1. Say so in the label.
        def _port_label(p):
            if p == 50001:
                return "50001 (full TCI)"
            if p == 50002:
                return "50002 (RX2 headless)"
            return f"{p} (RX{p - 50000})"

        ttk.Combobox(g1, textvariable=self.rx_var, width=15, state="readonly",
                     values=[_port_label(p) for p in range(PORT_MIN, PORT_MAX + 1)]
                     ).pack(side="left", padx=(4, 8))
        # TCI TRX selector: 50001 carries two audio streams (TRX 0 = RX1 / VFO A,
        # TRX 1 = RX2 / VFO B). Ports 50002-50008 carry one receiver, always TRX 0.
        self._trx_idx = 0
        # Radio power (TCI start/stop). A headless Thetis comes up with the radio
        # OFF, so switching it on from here is how a session begins.
        self.power_on = False
        # station blocks (OM2000A+ / MFJ998R): facts come from the TCI server, which
        # drives the console's own code - this client never talks to them directly
        self.amp = {"link": 0, "known": 0, "operate": 0, "pa": 0, "autotune": 0,
                    "heating": 0, "cooling": 0, "ptt": 0, "fault": 0}
        self.mfj = {"link": 0, "relay": 0, "actual": 0, "cycle": 0, "pttin": 0, "deb": 0}
        ttk.Label(g1, text="TRX:", padding=(4, 0, 2, 0)).pack(side="left")
        self.trx_var = tk.StringVar(value="TRX 0")
        self.trx_box = ttk.Combobox(g1, textvariable=self.trx_var, width=6, state="readonly",
                                    values=["TRX 0", "TRX 1"])
        self.trx_box.pack(side="left", padx=(2, 18))
        self.trx_var.trace_add("write", self._trx_changed)
        self.rx_var.trace_add("write", self._port_changed)
        self.conn_btn = ttk.Button(g1, text="Connect", width=11, command=self.toggle_conn)
        self.conn_btn.pack(side="left")
        # H2: the TCI server lifecycle is its OWN control. Connect/Disconnect only
        # own the websocket, so switching receiver ports does not restart the
        # radio - start the server once, then move between slices freely.
        self.server_start_btn = ttk.Button(g1, text="Start server", width=12,
                                           command=self._start_server_clicked)
        self.server_start_btn.pack(side="left", padx=(10, 0))
        self.server_stop_btn = ttk.Button(g1, text="Stop server", width=12,
                                          command=self._stop_server_clicked)
        self.server_stop_btn.pack(side="left", padx=(4, 0))
        self.server_lbl = tk.Label(g1, text="server: ?", bg=C["panel"],
                                   fg=C["dim"], font=("Segoe UI", 9))
        self.server_lbl.pack(side="left", padx=(8, 0))
        ttk.Label(g1, text="Audio:", padding=(20, 0, 2, 0)).pack(side="left")
        self.audiosel_var = tk.StringVar(value="Main")
        ttk.Combobox(g1, textvariable=self.audiosel_var, width=6, state="readonly",
                     values=["Main", "Sub", "Both"]).pack(side="left")
        self.audiosel_var.trace_add("write", self._audiosel_changed)
        ttk.Label(g1, text="A<->B mix:", padding=(16, 0, 2, 0)).pack(side="left")
        self.bal_var = tk.DoubleVar(value=1.0)
        ttk.Scale(g1, from_=0.0, to=1.0, variable=self.bal_var, length=120,
                  command=self._bal_changed).pack(side="left", padx=2)
        self.state_lbl = tk.Label(g1, text="● disconnected", bg=C["panel"],
                                  fg=C["dim"], font=("Segoe UI", 9))
        self.state_lbl.pack(side="right", padx=(0, 6))

        # the sound devices and the output level belong to the program, not to a
        # receiver or to the transmitter
        g2 = self._row(self.sec_general)
        ttk.Label(g2, text="Volume:").pack(side="left", padx=(2, 0))
        self.vol_var = tk.DoubleVar(value=70)
        self.vol_scale = ttk.Scale(g2, from_=0, to=100, variable=self.vol_var, length=150,
                                   command=self._vol_changed)
        self.vol_scale.pack(side="left", padx=4)
        self.volume = 0.7 * 1.2
        self._out_devs = list_output_devices()
        self._in_devs = list_input_devices()
        ttk.Label(g2, text="Speaker:", padding=(14, 0, 2, 0)).pack(side="left")
        self.out_dev_var = tk.StringVar(value="(system default)")
        out_names = ["(system default)"] + [n for _, n, _ in self._out_devs]
        ttk.Combobox(g2, textvariable=self.out_dev_var, width=24, state="readonly",
                     values=out_names).pack(side="left", padx=2)
        self.out_dev_var.trace_add("write", lambda *_: self._reopen_output())
        ttk.Label(g2, text="Mic device:", padding=(14, 0, 2, 0)).pack(side="left")
        self.in_dev_var = tk.StringVar(value="(system default)")
        in_names = ["(system default)"] + [n for _, n, _ in self._in_devs]
        ttk.Combobox(g2, textvariable=self.in_dev_var, width=28, state="readonly",
                     values=in_names).pack(side="left", padx=2)
        self.in_dev_var.trace_add("write", lambda *_: self._reopen_input())
        # the client does not scale the transmit audio itself: the microphone gain
        # is applied by Thetis, so one control has one meaning
        self.mic_gain = 1.0

        # Receiver-level controls: the band, where the DDC actually is, the SUB
        # switch and CTUN all belong to the connected receiver, not to a block.
        # With them moved out of the RXn block, RXn and SubRXn are identical.
        g3 = self._row(self.sec_general)
        ttk.Label(g3, text="Band:").pack(side="left", padx=(2, 0))
        self.band_var = tk.StringVar(value="20m")
        ttk.Combobox(g3, textvariable=self.band_var, width=5, state="readonly",
                     values=[b[0] for b in BANDS]).pack(side="left", padx=(3, 12))
        self.band_var.trace_add("write", self._band_changed)
        self.dds_lbl = tk.Label(g3, text="DDS 7.100.000", bg=C["panel"], fg="#7a4a9a",
                                font=("Consolas", 12, "bold"))
        self.dds_lbl.pack(side="left", padx=(2, 14))
        self.sub_btn = ttk.Button(g3, text="SUB off", width=8, command=self._sub_toggle)
        self.sub_btn.pack(side="left", padx=(0, 10))
        self.ctun_var = tk.BooleanVar(value=False)
        self.ctun_btn = ttk.Checkbutton(g3, text="CTUN", variable=self.ctun_var,
                                        command=self._ctun_toggled)
        self.ctun_btn.pack(side="left")


        # ========================= 2 DISPLAY =========================
        # The panafall draws both receivers, so it belongs to neither of them.
        self.sec_display = self._section(self, "2 · DISPLAY — SPECTRUM AND WATERFALL",
                                        expand=True)
        self.pan = PanFall(self.sec_display)
        self.pan.pack(fill="both", expand=True, padx=10, pady=4)
        self.pan.tx_window_fn = self._tx_window
        self.pan.rx_tag_fn = self._rx_window_tags
        self._ct_mode = 0          # Thetis ClickTuneMode: 0 off, 1 yellow, 2 blue
        self._ct_press = False
        self.pan.bind("<Button-1>", self._pan_click)
        self.pan.bind("<B1-Motion>", self._pan_drag)
        self.pan.bind("<ButtonRelease-1>", self._pan_release)
        self.pan.bind("<Button-3>", self._pan_right)
        self.pan.bind("<MouseWheel>", self._pan_wheel)
        self.pan.bind("<Button-4>", self._pan_wheel)   # linux wheel up
        self.pan.bind("<Button-5>", self._pan_wheel)   # linux wheel down
        self.pan.bind("<Motion>", self._pan_motion)
        self.pan.bind("<Leave>", self._pan_leave)
        self.pan.bind("<Double-Button-1>", self._pan_double)   # Branch H1/B7 peak-tune
        dz = self._row(self.sec_display, top=4)
        ttk.Label(dz, text="Y zero:").pack(side="left")
        self.yzero_var = tk.DoubleVar(value=0)
        self.yzero_scale = ttk.Scale(dz, from_=-40, to=40, variable=self.yzero_var,
                                     length=150, command=self._yzero_changed)
        self.yzero_scale.pack(side="left", padx=4)
        ttk.Label(dz, text="Y scale:", padding=(16, 0, 0, 0)).pack(side="left")
        self.yscale_var = tk.DoubleVar(value=42)
        self.yscale_scale = ttk.Scale(dz, from_=20, to=90, variable=self.yscale_var,
                                      length=150, command=self._yscale_changed)
        self.yscale_scale.pack(side="left", padx=4)
        ttk.Label(dz, text="WF intensity:", padding=(16, 0, 0, 0)).pack(side="left")
        self.wf_gain_var = tk.DoubleVar(value=50)
        self.wf_scale = ttk.Scale(dz, from_=0, to=100, variable=self.wf_gain_var,
                                  length=150, command=self._wf_gain_changed)
        self.wf_scale.pack(side="left", padx=4)

        # Thetis-style display window controls: Span (zoom), Pan (horizontal
        # shift inside the DDC band) and Center (re-centre on the RXn VFO).
        dz2 = self._row(self.sec_display, top=3)
        ttk.Label(dz2, text="Span:").pack(side="left", padx=(2, 2))
        self.span_var = tk.DoubleVar(value=100)
        self.span_scale = ttk.Scale(dz2, from_=0, to=100, variable=self.span_var,
                                    length=260, command=self._span_changed)
        self.span_scale.pack(side="left", padx=2)
        self.span_lbl = ttk.Label(dz2, text="192 kHz", width=10)
        self.span_lbl.pack(side="left", padx=(4, 12))
        ttk.Label(dz2, text="Pan:").pack(side="left", padx=(2, 2))
        self.pan_view_var = tk.DoubleVar(value=50)
        self.pan_scale = ttk.Scale(dz2, from_=0, to=100, variable=self.pan_view_var,
                                   length=200, command=self._pan_view_changed)
        self.pan_scale.pack(side="left", padx=2)
        self.pan_view_lbl = ttk.Label(dz2, text="centre", width=9)
        self.pan_view_lbl.pack(side="left", padx=(4, 6))
        ttk.Button(dz2, text="Center", width=8,
                   command=self._pan_center).pack(side="left", padx=(2, 0))
        self.ct_mode_lbl = tk.Label(dz2, text="click-tune: off", bg=C["panel"],
                                    fg=C["dim"], font=("Segoe UI", 8))
        self.ct_mode_lbl.pack(side="left", padx=(10, 0))
        self.ct_hline_var = tk.BooleanVar(value=False)
        self.ct_hline_chk = ttk.Checkbutton(dz2, text="H-line", variable=self.ct_hline_var,
                                            command=self._ct_hline_toggled)
        self.ct_hline_chk.pack(side="left", padx=(8, 0))
        ttk.Label(dz2, text="IQ:", padding=(10, 0, 2, 0)).pack(side="left")
        self.iq_rate_var = tk.StringVar(value=str(int(getattr(self.pan, "rate", 0) or 96000)))
        self.iq_rate_box = ttk.Combobox(dz2, textvariable=self.iq_rate_var, width=7,
                                        state="readonly",
                                        values=["48000", "96000", "192000", "384000"])
        self.iq_rate_box.pack(side="left")
        self.iq_rate_box.bind("<<ComboboxSelected>>", self._iq_rate_selected)
        self._row(self.sec_display, top=2)          # breathing space only

        # ---------------- two columns: receivers left, transmit right -------
        mid = ttk.Frame(self)
        mid.pack(fill="x", padx=0, pady=0)
        left = ttk.Frame(mid)
        left.pack(side="left", fill="both", expand=True, anchor="n")
        right = ttk.Frame(mid)
        right.pack(side="left", fill="both", anchor="n")

        # ========================= 3 VFO A =========================
        self.sec_vfoa = self._section(left, "3 · RX1 (reception)")
        a1 = self._row(self.sec_vfoa)
        # (band, DDS and CTUN live in section 1 - both receiver blocks stay identical)
        self.rx_tag_lbl = tk.Label(a1, text="", bg=C["panel"], fg="#137a35",
                                   font=("Segoe UI", 9, "bold"))
        self.rx_tag_lbl.pack(side="left", padx=(2, 2))
        self.lbl_rx3 = ttk.Label(a1, text="RX1", font=("Segoe UI", 9, "bold"))
        self.lbl_rx3.pack(side="left", padx=(2, 6))
        self.freq_lbl = tk.Label(a1, text="A 14.074.000", bg=C["panel"], fg=C["tune"],
                                 font=("Consolas", 24, "bold"))
        self.freq_lbl.pack(side="left", padx=(2, 12))
        # Thetis-style per-digit tuning: hover a digit and scroll to change that
        # place value (1 Hz .. 10 MHz). No step buttons.
        self._freq_place = 1000
        self._freq_digit_x = []
        self._freq_font = tkfont.Font(font=self.freq_lbl.cget("font"))
        self._bind_digit_wheel(self.freq_lbl, "A")
        ttk.Label(a1, text="Direct kHz:", padding=(14, 0, 2, 0)).pack(side="left")
        self.tune_entry = ttk.Entry(a1, width=10)
        self.tune_entry.pack(side="left")
        self.tune_entry.bind("<Return>", lambda e: self._tune_direct())
        ttk.Button(a1, text="Go", width=4, command=self._tune_direct).pack(side="left", padx=4)

        a2 = self._row(self.sec_vfoa)
        ttk.Label(a2, text="Mode:").pack(side="left")
        self.mode_var = tk.StringVar(value="USB")
        ttk.Combobox(a2, textvariable=self.mode_var, width=5, state="readonly",
                     values=MODES).pack(side="left")
        self.mode_var.trace_add("write", self._mode_changed)
        ttk.Label(a2, text="Filter:", padding=(12, 0, 2, 0)).pack(side="left")
        ttk.Label(a2, text="lo", padding=(2, 0, 2, 0)).pack(side="left")
        self.filt_low_entry = ttk.Entry(a2, width=7)
        self.filt_low_entry.pack(side="left", padx=1)
        self.filt_low_entry.bind("<Return>", self._filter_entries_applied)
        self.filt_low_entry.bind("<FocusOut>", self._filter_entries_applied)
        ttk.Label(a2, text="hi", padding=(6, 0, 2, 0)).pack(side="left")
        self.filt_high_entry = ttk.Entry(a2, width=7)
        self.filt_high_entry.pack(side="left", padx=1)
        self.filt_high_entry.bind("<Return>", self._filter_entries_applied)
        self.filt_high_entry.bind("<FocusOut>", self._filter_entries_applied)
        self.filtw_var = tk.DoubleVar(value=2900)
        self.filtw_scale = ttk.Scale(a2, from_=10, to=20000, variable=self.filtw_var,
                                     length=120, command=self._filtw_changed)
        self.filtw_scale.pack(side="left", padx=(6, 2))
        self.filtw_lbl = tk.Label(a2, text="2.9k", bg=C["panel"], fg=C["fg"],
                                  font=("Consolas", 9, "bold"), width=6)
        self.filtw_lbl.pack(side="left")
        ttk.Button(a2, text="Reset", width=6, command=self._filter_reset).pack(side="left", padx=(6, 0))
        self._filt_updating = False
        ttk.Label(a2, text="AGC:", padding=(14, 0, 2, 0)).pack(side="left")
        self.agc_var = tk.StringVar(value="Med")
        self.agc_box = ttk.Combobox(a2, textvariable=self.agc_var, width=8,
                                    state="readonly", values=AGC_UI_NAMES)
        self.agc_box.pack(side="left")
        self.agc_var.trace_add("write", self._agc_changed)
        ttk.Label(a2, text="Gain:", padding=(8, 0, 2, 0)).pack(side="left")
        self.agc_gain_lbl = tk.Label(a2, text="40", bg=C["panel"], fg=C["fg"],
                                     font=("Consolas", 9, "bold"), width=4)
        self.agc_gain_lbl.pack(side="left", padx=(0, 2))
        self.agc_gain_var = tk.DoubleVar(value=40)
        self.agc_gain_scale = ttk.Scale(a2, from_=-20, to=120, variable=self.agc_gain_var,
                                        length=100, command=self._agc_gain_changed)
        self.agc_gain_scale.pack(side="left", padx=2)
        self.agc_gain_scale.state(["disabled"])

        self.secA_row3 = self._row(self.sec_vfoa)
        # one S-meter per DSP channel: this bar shows VFO A's own signal reading,
        # taken from Thetis (WDSP meters the channel), and the microphone level
        # while transmitting, exactly as Thetis's own meter does
        self.sm = Smeter(self.secA_row3, label="RX1")
        self.sm.pack(side="left", padx=(2, 0))

        a_noise = self._row(self.sec_vfoa, top=3)
        tk.Label(a_noise, text="Noise:", bg=C["panel"], fg=C["fg"], width=6,
                 anchor="w", font=("Segoe UI", 9, "bold")).pack(side="left",
                                                                 padx=(2, 4))
        for key, label in (("nr", "NR"), ("anf", "ANF"),
                           ("nb", "NB"), ("bin", "BIN")):
            b = tk.Button(a_noise, text=label, width=5, relief="groove", bd=1,
                          bg=C["panel"], fg=C["fg"], activebackground="#cfe0f5",
                          font=("Segoe UI", 9, "bold"),
                          command=lambda k=key: self._noise_toggle("rx", k))
            b.pack(side="left", padx=2)
            self.noise_btns[("rx", key)] = b

        self._build_rx_extras(self.sec_vfoa)

        # ======================= 4 SubVFOA =======================
        # Same presentation as VFO A and its OWN DSP chain: its own mode, filter
        # and AGC. Constraint: it runs inside VFO A's slice, one DDC.
        self.sec_sub = self._section(left, "4 · SubRX1 (reception)")
        b1 = self._row(self.sec_sub)
        self.sub_rx_tag_lbl = tk.Label(b1, text="", bg=C["panel"], fg="#137a35",
                                       font=("Segoe UI", 9, "bold"))
        self.sub_rx_tag_lbl.pack(side="left", padx=(2, 2))
        self.lbl_rx4 = ttk.Label(b1, text="SubRX1", font=("Segoe UI", 9, "bold"))
        self.lbl_rx4.pack(side="left", padx=(2, 6))
        self.vfo_lbl = tk.Label(b1, text="7.076.000", bg=C["panel"], fg="#0055aa",
                                font=("Consolas", 24, "bold"))
        self.vfo_lbl.pack(side="left", padx=(2, 12))
        self._sub_digit_x = []
        self._bind_digit_wheel(self.vfo_lbl, "sub")
        # (the SUB switch lives in section 1)
        ttk.Label(b1, text="Direct kHz:", padding=(14, 0, 2, 0)).pack(side="left")
        self.sub_tune_entry = ttk.Entry(b1, width=10)
        self.sub_tune_entry.pack(side="left")
        self.sub_tune_entry.bind("<Return>", lambda e: self._sub_tune_direct())
        ttk.Button(b1, text="Go", width=4, command=self._sub_tune_direct).pack(side="left", padx=4)
        # Thetis's "=" control: put the receiver's frequency into the sub
        # H1: the GUI's "=RXn" follow pill - ticked, the sub takes this receiver's
        # mode, filter, AGC and so on; only its frequency stays its own
        self.sub_follow_var = tk.IntVar(value=0)
        self.sub_eq_btn = tk.Checkbutton(b1, text="=RX1", variable=self.sub_follow_var,
                                         command=self._sub_follow_toggle,
                                         indicatoron=False, bd=1, relief="groove", overrelief="groove",
                                         bg=C["panel"], fg=C["fg"], selectcolor="#cfe0f5",
                                         activebackground="#cfe0f5", activeforeground=C["fg"],
                                         font=("Segoe UI", 9, "bold"), padx=5, pady=0)
        self.sub_eq_btn.pack(side="left", padx=(8, 2))
        self.sub_eq_btn.config(state="disabled")   # live only once connected

        b2 = self._row(self.sec_sub)
        ttk.Label(b2, text="Mode:").pack(side="left")
        self.submode_var = tk.StringVar(value="USB")
        ttk.Combobox(b2, textvariable=self.submode_var, width=5, state="readonly",
                     values=MODES).pack(side="left", padx=(3, 0))
        self.submode_var.trace_add("write", self._submode_changed)
        ttk.Label(b2, text="Filter:", padding=(12, 0, 2, 0)).pack(side="left")
        ttk.Label(b2, text="lo", padding=(2, 0, 2, 0)).pack(side="left")
        self.sub_filt_low_entry = ttk.Entry(b2, width=7)
        self.sub_filt_low_entry.pack(side="left", padx=1)
        self.sub_filt_low_entry.bind("<Return>", self._sub_filter_entries_applied)
        self.sub_filt_low_entry.bind("<FocusOut>", self._sub_filter_entries_applied)
        ttk.Label(b2, text="hi", padding=(6, 0, 2, 0)).pack(side="left")
        self.sub_filt_high_entry = ttk.Entry(b2, width=7)
        self.sub_filt_high_entry.pack(side="left", padx=1)
        self.sub_filt_high_entry.bind("<Return>", self._sub_filter_entries_applied)
        self.sub_filt_high_entry.bind("<FocusOut>", self._sub_filter_entries_applied)
        self.sub_filtw_var = tk.DoubleVar(value=2650)
        self.sub_filtw_scale = ttk.Scale(b2, from_=10, to=20000, variable=self.sub_filtw_var,
                                         length=120, command=self._sub_filtw_changed)
        self.sub_filtw_scale.pack(side="left", padx=(6, 2))
        self.sub_filtw_lbl = tk.Label(b2, text="2.6k", bg=C["panel"], fg=C["fg"],
                                      font=("Consolas", 9, "bold"), width=6)
        self.sub_filtw_lbl.pack(side="left")
        ttk.Button(b2, text="Reset", width=6, command=self._sub_filter_reset).pack(side="left", padx=(6, 0))
        self._sub_filt_updating = False
        ttk.Label(b2, text="AGC:", padding=(14, 0, 2, 0)).pack(side="left")
        self.sub_agc_var = tk.StringVar(value="Med")
        self.sub_agc_box = ttk.Combobox(b2, textvariable=self.sub_agc_var, width=8,
                                        state="readonly", values=AGC_UI_NAMES)
        self.sub_agc_box.pack(side="left")
        self.sub_agc_var.trace_add("write", self._sub_agc_changed)
        ttk.Label(b2, text="Gain:", padding=(8, 0, 2, 0)).pack(side="left")
        self.sub_agc_gain_lbl = tk.Label(b2, text="40", bg=C["panel"], fg=C["fg"],
                                         font=("Consolas", 9, "bold"), width=4)
        self.sub_agc_gain_lbl.pack(side="left", padx=(0, 2))
        self.sub_agc_gain_var = tk.DoubleVar(value=40)
        self.sub_agc_gain_scale = ttk.Scale(b2, from_=-20, to=120,
                                            variable=self.sub_agc_gain_var, length=100,
                                            command=self._sub_agc_gain_changed)
        self.sub_agc_gain_scale.pack(side="left", padx=2)
        self.sub_agc_gain_scale.state(["disabled"])

        b3 = self._row(self.sec_sub)
        # the sub has its own DSP channel and therefore its own signal reading
        self.sub_sm = Smeter(b3, label="SubRX1")
        self.sub_sm.pack(side="left", padx=(2, 0))

        b_noise = self._row(self.sec_sub, top=3)
        tk.Label(b_noise, text="Noise:", bg=C["panel"], fg=C["fg"], width=6,
                 anchor="w", font=("Segoe UI", 9, "bold")).pack(side="left",
                                                                 padx=(2, 4))
        for key, label in (("nr", "NR"), ("anf", "ANF"),
                           ("snb", "NB"), ("bin", "BIN")):
            b = tk.Button(b_noise, text=label, width=5, relief="groove", bd=1,
                          bg=C["panel"], fg=C["fg"], activebackground="#cfe0f5",
                          font=("Segoe UI", 9, "bold"),
                          command=lambda k=key: self._noise_toggle("sub", k))
            b.pack(side="left", padx=2)
            self.noise_btns[("sub", key)] = b
        self._refresh_noise_buttons()

        # ========================== 5 TX ==========================
        # Everything that only matters while transmitting.
        self.sec_tx = self._section(right, "5 · TX — TRANSMISSION")
        t1 = self._row(self.sec_tx, top=8)
        self.ptt_btn = tk.Button(t1, text="PTT", bg="#f4d7d4", fg=C["fg"], width=8,
                                 font=("Segoe UI", 10, "bold"))
        # Thetis parity: MOX is a TOGGLE (click on, click off), one trigger only.
        self.ptt_btn.config(command=self.ptt_toggle)
        self.ptt_btn.pack(side="left", padx=(2, 0))
        self.tune_btn = tk.Button(t1, text="TUNE", bg="#f7e6c8", fg=C["fg"], width=8,
                                  font=("Segoe UI", 10, "bold"), command=self.tune_toggle)
        self.tune_btn.pack(side="left", padx=(8, 0))
        self.tx_lbl = tk.Label(t1, text="RX", bg=C["panel"], fg=C["dim"],
                               font=("Segoe UI", 11, "bold"))
        self.tx_lbl.pack(side="left", padx=12)
        self._space_down = False
        self.bind("<KeyPress-space>", self._space_press)
        self.bind("<KeyRelease-space>", self._space_release)

        t2 = self._row(self.sec_tx, top=10)
        ttk.Label(t2, text="TX tail (ms):").pack(side="left", padx=(2, 2))
        self.txtail_var = tk.IntVar(value=350)
        self.txtail_entry = ttk.Entry(t2, width=5)
        self.txtail_entry.insert(0, "350")
        self.txtail_entry.pack(side="left")
        self.txtail_entry.bind("<Return>", self._txtail_entry)
        self.txtail_entry.bind("<FocusOut>", self._txtail_entry)
        # H1: the GUI's two drive sliders (ptbPWR "PA Drive", ptbTune "ANT Tune")
        t3 = self._row(self.sec_tx, top=8)
        ttk.Label(t3, text="PA Drive (%):", width=15).pack(side="left", padx=(2, 4))
        self.pa_drive_pct = 100
        self._pa_drive_last = 0.0
        self._ant_tune_last = 0.0
        # H1: nothing is known until the console sends its values, so both start at
        # zero with a blank readout - a stale default must not look like a reading
        self.pa_drive_var = tk.DoubleVar(value=0)
        self.pa_drive_slider = ttk.Scale(t3, from_=0, to=100, orient="horizontal",
                                         length=200, variable=self.pa_drive_var,
                                         command=self._pa_drive_move)
        self.pa_drive_slider.pack(side="left")
        self.pa_drive_slider.bind("<ButtonRelease-1>", lambda e: self._pa_drive_send(force=True))
        self.pa_drive_lbl = ttk.Label(t3, text="-", width=4, anchor="e")
        self.pa_drive_lbl.pack(side="left", padx=(6, 2))

        t4 = self._row(self.sec_tx, top=4)
        ttk.Label(t4, text="ANT Tune (%):", width=15).pack(side="left", padx=(2, 4))
        self.ant_tune_var = tk.DoubleVar(value=0)
        self.ant_tune_slider = ttk.Scale(t4, from_=0, to=100, orient="horizontal",
                                         length=200, variable=self.ant_tune_var,
                                         command=self._ant_tune_move)
        self.ant_tune_slider.pack(side="left")
        self.ant_tune_slider.bind("<ButtonRelease-1>", lambda e: self._ant_tune_send(force=True))
        self.ant_tune_lbl = ttk.Label(t4, text="-", width=4, anchor="e")
        self.ant_tune_lbl.pack(side="left", padx=(6, 2))
        for _w in (self.pa_drive_slider, self.ant_tune_slider):
            _w.config(state="disabled")            # live only once connected

        self.txdsp = {}
        for key, label, lo, hi, unit in (
                ("mic",  "MIC",  MIC_MIN, MIC_MAX, "dB"),
                ("comp", "COMP", 0, 20, "dB"),
                ("vox",  "VOX",  -80, 0, "dB")):
            r = self._row(self.sec_tx)
            tk.Label(r, text=label, bg=C["panel"], fg=C["fg"], width=5, anchor="w",
                     font=("Segoe UI", 9, "bold")).pack(side="left", padx=(2, 2))
            var = tk.DoubleVar(value=lo)
            sc = ttk.Scale(r, from_=lo, to=hi, variable=var, length=170,
                           command=lambda v, k=key: self._txdsp_drag(k, v))
            sc.pack(side="left")
            sc.bind("<ButtonRelease-1>", lambda e, k=key: self._txdsp_send(k))
            lbl = tk.Label(r, text="off", bg=C["panel"], fg=C["fg"],
                           font=("Consolas", 9, "bold"), width=7, anchor="w")
            lbl.pack(side="left", padx=(4, 0))
            self.txdsp[key] = {"var": var, "scale": sc, "lbl": lbl,
                               "lo": lo, "hi": hi, "unit": unit}
        tdxp = self._row(self.sec_tx, top=10)
        # DXP is a TOGGLE BUTTON in Thetis (the gate on or off), so it is one here
        # too; its threshold stays whatever the console holds.
        tk.Label(tdxp, text="DXP", bg=C["panel"], fg=C["fg"], width=5, anchor="w",
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(2, 2))
        self.dexp_btn = tk.Button(tdxp, text="off", width=5,
                                  font=("Segoe UI", 9, "bold"), bg="#e6e8ee",
                                  relief="raised", command=self._dexp_toggle)
        self.dexp_btn.pack(side="left")
        self.dexp_on = False

        # SPLIT is a TRANSMIT decision - it sends the transmitter to the SubVFOA
        # frequency - so it lives here, not with the sub receiver's own controls.
        tsp = self._row(self.sec_tx, top=10)
        tk.Label(tsp, text="SPLIT", bg=C["panel"], fg=C["fg"], width=5, anchor="w",
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=(2, 2))
        self.split_btn = ttk.Button(tsp, text="off", width=5, command=self._split_toggle)
        self.split_btn.pack(side="left")
        self.tx_src_lbl = tk.Label(tsp, text="TX on RX1", bg=C["panel"],
                                   fg=C["dim"], font=("Segoe UI", 9))
        self.tx_src_lbl.pack(side="left", padx=(10, 0))

        self._build_tx_extras(self.sec_tx)

        # ========================= 6 LOG =========================
        # ---- station blocks, the same controls as the console's groups ----
        self._row(self.sec_tx, top=8)     # breathing space before the station blocks
        t3 = self._row(self.sec_tx, top=18)
        ttk.Label(t3, text="OM2000A+", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(2, 6))
        self.amp_mode_btn = tk.Button(t3, text="AMP ?", width=8,
                                      command=lambda: self._station_send("amp_mode"))
        self.amp_mode_btn.pack(side="left", padx=(2, 9))
        self.amp_pa_btn = tk.Button(t3, text="PA ?", width=6,
                                    command=lambda: self._station_send("amp_pa"))
        self.amp_pa_btn.pack(side="left", padx=(2, 9))
        self.amp_tune_btn = tk.Button(t3, text="Auto tune", width=10,
                                      command=lambda: self._station_send("amp_autotune"))
        self.amp_tune_btn.pack(side="left", padx=(2, 9))
        self.amp_lbl = tk.Label(t3, text="", bg=C["panel"], fg=C["dim"],
                                font=("Consolas", 9))
        self.amp_lbl.pack(side="left", padx=(8, 2))

        t4 = self._row(self.sec_tx, top=12)
        ttk.Label(t4, text="MFJ998", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(2, 6))
        self.mfj_relay_btn = tk.Button(t4, text="Power", width=8,
                                       command=lambda: self._station_send("mfj_relay"))
        self.mfj_relay_btn.pack(side="left", padx=(2, 9))
        self.mfj_lbl = tk.Label(t4, text="", bg=C["panel"], fg=C["dim"],
                                font=("Consolas", 9))
        self.mfj_lbl.pack(side="left", padx=(8, 2))
        self._paint_station()


        self.sec_log = self._section(self, "6 · LOG")
        scr = self._row(self.sec_log, top=2)
        ttk.Label(scr, text="Scenes:").pack(side="left", padx=(2, 2))
        self.scene_btns = {}
        for _idx in range(4):
            _b = tk.Button(scr, text=f"Scene {_idx + 1}", width=9, relief="groove", bd=1,
                           bg=C["panel"], fg=C["fg"], font=("Segoe UI", 8),
                           command=lambda i=_idx: self._scene_recall(i))
            _b.pack(side="left", padx=2)
            self.scene_btns[_idx] = _b
        tk.Button(scr, text="Store", width=6, relief="groove", bd=1, bg=C["panel"],
                  fg=C["fg"], font=("Segoe UI", 8),
                  command=self._scene_store).pack(side="left", padx=(6, 2))
        tk.Label(scr, text="client-side scenes (not console memories)", bg=C["panel"],
                 fg=C["dim"], font=("Segoe UI", 7)).pack(side="left", padx=(6, 0))
        self.log = tk.Text(self.sec_log, height=3, bg="#ffffff", fg="#333333",
                           borderwidth=1, font=("Consolas", 8))
        self.log.pack(fill="x", padx=6, pady=(2, 6))
    # ============ P0: normal-window parity controls and handlers ============
    # Features that exist on the 50001 console server but not (yet) on the
    # headless ports 50002-50008. P1 adds the headless handlers and removes the
    # names from this tuple; until then the controls are disabled on those ports.
    FULL_ONLY_FEATURES = (
        "sql", "rit", "xit", "preamp", "step_att", "apf_nf", "vfo_ops",
        "tx_profile", "monitor", "tx_sensors")

    def _feature_ok(self, name):
        """True when the connected server implements the feature.
        Disconnected: local editing is allowed (no command is sent)."""
        if not getattr(self, "connected", False):
            return True
        if name == "iq_rate":
            # 50001's iq_samplerate is an echo-only request; the headless ports
            # really re-rate the per-client IQ stream.
            return not getattr(self, "_is_full_tci", False)
        if getattr(self, "_is_full_tci", False):
            return True
        return name not in self.FULL_ONLY_FEATURES

    def _apply_capabilities(self):
        """P0/P1 capability gating: grey controls the connected server cannot honour.
        Driven by FULL_ONLY_FEATURES so removing a name when its headless handler
        lands automatically enables the control on 50002-50008."""
        def st(w, ok):
            if w is None:
                return
            try:
                w.config(state="normal" if ok else "disabled")
            except tk.TclError:
                pass

        ok_txdsp = self._feature_ok("txdsp")
        for _key, d in getattr(self, "txdsp", {}).items():
            st(d.get("scale"), ok_txdsp)
        st(getattr(self, "dexp_btn", None), self._feature_ok("dexp"))
        for _name in ("amp_mode_btn", "amp_pa_btn", "amp_tune_btn", "mfj_relay_btn"):
            st(getattr(self, _name, None), self._feature_ok("station"))
        for _name in ("sub_agc_box", "sub_agc_gain_scale"):
            st(getattr(self, _name, None), self._feature_ok("sub_agc"))
        for _name in ("sql_chk", "sql_scale"):
            st(getattr(self, _name, None), self._feature_ok("sql"))
        for _name in ("rit_chk", "rit_entry"):
            st(getattr(self, _name, None), self._feature_ok("rit"))
        for _name in ("xit_chk", "xit_entry"):
            st(getattr(self, _name, None), self._feature_ok("xit"))
        st(getattr(self, "preamp_box", None), self._feature_ok("preamp"))
        for _name in ("step_att_chk", "step_att_entry"):
            st(getattr(self, _name, None), self._feature_ok("step_att"))
        for _name in ("apf_btn", "nf_btn"):
            st(getattr(self, _name, None), self._feature_ok("apf_nf"))
        for _name in ("vfo_lock_btn", "vfo_sync_btn", "vfo_swap_btn"):
            st(getattr(self, _name, None), self._feature_ok("vfo_ops"))
        for _name in ("tx_filter_lo_entry", "tx_filter_hi_entry", "tx_filter_apply_btn"):
            st(getattr(self, _name, None), self._feature_ok("tx_filter"))
        st(getattr(self, "tx_profile_box", None), self._feature_ok("tx_profile"))
        for _name in ("mon_chk", "mon_scale"):
            st(getattr(self, _name, None), self._feature_ok("monitor"))
        st(getattr(self, "iq_rate_box", None), self._feature_ok("iq_rate"))
        lbl = getattr(self, "tx_meter_lbl", None)
        if lbl is not None:
            try:
                if not self._feature_ok("tx_sensors"):
                    lbl.config(text="TX power: n/a on headless port", fg=C["dim"])
                elif "n/a" in str(lbl.cget("text")):
                    lbl.config(text="TX power: -   SWR: -", fg=C["dim"])
            except tk.TclError:
                pass

    # ---------------- extra UI rows ----------------
    def _build_rx_extras(self, parent):
        """P0: normal-window receiver controls that were missing in MiniTCI.
        They live in the RXn section; 50001-only controls are disabled by
        _apply_capabilities() while a headless port is connected."""
        fr = self._row(parent, top=4)
        ttk.Label(fr, text="Preset:").pack(side="left", padx=(2, 0))
        self.filt_preset_var = tk.StringVar(
            value=BW_PRESETS[4] if len(BW_PRESETS) > 4 else BW_PRESETS[0])
        self.filt_preset_box = ttk.Combobox(fr, textvariable=self.filt_preset_var,
                                            width=6, state="readonly", values=BW_PRESETS)
        self.filt_preset_box.pack(side="left", padx=(2, 8))
        self.filt_preset_box.bind("<<ComboboxSelected>>", self._filter_preset_selected)
        ttk.Label(fr, text="Step:").pack(side="left", padx=(2, 0))
        self.tune_step_var = tk.StringVar(value=str(int(getattr(self, "tune_step_hz", 50))))
        self.tune_step_box = ttk.Combobox(fr, textvariable=self.tune_step_var, width=5,
                                          state="readonly",
                                          values=["1", "5", "10", "25", "50", "100", "500", "1000"])
        self.tune_step_box.pack(side="left", padx=(2, 0))
        self.tune_step_box.bind("<<ComboboxSelected>>", self._tune_step_selected)
        self.apf_btn = tk.Button(fr, text="APF", width=4, relief="groove", bd=1,
                                 bg=C["panel"], fg=C["fg"], font=("Segoe UI", 9, "bold"),
                                 command=self._apf_toggle)
        self.apf_btn.pack(side="left", padx=(10, 2))
        self.nf_btn = tk.Button(fr, text="NF", width=4, relief="groove", bd=1,
                                bg=C["panel"], fg=C["fg"], font=("Segoe UI", 9, "bold"),
                                command=self._nf_toggle)
        self.nf_btn.pack(side="left", padx=2)

        ex = self._row(parent, top=4)
        ttk.Label(ex, text="RX AF:").pack(side="left", padx=(2, 0))
        self.rx_af_var = tk.DoubleVar(value=float(getattr(self, "rx_af_db", 0.0)))
        self.rx_af_scale = ttk.Scale(ex, from_=-60, to=0, variable=self.rx_af_var,
                                     length=110, command=self._rx_af_changed)
        self.rx_af_scale.pack(side="left", padx=4)
        self.rx_af_lbl = tk.Label(ex, text="0 dB", bg=C["panel"], fg=C["fg"],
                                  font=("Consolas", 9, "bold"), width=6)
        self.rx_af_lbl.pack(side="left")
        self.mute_btn = tk.Button(ex, text="MUTE", width=6, relief="groove", bd=1,
                                  bg=C["panel"], fg=C["fg"], font=("Segoe UI", 9, "bold"),
                                  command=self._mute_toggle)
        self.mute_btn.pack(side="left", padx=(10, 2))
        self.sql_var = tk.BooleanVar(value=bool(getattr(self, "sql_on", False)))
        self.sql_chk = ttk.Checkbutton(ex, text="SQL", variable=self.sql_var,
                                       command=self._sql_toggled)
        self.sql_chk.pack(side="left", padx=(8, 2))
        self.sql_level_var = tk.DoubleVar(value=float(getattr(self, "sql_level", -80)))
        self.sql_scale = ttk.Scale(ex, from_=-140, to=0, variable=self.sql_level_var,
                                   length=95, command=self._sql_level_changed)
        self.sql_scale.pack(side="left", padx=2)
        self.sql_lbl = tk.Label(ex, text="-80", bg=C["panel"], fg=C["fg"],
                                font=("Consolas", 9, "bold"), width=4)
        self.sql_lbl.pack(side="left")

        ex2 = self._row(parent, top=3)
        self.rit_var = tk.BooleanVar(value=bool(getattr(self, "rit_on", False)))
        self.rit_chk = ttk.Checkbutton(ex2, text="RIT", variable=self.rit_var,
                                       command=self._rit_toggled)
        self.rit_chk.pack(side="left", padx=(2, 0))
        self.rit_entry = ttk.Entry(ex2, width=6)
        self.rit_entry.insert(0, str(int(getattr(self, "rit_hz", 0))))
        self.rit_entry.pack(side="left", padx=(2, 0))
        self.rit_entry.bind("<Return>", self._rit_offset_applied)
        self.rit_entry.bind("<FocusOut>", self._rit_offset_applied)
        self.xit_var = tk.BooleanVar(value=bool(getattr(self, "xit_on", False)))
        self.xit_chk = ttk.Checkbutton(ex2, text="XIT", variable=self.xit_var,
                                       command=self._xit_toggled)
        self.xit_chk.pack(side="left", padx=(8, 0))
        self.xit_entry = ttk.Entry(ex2, width=6)
        self.xit_entry.insert(0, str(int(getattr(self, "xit_hz", 0))))
        self.xit_entry.pack(side="left", padx=(2, 0))
        self.xit_entry.bind("<Return>", self._xit_offset_applied)
        self.xit_entry.bind("<FocusOut>", self._xit_offset_applied)
        ttk.Label(ex2, text="Preamp/ATT:").pack(side="left", padx=(10, 2))
        self.preamp_var = tk.StringVar(value=str(int(getattr(self, "rx_preamp_att", 0))))
        self.preamp_box = ttk.Combobox(ex2, textvariable=self.preamp_var, width=5,
                                       state="readonly",
                                       values=["0", "-10", "-20", "-30", "-40", "-50"])
        self.preamp_box.pack(side="left")
        self.preamp_var.trace_add("write", self._preamp_changed)
        self.step_att_var = tk.BooleanVar(value=bool(getattr(self, "rx_step_att_on", False)))
        self.step_att_chk = ttk.Checkbutton(ex2, text="Step ATT", variable=self.step_att_var,
                                            command=self._step_att_toggled)
        self.step_att_chk.pack(side="left", padx=(8, 0))
        self.step_att_entry = ttk.Entry(ex2, width=4)
        self.step_att_entry.insert(0, str(int(getattr(self, "rx_step_att", 0))))
        self.step_att_entry.pack(side="left", padx=2)
        self.step_att_entry.bind("<Return>", self._step_att_applied)
        self.step_att_entry.bind("<FocusOut>", self._step_att_applied)

        ttk.Label(ex2, text="VFO:").pack(side="left", padx=(10, 2))
        self.vfo_lock_btn = tk.Button(ex2, text="LOCK", width=6, relief="groove", bd=1,
                                      bg=C["panel"], fg=C["fg"], font=("Segoe UI", 9, "bold"),
                                      command=self._vfo_lock_toggle)
        self.vfo_lock_btn.pack(side="left", padx=2)
        self.vfo_sync_btn = tk.Button(ex2, text="SYNC", width=6, relief="groove", bd=1,
                                      bg=C["panel"], fg=C["fg"], font=("Segoe UI", 9, "bold"),
                                      command=self._vfo_sync_toggle)
        self.vfo_sync_btn.pack(side="left", padx=2)
        self.vfo_swap_btn = tk.Button(ex2, text="SWAP A/B", width=8, relief="groove", bd=1,
                                      bg=C["panel"], fg=C["fg"], font=("Segoe UI", 9, "bold"),
                                      command=self._vfo_swap)
        self.vfo_swap_btn.pack(side="left", padx=2)
        self.sm_avg_lbl = tk.Label(ex2, text="S avg: -", bg=C["panel"], fg=C["dim"],
                                   font=("Consolas", 9))
        self.sm_avg_lbl.pack(side="left", padx=(8, 0))

    def _build_tx_extras(self, parent):
        """P0/P2: normal-window TX controls (TX VFO, filter, profile, monitor, meter)."""
        ts = self._row(parent, top=5)
        ttk.Label(ts, text="TX VFO:").pack(side="left", padx=(2, 2))
        self.tx_source_var = tk.StringVar(value="VFO A")
        self.tx_source_box = ttk.Combobox(ts, textvariable=self.tx_source_var, width=14,
                                          state="readonly",
                                          values=["VFO A", "SubVFO A", "VFO B", "SubVFO B"])
        self.tx_source_box.pack(side="left")
        self.tx_source_box.bind("<<ComboboxSelected>>", self._tx_source_selected)
        self.tx_freq_lbl = tk.Label(ts, text="TX -", bg=C["panel"], fg=C["dim"],
                                    font=("Consolas", 10, "bold"))
        self.tx_freq_lbl.pack(side="left", padx=(10, 0))
        self.tx_xb_lbl = tk.Label(ts, text="", bg=C["panel"], fg=C["red"],
                                  font=("Segoe UI", 10, "bold"))
        self.tx_xb_lbl.pack(side="left", padx=(4, 0))

        tf = self._row(parent, top=5)
        ttk.Label(tf, text="TX filter lo/hi:").pack(side="left", padx=(2, 2))
        self.tx_filter_lo_entry = ttk.Entry(tf, width=6)
        self.tx_filter_lo_entry.pack(side="left")
        ttk.Label(tf, text="..").pack(side="left", padx=1)
        self.tx_filter_hi_entry = ttk.Entry(tf, width=6)
        self.tx_filter_hi_entry.pack(side="left")
        for _e in (self.tx_filter_lo_entry, self.tx_filter_hi_entry):
            _e.bind("<Return>", self._tx_filter_applied)
            _e.bind("<FocusOut>", self._tx_filter_applied)
        self.tx_filter_apply_btn = ttk.Button(tf, text="Apply", width=5,
                                              command=self._tx_filter_applied)
        self.tx_filter_apply_btn.pack(side="left", padx=4)
        self.tx_filter_state_lbl = tk.Label(tf, text="", bg=C["panel"], fg=C["dim"],
                                            font=("Consolas", 8))
        self.tx_filter_state_lbl.pack(side="left", padx=(4, 0))
        self._tx_filter_ui_sync(*getattr(self, "tx_filter_entries", (100, 2900)))

        tp = self._row(parent, top=3)
        ttk.Label(tp, text="TX profile:").pack(side="left", padx=(2, 2))
        self.tx_profile_var = tk.StringVar(value="")
        self.tx_profile_box = ttk.Combobox(tp, textvariable=self.tx_profile_var,
                                           width=14, state="readonly", values=[])
        self.tx_profile_box.pack(side="left")
        self.tx_profile_box.bind("<<ComboboxSelected>>", self._tx_profile_selected)
        self.mon_var = tk.BooleanVar(value=bool(getattr(self, "mon_on", False)))
        self.mon_chk = ttk.Checkbutton(tp, text="MON", variable=self.mon_var,
                                       command=self._mon_toggle)
        self.mon_chk.pack(side="left", padx=(8, 2))
        self.mon_vol_var = tk.DoubleVar(value=float(getattr(self, "mon_db", -20.0)))
        self.mon_scale = ttk.Scale(tp, from_=-60, to=0, variable=self.mon_vol_var,
                                   length=85, command=self._mon_volume_changed)
        self.mon_scale.pack(side="left", padx=2)
        self.mon_lbl = tk.Label(tp, text="-20 dB", bg=C["panel"], fg=C["fg"],
                                font=("Consolas", 9, "bold"), width=6)
        self.mon_lbl.pack(side="left")
        self.tx_meter_lbl = tk.Label(tp, text="TX power: -   SWR: -", bg=C["panel"],
                                     fg=C["dim"], font=("Consolas", 8))
        self.tx_meter_lbl.pack(side="left", padx=(10, 0))

    # ---------------- P0: receiver extra handlers ----------------
    def _rx_af_changed(self, v):
        try:
            self.rx_af_db = max(-60.0, min(0.0, float(v)))
        except (ValueError, TypeError):
            return
        self._update_rx_af_label()
        if self.connected:
            self.send(f"rx_volume:{self._rx_index()},0,{self.rx_af_db:.1f};")

    def _update_rx_af_label(self):
        try:
            self.rx_af_lbl.config(text=f"{int(round(self.rx_af_db))} dB")
        except (tk.TclError, AttributeError):
            pass

    def _paint_toggle_btn(self, btn, on, on_bg="#cfe0f5"):
        try:
            btn.config(relief="sunken" if on else "groove",
                       bg=on_bg if on else C["panel"], fg=C["fg"])
        except (tk.TclError, AttributeError):
            pass

    def _set_mute(self, on):
        self.mute_on = bool(on)
        try:
            self.mute_btn.config(text="MUTED" if self.mute_on else "MUTE",
                                 bg=C["red"] if self.mute_on else C["panel"],
                                 fg="#ffffff" if self.mute_on else C["fg"],
                                 relief="sunken" if self.mute_on else "groove")
        except (tk.TclError, AttributeError):
            pass

    def _mute_toggle(self):
        self._set_mute(not self.mute_on)
        if not self.connected:
            self.logprint("connect first to use Mute")
            return
        self.send(f"mute:{str(self.mute_on).lower()};")
        self.logprint("Mute " + ("on" if self.mute_on else "off"))

    def _sql_toggled(self):
        self.sql_on = bool(self.sql_var.get())
        if not self.connected or not self._feature_ok("sql"):
            return
        self.send(f"sql_enable:{self._rx_index()},{str(self.sql_on).lower()};")
        self.logprint("SQL " + ("on" if self.sql_on else "off"))

    def _sql_level_changed(self, v):
        try:
            self.sql_level = max(-140, min(0, int(round(float(v)))))
        except (ValueError, TypeError):
            return
        self._update_sql_label()
        if self.connected and self._feature_ok("sql"):
            self.send(f"sql_level:{self._rx_index()},{self.sql_level};")

    def _update_sql_label(self):
        try:
            self.sql_lbl.config(text=str(int(self.sql_level)))
        except (tk.TclError, AttributeError):
            pass

    def _set_rit_entry(self):
        try:
            self.rit_entry.delete(0, "end")
            self.rit_entry.insert(0, str(int(self.rit_hz)))
        except (tk.TclError, AttributeError):
            pass

    def _set_xit_entry(self):
        try:
            self.xit_entry.delete(0, "end")
            self.xit_entry.insert(0, str(int(self.xit_hz)))
        except (tk.TclError, AttributeError):
            pass

    def _rit_toggled(self):
        self.rit_on = bool(self.rit_var.get())
        if self.connected and self._feature_ok("rit"):
            self.send(f"rit_enable:{self._rx_index()},{str(self.rit_on).lower()};")

    def _xit_toggled(self):
        self.xit_on = bool(self.xit_var.get())
        if self.connected and self._feature_ok("xit"):
            self.send(f"xit_enable:{self._rx_index()},{str(self.xit_on).lower()};")

    def _rit_offset_applied(self, *_a):
        try:
            val = int(float(self.rit_entry.get()))
        except (ValueError, TypeError, tk.TclError):
            self._set_rit_entry()
            return
        self.rit_hz = max(-9999, min(9999, val))
        self._set_rit_entry()
        if self.connected and self._feature_ok("rit"):
            self.send(f"rit_offset:{self._rx_index()},{self.rit_hz};")

    def _xit_offset_applied(self, *_a):
        try:
            val = int(float(self.xit_entry.get()))
        except (ValueError, TypeError, tk.TclError):
            self._set_xit_entry()
            return
        self.xit_hz = max(-9999, min(9999, val))
        self._set_xit_entry()
        if self.connected and self._feature_ok("xit"):
            self.send(f"xit_offset:{self._rx_index()},{self.xit_hz};")

    def _preamp_changed(self, *_a):
        if getattr(self, "_preamp_busy", False):
            return
        try:
            val = int(self.preamp_var.get())
        except (ValueError, TypeError, tk.TclError):
            return
        self.rx_preamp_att = val
        if self.connected and self._feature_ok("preamp"):
            self.send(f"rx_preamp_att_ex:{self._rx_index()},{val};")

    def _set_step_att_entry(self):
        try:
            self.step_att_entry.delete(0, "end")
            self.step_att_entry.insert(0, str(int(self.rx_step_att)))
        except (tk.TclError, AttributeError):
            pass

    def _step_att_toggled(self):
        self.rx_step_att_on = bool(self.step_att_var.get())
        if self.connected and self._feature_ok("step_att"):
            self.send(f"rx_step_att_enabled_ex:{self._rx_index()},{str(self.rx_step_att_on).lower()};")

    def _step_att_applied(self, *_a):
        try:
            val = int(float(self.step_att_entry.get()))
        except (ValueError, TypeError, tk.TclError):
            self._set_step_att_entry()
            return
        self.rx_step_att = max(0, min(31, val))
        self._set_step_att_entry()
        if self.connected and self._feature_ok("step_att"):
            self.send(f"rx_step_att_ex:{self._rx_index()},{self.rx_step_att};")

    def _apf_toggle(self):
        self.rx_apf_on = not self.rx_apf_on
        self._paint_toggle_btn(self.apf_btn, self.rx_apf_on)
        if self.connected and self._feature_ok("apf_nf"):
            self.send(f"rx_apf_enable:{self._rx_index()},{str(self.rx_apf_on).lower()};")

    def _nf_toggle(self):
        self.rx_nf_on = not self.rx_nf_on
        self._paint_toggle_btn(self.nf_btn, self.rx_nf_on)
        if self.connected and self._feature_ok("apf_nf"):
            self.send(f"rx_nf_enable:{self._rx_index()},{str(self.rx_nf_on).lower()};")

    def _vfo_lock_toggle(self):
        self.vfo_lock_on = not self.vfo_lock_on
        self._paint_toggle_btn(self.vfo_lock_btn, self.vfo_lock_on)
        if self.connected and self._feature_ok("vfo_ops"):
            self.send(f"vfo_lock:{self._rx_index()},0,{str(self.vfo_lock_on).lower()};")

    def _vfo_sync_toggle(self):
        self.vfo_sync_on = not self.vfo_sync_on
        self._paint_toggle_btn(self.vfo_sync_btn, self.vfo_sync_on)
        if self.connected and self._feature_ok("vfo_ops"):
            self.send(f"vfo_sync_ex:{str(self.vfo_sync_on).lower()};")

    def _vfo_swap(self):
        if not self.connected:
            self.logprint("connect first to swap VFOs")
            return
        if not self._feature_ok("vfo_ops"):
            self.logprint("VFO swap is a 50001-only control")
            return
        self.send("vfo_swap_ex;")
        self.logprint("VFO swap A/B requested")
        self.after(400, self._query_vfo_state)

    def _query_vfo_state(self):
        if not self.connected:
            return
        try:
            self.send(f"vfo:{self._vfo_addr()};")
            self.send(f"modulation:{self._rx_index()};")
            self.send(f"rx_filter_band:{self._rx_index()};")
            if getattr(self, "_is_full_tci", False):
                self.send(f"vfoasub:{self._rx_index()};")
                self.send("tx_filter_band_ex;")
            else:
                self.send("subrx_state:0;")
        except Exception:
            pass

    # ---------------- P0: filter preset / tune step ----------------
    def _filter_preset_selected(self, *_a):
        idx = BW_PRESETS.index(self.filt_preset_var.get()) if self.filt_preset_var.get() in BW_PRESETS else 4
        mode = self.mode_var.get()
        if mode in ("DRM", "SPEC", "FM"):
            self._filt_preset_sync(4)
            return
        filt = _thetis_filter(mode, idx)
        if filt is None:
            return
        filt = self._constrain_filter(filt[0], filt[1], mode)
        self._filter_entries_set(filt)
        self.pan.filt = filt
        self._sync_filtw_slider(filt)
        if self.connected:
            self._send_filter_band(filt[0], filt[1])
        self.logprint(f"VFO A filter preset {self.filt_preset_var.get()} -> {filt[0]}..{filt[1]} Hz")

    def _filt_preset_sync(self, idx):
        try:
            if 0 <= idx < len(BW_PRESETS):
                self.filt_preset_var.set(BW_PRESETS[idx])
        except (tk.TclError, AttributeError):
            pass

    def _iq_rate_selected(self, *_a):
        try:
            rate = int(self.iq_rate_var.get())
        except (ValueError, tk.TclError):
            return
        if not self.connected:
            return
        if not self._feature_ok("iq_rate"):
            self.logprint("IQ rate is fixed by the console on the 50001 server")
            return
        self.send(f"iq_samplerate:{rate};")
        self.logprint(f"IQ samplerate -> {rate}")

    def _iq_rate_sync(self, rate):
        try:
            r = int(rate)
            if str(r) in ("48000", "96000", "192000", "384000"):
                self.iq_rate_var.set(str(r))
        except (ValueError, TypeError, tk.TclError):
            pass

    def _ct_hline_toggled(self):
        try:
            self.pan.ct_hline = bool(self.ct_hline_var.get())
            self.pan._draw_ct_crosshair()
        except Exception:
            pass

    def _tune_step_selected(self, *_a):
        try:
            self.tune_step_hz = max(1, int(self.tune_step_var.get()))
        except (ValueError, tk.TclError):
            self.tune_step_hz = 50

    # ---------------- P2: TX VFO selection / TX frequency ----------------
    TX_SOURCE_FULL = ["VFO A", "SubVFO A", "VFO B", "SubVFO B"]
    TX_SOURCE_HEADLESS = ["This RX (main)", "This RX (sub)"]

    def _tx_source_choices(self):
        return self.TX_SOURCE_FULL if getattr(self, "_is_full_tci", False) else self.TX_SOURCE_HEADLESS

    def _tx_source_index(self):
        fam = 1 if getattr(self, "tx_source_family", 0) else 0
        sub = 1 if getattr(self, "tx_source_sub", False) else 0
        if not getattr(self, "_is_full_tci", False):
            return sub
        return fam * 2 + sub

    def _update_tx_source_choices(self):
        try:
            choices = self._tx_source_choices()
            if tuple(self.tx_source_box.cget("values")) != tuple(choices):
                self.tx_source_box.config(values=choices)
            idx = self._tx_source_index()
            if idx < 0 or idx >= len(choices):
                idx = 0
            if self.tx_source_var.get() != choices[idx]:
                self.tx_source_var.set(choices[idx])
        except (tk.TclError, AttributeError):
            pass

    def _tx_source_selected(self, *_a):
        if not self.connected:
            return
        idx = self.tx_source_box.current()
        if idx < 0:
            return
        if not self._is_full_tci:
            # headless: only this slice's main (0,0) and sub (0,1) exist
            idx = 1 if idx == 1 else 0
            fam, sub = 0, idx
        else:
            fam, sub = idx // 2, idx % 2
        self.send(f"tx_source:{fam},{sub};")
        self.logprint(f"TX VFO -> {self.tx_source_box.get()}")
        self.after(150, self._query_tx_state)

    def _query_tx_state(self):
        if not self.connected:
            return
        try:
            self.send("tx_source;")
            self.send("tx_frequency;")
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_channel_enable:{self._rx_index()},1;")
                self.send(f"split_enable:{self._rx_index()};")
        except Exception:
            pass

    def _poll_console_state(self):
        """H2 sync: mirror the console's RX1 SUB and SPLIT toggles on 50001.

        Normal-window Thetis and MiniTCI/TRX0 are two front-ends of the same
        checkboxes. MiniTCI commands set the console immediately; the console's
        own SUB toggle has no TCI push frame, so poll the authoritative GETs
        (plus tx_source/tx_frequency) at 0.5 s. The echoes update SUB, SPLIT,
        the TX VFO combo and the TX window.
        """
        if not self.connected:
            return
        try:
            self.send("tx_source;")
            self.send("tx_frequency;")
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_channel_enable:{self._rx_index()},1;")
                self.send(f"split_enable:{self._rx_index()};")
        except Exception:
            pass

    def _derive_tx_freq(self):
        """TX frequency for the window/readout, or None when only the server knows.

        On 50001 the four TX ticks are global and the console can hold a
        SubVFOA frequency, a VFO B frequency and a SubVFOB frequency at once
        (RX2 on/off changes which one the legacy vfoasub GET reports). The
        server's tx_frequency echo is the authoritative TX frequency, so for
        full TCI it is always used when present; local VFOs are only a fallback
        until the first echo arrives. Headless ports keep the per-slice local
        main/sub derivation.
        """
        try:
            echo = getattr(self, "_tx_freq_echo_hz", None)
            sub = bool(getattr(self, "tx_source_sub", False))
            if getattr(self, "_is_full_tci", False):
                if echo:
                    return int(echo)
                if sub:
                    return int(self.sub_hz) if self.sub_hz else None
                return int(self.freq_hz)
            if sub:
                return int(self.sub_hz) if self.sub_hz else echo
            return int(self.freq_hz)
        except (TypeError, ValueError):
            return None

    def _update_tx_freq_local(self):
        hz = self._derive_tx_freq()
        if hz:
            self.tx_freq_hz = int(hz)
            # keep the band marker in step with local tuning; the next
            # tx_frequency_ex echo is authoritative for server-side band names.
            try:
                self.tx_band = self._band_for_freq(self.tx_freq_hz) or self.tx_band
            except Exception:
                pass
        self._update_tx_freq_label()

    def _update_tx_freq_label(self):
        try:
            hz = getattr(self, "tx_freq_hz", None)
            if not hz:
                self.tx_freq_lbl.config(text="TX -", fg=C["dim"])
                self.tx_xb_lbl.config(text="")
                return
            self.tx_freq_lbl.config(text=f"TX {hz / 1e6:.6f}", fg=C["fg"])
            txb = getattr(self, "tx_band", "") or self._band_for_freq(hz) or ""
            rxb = self._band_for_freq(self.freq_hz) or ""
            if txb and rxb and txb.lower() != rxb.lower():
                self.tx_xb_lbl.config(text="\u2260")   # cross-band TX marker (normal view parity)
            else:
                self.tx_xb_lbl.config(text="")
        except (tk.TclError, AttributeError, TypeError):
            pass

    # ---------------- P0: TX filter / profile / monitor / meter ----------------
    def _tx_filter_ui_sync(self, lo, hi):
        try:
            lo = float(lo)
            hi = float(hi)
            if lo > hi:
                lo, hi = hi, lo
            self.tx_filter_raw = (lo, max(hi, lo + 100.0))
            self.tx_filter_entries = (lo, hi)
            self._txf_updating = True
            try:
                self.tx_filter_lo_entry.delete(0, "end")
                self.tx_filter_lo_entry.insert(0, str(int(round(lo))))
                self.tx_filter_hi_entry.delete(0, "end")
                self.tx_filter_hi_entry.insert(0, str(int(round(hi))))
            finally:
                self._txf_updating = False
            self.tx_filter_state_lbl.config(text=f"{int(round(lo))}..{int(round(hi))} Hz")
        except (tk.TclError, AttributeError, TypeError, ValueError):
            pass

    def _tx_filter_applied(self, *_a):
        if getattr(self, "_txf_updating", False):
            return
        try:
            lo = int(float(self.tx_filter_lo_entry.get()))
            hi = int(float(self.tx_filter_hi_entry.get()))
        except (ValueError, TypeError, tk.TclError):
            self._tx_filter_ui_sync(*getattr(self, "tx_filter_entries", (100, 2900)))
            return
        lo, hi = max(0, lo), max(0, hi)
        if lo > hi:
            lo, hi = hi, lo
        hi = max(hi, lo + 100)
        self._tx_filter_ui_sync(lo, hi)
        if not self.connected:
            return
        if not self._feature_ok("tx_filter"):
            self.logprint("TX filter is a 50001-only control")
            return
        self.send(f"tx_filter_band_ex:{lo},{hi};")
        self.logprint(f"TX filter {lo}..{hi} Hz")

    def _set_tx_profiles(self, v):
        # 50001 sends the names comma separated with no braces or quoting;
        # tolerate braced and unbraced forms.
        raw = str(v).strip().strip(";")
        parts = raw.replace("{", "").replace("}", "").split(",")
        names = []
        for item in parts:
            item = item.strip()
            if item and item not in names:
                names.append(item)
        if not names:
            return
        try:
            self.tx_profile_box.config(values=names)
            self.tx_profiles = names
            cur = self.tx_profile_var.get()
            if (not cur or cur not in names) and self.tx_profile in names:
                self.tx_profile_var.set(self.tx_profile)
        except tk.TclError:
            pass

    def _tx_profile_selected(self, *_a):
        name = self.tx_profile_var.get()
        if not name or not self.connected or not self._feature_ok("tx_profile"):
            return
        self.send(f"tx_profile_ex:{name};")
        self.logprint("TX profile -> " + name)

    def _mon_toggle(self):
        self.mon_on = bool(self.mon_var.get())
        if self.connected and self._feature_ok("monitor"):
            self.send(f"mon_enable:{str(self.mon_on).lower()};")

    def _mon_volume_changed(self, v):
        try:
            self.mon_db = max(-60.0, min(0.0, float(v)))
        except (ValueError, TypeError):
            return
        self._update_mon_label()
        if self.connected and self._feature_ok("monitor"):
            self.send(f"mon_volume:{self.mon_db:.1f};")

    def _update_mon_label(self):
        try:
            self.mon_lbl.config(text=f"{int(round(self.mon_db))} dB")
        except (tk.TclError, AttributeError):
            pass

    def _tx_meter_update(self):
        try:
            if not self._feature_ok("tx_sensors"):
                self.tx_meter_lbl.config(text="TX power: n/a on headless port", fg=C["dim"])
                return
            self.tx_meter_lbl.config(
                text=f"TX {self.tx_rms_w:.1f} W rms · {self.tx_peak_w:.1f} W pk · SWR {self.tx_swr:.1f}",
                fg=C["fg"])
        except (tk.TclError, AttributeError):
            pass

    def _tx_meter_reset(self):
        try:
            if self._feature_ok("tx_sensors"):
                self.tx_meter_lbl.config(text="TX power: -   SWR: -", fg=C["dim"])
            else:
                self.tx_meter_lbl.config(text="TX power: n/a on headless port", fg=C["dim"])
        except (tk.TclError, AttributeError):
            pass

    # ---------------- P0: echo handling for the new controls ----------------
    def _handle_extra(self, k, v):
        """Handle the echo frames of the P0 controls. Returns True when the key
        belongs here (the caller continues to the next key)."""
        try:
            if k == "band":
                p = str(v).split(",")
                if len(p) >= 2 and int(p[0]) == self._rx_index():
                    raw = p[1].strip()
                    name = next((b[0] for b in BANDS
                                 if b[0].lower() == raw.lower()), None)
                    if name:
                        self.server_band = name
                        if not getattr(self, "_loading", False):
                            self._band_busy = True
                            try:
                                self.band_var.set(name)
                            finally:
                                self._band_busy = False
                return True
            if k == "rx_volume":
                p = str(v).split(",")
                if len(p) >= 3 and int(p[0]) == self._rx_index() and int(p[1]) == 0:
                    self.rx_af_db = max(-60.0, min(0.0, float(p[2])))
                    self.rx_af_var.set(self.rx_af_db)
                    self._update_rx_af_label()
                return True
            if k == "mute":
                self._set_mute(str(v).strip().lower() == "true")
                return True
            if k == "sql_enable":
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    self.sql_on = p[1].strip().lower() == "true"
                    self.sql_var.set(self.sql_on)
                return True
            if k == "sql_level":
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    self.sql_level = max(-140, min(0, int(round(float(p[1])))))
                    self.sql_level_var.set(self.sql_level)
                    self._update_sql_label()
                return True
            if k in ("rit_enable", "xit_enable"):
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    on = p[1].strip().lower() == "true"
                    if k == "rit_enable":
                        self.rit_on = on
                        self.rit_var.set(on)
                    else:
                        self.xit_on = on
                        self.xit_var.set(on)
                return True
            if k in ("rit_offset", "xit_offset"):
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    hz = max(-9999, min(9999, int(round(float(p[1])))))
                    if k == "rit_offset":
                        self.rit_hz = hz
                        self._set_rit_entry()
                    else:
                        self.xit_hz = hz
                        self._set_xit_entry()
                return True
            if k == "rx_preamp_att_ex":
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    val = int(round(float(p[1])))
                    near = min([0, -10, -20, -30, -40, -50], key=lambda a: abs(a - val))
                    self.rx_preamp_att = near
                    self._preamp_busy = True
                    try:
                        self.preamp_var.set(str(near))
                    finally:
                        self._preamp_busy = False
                return True
            if k == "rx_step_att_ex":
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    self.rx_step_att = max(0, min(31, int(round(float(p[1])))))
                    self._set_step_att_entry()
                return True
            if k == "rx_step_att_enabled_ex":
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    self.rx_step_att_on = p[1].strip().lower() == "true"
                    self.step_att_var.set(self.rx_step_att_on)
                return True
            if k in ("rx_apf_enable", "rx_nf_enable"):
                p = str(v).split(",")
                if int(p[0]) == self._rx_index():
                    on = p[1].strip().lower() == "true"
                    if k == "rx_apf_enable":
                        self.rx_apf_on = on
                        self._paint_toggle_btn(self.apf_btn, on)
                    else:
                        self.rx_nf_on = on
                        self._paint_toggle_btn(self.nf_btn, on)
                return True
            if k == "vfo_lock":
                p = str(v).split(",")
                if len(p) >= 3 and int(p[0]) == self._rx_index() and int(p[1]) == 0:
                    self.vfo_lock_on = p[2].strip().lower() == "true"
                    self._paint_toggle_btn(self.vfo_lock_btn, self.vfo_lock_on)
                return True
            if k == "vfo_sync_ex":
                self.vfo_sync_on = str(v).strip().lower() == "true"
                self._paint_toggle_btn(self.vfo_sync_btn, self.vfo_sync_on)
                return True
            if k == "tx_profile_ex":
                name = str(v).strip()
                if name:
                    self.tx_profile = name
                    try:
                        self.tx_profile_var.set(name)
                    except tk.TclError:
                        pass
                return True
            if k == "tx_profiles_ex":
                self._set_tx_profiles(v)
                return True
            if k == "mon_enable":
                self.mon_on = str(v).strip().lower() == "true"
                self.mon_var.set(self.mon_on)
                return True
            if k == "mon_volume":
                try:
                    db = max(-60.0, min(0.0, float(str(v).strip())))
                except (ValueError, TypeError):
                    return True
                self.mon_db = db
                self.mon_vol_var.set(db)
                self._update_mon_label()
                return True
            if k == "tx_source":
                p = str(v).split(",")
                if len(p) >= 2:
                    fam = int(p[0])
                    sub = int(p[1]) != 0
                    if not getattr(self, "_is_full_tci", False):
                        fam = 0
                    self.tx_source_family = 1 if fam == 1 else 0
                    self.tx_source_sub = sub
                    self._update_tx_source_choices()
                    # SPLIT is its own server state (split_enable echo/poll); do
                    # not derive it from the tick here - the two arrive through
                    # different channels and used to fight over the button.
                    self._update_tx_freq_local()
                return True
            if k == "tx_frequency":
                try:
                    hz = int(float(str(v).strip()))
                    self._tx_freq_echo_hz = hz
                    self.tx_freq_hz = hz
                    self._update_tx_freq_label()
                except (ValueError, TypeError):
                    pass
                return True
            if k == "tx_frequency_ex":
                p = str(v).split(",")
                try:
                    hz = int(float(p[0]))
                    self._tx_freq_echo_hz = hz
                    self.tx_freq_hz = hz
                    if len(p) >= 2:
                        b = p[1].strip().lower()
                        if b.startswith("b"):
                            b = b[1:]
                        if b:
                            self.tx_band = b
                    self._update_tx_freq_label()
                except (ValueError, TypeError, IndexError):
                    pass
                return True
            if k == "rx_channel_sensors_ex":
                p = str(v).split(",")
                if len(p) >= 5 and int(p[0]) == self._rx_index():
                    chan = int(p[1])
                    if chan in (0, 1):
                        avg = float(p[3])
                        peak = float(p[4])
                        self.rx_meter_avg[chan] = avg
                        self.rx_meter_peak[chan] = peak
                        if chan == 0:
                            try:
                                self.sm_avg_lbl.config(
                                    text=f"S avg: {avg:.1f} pk: {peak:.1f}")
                            except (tk.TclError, AttributeError):
                                pass
                return True
        except (ValueError, TypeError, IndexError, tk.TclError):
            return True
        return False

    # ---------------- audio out ----------------
    def _open_output(self):
        self._audio_open_attempt = time.time()
        try:
            dev = self._find_dev(self._out_devs, self.out_dev_var.get()) \
                if hasattr(self, "out_dev_var") else None
            self._out_dev_index = dev          # pump-thread restarts use this
            kwargs = dict(samplerate=OUT_RATE, channels=2, dtype="float32",
                          blocksize=1024)
            if dev is not None:
                kwargs["device"] = dev
            self.out_stream = sd.OutputStream(**kwargs)
            self.out_stream.start()
            self._audio_stream_opened_at = time.time()
            self._last_audio_write_ok = time.time()
            if not getattr(self, "_pump_started", False):
                self._pump_started = True
                threading.Thread(target=self._audio_pump, daemon=True).start()
            self._audio_pump_error = None
            name = "default" if dev is None else self.out_dev_var.get()
            try:
                self.logprint(f"output device: {name}")
            except Exception:
                pass                        # never lose a working stream over a log line
        except Exception as e:
            self.out_stream = None
            self.logprint(f"audio out error: {e}")

    @staticmethod
    def _find_dev(devs, name):
        if not name or name.startswith("("):
            return None
        for i, n, _ in devs:
            if n == name:
                return i
        return None

    def _reopen_output(self):
        if self.out_stream:
            try:
                self.out_stream.stop(); self.out_stream.close()
            except Exception:
                pass
            self.out_stream = None
        self._open_output()

    def _open_output_from_pump(self):
        """Open a fresh output stream on the audio pump thread. NO Tk calls here:
        the Tk main loop is not running in this thread (logprint/variable access
        raise 'main thread is not in main loop' and would fail every rebuild)."""
        try:
            kwargs = dict(samplerate=OUT_RATE, channels=2, dtype="float32",
                          blocksize=1024)
            dev = getattr(self, "_out_dev_index", None)
            if dev is not None:
                kwargs["device"] = dev
            st = sd.OutputStream(**kwargs)
            st.start()
            self.out_stream = st
            self._audio_stream_opened_at = time.time()
            self._last_audio_write_ok = time.time()
            self._audio_pump_error = None
        except Exception as e:
            self.out_stream = None
            self._audio_pump_error = str(e)

    def _audio_stream_restart(self):
        """Pump-thread side of a rebuild: close/open on the same thread that
        writes, so a stalled output is never swapped under a live write()."""
        st = self.out_stream
        if st is not None:
            try:
                st.stop()
            except Exception:
                pass
            try:
                st.close()
            except Exception:
                pass
            self.out_stream = None
        self._open_output_from_pump()

    _AUDIO_WATCHDOG_S = 2.0

    def _audio_watchdog(self):
        """H2 audio fix: a stream opened before the console came up can be killed
        silently when Thetis takes/reconfigures the audio endpoint - PortAudio
        raises nothing, the WASAPI session just stops. While connected, notice a
        stalled stream and rebuild it on the pump thread."""
        if not self.connected:
            return
        now = time.time()
        if now - getattr(self, "_audio_wd_last", 0.0) < self._AUDIO_WATCHDOG_S:
            return
        self._audio_wd_last = now
        st = self.out_stream
        try:
            active = bool(getattr(st, "active", False))
        except Exception:
            active = True
        last_ok = getattr(self, "_last_audio_write_ok", 0.0)
        stalled = (st is None or not active
                   or (last_ok and now - last_ok > 3.0))
        if not stalled:
            return
        if now - getattr(self, "_audio_open_attempt", 0.0) < 5.0:
            return                       # a rebuild is already in flight
        if not getattr(self, "_audio_reopen_requested", False) \
                and now - getattr(self, "_audio_reopen_log_at", 0.0) > 30.0:
            self._audio_reopen_log_at = now
            self.logprint("audio output stalled - reopening the output device")
        self._audio_reopen_requested = True

    def _audio_pump(self):
        """Blocking audio writer on its own thread - immune to Tk/GIL stalls.
        sounddevice blocking write() has its own internal timing; this thread
        only needs to feed chunks slightly faster than real time."""
        CHUNK = 1024
        stereo_buf = np.zeros((CHUNK, 2), dtype=np.float32)
        while True:
            try:
                if getattr(self, "_audio_reopen_requested", False):
                    self._audio_reopen_requested = False
                    self._audio_stream_restart()
                    continue
                if self.out_stream is None:
                    time.sleep(0.1)
                    continue
                was_muted = getattr(self, "_muting_now", False)
                muted = (self.ptt
                         or getattr(self, "mox_active", False)
                         or time.time() < getattr(self, "_tx_mute_until", 0.0))
                if muted and not was_muted:
                    self.logprint("monitor muted (TX)")
                elif not muted and was_muted:
                    self.logprint("monitor resumed")
                self._muting_now = muted
                if muted:
                    # TX: mute the RX monitor - no self-hearing in the speakers.
                    # Keep muting briefly AFTER PTT release: the RF chain (IC-7100
                    # unkeying + AGC decay) still carries the tail of the
                    # transmission for ~1 s, which would play as an annoying
                    # echo of your own voice.
                    self.audio_blocks.clear()
                    self.audio_pos = 0
                    stereo = np.zeros((CHUNK, 2), dtype=np.float32)
                    try:
                        self.out_stream.write(stereo)
                        self._last_audio_write_ok = time.time()
                    except Exception:
                        pass
                    continue
                filled = 0
                while filled < CHUNK:
                    if not self.audio_blocks:
                        stereo_buf[filled:] = 0.0
                        break
                    blk = self.audio_blocks[0]
                    take = min(len(blk) - self.audio_pos, CHUNK - filled)
                    if take <= 0:
                        self.audio_blocks.popleft()
                        self.audio_pos = 0
                        continue
                    stereo_buf[filled:filled + take] = blk[self.audio_pos:self.audio_pos + take]
                    filled += take
                    self.audio_pos += take
                    if self.audio_pos >= len(blk):
                        self.audio_blocks.popleft()
                        self.audio_pos = 0
                # Branch H1: selection is done server-side (per-channel gain);
                # L and R now carry the same selected mix - play as delivered.
                stereo_buf[:, 0] *= self.volume
                stereo_buf[:, 1] *= self.volume
                try:
                    self.out_stream.write(stereo_buf)
                    self._last_audio_write_ok = time.time()
                except Exception:
                    time.sleep(0.05)
            except Exception:
                time.sleep(0.1)

    def _vol_changed(self, v):
        # The server-side slice AF gain is now Thetis-like (0.5), so the slider
        # is a plain output attenuator: 0..100 -> 0..1.2 (+1.6 dB max headroom)
        self.volume = (float(v) / 100.0) * 1.2

    def _txtail_entry(self, *_):
        # read the TEXT the user typed (the IntVar is not linked to the entry)
        try:
            ms = int(float(self.txtail_entry.get()))
        except (ValueError, tk.TclError):
            self.txtail_entry.delete(0, "end")
            self.txtail_entry.insert(0, str(int(self.tx_tail_s * 1000)))
            return
        ms = max(0, min(10000, ms))
        self.tx_tail_s = ms / 1000.0
        self.txtail_entry.delete(0, "end")
        self.txtail_entry.insert(0, str(ms))
        # visible acknowledgment: flash the entry text green + log the value
        try:
            self.txtail_entry.configure(foreground="#1a7f37")
            self.txtail_entry.after(900, lambda: self.txtail_entry.configure(
                foreground="#1a1f29"))
        except tk.TclError:
            pass
        self.logprint(f"TX tail set to {ms} ms")

    def _mic_changed(self, v):
        """Obsolete: the transmit level is the console microphone gain, driven by
        the TX row's MIC slider. Kept for compatibility with old settings."""
        pass

    # ---------------- TCI callbacks (ws thread) ----------------
    def tci_text(self, d):
        self.text_q.put(d)

    def tci_audio(self, data, rate, chans):
        # Branch H1 fix: keep STEREO (L = main, R = sub after server panning).
        # The old code kept only the left channel, so the subrx (panned right)
        # was silent. Resample both channels; the output stream is stereo and
        # the audio selection applies L/R gains at playback.
        if chans == 2:
            L = data[0::2]
            R = data[1::2]
        else:
            L = R = data
        if rate != OUT_RATE:
            n = int(len(L) * OUT_RATE / rate)
            L = resample(L, n)
            R = resample(R, n)
        self.audio_blocks.append(np.stack([L, R], axis=1))   # shape (n, 2)
        while len(self.audio_blocks) > 5:       # ~0.34 s hard cap = low latency
            self.audio_blocks.popleft()
            self.audio_pos = 0

    def tci_iq(self, data, rate):
        # Server streams ~750 tiny IQ frames/s (256 complex each). Keep a sliding
        # byte ring and emit one block per adaptive "hop": the FFT window is
        # chosen from the visible span (8192..131072 complex), the hop keeps the
        # spectrum updating several times a second. This is the client-side
        # equivalent of Thetis's high-resolution analyser: zoom reveals the
        # already-computed fine bins instead of blurring 256-sample packets.
        try:
            chunk = data.tobytes()
            self._iq_acc_bytes.extend(chunk)
            target = int(getattr(self, "_iq_fft_samples", 8192) or 8192)
            hop = int(getattr(self, "_iq_hop_samples", 4096) or 4096)
            target_bytes = target * 8       # interleaved float32 I/Q
            hop_bytes = hop * 8
            keep = target_bytes + 2 * hop_bytes
            if len(self._iq_acc_bytes) > keep:
                del self._iq_acc_bytes[:len(self._iq_acc_bytes) - keep]
            self._iq_new_bytes = getattr(self, "_iq_new_bytes", 0) + len(chunk)
            if len(self._iq_acc_bytes) >= target_bytes and self._iq_new_bytes >= hop_bytes:
                block = np.frombuffer(
                    bytes(self._iq_acc_bytes[-target_bytes:]), dtype="<f4")
                self._iq_new_bytes = 0
                if len(self._iq_acc_bytes) > target_bytes:
                    del self._iq_acc_bytes[:-target_bytes]
                ddc = self.pan.data_center_hz if self.pan.data_center_hz else self.freq_hz
                try:
                    self._iq_q.put_nowait((block, rate, float(ddc)))
                except Exception:
                    # UI stalled - drop the OLDEST block so new data keeps flowing
                    try:
                        self._iq_q.get_nowait()
                        self._iq_q.put_nowait((block, rate, float(ddc)))
                    except Exception:
                        pass
        except Exception:
            pass

    def tci_state(self, s):
        self.text_q.put({"__state__": s})

    def tci_chrono(self, length, rate):
        # Server paces TX audio: each chrono requests `length` interleaved values.
        with self.chrono_lock:
            self.chrono_reqs.append((length, rate))

    # ---- TX audio frame builder (WSJT-X style) ----
    def build_tx_audio_frame(self, mono, rate, chans):
        """Wrap mono float32 samples into a 64-byte-header TX_AUDIO_STREAM frame."""
        n = len(mono)
        if chans == 2:
            payload_vals = n * 2
            body = np.empty(n * 2, dtype="<f4")
            body[0::2] = mono
            body[1::2] = mono
        else:
            payload_vals = n
            body = mono
        words = [0] * 16                # 16 x uint32 = 64-byte TCI header
        words[0] = 0                    # receiver (TRX 0)
        words[1] = int(rate)
        words[2] = 3                    # TCISampleType.FLOAT32
        words[5] = int(payload_vals)    # length (interleaved value count)
        words[6] = 2                    # TCIStreamType.TX_AUDIO_STREAM
        words[7] = int(chans)
        hdr = struct.pack("<16I", *words)
        return hdr + body.astype("<f4").tobytes()

    TX_PREBUFFER_BLOCKS = 2      # silent start until this much mic audio is queued
    TX_MAX_QUEUE_BLOCKS = 8      # never let mic audio age more than this

    def _tx_queue_samples(self):
        """Samples of mic audio waiting. Call with mic_lock held."""
        if not self.tx_audio_q:
            return 0
        return sum(len(b) for b in self.tx_audio_q) - self.tx_pos

    def service_tx_audio(self):
        """Send mic audio blocks in response to chrono requests (called from UI poll)."""
        if not self.ptt or not self.connected or not self.client:
            with self.chrono_lock:
                self.chrono_reqs.clear()
            return
        while self.chrono_reqs:
            with self.chrono_lock:
                if not self.chrono_reqs:
                    break
                length, rate = self.chrono_reqs.popleft()
            chans = 1
            vals_needed = max(1, length) if chans == 1 else max(1, length // 2)
            if self.tuning:
                # TUNE: generated steady tone instead of the mic
                vals = self._tune_gen()[:vals_needed]
                frame = self.build_tx_audio_frame(vals, rate, chans)
                if self.client and self.client.loop:
                    self.client.send_binary(frame)
                continue
            # The device may open at its own rate (WASAPI mixer rate): then the
            # requested OUTPUT count needs mic_rate/rate times more INPUT samples.
            # Sending 44.1k-sourced samples labelled 48k makes the rig warble.
            mic_rate = getattr(self, "mic_rate", None)
            need_rs = bool(mic_rate) and abs(mic_rate - float(rate)) > 1.0
            want = (max(1, int(round(vals_needed * mic_rate / float(rate))))
                    if need_rs else vals_needed)
            # start with a short silence until the microphone has buffered a
            # couple of blocks: answering immediately from a half-empty queue
            # makes the stream stutter for the first fraction of a second, and a
            # capture device (especially MME) delivers in bursts.
            with self.mic_lock:
                avail = self._tx_queue_samples()
                while avail > self.TX_MAX_QUEUE_BLOCKS * want and self.tx_audio_q:
                    # bound the latency instead of letting audio age in the queue
                    dropped = self.tx_audio_q.popleft()
                    avail -= len(dropped)
                    self.tx_pos = 0
                if not self._tx_prefilled:
                    if avail >= self.TX_PREBUFFER_BLOCKS * want:
                        self._tx_prefilled = True
                    else:
                        vals = np.zeros(vals_needed, dtype=np.float32)
                        frame = self.build_tx_audio_frame(vals, rate, chans)
                        if self.client and self.client.loop:
                            self.client.send_binary(frame)
                        continue
            # gather mic samples (locked: the PortAudio thread appends)
            mono = bytearray()
            got = 0
            with self.mic_lock:
                while got < want and self.tx_audio_q:
                    blk = self.tx_audio_q[0]
                    take = min(len(blk) - self.tx_pos, want - got)
                    mono += blk[self.tx_pos:self.tx_pos + take].tobytes()
                    got += take
                    self.tx_pos += take
                    if self.tx_pos >= len(blk):
                        self.tx_audio_q.popleft()
                        self.tx_pos = 0
            vals = np.frombuffer(bytes(mono), dtype=np.float32)
            if len(vals) < want:
                # The microphone has not produced this block yet. NEVER answer a
                # chrono with a short frame: the server paces one block per
                # request, so a short frame is an audible gap (the reported
                # 'accrochages'). Pad instead - repeat the last sample when we
                # have data (no click), silence during the initial prefill.
                pad = want - len(vals)
                self.tx_underruns += 1
                fill = (np.full(pad, float(vals[-1]), dtype=np.float32)
                        if len(vals) else np.zeros(pad, dtype=np.float32))
                vals = np.concatenate([vals, fill])
            if need_rs:
                vals = resample(vals, vals_needed)   # exactly the requested count
            vals = np.clip(vals * self.mic_gain, -1.0, 1.0)
            frame = self.build_tx_audio_frame(vals, rate, chans)
            if self.client and self.client.loop:
                self.client.send_binary(frame)
            self._tx_audio_sent += 1

    # ---------------- connect ----------------
    RECONNECT_DELAY_MS = 3000
    RECONNECT_MAX_TRIES = 10

    def _schedule_reconnect(self):
        """After an unexpected drop, retry by itself: the session can vanish
        while the user is not looking, and PTT/Tune then do nothing at all.
        Bounded so a dead server is not hammered; a manual Disconnect cancels."""
        if getattr(self, "_manual_disconnect", False):
            return
        n = getattr(self, "_reconnect_tries", 0) + 1
        self._reconnect_tries = n
        if n > self.RECONNECT_MAX_TRIES:
            self.logprint("reconnect gave up after "
                          f"{self.RECONNECT_MAX_TRIES} attempts - click Connect")
            return
        self.logprint(f"reconnect attempt {n}/{self.RECONNECT_MAX_TRIES} in "
                      f"{self.RECONNECT_DELAY_MS // 1000}s")
        self.after(self.RECONNECT_DELAY_MS, self._do_reconnect)

    def _do_reconnect(self):
        if self.connected or getattr(self, "_manual_disconnect", False):
            return
        if self.client is not None:
            try:
                self.client.send("__close__")
            except Exception:
                pass
            self.client = None
        self.toggle_conn()

    # ---- TCI TRX: which audio stream of this connection the client uses ------
    # 50001 carries two (TRX 0 = RX1 / VFO A, TRX 1 = RX2 / VFO B); the headless
    # ports carry one receiver, always TRX 0. The receiver block follows the TRX.
    def _rx_index(self):
        """Receiver index for the channel-addressed commands: 0 = RX1 (VFO A),
        1 = RX2 (VFO B). Only 50001 TRX 1 can ever be 1."""
        return 1 if (self._trx_idx == 1 and getattr(self, "_is_full_tci", False)) else 0

    def _tx_filter_edges(self, mode=None, raw=None):
        """Thetis UpdateTXLowHighFilterForMode, from TCI's absolute TX filter.
        The RX filter must NOT be used here: DIGL/DIGU RX filters are centred on
        the 2210/1500 Hz click-tune offsets while the TX filter is simply
        -high..-low / low..high."""
        mode = (self.sub_mode if getattr(self, "tx_source_sub", False) else self.mode) if mode is None else mode
        lo, hi = raw if raw is not None else self.tx_filter_raw
        lo, hi = sorted((abs(float(lo)), abs(float(hi))))
        hi = max(hi, lo + 100.0)
        if mode in ("LSB", "DIGL", "CWL"):
            return (-hi, -lo)
        if mode in ("USB", "DIGU", "CWU", "DSB"):
            return (lo, hi)
        if mode in ("AM", "SAM", "FM"):
            return (-hi, hi)
        if mode == "DRM":
            return (7000.0, 17000.0)
        return (lo, hi)

    def _tx_window(self):
        """Where the transmitter's passband is on the panafall, for the two yellow
        crosshairs: the RXn window when SPLIT is off, the SubRXn window when SPLIT
        is on (the sub frequency is known even while SUB itself is off)."""
        edges = self._tx_filter_edges()
        hz = getattr(self, "tx_freq_hz", None)
        if hz:
            return (hz, edges[0], edges[1])
        if self.split and self.sub_hz:
            return (self.sub_hz, edges[0], edges[1])
        return (self.freq_hz, edges[0], edges[1])

    def _rx_window_tags(self):
        """H2: RX tags for this client's tuning windows. RX = connected receiver;
        the SubRX window is tagged only while Sub is on. No TX tag here (Thetis
        normal/full window own that)."""
        if not getattr(self, "connected", False):
            return []
        out = []
        try:
            center = getattr(self.pan, "center_hz", 0) or 0
            if center and self.pan.vfo_hz:
                out.append((self.pan.vfo_hz, self.pan.filt, "RX"))
            if self.sub_enabled and center and self.pan.sub_hz:
                out.append((self.pan.sub_hz, self.pan.sub_filt, "RX"))
        except Exception:
            pass
        return out

    def _refresh_rx_tag_labels(self):
        """H2: the RX badges in the two frequency rows follow connection/SUB."""
        if not hasattr(self, "rx_tag_lbl"):
            return
        try:
            self.rx_tag_lbl.config(text="RX" if self.connected else "")
            self.sub_rx_tag_lbl.config(
                text="RX" if (self.connected and self.sub_enabled) else "")
        except tk.TclError:
            pass

    def _rx_number(self):
        """Thetis receiver number for the labels: 50001 TRX 0 = RX1, 50001
        TRX 1 = RX2, and each headless port 5000N serves RXn. While connected it
        follows the connection, not the dropdown (a change needs a reconnect)."""
        if self.connected:
            port = getattr(self, "_connected_port", None) or int(self.rx_var.get().split()[0])
            return (1 + self._trx_idx) if port == 50001 else (port - 50000)
        port = int(self.rx_var.get().split()[0])
        trx = 1 if (port == 50001 and self.trx_var.get() == "TRX 1") else 0
        return (1 + trx) if port == 50001 else (port - 50000)

    def _vfo_addr(self):
        """vfo:<rx>,<chan>. Thetis tunes RX2 through VFOBFreq: rx 0, chan 1."""
        return "0,1" if self._rx_index() == 1 else "0,0"

    def _port_changed(self, *_a):
        """Only 50001 has TRX 1: headless ports force and grey TRX 0."""
        port = int(self.rx_var.get().split()[0])
        full = (port == 50001)
        if not full and self.trx_var.get() != "TRX 0":
            self.trx_var.set("TRX 0")
        self.trx_box.config(state="readonly" if full else "disabled")
        self._refresh_rx_headings()

    def _trx_changed(self, *_a):
        self._trx_idx = 1 if self.trx_var.get() == "TRX 1" else 0
        self._refresh_rx_headings()
        if self.connected and getattr(self, "_is_full_tci", False):
            self.logprint("TRX changed - Disconnect and Connect to apply")

    def _refresh_rx_headings(self):
        """Every receiver-named label follows the TRX / port selection."""
        if not hasattr(self, "sec_vfoa"):
            return
        n = self._rx_number()
        self.sec_vfoa.config(text=f"3 · RX{n} (reception)")
        self.sec_sub.config(text=f"4 · SubRX{n} (reception)")
        self.lbl_rx3.config(text=f"RX{n}")
        self.lbl_rx4.config(text=f"SubRX{n}")
        self.sm.set_label(f"RX{n}")
        self.sub_sm.set_label(f"SubRX{n}")
        self.sub_eq_btn.config(text=f"=RX{n}")
        self.tx_src_lbl.config(
            text=("TX on SubRX" if self.split else "TX on RX") + str(n))
        self._refresh_rx_tag_labels()

    def _station_send(self, what):
        """A click on one of the station pills: ask the SERVER to drive the console's
        own control (this client never talks to the amplifier or the tuner)."""
        if not self.connected:
            self.logprint("station block: no TCI connection")
            return
        if not self._feature_ok("station"):
            self.logprint("station blocks are 50001-only controls")
            return
        self.logprint("station: sending " + what + " (server drives the console)")
        if what == "amp_mode":
            self.send("amp_mode:" + ("standby" if self.amp["operate"] else "operate") + ";")
        elif what == "amp_pa":
            self.send("amp_pa:" + ("off" if self.amp["pa"] else "on") + ";")
        elif what == "amp_autotune":
            self.send("amp_autotune:" + ("off" if self.amp["autotune"] else "on") + ";")
        elif what == "mfj_relay":
            self.send("mfj_relay:" + ("off" if self.mfj["relay"] else "on") + ";")
        else:
            return
        self.send("amp_state;")
        self.send("mfj_state;")

    def _paint_station(self):
        """The console's own presentation: '?' while the state is unknown, the blue
        fill while a pill's function is on."""
        on_bg, off_bg = "#cfe0f5", "#e2e4ea"
        link = self.amp["link"]
        known = self.amp["known"]
        amp_txt = "AMP" if (known and self.amp["operate"]) else ("AMP ?" if not known else "AMP")
        pa_txt = "PA" if (known and self.amp["pa"]) else ("PA ?" if not known else "PA")
        self.amp_mode_btn.config(text=amp_txt, bg=on_bg if self.amp["operate"] else off_bg)
        self.amp_pa_btn.config(text=pa_txt, bg=on_bg if self.amp["pa"] else off_bg)
        self.amp_tune_btn.config(bg=on_bg if self.amp["autotune"] else off_bg)
        if not link:
            self.amp_lbl.config(text="not connected" if not self.connected else "link down",
                                fg=C["dim"] if not self.connected else C["red"])
        else:
            bits = ["operate" if self.amp["operate"] else "standby"]
            if self.amp["heating"]:
                bits.append("heating")
            if self.amp["cooling"]:
                bits.append("cooling")
            if self.amp["ptt"]:
                bits.append("TX")
            if self.amp["fault"]:
                bits.append("FAULT")
            self.amp_lbl.config(text=" ".join(bits), fg=C["dim"])
        if not self.connected:
            self.mfj_relay_btn.config(bg=off_bg)
            self.mfj_lbl.config(text="not connected", fg=C["dim"])
        elif not self.mfj["link"]:
            self.mfj_relay_btn.config(bg=off_bg)
            self.mfj_lbl.config(text="link down - no station controller on the console's COM port",
                                fg=C["red"])
        else:
            self.mfj_relay_btn.config(bg=on_bg if self.mfj["relay"] else off_bg)
            bits = ["relay " + ("on" if self.mfj["actual"] else "off")
                    + (" (requested on)" if self.mfj["relay"] and not self.mfj["actual"] else ""),
                    "cycle " + ("on" if self.mfj["cycle"] else "off")]
            if self.mfj["pttin"]:
                bits.append("PTT in")
            self.mfj_lbl.config(text=" ".join(bits), fg=C["dim"])

    # ------------------------------------------------------------------ server
    # ------------------------------------------------------------------ server
    # MiniTCI needs a TCI server to talk to. When the GUI console is closed there is
    # none, so connecting brings the headless one up by itself (Thetis.exe -tcionly
    # -autostart: no window, radio powered on), then connects to it. If any Thetis is
    # already running we never start a second one - the radio is single-owner.
    THETIS_EXE = os.environ.get("MINITCI_THETIS", r"C:\Thetis\Thetis.exe")

    def _port_open(self, timeout=0.4):
        try:
            port = int(self.rx_var.get().split()[0])   # the Receiver dropdown's choice
        except (ValueError, IndexError):
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout):
                return True
        except OSError:
            return False

    @staticmethod
    def _thetis_processes():
        """How many Thetis processes exist (any mode). -1 if it cannot be told."""
        try:
            import subprocess
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Thetis.exe"],
                                 capture_output=True, text=True,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return out.stdout.lower().count("thetis.exe")
        except Exception:
            return -1

    @staticmethod
    def _headless_thetis_pids():
        """PIDs of Thetis instances started with -tcionly. A GUI instance is never in
        this list, so it can never be stopped by a client disconnect."""
        try:
            import subprocess
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='Thetis.exe'\" | "
                 "Select-Object ProcessId,CommandLine | ConvertTo-Csv -NoTypeInformation"],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            pids = []
            for line in out.stdout.splitlines():
                if "-tcionly" in line:
                    first = line.split(",")[0].strip().strip('"')
                    if first.isdigit():
                        pids.append(int(first))
            return pids
        except Exception:
            return []

    def _stop_headless_server(self):
        """A manual Disconnect stops the headless server: it existed only to serve this
        client, and the radio and its eight ports have to be free for the GUI console."""
        pids = self._headless_thetis_pids()
        if self._spawned_server_pid and self._spawned_server_pid not in pids:
            pids.append(self._spawned_server_pid)
        if not pids:
            return
        try:
            import subprocess
            for pid in pids:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, text=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.logprint("headless Thetis stopped (pid %s) - the radio is free for the GUI console"
                          % ", ".join(str(x) for x in pids))
        except Exception as e:
            self.logprint(f"could not stop the headless Thetis: {type(e).__name__}: {e}")
        self._spawned_server_pid = None


    def _spawn_headless_server(self):
        """Start Thetis.exe -tcionly -autostart; return its pid (None on failure)."""
        try:
            import subprocess
            proc = subprocess.Popen([self.THETIS_EXE, "-tcionly", "-autostart"],
                                     cwd=os.path.dirname(self.THETIS_EXE),
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                                     | getattr(subprocess, "DETACHED_PROCESS", 0))
            self._spawned_server_pid = proc.pid
            return proc.pid
        except Exception as e:
            self.logprint(f"could not start Thetis: {type(e).__name__}: {e}")
            return None

    def _ensure_server(self):
        """Return True when a TCI server is answering, starting the headless one if
        the console is not running anywhere."""
        if self._port_open():
            return True
        running = self._thetis_processes()
        if running == 0:
            if not os.path.exists(self.THETIS_EXE):
                self.logprint("no TCI server and no " + self.THETIS_EXE + " - start Thetis yourself")
                return False
            self.logprint("no TCI server: starting headless Thetis ("
                          + self.THETIS_EXE + " -tcionly -autostart)")
            if self._spawn_headless_server() is None:
                return False
        else:
            self.logprint("Thetis is running but its TCI server is not answering yet - waiting")
        # the console needs a while before it listens
        for _ in range(60):
            self.update()
            time.sleep(0.75)
            if self._port_open():
                return True
        self.logprint("TCI server did not come up")
        return False


    # ---- H2: explicit server lifecycle (independent of Connect/Disconnect) ----
    def _start_server_clicked(self):
        if self._port_open():
            self.logprint("TCI server is already running")
            self._update_server_buttons()
            return
        if self._thetis_processes() != 0:
            self.logprint("Thetis is already running - waiting for its TCI server")
            self._server_starting = True
            self._server_wait_deadline = time.time() + 60
            self.after(500, self._server_wait_tick)
            return
        self.logprint("starting headless Thetis (" + self.THETIS_EXE
                      + " -tcionly -autostart)")
        self._server_starting = True
        try:
            self.server_start_btn.state(["disabled"])
            self.server_stop_btn.state(["!disabled"])
        except Exception:
            pass
        if self._spawn_headless_server() is None:
            self._server_starting = False
            self._update_server_buttons()
            return
        self._server_wait_deadline = time.time() + 75
        self.after(750, self._server_wait_tick)

    def _server_wait_tick(self):
        if self._port_open():
            self._server_starting = False
            self.logprint("TCI server is running")
            self._update_server_buttons()
            return
        if time.time() > getattr(self, "_server_wait_deadline", 0):
            self._server_starting = False
            self.logprint("TCI server did not come up")
            self._update_server_buttons()
            return
        self.after(750, self._server_wait_tick)

    def _stop_server_clicked(self):
        pids = self._headless_thetis_pids()
        if self._spawned_server_pid and self._spawned_server_pid not in pids:
            pids.append(self._spawned_server_pid)
        if not pids:
            if self._port_open():
                self.logprint("TCI server is a GUI console - not stopping it")
            else:
                self.logprint("no TCI server is running")
            self._update_server_buttons()
            return
        if self.client:
            self._manual_disconnect = True
            try:
                self.client.send("__close__")
            except Exception:
                pass
            self.client = None
            self._set_state("disconnected")
        try:
            import subprocess
            for pid in pids:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                               capture_output=True, text=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.logprint("headless Thetis stopped (pid %s) - press Start server to bring it back"
                          % ", ".join(str(x) for x in pids))
        except Exception as e:
            self.logprint(f"could not stop the headless Thetis: {type(e).__name__}: {e}")
        self._spawned_server_pid = None
        self._server_starting = False
        self.after(500, self._update_server_buttons)

    def _update_server_buttons(self):
        try:
            running = self._port_open()
        except Exception:
            running = False
        starting = getattr(self, "_server_starting", False)
        try:
            self.server_start_btn.state(
                ["disabled"] if (running or starting) else ["!disabled"])
            self.server_stop_btn.state(
                ["!disabled"] if (running or starting) else ["disabled"])
        except Exception:
            pass
        try:
            if starting:
                txt, col = "server: starting", C["dim"]
            elif running:
                txt, col = "server: running", C["green"]
            else:
                txt, col = "server: stopped", C["dim"]
            self.server_lbl.config(text=txt, fg=col)
        except Exception:
            pass

    def _on_app_close(self):
        # closing the app stops the headless server it used, so no orphan Thetis
        # is left behind; a GUI console is never stopped.
        try:
            if self._headless_thetis_pids() or self._spawned_server_pid:
                self.logprint("closing: stopping the headless TCI server")
                self._stop_headless_server()
            else:
                self.logprint("closing: a GUI console is left running")
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    def _clear_audio_output(self):
        """Drop queued RX audio so a disconnect cannot leave a second of sound
        playing after the UI says it is not connected."""
        try:
            self.audio_blocks.clear()
            self.audio_pos = 0
        except Exception:
            pass

    def toggle_conn(self):
        if self.client:
            self._manual_disconnect = True      # a click, not a drop
            try:
                self.client.send(f"audio_stop:{self._trx_idx};")
                self.client.send(f"iq_stop:{self._rx_index()};")
            except Exception:
                pass
            self.client.send("__close__")
            self.client = None
            self._clear_audio_output()
            # H2: Disconnect only closes the websocket. The Start/Stop server
            # buttons own the server lifecycle, so switching receiver ports no
            # longer restarts the radio.
            self._set_state("disconnected")
            self._update_server_buttons()
            return
        # H2 (user 2026-11-28): Connect never starts a TCI server. The
        # Start/Stop server buttons are the only server lifecycle; Connect just
        # opens the websocket to a port that is already being served.
        if not self._port_open():
            self.logprint("no TCI server is running - press Start server first")
            self._set_state("disconnected")
            self._update_server_buttons()
            return

        self._manual_disconnect = False
        port = int(self.rx_var.get().split()[0])
        if port == 50002:
            self.logprint("50002 is the RX2 headless front-end (same DDC as console "
                          "RX2); for the console's own RX2 use 50001 TRX 1")
        self._is_full_tci = (port == 50001)  # Phase -1a: port detect
        # TRX from the selector; headless ports have TRX 0 only
        self._connected_port = port
        self._trx_idx = 1 if self.trx_var.get() == "TRX 1" else 0
        if not self._is_full_tci:
            self._trx_idx = 0
            if self.trx_var.get() != "TRX 0":
                self.trx_var.set("TRX 0")   # the row must show what is in use
        self._refresh_rx_headings()
        if self._trx_idx == 1:
            self.logprint("TRX 1 = RX2 audio; the sub block below drives SubRX2")
        self.text_q = queue.Queue()
        self._iq_q = queue.Queue(maxsize=8)
        self.chrono_reqs = collections.deque()
        self.tx_audio_q = collections.deque(maxlen=64)
        self.mic_blocks = 0
        self.tx_underruns = 0
        self._tx_audio_sent = 0
        self.tx_pos = 0
        self._iq_acc_bytes = bytearray()
        self._last_draw = 0.0
        self._pan_job_q = queue.Queue(maxsize=4)
        self._pan_thread_started = False
        self._spawned_server_pid = None    # the headless Thetis this client started, if any
        c = TciClient(port)
        self.client = c
        self._set_state("connecting")      # set UI state BEFORE the thread can race us
        c.start(self.tci_text, self.tci_audio, self.tci_iq, self.tci_state,
                self.tci_chrono)

    def _set_state(self, s):
        # H1: a control that can only act through the console must not look live without one
        _live = (s == "connected")
        for _w in (getattr(self, "sub_eq_btn", None), getattr(self, "pa_drive_slider", None),
                   getattr(self, "ant_tune_slider", None)):
            if _w is not None:
                try:
                    _w.config(state="normal" if _live else "disabled")
                except tk.TclError:
                    pass

        if s != "connected":
            # H1: a drive percentage belongs to the console, not to us - show nothing
            # until the console sends its own, so a stale default cannot look real
            for lbl in (getattr(self, "pa_drive_lbl", None), getattr(self, "ant_tune_lbl", None)):
                if lbl is not None:
                    try:
                        lbl.config(text="-")
                    except tk.TclError:
                        pass
        if s == "connected":
            self.connected = True
            self._reconnect_tries = 0
            self.pan.filter_edges_enabled = True
            # H2 audio: the stream was opened before the console existed (the
            # auto-started headless Thetis changes the audio endpoint); rebuild it
            # now so a silently dead stream cannot mute the whole session.
            self._audio_reopen_requested = True
            self._audio_wd_last = 0.0
            self.conn_btn.config(text="Disconnect")
            self.state_lbl.config(text="● connected" + ("" if getattr(self, "_is_full_tci", False) else " · headless"), fg=C["green"])
            self.send("iq_samplerate;")   # follow the server's own IQ rate
            self.send(f"iq_start:{self._rx_index()};")
            self.send(f"audio_start:{self._trx_idx};")
            self.send("amp_state;")       # the station blocks, if the console has them
            self.send("mfj_state;")
            self.send("rx_sensors_enable:true,250;")
            # TX sensors carry Thetis's own microphone reading in dBm, which the
            # S-meter shows while transmitting instead of a local guess
            self.send("tx_sensors_enable:true,250;")
            # Never push stored state on connect. With a TRX selector the stored
            # value belongs to the OTHER receiver, and a headless DDC is now shared
            # with the console's full-window GUI (the GUI cell and this TCI port are
            # front-ends to the SAME receiver). Read the receiver's current VFO, mode
            # and filter and adopt them; push only what the operator changes later.
            if getattr(self, "_is_full_tci", False):
                self.send(f"vfo:{self._vfo_addr()};")        # read: adopt the console's VFO
                self.send(f"modulation:{self._rx_index()},{self.mode};")
                lo, hi = self.pan.filt
                self._send_filter_band(lo, hi)
            else:
                self.send(f"vfo:{self._vfo_addr()};")        # read: adopt the shared receiver's VFO
                self.send(f"modulation:{self._rx_index()};")
                self.send(f"rx_filter_band:{self._rx_index()};")
            # Phase -1a: full TCI (port 50001) uses rx_ctun_ex instead of ctun
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_ctun_ex:{self._rx_index()},{str(self.ctun_var.get()).lower()};")
                self._txdsp_query()   # mic gain / COMP / DXP / VOX from the console
                self.send("tune_drive:0;")   # console transmit power during Tune
                # the SubVFOA's own DSP state, so both apps start in step
                self.send(f"sub_mode:{self._rx_index()};")
                self.send(f"sub_filter:{self._rx_index()};")
                self.send(f"sub_agc_mode:{self._rx_index()};")
                self.send(f"sub_agc_gain:{self._rx_index()};")
                self._vox_mic_keep()
            else:
                self.send(f"ctun:0,{str(self.ctun_var.get()).lower()};")
            # The sub's own state is adopted below (subrx_state); a local default
            # of B = A + 2 kHz is only used when neither side has a frequency yet.
            if not self.sub_hz:
                self.sub_hz = self.freq_hz + 2000
            if getattr(self, "_is_full_tci", False):
                # 50001: rx_channel_enable for sub-channel, vfoasub for freq.
                # TRX 1 IS RX2: its VFO (vfo:0,1) and its audio only exist while RX2
                # is enabled in the console - with RX2 off that address silently
                # retunes RX1's sub-channel, which made the band change look dead.
                if self._rx_index() == 1:
                    if self.rx2_enabled is False:
                        self.logprint("TRX 1: RX2 was off in Thetis - switching it on")
                    self.send("rx_channel_enable:1,0,true;")
                if self.sub_enabled:
                    self.send(f"rx_channel_enable:{self._rx_index()},1,true;")
                # SubRX2 must FOLLOW the console's SubVFO B, never overwrite it:
                # ask for it, ask again once the enables above have landed, and
                # only place B locally if the console has no sub frequency to give.
                self._sub_awaiting_read = True
                self.send(f"vfoasub:{self._rx_index()};")
                self.send(f"sub_follow:{self._rx_index()};")   # the follow pill, where the server has one
                self.after(700, self._sub_second_read)
                self.after(1600, self._sub_read_fallback)
            else:
                # the sub belongs to the shared receiver too: read its state
                # (enabled/frequency/mode/filter/balance) and adopt it from the
                # subrx_state handler. Never push stored state at connect.
                self.send("subrx_state:0;")
                self.send("sub_follow:0;")
                if self._feature_ok("sub_agc"):
                    self.send("sub_agc_mode:0;")
                    self.send("sub_agc_gain:0;")
                self._txdsp_query()
                self._sub_poll_start()
            if self.split:
                self.send("split_enable:0,true;")
            # route audio per the saved main/sub/both selection - NOT the raw
            # balance slider (which only matters in 'both' mode)
            self._apply_audio_selection(force=True)
            # ---- P0: capability gating + normal-window parity queries ----
            self._apply_capabilities()
            self._update_tx_source_choices()
            self.send("tx_source;")
            self.send("tx_frequency;")
            if self._is_full_tci:
                self.send(f"band:{self._rx_index()};")
                self.send("mute;")
                self.send(f"rx_volume:{self._rx_index()},0;")
            if self._feature_ok("sql"):
                self.send(f"sql_enable:{self._rx_index()};")
                self.send(f"sql_level:{self._rx_index()};")
            if self._feature_ok("rit"):
                self.send(f"rit_enable:{self._rx_index()};")
                self.send(f"rit_offset:{self._rx_index()};")
                self.send(f"xit_enable:{self._rx_index()};")
                self.send(f"xit_offset:{self._rx_index()};")
            if self._feature_ok("preamp"):
                self.send(f"rx_preamp_att_ex:{self._rx_index()};")
                self.send(f"rx_step_att_enabled_ex:{self._rx_index()};")
                self.send(f"rx_step_att_ex:{self._rx_index()};")
                self.send(f"rx_apf_enable:{self._rx_index()};")
                self.send(f"rx_nf_enable:{self._rx_index()};")
                self.send(f"vfo_lock:{self._rx_index()},0;")
                self.send("vfo_sync_ex;")
            if self._feature_ok("tx_filter"):
                self.send("tx_filter_band_ex;")
            if self._feature_ok("tx_profile"):
                self.send("tx_profiles_ex;")
                self.send("tx_profile_ex;")
            if self._feature_ok("monitor"):
                self.send("mon_enable;")
                self.send("mon_volume;")
            self._tx_meter_reset()
            self.logprint("P0 normal-window controls: " + ("full set" if self._is_full_tci
                          else "headless port - 50001-only controls disabled"))
            if getattr(self, "_is_full_tci", False):
                # 50001: MiniTCI is the AGC master. Push saved state to Thetis.
                # agc_gain is the unified gain path (server routes it through the
                # console AGC-T control, which applies the right parameter for
                # the current mode: fixed gain in Fixed, max gain in auto modes).
                self.send(f"agc_mode:{self._rx_index()},{self._agc_mode_to_tci(self.agc_var.get())};")
                self.send(f"agc_gain:{self._rx_index()},{int(self.agc_gain_var.get())};")
            elif self.agc_var.get() == "OFF":
                self.send("agc_auto_ex:0,false;")
                self.send(f"agc_gain:0,{int(self.agc_gain_var.get())};")
            else:
                self.send(f"agc_mode:0,{self._agc_mode_to_tci(self.agc_var.get())};")
                self.send("agc_auto_ex:0,true;")
        elif s == "connecting":
            self.conn_btn.config(text="Cancel")
            self.state_lbl.config(text="● connecting…", fg=C["tune"])
        else:
            was = self.connected
            self.connected = False
            self._sub_poll_stop()
            self.pan.filter_edges_enabled = False
            self.pan.hover_edge = None
            self.pan._draw_filter_edges()
            if self.ptt or getattr(self, "tuning", False):
                # the socket is gone: nothing can be sent any more, so drop every
                # local TX state instead of showing a key that no longer exists
                self.logprint("session lost while transmitting - clearing TX state")
                self.ptt = False
                self.tuning = False
                self.tune_active = False
                self._key_requested = False
                self._vox_keyed = False
                self._key_false_since = None
                self._tx_visuals()
            self.conn_btn.config(text="Connect")
            self.state_lbl.config(text="● disconnected", fg=C["dim"])
            self._apply_capabilities()
            if was and not self._manual_disconnect:
                self.logprint("connection lost - reconnecting automatically")
                self._schedule_reconnect()
            else:
                self.logprint("disconnected")

    # ---------------- poll queue ----------------
    def _poll_inner(self):
        # TX audio FIRST, before the display/FFT work: the server paces one audio
        # block per chrono request, so answering late starves the TX chain. Tune
        # tolerated the delay because it synthesises its tone on demand; the mic
        # path reads a queue and is the one that stutters when serviced late.
        self.service_tx_audio()
        try:
            for _ in range(300):
                item = self.text_q.get_nowait()
                if "__state__" in item:
                    self._set_state(item["__state__"])
                elif "__error__" in item:
                    self.logprint("error: " + str(item["__error__"]))
                    self._set_state("disconnected")
                else:
                    self._handle(item)
        except queue.Empty:
            pass

        try:
            self._audio_watchdog()
        except Exception:
            pass

        if time.time() - getattr(self, "_server_ui_last", 0.0) > 2.0:
            self._server_ui_last = time.time()
            try:
                self._update_server_buttons()
            except Exception:
                pass

        # P1: the station blocks are polled so the AMP/MFJ pills follow asynchronous
        # state changes (both 50001 and the headless ports answer amp_state/mfj_state).
        if (self.connected and self._feature_ok("station")
                and time.time() - getattr(self, "_station_poll_last", 0.0) > 1.0):
            self._station_poll_last = time.time()
            try:
                self.send("amp_state;")
                self.send("mfj_state;")
            except Exception:
                pass

        # P2/H2: TX source, TX frequency, SUB and SPLIT follow the console.
        # Full TCI: 0.5 s (console SUB/SPLIT toggles have no push frame). Headless:
        # 2 s (subrx_state has its own faster poll).
        _sync_dt = 0.5 if getattr(self, "_is_full_tci", False) else 2.0
        if self.connected and time.time() - getattr(self, "_tx_poll_last", 0.0) > _sync_dt:
            self._tx_poll_last = time.time()
            try:
                self._poll_console_state()
            except Exception:
                pass
        if time.time() - getattr(self, "_tx_ui_last", 0.0) > 0.25:
            self._tx_ui_last = time.time()
            try:
                self._update_tx_freq_local()
            except Exception:
                pass

        try:
            data, rate, dcenter = self._iq_q.get_nowait()
            if rate and int(rate) != int(self.pan.rate):
                self._apply_iq_rate(rate, ui=False)
            now2 = time.time()
            if now2 - getattr(self, "_last_draw", 0) > 0.08:   # ~12 fps max
                self._last_draw = now2
                # drain to the newest block (skip stale ones), then compute + blit
                # synchronously: pan.update is pure numpy (~5ms at 8192 samples),
                # and _blit needs the result immediately - a worker thread here
                # races the blit and paints nothing on first connect.
                data2, rate2, dc2 = data, rate, dcenter
                while True:
                    try:
                        data2, rate2, dc2 = self._iq_q.get_nowait()
                    except queue.Empty:
                        break
                if int(rate2) != int(self.pan.rate):
                    self._apply_iq_rate(rate2, ui=False)
                self.pan.update(data2, dc2)
                self.pan._blit()
        except (queue.Empty, AttributeError):
            pass

        self._check_key_watchdog()
        # keep the microphone in step with VOX: an armed detector must always have
        # an open input, however the stream was lost (release, device error)
        self._vox_mic_keep()
        self._vox_tick()
        self._draw_smeter()
        self.after(50, self._poll_safe)

    def _poll_safe(self):
        """Exception-proof: a bug in _poll must never kill the UI loop."""
        try:
            self._poll_inner()
        except Exception:
            import traceback
            self.logprint("poll error: " + traceback.format_exc(limit=2))
            self.after(200, self._poll_safe)

    def _pan_thread(self):
        """Single long-lived worker: FFT + waterfall roll, no thread churn."""
        while True:
            try:
                data = self._pan_job_q.get()
                if data is None:
                    continue
                self.pan.update(data)
            except Exception:
                pass

    def _start_pan_thread(self):
        if not getattr(self, "_pan_thread_started", False):
            self._pan_thread_started = True
            self._pan_job_q = queue.Queue(maxsize=4)
            threading.Thread(target=self._pan_thread, daemon=True).start()

    def _handle(self, d):
        for k, v in d.items():
            if self._handle_extra(k, v):
                continue
            if k in ("rx_nr_enable", "rx_nr_enable_ex",
                     "rx_anf_enable", "rx_nb_enable", "rx_bin_enable",
                     "sub_nr", "sub_nr_enable_ex", "sub_anf", "sub_snb",
                     "sub_bin") and v:
                p = str(v).split(",")
                try:
                    if len(p) >= 2 and int(p[0]) == self._rx_index():
                        on = p[1].strip().lower() == "true"
                        if k.endswith("_ex"):
                            # rx_nr_enable_ex / sub_nr_enable_ex: <rx>,<on>,<nr>
                            nr_mode = int(p[2]) if len(p) >= 3 else (1 if on else 0)
                            if k.startswith("sub_"):
                                self.sub_nr_mode = nr_mode if on else 0
                                self.sub_noise["nr"] = self.sub_nr_mode > 0
                            else:
                                self.rx_nr_mode = nr_mode if on else 0
                                self.rx_noise["nr"] = self.rx_nr_mode > 0
                        elif k in ("rx_nr_enable", "sub_nr"):
                            mode = 1 if on else 0
                            if k == "sub_nr":
                                # preserve a known NR type on a bare "on" echo
                                self.sub_nr_mode = mode or 0
                                self.sub_noise["nr"] = on
                            else:
                                self.rx_nr_mode = mode
                                self.rx_noise["nr"] = on
                        elif k.startswith("rx_"):
                            self.rx_noise[{"rx_anf_enable": "anf",
                                           "rx_nb_enable": "nb",
                                           "rx_bin_enable": "bin"}[k]] = on
                        else:
                            self.sub_noise[{"sub_anf": "anf",
                                            "sub_snb": "snb",
                                            "sub_bin": "bin"}[k]] = on
                        self._refresh_noise_buttons()
                except (ValueError, IndexError, KeyError):
                    pass
                continue
            if k == "subrx_state" and v:
                p = v.split(",")
                if len(p) >= 7:
                    try:
                        st = p[1].lower() == "true"
                        if st != self.sub_enabled:
                            # adopt the receiver's real enable state - the console
                            # may have switched it, or this is the reconnect follow-up
                            self.sub_enabled = st
                        srv_hz = int(float(p[2]))
                        if srv_hz > 0:
                            self.sub_hz = srv_hz       # keep local default if server never set one
                        self.sub_mode = p[3].strip().upper()
                        fl, fh = int(p[4]), int(p[5])
                        if fh > fl:
                            self.sub_filt = (fl, fh)
                        try: self.bal_var.set(float(p[6]))
                        except Exception: pass
                        # show the adopted state even while the sub is off: the
                        # widgets must match the receiver when it is switched on
                        self.pan.sub_filt = self.sub_filt
                        self._sub_filter_entries_set(self.sub_filt)
                        self._sub_sync_filtw_slider(self.sub_filt)
                        self._submode_busy = True
                        try:
                            self.submode_var.set(self.sub_mode)
                        finally:
                            self._submode_busy = False
                        self._sub_refresh_ui()
                    except ValueError:
                        pass
                continue
            if k == "ctun" and v:
                self.logprint(f"CTUN state echo: {v}")
                continue
            # Phase -1a: rx_ctun_ex is the 50001 full-TCI equivalent of ctun
            if k == "rx_ctun_ex" and v:
                p = str(v).split(",")
                try:
                    st = p[1].strip().lower() == "true" if len(p) > 1 else False
                    self.ctun_var.set(st)
                except Exception:
                    pass
                continue
            if k == "rx_channel_enable" and v:
                # 50001: rx_channel_enable:<rx>,<chan>,<bool> — CHANNEL-ADDRESSED.
                # The banner carries RX1 and RX2; a TRX0 client must ignore RX2's
                # sub (and vice versa), or the last (RX2 off) frame always wins.
                p = str(v).split(",")
                try:
                    rx_i = int(p[0]); chan_i = int(p[1])
                except (ValueError, IndexError):
                    continue
                if rx_i != self._rx_index() or chan_i != 1:
                    continue
                st = p[2].strip().lower() == "true"
                if st != self.sub_enabled:
                    self.sub_enabled = st
                    self.logprint(f"Sub {'on' if st else 'off'} (SubRX{self._rx_number()})")
                    self._sub_refresh_ui()
                continue
            if k == "amp_state" and v:
                # amp_state:<link>,<known>,<operate>,<pa>,<autotune>,<heating>,<cooling>,<ptt>,<fault>;
                p = str(v).split(",")
                if len(p) >= 9:
                    try:
                        for name, val in zip(("link", "known", "operate", "pa", "autotune",
                                              "heating", "cooling", "ptt", "fault"), p[:9]):
                            self.amp[name] = int(val)
                        self._paint_station()
                    except ValueError:
                        pass
                continue
            if k == "mfj_state" and v:
                # mfj_state:<link>,<relay>,<relayActual>,<powercycle>,<pttin>,<debounce>;
                p = str(v).split(",")
                if len(p) >= 6:
                    try:
                        self.mfj["link"], self.mfj["relay"] = int(p[0]), int(p[1])
                        self.mfj["actual"], self.mfj["cycle"] = int(p[2]), int(p[3])
                        self.mfj["pttin"], self.mfj["deb"] = int(p[4]), int(p[5])
                        self._paint_station()
                    except ValueError:
                        pass
                continue

            if k in ("start", "stop"):
                # TCI power state - the console sends start; when it powers up (the
                # initial radio state carries it, and every change is broadcast)
                self.power_on = (k == "start")
                self.logprint("radio " + ("ON" if self.power_on
                                          else "OFF - press POWER to switch the radio on"))
                if self.power_on and getattr(self, "_tune_waiting_power", False):
                    self._tune_waiting_power = False
                    self.after(700, self._tune_after_power_on)
                continue

            if k == "rx_enable" and v:
                # rx_enable:<rx>,<bool> - the console's receiver state. While RX2 is
                # off, the TRX 1 address (vfo:0,1) is really RX1's sub-channel.
                try:
                    p = str(v).split(",")
                    if int(p[0]) == 1:
                        was, self.rx2_enabled = self.rx2_enabled, (p[1].strip().lower() == "true")
                        if (was is True and not self.rx2_enabled and self.connected
                                and getattr(self, "_is_full_tci", False) and self._rx_index() == 1):
                            self.logprint("RX2 was switched off in Thetis - TRX 1 has no audio")
                        if (was is False and self.rx2_enabled and self.connected
                                and getattr(self, "_is_full_tci", False) and self._rx_index() == 1):
                            # RX2 just came on in Thetis: pick up its VFO and its sub
                            # now, so TRX 1 lands on what the console is showing.
                            self.logprint("RX2 turned on in Thetis - following RX2 and SubRX2")
                            self.send("vfo:0,1;")
                            self._sub_awaiting_read = True
                            self.send("vfoasub:1;")
                except (ValueError, IndexError):
                    pass
                continue
            if k == "vfoasub" and v:
                # vfoasub:<rx>,<freqHz> - RX1's sub-channel (rx 0) or RX2's own sub
                # (rx 1 = TRX 1). Address-checked: with RX2 off the console's VFO-B
                # field still carries RX1's sub value, which is not ours to show.
                try:
                    p = str(v).split(",")
                    if len(p) >= 2 and int(p[0]) == self._rx_index():
                        hz = int(p[1])
                        if hz > 0:
                            # the console's SubVFO B is authoritative: follow it as it
                            # stands - no band filter, since the server only answers
                            # while RX2's own sub receiver is actually in use.
                            self._sub_awaiting_read = False
                            self.sub_hz = hz
                            self._sub_refresh_ui()
                except (ValueError, IndexError):
                    pass
                continue
            if k == "subrx":
                # server echo: subrx:0,<bool>; (v = "<trx>,<bool>")
                p = str(v).split(",")
                st = p[-1].strip().lower() == "true"
                if st and not self.sub_enabled:
                    self.sub_enabled = True
                    self.logprint("SubRX on (VFO B)")
                elif not st and self.sub_enabled:
                    self.sub_enabled = False
                    self.logprint("SubRX off (refused or released)")
                self._sub_refresh_ui()
                continue
            if k == "split_enable":
                # split_enable:<rx>,<bool>; the banner carries both RX1 and RX2
                # (RX2 false while RX2 is off). Ignore the other receiver's frame.
                p = str(v).split(",")
                try:
                    rx_i = int(p[0])
                    st = p[-1].strip().lower() == "true"
                except (ValueError, IndexError):
                    continue
                if rx_i != self._rx_index():
                    continue
                self._split_set(st)
                self.logprint(f"SPLIT {'on' if st else 'off'}")
                continue
            if k == "vfo" and v:
                            p = v.split(",")
                            # Branch H1: vfo:1,0,<hz> = VFO B echo (headless only —
                            # on 50001 vfo:1 is VFOBFreq/RX2, not the sub-frequency)
                            if len(p) >= 3 and p[0] == "1" and not getattr(self, "_is_full_tci", False):
                                try:
                                    self.sub_hz = int(float(p[2]))
                                    self._sub_refresh_ui()
                                except ValueError:
                                    pass
                                continue
            if k == "sub_mode" and v:
                # echo format: sub_mode:<trx>,<MODE>; - take the mode token
                mode_in = str(v).split(",")[-1].strip().upper()
                if mode_in in MODES:
                    self._submode_busy = True
                    try:
                        if mode_in != self.sub_mode:
                            self.logprint(f"Sub mode echo: {mode_in}")
                        self.sub_mode = mode_in
                        self.submode_var.set(mode_in)
                    finally:
                        self._submode_busy = False
                continue
            if k == "sub_filter" and v:
                # echo format: sub_filter:<trx>,<lo>,<hi>; - skip the trx index
                p = str(v).split(",")
                if len(p) >= 3:
                    try:
                        fl, fh = int(p[1]), int(p[2])
                        if fh > fl:
                            self.sub_filt = (fl, fh)
                            self.pan.sub_filt = self.sub_filt
                            self._sub_filter_entries_set(self.sub_filt)
                            self._sub_sync_filtw_slider(self.sub_filt)
                    except ValueError:
                        pass
                continue
            if k == "sub_agc_mode" and v:
                # echo format: sub_agc_mode:<trx>,<token>;
                name = self._agc_mode_from_tci(str(v).split(",")[-1].strip().lower())
                self._sub_agc_busy = True
                try:
                    self.sub_agc_var.set(name)
                finally:
                    self._sub_agc_busy = False
                continue
            if k == "sub_agc_gain" and v:
                # echo format: sub_agc_gain:<trx>,<dB>; (sub rx only)
                p = str(v).split(",")
                if len(p) >= 2:
                    try:
                        gain = int(float(p[1]))
                    except ValueError:
                        continue
                    self._sub_agc_gain_busy = True
                    try:
                        self.sub_agc_gain_var.set(gain)
                    finally:
                        self._sub_agc_gain_busy = False
                    self._update_sub_agc_gain_label()
                continue
            if k == "probe":
                # Thetis TX-chain probe (once/s while we transmit):
                # q=queued TCI samples in Thetis, calls/samps=pulls into the TX DSP,
                # cyc=TX DSP cycles, tci=1 if TCI is the TX source, in/out=RMS at
                # the WDSP input/output, outdev/outrms=frames+RMS to the TX Out device
                self.logprint("probe " + str(v))
                continue
            if k == "vfo" and v:
                p = v.split(",")
                if len(p) >= 3:
                    try:
                        rx_i, chan_i, hz = int(p[0]), int(p[1]), float(p[2])
                    except ValueError:
                        rx_i = chan_i = -1
                        hz = 0.0
                    # ONLY receiver 0 / channel 0 is VFO A. The 50001 server also
                    # broadcasts vfo:0,1,<hz> for VFOBFreq, and when RX2 is off
                    # VFO B IS the sub-channel - consuming it here dragged VFO A
                    # (and its panadapter marker) onto the sub frequency.
                    # Which (rx, channel) carries THIS client's receiver?
                    #   TRX 0 -> rx 0 / chan 0 (RX1's VFO A).
                    #   TRX 1 -> RX2: its VFO arrives as vfo:0,1 (VFOBFreq) while RX2
                    #            is on, and as vfo:1,0 (RX2's own channel). With RX2
                    #            off, vfo:0,1 is RX1's sub-channel and not ours to take.
                    if self._rx_index() == 1:
                        rx2_live = self.rx2_enabled is not False
                        is_mine = rx2_live and ((rx_i == 0 and chan_i == 1)
                                                or (rx_i == 1 and chan_i == 0))
                    else:
                        is_mine = rx_i == 0 and chan_i == 0
                    if is_mine:
                        self.freq_hz = int(hz)
                        self._fmt_freq()
                        self.pan.vfo_hz = hz
                        self._track_band_from_freq()
                        # Branch H1: data_center_hz belongs to the DDC (dds echo),
                        # NOT to A - under CTUN A floats inside the DDC and must
                        # not drag the data placement with it.
            elif k == "dds" and v:
                # dds:<rx>,<hz> - CHANNEL-ADDRESSED. Only rx 0 is this client's
                # display centre. With RX2 disabled Thetis still tracks
                # CentreRX2Frequency, and setting VFOBFreq (the sub-channel when
                # RX2 is off) drives it: that fires dds:1,<sub>, which a
                # last-field parse put at the centre of the panadapter.
                p = str(v).split(",")
                try:
                    rx_i = int(p[0])
                    dds_hz = float(p[-1])
                except (ValueError, IndexError):
                    rx_i, dds_hz = -1, 0.0
                if rx_i == self._rx_index():
                    try:
                        # The full TCI server (port 50001) reports DDS shifted
                        # by the CW pitch: TCIServer.sendDDS() adds
                        # GetDSPcwPitchShiftToZero() (+CWPitch CWL, -CWPitch
                        # CWU). The headless servers report the raw centre.
                        # Remove that convention offset before using dds as the
                        # physical centre of the IQ data.
                        dds_shift = (self._cw_display_shift()
                                     if getattr(self, "_is_full_tci", False)
                                     else 0.0)
                        actual = dds_hz - dds_shift
                        self._tci_dds_raw_hz = dds_hz
                        self._tci_dds_actual_hz = actual
                        self.ddc_center_hz = int(actual)
                        self.dds_lbl.config(text="DDS " + self._fmt_hz(actual))
                        self.pan.data_center_hz = actual
                        self.pan.cw_shift_hz = self._cw_display_shift()
                        self.pan.sub_cw_shift_hz = self._cw_display_shift(
                            getattr(self, "sub_mode", None))
                        maxoff = self._pan_limits()
                        off = clamp(getattr(self, "_pan_offset_hz", 0.0),
                                    -maxoff, maxoff)
                        self._pan_offset_hz = off
                        new_center = actual + off
                        if self.pan.center_hz and abs(new_center - self.pan.center_hz) > 1:
                            # DDC moved (band change, classic follow, or CTUN scroll):
                            # slide the whole display + waterfall history to stay aligned
                            self.pan.shift_waterfall(new_center - self.pan.center_hz)
                            self.pan.center_hz = new_center
                        elif not self.pan.center_hz:
                            self.pan.center_hz = new_center
                        self._update_pan_slider()
                    except (ValueError, IndexError):
                        pass
            elif k == "mox" and v:
                # Thetis main-GUI MOX/Tune (any transmitter on site): mute the
                # monitor - the on-site blast overloads the Red Pitaya RX and
                # plays as distorted self-audio.
                mox_on = v.split(",")[-1].lower() == "true"
                if mox_on != getattr(self, "mox_active", False):
                    self.mox_active = mox_on
                    self._tx_visual_state = mox_on
                    self._tx_visuals(mox_on)
                    if mox_on:
                        self.logprint("MOX active (Thetis) - monitor muted")
                    else:
                        self._tx_mute_until = time.time() + self.tx_tail_s
                        self.logprint("MOX released - monitor resumes")
            elif k == "trx" and v:
                # trx:<rx>,<bool>[,tci] - the server's MOX/TUN broadcast. Only
                # rx 0 matters here. Both TX buttons follow, so a Tune or MOX
                # started in Thetis lights MiniTCI too (and vice versa).
                p = str(v).split(",")
                try:
                    if int(p[0]) != 0:
                        raise ValueError
                except (ValueError, IndexError):
                    return
                tx = p[1].lower() == "true" if len(p) > 1 else False
                if tx:
                    self._key_false_since = None
                elif getattr(self, "_key_requested", False):
                    # server says RX while we think we are transmitting: give it
                    # a moment (the echo can trail our own key by a frame), then
                    # clear the local key so nothing stays stuck
                    if self._key_false_since is None:
                        self._key_false_since = time.time()
                self.ptt = tx
                self._tx_visuals()
            elif k == "tune" and v:
                # tune:<rx>,<bool> - Thetis's TUN state. Keeps the two controls
                # independent: a tune carrier lights TUNE, never PTT.
                p = str(v).split(",")
                try:
                    if int(p[0]) != 0:
                        raise ValueError
                    tune_on = p[1].lower() == "true"
                except (ValueError, IndexError):
                    return
                if tune_on != getattr(self, "tune_active", False):
                    self.tune_active = tune_on
                    if tune_on:
                        self.logprint("Thetis TUN active - tune carrier")
                    self._tx_visuals()
            elif k == "sub_follow" and v:
                # the sub's follow state, as the console has it
                p = str(v).split(",")
                try:
                    if int(p[0]) == self._rx_index():
                        self._sub_follow_echo(int(p[1]) != 0)
                except (ValueError, IndexError):
                    pass

            elif k in ("tune_drive", "drive") and v:
                # drive:<rx>,<pct> = the console's PA Drive (ptbPWR),
                # tune_drive:<rx>,<pct> = its ANT Tune (ptbTune).
                # Each slider shows its own; both carry the transmit receiver.
                p = str(v).split(",")
                try:
                    if int(p[0]) == self._rx_index():
                        if k == "drive":
                            self._apply_pa_drive(int(float(p[1])))
                        else:
                            self._apply_tune_drive(int(float(p[1])))
                except (ValueError, IndexError):
                    pass

            elif k in ("mic_gain", "tx_comp", "tx_dexp", "vox") and v:
                # Thetis TX microphone/processor state (console -> client)
                self._txdsp_echo({"mic_gain": "mic", "tx_comp": "comp",
                                  "tx_dexp": "dexp", "vox": "vox"}[k], v)
            elif k == "rx_sensors" and v:
                # rx_sensors:<rx>,<dBm>; - the receiver's main channel reading
                try:
                    p = v.split(",")
                    if int(p[0]) == self._rx_index():
                        self.smeter = float(p[-1])
                        if 0 not in self.rx_meter_levels:
                            self.rx_meter_levels[0] = self.smeter
                except (ValueError, IndexError):
                    pass
            elif k == "tx_sensors" and v:
                # tx_sensors:<rx>,<mic dBm>,<rms W>,<peak W>,<swr>;
                try:
                    p = str(v).split(",")
                    if len(p) >= 5:
                        self.tx_mic_dbm = float(p[1])
                        self.tx_rms_w = float(p[2])
                        self.tx_peak_w = float(p[3])
                        self.tx_swr = float(p[4])
                        self._tx_meter_update()
                except (ValueError, IndexError):
                    pass
            elif k == "rx_channel_sensors" and v:
                # rx_channel_sensors:<rx>,<channel>,<dBm>[,<avg>,<peak bin>];
                # CHANNEL-ADDRESSED: channel 0 is VFO A, channel 1 the SubVFOA.
                # Each DSP channel has its own meter, which is what gives the sub
                # an S-meter of its own rather than a copy of VFO A's.
                try:
                    p = str(v).split(",")
                    if int(p[0]) == self._rx_index() and len(p) >= 3:
                        chan = int(p[1])
                        if chan in (0, 1):
                            self.rx_meter_levels[chan] = float(p[2])
                            if chan == 0:
                                self.smeter = float(p[2])
                except (ValueError, IndexError):
                    pass
            elif k == "rx_filter_band" and v:
                # rx_filter_band:<rx>,<lo>,<hi> - CHANNEL-ADDRESSED; only rx 0
                # is this client's VFO A passband (RX2's filter must not
                # overwrite it).
                p = v.split(",")
                if len(p) >= 3:
                    try:
                        if int(p[0]) == self._rx_index():
                            self.pan.filt = (float(p[1]), float(p[2]))
                            self._filter_entries_set(self.pan.filt)
                            self._sync_filtw_slider(self.pan.filt)
                    except ValueError:
                        pass
            elif k == "tx_filter_band_ex" and v:
                # tx_filter_band_ex:<low>,<high> - Thetis TX DSP filter,
                # normalised to positive absolutes. The sideband sign is
                # reconstructed from the current mode (UpdateTXLowHighFilterForMode).
                p = str(v).split(",")
                if len(p) >= 2:
                    try:
                        lo, hi = abs(float(p[0])), abs(float(p[1]))
                        if lo > hi:
                            lo, hi = hi, lo
                        self.tx_filter_raw = (lo, max(hi, lo + 100.0))
                        self._tx_filter_ui_sync(lo, hi)
                    except (TypeError, ValueError):
                        pass
            elif k == "iq_samplerate" and v:
                try:
                    self._apply_iq_rate(float(int(v)))
                    self._iq_rate_sync(int(v))
                except ValueError:
                    pass
            # ---- H1: AGC echo handlers update the UI from the server state ----
            elif k == "agc_mode" and v:
                # server reply: agc_mode:<rx>,<token> (Thetis GUI or our own echo)
                try:
                    token = str(v).split(",")[-1].strip().lower()
                    name = self._agc_mode_from_tci(token)
                    if name:
                        self._agc_busy = True
                        try:
                            self.agc_var.set(name)
                        finally:
                            self._agc_busy = False
                except Exception:
                    pass
            elif k == "agc_gain" and v:
                # Thetis RF slider moved (or our echo) -> keep slider+label in sync
                try:
                    gain = int(float(str(v).split(",")[-1]))
                    self._agc_gain_busy = True
                    try:
                        self.agc_gain_var.set(gain)
                        self._update_agc_gain_label()
                    finally:
                        self._agc_gain_busy = False
                except Exception:
                    pass
            elif k == "modulation" and v:
                # Thetis GUI mode change (or our echo): modulation:<rx>,<TOKEN>.
                # Only rx 0 is this client's VFO A. Thetis sends FM (not NFM).
                try:
                    p = str(v).split(",")
                    if int(p[0]) == self._rx_index():
                        tok = p[1].strip().upper()
                        if tok in MODES and tok != self.mode_var.get():
                            # adopt the mode AND the filter Thetis just applied.
                            # Thetis's DRM/SPEC filters are set in SetRX1Mode and
                            # NEVER fire a FilterChangedHandlers broadcast, so the
                            # mode echo is the only sync point - compute the same
                            # filter locally and update the display WITHOUT sending
                            # anything (the server has already applied it).
                            self.mode = tok
                            filt = _thetis_filter(tok, 4)   # mode default
                            if filt is None:
                                self.pan.filt = (-48000, 48000)  # SPEC: full span
                                self._filter_entries_set((-48000, 48000))
                            else:
                                self.pan.filt = filt
                                self._filter_entries_set(filt)
                                self._sync_filtw_slider(filt)
                            try:
                                self.filtw_scale.state(
                                    ["disabled"] if tok in ("DRM", "SPEC", "FM")
                                    else ["!disabled"])
                            except tk.TclError:
                                pass
                            self._mode_busy = True
                            self._submode_busy = True
                            try:
                                self.mode_var.set(tok)
                                if self._is_full_tci:
                                    self.sub_mode = tok
                                    self.submode_var.set(tok)
                                    self.sub_filt = self.pan.filt
                            finally:
                                self._mode_busy = False
                                self._submode_busy = False
                            self._sub_refresh_ui()
                            self._apply_cw_display_shift()
                except Exception:
                    pass

    def _fmt_hz(self, hz):
        f = max(0, int(hz))
        return f"{f // 1_000_000}.{(f % 1_000_000) // 1000:03d}.{f % 1000:03d}"

    def _fmt_freq(self):
        # Thetis-style: MHz.kHz.Hz with dots, e.g. 14.074.000
        mhz = self.freq_hz // 1_000_000
        khz = (self.freq_hz % 1_000_000) // 1000
        hz = self.freq_hz % 1000
        self.freq_lbl.config(text=f"{mhz}.{khz:03d}.{hz:03d}")

    def _bind_digit_wheel(self, lbl, which):
        """Thetis parity, identical for VFO A and SubVFOA: the digit under the
        pointer selects the place value the wheel changes (1 Hz .. 10 MHz)."""
        setattr(self, "_sub_font" if which == "sub" else "_freq_font",
                tkfont.Font(font=lbl.cget("font")))
        attr = "_sub_digit_x" if which == "sub" else "_freq_digit_x"
        lbl.bind("<MouseWheel>", lambda e: self._readout_wheel(e, which))
        lbl.bind("<Button-4>", lambda e: self._readout_wheel(e, which))
        lbl.bind("<Button-5>", lambda e: self._readout_wheel(e, which))
        lbl.bind("<Motion>", lambda e: self._readout_hover(e, which))
        lbl.bind("<Leave>", lambda e: getattr(self, attr).clear())

    def _readout_hover(self, e, which):
        place = self._readout_place(e.x, which)
        if which == "sub":
            self._sub_place = place
        else:
            self._freq_place = place

    def _readout_place(self, x, which):
        """Place value (1 Hz .. 10 MHz) of the digit under x on a readout."""
        if which == "sub":
            lbl, font = self.vfo_lbl, self._sub_font
        else:
            lbl, font = self.freq_lbl, self._freq_font
        txt = lbl.cget("text")
        # digits right to left are 1 Hz, 10 Hz, 100 Hz, 1 kHz, ...
        place = 1
        spans = []
        for i in range(len(txt) - 1, -1, -1):
            if not txt[i].isdigit():
                continue
            try:
                x0 = self._freq_font.measure(txt[:i])
                x1 = x0 + self._freq_font.measure(txt[i])
            except tk.TclError:
                return 1000
            spans.append((x0, x1, place))
            place *= 10
        for x0, x1, p in spans:
            if x0 <= x < x1:
                return p
        # between digits (on a dot) or outside: use the nearest digit's place
        if spans:
            return min(spans, key=lambda sp: abs((sp[0] + sp[1]) / 2 - x))[2]
        return 1000

    def _readout_wheel(self, e, which):
        """Wheel over a readout tunes the digit under the pointer."""
        try:
            place = self._readout_place(e.x, which)
        except (tk.TclError, AttributeError):
            place = 1000
        d = place if getattr(e, "delta", 120) > 0 else -place
        if which == "sub":
            self._sub_place = place
            self._sub_tune_to(max(0, int(self.sub_hz) + d))
        else:
            self._freq_place = place
            self.tune_to(self.freq_hz + d)

    # VFO A entry points, kept for the tests and any caller that names them
    def _freq_place_at(self, x):
        return self._readout_place(x, "A")

    def _freq_wheel(self, e):
        self._readout_wheel(e, "A")

    def rx_meter(self, channel):
        """Thetis's own signal reading for a DSP channel, in dBm, or None.

        0 = VFO A, 1 = the SubVFOA. Fed by the server's rx_channel_sensors
        frames; before the first frame arrives the bar shows idle rather than a
        guess, so a meter that has no measurement never looks like a signal.
        """
        dbm = getattr(self, "rx_meter_levels", {}).get(channel)
        # -400 is WDSP's "no measurement" value for an uninitialised channel
        return None if dbm is None or dbm < -200.0 else dbm

    def _draw_smeter(self):
        """VFO A's bar and the SubVFOA's bar, each from its own DSP channel.

        Thetis meters every channel separately (WDSP RXA_S_PK / RXA_S_AV), so the
        two bars are independent, and both show Thetis's own numbers in dBm with
        Thetis's S-unit labelling.
        """
        if self.ptt:
            # TX: VFO A's bar shows the microphone level driving the transmitter,
            # exactly as Thetis's own meter does during transmit. The bar's scale
            # is dBm, so it uses Thetis's own microphone reading; the local level
            # is still named in the text (it is what the VOX threshold compares
            # against) but does not place the needle, or a dBFS value would be
            # drawn on a dBm scale.
            dbm = getattr(self, "tx_mic_dbm", None)
            self.sm.set_level(dbm)
            if dbm is None:
                local = getattr(self, "mic_level_db", None)
                if local is not None:
                    self.sm.itemconfig(
                        self.sm._txt, text=f"MIC {local:.0f} dBFS (local)",
                        fill=C["fg"])
            self.sub_sm.set_level(None)
            return
        self.sm.set_level(self.rx_meter(0))
        self.sub_sm.set_level(self.rx_meter(1) if self.sub_enabled else None)

    # ---------------- controls ----------------
    def send(self, cmd):
        if self.client and self.client.loop:
            self.client.send(cmd)
            if "audio_start" in cmd:
                self.client._streaming = True
            elif "audio_stop" in cmd:
                self.client._streaming = False

    def nudge(self, hz):
        self.tune_to(self.freq_hz + hz)

    # ---------------- Branch H1: VFO B / subrx ----------------
    def _sub_enabled(self):
        return self.connected and self.sub_enabled

    def _fmt_sub_freq(self):
        # same dotted format as VFO A (H1: consistent displays, different colors)
        f = max(0, int(self.sub_hz))
        mhz = f // 1_000_000
        khz = (f % 1_000_000) // 1000
        hz = f % 1000
        return f"{mhz}.{khz:03d}.{hz:03d}"

    def _refresh_noise_buttons(self):
        for (group, key), b in getattr(self, "noise_btns", {}).items():
            d = self.rx_noise if group == "rx" else self.sub_noise
            if key == "nr":
                mode = self.rx_nr_mode if group == "rx" else self.sub_nr_mode
                on = mode > 0
                label = "NR" if mode == 0 else f"NR{mode}"
            else:
                on = bool(d.get(key))
                label = {"anf": "ANF", "nb": "NB", "snb": "NB",
                         "bin": "BIN"}.get(key, key.upper())
            try:
                b.config(text=label, relief="sunken" if on else "groove",
                         bg="#cfe0f5" if on else C["panel"])
            except tk.TclError:
                pass

    def _noise_toggle(self, group, key):
        if not self.connected:
            self.logprint("connect first to use the noise controls")
            return
        if key == "nr":
            if group == "rx" and not self._feature_ok("nr_cycle"):
                # P0: headless ports only implement rx_nr_enable (NR1 on/off);
                # the NR1..NR4 cycle arrives with the P1 server parity pass.
                on = not bool(self.rx_noise.get("nr"))
                self.rx_noise["nr"] = on
                self.rx_nr_mode = 1 if on else 0
                self.send(f"rx_nr_enable:{self._rx_index()},{str(on).lower()};")
                self._refresh_noise_buttons()
                self.logprint(f"RX{self._rx_number()} NR "
                              f"{'NR1' if on else 'off'} (headless: NR1 only)")
                return
            # Thetis NR button: off -> NR1 -> NR2 -> NR3 -> NR4 -> off.
            mode = (self.rx_nr_mode if group == "rx" else self.sub_nr_mode) + 1
            if mode > 4:
                mode = 0
            if group == "rx":
                self.rx_nr_mode = mode
                self.rx_noise["nr"] = mode > 0
                if mode == 0:
                    self.send(f"rx_nr_enable:{self._rx_index()},false;")
                else:
                    self.send(f"rx_nr_enable_ex:{self._rx_index()},true,{mode};")
                self.logprint(f"RX{self._rx_number()} NR "
                              f"{'off' if mode == 0 else 'NR' + str(mode)}")
            else:
                self.sub_nr_mode = mode
                self.sub_noise["nr"] = mode > 0
                if mode == 0:
                    self.send(f"sub_nr:{self._rx_index()},false;")
                else:
                    self.send(f"sub_nr_enable_ex:{self._rx_index()},true,{mode};")
                self.logprint(f"SubRX{self._rx_number()} NR "
                              f"{'off' if mode == 0 else 'NR' + str(mode)}")
            self._refresh_noise_buttons()
            return
        d = self.rx_noise if group == "rx" else self.sub_noise
        on = not bool(d.get(key))
        d[key] = on
        self._refresh_noise_buttons()
        if group == "rx":
            cmd = {"nr": "rx_nr_enable", "anf": "rx_anf_enable",
                   "nb": "rx_nb_enable", "bin": "rx_bin_enable"}[key]
            self.send(f"{cmd}:{self._rx_index()},{str(on).lower()};")
            self.logprint(f"RX{self._rx_number()} {key.upper()} "
                          f"{'on' if on else 'off'}")
        else:
            # The SubRX noise switches are the H1 TCI sub noise commands
            # (SNB = the sub's spectral noise blanker, shown as NB).
            cmd = {"nr": "sub_nr", "anf": "sub_anf",
                   "snb": "sub_snb", "bin": "sub_bin"}[key]
            self.send(f"{cmd}:{self._rx_index()},{str(on).lower()};")
            self.logprint(f"SubRX{self._rx_number()} {key.upper()} "
                          f"{'on' if on else 'off'}")

    def _sub_refresh_ui(self):
        on = self.sub_enabled
        self.vfo_lbl.config(text=self._fmt_sub_freq())
        self.sub_btn.config(text="SUB on" if on else "SUB off")
        # SPLIT lives in the TX section. Its label names what the button does -
        # Thetis's SPLIT always sends the transmitter to the sub frequency, on or
        # off - so the text is fixed and the colour carries the state.
        self.split_btn.config(text="on" if self.split else "off")
        self.tx_src_lbl.config(
            text=("TX on SubRX" if self.split else "TX on RX") + str(self._rx_number()),
            fg=C["red"] if self.split else C["dim"])
        self.pan.sub_hz = self.sub_hz if on else 0.0
        self.pan.sub_filt = self.sub_filt
        self._refresh_rx_tag_labels()

    def _sub_toggle(self):
        if not self.connected:
            self.logprint("connect first to use SubRX")
            return
        want = not self.sub_enabled
        if want and self.sub_hz == 0:
            self.sub_hz = self.freq_hz + 2000   # default: 2 kHz above VFO A
        self.sub_enabled = want                  # optimistic; server echo confirms
        self._sub_refresh_ui()
        if getattr(self, "_is_full_tci", False):
            # 50001: rx_channel_enable controls the sub-channel (chkEnableMultiRX)
            self.send(f"rx_channel_enable:{self._rx_index()},1,{str(want).lower()};")
        else:
            self.send(f"subrx:0,{str(want).lower()};")
        if want:
            # the sub channel gets its OWN mode, filter and AGC, on both ports;
            # it only shares VFO A's slice, one DDC
            if not getattr(self, "_is_full_tci", False):
                self.send(f"vfo:1,0,{self.sub_hz};")
            else:
                # vfoasub sets VFOASubFreq (the sub readout in Thetis)
                self.send(f"vfoasub:{self._rx_index()},{self.sub_hz};")
            self.send(f"sub_mode:{self._rx_index()},{self.sub_mode};")
            self._sub_send_filter()
            self._sub_send_agc()
            # audio routing lives in the General section: keep it in step
            self._apply_audio_selection(force=True)
        # the headless echo says what was ASKED; read the full state back so the
        # enabled/frequency fields adopt what the receiver actually did
        if not getattr(self, "_is_full_tci", False):
            self._sub_state_request()
        # state applied on server echo (subrx handler in _handle)

    def _split_toggle(self):
        if not self.connected:
            self.logprint("connect first to use Split")
            return
        want = not self.split
        # SPLIT and SUB are independent: SPLIT on with SUB off is valid (the
        # transmitter moves to the sub frequency; the sub passband stays hidden).
        self.send(f"split_enable:0,{str(want).lower()};")
        # state applied on server echo; refresh the TX source/frequency as the
        # split choice moves the TX tick on the server
        self.after(300, self._query_tx_state)

    # ---- SubVFOA: its OWN DSP chain ----------------------------------------
    # The sub runs in VFO A's slice, one DDC, but it has its own mode, filter and
    # AGC, exactly like VFO A. The commands are sub_mode / sub_filter /
    # sub_agc_mode / sub_agc_gain, sent on every port.
    def _submode_changed(self, *_a):
        """Server echoes re-set the var; sending on echo would loop forever."""
        if getattr(self, "_submode_busy", False):
            return
        new_mode = self.submode_var.get()
        if new_mode == getattr(self, "sub_mode", None):
            return                      # same value - nothing to do
        self.sub_mode = new_mode
        # a mode change redefines the passband: the sideband flips with the mode,
        # so apply the mode default and send mode and filter together
        filt = _thetis_filter(new_mode, 4)
        if filt is None:
            filt = (-48000, 48000)          # SPEC: no filter, full span
        self.sub_filt = filt
        self.pan.sub_filt = filt
        self._sub_filter_entries_set(filt)
        self._sub_sync_filtw_slider(filt)
        try:
            self.sub_filtw_scale.state(
                ["disabled"] if new_mode in ("DRM", "SPEC", "FM") else ["!disabled"])
        except tk.TclError:
            pass
        self._sub_send_mode()
        self._sub_send_filter()
        self._apply_cw_display_shift()
        self.logprint(f"SubVFOA mode {new_mode} filter {filt}")

    def _sub_send_mode(self):
        if self._sub_enabled():
            self.send(f"sub_mode:{self._rx_index()},{self.sub_mode};")

    def _sub_send_filter(self, filt=None):
        """The sub channel's own passband. DRM/SPEC filters are the server's."""
        if self.submode_var.get() in ("DRM", "SPEC"):
            return
        if not self._sub_enabled():
            return
        lo, hi = filt if filt else self.sub_filt
        self.send(f"sub_filter:{self._rx_index()},{int(lo)},{int(hi)};")

    def _sub_send_agc(self):
        if not self._feature_ok("sub_agc"):
            return
        if not self._sub_enabled():
            return
        self.send(f"sub_agc_mode:{self._rx_index()},{self._agc_mode_to_tci(self.sub_agc_var.get())};")
        self.send(f"sub_agc_gain:{self._rx_index()},{int(float(self.sub_agc_gain_var.get()))};")

    def _sub_a_filter(self):
        """SubVFOA passband from its own Low/High boxes."""
        if self.submode_var.get() == "SPEC":
            return None
        try:
            lo = int(float(self.sub_filt_low_entry.get()))
            hi = int(float(self.sub_filt_high_entry.get()))
        except (ValueError, tk.TclError):
            return _thetis_filter(self.submode_var.get(), 4)
        if hi <= lo:
            lo, hi = -3000, 3000
        return (lo, hi)

    def _sub_filter_entries_set(self, filt):
        try:
            lo, hi = filt
            self._sub_filt_updating = True
            self.sub_filt_low_entry.delete(0, "end")
            self.sub_filt_low_entry.insert(0, str(int(lo)))
            self.sub_filt_high_entry.delete(0, "end")
            self.sub_filt_high_entry.insert(0, str(int(hi)))
        except (tk.TclError, ValueError, TypeError):
            pass
        finally:
            self._sub_filt_updating = False

    def _sub_filter_entries_applied(self, *_a):
        """Return or focus-out in the sub's boxes: push the new edges."""
        if self._sub_filt_updating:
            return
        filt = self._sub_a_filter()
        if filt is None:
            return
        self.sub_filt = filt
        self.pan.sub_filt = filt
        self._sub_sync_filtw_slider(filt)
        self._sub_send_filter(filt)
        self.logprint(f"SubVFOA filter {filt[0]}..{filt[1]} Hz")

    def _sub_sync_filtw_slider(self, filt):
        try:
            lo, hi = filt
            bw = hi - lo
            self._sub_filt_updating = True
            try:
                self.sub_filtw_var.set(min(20000, max(10, bw)))
            finally:
                self._sub_filt_updating = False
            self.sub_filtw_lbl.config(
                text=f"{bw/1000:.1f}k" if bw >= 1000 else f"{bw}")
        except (tk.TclError, TypeError, ValueError):
            pass

    def _sub_filtw_changed(self, v):
        """SubVFOA variable bandwidth: the same law as VFO A's slider, applied to
        the sub's own mode."""
        if self._sub_filt_updating:
            return
        mode = self.submode_var.get()
        if mode in ("DRM", "SPEC", "FM"):
            return                      # Thetis disables the slider here
        filt = self._sub_a_filter()
        if filt is None:
            return
        lo, hi = filt
        centre = int((lo + hi) / 2)
        bw = int(float(v))
        if mode in ("USB", "DIGU"):
            new_lo, new_hi = self.LOW_CUT, self.LOW_CUT + bw
        elif mode in ("LSB", "DIGL"):
            new_hi, new_lo = -self.LOW_CUT, -self.LOW_CUT - bw
        elif mode in ("CWL", "CWU"):
            new_lo, new_hi = centre - bw // 2, centre + bw // 2
        else:   # AM, SAM, DSB: symmetric half-bandwidth like Thetis
            new_lo, new_hi = centre - bw, centre + bw
        new_lo, new_hi = self._constrain_filter(new_lo, new_hi, mode)
        self.sub_filt = (new_lo, new_hi)
        self.pan.sub_filt = self.sub_filt
        self._sub_filter_entries_set(self.sub_filt)
        shown = new_hi - new_lo
        self.sub_filtw_lbl.config(
            text=f"{shown/1000:.1f}k" if shown >= 1000 else f"{shown}")
        self._sub_send_filter(self.sub_filt)

    def _sub_agc_changed(self, *_a):
        try:
            self.sub_agc_gain_scale.state(["!disabled"])
        except tk.TclError:
            pass
        self._update_sub_agc_gain_label()
        if getattr(self, "_sub_agc_busy", False):
            return   # echo handler set the var - do not re-send
        self._sub_send_agc()

    def _sub_agc_gain_changed(self, v):
        self._update_sub_agc_gain_label()
        if not self.connected or getattr(self, "_sub_agc_gain_busy", False):
            return
        if self._sub_enabled():
            self.send(f"sub_agc_gain:{self._rx_index()},{int(float(v))};")

    def _update_sub_agc_gain_label(self):
        try:
            self.sub_agc_gain_lbl.config(
                text=str(int(float(self.sub_agc_gain_var.get()))))
        except (ValueError, tk.TclError):
            pass

    def _audiosel_changed(self, *_a):
        self.audio_sel = self.audiosel_var.get().lower()
        if self.audio_sel == "both":
            # both = equal main/sub mix by default; the operator can move the
            # A<->B slider afterwards. Main/Sub keep their hard selection.
            self.bal_var.set(0.5)
        self._apply_audio_selection()

    def _apply_audio_selection(self, force=False):
        """Branch H1: audio selection via server-side per-channel gain
        (balance 0 = main only, 0.5 = equal mix, 1 = sub only). The pan law
        was removed server-side so both VFOs run at identical gain - selection
        is by muting, not by ear placement."""
        if not self.connected:
            return
        sel = self.audio_sel
        target = {"main": 0.0, "sub": 1.0, "both": None}.get(sel)
        if sel == "both":
            val = self.bal_var.get()
        elif target is not None:
            val = target
        else:
            val = 0.5
        if force or getattr(self, "_last_audio_sel", None) != sel or sel == "both":
            # Phase -1a: full TCI (50001) exposes this as rx_balance; the
            # headless ports use sub_balance
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_balance:0,{val:.2f};")
            else:
                self.send(f"sub_balance:0,{val:.2f};")
        self._last_audio_sel = sel
        self.logprint(f"audio: {sel} (balance {val:.2f})")

    # ---------------- H2: headless sub-state sync ----------------
    # The console's full-window GUI and a headless TCI port are two front-ends to
    # the same receiver (H1/H2 Policy A). The server broadcasts MAIN-slice changes
    # from both sides, but the sub's state is not pushed to clients - the GUI's SUB
    # CTRL strip writes HeadlessSubRX directly. Poll the sub snapshot while
    # connected so console-side changes (and the server's own sub re-clamp when the
    # full-window view opens) reach this client.
    _SUB_POLL_MS = 1500

    def _sub_state_request(self):
        if self.connected and not getattr(self, "_is_full_tci", False):
            self.send("subrx_state:0;")

    def _sub_poll_start(self):
        self._sub_poll_schedule()

    def _sub_poll_schedule(self):
        try:
            job = getattr(self, "_sub_poll_job", None)
            if job:
                self.after_cancel(job)
        except Exception:
            pass
        self._sub_poll_job = self.after(self._SUB_POLL_MS, self._sub_poll_tick)

    def _sub_poll_tick(self):
        self._sub_poll_job = None
        try:
            if not self.connected or getattr(self, "_is_full_tci", False):
                return
            self._sub_state_request()
            self._sub_poll_schedule()
        except Exception:
            pass

    def _sub_poll_stop(self):
        try:
            job = getattr(self, "_sub_poll_job", None)
            if job:
                self.after_cancel(job)
        except Exception:
            pass
        self._sub_poll_job = None

    def _bal_changed(self, v):
        # balance only actively drives placement in 'Both' mode; Main/Sub force
        # hard L/R panning for clean isolation
        if self._sub_enabled() and self.audio_sel == "both":
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_balance:0,{float(v):.2f};")
            else:
                self.send(f"sub_balance:0,{float(v):.2f};")

    def _sub_wheel(self, e):
        if not self.sub_enabled:
            return
        # same steps as VFO A: 100 Hz, Shift = 10 Hz fine
        step = 10 if e.state & 0x0001 else 100
        d = step if getattr(e, "delta", 120) > 0 else -step
        self._sub_tune_to(max(0, self.sub_hz + d))

    def _sub_tune_direct(self):
        t = self.sub_tune_entry.get().strip().replace(",", ".")
        try:
            mhz = float(t) if "." in t else float(t) / 1000.0
            self._sub_tune_to(int(mhz * 1e6))
            self.logprint(f"B -> {self._fmt_sub_freq()}")
        except ValueError:
            self.logprint("invalid B frequency")

    def _sub_follow_toggle(self):
        """The GUI's "=RXn" pill, over TCI: the sub follows this receiver - mode,
        filter, AGC and the rest - while keeping its own frequency."""
        on = bool(self.sub_follow_var.get())
        if not self.connected:
            self.logprint("not connected - =RX%s not sent" % self._rx_number())
            return
        self.send(f"sub_follow:{self._rx_index()},{1 if on else 0};")
        self.logprint("=RX%d follow %s - the sub takes this receiver's set, frequency aside"
                      % (self._rx_number(), "on" if on else "off"))

    def _sub_follow_echo(self, on):
        """The console's own follow state: show it, never push it back."""
        try:
            self.sub_follow_var.set(1 if on else 0)
        except tk.TclError:
            pass


    def _sub_tune_to(self, hz):
        self.sub_hz = int(hz)
        self._clamp_sub_to_ddc()
        self._sub_refresh_ui()
        if self._sub_enabled():
            # Phase -1a: 50001 uses vfoasub instead of vfo:1
            if getattr(self, "_is_full_tci", False):
                self.send(f"vfoasub:{self._rx_index()},{self.sub_hz};")
            else:
                self.send(f"vfo:1,0,{self.sub_hz};")
                # the server clamps the sub to the DDC/cell window and its vfo:1,0
                # echo carries the REQUESTED value; read the effective one back
                self._sub_state_request()

    def _split_set(self, on):
        self.split = on
        if on:
            self.tx_vfo = "B"
        else:
            self.tx_vfo = "A"
        self._sub_refresh_ui()

    # ---------------- Branch H1/B7: scenario buttons ----------------
    def _scene_capture(self):
        return {
            "a": self.freq_hz, "mode": self.mode_var.get(),
            "b": self.sub_hz, "sub_mode": self.submode_var.get(),
            "sub_on": self.sub_enabled, "split": self.split,
            "agc": self.agc_var.get(),
        }

    def _scene_store(self):
        if not hasattr(self, "_scenes"):
            self._scenes = {}
        # store into the last-recalled (or first) slot
        idx = getattr(self, "_scene_last", 0)
        data = self._scene_capture()
        data["name"] = data["mode"] + " " + f"{data['a']/1e6:.3f}"
        self._scenes[str(idx)] = data
        self.scene_btns[idx].config(text=data["name"][:14])
        self._save_settings()
        self.logprint(f"scene {idx + 1} stored: {data['name']}")

    def _scene_recall(self, idx):
        self._scene_last = idx
        sc = getattr(self, "_scenes", {}).get(str(idx))
        if not sc:
            self.logprint(f"scene {idx + 1} is empty - press Store to capture the current state")
            return
        self.band_var.set(self._band_for_freq(sc["a"]) or self.band_var.get())
        self._apply_state(sc)
        self.logprint(f"scene {idx + 1}: A={sc['a']/1e6:.3f} {sc['mode']}  B={(sc.get('b') or 0)/1e6:.3f} {sc.get('sub_mode','')}  sub={'on' if sc.get('sub_on') else 'off'} split={'on' if sc.get('split') else 'off'}")

    def _band_for_freq(self, hz):
        f = hz / 1e6
        for name, (lo, hi) in BAND_RANGES.items():
            if lo <= f < hi:
                return name
        return None

    def _band_stack_valid(self, key, st):
        """A remembered band entry is only usable when its VFO really is inside
        that band. An adopted/server frequency saved under the previous band label
        used to put e.g. 80 m numbers under 40 m, so band selection jumped into the
        wrong band."""
        if not isinstance(st, dict):
            return False
        try:
            a = int(st.get("a") or 0)
        except (TypeError, ValueError):
            return False
        return a > 0 and self._band_for_freq(a) == key

    def _sanitize_band_stacks(self):
        stacks = getattr(self, "_band_stacks", None)
        if not isinstance(stacks, dict):
            self._band_stacks = {}
            return
        for key in list(stacks.keys()):
            if not self._band_stack_valid(key, stacks.get(key)):
                del stacks[key]

    def _track_band_from_freq(self):
        """Keep the band dropdown/cursor on the receiver's actual band. The VFO is
        the source of truth: a label left behind after a server adoption or a
        manual tune corrupted the band stacks on the next band click."""
        band = self._band_for_freq(self.freq_hz)
        if not band:
            return
        if (getattr(self, "_band_stack_current", None) == band
                and self.band_var.get() == band):
            return
        self._band_busy = True
        try:
            if self.band_var.get() != band:
                self.band_var.set(band)
        finally:
            self._band_busy = False
        self._band_stack_current = band

    FT8_SEGMENTS_MHZ = (1.840, 3.573, 7.074, 10.136, 14.074, 18.100, 21.074, 24.915, 28.074)

    def _digital_segment_hint(self):
        f = self.freq_hz / 1e6
        for seg in self.FT8_SEGMENTS_MHZ:
            if abs(f - seg) <= 0.003:
                return seg
        return None

    def _ctun_toggled(self):
        # Branch H1: tell the server which display model is in use
        # Phase -1a: full TCI (port 50001) uses rx_ctun_ex instead of ctun
        if getattr(self, "_is_full_tci", False):
            self.send(f"rx_ctun_ex:{self._rx_index()},{str(self.ctun_var.get()).lower()};")
        else:
            self.send(f"ctun:0,{str(self.ctun_var.get()).lower()};")
        self.logprint(f"CTUN {'on' if self.ctun_var.get() else 'off'}")

    def _clamp_sub_to_ddc(self):
        """Branch H1: VFO B is referenced to the DDC centre, not VFO A. In
        non-CTUN the DDC centre == VFO A, so B sits within +/-48 kHz of A.
        In CTUN the DDC centre stays pinned while A floats, so B can sit at
        the opposite passband edge (up to ~96 kHz from A). The edges are
        FILTER-AWARE: the carrier may reach the DDC edge only where its
        passband does not extend past it (USB sits above, LSB below)."""
        if not self.sub_hz:
            return
        center = self.pan.data_center_hz if self.pan.data_center_hz else self.freq_hz
        off = self.sub_hz - center
        edge = 48000
        fl, fh = self.sub_filt
        upper = edge - max(0, fh)
        lower = -edge + max(0, -fl)
        if off > upper:
            new = int(center + upper)
            self.logprint(f"[clamp] sub={self.sub_hz} center={center:.0f} "
                          f"filt={fl}/{fh} -> {new}")
            self.sub_hz = new
        elif off < lower:
            new = int(center + lower)
            self.logprint(f"[clamp] sub={self.sub_hz} center={center:.0f} "
                          f"filt={fl}/{fh} -> {new}")
            self.sub_hz = new

    def tune_to(self, hz):
        self.freq_hz = int(hz)
        self._fmt_freq()
        # keep VFO B glued to the band/DDC: re-place it relative to the new A
        if self._sub_enabled():
            self._clamp_sub_to_ddc()
            if getattr(self, "_is_full_tci", False):
                self.send(f"vfoasub:{self._rx_index()},{self.sub_hz};")
            else:
                self.send(f"vfo:1,0,{self.sub_hz};")
            self._sub_refresh_ui()
        seg = self._digital_segment_hint()
        if seg and self.mode_var.get() in ("USB", "LSB"):
            # B7-4: entering an FT8 segment in SSB - suggest the digital mode
            self.logprint(f"FT8 segment {seg:.3f} MHz: consider mode DIGU")
        # Branch H1: the display centre follows the DDC (dds echo from the server).
        # Non-CTUN: server re-centres DDC onto A and echoes dds -> display slides.
        # CTUN: A floats inside the DDC (server-side RXOsc); display stays fixed,
        # only the tune line moves. The client never self-shifts here.
        self.pan.vfo_hz = self.freq_hz
        self._track_band_from_freq()
        self.send(f"vfo:{self._vfo_addr()},{self.freq_hz};")

    def _tune_direct(self):
        t = self.tune_entry.get().strip().replace(",", ".")
        try:
            mhz = float(t) if "." in t else float(t) / 1000.0
            self.tune_to(int(mhz * 1e6))
        except ValueError:
            self.logprint("bad frequency (use MHz like 14.074, or kHz)")

    # Branch H1 / B7: band stack - each band remembers its full state
    def _band_stack_key(self):
        return self.band_var.get()

    def _band_stack_save(self):
        """Store the current state under the CURRENT band before leaving it."""
        if not hasattr(self, "_band_stacks"):
            self._band_stacks = {}
        key = getattr(self, "_band_stack_current", None)
        actual = self._band_for_freq(self.freq_hz)
        if actual and actual != key:
            key = actual                  # the receiver is really in another band
        if key:
            self._band_stacks[key] = {
                "a": self.freq_hz, "mode": self.mode,
                "filt": [int(self.pan.filt[0]), int(self.pan.filt[1])],
                "b": self.sub_hz, "sub_mode": self.sub_mode,
                "sub_filt": [int(self.sub_filt[0]), int(self.sub_filt[1])],
                "sub_on": self.sub_enabled, "split": self.split,
            }

    def _band_stack_load(self, key):
        st = getattr(self, "_band_stacks", {}).get(key)
        if not st:
            return False
        if not self._band_stack_valid(key, st):
            # corrupted entry: drop it and fall back to the band default
            try:
                del self._band_stacks[key]
            except Exception:
                pass
            return False
        self._apply_state(st)
        return True

    def _apply_state(self, st):
        """Restore a full operating state (VFO A + B, modes, sub, split)."""
        self.mode_var.set(st["mode"])
        if st.get("filt"):
            try:
                fl, fh = int(st["filt"][0]), int(st["filt"][1])
                if fh - fl >= 200:
                    self._filter_entries_set((fl, fh))
                    self.pan.filt = (float(fl), float(fh))
            except (ValueError, TypeError, IndexError):
                pass
        # sub mode BEFORE sub filter: the passband follows the sideband
        self.sub_mode = st.get("sub_mode", "USB")
        self.submode_var.set(self.sub_mode)
        sub_filt = st.get("sub_filt")
        if isinstance(sub_filt, (list, tuple)) and len(sub_filt) == 2:
            self.sub_filt = (int(sub_filt[0]), int(sub_filt[1]))
        elif isinstance(sub_filt, str):
            # legacy scene: a width label. Rebuild the edges for this mode.
            self.sub_filt = _filter_for_mode_width(self.sub_mode, sub_filt) or self.sub_filt
        self._sub_filter_entries_set(self.sub_filt)
        self._sub_sync_filtw_slider(self.sub_filt)
        self.pan.sub_filt = self.sub_filt
        # set the centre synchronously so the restore doesn't clamp B against
        # the previous band's centre
        a = int(st["a"])
        self.pan.center_hz = a
        self.pan.data_center_hz = a
        self.tune_to(a)
        self.sub_hz = int(st.get("b") or 0)
        if self.sub_hz <= 0:
            self.sub_hz = a      # no saved B for this band: default to VFO A
        want_sub = bool(st.get("sub_on"))
        if want_sub and self.connected:
            # Phase -1a: 50001 uses rx_channel_enable + vfoasub; headless uses subrx + vfo:1
            self.sub_enabled = True
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_channel_enable:{self._rx_index()},1,true;")
                self.send(f"vfoasub:{self._rx_index()},{self.sub_hz};")
            else:
                self.send("subrx:0,true;")
                self.send(f"vfo:1,0,{self.sub_hz};")
            self.send(f"sub_mode:{self._rx_index()},{self.sub_mode};")
            self._sub_send_filter()
            self._sub_send_agc()
        elif self.sub_enabled:
            if getattr(self, "_is_full_tci", False):
                self.send(f"rx_channel_enable:{self._rx_index()},1,false;")
            else:
                self.send("subrx:0,false;")
            self.sub_enabled = False
        want_split = bool(st.get("split"))
        if self.connected:
            self.send(f"split_enable:0,{str(want_split).lower()};")
        self.split = want_split
        self._sub_refresh_ui()

    def _sub_second_read(self):
        """One more ask: the sub enable may only have reached the console now."""
        if (self._sub_awaiting_read and self.connected
                and getattr(self, "_is_full_tci", False)):
            self.send(f"vfoasub:{self._rx_index()};")
            self.send(f"vfo:{self._vfo_addr()};")   # and the VFO, in case the enable landed late

    def _sub_read_fallback(self):
        """The console has no SubVFO B to give (RX2 or its sub idle): place B in
        this receiver's band instead of showing a frequency from another band."""
        if self._sub_awaiting_read:
            self._sub_awaiting_read = False
            self._sub_follow_rx()


    def _sub_follow_rx(self, push=True):
        """Keep VFO B in the same band as this receiver.

        A sub frequency left in another band - RX2 on 12 m while B still holds
        RX1's 30 m value - is placed 2 kHz above the receiver. Pushes only when
        the sub is on, so a console the operator is not using is left alone.
        """
        band = self._band_for_freq(self.freq_hz)
        if not self.sub_hz or (band and self._band_for_freq(self.sub_hz) != band):
            self.sub_hz = self.freq_hz + 2000
            self._sub_refresh_ui()
            if push and self.connected and self.sub_enabled:
                self.send(f"vfoasub:{self._rx_index()},{self.sub_hz};")
            return True
        return False


    def _band_changed(self, *_):
        if getattr(self, "_loading", False):
            return                      # settings load in progress - no switch
        if getattr(self, "_band_busy", False):
            return                      # dropdown is following the VFO, not driving it
        name = self.band_var.get()
        # P0: on 50001 TRX 1 (= RX2) the console owns a real band stack; ask the
        # server instead of only jumping locally. RX1's band follows its VFO, and
        # headless ports have no band command yet (P1 adds it).
        if (self.connected and getattr(self, "_is_full_tci", False)
                and self._rx_index() == 1):
            self._band_stack_current = name
            self.send(f"band:1,{name};")
            self.logprint(f"band -> {name} (server RX2 band stack)")
            return
        if self.connected and not getattr(self, "_is_full_tci", False):
            # P1: the headless server now has a band command that loads the band
            # stack into the slice (the echo comes back as band:0,<UPPER>).
            self._band_stack_current = name
            self.send(f"band:0,{name};")
            self.logprint(f"band -> {name} (headless slice band stack)")
            return
        prev = getattr(self, "_band_stack_current", None)
        if prev and prev != name:
            self._band_stack_save()
        self._band_stack_current = name
        if self._band_stack_load(name):
            self._sub_follow_rx(push=self.sub_enabled)
            return
        for b in BANDS:
            if b[0] == name:
                new_freq = int(b[1] * 1e6)
                # a band change always re-centres the DDC on A (classic retune,
                # or a CTUN edge jump), so set the client centre synchronously -
                # otherwise B's clamp pins it to the previous band
                self.freq_hz = new_freq
                self._fmt_freq()
                self.pan.vfo_hz = new_freq
                self.pan.center_hz = new_freq
                self.pan.data_center_hz = new_freq
                self.send(f"vfo:{self._vfo_addr()},{new_freq};")
                # B follows into the new band even when the sub is off locally
                self._sub_follow_rx(push=self.sub_enabled)
                self.mode_var.set(b[2])
                # B follows into the new band, defaulting to VFO A's frequency
                if self.sub_enabled:
                    self._sub_tune_to(new_freq)
                return

    def _a_filter(self):
        """VFO A passband from the Low/High entry boxes. Returns None for
        SPEC (no filter - full DDC span)."""
        if self.mode_var.get() == "SPEC":
            return None
        try:
            lo = int(float(self.filt_low_entry.get()))
            hi = int(float(self.filt_high_entry.get()))
        except (ValueError, tk.TclError):
            return _thetis_filter(self.mode_var.get(), 4)   # mode default
        if hi <= lo:
            lo, hi = -3000, 3000
        return (lo, hi)

    def _mode_changed(self, *_):
        if getattr(self, "_mode_busy", False):
            return   # echo from the server - already in sync
        self.mode = self.mode_var.get()
        self._apply_cw_display_shift()
        self._filt_preset_sync(4)
        filt = _thetis_filter(self.mode_var.get(), 4)   # mode default (F5)
        self._filter_entries_set(filt if filt is not None else (-48000, 48000))
        self.send(f"modulation:{self._rx_index()},{self.mode};")
        if filt is not None:
            lo, hi = filt
            self._send_filter_band(lo, hi)
            self.pan.filt = filt
            self._sync_filtw_slider(filt)
        else:
            self.pan.filt = (-48000, 48000)   # SPEC: full DDC span
        # Var slider enabled except in DRM/SPEC/FM (Thetis parity)
        try:
            self.filtw_scale.state(
                ["disabled"] if self.mode in ("DRM", "SPEC", "FM") else ["!disabled"])
        except tk.TclError:
            pass

    def _filter_entries_set(self, filt):
        """Write a (lo, hi) pair into the entry boxes (no send)."""
        try:
            lo, hi = filt
            self._filt_updating = True
            self.filt_low_entry.delete(0, "end")
            self.filt_low_entry.insert(0, str(int(lo)))
            self.filt_high_entry.delete(0, "end")
            self.filt_high_entry.insert(0, str(int(hi)))
        except (tk.TclError, ValueError, TypeError):
            pass
        finally:
            self._filt_updating = False

    def _send_filter_band(self, lo, hi):
        """Send rx_filter_band, except in modes whose DSP filter the server owns
        (DRM/SPEC are set in SetRX1Mode). In DRM the client's window is expressed
        in the dial frame (-5k..+5k) while the server's filter is DDS-relative,
        so sending it would move the demodulation window."""
        if self.mode_var.get() in ("DRM", "SPEC"):
            return
        if self.connected:
            self.send(f"rx_filter_band:{self._rx_index()},{int(lo)},{int(hi)};")

    def _filter_reset(self, *_):
        """Back to this receiver's mode default - Thetis's F5 preset."""
        filt = _thetis_filter(self.mode_var.get(), 4)
        if filt is None:
            filt = (-48000.0, 48000.0)          # SPEC: the whole DDC span
        self.pan.filt = filt
        self._filter_entries_set(filt)
        self._sync_filtw_slider(filt)
        self._send_filter_band(int(filt[0]), int(filt[1]))
        self.logprint("filter reset to %s default (%d..%d)"
                      % (self.mode_var.get(), int(filt[0]), int(filt[1])))

    def _sub_filter_reset(self, *_):
        """Same for SubRXn, from its OWN mode (the two are independent)."""
        filt = _thetis_filter(self.submode_var.get(), 4)
        if filt is None:
            return
        self.sub_filt = (int(filt[0]), int(filt[1]))
        self.pan.sub_filt = self.sub_filt
        self._sub_filter_entries_set(self.sub_filt)
        self._sub_sync_filtw_slider(self.sub_filt)
        if self._sub_enabled():
            self.send(f"sub_filter:{self._rx_index()},{int(filt[0])},{int(filt[1])};")
        self.logprint("SubRX filter reset to %s default (%d..%d)"
                      % (self.submode_var.get(), int(filt[0]), int(filt[1])))


    def _filter_entries_applied(self, *_a):
        """User pressed Return / left the box: push the new edges to Thetis."""
        if self._filt_updating:
            return
        filt = self._a_filter()
        if filt is None:
            return
        self.pan.filt = filt
        self._sync_filtw_slider(filt)
        if self.connected:
            lo, hi = filt
            self._send_filter_band(lo, hi)
        self.logprint(f"VFO A filter {filt[0]}..{filt[1]} Hz")

    def _sync_filtw_slider(self, filt):
        """Reflect the current edges in the Var slider + width label."""
        try:
            lo, hi = filt
            bw = hi - lo
            self._filt_updating = True
            try:
                self.filtw_var.set(min(20000, max(10, bw)))
            finally:
                self._filt_updating = False
            self.filtw_lbl.config(
                text=f"{bw/1000:.1f}k" if bw >= 1000 else f"{bw}")
        except (tk.TclError, TypeError, ValueError):
            pass

    LOW_CUT = 150            # Thetis default_low_cut
    MAX_FILTER_SHIFT = 10000  # Thetis _max_filter_shift (ConstrainFilter clamp)

    def _constrain_filter(self, lo, hi, mode=None):
        """Thetis ConstrainFilter parity: clamp edges to the sideband
        convention and to +/-MAX_FILTER_SHIFT. Returns (lo, hi).

        mode defaults to VFO A's; the SubVFOA passes its own mode."""
        if mode is None:
            mode = self.mode_var.get()
        if mode in ("LSB", "DIGL", "CWL"):
            if hi > 0:
                hi = 0
            lo = max(lo, -self.MAX_FILTER_SHIFT)
            hi = min(hi, self.MAX_FILTER_SHIFT)
        elif mode in ("USB", "DIGU", "CWU"):
            if lo < 0:
                lo = 0
            lo = max(lo, -self.MAX_FILTER_SHIFT)
            hi = min(hi, self.MAX_FILTER_SHIFT)
        elif mode in ("AM", "SAM", "DSB", "SPEC"):
            lo = max(lo, -self.MAX_FILTER_SHIFT)
            hi = min(hi, self.MAX_FILTER_SHIFT)
        # FM/DRM: unconstrained (Thetis: no case)
        return (lo, hi)

    def _filtw_changed(self, v):
        """Var1 bandwidth slider - Thetis ptbFilterWidth_Scroll parity.
        New edges per mode family: USB/DIGU lo fixed at LOW_CUT; LSB/DIGL hi
        fixed at -LOW_CUT; CW/DIG centred; AM/SAM/DSB symmetric half-width.
        Clamped by ConstrainFilter. No-op in DRM/SPEC/FM."""
        if self._filt_updating:
            return
        mode = self.mode_var.get()
        if mode in ("DRM", "SPEC", "FM"):
            return                      # Thetis disables the slider here
        filt = self._a_filter()
        if filt is None:
            return
        lo, hi = filt
        centre = int((lo + hi) / 2)
        bw = int(float(v))
        if mode in ("USB", "DIGU"):
            new_lo, new_hi = self.LOW_CUT, self.LOW_CUT + bw
        elif mode in ("LSB", "DIGL"):
            new_hi, new_lo = -self.LOW_CUT, -self.LOW_CUT - bw
        elif mode in ("CWL", "CWU"):
            new_lo, new_hi = centre - bw // 2, centre + bw // 2
        else:   # AM, SAM, DSB: symmetric half-bandwidth like Thetis
            new_lo, new_hi = centre - bw, centre + bw
        new_lo, new_hi = self._constrain_filter(new_lo, new_hi)
        self.pan.filt = (new_lo, new_hi)
        self._filter_entries_set(self.pan.filt)
        shown = new_hi - new_lo
        self.filtw_lbl.config(
            text=f"{shown/1000:.1f}k" if shown >= 1000 else f"{shown}")
        self._send_filter_band(new_lo, new_hi)

    def _apply_mode_filter_default(self):
        """Set the Low/High boxes to the Thetis default for the current mode
        (F5 equivalent) and update the display rect. No send from here."""
        filt = _thetis_filter(self.mode_var.get(), 4)
        self._filter_entries_set(filt)
        self.pan.filt = filt

    def _agc_mode_to_tci(self, name):
        return self.AGC_MODES_TCI.get(name, "normal")

    def _agc_mode_from_tci(self, token):
        return self.AGC_MODES_FROM_TCI.get(token, "Med")

    def _agc_changed(self, *_):
        mode = self.agc_var.get()
        manual = (mode == "Fixed")     # Thetis FIXD
        try:
            self.agc_gain_scale.state(["!disabled"])   # gain applies in ALL modes
        except tk.TclError:
            pass
        self._update_agc_gain_label()
        if not self.connected:
            return
        if getattr(self, "_agc_busy", False):
            return   # echo handler set the var - do not re-send
        # agc_mode alone carries the full mode (server maps off<->FIXD);
        # agc_auto_ex is deliberately NOT sent - on headless it force-maps to
        # MED/FIXD and would clobber e.g. Fast.
        self.send(f"agc_mode:{self._rx_index()},{self._agc_mode_to_tci(mode)};")
        # unified gain push: server routes to fixed gain (FIXD) or AGC-T (auto)
        self.send(f"agc_gain:{self._rx_index()},{int(self.agc_gain_var.get())};")

    def _agc_auto_changed(self):
        # kept for compatibility (Auto checkbox removed); no-op
        pass

    def _agc_gain_changed(self, v):
        self._update_agc_gain_label()
        if not self.connected:
            return
        if getattr(self, "_agc_gain_busy", False):
            return   # echo handler set the slider - do not re-send
        # one unified gain command on all ports - the server routes it to the
        # correct parameter for the current AGC mode
        self.send(f"agc_gain:{self._rx_index()},{int(float(v))};")

    def _update_agc_gain_label(self):
        try:
            self.agc_gain_lbl.config(text=str(int(float(self.agc_gain_var.get()))))
        except (ValueError, tk.TclError):
            pass

    def _hit_test(self, x):
        """Classify click position: 'in-filter', 'edge-lo', 'edge-hi', or 'span'."""
        if not self.pan.center_hz:
            return "span"
        fx1 = self.pan.f2x(self.pan.vfo_hz + self.pan.filt[0])
        fx2 = self.pan.f2x(self.pan.vfo_hz + self.pan.filt[1])
        tol = 3
        # avoid edge grabbing when the passband is narrow on screen (< 8px):
        # then the whole band acts as a grab handle
        if fx2 - fx1 < 8:
            return "in-filter" if fx1 - tol <= x <= fx2 + tol else "span"
        if abs(x - fx1) <= tol:
            return "edge-lo"
        if abs(x - fx2) <= tol:
            return "edge-hi"
        if fx1 < x < fx2:
            return "in-filter"
        return "span"

    def _pan_double(self, e):
        """Branch H1/B7: double-click = tune the SELECTED VFO to the spectral
        peak nearest the click (quadratic interpolation around the max bin),
        WSJT-X-style click-tuning. Left of the X axis strip only."""
        if e.y > PAN_H or not getattr(self.pan, "_last_db", None) is not None:
            return
        if not self.pan.center_hz:
            return
        db = self.pan._last_db
        n = len(db)
        f_click = self.pan.x2f(e.x)
        half_win = 1500.0
        i_lo = int((f_click - half_win) / self.pan.rate * n) + n // 2
        i_hi = int((f_click + half_win) / self.pan.rate * n) + n // 2
        i_lo, i_hi = max(0, i_lo), min(n - 1, i_hi)
        if i_hi <= i_lo + 2:
            return
        k = i_lo + int(np.argmax(db[i_lo:i_hi]))
        if k <= 0 or k >= n - 1:
            return
        # quadratic interpolation on the three bins around the peak
        a, b, c = db[k - 1], db[k], db[k + 1]
        denom = (a - 2 * b + c)
        dk = 0.5 * (a - c) / denom if abs(denom) > 1e-9 else 0.0
        dk = max(-0.5, min(0.5, dk))
        f_peak = (k + dk - n / 2) / n * self.pan.rate + self.pan.data_center_hz
        if self._tx_vfo_selected() == "B":
            f_peak += self.pan.sub_cw_shift_hz
            self._sub_tune_to(int(round(f_peak)))
            self.logprint(f"B -> {self._fmt_sub_freq()} (peak)")
        else:
            f_peak += self.pan.cw_shift_hz
            self.tune_to(int(round(f_peak)))
            self.logprint(f"A -> {f_peak:,.0f} Hz (peak)")

    def _tx_vfo_selected(self):
        return self.tx_vfo

    def _vfo_at_x(self, x):
        """Return 'B' if the cursor X is over VFO B's passband, 'A' if over
        VFO A's passband, else None (empty waterfall). B wins on overlap."""
        if self._sub_enabled() and self.pan.center_hz and self.pan.sub_hz:
            bx1 = self.pan.f2x(self.pan.sub_hz + self.pan.sub_filt[0])
            bx2 = self.pan.f2x(self.pan.sub_hz + self.pan.sub_filt[1])
            lo, hi = sorted((bx1, bx2))
            if lo - 8 <= x <= hi + 8:    # small grab margin for narrow filters
                return "B"
        if self.pan.center_hz and self.pan.vfo_hz:
            ax1 = self.pan.f2x(self.pan.vfo_hz + self.pan.filt[0])
            ax2 = self.pan.f2x(self.pan.vfo_hz + self.pan.filt[1])
            lo, hi = sorted((ax1, ax2))
            if lo - 8 <= x <= hi + 8:
                return "A"
        return None

    def _edge_editable(self, group):
        mode = self.mode if group == "main" else self.sub_mode
        return mode not in ("DRM", "SPEC", "FM")

    def _filter_edge_hit(self, x):
        """Thetis: edge drags are armed within 3 px of a filter edge."""
        tol = 3
        hits = []
        if (self._sub_enabled() and self.pan.sub_hz
                and self._edge_editable("sub")):
            for which, freq in (("low", self.pan.sub_hz + self.pan.sub_filt[0]),
                                ("high", self.pan.sub_hz + self.pan.sub_filt[1])):
                ex = self.pan.f2x(freq)
                if abs(x - ex) <= tol:
                    hits.append(("sub", which, abs(x - ex)))
        if self._edge_editable("main"):
            for which, freq in (("low", self.pan.vfo_hz + self.pan.filt[0]),
                                ("high", self.pan.vfo_hz + self.pan.filt[1])):
                ex = self.pan.f2x(freq)
                if abs(x - ex) <= tol:
                    hits.append(("main", which, abs(x - ex)))
        if not hits:
            return None
        hits.sort(key=lambda h: h[2])
        return (hits[0][0], hits[0][1])

    def _set_edge_hover(self, edge):
        self._hover_edge = edge
        self.pan.hover_edge = edge
        try:
            self.pan._draw_filter_edges()
            self.pan.config(cursor="sb_h_double_arrow" if edge else "crosshair")
        except tk.TclError:
            pass

    def _start_edge_drag(self, edge, e):
        group = edge[0]
        self._edge_drag = edge
        self._edge_press_x = e.x
        self._edge_start_filt = tuple(self.pan.filt if group == "main"
                                      else self.pan.sub_filt)
        self._edge_last_send = 0.0
        self._set_edge_hover(edge)

    def _edge_drag_move(self, e):
        edge = getattr(self, "_edge_drag", None)
        if not edge or not self.pan.center_hz:
            return
        group, which = edge
        dx = e.x - self._edge_press_x
        hz_per_px = self.pan.span / float(CANVAS_W)
        lo, hi = self._edge_start_filt
        limit = max(1000.0, self.pan.rate / 2.0 - 100.0)
        if group == "main":
            # Thetis rx1_low/high_filter_drag: edge offset from the VFO.
            val = self.pan.x2f(e.x) - self.freq_hz
            if which == "low":
                lo = max(-limit, min(val, hi - 10.0))
            else:
                hi = min(limit, max(val, lo + 10.0))
            lo, hi = int(round(lo)), int(round(hi))
            self.pan.filt = (float(lo), float(hi))
            self._filter_entries_set(self.pan.filt)
            self._sync_filtw_slider(self.pan.filt)
        else:
            # Thetis sub edge drags move the edge by the pointer delta.
            diff = dx * hz_per_px
            if which == "low":
                lo = max(-limit, min(lo + diff, hi - 10.0))
            else:
                hi = min(limit, max(hi + diff, lo + 10.0))
            lo, hi = int(round(lo)), int(round(hi))
            self.pan.sub_filt = (float(lo), float(hi))
            self.sub_filt = (lo, hi)
            self._sub_filter_entries_set(self.sub_filt)
            self._sub_sync_filtw_slider(self.sub_filt)
        if self.connected:
            now = time.time()
            if now - getattr(self, "_edge_last_send", 0.0) >= 0.02:
                self._edge_last_send = now
                if group == "main":
                    self._send_filter_band(lo, hi)
                else:
                    self._sub_send_filter((lo, hi))

    def _pan_click(self, e):
        # Thetis: while the right-click click-tune mode is armed, a left click
        # sets the VFO frequency under the crosshair and starts no drag.
        if getattr(self, "_ct_mode", 0):
            self._ct_press = True
            return
        self._ct_press = False
        if not getattr(self, "_edge_drag", None):
            edge = self._filter_edge_hit(e.x)
            if edge:
                self._start_edge_drag(edge, e)
                return
        # Thetis: a click in the sub window drags the sub; anything else in the
        # receiver pane drags the main receiver (empty spectrum included).
        self._drag_x = e.x
        self._drag_y = e.y
        self._drag_press_x = e.x
        self._drag_start_main = int(self.freq_hz)
        self._drag_start_sub = int(self.sub_hz)
        self._drag_last_send = 0.0
        self._moved = False
        self._freq_pending = None
        self._drag_target = self._vfo_at_x(e.x) or "A"
        if self._drag_target == "B":
            self._drag_vfo = self.pan.sub_hz
            self._drag_filt = self.pan.sub_filt
        else:
            self._drag_vfo = self.pan.vfo_hz
            self._drag_filt = self.pan.filt

    def _pan_drag(self, e):
        if getattr(self, "_edge_drag", None):
            self._edge_drag_move(e)
            return
        # Thetis drag tuning: true pixel/frequency delta, applied continuously.
        if not self.pan.center_hz or not hasattr(self, "_drag_x"):
            return
        if abs(e.x - self._drag_x) > 2 or abs(e.y - getattr(self, "_drag_y", e.y)) > 2:
            self._moved = True
        if not self._moved:
            return
        dx_px = e.x - self._drag_press_x
        hz_per_px = self.pan.span / float(CANVAS_W)
        self._drag_x = e.x
        self._freq_pending = True
        if self._drag_target == "B":
            # Thetis rx1_sub_drag: sub window follows the pointer (drag right
            # tunes up), live-clamped to the filter-aware DDC edges.
            new_f = self._drag_start_sub + dx_px * hz_per_px
            center = self.pan.data_center_hz if self.pan.data_center_hz else self.freq_hz
            fl, fh = self.pan.sub_filt
            upper = center + (48000 - max(0, fh))
            lower = center + (-48000 + max(0, -fl))
            new_f = max(lower, min(upper, new_f))
            self.sub_hz = int(new_f)
            self._sub_refresh_ui()
            if self.connected:
                now = time.time()
                if now - getattr(self, "_drag_last_send", 0.0) >= 0.03:
                    self._drag_last_send = now
                    self._sub_tune_to(int(new_f))   # sends vfoasub -> live audio
        else:
            # RXn window follows the drag (same direction as the SubRX window):
            # dragging right tunes up. No vertical speed scaling.
            new_f = self._drag_start_main + dx_px * hz_per_px
            self.pan.vfo_hz = new_f
            self.freq_hz = int(new_f)
            self._fmt_freq()
            if self.connected:
                now = time.time()
                if now - getattr(self, "_drag_last_send", 0.0) >= 0.03:
                    self._drag_last_send = now
                    self.tune_to(int(new_f))         # sends vfo -> live audio

    def _pan_release(self, e):
        if getattr(self, "_edge_drag", None):
            self._edge_drag_move(e)
            self._edge_drag = None
            self._set_edge_hover(self._filter_edge_hit(e.x))
            return
        if getattr(self, "_ct_press", False):
            self._ct_press = False
            self._click_tune_at(e.x)
            return
        moved = getattr(self, "_moved", False)
        if self.pan.center_hz and not moved:
            # LEFT click tunes VFO A to the clicked frequency, anywhere on the
            # waterfall (including empty space)
            f = self.pan.x2f(e.x)
            if self.mode in ("CWU", "CWL"):
                f = self._cw_snap(f)
            f += self.pan.cw_shift_hz          # displayed dial = actual + pitch
            f = self._round_tune(f)          # Quisk OnLeftUp: re-round to grid
            self.tune_to(f)
            return
        if moved and getattr(self, "_freq_pending", None):
            # Thetis keeps the exact dragged frequency (the last live update
            # already tuned the radio); send one final command for certainty.
            if getattr(self, "_drag_target", "A") == "B":
                if self.connected:
                    self._sub_tune_to(int(self.sub_hz))
            else:
                if self.connected:
                    self.tune_to(int(self.freq_hz))

    def _round_tune(self, f):
        # Quisk OnLeftUp FreqRound: snap tune offset to the wheel step grid
        wm = 50
        return int(round(f / wm)) * wm

    def _cw_snap(self, f_click, filt=None):
        # Quisk CW peak snap: search +/- filter width for a peak significantly
        # above the local average, then quadratic-interpolate the peak position
        col = getattr(self.pan, "_col", None)
        if col is None or not self.pan.center_hz:
            return f_click
        fl, fh = filt if filt else self.pan.filt
        x = int(self.pan.f2x(f_click))
        cw_hz = max(200.0, (fh - fl))
        half = max(2, int(cw_hz / self.pan.span * CANVAS_W / 2))
        x1, x2 = max(0, x - half), min(CANVAS_W, x + half)
        if x2 - x1 < 5:
            return f_click
        seg = col[x1:x2]
        xmax = int(np.argmax(seg)) + x1
        avg = float(np.mean(seg))
        if xmax <= x1 or xmax >= x2 - 1 or col[xmax] - avg < 5:
            return f_click
        yp, y0, ym = col[xmax + 1], col[xmax], col[xmax - 1]
        denom = (ym - 2 * y0 + yp)
        corr = 0.5 * (ym - yp) / denom if denom != 0 else 0.0
        corr = max(-0.5, min(0.5, corr))
        return self.pan.x2f(xmax + corr)

    def _pan_right(self, e):
        # Thetis pnlDisplay_MouseDown, MouseButtons.Right:
        #   Off -> VFOA (yellow) -> VFOB (blue) -> Off
        if not self.pan.center_hz:
            return
        self._ct_mode = (getattr(self, "_ct_mode", 0) + 1) % 3
        self.pan.set_ct_cursor(self._ct_mode, e.x, e.y)
        try:
            self.ct_mode_lbl.config(text={0: "click-tune: off",
                                         1: "click-tune: A (yellow)",
                                         2: "click-tune: B (blue)"}[self._ct_mode])
        except (tk.TclError, AttributeError):
            pass
        if self._ct_mode == 1:
            self.logprint("click-tune: YELLOW crosshair - left click sets RXn")
        elif self._ct_mode == 2:
            self.logprint("click-tune: BLUE crosshair - left click sets SubRXn")
        else:
            self.logprint("click-tune: off")

    def _click_tune_at(self, x):
        """Left click while a click-tune cursor is armed (Thetis sets the VFO to
        the frequency under the crosshair; CW/DIG offsets and the tune grid are
        applied like the normal click tuning)."""
        if not self.pan.center_hz:
            return
        f = self.pan.x2f(x)
        if self._ct_mode == 1:
            if self.mode in ("CWU", "CWL"):
                f = self._cw_snap(f)
            f += self.pan.cw_shift_hz
            f = self._round_tune(f)
            self.tune_to(f)
            self.logprint(f"click-tune yellow -> RX{self._rx_number()} "
                          f"{f / 1e6:.6f} MHz")
        elif self._ct_mode == 2:
            if self.sub_mode in ("CWU", "CWL"):
                f = self._cw_snap(f, self.pan.sub_filt)
            f += self.pan.sub_cw_shift_hz
            f = self._round_tune(f)
            self._sub_tune_to(f)
            self.logprint(f"click-tune blue -> SubRX{self._rx_number()} "
                          f"{f / 1e6:.6f} MHz")

    def _yzero_changed(self, v):
        try:
            self.pan.y_zero = float(v)
        except (ValueError, tk.TclError):
            pass

    def _yscale_changed(self, v):
        try:
            self.pan.y_scale = float(v)
        except (ValueError, tk.TclError):
            pass

    def _wf_gain_changed(self, v):
        # waterfall intensity/contrast: 0..100 -> gamma 1.6..0.4 applied to the
        # normalized level before the palette (Thetis contrast control analogue)
        try:
            g = float(v)
        except (ValueError, tk.TclError):
            return
        self.pan.wf_gamma = 1.6 - 1.2 * (g / 100.0)

    # ---------------- display span / pan / adaptive FFT ----------------
    def _min_span_hz(self):
        rate = float(getattr(self.pan, "rate", 0.0) or 96000.0)
        return max(1500.0, rate / 128.0)

    def _span_from_pct(self, pct):
        rate = float(getattr(self.pan, "rate", 0.0) or 96000.0)
        mn = self._min_span_hz()
        pct = clamp(float(pct), 0.0, 100.0)
        return mn * (rate / mn) ** (pct / 100.0)

    def _pct_from_span(self, span):
        rate = float(getattr(self.pan, "rate", 0.0) or 96000.0)
        mn = self._min_span_hz()
        span = clamp(float(span), mn, rate)
        return 100.0 * np.log(span / mn) / np.log(rate / mn)

    def _fft_target_for_span(self, span):
        """Keep about one FFT bin per displayed pixel, like Thetis's high-res
        analyser. 8192 at wide spans, 131072 for deep CW zoom."""
        rate = float(getattr(self.pan, "rate", 0.0) or 96000.0)
        span = max(1.0, float(span))
        need = rate * CANVAS_W / span
        target = 8192
        while target < need and target < 131072:
            target <<= 1
        target = int(clamp(target, 8192, 131072))
        hop = int(clamp(target // 2, 4096, 16384))
        return target, hop

    def _update_span_label(self):
        try:
            span = float(self.pan.span)
            self.span_lbl.config(
                text=(f"{span / 1000:.0f} kHz" if span >= 10000
                      else f"{span / 1000:.2f} kHz"))
        except Exception:
            pass

    def _pan_limits(self):
        rate = float(getattr(self.pan, "rate", 0.0) or 96000.0)
        span = float(getattr(self.pan, "span", rate) or rate)
        return max(0.0, (rate - span) * 0.5)

    def _update_pan_slider(self):
        try:
            maxoff = self._pan_limits()
            off = float(getattr(self, "_pan_offset_hz", 0.0))
            pct = 50.0 if maxoff <= 0.0 else 50.0 + 50.0 * off / maxoff
            self.pan_view_var.set(clamp(pct, 0.0, 100.0))
            if maxoff <= 0.0:
                self.pan_view_lbl.config(text="centre")
            elif abs(off) < 1.0:
                self.pan_view_lbl.config(text="centre")
            else:
                self.pan_view_lbl.config(text=f"{off / 1000:+.1f} kHz")
        except Exception:
            pass

    def _apply_pan_offset(self, off, shift_history=True):
        maxoff = self._pan_limits()
        off = clamp(float(off), -maxoff, maxoff)
        self._pan_offset_hz = off
        base = (self.pan.data_center_hz if self.pan.data_center_hz
                else float(self.freq_hz or 0.0))
        if base:
            old = self.pan.center_hz
            new = base + off
            if shift_history and old and abs(new - old) > 0.5:
                self.pan.shift_waterfall(new - old)
            self.pan.center_hz = new
        self._update_pan_slider()

    def _apply_span(self, span):
        rate = float(getattr(self.pan, "rate", 0.0) or 96000.0)
        span = clamp(float(span), self._min_span_hz(), rate)
        changed = abs(span - float(getattr(self.pan, "span", span))) > 0.5
        self.pan.span = span
        target, hop = self._fft_target_for_span(span)
        self._iq_fft_samples = target
        self._iq_hop_samples = hop
        self._iq_new_bytes = 0
        self._span_pct = self._pct_from_span(span)
        if changed:
            self.pan._wf_img[:] = 0          # stale rows belong to the old span
        # keep the display window inside the DDC bandwidth and re-centre
        self._apply_pan_offset(getattr(self, "_pan_offset_hz", 0.0),
                               shift_history=False)
        self._update_span_label()
        return span

    def _span_changed(self, v):
        try:
            pct = float(v)
        except (ValueError, tk.TclError):
            return
        self._span_pct = clamp(pct, 0.0, 100.0)
        self._apply_span(self._span_from_pct(self._span_pct))
        self._update_pan_slider()

    def _pan_view_changed(self, v):
        try:
            pct = float(v)
        except (ValueError, tk.TclError):
            return
        maxoff = self._pan_limits()
        off = 0.0 if maxoff <= 0.0 else (pct - 50.0) / 50.0 * maxoff
        self._apply_pan_offset(off)

    def _pan_center(self):
        base = (self.pan.data_center_hz if self.pan.data_center_hz
                else float(self.freq_hz or 0.0))
        self._apply_pan_offset(float(self.freq_hz or base) - base)

    # ---------------- CW pitch display parity ----------------------------
    def _cw_display_shift(self, mode=None):
        """Thetis getCWSideToneShift: CWL +CWPitch, CWU -CWPitch, else 0."""
        mode = self.mode_var.get() if mode is None else mode
        if mode == "CWL":
            return float(CW_PITCH)
        if mode == "CWU":
            return -float(CW_PITCH)
        return 0.0

    def _apply_cw_display_shift(self):
        """Mode changed: move the grid labels/zero line to the CW pitch frame
        without moving the physical data or the filter geometry."""
        try:
            shift = self._cw_display_shift()
            self.pan.cw_shift_hz = shift
            self.pan.sub_cw_shift_hz = self._cw_display_shift(
                getattr(self, "sub_mode", None))
            actual = float(getattr(self, "_tci_dds_actual_hz", 0.0) or 0.0)
            if actual:
                self.pan.data_center_hz = actual
            base = (self.pan.data_center_hz if self.pan.data_center_hz
                    else float(self.freq_hz or 0.0))
            maxoff = self._pan_limits()
            off = clamp(getattr(self, "_pan_offset_hz", 0.0), -maxoff, maxoff)
            self._pan_offset_hz = off
            if base:
                self.pan.center_hz = base + off
            self._update_pan_slider()
        except Exception:
            pass

    def _apply_iq_rate(self, rate, ui=True):
        """The IQ stream's sample rate is the available panafall bandwidth - never
        a hardcoded 96 kHz. Recompute the adaptive FFT for the selected span."""
        try:
            rate = float(rate)
        except (TypeError, ValueError):
            return
        if rate <= 0:
            return
        self.pan.rate = rate
        span = self._span_from_pct(getattr(self, "_span_pct", 100.0))
        self._apply_span(span)
        if ui:
            try:
                self.span_var.set(clamp(getattr(self, "_span_pct", 100.0), 0.0, 100.0))
            except Exception:
                pass
            self._update_span_label()
            self._update_pan_slider()

    def _pan_motion(self, e):
        if not self.pan.center_hz:
            return
        if getattr(self, "_edge_drag", None):
            self._edge_drag_move(e)
            self._set_edge_hover(self._edge_drag)
            return
        if getattr(self, "_ct_mode", 0):
            self._set_edge_hover(None)
            self.pan.set_ct_cursor(self._ct_mode, e.x, e.y)
            return
        # Thetis: SizeWE (<->) over a filter edge, highlight that edge.
        edge = self._filter_edge_hit(e.x)
        self._set_edge_hover(edge)
        if not edge:
            self.pan.config(cursor="crosshair")

    def _pan_leave(self, _e=None):
        # Thetis hides the long cursor while the pointer is outside the display;
        # the armed mode itself survives.
        self._set_edge_hover(None)
        if getattr(self, "_ct_mode", 0):
            self.pan.set_ct_cursor(self._ct_mode, -1, -1)

    def _pan_wheel(self, e):
        # Quisk OnWheel: fine-tune the VFO under the cursor (VFO B's blue
        # passband, or VFO A's red passband). Empty waterfall = no-op.
        # Shift = 10 Hz, normal = 50 Hz.
        if not self.pan.center_hz:
            return
        target = self._vfo_at_x(e.x)
        if target is None:
            return
        delta = getattr(e, "delta", 120)
        base = max(1, int(getattr(self, "tune_step_hz", 50)))
        step = max(1, base // 5) if (e.state & 0x0001) else base
        d = step if delta > 0 else -step
        if target == "B" and self._sub_enabled():
            self._sub_tune_to(max(0, self.sub_hz + d))
        else:
            self.tune_to(self.freq_hz + d)

    # ---------------- TX DSP chain (Thetis mirror) ----------------
    TXDSP_CMD = {"mic": "mic_gain", "comp": "tx_comp", "vox": "vox"}
    VOX_HANG_S = 0.7          # how long the carrier holds after speech stops

    # ---- DXP: a toggle, like the console's DEXP button ----------------------
    def _dexp_toggle(self):
        self._dexp_set(not self.dexp_on, send=True)

    def _dexp_set(self, on, send=False):
        self.dexp_on = bool(on)
        try:
            self.dexp_btn.config(text="on" if self.dexp_on else "off",
                                 bg=C["red"] if self.dexp_on else "#e6e8ee",
                                 fg="#ffffff" if self.dexp_on else C["fg"],
                                 relief="sunken" if self.dexp_on else "raised")
        except tk.TclError:
            pass
        if send and self.connected and self._feature_ok("dexp"):
            # keep the console's threshold, only switch the gate on or off
            self.send(f"tx_dexp:0,{int(self.dexp_threshold)},"
                      f"{'true' if self.dexp_on else 'false'};")
        if send:
            self.logprint(f"DXP gate {'on' if self.dexp_on else 'off'}")

    # ---- VOX: keys MiniTCI from the microphone level ------------------------
    def _vox_threshold(self):
        """The threshold in dB, or None when the slider sits at its bottom stop.

        Rounded exactly like the value sent to the console, so the local detector
        and Thetis agree on the number (a ttk.Scale can sit between two values).
        """
        d = self.txdsp["vox"]
        v = int(round(float(d["var"].get())))
        return None if v <= d["lo"] else float(v)

    def _vox_tick(self):
        """The console's VOX detector cannot see a client's audio before the
        client transmits, so MiniTCI keys itself: speech above the threshold
        keys, and the carrier holds for VOX_HANG_S after the level drops."""
        thr = self._vox_threshold()
        if thr is None or not self.connected:
            if getattr(self, "_vox_keyed", False):
                self._vox_release()
            return
        if self.tuning:
            return
        lvl = getattr(self, "mic_level_db", -140.0)
        now = time.time()
        if lvl > thr:
            self._vox_above_at = now
            if not self.ptt and not getattr(self, "_vox_keyed", False):
                self._vox_keyed = True
                self.ptt_on()
                self.logprint(f"VOX keyed ({lvl:.0f} dB > {thr:.0f} dB)")
        elif getattr(self, "_vox_keyed", False) and self.ptt:
            if now - getattr(self, "_vox_above_at", 0.0) > self.VOX_HANG_S:
                self.logprint("VOX released")
                self._vox_release()

    def _vox_release(self):
        self._vox_keyed = False
        if self.ptt and not self.tuning:
            self.ptt_off()

    def _vox_mic_keep(self):
        """While VOX is armed the microphone must stay open in receive, or the
        detector has nothing to measure."""
        if self._vox_threshold() is not None and self.connected:
            self._mic_open()
        elif self.mic_stream and not self.ptt:
            try:
                self.mic_stream.stop(); self.mic_stream.close()
            except Exception:
                pass
            self.mic_stream = None
            self.logprint("mic closed (VOX off)")



    def _txdsp_off(self, key):
        """The bottom stop of each control means OFF (the console's own button
        is left off). No separate on/off buttons are needed."""
        d = self.txdsp[key]
        return float(d["var"].get()) <= d["lo"]

    def _txdsp_text(self, key, val=None):
        d = self.txdsp[key]
        if val is None:
            val = float(d["var"].get())
        if val <= d["lo"]:
            return "off"
        if key == "mic":
            return f"{int(round(val))} dB"
        return f"{int(round(val))}"

    def _txdsp_drag(self, key, v):
        """Live readout while the slider moves; nothing is sent until release."""
        if getattr(self, "_txdsp_busy", False):
            return
        try:
            self.txdsp[key]["lbl"].config(text=self._txdsp_text(key, float(v)))
        except tk.TclError:
            pass

    def _txdsp_send(self, key):
        if getattr(self, "_txdsp_busy", False):
            return
        if not self._feature_ok("txdsp"):
            self.logprint("TX DSP controls are not available on this headless port")
            return
        d = self.txdsp[key]
        val = int(round(float(d["var"].get())))
        # snap to the bottom stop so 'off' is exact and repeatable
        if val <= d["lo"] + 1:
            val = d["lo"]
        # park the slider on the value that was sent: a ttk.Scale can sit at
        # -39.6 while the console stores -40, and the two must not drift
        self._txdsp_set(key, val)
        if not self.connected:
            self.logprint("not connected - TX setting not sent")
            return
        self.send(f"{self.TXDSP_CMD[key]}:0,{val};")
        if key == "vox":
            if val <= d["lo"]:
                self.logprint("VOX off")
            else:
                self.logprint(f"VOX armed at {val} dB - MiniTCI keys on speech")
            self._vox_mic_keep()
        elif key == "mic":
            self.logprint(f"microphone gain {'off' if val <= d['lo'] else str(val) + ' dB'}")
        elif key == "comp":
            self.logprint(f"COMP {'off' if val <= 0 else str(val) + ' dB'}")
        elif key == "dexp":
            self.logprint(f"DXP gate {'off' if val <= d['lo'] else str(val) + ' dB'}")

    def _txdsp_set(self, key, val, send=False):
        """Programmatic update (thetis echo / settings restore): no send."""
        d = self.txdsp[key]
        val = max(d["lo"], min(d["hi"], float(val)))
        self._txdsp_busy = True
        try:
            d["var"].set(val)
            d["lbl"].config(text=self._txdsp_text(key, val))
        except tk.TclError:
            pass
        finally:
            self._txdsp_busy = False
        if key == "vox":
            self._vox_mic_keep()       # armed VOX needs the mic open in receive
        if send and self.connected:
            self.send(f"{self.TXDSP_CMD[key]}:0,{int(round(val))};")

    def _txdsp_wheel(self, key, delta):
        d = self.txdsp[key]
        step = 1.0
        v = max(d["lo"], min(d["hi"], float(d["var"].get()) + (step if delta > 0 else -step)))
        self._txdsp_set(key, v)
        self._txdsp_send(key)

    def _txdsp_query(self):
        """Ask Thetis for the current values so the controls start in step."""
        for key in self.txdsp:
            self.send(f"{self.TXDSP_CMD[key]}:0;")
        self.send("tx_dexp:0;")        # drives the DXP toggle button

    def _txdsp_echo(self, key, v):
        """mic_gain|tx_comp|tx_dexp|vox:<rx>,<value>[,<on>]"""
        p = str(v).split(",")
        try:
            if int(p[0]) != 0:
                return
            val = int(p[1])
            on = p[2].strip().lower() == "true" if len(p) > 2 else True
        except (ValueError, IndexError):
            return
        if key == "dexp":
            # the console's gate is a button: mirror its state and threshold
            self.dexp_threshold = val
            self._dexp_set(on)
            return
        if not on:
            val = int(self.txdsp[key]["lo"])             # off = bottom stop
        self._txdsp_set(key, val)

    # ---------------- TX ----------------
    def _tx_visuals(self, keyed=None, tune=None):
        """TUNE and PTT are INDEPENDENT controls (Thetis has separate TUN and MOX
        buttons): a tune carrier lights only TUNE, a mic transmission lights only
        PTT. `keyed` = transmitter state (trx echo/local PTT), `tune` = tune
        carrier state (tune echo/local Tune). While a tune carrier is up the key
        belongs to TUNE, so the PTT button stays dark."""
        if keyed is None:
            keyed = self.ptt
        if tune is None:
            tune = getattr(self, "tune_active", False)
        # Thetis parity: clicking TUN also asserts MOX, so during a tune carrier
        # BOTH controls are active in Thetis - mirror that here.
        ptt_lit = bool(keyed)
        try:
            self.ptt_btn.config(bg=C["red"] if ptt_lit else "#f4d7d4",
                                relief="sunken" if ptt_lit else "raised")
            self.tune_btn.config(bg=C["red"] if tune else "#f7e6c8",
                                 relief="sunken" if tune else "raised")
            if tune:
                self.tx_lbl.config(text="TX \u23fa tune", fg=C["red"])
            elif keyed:
                self.tx_lbl.config(text="TX \u23fa", fg=C["red"])
            else:
                self.tx_lbl.config(text="RX", fg=C["dim"])
        except tk.TclError:
            pass

    def ptt_toggle(self):
        """Click PTT (or press Space) to key, click again to release - Thetis's
        MOX button behaviour. A key that came from Thetis (MOX or a tune
        carrier) is released here too, so the two apps always end up in the
        same state."""
        if self.ptt:
            self.ptt_off()
        else:
            self.ptt_on()

    def _tx_tick(self):
        """Service TX audio on a fast tick while transmitting.

        The normal poll runs every 50 ms and also does the FFT/display work, so a
        slow frame can delay the answer to a chrono by more than one 21 ms audio
        block - the server then starves and the voice stream breaks up. The
        synthesised Tune tone never showed it because it is generated at answer
        time instead of being read from a queue.
        """
        if not self.ptt:
            self._tx_tick_on = False
            return
        try:
            self.service_tx_audio()
        except Exception:
            pass
        self.after(10, self._tx_tick)

    def _start_tx_tick(self):
        if not getattr(self, "_tx_tick_on", False):
            self._tx_tick_on = True
            self.after(10, self._tx_tick)

    def _check_key_watchdog(self):
        """Safety net against a stuck transmitter: if this client believes it is
        keyed but the server has been reporting the key released, drop the local
        state (and the mute) instead of leaving the rig keyed."""
        if not getattr(self, "_key_requested", False):
            self._key_false_since = None
            return
        if self._key_false_since is None:
            return
        if time.time() - self._key_false_since > 2.0:
            self.logprint("key state stale (server says RX) - clearing local PTT")
            self.ptt = False
            self.tuning = False
            self.tune_active = False
            self._key_requested = False
            self._tx_mute_until = time.time() + self.tx_tail_s
            self._key_false_since = None
            self._tx_visuals()

    def ptt_on(self):
        if not self.connected:
            # never look like transmitting while the server has no session
            self.logprint("not connected - PTT ignored (click Connect)")
            self._set_state("disconnected")
            return
        if not self.power_on:
            self.logprint("radio is off - press POWER first (PTT ignored)")
            return
        if self.ptt:
            return
        self.ptt = True
        self.send("tx_stream_audio_buffering:100;")
        self.send("audio_stream_sample_type:float32;")
        self.send("audio_stream_channels:1;")
        self.send("audio_stream_samples:1024;")
        self.send(f"trx:{self._trx_idx},true,tci;")     # 'tci' = server takes TX audio from us
        self.tune_active = False         # PTT is the mic path, not the tuner
        self._key_requested = True
        self._key_false_since = None
        with self.mic_lock:
            self.tx_audio_q.clear()
        self.tx_pos = 0
        self.mic_blocks = 0
        self.tx_underruns = 0
        self._tx_audio_sent = 0
        self._tx_prefilled = False
        self._tx_visuals()
        self._start_tx_tick()
        self._mic_open()

    # ---------------- tune ----------------
    def _tunedrive_entry(self, *_):
        """The Tune LEVEL is the console's transmit power during Tune.

        Scaling the client's tone amplitude looks like a level control but is
        not one: the transmit chain's compander and ALC normalise a steady tone,
        so anything above their threshold came out at full power and anything
        below it vanished - the 'either 0% or 100%' behaviour. The tone is now
        sent at a fixed, sane amplitude and the percentage drives the console
        (TCI tune_drive, which follows the console's own 'tune power origin'
        setting: the drive slider or the tune slider)."""
        self._ant_tune_send(force=True)

    # ---- the GUI's two drive sliders: PA Drive (ptbPWR) and ANT Tune (ptbTune)
    def _pa_drive_move(self, value):
        """A drag from the user: show it and push it, throttled."""
        pct = int(round(float(value)))
        self.pa_drive_pct = pct
        if self.connected:   # the readout is the console's; blank while there is none
            self.pa_drive_lbl.config(text=str(pct))
        self._pa_drive_send()

    def _pa_drive_send(self, force=False):
        now = time.time()
        if not force and now - self._pa_drive_last < 0.15:
            return
        self._pa_drive_last = now
        if not self.connected:
            return
        self.send(f"drive:{self._rx_index()},{self.pa_drive_pct};")
        if force:
            self.logprint(f"PA Drive {self.pa_drive_pct}%")

    def _apply_pa_drive(self, pct):
        """The console's value: show it, never push it back."""
        try:
            pct = max(0, min(100, int(pct)))
        except (TypeError, ValueError):
            return
        self.pa_drive_pct = pct
        try:
            self.pa_drive_var.set(pct)
            self.pa_drive_lbl.config(text=str(pct))
        except (tk.TclError, AttributeError):
            pass

    def _ant_tune_move(self, value):
        """A drag from the user: show it and push it, throttled."""
        pct = int(round(float(value)))
        self.tune_drive_pct = pct
        if self.connected:   # the readout is the console's; blank while there is none
            self.ant_tune_lbl.config(text=str(pct))
        self._ant_tune_send()


    def _ant_tune_send(self, force=False):
        now = time.time()
        if not force and now - self._ant_tune_last < 0.15:
            return
        self._ant_tune_last = now
        if not self.connected:
            return
        self.send(f"tune_drive:{self._rx_index()},{self.tune_drive_pct};")
        if force:
            self.logprint(f"ANT Tune {self.tune_drive_pct}%")


    def _apply_tune_drive(self, pct, send=False):
        """Show and (optionally) push the ANT Tune percentage.

        The console owns this number; we mirror it, and push it only when the
        user moves the slider. The readout stays blank while there is no console."""
        pct = max(1, min(100, int(pct)))
        self.tune_drive_pct = pct
        self.tune_amp = TUNE_TONE_AMP              # fixed tone level
        try:
            self.ant_tune_var.set(pct)
            if self.connected:
                self.ant_tune_lbl.config(text=str(pct))
        except (tk.TclError, AttributeError):
            pass
        if send:
            if self.connected:
                self.send(f"tune_drive:{self._rx_index()},{pct};")
                self.logprint(f"ANT Tune {pct}% (console transmit power)")
            else:
                self.logprint("not connected - ANT Tune not sent")


    def tune_toggle(self):
        """WSJT-X-style Tune: press to start, press again to stop. Transmits a
        steady single tone at the configured drive level (Tune drive entry),
        full RF power without saturating the Thetis TX chain."""
        if not self.connected:
            self.logprint("connect first to use Tune")
            return
        if self.tuning:
            self.ptt_off()            # ptt_off clears self.tuning + button look
            self.logprint("Tune OFF")
            return
        if self.ptt:
            self.logprint("PTT active - Tune not available")
            return
        if not self.power_on:
            if not getattr(self, "_tune_waiting_power", False):
                self._tune_waiting_power = True
                self.logprint("radio is off - powering it on for Tune")
                self.send("start;")
            else:
                self.logprint("radio off - waiting for power before Tune")
            return
        self.tuning = True
        self.tune_phase = 0.0
        self.tune_sample_pos = 0
        self.ptt = True
        self.send("tx_stream_audio_buffering:100;")
        self.send("audio_stream_sample_type:float32;")
        self.send("audio_stream_channels:1;")
        self.send("audio_stream_samples:1024;")
        # trx claims the TX audio stream ('tci'); tune:<rx>,true drives Thetis's
        # own TUN button so both apps show the SAME source (without it Thetis
        # shows MOX and MiniTCI's PTT appears to fire with the tuner)
        self.send(f"trx:{self._trx_idx},true,tci;")
        self.send(f"tune:{self._trx_idx},true;")
        self.tune_active = True
        self._key_requested = True
        self._key_false_since = None
        self._tx_prefilled = True      # the tone needs no microphone prefill
        self._tx_visuals()
        self._start_tx_tick()
        self.logprint(f"Tune ON: 1500 Hz tone at {self.tune_drive_pct}% console power")

    def _tune_after_power_on(self):
        """The radio finished powering on for a deferred Tune request."""
        self._tune_waiting_power = False
        if self.connected and not self.tuning and not self.ptt:
            self.logprint("radio on - Tune ON")
            self.tune_toggle()

    def tune_stop(self):
        self._tune_waiting_power = False
        if not self.tuning:
            return
        self.tuning = False
        self.send(f"tune:{self._trx_idx},false;")       # release Thetis's TUN as well
        self.tune_active = False
        self.ptt_off()

    def _tune_gen(self):
        """Generate the next tune tone block (called instead of the mic while
        tuning). Steady 1500 Hz sine; peak amplitude 0.2 = -14 dBFS - full
        drive for digital modes without saturating the TX chain."""
        n = 1024
        ph = self.tune_phase
        amp = self.tune_amp
        t = (np.arange(n) + self.tune_sample_pos) / TX_AUDIO_RATE
        self.tune_sample_pos += n
        self.tune_phase = (self.tune_phase + 2 * np.pi * 1500.0 * n / TX_AUDIO_RATE) % (2 * np.pi)
        tone = (amp * np.sin(2 * np.pi * 1500.0 * t)).astype(np.float32)
        # drive the S-meter with the tone level exactly like the mic path does
        # (RMS of the block in dBFS); a sine of peak A has RMS A/sqrt(2)
        self.mic_level_db = 20.0 * np.log10(float(amp) / np.sqrt(2.0) + 1e-10)
        return tone

    def ptt_off(self):
        if not self.ptt:
            return
        self.ptt = False
        # fixed minimum tail, then playback resumes (the box controls the tail)
        self._tx_mute_until = time.time() + self.tx_tail_s
        self.mic_level_db = -140.0
        self._vox_keyed = False
        if getattr(self, "tuning", False):
            # a tune carrier must be dropped on Thetis too, not only the key
            self.tuning = False
            self.send(f"tune:{self._trx_idx},false;")
        self.send(f"trx:{self._trx_idx},false,tci;")
        self.tune_active = False
        self._key_requested = False
        self._key_false_since = None
        self._tx_visuals()
        if self.tuning:
            pass
        elif self._tx_audio_sent:
            # give the user a number to compare: a healthy transmission answers
            # every chrono with real samples (underruns stay near zero)
            self.logprint(f"TX audio: {self._tx_audio_sent} blocks, "
                          f"{self.mic_blocks} mic blocks, "
                          f"{self.tx_underruns} underruns")
        # Do NOT close the microphone unconditionally here. With VOX armed the
        # microphone is the detector's input: closing it on release left
        # mic_level_db frozen at -140 dB, so the FIRST transmission worked and
        # every later one silently never keyed ("unless I move the slider a
        # bit", which re-opened it through _vox_mic_keep). _vox_mic_keep closes
        # the device when VOX is off, which is the case that actually wants it.
        self._vox_mic_keep()

    def _space_press(self, e):
        """Space = TX toggle, same as the button. Key auto-repeat must not flip
        the state repeatedly, so only the first press counts."""
        if not getattr(self, "_space_down", False):
            self._space_down = True
            self.ptt_toggle()

    def _space_release(self, e):
        self._space_down = False

    def _space_dn(self, e):
        self.ptt_on()

    def _space_up(self, e):
        self.ptt_off()

    def _mic_open(self):
        if self.mic_stream:
            return
        if time.time() < getattr(self, "_mic_retry_after", 0.0):
            return                      # a device that just failed: do not spin on it
        try:
            kw = {"samplerate": MIC_RATE, "channels": 1, "dtype": "float32",
                  "blocksize": 1024, "callback": self._mic_cb}
            dev = self._find_dev(self._in_devs, self.in_dev_var.get())
            if dev is not None:
                kw["device"] = dev
            self.mic_stream = sd.InputStream(**kw)
            self.mic_stream.start()
            name = self.in_dev_var.get() if dev is not None else "system default"
            # the device may run at its own rate/size; the TX path must know both
            self.mic_rate = float(getattr(self.mic_stream, "samplerate", MIC_RATE))
            blk = getattr(self.mic_stream, "blocksize", 0)
            self.logprint(f"mic open: {name} {self.mic_rate:.0f} Hz, {blk} frames")
            if abs(self.mic_rate - TX_AUDIO_RATE) > 1.0:
                self.logprint(f"note: mic runs at {self.mic_rate:.0f} Hz, "
                              f"resampling to {TX_AUDIO_RATE} Hz for TX")
        except Exception as e:
            self._mic_retry_after = time.time() + 2.0
            self.logprint(f"mic error: {e}")

    def _reopen_input(self):
        if self.ptt:
            self._mic_open()

    def _mic_cb(self, indata, frames, t, status):
        """PortAudio thread: append only - NEVER touch tx_pos here.

        tx_pos is the read cursor into the head block of tx_audio_q. Resetting it
        on every callback re-sent the not-yet-consumed tail of a partially read
        block, so slices of the microphone signal were repeated each callback
        period - an audible stutter/oscillation that is NOT acoustic feedback.
        Only the consumer advances (and resets) it."""
        if not self.connected:
            return
        # level first: the VOX detector needs it even while receiving
        try:
            rms = float(np.sqrt(np.mean(indata.astype(np.float64) ** 2)))
            self.mic_level_db = 20.0 * np.log10(rms + 1e-10)
        except Exception:
            pass
        if self.ptt:
            with self.mic_lock:
                self.tx_audio_q.append(indata.reshape(-1).copy())
                self.mic_blocks += 1

    # ---------------- log ----------------
    LOG_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                            "MiniTCI", "minitci.log")

    def logprint(self, s):
        """Every line goes to the log widget AND to a file.

        The file matters for diagnosis: a session that drops and reconnects reports
        the reason once (a reader or watchdog error), and by the time anyone looks
        the window is often gone. The file survives the session.
        """
        line = f"[{time.strftime('%H:%M:%S')}] {s}"
        try:
            self.log.insert("end", line + "\n")
            self.log.see("end")
            if float(self.log.index("end-1c").split(".")[0]) > 60:
                self.log.delete("1.0", "20.0")
        except Exception:
            pass
        try:
            os.makedirs(os.path.dirname(self.LOG_PATH), exist_ok=True)
            if os.path.getsize(self.LOG_PATH) > 1_000_000:
                with open(self.LOG_PATH, "r", errors="ignore") as f:
                    tail = f.readlines()[-2000:]
                with open(self.LOG_PATH, "w", errors="ignore") as f:
                    f.writelines(tail)
            with open(self.LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


_SINGLE_INSTANCE_HANDLE = None


def _acquire_single_instance():
    """Windows named mutex: only one MiniTCI may run. Two clients fight over the
    TCI arbiter, and a second window left behind is connected without the
    operator realising - it keeps playing audio and looks like a dead client."""
    global _SINGLE_INSTANCE_HANDLE
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool,
                                          ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        _SINGLE_INSTANCE_HANDLE = kernel32.CreateMutexW(
            None, False, "Local\\MiniTCI-SingleInstance")
        if not _SINGLE_INSTANCE_HANDLE:
            return True                     # cannot tell: do not block the app
        return kernel32.GetLastError() != 183      # ERROR_ALREADY_EXISTS
    except Exception:
        return True


if __name__ == "__main__":
    if not _acquire_single_instance():
        try:
            _root = tk.Tk()
            _root.withdraw()
            import tkinter.messagebox as _mb
            _mb.showwarning("MiniTCI",
                            "MiniTCI is already running - close the other window first.")
            _root.destroy()
        except Exception:
            pass
        raise SystemExit(0)
    MiniTCI().mainloop()