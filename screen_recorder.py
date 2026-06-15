#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
桌面录屏工具 v4 — 基于 MSS + imageio-ffmpeg + sounddevice
v4 新增: 系统音频录制 / 倒计时后不弹主窗口 / 历史记录文件大小
"""

import os
import sys
import json
import time
import ctypes
import wave
import subprocess
import tempfile
import threading
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

# 禁用高 DPI 缩放，防止坐标不准确
try:
    user32_dll = ctypes.windll.user32
    user32_dll.SetProcessDPIAware()
except Exception:
    pass

# ── PyInstaller 单文件模式：定位内嵌的 ffmpeg ──
if getattr(sys, 'frozen', False):
    _meipass = sys._MEIPASS
    _ffmpeg_exe = os.path.join(_meipass, 'imageio_ffmpeg', 'binaries',
                               'ffmpeg-win-x86_64-v7.1.exe')
    os.environ['IMAGEIO_FFMPEG_EXE'] = _ffmpeg_exe

import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import mss
import numpy as np
import imageio
import sounddevice as sd

# ─────────────────────────────────────────
#  历史记录路径
# ─────────────────────────────────────────
HISTORY_FILE = Path.home() / ".screen_recorder_history.json"
COUNTDOWN_SECONDS = 5


# ======================== 历史记录管理 ========================

class HistoryManager:
    """JSON 文件管理录制历史"""

    def __init__(self, path: Path = HISTORY_FILE):
        self._path = path
        self._records: list[dict] = []
        self.load()

    def load(self):
        if self._path.exists():
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    self._records = json.load(f)
            except (json.JSONDecodeError, KeyError):
                self._records = []
        else:
            self._records = []

    def save(self):
        os.makedirs(self._path.parent, exist_ok=True)
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump(self._records, f, ensure_ascii=False, indent=2)

    def add(self, record: dict):
        self._records.insert(0, record)
        self.save()

    def delete(self, index: int):
        if 0 <= index < len(self._records):
            self._records.pop(index)
            self.save()

    def clear_all(self):
        self._records = []
        self.save()

    @property
    def records(self) -> list[dict]:
        return self._records


# ======================== Windows 窗口枚举 ========================

class WindowEnumerator:
    """使用 ctypes + user32.dll 枚举桌面可见窗口"""

    @staticmethod
    def get_visible_windows() -> list[dict]:
        user32 = ctypes.windll.user32
        windows = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return True
            if user32.IsIconic(hwnd):
                return True
            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            title = buff.value
            if not title or title in ("Program Manager", "Windows Shell Experience Host"):
                return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w <= 0 or h <= 0:
                return True
            if w < 100 or h < 50:
                return True
            windows.append({
                "hwnd": hwnd,
                "title": title,
                "left": rect.left,
                "top": rect.top,
                "width": w,
                "height": h,
            })
            return True

        enum_proc = WNDENUMPROC(_callback)
        user32.EnumWindows(enum_proc, 0)
        windows.sort(key=lambda x: x["title"].lower())
        return windows

    @staticmethod
    def set_foreground(hwnd: int):
        """激活窗口到前台"""
        user32 = ctypes.windll.user32
        keybd_event = ctypes.windll.user32.keybd_event
        keybd_event(0x12, 0, 0, 0)   # Alt down
        user32.SetForegroundWindow(hwnd)
        keybd_event(0x12, 0, 2, 0)   # Alt up


# ======================== 倒计时覆盖窗 ========================

class CountdownWindow:
    """全屏黑色半透明倒计时窗口"""

    def __init__(self, seconds: int = COUNTDOWN_SECONDS, callback=None):
        self._seconds = seconds
        self._callback = callback
        self._win = None
        self._label = None
        self._running = False

    def show(self):
        self._win = tk.Toplevel()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        self._win.attributes("-alpha", 0.75)
        self._win.configure(bg="#000000")
        sw = self._win.winfo_screenwidth()
        sh = self._win.winfo_screenheight()
        self._win.geometry(f"{sw}x{sh}+0+0")
        self._label = tk.Label(
            self._win,
            text=str(self._seconds),
            font=("Microsoft YaHei UI", 120, "bold"),
            fg="#ffffff",
            bg="#000000",
        )
        self._label.place(relx=0.5, rely=0.5, anchor="center")
        self._running = True
        self._tick()

    def _tick(self):
        if not self._running:
            return
        if self._seconds > 0:
            self._label.config(text=str(self._seconds))
            self._seconds -= 1
            self._win.after(1000, self._tick)
        else:
            self._label.config(text="开始!")
            self._win.after(400, self._finish)

    def _finish(self):
        self._running = False
        self._win.destroy()
        if self._callback:
            self._callback()

    def cancel(self):
        self._running = False
        if self._win:
            self._win.destroy()


# ======================== 区域拖选覆盖窗 ========================

class RegionSelector:
    """全屏半透明窗口，用户拖选矩形区域"""

    def __init__(self, callback=None):
        self._callback = callback
        self._win = None
        self._canvas = None
        self._start_x = 0
        self._start_y = 0
        self._rect_id = None
        self._result = None

    def show(self):
        self._win = tk.Toplevel()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        self._win.attributes("-alpha", 0.35)
        self._win.configure(bg="#7c3aed")
        sw = self._win.winfo_screenwidth()
        sh = self._win.winfo_screenheight()
        self._win.geometry(f"{sw}x{sh}+0+0")
        self._canvas = tk.Canvas(self._win, bg="#7c3aed", highlightthickness=0)
        self._canvas.pack(fill="both", expand=True)
        self._canvas.create_text(
            sw // 2, sh // 2 - 80,
            text="拖拽鼠标选择录制区域\n按 ESC 取消",
            font=("Microsoft YaHei UI", 16, "bold"),
            fill="#ffffff",
        )
        self._canvas.bind("<ButtonPress-1>", self._on_press)
        self._canvas.bind("<B1-Motion>", self._on_drag)
        self._canvas.bind("<ButtonRelease-1>", self._on_release)
        self._win.bind("<Escape>", lambda e: self._cancel())

    def _on_press(self, event):
        self._start_x = event.x
        self._start_y = event.y
        if self._rect_id:
            self._canvas.delete(self._rect_id)
        self._rect_id = self._canvas.create_rectangle(
            self._start_x, self._start_y, self._start_x, self._start_y,
            outline="#22c55e", width=3, dash=(6, 3),
        )

    def _on_drag(self, event):
        if self._rect_id:
            self._canvas.coords(self._rect_id, self._start_x, self._start_y, event.x, event.y)

    def _on_release(self, event):
        x1, y1, x2, y2 = self._start_x, self._start_y, event.x, event.y
        left, right = min(x1, x2), max(x1, x2)
        top, bottom = min(y1, y2), max(y1, y2)
        w, h = right - left, bottom - top
        if w < 20 or h < 20:
            return
        self._result = (left, top, w, h)
        self._win.destroy()
        if self._callback:
            self._callback(self._result)

    def _cancel(self):
        self._result = None
        self._win.destroy()
        if self._callback:
            self._callback(None)


# ======================== 区域边框覆盖层 ========================

class RegionBorderOverlay:
    """在屏幕上显示录制区域的半透明绿色边框，让用户直观看到录制范围"""

    BORDER_COLOR = "#22c55e"
    BORDER_WIDTH = 3

    def __init__(self, left: int, top: int, width: int, height: int):
        self._left = left
        self._top = top
        self._width = width
        self._height = height
        self._win = None

    def show(self):
        """显示边框覆盖层（非阻塞）"""
        self._win = tk.Toplevel()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        self._win.attributes("-alpha", 0.9)
        # 使用透明色技巧：背景设为某色再设为透明色
        self._win.configure(bg="#000001")
        self._win.attributes("-transparentcolor", "#000001")
        self._win.geometry(f"{self._width}x{self._height}+{self._left}+{self._top}")

        canvas = tk.Canvas(
            self._win, bg="#000001", highlightthickness=0,
            width=self._width, height=self._height,
        )
        canvas.pack(fill="both", expand=True)

        # 只画边框，不填充
        canvas.create_rectangle(
            1, 1,
            self._width - 1, self._height - 1,
            outline=self.BORDER_COLOR, width=self.BORDER_WIDTH,
            fill="",
        )

        # 左上角标签
        canvas.create_rectangle(1, 1, 56, 22, fill=self.BORDER_COLOR, outline="")
        canvas.create_text(28, 11, text="REC", fill="#ffffff",
                          font=("Consolas", 9, "bold"))

        # 尺寸信息标签（右下角内侧）
        size_text = f"{self._width}x{self._height}"
        canvas.create_rectangle(
            self._width - len(size_text) * 8 - 12, self._height - 28,
            self._width - 4, self._height - 6,
            fill="#000000", outline="", stipple="gray50",
        )
        canvas.create_text(
            self._width - 10, self._height - 17,
            text=size_text, fill="#22c55e",
            font=("Consolas", 9), anchor="e",
        )

    def hide(self):
        """隐藏边框覆盖层"""
        if self._win:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None


# ======================== 录制浮窗计时器 ========================

class RecordingTimerOverlay:
    """右上角浮窗，实时显示已录制时长"""

    def __init__(self):
        self._win = None
        self._label = None
        self._running = False
        self._elapsed = 0.0
        self._start_clock = 0.0
        self._fps = 15

    def show(self, fps: int = 15):
        """显示计时浮窗"""
        self._fps = fps
        self._elapsed = 0.0
        self._start_clock = time.time()
        self._running = True

        self._win = tk.Toplevel()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        self._win.attributes("-alpha", 0.92)
        self._win.configure(bg="#0f172a")

        sw = self._win.winfo_screenwidth()
        w, h = 180, 52
        x = sw - w - 16
        y = 16
        self._win.geometry(f"{w}x{h}+{x}+{y}")

        # 红点 + 录制中
        header = tk.Frame(self._win, bg="#0f172a")
        header.pack(fill="x", padx=10, pady=(6, 0))

        tk.Label(header, text="●", fg="#ef4444",
                 bg="#0f172a", font=("Consolas", 11)).pack(side="left")

        tk.Label(header, text="  录制中", fg="#e2e8f0",
                 bg="#0f172a", font=("Microsoft YaHei UI", 9, "bold")
                 ).pack(side="left")

        # 时间
        self._label = tk.Label(
            self._win, text="00:00",
            fg="#22c55e", bg="#0f172a",
            font=("Consolas", 18, "bold"),
        )
        self._label.pack(pady=(0, 6))

        self._tick()

    def _tick(self):
        if not self._running:
            return
        self._elapsed = time.time() - self._start_clock
        h = int(self._elapsed // 3600)
        m = int((self._elapsed % 3600) // 60)
        s = int(self._elapsed % 60)
        if h > 0:
            txt = f"{h:02d}:{m:02d}:{s:02d}"
        else:
            txt = f"{m:02d}:{s:02d}"
        try:
            self._label.config(text=txt)
        except Exception:
            self._running = False
            return
        self._win.after(500, self._tick)

    def hide(self):
        """隐藏计时浮窗"""
        self._running = False
        if self._win:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None


# ======================== 录制核心 ========================

class ScreenRecorder:
    """屏幕录制引擎（v4 支持音频）"""

    def __init__(self):
        self._recording = False
        self._paused = False
        self._thread = None
        self._fps = 15
        self._monitor = None
        self._region = None
        self._output_path = ""
        self._writer = None
        self._frame_count = 0
        self._start_time = 0.0
        self._on_status = None
        self._mode = "unknown"
        # 音频
        self._enable_audio = False
        self._audio_thread = None
        self._audio_tempfile = None
        self._audio_device = None
        self._audio_samplerate = 44100

    @property
    def is_recording(self):
        return self._recording

    @property
    def is_paused(self):
        return self._paused

    @property
    def fps(self):
        return self._fps

    @property
    def output_path(self):
        return self._output_path

    @property
    def frame_count(self):
        return self._frame_count

    @property
    def mode(self):
        return self._mode

    @property
    def enable_audio(self):
        return self._enable_audio

    def set_fps(self, fps: int):
        self._fps = fps

    def set_output(self, path: str):
        self._output_path = path

    def set_audio(self, enabled: bool):
        """启用/禁用系统音频录制"""
        self._enable_audio = enabled
        if enabled:
            self._find_loopback_device()

    def set_region_fullscreen(self):
        """全屏录制：记录所有显示器的并集区域"""
        self._region = None
        # 只存坐标字典，不持有 sct 对象
        with mss.mss() as sct:
            m = sct.monitors[0]
            self._monitor = {"left": m["left"], "top": m["top"],
                             "width": m["width"], "height": m["height"]}
        self._mode = "fullscreen"

    def set_region_custom(self, left: int, top: int, width: int, height: int):
        """自定义区域录制"""
        self._monitor = None
        # ── 关键修复：yuv420p 编码要求宽高为偶数 ──
        # 将奇数尺寸向下取整到偶数，避免编码失败导致空文件
        even_w = width & ~1   # 向下取偶数
        even_h = height & ~1
        if even_w < 2:
            even_w = 2
        if even_h < 2:
            even_h = 2
        self._region = {"left": left, "top": top, "width": even_w, "height": even_h}
        self._mode = "region"

    def set_region_window(self, left: int, top: int, width: int, height: int):
        """窗口录制"""
        self._monitor = None
        self._region = {"left": left, "top": top, "width": width, "height": height}
        self._mode = "window"

    def set_status_callback(self, cb):
        self._on_status = cb

    def _status(self, msg: str):
        if self._on_status:
            self._on_status(msg)

    # ── 音频设备 ──

    def _find_loopback_device(self):
        """查找 WASAPI 回环设备（系统音频捕获）"""
        try:
            devices = sd.query_devices()
            # WASAPI loopback 设备通常名称含 "Loopback" 或在 hostapi 为 WASAPI 的输入设备中
            for i, dev in enumerate(devices):
                if dev["max_input_channels"] > 0 and "loopback" in dev["name"].lower():
                    self._audio_device = i
                    self._audio_samplerate = int(dev["default_samplerate"])
                    self._status(f"音频设备: {dev['name']}")
                    return
            # 回退：使用 WASAPI 默认输入设备（麦克风）
            try:
                default_input = sd.query_hostapis()[0]["default_input_device"]
                info = sd.query_devices(default_input)
                self._audio_device = default_input
                self._audio_samplerate = int(info["default_samplerate"])
                self._status(f"音频设备(麦克风): {info['name']}")
            except Exception:
                self._audio_device = None
                self._status("音频: 未找到可用设备")
        except Exception as e:
            self._audio_device = None
            self._status(f"音频设备查找失败: {e}")

    def _record_audio_loop(self):
        """音频录制线程 — 写入临时 WAV"""
        wf = None
        try:
            self._audio_tempfile = tempfile.NamedTemporaryFile(
                suffix=".wav", delete=False, prefix="sr_audio_"
            )
            temp_path = self._audio_tempfile.name
            self._audio_tempfile.close()

            wf = wave.open(temp_path, "wb")
            wf.setnchannels(2)
            wf.setsampwidth(2)  # 16-bit
            wf.setframerate(self._audio_samplerate)

            # 回调函数：把音频数据写入 WAV
            def _audio_callback(indata, frames, time_info, status):
                if status:
                    pass
                wf.writeframes(indata.tobytes())

            with sd.InputStream(
                device=self._audio_device,
                channels=2,
                samplerate=self._audio_samplerate,
                callback=_audio_callback,
                dtype="int16",
            ) as stream:
                while self._recording:
                    time.sleep(0.1)

            # 标记文件路径供合并使用
            self._audio_tempfile = type("_Dummy", (), {"name": temp_path})()

        except Exception as e:
            self._status(f"音频录制错误: {e}")
            self._audio_tempfile = None
        finally:
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass

    def _merge_audio_video(self, video_path: str, audio_path: str) -> str:
        """用 ffmpeg 将音频合并到视频中"""
        merged_path = video_path.replace(".mp4", "_merged.mp4")
        # 查找 ffmpeg
        ffmpeg = os.environ.get("IMAGEIO_FFMPEG_EXE", "")
        if not ffmpeg or not os.path.exists(ffmpeg):
            # 尝试在 PATH 中找
            ffmpeg = "ffmpeg"

        cmd = [
            ffmpeg,
            "-i", video_path,
            "-i", audio_path,
            "-c:v", "copy",
            "-c:a", "aac",
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-shortest",
            "-y",
            merged_path,
        ]
        try:
            subprocess.run(cmd, capture_output=True, check=True, timeout=120)
            # 替换原文件
            os.replace(merged_path, video_path)
            self._status("音频已合并")
            return video_path
        except Exception as e:
            self._status(f"音频合并失败: {e}")
            return video_path

    # ── 录制控制 ──

    def start(self):
        if self._recording:
            return False
        if not self._output_path:
            now = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._output_path = str(Path.home() / "Desktop" / f"recording_{now}.mp4")
        self._recording = True
        self._paused = False
        self._frame_count = 0
        self._thread = threading.Thread(target=self._record_loop, daemon=True)
        self._thread.start()
        # 启动音频录制线程
        if self._enable_audio:
            self._audio_thread = threading.Thread(target=self._record_audio_loop, daemon=True)
            self._audio_thread.start()
        return True

    def stop(self):
        self._recording = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        if self._audio_thread and self._audio_thread.is_alive():
            self._audio_thread.join(timeout=5)
        # 合并音频到视频
        if self._enable_audio and self._audio_tempfile is not None:
            temp_path = self._audio_tempfile.name
            if os.path.exists(temp_path) and os.path.getsize(temp_path) > 44:
                self._status("正在合并音频...")
                self._merge_audio_video(self._output_path, temp_path)
            # 清理临时音频文件
            try:
                os.unlink(temp_path)
            except Exception:
                pass
        self._status("已停止")

    def pause(self):
        self._paused = True
        self._status("已暂停")

    def resume(self):
        self._paused = False
        self._status("录制中...")

    def _record_loop(self):
        """录制主循环，在独立线程中运行"""
        import copy, traceback as _tb
        writer = None
        start_time = time.time()
        frame_count = 0
        output = ""
        try:
            fps = self._fps
            output = self._output_path

            # ── 调试：打印录制参数 ──
            print(f"[RecordLoop] 开始录制线程: fps={fps}, output={output}", file=sys.stderr, flush=True)
            print(f"[RecordLoop] _region={self._region}, _monitor={self._monitor}", file=sys.stderr, flush=True)

            # ── 第一步：确定并校验抓取区域（在创建 writer 之前） ──
            with mss.mss() as sct:
                if self._region is not None:
                    grab_region = copy.deepcopy(self._region)
                elif self._monitor is not None:
                    grab_region = copy.deepcopy(self._monitor)
                else:
                    grab_region = {"left": sct.monitors[0]["left"],
                                   "top": sct.monitors[0]["top"],
                                   "width": sct.monitors[0]["width"],
                                   "height": sct.monitors[0]["height"]}
                    print(f"[RecordLoop] 保底全屏: {grab_region}", file=sys.stderr, flush=True)

                # 校验区域
                rw, rh = grab_region.get("width", 0), grab_region.get("height", 0)
                if rw <= 0 or rh <= 0:
                    self._status(f"错误: 无效的录制区域 {rw}x{rh}")
                    return
                # yuv420p 要求偶数的安全校验
                if (rw & 1) or (rh & 1):
                    print(f"[RecordLoop] 警告: 尺寸 {rw}x{rh} 非偶数，自动调整", file=sys.stderr, flush=True)
                    grab_region["width"] = rw & ~1
                    grab_region["height"] = rh & ~1

                # 预抓一帧验证区域有效性
                try:
                    test_shot = sct.grab(grab_region)
                    if test_shot is None:
                        self._status("错误: 预抓帧返回 None")
                        print("[RecordLoop] 预抓帧失败: None", file=sys.stderr, flush=True)
                        return
                    test_frame = np.array(test_shot, dtype=np.uint8)
                    print(f"[RecordLoop] 预抓帧 shape={test_frame.shape}, size={test_frame.size}", file=sys.stderr, flush=True)
                    if test_frame.size == 0:
                        self._status("错误: 预抓帧为空")
                        return
                except Exception as pre_err:
                    self._status(f"预抓帧错误: {pre_err}")
                    _tb.print_exc(file=sys.stderr)
                    return

            self._status(f"录制中... 区域: left={grab_region.get('left')} top={grab_region.get('top')} {grab_region.get('width')}x{grab_region.get('height')}")
            print(f"[RecordLoop] 最终区域={grab_region}", file=sys.stderr, flush=True)

            # ── 第二步：创建 writer 并开始录制 ──
            writer = imageio.get_writer(
                output, fps=fps, codec="libx264",
                quality=8, pixelformat="yuv420p", macro_block_size=1,
            )
            print(f"[RecordLoop] writer 创建成功", file=sys.stderr, flush=True)
            frame_interval = 1.0 / fps

            with mss.mss() as sct:
                while self._recording:
                    loop_start = time.time()
                    if not self._paused:
                        try:
                            shot = sct.grab(grab_region)
                            if shot is None:
                                self._status("错误: sct.grab() 返回 None")
                                print("[RecordLoop] sct.grab() 返回 None", file=sys.stderr, flush=True)
                                break
                            frame = np.array(shot, dtype=np.uint8)
                            if frame.size == 0:
                                self._status("错误: 抓取到的帧为空")
                                print("[RecordLoop] 帧为空", file=sys.stderr, flush=True)
                                break
                            # mss 返回 BGRA，取前 3 通道再转 RGB
                            frame_rgb = frame[:, :, :3][:, :, ::-1]
                            writer.append_data(frame_rgb)
                            frame_count += 1
                            self._frame_count = frame_count
                            if frame_count == 1:
                                print(f"[RecordLoop] 首帧写入成功, shape={frame_rgb.shape}", file=sys.stderr, flush=True)
                        except Exception as grab_err:
                            self._status(f"抓帧错误: {grab_err}")
                            _tb.print_exc(file=sys.stderr)
                            break
                    elapsed = time.time() - loop_start
                    sleep_time = frame_interval - elapsed
                    if sleep_time > 0:
                        time.sleep(sleep_time)
        except Exception as e:
            self._status(f"录制错误: {e}")
            _tb.print_exc(file=sys.stderr)
        finally:
            if writer is not None:
                try:
                    writer.close()
                    print(f"[RecordLoop] writer.close() 成功", file=sys.stderr, flush=True)
                except Exception as close_err:
                    print(f"[RecordLoop] writer.close() 异常: {close_err}", file=sys.stderr, flush=True)
            duration = time.time() - start_time
            actual_fps = frame_count / duration if duration > 0 else 0
            fsize = os.path.getsize(output) if output and os.path.exists(output) else 0
            if frame_count > 0:
                self._status(f"完成 | {frame_count}帧 | {duration:.1f}s | {actual_fps:.1f}fps | 文件大小: {fsize}B")
            print(f"[RecordLoop] 录制结束: {frame_count}帧 | {duration:.1f}s | {actual_fps:.1f}fps | 文件大小={fsize}B", file=sys.stderr, flush=True)
            self._recording = False


# ======================== 主 GUI ========================

class ScreenRecorderApp:
    """录屏工具 GUI v3"""

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("桌面录屏工具 v4")
        self.root.geometry("760x720")
        self.root.minsize(720, 660)
        self.root.configure(bg="#1e1e2e")

        self.recorder = ScreenRecorder()
        self.recorder.set_status_callback(self._update_status)
        self.history = HistoryManager()
        self._starting = False  # 防止重复点击"开始录制"

        # 覆盖层引用
        self._border_overlay = None   # RegionBorderOverlay 实例
        self._timer_overlay = None    # RecordingTimerOverlay 实例

        self._mode_var = tk.StringVar(value="fullscreen")
        self._selected_window = None
        self._selected_region = None
        self._region_label_text = tk.StringVar(value="")
        self._start_time = None

        self._setup_style()
        self._build_ui()
        self._refresh_monitors()
        self._refresh_history_list()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── 颜色 ──

    def _setup_style(self):
        self.c = {
            "bg": "#1e1e2e", "card": "#2a2a3c",
            "accent": "#7c3aed", "accent_hover": "#6d28d9",
            "red": "#ef4444", "red_hover": "#dc2626",
            "amber": "#f59e0b", "green": "#22c55e",
            "text": "#e2e8f0", "text_dim": "#94a3b8",
            "input_bg": "#3a3a50", "input_bd": "#4a4a60",
        }

    # ── 构建 UI ──

    def _build_ui(self):
        c = self.c
        # 标题
        header = tk.Frame(self.root, bg=c["bg"])
        header.pack(fill="x", padx=20, pady=(20, 8))
        tk.Label(header, text="桌面录屏工具  v4",
                 font=("Microsoft YaHei UI", 18, "bold"), fg=c["text"], bg=c["bg"]
                 ).pack(side="left")

        # ──── 录制模式卡片 ────
        card_mode = tk.Frame(self.root, bg=c["card"], bd=0)
        card_mode.pack(fill="x", padx=20, pady=4)
        tk.Label(card_mode, text="录制模式", font=("Microsoft YaHei UI", 11, "bold"),
                 fg=c["text"], bg=c["card"]).pack(anchor="w", padx=15, pady=(12, 2))

        mode_bar = tk.Frame(card_mode, bg=c["card"])
        mode_bar.pack(fill="x", padx=15, pady=(0, 5))

        for text, val in [("全屏", "fullscreen"), ("区域选择", "region"), ("窗口录制", "window")]:
            tk.Radiobutton(
                mode_bar, text=text, variable=self._mode_var, value=val,
                bg=c["card"], fg=c["text"], selectcolor=c["card"],
                activebackground=c["card"], activeforeground=c["accent"],
                font=("Microsoft YaHei UI", 10), indicatoron=True,
                command=self._on_mode_change,
            ).pack(side="left", padx=(0, 24))

        self._mode_action_frame = tk.Frame(card_mode, bg=c["card"])
        self._mode_action_frame.pack(fill="x", padx=15, pady=(2, 12))

        # 区域选择
        self._region_btn = tk.Button(
            self._mode_action_frame, text="拖选区域", command=self._open_region_selector,
            bg=c["accent"], fg="white", font=("Microsoft YaHei UI", 10, "bold"),
            relief="flat", padx=14, pady=4, cursor="hand2",
            activebackground=c["accent_hover"],
        )
        self._region_info = tk.Label(
            self._mode_action_frame, textvariable=self._region_label_text,
            fg=c["text_dim"], bg=c["card"], font=("Consolas", 10),
        )
        # 显示边框按钮
        self._show_border_btn = tk.Button(
            self._mode_action_frame, text="显示边框", command=self._toggle_border,
            bg=c["green"], fg="white", font=("Microsoft YaHei UI", 9),
            relief="flat", padx=10, pady=4, cursor="hand2",
            activebackground="#16a34a",
        )

        # 窗口选择
        self._window_list_var = tk.StringVar()
        self._window_combo = ttk.Combobox(
            self._mode_action_frame, textvariable=self._window_list_var,
            state="readonly", width=38, font=("Microsoft YaHei UI", 10),
        )
        self._window_combo.bind("<<ComboboxSelected>>", self._on_window_select)
        self._refresh_btn = tk.Button(
            self._mode_action_frame, text="刷新窗口", command=self._refresh_window_list,
            bg=c["accent"], fg="white", font=("Microsoft YaHei UI", 9),
            relief="flat", padx=10, pady=4, cursor="hand2",
            activebackground=c["accent_hover"],
        )

        # ──── 录制设置卡片 ────
        card_set = tk.Frame(self.root, bg=c["card"], bd=0)
        card_set.pack(fill="x", padx=20, pady=4)
        tk.Label(card_set, text="录制设置", font=("Microsoft YaHei UI", 11, "bold"),
                 fg=c["text"], bg=c["card"]).pack(anchor="w", padx=15, pady=(12, 2))

        set_frame = tk.Frame(card_set, bg=c["card"])
        set_frame.pack(fill="x", padx=15, pady=(0, 12))

        tk.Label(set_frame, text="帧率:", fg=c["text_dim"], bg=c["card"],
                 font=("Microsoft YaHei UI", 10)).grid(row=0, column=0, sticky="w")
        self.fps_var = tk.IntVar(value=15)
        ttk.Spinbox(set_frame, from_=1, to=60, textvariable=self.fps_var,
                      width=5, font=("Consolas", 10)).grid(row=0, column=1, padx=(6, 20))

        tk.Label(set_frame, text="倒计时:", fg=c["text_dim"], bg=c["card"],
                 font=("Microsoft YaHei UI", 10)).grid(row=0, column=2, sticky="w")
        self.countdown_var = tk.IntVar(value=COUNTDOWN_SECONDS)
        ttk.Spinbox(set_frame, from_=0, to=10, textvariable=self.countdown_var,
                      width=5, font=("Consolas", 10)).grid(row=0, column=3, padx=(6, 4))
        tk.Label(set_frame, text="秒(0=无)", fg=c["text_dim"], bg=c["card"],
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=4, sticky="w", padx=(0, 20))

        tk.Label(set_frame, text="输出:", fg=c["text_dim"], bg=c["card"],
                 font=("Microsoft YaHei UI", 10)).grid(row=0, column=5, sticky="w")
        self.output_var = tk.StringVar(value=str(Path.home() / "Desktop"))
        out_f = tk.Frame(set_frame, bg=c["card"])
        out_f.grid(row=0, column=6, sticky="ew")
        tk.Entry(out_f, textvariable=self.output_var, width=22, bg=c["input_bg"],
                fg=c["text"], font=("Microsoft YaHei UI", 9), relief="flat",
                highlightthickness=1, highlightbackground=c["input_bd"]
                ).pack(side="left")
        tk.Button(out_f, text="...", command=self._browse_output, bg=c["accent"],
                  fg="white", font=("Microsoft YaHei UI", 8, "bold"), relief="flat",
                  padx=8, cursor="hand2", activebackground=c["accent_hover"]
                  ).pack(side="left", padx=(4, 0))
        set_frame.columnconfigure(6, weight=1)

        # v4: 音频录制开关
        self.audio_var = tk.BooleanVar(value=False)
        self._audio_cb = tk.Checkbutton(
            set_frame, text="录制系统音频", variable=self.audio_var,
            bg=c["card"], fg=c["text_dim"], selectcolor=c["card"],
            activebackground=c["card"], activeforeground=c["green"],
            font=("Microsoft YaHei UI", 9),
            command=self._on_audio_toggle,
        )
        self._audio_cb.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self._audio_status = tk.Label(
            set_frame, text="", fg=c["text_dim"], bg=c["card"],
            font=("Microsoft YaHei UI", 8),
        )
        self._audio_status.grid(row=1, column=3, columnspan=4, sticky="w", pady=(8, 0))

        # ──── 控制按钮 ────
        btn_frame = tk.Frame(self.root, bg=c["bg"])
        btn_frame.pack(fill="x", padx=20, pady=(8, 4))

        self.start_btn = tk.Button(
            btn_frame, text=" 开始录制", command=self._start_recording,
            bg=c["accent"], fg="white", font=("Microsoft YaHei UI", 12, "bold"),
            relief="flat", padx=24, pady=10, cursor="hand2",
            activebackground=c["accent_hover"],
        )
        self.start_btn.pack(side="left")

        self.pause_btn = tk.Button(
            btn_frame, text=" 暂停", command=self._toggle_pause,
            bg=c["amber"], fg="white", font=("Microsoft YaHei UI", 12, "bold"),
            relief="flat", padx=24, pady=10, cursor="hand2",
            activebackground="#d97706", state="disabled",
        )
        self.pause_btn.pack(side="left", padx=(10, 0))

        self.stop_btn = tk.Button(
            btn_frame, text=" 停止", command=self._stop_recording,
            bg=c["red"], fg="white", font=("Microsoft YaHei UI", 12, "bold"),
            relief="flat", padx=24, pady=10, cursor="hand2",
            activebackground=c["red_hover"], state="disabled",
        )
        self.stop_btn.pack(side="left", padx=(10, 0))

        # ──── 状态 + 显示器 ────
        status_card = tk.Frame(self.root, bg=c["card"], bd=0)
        status_card.pack(fill="x", padx=20, pady=4)

        self.status_label = tk.Label(
            status_card, text="就绪 — 选择模式和设置后开始录制",
            fg=c["text_dim"], bg=c["card"],
            font=("Microsoft YaHei UI", 10), anchor="w",
        )
        self.status_label.pack(fill="x", padx=15, pady=(8, 2))

        self.monitor_label = tk.Label(
            status_card, text="",
            fg=c["text_dim"], bg=c["card"],
            font=("Microsoft YaHei UI", 9), anchor="w",
        )
        self.monitor_label.pack(fill="x", padx=15, pady=(0, 8))

        # ──── 历史记录 ────
        card_hist = tk.Frame(self.root, bg=c["card"], bd=0)
        card_hist.pack(fill="both", expand=True, padx=20, pady=(4, 16))

        hist_header = tk.Frame(card_hist, bg=c["card"])
        hist_header.pack(fill="x", padx=15, pady=(10, 2))
        tk.Label(hist_header, text="历史记录（双击行打开视频）",
                 font=("Microsoft YaHei UI", 11, "bold"),
                 fg=c["text"], bg=c["card"]).pack(side="left")
        tk.Button(hist_header, text="清空全部", command=self._clear_history,
                  bg=c["red"], fg="white", font=("Microsoft YaHei UI", 8),
                  relief="flat", padx=10, pady=3, cursor="hand2",
                  activebackground=c["red_hover"]).pack(side="right")

        tree_frame = tk.Frame(card_hist, bg=c["card"])
        tree_frame.pack(fill="both", expand=True, padx=15, pady=(0, 10))

        style = ttk.Style()
        style.theme_use("default")
        style.configure("History.Treeview",
                        background="#2a2a3c", foreground="#e2e8f0",
                        fieldbackground="#2a2a3c", rowheight=28,
                        font=("Microsoft YaHei UI", 9))
        style.configure("History.Treeview.Heading",
                        background="#3a3a50", foreground="#94a3b8",
                        font=("Microsoft YaHei UI", 9, "bold"))
        style.map("History.Treeview", background=[("selected", "#7c3aed")])

        cols = ("时间", "文件名", "时长", "文件大小", "分辨率", "模式", "路径")
        self._hist_tree = ttk.Treeview(tree_frame, columns=cols, show="headings",
                                        style="History.Treeview", height=6)
        col_widths = [125, 155, 55, 75, 85, 55, 250]
        for i, (col, w) in enumerate(zip(cols, col_widths)):
            self._hist_tree.heading(col, text=col)
            self._hist_tree.column(col, width=w, anchor="w", stretch=(i == 6))

        vsb = ttk.Scrollbar(tree_frame, orient="vertical", command=self._hist_tree.yview)
        self._hist_tree.configure(yscrollcommand=vsb.set)
        self._hist_tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        # 绑定事件
        self._hist_tree.bind("<Button-3>", self._on_history_right_click)
        self._hist_tree.bind("<Double-1>", self._on_history_double_click)

        self._hist_menu = tk.Menu(self.root, tearoff=0, bg="#2a2a3c", fg="#e2e8f0",
                                  font=("Microsoft YaHei UI", 9),
                                  activebackground="#7c3aed", activeforeground="white")
        self._hist_menu.add_command(label="打开视频文件", command=self._history_play)
        self._hist_menu.add_command(label="打开文件所在位置", command=self._history_open_folder)
        self._hist_menu.add_separator()
        self._hist_menu.add_command(label="删除此记录", command=self._history_delete)

        self._on_mode_change()

    # ── 模式切换 ──

    def _on_mode_change(self):
        mode = self._mode_var.get()
        for w in self._mode_action_frame.winfo_children():
            w.pack_forget()
        self._region_label_text.set("")
        self._hide_border()

        if mode == "fullscreen":
            self._region_label_text.set("所有显示器合并区域")
            self._region_info.pack(side="left", padx=(10, 0))
            self._selected_region = None

        elif mode == "region":
            self._region_btn.pack(side="left")
            if self._selected_region:
                l, t, w, h = self._selected_region
                self._region_label_text.set(f"{w}x{h}  @ ({l},{t})")
                self._show_border_btn.pack(side="left", padx=(8, 0))
            self._region_info.pack(side="left", padx=(10, 0))

        elif mode == "window":
            self._window_combo.pack(side="left")
            self._refresh_btn.pack(side="left", padx=(6, 0))
            self._region_info.pack(side="left", padx=(10, 0))
            self._refresh_window_list()

    # ── 区域边框显示/隐藏 ──

    def _toggle_border(self):
        if self._border_overlay is not None:
            self._hide_border()
            return
        if not self._selected_region:
            return
        l, t, w, h = self._selected_region
        self._border_overlay = RegionBorderOverlay(l, t, w, h)
        self._border_overlay.show()
        self._show_border_btn.config(text="隐藏边框")

    def _hide_border(self):
        if self._border_overlay is not None:
            self._border_overlay.hide()
            self._border_overlay = None
        try:
            self._show_border_btn.config(text="显示边框")
        except Exception:
            pass

    def _show_recording_border(self):
        """录制开始时显示边框（区域/窗口模式）"""
        mode = self._mode_var.get()
        if mode == "region" and self._selected_region:
            l, t, w, h = self._selected_region
            self._hide_border()  # 先清理旧的
            self._border_overlay = RegionBorderOverlay(l, t, w, h)
            self._border_overlay.show()
        elif mode == "window" and self._selected_window:
            l, t, w, h, hwnd, title = self._selected_window
            self._hide_border()  # 先清理旧的
            self._border_overlay = RegionBorderOverlay(l, t, w, h)
            self._border_overlay.show()
        # 全屏模式不显示边框

    # ── 区域选择 ──

    def _open_region_selector(self):
        self.root.iconify()
        time.sleep(0.25)
        self._hide_border()
        RegionSelector(callback=self._on_region_selected).show()

    def _on_region_selected(self, result):
        self.root.deiconify()
        self.root.lift()
        if result is None:
            self._region_label_text.set("已取消选择")
            self._selected_region = None
            return
        l, t, w, h = result
        self._selected_region = result
        self._region_label_text.set(f"{w}x{h}  @ ({l},{t})")
        # 自动显示边框
        self._hide_border()
        self._border_overlay = RegionBorderOverlay(l, t, w, h)
        self._border_overlay.show()
        if hasattr(self, '_show_border_btn'):
            self._show_border_btn.config(text="隐藏边框")

    # ── 窗口选择 ──

    def _refresh_window_list(self):
        try:
            windows = WindowEnumerator.get_visible_windows()
            display = [f"{w['title'][:45]}  ({w['width']}x{w['height']})" for w in windows]
            self._window_combo["values"] = display
            self._window_data = windows
            if display:
                self._window_combo.current(0)
                self._on_window_select()
        except Exception as e:
            messagebox.showwarning("获取窗口失败", str(e))

    def _on_window_select(self, event=None):
        idx = self._window_combo.current()
        if idx >= 0 and hasattr(self, '_window_data') and self._window_data:
            w = self._window_data[idx]
            self._selected_window = (w["left"], w["top"], w["width"], w["height"],
                                       w["hwnd"], w["title"])
            self._region_label_text.set(
                f"窗口: {w['title'][:28]}  |  {w['width']}x{w['height']}"
            )

    # ── 设置 ──

    def _browse_output(self):
        """修复bug：使用当前文本框路径作为初始目录"""
        current = self.output_var.get()
        init_dir = current if os.path.isdir(current) else str(Path.home() / "Desktop")
        path = filedialog.askdirectory(title="选择输出目录", initialdir=init_dir)
        if path:
            self.output_var.set(path)

    def _on_audio_toggle(self):
        """音频录制开关回调"""
        enabled = self.audio_var.get()
        if enabled:
            # 触发设备查找
            self.recorder.set_audio(True)
            self._audio_status.config(
                text="(查找设备中...)", fg=self.c["amber"]
            )
            self.root.after(500, self._update_audio_status)
        else:
            self.recorder.set_audio(False)
            self._audio_status.config(text="")

    def _update_audio_status(self):
        """更新音频设备状态显示"""
        if self.recorder.enable_audio:
            if self.recorder._audio_device is not None:
                self._audio_status.config(
                    text=f"(已就绪)", fg=self.c["green"]
                )
            else:
                self._audio_status.config(
                    text="(未找到设备，将使用麦克风)", fg=self.c["amber"]
                )

    def _refresh_monitors(self):
        try:
            with mss.mss() as sct:
                monitors = sct.monitors
                total = monitors[0]
                lines = [f"总分辨率: {total['width']}x{total['height']}"]
                for i, m in enumerate(monitors[1:], 1):
                    lines.append(f"  显示器{i}: {m['width']}x{m['height']}  @ ({m['left']},{m['top']})")
                self.monitor_label.config(text="  |  ".join(lines))
        except Exception:
            self.monitor_label.config(text="无法获取显示器信息")

    def _update_status(self, msg: str):
        self.root.after(0, lambda: self.status_label.config(text=msg))

    def _set_buttons_state(self, recording: bool, paused: bool = False):
        if recording:
            self.start_btn.config(state="disabled")
            self.pause_btn.config(state="normal", text=" 继续" if paused else " 暂停")
            self.stop_btn.config(state="normal")
        else:
            self.start_btn.config(state="normal")
            self.pause_btn.config(state="disabled", text=" 暂停")
            self.stop_btn.config(state="disabled")

    # ── 录制控制 ──

    def _start_recording(self):
        # 防止重复点击
        if self._starting or self.recorder.is_recording:
            return
        self._starting = True

        mode = self._mode_var.get()
        fps = self.fps_var.get()
        if fps < 1 or fps > 60:
            messagebox.showwarning("参数错误", "帧率范围 1~60")
            self._starting = False
            return

        output_dir = self.output_var.get()
        if not os.path.isdir(output_dir):
            messagebox.showwarning("路径错误", "输出目录不存在，请重新选择")
            self._starting = False
            return

        now = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_path = os.path.join(output_dir, f"recording_{now}.mp4")

        if mode == "fullscreen":
            self.recorder.set_region_fullscreen()
        elif mode == "region":
            if not self._selected_region:
                messagebox.showwarning("未选择", "请先拖选录制区域")
                self._starting = False
                return
            l, t, w, h = self._selected_region
            print(f"[DEBUG] 区域录制参数: left={l}, top={t}, width={w}, height={h}", file=sys.stderr, flush=True)
            self.recorder.set_region_custom(l, t, w, h)
        elif mode == "window":
            if not self._selected_window:
                messagebox.showwarning("未选择", "请先选择一个窗口")
                self._starting = False
                return
            l, t, w, h, hwnd, title = self._selected_window
            try:
                WindowEnumerator.set_foreground(hwnd)
                time.sleep(0.3)
                windows = WindowEnumerator.get_visible_windows()
                for win in windows:
                    if win["hwnd"] == hwnd:
                        l, t, w, h = win["left"], win["top"], win["width"], win["height"]
                        break
            except Exception:
                pass
            self.recorder.set_region_window(l, t, w, h)

        self.recorder.set_fps(fps)
        self.recorder.set_output(output_path)
        self.recorder.set_audio(self.audio_var.get())

        cd = self.countdown_var.get()
        if cd > 0:
            self.root.iconify()
            time.sleep(0.2)
            # 倒计时期间保持 _starting=True，回调中重置
            CountdownWindow(seconds=cd, callback=lambda: self._do_start(fps)).show()
        else:
            self._do_start(fps)

    def _do_start(self, fps: int = 15):
        # v4: 倒计时结束后不再弹出主窗口，保持后台录制
        self._starting = False  # 重置保护锁
        if self.recorder.start():
            self._set_buttons_state(recording=True)
            self._start_time = datetime.now()
            # 显示计时浮窗
            self._timer_overlay = RecordingTimerOverlay()
            self._timer_overlay.show(fps)
            # 区域/窗口模式下显示边框（让用户直观看到录制范围）
            self._show_recording_border()

    def _toggle_pause(self):
        if self.recorder.is_paused:
            self.recorder.resume()
            self._set_buttons_state(recording=True, paused=False)
            if self._timer_overlay:
                self._timer_overlay.show(self.recorder.fps)
        else:
            self.recorder.pause()
            self._set_buttons_state(recording=True, paused=True)
            if self._timer_overlay:
                self._timer_overlay.hide()

    def _stop_recording(self):
        self._starting = False  # 重置保护锁
        self.recorder.stop()
        self._set_buttons_state(recording=False)

        # 隐藏计时浮窗
        if self._timer_overlay:
            self._timer_overlay.hide()
            self._timer_overlay = None

        # 隐藏录制边框
        self._hide_border()

        output = self.recorder.output_path
        if os.path.exists(output):
            duration = (datetime.now() - self._start_time).total_seconds() if self._start_time else 0
            size_mb = os.path.getsize(output) / 1024 / 1024
            self.status_label.config(text=f"已保存: {os.path.basename(output)}  ({size_mb:.1f} MB)")

            mode = self.recorder.mode
            if mode == "fullscreen":
                with mss.mss() as sct:
                    m = sct.monitors[0]
                    resolution = f"{m['width']}x{m['height']}"
            elif self._selected_region:
                l, t, w, h = self._selected_region
                resolution = f"{w}x{h}"
            elif self._selected_window:
                l, t, w, h, hwnd, title = self._selected_window
                resolution = f"{w}x{h}"
            else:
                resolution = "?"

            self.history.add({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "filename": os.path.basename(output),
                "path": output,
                "duration": int(duration),
                "resolution": resolution,
                "mode": mode,
                "fps": self.recorder.fps,
                "size_mb": round(size_mb, 1),
            })
            self._refresh_history_list()

    # ── 历史记录 UI ──

    def _refresh_history_list(self):
        for row in self._hist_tree.get_children():
            self._hist_tree.delete(row)
        mode_map = {"fullscreen": "全屏", "region": "区域", "window": "窗口"}
        for rec in self.history.records:
            duration = rec.get("duration", 0)
            h = duration // 3600
            m = (duration % 3600) // 60
            s = duration % 60
            if h > 0:
                dur_str = f"{h:d}:{m:02d}:{s:02d}"
            else:
                dur_str = f"{m:02d}:{s:02d}"
            mode_str = mode_map.get(rec.get("mode", ""), rec.get("mode", "?"))
            size_mb = rec.get("size_mb", 0)
            if size_mb >= 1:
                size_str = f"{size_mb:.1f} MB"
            elif size_mb > 0:
                size_str = f"{size_mb * 1024:.0f} KB"
            else:
                size_str = "?"
            self._hist_tree.insert("", "end", values=(
                rec.get("time", ""),
                rec.get("filename", ""),
                dur_str,
                size_str,
                rec.get("resolution", ""),
                mode_str,
                rec.get("path", ""),
            ))

    def _on_history_right_click(self, event):
        sel = self._hist_tree.selection()
        if sel:
            self._hist_tree.selection_set(sel[0])
            self._hist_menu.post(event.x_root, event.y_root)

    def _on_history_double_click(self, event):
        """双击历史记录行，直接打开视频文件"""
        sel = self._hist_tree.selection()
        if not sel:
            return
        idx = self._hist_tree.index(sel[0])
        if 0 <= idx < len(self.history.records):
            path = self.history.records[idx].get("path", "")
            if os.path.exists(path):
                os.startfile(path)
            else:
                messagebox.showwarning("文件不存在", f"找不到文件:\n{path}")

    def _get_selected_history_index(self):
        sel = self._hist_tree.selection()
        if not sel:
            return -1
        return self._hist_tree.index(sel[0])

    def _history_open_folder(self):
        idx = self._get_selected_history_index()
        if 0 <= idx < len(self.history.records):
            path = self.history.records[idx].get("path", "")
            if os.path.exists(path):
                os.startfile(os.path.dirname(path))

    def _history_play(self):
        idx = self._get_selected_history_index()
        if 0 <= idx < len(self.history.records):
            path = self.history.records[idx].get("path", "")
            if os.path.exists(path):
                os.startfile(path)

    def _history_delete(self):
        idx = self._get_selected_history_index()
        if idx >= 0:
            if messagebox.askyesno("确认删除", "确定要删除这条历史记录吗？\n（不会删除视频文件）"):
                self.history.delete(idx)
                self._refresh_history_list()

    def _clear_history(self):
        if messagebox.askyesno("确认", "确定要清空所有历史记录吗？\n(不会删除视频文件)"):
            self.history.clear_all()
            self._refresh_history_list()

    def _on_close(self):
        if self.recorder.is_recording:
            if messagebox.askyesno("确认退出", "正在录制中，确定要退出吗？"):
                self.recorder.stop()
                self._hide_border()
                if self._timer_overlay:
                    self._timer_overlay.hide()
                self.root.destroy()
        else:
            self._hide_border()
            if self._timer_overlay:
                self._timer_overlay.hide()
            self.root.destroy()

    def run(self):
        self.root.mainloop()


# ======================== 入口 ========================

def main():
    app = ScreenRecorderApp()
    app.run()


if __name__ == "__main__":
    main()
