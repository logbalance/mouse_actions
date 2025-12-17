import json
import time
import threading
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from queue import Queue, Empty
import tkinter as tk
from tkinter import ttk, scrolledtext

import win32gui
from pynput import keyboard  # hotkeys only

# ----------------------------
# ctypes / wintypes fallback
# ----------------------------

PTR_SIZE = ctypes.sizeof(ctypes.c_void_p)

LRESULT = getattr(wintypes, "LRESULT", ctypes.c_longlong if PTR_SIZE == 8 else ctypes.c_long)
WPARAM  = getattr(wintypes, "WPARAM",  ctypes.c_uint64  if PTR_SIZE == 8 else ctypes.c_uint)
LPARAM  = getattr(wintypes, "LPARAM",  ctypes.c_int64   if PTR_SIZE == 8 else ctypes.c_long)

ULONG_PTR = getattr(wintypes, "ULONG_PTR", ctypes.c_uint64 if PTR_SIZE == 8 else ctypes.c_uint32)

# ----------------------------
# helpers
# ----------------------------

def now_ms() -> int:
    return int(time.time() * 1000)

def get_foreground_hwnd() -> int:
    return win32gui.GetForegroundWindow()

def get_window_title(hwnd: int) -> str:
    try:
        return win32gui.GetWindowText(hwnd) or ""
    except Exception:
        return ""

def _safe_put(q: Queue, item):
    try:
        q.put_nowait(item)
    except Exception:
        pass

# ----------------------------
# hotkey capture helpers
# ----------------------------

MOD_TO_TOKEN = {"ctrl": "<ctrl>", "alt": "<alt>", "shift": "<shift>", "cmd": "<cmd>"}

def key_to_mod_name(k) -> str | None:
    if k in (keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
        return "ctrl"
    if k in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r):
        return "alt"
    if k in (keyboard.Key.shift, keyboard.Key.shift_l, keyboard.Key.shift_r):
        return "shift"
    if k in (keyboard.Key.cmd, keyboard.Key.cmd_l, keyboard.Key.cmd_r):
        return "cmd"
    return None

def keycode_to_printable_from_vk(kc: keyboard.KeyCode) -> str | None:
    vk = getattr(kc, "vk", None)
    if vk is None:
        return None
    if 0x30 <= vk <= 0x39:
        return chr(vk).lower()
    if 0x41 <= vk <= 0x5A:
        return chr(vk).lower()
    return None

def key_to_main_token(k) -> str | None:
    if isinstance(k, keyboard.KeyCode):
        vk_fixed = keycode_to_printable_from_vk(k)
        if vk_fixed:
            return vk_fixed
        c = k.char
        if c and len(c) == 1 and ord(c) >= 32:
            return c.lower()
        return None

    if isinstance(k, keyboard.Key):
        name = str(k).replace("Key.", "")
        if name.startswith("f") and name[1:].isdigit():
            return f"<{name}>"
        if name in (
            "tab", "enter", "space", "esc", "delete", "backspace",
            "home", "end", "page_up", "page_down",
            "up", "down", "left", "right", "insert",
        ):
            return f"<{name}>"
    return None

def pynput_hotkey_string(mods: set[str], main: str) -> str:
    order = ["ctrl", "alt", "shift", "cmd"]
    mod_tokens = [MOD_TO_TOKEN[m] for m in order if m in mods]
    return "+".join(mod_tokens + [main])

def display_hotkey(mods: set[str], main: str) -> str:
    order = ["ctrl", "alt", "shift", "cmd"]
    nice = [m.upper() for m in order if m in mods]
    nice_main = (main[1:-1] if (main.startswith("<") and main.endswith(">")) else main).upper()
    return "+".join(nice + [nice_main])

def dreambot_button_name(btn: str) -> str:
    if btn == "left":
        return "LEFT_CLICK"
    if btn == "right":
        return "RIGHT_CLICK"
    if btn == "middle":
        return "MIDDLE_CLICK"
    return "NULL"

# ----------------------------
# Win32 hook definitions
# ----------------------------

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# signatures (prevents ctypes guessing wrong)
kernel32.GetLastError.restype = wintypes.DWORD
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK

user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL

user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT

user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL

user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL

user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT

WH_MOUSE_LL = 14

WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP   = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP   = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP   = 0x0208
WM_MOUSEWHEEL  = 0x020A

WHEEL_DELTA = 120

class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]

LowLevelMouseProc = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

# ----------------------------
# recorder
# ----------------------------

@dataclass
class MiddleDrag:
    start_ms: int
    x0: int
    y0: int

class WindowMouseRecorder:
    def __init__(self, ui_queue: Queue):
        self.ui_queue = ui_queue

        self.target_hwnd = 0
        self.target_title = ""
        self.recording = False

        self._stop_evt = threading.Event()

        # focus cache so hook stays tiny
        self._active_lock = threading.Lock()
        self._target_active_cached = False
        self._focus_thread = threading.Thread(target=self._focus_poll_loop, daemon=True)
        self._focus_thread.start()

        # output
        ts = time.strftime("%Y%m%d_%H%M%S")
        self.out_path = f"mouse_window_log_{ts}.jsonl"
        self.out_f = open(self.out_path, "a", encoding="utf-8")

        # writer queue/thread (never do IO in hook)
        self.event_queue: Queue = Queue(maxsize=50000)
        self._writer_thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._writer_thread.start()

        # middle drag state (simple: only start pos, end pos)
        self._mid_lock = threading.Lock()
        self._mid_drag: MiddleDrag | None = None

        # hook state
        self._hook = None
        self._hook_proc = None
        self._hook_thread = None

    def _writer_loop(self):
        last_flush = now_ms()
        while not self._stop_evt.is_set():
            try:
                evt = self.event_queue.get(timeout=0.25)
            except Empty:
                evt = None

            try:
                if evt is not None:
                    line = json.dumps(evt, ensure_ascii=False)
                    self.out_f.write(line + "\n")
                    _safe_put(self.ui_queue, ("log", line))

                if now_ms() - last_flush > 1500:
                    self.out_f.flush()
                    last_flush = now_ms()
            except Exception as e:
                _safe_put(self.ui_queue, ("status", f"Writer error: {type(e).__name__}: {e}"))

    def _focus_poll_loop(self):
        while not self._stop_evt.is_set():
            try:
                fg = get_foreground_hwnd()
                active = (self.target_hwnd != 0 and fg == self.target_hwnd)
                with self._active_lock:
                    self._target_active_cached = active
            except Exception:
                pass
            time.sleep(0.03)

    def is_target_active(self) -> bool:
        with self._active_lock:
            return self._target_active_cached

    def should_record(self) -> bool:
        return self.recording and self.is_target_active()

    def log_evt(self, evt: dict):
        try:
            self.event_queue.put_nowait(evt)
        except Exception:
            pass

    def set_target_to_foreground(self):
        hwnd = get_foreground_hwnd()
        title = get_window_title(hwnd)
        if hwnd == 0:
            _safe_put(self.ui_queue, ("status", "Could not detect foreground window."))
            return
        self.target_hwnd = hwnd
        self.target_title = title
        _safe_put(self.ui_queue, ("target", (hwnd, title)))
        self.log_evt({"type": "target_selected", "ts_ms": now_ms(), "hwnd": int(hwnd), "title": title})
        _safe_put(self.ui_queue, ("status", f"Target set => hwnd={hwnd} title={title}"))

    def toggle_recording(self):
        if self.target_hwnd == 0:
            _safe_put(self.ui_queue, ("status", "Pick a target window first (Select Target hotkey)."))
            return

        self.recording = not self.recording
        _safe_put(self.ui_queue, ("recording", self.recording))
        self.log_evt({"type": "recording_toggle", "ts_ms": now_ms(), "recording": self.recording})
        _safe_put(self.ui_queue, ("status", f"Recording toggled => {'ON' if self.recording else 'OFF'}"))

        # if we turn off recording, drop any pending middle-drag start
        if not self.recording:
            with self._mid_lock:
                self._mid_drag = None

    def start_mouse_hook(self):
        if self._hook_thread:
            return
        self._hook_thread = threading.Thread(target=self._hook_loop, daemon=True)
        self._hook_thread.start()

        _safe_put(self.ui_queue, ("status", f"Win32 mouse hook started. Logging to: {self.out_path}"))
        self.log_evt({"type": "program_start", "ts_ms": now_ms(), "out_path": self.out_path})

    def _hook_loop(self):
        @LowLevelMouseProc
        def hook_proc(nCode, wParam, lParam):
            try:
                if nCode != 0:
                    return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

                msg = int(wParam)
                data = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                x, y = int(data.pt.x), int(data.pt.y)

                if not self.should_record():
                    return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

                t = now_ms()

                # optional zoom tick (super cheap)
                if msg == WM_MOUSEWHEEL:
                    delta = ctypes.c_short((data.mouseData >> 16) & 0xFFFF).value
                    direction = "up" if delta > 0 else "down"
                    self.log_evt({
                        "type": "cam.zoom_tick",
                        "ts_ms": t,
                        "direction": direction,
                        "delta": int(delta // WHEEL_DELTA) if delta % WHEEL_DELTA == 0 else int(delta),
                        "x": x,
                        "y": y,
                    })
                    return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

                # record down/up for all buttons (cheap)
                if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MBUTTONDOWN, WM_MBUTTONUP):
                    if msg in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                        b = "left"
                    elif msg in (WM_RBUTTONDOWN, WM_RBUTTONUP):
                        b = "right"
                    else:
                        b = "middle"

                    pressed = msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN)
                    self.log_evt({
                        "type": "button_down" if pressed else "button_up",
                        "ts_ms": t,
                        "mouse_button": dreambot_button_name(b),
                        "x": x,
                        "y": y,
                    })

                    # simple middle “drag”: only store start on down, compute on up
                    if b == "middle":
                        with self._mid_lock:
                            if pressed:
                                self._mid_drag = MiddleDrag(start_ms=t, x0=x, y0=y)
                                self.log_evt({"type": "middle_drag_start", "ts_ms": t, "x": x, "y": y})
                            else:
                                start = self._mid_drag
                                self._mid_drag = None
                                if start:
                                    dx = x - start.x0
                                    dy = y - start.y0
                                    dist = (dx * dx + dy * dy) ** 0.5
                                    self.log_evt({
                                        "type": "cam.rotate_simple",
                                        "ts_ms": t,
                                        "start_ms": start.start_ms,
                                        "duration_ms": t - start.start_ms,
                                        "x0": start.x0, "y0": start.y0,
                                        "x1": x,        "y1": y,
                                        "dx_px": dx,
                                        "dy_px": dy,
                                        "distance_px": dist,
                                    })
                                else:
                                    # we got an UP without a stored DOWN; breadcrumb only
                                    self.log_evt({"type": "middle_drag_end_no_start", "ts_ms": t, "x": x, "y": y})

                    return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

                return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

            except Exception:
                return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

        self._hook_proc = hook_proc
        hMod = kernel32.GetModuleHandleW(None)
        self._hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._hook_proc, hMod, 0)

        if not self._hook:
            err = kernel32.GetLastError()
            _safe_put(self.ui_queue, ("status", f"Hook install FAILED. GetLastError={err}"))
            return

        _safe_put(self.ui_queue, ("status", "Hook installed OK (WH_MOUSE_LL)."))

        msg = wintypes.MSG()
        while not self._stop_evt.is_set():
            while user32.PeekMessageW(ctypes.byref(msg), 0, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.001)

        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None

    def close(self):
        self._stop_evt.set()
        try:
            if self._hook:
                user32.UnhookWindowsHookEx(self._hook)
        except Exception:
            pass
        try:
            self.out_f.flush()
            self.out_f.close()
        except Exception:
            pass

# ----------------------------
# UI (dark, read-only log)
# ----------------------------

class App(tk.Tk):
    def __init__(self):
        super().__init__()

        self.DARK_BG = "#14161a"
        self.DARK_PANEL = "#1b1e24"
        self.DARK_TEXT = "#e6e6e6"
        self.DARK_MUTED = "#a9b0bb"
        self.DARK_ACCENT = "#2a2f3a"

        self.configure(bg=self.DARK_BG)

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(".", background=self.DARK_BG, foreground=self.DARK_TEXT)
        style.configure("TFrame", background=self.DARK_BG)
        style.configure("TLabel", background=self.DARK_BG, foreground=self.DARK_TEXT)
        style.configure("TButton", background=self.DARK_ACCENT, foreground=self.DARK_TEXT, padding=6)
        style.map(
            "TButton",
            background=[("active", "#343a46"), ("disabled", "#22252c")],
            foreground=[("disabled", "#6f7785")],
        )

        self.title("Mouse Action Recorder (simple middle drag)")
        self.geometry("1000x700")

        self.ui_queue = Queue()
        self.rec = WindowMouseRecorder(self.ui_queue)
        self.rec.start_mouse_hook()

        # hotkeys
        self.hk_select = "<ctrl>+<alt>+t"
        self.hk_toggle = "<ctrl>+<alt>+r"
        self.hk_select_display = "CTRL+ALT+T"
        self.hk_toggle_display = "CTRL+ALT+R"
        self.hotkeys: keyboard.GlobalHotKeys | None = None

        # capture state
        self.capturing = None
        self.capture_mods: set[str] = set()
        self.capture_main: str | None = None
        self.capture_listener: keyboard.Listener | None = None

        self.build_ui()
        self.register_hotkeys()

        self.after(50, self.poll_ui)
        self.protocol("WM_DELETE_WINDOW", self.on_exit)

    def build_ui(self):
        top = ttk.Frame(self, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="Hotkeys:").grid(row=0, column=0, sticky="w")

        self.lbl_hk_select = ttk.Label(top, text=f"Select target: {self.hk_select_display}")
        self.lbl_hk_select.grid(row=0, column=1, padx=10, sticky="w")
        ttk.Button(top, text="Set Hotkey…", command=lambda: self.start_capture("select")).grid(row=0, column=2, padx=8)

        self.lbl_hk_toggle = ttk.Label(top, text=f"Toggle recording: {self.hk_toggle_display}")
        self.lbl_hk_toggle.grid(row=0, column=3, padx=10, sticky="w")
        ttk.Button(top, text="Set Hotkey…", command=lambda: self.start_capture("toggle")).grid(row=0, column=4, padx=8)

        self.lbl_capture = ttk.Label(top, text="", foreground=self.DARK_MUTED)
        self.lbl_capture.grid(row=1, column=1, columnspan=4, sticky="w", pady=(8, 0))

        mid = ttk.Frame(self, padding=(10, 0, 10, 10))
        mid.pack(fill="x")

        self.lbl_target = ttk.Label(mid, text="Target: (none)  | Focus a window, then press Select Target hotkey")
        self.lbl_target.pack(anchor="w")

        self.lbl_rec = ttk.Label(mid, text="Recording: OFF")
        self.lbl_rec.pack(anchor="w")

        self.lbl_status = ttk.Label(mid, text="", foreground=self.DARK_MUTED)
        self.lbl_status.pack(anchor="w")

        self.lbl_info = ttk.Label(
            mid,
            text="Middle drag logging: stores (x0,y0) on M_DOWN and (x1,y1) on M_UP, then logs dx/dy/distance.",
            foreground=self.DARK_MUTED,
        )
        self.lbl_info.pack(anchor="w")

        self.logbox = scrolledtext.ScrolledText(
            self,
            wrap=tk.WORD,
            bg=self.DARK_PANEL,
            fg=self.DARK_TEXT,
            insertbackground=self.DARK_TEXT,
            selectbackground="#3a4150",
            selectforeground=self.DARK_TEXT,
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=self.DARK_ACCENT,
        )
        self.logbox.pack(fill="both", expand=True, padx=10, pady=10)

        self._set_log_text(
            "Live log (read-only)\n"
            "- Focus the target window\n"
            "- Press Select target hotkey\n"
            "- Press Toggle recording hotkey\n"
            "- Middle down => saves start point\n"
            "- Middle up   => logs end point + dx/dy/distance\n\n"
        )

        self.logbox.bind("<Key>", lambda e: "break")
        self.logbox.bind("<<Paste>>", lambda e: "break")
        self.logbox.bind("<Button-2>", lambda e: "break")

    def _set_log_text(self, s: str):
        self.logbox.config(state="normal")
        self.logbox.insert(tk.END, s)
        self.logbox.see(tk.END)
        self.logbox.config(state="disabled")

    def _append_log(self, s: str):
        self.logbox.config(state="normal")
        self.logbox.insert(tk.END, s + ("\n" if not s.endswith("\n") else ""))
        self.logbox.see(tk.END)
        self.logbox.config(state="disabled")

    def register_hotkeys(self):
        try:
            if self.hotkeys:
                self.hotkeys.stop()
        except Exception:
            pass

        self.hotkeys = keyboard.GlobalHotKeys(
            {
                self.hk_select: self.rec.set_target_to_foreground,
                self.hk_toggle: self.rec.toggle_recording,
            }
        )
        self.hotkeys.start()
        self.lbl_status.config(text=f"Hotkeys registered: {self.hk_select_display} / {self.hk_toggle_display}")

    def start_capture(self, which: str):
        if self.capturing:
            return
        self.capturing = which
        self.capture_mods = set()
        self.capture_main = None

        target_name = "Select Target" if which == "select" else "Toggle Recording"
        self.lbl_capture.config(text=f"Listening… press your combo for: {target_name} (ESC to cancel)")

        def on_press(k):
            if k == keyboard.Key.esc:
                self.stop_capture(cancel=True)
                return
            mod = key_to_mod_name(k)
            if mod:
                self.capture_mods.add(mod)
                return
            main = key_to_main_token(k)
            if main:
                self.capture_main = main
                self.stop_capture(cancel=False)

        self.capture_listener = keyboard.Listener(on_press=on_press)
        self.capture_listener.start()

    def stop_capture(self, cancel: bool):
        try:
            if self.capture_listener:
                self.capture_listener.stop()
        except Exception:
            pass
        self.capture_listener = None

        if cancel or not self.capture_main:
            self.lbl_capture.config(text="Hotkey capture canceled.")
            self.capturing = None
            return

        hk = pynput_hotkey_string(self.capture_mods, self.capture_main)
        disp = display_hotkey(self.capture_mods, self.capture_main)

        if self.capturing == "select":
            self.hk_select, self.hk_select_display = hk, disp
            self.lbl_hk_select.config(text=f"Select target: {disp}")
        else:
            self.hk_toggle, self.hk_toggle_display = hk, disp
            self.lbl_hk_toggle.config(text=f"Toggle recording: {disp}")

        self.capturing = None
        self.lbl_capture.config(text=f"Set: {disp}")
        self.register_hotkeys()

    def poll_ui(self):
        try:
            while True:
                t, p = self.ui_queue.get_nowait()
                if t == "log":
                    self._append_log(p)
                elif t == "target":
                    hwnd, title = p
                    self.lbl_target.config(text=f"Target: hwnd={hwnd} | title={title}")
                elif t == "recording":
                    self.lbl_rec.config(text="Recording: ON" if p else "Recording: OFF")
                elif t == "status":
                    self.lbl_status.config(text=str(p))
        except Empty:
            pass
        self.after(50, self.poll_ui)

    def on_exit(self):
        try:
            if self.hotkeys:
                self.hotkeys.stop()
        except Exception:
            pass
        self.rec.close()
        self.destroy()

if __name__ == "__main__":
    App().mainloop()
