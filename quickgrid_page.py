# -*- coding: utf-8 -*-
"""网格逐格连点面板（QuickGrid 内核移植版）

来源：D:\\projects\\Poe1marketinside\\grid_clicker_v2.py
只移植「网格逐格连点」这一部分，不含 v2 的循环宏 / 录键 / 语音播报。

与哨兵主程序的解耦约束（改动本文件时不要破坏）：
  1. 单向依赖：本模块不 import 主程序，全部依赖通过构造函数传入。
  2. 零共享可变状态：配置写自己的 clicker_config.json，不碰哨兵配置。
  3. 窄接口：GridClickerPanel(...) / shutdown() / is_running()。
  4. 故障隔离：调用方整体包 try/except，本模块崩了不影响哨兵监测。
  5. 生命周期门控：shutdown() 置 _alive=False；每次点击前 _gate() 校验
     host 仍持有本面板引用 —— 页面一切走，令牌立刻失效，一个点击都发不出去。
"""
import ctypes
import json
import os
import queue
import threading
import time
import tkinter as tk
from ctypes import wintypes

import customtkinter as ctk

try:                      # 放大镜用；缺 PIL 时只降级成“没有放大镜”，取点照常
    from PIL import Image, ImageGrab, ImageTk
except Exception:
    Image = ImageGrab = ImageTk = None

try:
    from pynput import keyboard as _kb
except Exception:      # 打包缺 pynput 时降级：只保留界面停止按钮
    _kb = None


# ---------------------------------------------------------------- Win32
# 注意：DPI 感知由主程序统一声明（Per-Monitor v2），这里不再重复声明，
# 否则两边各自设一次反而可能拿到不同的虚拟化坐标。
user32 = getattr(ctypes, "windll", None)
user32 = user32.user32 if user32 is not None else None
kernel32 = getattr(ctypes, "windll", None)
kernel32 = kernel32.kernel32 if kernel32 is not None else None

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

# 目标窗口关键字：PoE2 优先，其次 PoE1
TARGET_KEYWORDS = ["Path of Exile 2", "Path of Exile"]

# 只看标题会被 Chrome 里「PoE Wiki」这类标签页骗到，所以必须以进程名为主证据：
#   进程名含 pathofexile -> 铁定是游戏，最高分；
#   浏览器进程 -> 直接排除，标题再像也不算。
POE_EXE_HINTS = ("pathofexile",)
BROWSER_EXES = {
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe",
    "vivaldi.exe", "iexplore.exe", "360se.exe", "360chrome.exe",
    "qqbrowser.exe", "quarkpc.exe", "sogouexplorer.exe", "thunder.exe",
}


def get_process_name(hwnd):
    """取窗口所属进程的可执行文件名（小写）。拿不到返回空串。"""
    if not user32 or not kernel32:
        return ""
    try:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
            return ""
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return ""


def get_window_rect(hwnd):
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def get_cursor_pos():
    p = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def set_cursor_pos(x, y):
    user32.SetCursorPos(int(x), int(y))


def mouse_left_click():
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.01)
    user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def get_window_text(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def set_foreground_window(hwnd):
    try:
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def find_window_by_title(keywords):
    """按进程名 + 标题打分挑窗口，返回按可信度从高到低排好的 [(hwnd, title)]。

    打分规则：
      +100 进程名含 pathofexile（游戏本体，最可信）
      + 50 标题含关键字
      标题像但进程是浏览器 -> 直接丢弃（Chrome 开着 PoE Wiki 标签的经典误判）
    """
    scored = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_proc(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = get_window_text(hwnd)
        if not title:
            return True
        exe = get_process_name(hwnd)
        if exe in BROWSER_EXES:
            return True
        low = title.lower()
        title_hit = any(kw.lower() in low for kw in keywords)
        exe_hit = any(h in exe for h in POE_EXE_HINTS)
        if not (title_hit or exe_hit):
            return True
        scored.append(((100 if exe_hit else 0) + (50 if title_hit else 0), hwnd, title))
        return True

    user32.EnumWindows(WNDENUMPROC(enum_proc), 0)
    scored.sort(key=lambda x: -x[0])
    return [(h, t) for _, h, t in scored]


# ---------------------------------------------------------------- 外观
F_TITLE = ("Microsoft YaHei UI", 17, "bold")
F_SUB = ("Microsoft YaHei UI", 12)
F_SECTION = ("Microsoft YaHei UI", 13, "bold")
F_LABEL = ("Microsoft YaHei UI", 13)
F_LABEL_B = ("Microsoft YaHei UI", 13, "bold")
F_BIG = ("Microsoft YaHei UI", 14, "bold")
F_SMALL = ("Microsoft YaHei UI", 12)
F_MONO = ("Consolas", 12)

DEFAULT_PALETTE = {
    "BG": "#141218", "CARD": "#1E1B24", "CARD2": "#2A2632",
    "BORDER": "#3A3542", "BORDER_HI": "#5A5266",
    "RED": "#9E2233", "RED_HOVER": "#B82E40",
    "GOLD": "#D4B878", "GOLD_DIM": "#6A5A46",
    "TEXT": "#EDE7DA", "TEXT_DIM": "#9C9384",
    "GREEN": "#5FC98F", "ORANGE": "#E89A55", "HOVER": "#332E3C",
    "BAR": "#3A3542", "INPUT": "#2A2632", "CANVAS_BG": "#17151B",
}

DEFAULT_CONFIG = {
    "p1": None, "p2": None, "p3": None, "p_pause": None,
    "pause_wait": "500", "rows": "10", "cols": "2",
    "interval": "150", "cpc": "1", "win_title": "",
}


class GridClickerPanel(ctk.CTkFrame):
    """内嵌在主窗口里的网格连点页。关页=失效，见模块头注释第 5 条。"""

    def __init__(self, master, host, tr, config_path, palette=None, on_close=None):
        pal = dict(DEFAULT_PALETTE)
        if palette:
            pal.update({k: v for k, v in palette.items() if v})
        super().__init__(master, fg_color=pal["BG"], corner_radius=0)
        self.P = pal
        self.host = host
        self.tr = tr
        self.on_close = on_close
        self.config_path = config_path

        # ---- 状态
        self._alive = True
        self._running = False
        self._stop_flag = False
        self._worker = None
        self._hwnd = None
        self._win_title = ""
        self._lock_left = 0
        self._lock_top = 0
        self._p1 = None
        self._p2 = None
        self._p3 = None
        self._p_pause = None
        self._pending_kind = None
        self._pick_win = None
        self._pick_state = None
        self._pick_bg = None
        self._host_topmost_before = None
        self._listener = None
        self._stop_key = "f9"
        self._kb_down = False

        self._cfg = self._load_config()
        self._key_q = queue.Queue()
        self._build_ui()
        self._apply_config()
        self._auto_find(silent=True)
        self._start_listener()
        self._poll_keys()
        # 自己铺满宿主页（否则建了 Frame 却没 pack，页面就是一片空白）
        self.pack(fill="both", expand=True)

    # ------------------------------------------------------------ 门控
    def _gate(self):
        """三层门控的最后一环：页面还在、且 host 仍持有本面板，才允许发点击。"""
        return bool(self._alive) and getattr(self.host, "_clicker_panel", None) is self

    def is_running(self):
        return bool(self._running)

    def _c(self, key):
        return self.P.get(key, "#FFFFFF")

# ------------------------------------------------------------ 界面（按 QuickGrid 原布局复刻）
    def _card(self, parent, title):
        card = ctk.CTkFrame(parent, fg_color=self._c("CARD"), corner_radius=10,
                            border_width=1, border_color=self._c("BORDER"))
        card.pack(fill="x", pady=6)
        ctk.CTkLabel(card, text=title, font=F_SECTION, text_color=self._c("GOLD"),
                     anchor="w").pack(fill="x", padx=12, pady=(10, 4))
        return card

    def _gold_btn(self, parent, text, width, cmd):
        """原版那种「暗底 + 金边 + 金字」按钮。"""
        return ctk.CTkButton(parent, text=text, width=width, height=38, font=F_LABEL_B,
                             fg_color=self._c("CARD2"), hover_color=self._c("HOVER"),
                             border_width=1, border_color=self._c("GOLD"),
                             text_color=self._c("GOLD"), command=cmd)

    def _entry(self, parent, width, pack=True):
        e = ctk.CTkEntry(parent, width=width, height=34, fg_color=self._c("INPUT"),
                         border_color=self._c("BORDER"), text_color=self._c("TEXT"),
                         font=F_MONO, justify="center")
        if pack:
            e.pack(side="left", padx=(2, 0))
        e.bind("<KeyRelease>", lambda ev: self._refresh_calc())
        return e

    def _kv(self, parent, label, width=90):
        r = ctk.CTkFrame(parent, fg_color="transparent")
        r.pack(fill="x", pady=3)
        ctk.CTkLabel(r, text=label, text_color=self._c("TEXT_DIM"), font=F_SMALL,
                     width=70, anchor="w").pack(side="left")
        e = self._entry(r, width, pack=False)
        e.pack(side="left", padx=(4, 0))
        return e

    def _point_row(self, parent, label, attr):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=2)
        ctk.CTkLabel(row, text=label, text_color=self._c("TEXT"), font=F_LABEL,
                     width=130, anchor="w").pack(side="left")
        lbl = ctk.CTkLabel(row, text=self.tr("未设置"), text_color=self._c("TEXT_DIM"),
                           font=F_MONO, width=110, anchor="w")
        lbl.pack(side="left", padx=(0, 8))
        self._gold_btn(row, self.tr("捕获"), 90,
                       lambda: self._begin_capture(attr)).pack(side="right")
        return lbl

    def _build_ui(self):
        wrap = ctk.CTkFrame(self, fg_color=self._c("BG"), corner_radius=0)
        wrap.pack(fill="both", expand=True, padx=14, pady=6)

        # ================= 顶部固定标题（含「返回监测」，滚下去也一直点得到）
        header = ctk.CTkFrame(wrap, fg_color="transparent")
        header.pack(fill="x", padx=4, pady=(2, 2))
        ctk.CTkButton(header, text=self.tr("返回监测"), width=96, height=34, font=F_SMALL,
                      fg_color=self._c("CARD2"), hover_color=self._c("HOVER"),
                      border_width=1, border_color=self._c("BORDER"),
                      text_color=self._c("TEXT_DIM"),
                      command=self._on_back).pack(side="right")
        ctk.CTkLabel(header, text=self.tr("网格逐格连点"),
                     font=("Microsoft YaHei UI", 22, "bold"),
                     text_color=self._c("TEXT")).pack(side="left")
        ctk.CTkLabel(header, text="GRID AUTO-CLICKER", font=F_SUB,
                     text_color=self._c("GOLD")).pack(side="left", padx=(10, 0), pady=(10, 0))
        ctk.CTkFrame(wrap, fg_color=self._c("GOLD_DIM"), height=1).pack(
            fill="x", padx=4, pady=(2, 4))

        # ================= 底部常驻区 =================
        # 控制条（开始/停止/测试）与状态条固定贴底，先建先占位：
        # 上面卡片再多，也只能从滚动区里挤，永远挤不掉「开始」。
        dock = ctk.CTkFrame(wrap, fg_color="transparent")

        # ---- 卡片 5：控制
        ccard = self._card(dock, "CONTROL · 控制")
        ctrl = ctk.CTkFrame(ccard, fg_color="transparent")
        ctrl.pack(fill="x", padx=12, pady=(4, 6))
        self.btn_start = ctk.CTkButton(ctrl, text=self.tr("开 始"), height=38,
                                       fg_color=self._c("RED"),
                                       hover_color=self._c("RED_HOVER"),
                                       text_color="#FFFFFF",
                                       font=("Microsoft YaHei UI", 14, "bold"),
                                       command=self._start)
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_stop = ctk.CTkButton(ctrl, text=self.tr("停 止"), height=38, width=100,
                                      fg_color=self._c("CARD2"), hover_color=self._c("HOVER"),
                                      text_color=self._c("TEXT"), state="disabled",
                                      font=("Microsoft YaHei UI", 14, "bold"),
                                      command=self._stop)
        self.btn_stop.pack(side="left", padx=(0, 6))
        self.btn_test = ctk.CTkButton(ctrl, text=self.tr("测试点首格"), height=38, width=110,
                                      fg_color=self._c("CARD2"), hover_color=self._c("HOVER"),
                                      text_color=self._c("GOLD"), font=F_SMALL,
                                      command=self._test_first_cell)
        self.btn_test.pack(side="left")

        optrow = ctk.CTkFrame(ccard, fg_color="transparent")
        optrow.pack(fill="x", padx=12, pady=(0, 10))
        self.var_top = tk.BooleanVar(value=False)
        self.sw_top = ctk.CTkSwitch(optrow, text=self.tr("窗口置顶"), variable=self.var_top,
                                    progress_color=self._c("RED"),
                                    button_color=self._c("TEXT"),
                                    text_color=self._c("TEXT"),
                                    font=F_SMALL, command=self._toggle_top)
        self.sw_top.pack(side="left")
        ctk.CTkLabel(optrow, text=self.tr("网格按窗口相对坐标计算，开始时会锁定窗口原点"),
                     font=F_SMALL, text_color=self._c("TEXT_DIM")).pack(side="right")

        # ---- 状态条
        sbar = ctk.CTkFrame(dock, fg_color=self._c("CARD"), corner_radius=10,
                            border_width=1, border_color=self._c("BORDER"))
        sbar.pack(fill="x", pady=(0, 6))
        srow = ctk.CTkFrame(sbar, fg_color="transparent")
        srow.pack(fill="x", padx=12, pady=(8, 4))
        self.lbl_status = ctk.CTkLabel(srow, text=self.tr("待命"),
                                       text_color=self._c("GREEN"), font=F_LABEL, anchor="w")
        self.lbl_status.pack(side="left")
        self.lbl_prog = ctk.CTkLabel(srow, text="", text_color=self._c("GOLD"), font=F_MONO)
        self.lbl_prog.pack(side="right")
        self.pbar = ctk.CTkProgressBar(sbar, height=8, width=560, fg_color=self._c("CARD2"),
                                       progress_color=self._c("RED"), corner_radius=0)
        self.pbar.set(0)
        self.pbar.pack(fill="x", padx=12, pady=(0, 10))

        self.lbl_hint = ctk.CTkLabel(dock, text="", font=F_SMALL,
                                     text_color=self._c("TEXT_DIM"))
        self.lbl_hint.pack(pady=(0, 6))
        try:
            self.lbl_hint.configure(
                text=self.tr("运行时会隐藏窗口，按 %s 停止") % (self._stop_key or "f9").upper())
        except Exception:
            pass

        dock.pack(side="bottom", fill="x")

        # ================= 上部滚动区 =================
        scroll = ctk.CTkScrollableFrame(wrap, fg_color=self._c("BG"), corner_radius=0)
        scroll.pack(fill="both", expand=True)
        self.scroll = scroll
        ctk.CTkFrame(scroll, fg_color="transparent", height=2).pack(fill="x")   # 占位，防首项被裁

        # ---- 卡片 1：目标窗口
        wcard = self._card(scroll, "TARGET WINDOW · 目标窗口")
        row = ctk.CTkFrame(wcard, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=(4, 10))
        self.lbl_dot = ctk.CTkLabel(row, text="●", text_color=self._c("TEXT_DIM"),
                                    font=("Arial", 14))
        self.lbl_dot.pack(side="left", padx=(0, 8))
        self.lbl_win = ctk.CTkLabel(row, text=self.tr("未绑定"), text_color=self._c("TEXT_DIM"),
                                    font=F_LABEL, anchor="w")
        self.lbl_win.pack(side="left", fill="x", expand=True)
        self._gold_btn(row, self.tr("重新捕获窗口"), 130,
                       lambda: self._begin_capture("window")).pack(side="right")
        ctk.CTkButton(row, text=self.tr("自动查找"), width=96, height=38, font=F_SMALL,
                      fg_color=self._c("CARD2"), hover_color=self._c("HOVER"),
                      border_width=1, border_color=self._c("BORDER"),
                      text_color=self._c("TEXT_DIM"),
                      command=lambda: self._auto_find()).pack(side="right", padx=(0, 8))

        # ---- 卡片 2：三点定位
        pcard = self._card(scroll, "POSITION · 三点定位（停 2 秒自动取点 / 空格立即取 · 6× 放大镜）")
        self.lbl_p1 = self._point_row(pcard, self.tr("① 左上（共享）"), "p1")
        self.lbl_p2 = self._point_row(pcard, self.tr("② 第一格右下"), "p2")
        self.lbl_p3 = self._point_row(pcard, self.tr("③ 整体右下"), "p3")
        self.lbl_calc = ctk.CTkLabel(pcard, text=self.tr("行列以你填的为准"),
                                     text_color=self._c("GREEN"), font=F_BIG,
                                     anchor="w", justify="left")
        self.lbl_calc.pack(fill="x", padx=12, pady=(2, 10))

        # ---- 卡片 3：暂缓按钮（原版整行：值 + 捕获暂缓按钮 + 等待(ms)）
        dcard = self._card(scroll, "DELAY BUTTON · 开始前先点一下")
        drow = ctk.CTkFrame(dcard, fg_color="transparent")
        drow.pack(fill="x", padx=12, pady=(4, 10))
        self.lbl_pp = ctk.CTkLabel(drow, text=self.tr("未设置"), text_color=self._c("TEXT_DIM"),
                                   font=F_MONO, width=120, anchor="w")
        self.lbl_pp.pack(side="left", padx=(0, 10))
        self.btn_pp = self._gold_btn(drow, self.tr("捕获暂缓按钮"), 140,
                                     lambda: self._begin_capture("p_pause"))
        self.btn_pp.pack(side="left")
        ctk.CTkLabel(drow, text=self.tr("等待(ms)"), text_color=self._c("TEXT_DIM"),
                     font=F_SMALL).pack(side="left", padx=(16, 6))
        self.e_pause = self._entry(drow, 84, pack=False)
        self.e_pause.pack(side="left")
        ctk.CTkButton(drow, text=self.tr("清除"), width=64, height=34, font=F_SMALL,
                      fg_color=self._c("CARD2"), hover_color=self._c("HOVER"),
                      border_width=1, border_color=self._c("BORDER"),
                      text_color=self._c("TEXT_DIM"),
                      command=self._clear_pause).pack(side="left", padx=(10, 0))

        # ---- 卡片 4：网格参数 + 预览
        prcard = self._card(scroll, "GRID · 网格参数与预览")
        pr = ctk.CTkFrame(prcard, fg_color="transparent")
        pr.pack(fill="x", padx=12, pady=(4, 10))
        left = ctk.CTkFrame(pr, fg_color="transparent")
        left.pack(side="left", fill="both", expand=True)

        row_rc = ctk.CTkFrame(left, fg_color="transparent")
        row_rc.pack(fill="x", pady=3)
        ctk.CTkLabel(row_rc, text=self.tr("行 × 列"), text_color=self._c("TEXT_DIM"),
                     font=F_SMALL, width=70, anchor="w").pack(side="left")
        self.e_rows = self._entry(row_rc, 60, pack=False)
        self.e_rows.pack(side="left", padx=(4, 6))
        self.e_cols = self._entry(row_rc, 60, pack=False)
        self.e_cols.pack(side="left")

        self.e_int = self._kv(left, self.tr("间隔(ms)"))
        self.e_cpc = self._kv(left, self.tr("每格点击"))

        right = ctk.CTkFrame(pr, fg_color=self._c("CANVAS_BG"), corner_radius=8,
                             border_width=1, border_color=self._c("BORDER"))
        right.pack(side="right", padx=(12, 0))
        self.canvas = tk.Canvas(right, width=170, height=170, bg=self._c("CANVAS_BG"),
                                highlightthickness=0)
        self.canvas.pack(padx=8, pady=8)

        # CTkScrollableFrame 在内容/尺寸变化后会把视口停在半截（竞态，一次修正不够）：
        # 前 3.6 秒内反复检查，只要视口不在顶部就拉回。
        def _pin_top(k=0):
            try:
                cv = self.scroll._parent_canvas
                if cv.yview()[0] > 0.0001:
                    cv.yview_moveto(0)
            except Exception:
                return
            if k < 12:
                self.after(300, lambda: _pin_top(k + 1))

        self.after(300, lambda: _pin_top(0))

    # ------------------------------------------------------------ 状态栏
    def set_status(self, text, color=None):
        if not self._alive:
            return
        try:
            self.lbl_status.configure(text=text,
                                      text_color=color or self._c("TEXT_DIM"))
        except Exception:
            pass

    # ------------------------------------------------------------ 配置
    def _load_config(self):
        cfg = dict(DEFAULT_CONFIG)
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
        return cfg

    def _apply_config(self):
        c = self._cfg
        for key, attr in (("p1", "_p1"), ("p2", "_p2"), ("p3", "_p3"),
                          ("p_pause", "_p_pause")):
            v = c.get(key)
            if isinstance(v, (list, tuple)) and len(v) == 2:
                setattr(self, attr, (int(v[0]), int(v[1])))
        self._refresh_point_labels()
        # 置顶开关只是映哨兵主窗口现状，绝不在这里强改主程序的置顶设置
        try:
            self.var_top.set(bool(self.host.attributes("-topmost")))
        except Exception:
            self.var_top.set(False)
        for e, key in ((self.e_rows, "rows"), (self.e_cols, "cols"),
                       (self.e_int, "interval"), (self.e_cpc, "cpc"),
                       (self.e_pause, "pause_wait")):
            e.delete(0, "end")
            e.insert(0, str(c.get(key, "")))
        t = c.get("win_title") or ""
        if t:
            self._win_title = t
            hits = [h for h in find_window_by_title(TARGET_KEYWORDS)
                    if h[1] == t] if user32 else []
            self._hwnd = hits[0][0] if hits else None
            self.lbl_win.configure(
                text=t if self._hwnd else self.tr("%s（未在运行）") % t,
                text_color=self._c("GREEN") if self._hwnd else self._c("ORANGE"))
        # 上次绑定的窗口没在跑（或从没绑过）时，安静地自动找一次，
        # 找到就直接绑上，找不到保留原来的提示文字，不要覆盖成空话。
        if self._hwnd is None:
            prev = self.lbl_win.cget("text")
            try:
                self._auto_find(silent=True)
            except Exception:
                pass
            if self._hwnd is None and prev:
                self.lbl_win.configure(text=prev)
        self._refresh_calc()
        self._redraw_preview()

    def _save_config(self):
        data = {
            "p1": list(self._p1) if self._p1 else None,
            "p2": list(self._p2) if self._p2 else None,
            "p3": list(self._p3) if self._p3 else None,
            "p_pause": list(self._p_pause) if self._p_pause else None,
            "pause_wait": self.e_pause.get().strip() or "500",
            "rows": self.e_rows.get().strip() or "10",
            "cols": self.e_cols.get().strip() or "2",
            "interval": self.e_int.get().strip() or "150",
            "cpc": self.e_cpc.get().strip() or "1",
            "win_title": self._win_title or "",
            "topmost": bool(self.var_top.get()),
        }
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _refresh_point_labels(self):
        for attr, lbl in (("_p1", self.lbl_p1), ("_p2", self.lbl_p2),
                          ("_p3", self.lbl_p3), ("_p_pause", self.lbl_pp)):
            v = getattr(self, attr)
            if v:
                lbl.configure(text="(%d, %d)" % v, text_color=self._c("GREEN"))
            else:
                lbl.configure(text=self.tr("未设置"), text_color=self._c("TEXT_DIM"))

    def _toggle_top(self, save=True):
        """「窗口置顶」作用在哨兵主窗口上（内嵌页没有自己的窗口），并同步主程序的置顶开关。"""
        v = bool(self.var_top.get())
        try:
            self.host.attributes("-topmost", v)
        except Exception:
            pass
        hv = getattr(self.host, "var_top", None)
        try:
            if hv is not None:
                hv.set(v)
        except Exception:
            pass
        if save:
            self._save_config()

    def _clear_pause(self):
        self._p_pause = None
        self._refresh_point_labels()
        self._save_config()

    # ------------------------------------------------------------ 目标窗口
    def _auto_find(self, silent=False):
        if not user32:
            return
        hits = find_window_by_title(TARGET_KEYWORDS)
        if hits:
            hwnd, title = hits[0]
            self._hwnd = hwnd
            self._win_title = title
            self.lbl_win.configure(text=title, text_color=self._c("GREEN"))
            if not silent:
                self.set_status(self.tr("已找到: %s") % title, self._c("GREEN"))
            self._save_config()
        else:
            self._hwnd = None
            self.lbl_win.configure(text=self.tr("未找到 · 点「捕获窗口」或「自动查找」"),
                                   text_color=self._c("ORANGE"))
            if not silent:
                self.set_status(self.tr("未找到游戏窗口，请先打开游戏，或手动捕获窗口"),
                                self._c("ORANGE"))

    # ------------------------------------------------------------ 抓点
    POINT_NAMES = {"p1": "① 左上（共享）", "p2": "② 第一格右下",
                   "p3": "③ 整体右下", "p_pause": "暂缓按钮（可选）"}

    def _begin_capture(self, kind):
        """点「捕获」→ 铺一层半透明拾取层 → 停稳就自动取点，或按空格立即取。

        取点方式故意不再依赖左键点击：光标悬停到位不动，停 2 秒后走 1 秒倒计时自动取；
        想快就按空格（全局 GetAsyncKeyState 轮询，拾取层不抢焦点才不会把游戏顶黑）。
        左键 / 中键点一下仍然立即取（点击被拾取层吃掉，到不了游戏），右键 / Esc 取消。
        """
        if not self._alive or self._running or self._pending_kind:
            return
        if not user32:
            self.set_status(self.tr("当前系统不支持抓点"), self._c("ORANGE"))
            return
        if kind == "window":
            self._begin_window_pick()
            return
        self._pending_kind = kind
        self._show_pick_overlay(kind)

    # ---- 全屏拾取层 -------------------------------------------------
    LENS_ZOOM = 6          # 固定 6×，与区域框选那套一致
    LENS_SRC = 22          # 采样块边长（原始截图像素）
    IDLE_MS = 2000         # 停稳多久开始倒计时
    CD_SECONDS = 1         # 倒计时秒数（停 2 秒 + 1 秒 ≈ 3 秒就取）

    def _virtual_screen(self):
        """整个虚拟桌面（多显示器取并集），不是主显示器的尺寸。"""
        try:
            x = user32.GetSystemMetrics(76)      # SM_XVIRTUALSCREEN
            y = user32.GetSystemMetrics(77)      # SM_YVIRTUALSCREEN
            w = user32.GetSystemMetrics(78)      # SM_CXVIRTUALSCREEN
            h = user32.GetSystemMetrics(79)      # SM_CYVIRTUALSCREEN
            if w > 0 and h > 0:
                return x, y, w, h
        except Exception:
            pass
        return 0, 0, self.winfo_screenwidth(), self.winfo_screenheight()

    def _show_pick_overlay(self, kind):
        """拾取层：6× 放大镜 + 停稳 2 秒自动倒计时 3 秒取点，点击也能立即取。"""
        label = self.tr(self.POINT_NAMES.get(kind, kind))
        vx, vy, vw, vh = self._virtual_screen()

        # 先抓一张“没有遮罩”的原样屏幕，放大镜才有真实像素可放大
        shot = None
        if ImageGrab is not None:
            try:
                shot = ImageGrab.grab(all_screens=True)
            except Exception:
                try:
                    shot = ImageGrab.grab()
                except Exception:
                    shot = None
        if shot is not None and shot.size == (vw, vh):
            shot_origin = (vx, vy)      # 虚拟桌面整块，原点和画布一致
        elif shot is not None:
            shot_origin = (0, 0)        # 只抓到主显示器，原点在 (0,0)

        try:
            top = tk.Toplevel(self.host)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.configure(bg="#000000")
            top.geometry("%dx%d+%d+%d" % (vw, vh, vx, vy))
            c = tk.Canvas(top, bg="#0B0A0E", highlightthickness=0, cursor="crosshair")
            c.pack(fill="both", expand=True)
        except Exception:
            self._pending_kind = None
            self.set_status(self.tr("拾取层创建失败，请重试"), self._c("ORANGE"))
            return

        gold, dim = self._c("GOLD"), self._c("TEXT_DIM")
        # HDR / 独占全屏下 GDI 截屏常整张全黑，这种“黑图”绝不能拿来当底，
        # 否则就是一块大黑屏，游戏完全看不见。
        shot_black = True
        if shot is not None:
            try:
                small = shot.convert("L").resize((64, 36))
                data = list(small.getdata())
                shot_black = (sum(data) / float(len(data))) < 6
            except Exception:
                shot_black = False

        bg_photo = None
        if shot is not None and not shot_black:
            # 截图压暗后铺满（0.5 而不是更暗，游戏必须看得见）
            try:
                dark = Image.eval(shot.convert("RGB"), lambda p: int(p * 0.5))
                if dark.size != (vw, vh):
                    dark = dark.resize((vw, vh), Image.LANCZOS)
                bg_photo = ImageTk.PhotoImage(dark)
                c.create_image(0, 0, anchor="nw", image=bg_photo)
            except Exception:
                bg_photo = None
        if bg_photo is not None:
            # 关键：必须留强引用。只放局部变量会被回收，画布上的图随之消失 → 整屏变黑。
            self._pick_bg = bg_photo
        else:
            try:
                top.attributes("-alpha", 0.35)   # 抓不到画面时退回半透明，游戏照样可见
            except Exception:
                pass

        c.create_rectangle(0, 0, vw - 1, vh - 1, outline=gold, width=2)
        c.create_text(vw / 2, 44,
                      text=self.tr("捕捉 %s：移到位停 %d 秒 → %d 秒倒计时自动取点，或按空格立即取")
                      % (label, self.IDLE_MS // 1000, self.CD_SECONDS),
                      fill=gold, font=("Microsoft YaHei UI", 16, "bold"))
        lens_ok = (shot is not None and not shot_black)
        c.create_text(vw / 2, 72,
                      text=(self.tr("右键 / Esc 取消　·　光标旁为 %d× 放大镜，%d×%d 像素块逐格可见")
                            % (self.LENS_ZOOM, self.LENS_SRC, self.LENS_SRC)) if lens_ok
                      else self.tr("右键 / Esc 取消　·　当前画面无法截图，放大镜已关闭（游戏可正常看见）"),
                      fill=dim, font=("Microsoft YaHei UI", 12))
        hline = c.create_line(0, 0, vw, 0, fill=gold, dash=(6, 4))
        vline = c.create_line(0, 0, 0, vh, fill=gold, dash=(6, 4))
        cd_text = c.create_text(vw / 2, 108, text="", fill=self._c("GREEN"),
                                font=("Microsoft YaHei UI", 20, "bold"))

        state = {"done": False, "idle": None, "cd": None, "kb": None, "left": 0,
                 "anchor": None, "photo": None}
        self._pick_win = top
        self._pick_state = state

        # 截图像素 ↔ 画布像素（高 DPI 下不等，按 RegionPicker 同一套换算）
        if shot is not None and shot.size[0] and shot.size[1]:
            kx = vw / float(shot.size[0])
            ky = vh / float(shot.size[1])
        else:
            kx = ky = 1.0

        def draw_lens(x, y):
            """以光标为中心裁 LENS_SRC 方块，6× 最近邻放大，贴在光标右侧；贴边自动翻转。"""
            if shot is None or shot_black:
                return
            half = self.LENS_SRC // 2
            cx = min(max(x * kx, half), shot.size[0] - half)
            cy = min(max(y * ky, half), shot.size[1] - half)
            box = (int(cx - half), int(cy - half), int(cx + half), int(cy + half))
            try:
                crop = shot.crop(box).convert("RGB")
                disp_w = max(24, round(self.LENS_SRC * self.LENS_ZOOM / kx))
                disp_h = max(24, round(self.LENS_SRC * self.LENS_ZOOM / ky))
                zoomed = crop.resize((disp_w, disp_h), Image.NEAREST)
                state["photo"] = ImageTk.PhotoImage(zoomed)   # 保住引用，别被回收
            except Exception:
                return

            off = 20
            px, py = x + off, y + off
            if px + disp_w > vw - 8:
                px = x - off - disp_w
            if py + disp_h > vh - 8:
                py = y - off - disp_h

            c.delete("lens")
            c.create_image(px, py, anchor="nw", image=state["photo"], tag="lens")
            c.create_rectangle(px, py, px + disp_w, py + disp_h,
                               outline=gold, width=2, tag="lens")
            # 贴片中心即光标像素：画十字，并用红框圈出正中间那一个像素
            mx, my = px + disp_w / 2, py + disp_h / 2
            c.create_line(px, my, px + disp_w, my, fill=gold, tag="lens")
            c.create_line(mx, py, mx, py + disp_h, fill=gold, tag="lens")
            cell = max(4.0, disp_w / float(self.LENS_SRC))   # 一个物理像素放大后的边长
            c.create_rectangle(mx - cell / 2, my - cell / 2, mx + cell / 2, my + cell / 2,
                               outline=self._c("RED_HOVER"), width=1, tag="lens")
            c.create_text(px, py + disp_h + 6 if py + disp_h + 26 < vh else py - 20,
                          anchor="nw",
                          text="(%d, %d)" % (int(x + vx), int(y + vy)),
                          fill=gold, font=("Consolas", 12, "bold"), tag="lens")

        def stop_countdown(clear=True):
            for key in ("idle", "cd"):
                job = state.get(key)
                if job is not None:
                    try:
                        c.after_cancel(job)
                    except Exception:
                        pass
                    state[key] = None
            state["left"] = 0
            if clear:
                try:
                    c.itemconfigure(cd_text, text="")
                except Exception:
                    pass

        def tick():
            state["cd"] = None
            if state["done"]:
                return
            state["left"] -= 1
            if state["left"] <= 0:
                do_confirm()          # 停稳等满，自动取点
                return
            try:
                c.itemconfigure(cd_text,
                                text=self.tr("%d 秒后自动取点（按空格立即取）") % state["left"])
            except Exception:
                pass
            state["cd"] = c.after(1000, tick)

        def start_countdown():
            state["idle"] = None
            if state["done"]:
                return
            state["left"] = self.CD_SECONDS
            try:
                c.itemconfigure(cd_text, fill=self._c("GREEN"),
                                text=self.tr("%d 秒后自动取点（按空格立即取）") % state["left"])
            except Exception:
                pass
            state["cd"] = c.after(1000, tick)

        def close():
            stop_countdown(clear=False)
            job = state.get("kb")
            if job is not None:
                try:
                    c.after_cancel(job)
                except Exception:
                    pass
                state["kb"] = None
            try:
                top.grab_release()
            except Exception:
                pass
            try:
                top.destroy()
            except Exception:
                pass
            self._pick_win = None
            self._pick_state = None
            self._pick_bg = None
            self._pending_kind = None

        def draw_guides(x, y):
            c.coords(hline, 0, y, vw, y)
            c.coords(vline, x, 0, x, vh)

        def on_move(ev):
            if state["done"]:
                return
            x, y = ev.x_root - vx, ev.y_root - vy
            draw_guides(x, y)
            draw_lens(x, y)
            # 只有“真的动了”（>3px）才重置：手抖不会把倒计时打断
            ax = state["anchor"]
            if ax is None or abs(x - ax[0]) > 3 or abs(y - ax[1]) > 3:
                state["anchor"] = (x, y)
                stop_countdown()
                state["idle"] = c.after(self.IDLE_MS, start_countdown)

        def do_confirm(ev=None):
            if state["done"]:
                return
            state["done"] = True
            # 用 GetCursorPos 取物理像素，不信 Tk 的逻辑坐标
            x, y = get_cursor_pos()
            close()
            self._commit_point(kind, x, y)

        def cancel(ev=None):
            if state["done"]:
                return
            state["done"] = True
            close()
            self.set_status(self.tr("已取消"), self._c("TEXT_DIM"))

        def poll_space():
            """空格立即取点：用 GetAsyncKeyState 轮询，不走键盘钩子、不抢焦点。

            拾取层故意不 grab_set，所以空格游戏那边也会收到一次；
            PoE2 里空格若绑了动作会跟着触发一下，介意就用中键或等自动倒计时。
            """
            state["kb"] = None
            if state["done"]:
                return
            try:
                if user32 is not None and (user32.GetAsyncKeyState(0x20) & 0x8000):
                    do_confirm()
                    return
            except Exception:
                pass
            try:
                state["kb"] = c.after(30, poll_space)
            except Exception:
                state["kb"] = None

        c.bind("<Motion>", on_move)
        c.bind("<Button-1>", do_confirm)
        c.bind("<Button-2>", do_confirm)     # 中键也立即取（同样被拾取层吃掉，游戏收不到）
        c.bind("<Button-3>", cancel)
        top.bind("<Escape>", cancel)
        # 故意不 grab_set / 不 focus_force：
        # 抢焦点会把独占全屏的游戏顶成黑屏（且回来也可能不复原）。
        # 拾取层本身是覆盖全屏的最上层窗口，鼠标点击天然落在它身上，游戏收不到；
        # Esc 由本页已有的 pynput 监听（_poll_keys → _cancel_capture）兜住。
        try:
            top.lift()
        except Exception:
            pass
        # 一进来就按当前光标打一枪，别等用户先动鼠标才看见放大镜；
        # 同时把“停稳计时”也点着——光标本来就没动的话，应当照样走到自动取点。
        try:
            cx, cy = get_cursor_pos()
            state["anchor"] = (cx - vx, cy - vy)
            draw_guides(cx - vx, cy - vy)
            draw_lens(cx - vx, cy - vy)
            state["idle"] = c.after(self.IDLE_MS, start_countdown)
        except Exception:
            pass
        self.set_status(self.tr("拾取中：停 %d 秒自动取点，或按空格立即取（右键 / Esc 取消）")
                        % (self.IDLE_MS // 1000), self._c("ORANGE"))
        state["kb"] = c.after(30, poll_space)     # 空格轮询：不用点鼠标也能确认

    def _close_pick_overlay(self):
        st = getattr(self, "_pick_state", None)
        if st:
            for key in ("idle", "cd", "kb"):
                job = st.get(key)
                if job is not None:
                    try:
                        self.after_cancel(job)
                    except Exception:
                        pass
            st["done"] = True
        self._pick_state = None
        self._pick_bg = None
        w = self._pick_win
        self._pick_win = None
        if w is not None:
            try:
                w.grab_release()
            except Exception:
                pass
            try:
                w.destroy()
            except Exception:
                pass

    # ---- 写入坐标 ---------------------------------------------------
    def _commit_point(self, kind, x, y):
        if not self._alive or not kind:
            return
        if self._hwnd:
            try:
                l, t, _, _ = get_window_rect(self._hwnd)
                rx, ry = x - l, y - t
            except Exception:
                rx, ry = x, y
        else:
            rx, ry = x, y
        # 注意：属性名带下划线（_p1/_p2/_p3/_p_pause），
        # 这里必须补上前缀，否则坐标会写进没人读的 self.p1。
        setattr(self, "_" + kind, (int(rx), int(ry)))
        name = self.tr(self.POINT_NAMES.get(kind, kind))
        self.set_status(self.tr("已捕获 %s: (%d, %d)") % (name, rx, ry), self._c("GREEN"))
        self._refresh_point_labels()
        self._refresh_calc()
        self._redraw_preview()
        self._save_config()

    # ---- 窗口捕获：切到游戏，2 秒后自动绑前台窗口 --------------------
    def _begin_window_pick(self):
        self._pending_kind = "window"
        self.set_status(self.tr("请切到游戏窗口，2 秒后自动绑定（Esc 取消）"),
                        self._c("ORANGE"))

        def worker():
            for _ in range(20):
                if not self._alive or self._pending_kind != "window":
                    return
                time.sleep(0.1)
            try:
                hwnd = user32.GetForegroundWindow()
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == os.getpid():
                    self._ui(self._window_pick_failed)
                    return
            except Exception:
                self._ui(self._window_pick_failed)
                return
            self._ui(self._commit_window, hwnd)

        threading.Thread(target=worker, daemon=True).start()

    def _window_pick_failed(self):
        self._pending_kind = None
        self.set_status(self.tr("前台还是本程序，没抓到游戏窗口，请重试"),
                        self._c("ORANGE"))

    def _commit_window(self, hwnd):
        if not self._alive or self._pending_kind != "window":
            return
        self._pending_kind = None
        title = get_window_text(hwnd) or ""
        if not title:
            self._window_pick_failed()
            return
        self._hwnd = hwnd
        self._win_title = title
        self.lbl_win.configure(text=title, text_color=self._c("GREEN"))
        low = title.lower()
        if not any(k.lower() in low for k in TARGET_KEYWORDS):
            self.set_status(self.tr("已绑定，但标题不像游戏窗口: %s") % title,
                            self._c("ORANGE"))
        else:
            self.set_status(self.tr("已找到: %s") % title, self._c("GREEN"))
        self._save_config()

    def _cancel_capture(self):
        if not self._pending_kind:
            return
        self._pending_kind = None
        self._close_pick_overlay()
        self.set_status(self.tr("已取消"), self._c("TEXT_DIM"))

    def _restore_host(self):
        try:
            self.host.deiconify()
            self.host.lift()
        except Exception:
            pass
        # 跑之前开了置顶，跑完要还回去，不能默默把用户的置顶关掉
        if self._host_topmost_before is not None:
            try:
                self.host.attributes("-topmost", bool(self._host_topmost_before))
                hv = getattr(self.host, "var_top", None)
                if hv is not None:
                    hv.set(bool(self._host_topmost_before))
            except Exception:
                pass
            self._host_topmost_before = None

    # ------------------------------------------------------------ 预览/参考值
    def _refresh_calc(self):
        if not (self._p1 and self._p2 and self._p3):
            return
        try:
            sw = abs(self._p2[0] - self._p1[0])
            sh = abs(self._p2[1] - self._p1[1])
            bw = abs(self._p3[0] - self._p1[0])
            bh = abs(self._p3[1] - self._p1[1])
            if sw <= 0 or sh <= 0:
                return
            self.lbl_calc.configure(
                text=self.tr("参考: %.2f 行 × %.2f 列   单格 %d×%dpx") %
                     (bh / sh, bw / sw, sw, sh),
                text_color=self._c("GREEN"))
        except Exception:
            pass

    def _redraw_preview(self):
        c = self.canvas
        try:
            c.delete("all")
            W = int(c.winfo_reqwidth())
            W = W if W > 10 else 176
            c.create_rectangle(0, 0, W, W, outline="", fill=self._c("CANVAS_BG"))
            if not (self._p1 and self._p3):
                c.create_text(W / 2, W / 2, text=self.tr("先捕获三点坐标"),
                              fill=self._c("TEXT_DIM"), font=F_SMALL, justify="center",
                              width=W - 16)
                return
            rows = int(self.e_rows.get())
            cols = int(self.e_cols.get())
            if rows <= 0 or cols <= 0:
                raise ValueError
        except Exception:
            try:
                c.create_text(W / 2, W / 2, text=self.tr("输入有效行列"),
                              fill=self._c("TEXT_DIM"), font=F_SMALL)
            except Exception:
                pass
            return
        x1, y1 = self._p1
        x3, y3 = self._p3
        bw, bh = x3 - x1, y3 - y1
        if bw == 0 or bh == 0:
            return
        pad = 14

        def mx(x):
            return pad + (x - x1) / bw * (W - 2 * pad)

        def my(y):
            return pad + (y - y1) / bh * (W - 2 * pad)

        c.create_rectangle(mx(x1), my(y1), mx(x3), my(y3),
                           outline=self._c("GOLD"), width=2)
        cw, ch = bw / cols, bh / rows
        for i in range(1, cols):
            gx = mx(x1 + cw * i)
            c.create_line(gx, my(y1), gx, my(y3), fill=self._c("BORDER"), dash=(2, 3))
        for j in range(1, rows):
            gy = my(y1 + ch * j)
            c.create_line(mx(x1), gy, mx(x3), gy, fill=self._c("BORDER"), dash=(2, 3))
        c.create_oval(mx(x1 + cw * 0.5) - 5, my(y1 + ch * 0.5) - 5,
                      mx(x1 + cw * 0.5) + 5, my(y1 + ch * 0.5) + 5,
                      fill=self._c("RED"), outline="")
        if self._p2:
            px, py = self._p2
            if x1 <= px <= x3 and y1 <= py <= y3:
                c.create_rectangle(mx(px) - 3, my(py) - 3, mx(px) + 3, my(py) + 3,
                                   outline=self._c("GREEN"))

    # ------------------------------------------------------------ 运行
    def _parse_params(self):
        try:
            rows = int(self.e_rows.get())
            cols = int(self.e_cols.get())
            interval = int(self.e_int.get())
            cpc = int(self.e_cpc.get())
            pause_wait = int(self.e_pause.get() or 0)
            if rows <= 0 or cols <= 0 or interval < 0 or cpc <= 0 or pause_wait < 0:
                raise ValueError
            return rows, cols, interval, cpc, pause_wait
        except Exception:
            return None

    def _start(self):
        if not self._gate() or self._running:
            return
        if not (self._p1 and self._p2 and self._p3):
            self.set_status(self.tr("请先捕获三个坐标点"), self._c("RED_HOVER"))
            return
        params = self._parse_params()
        if params is None:
            self.set_status(self.tr("参数必须是正整数"), self._c("RED_HOVER"))
            return
        rows, cols, interval, cpc, pause_wait = params

        if not self._hwnd:
            self._auto_find(silent=True)
        if self._hwnd:
            try:
                l, t, _, _ = get_window_rect(self._hwnd)
                self._lock_left, self._lock_top = l, t
                set_foreground_window(self._hwnd)
                time.sleep(0.2)
            except Exception:
                self._lock_left = self._lock_top = 0
        else:
            self._lock_left = self._lock_top = 0

        self._save_config()
        self._running = True
        self._stop_flag = False
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        try:
            self.btn_test.configure(state="disabled")
        except Exception:
            pass
        self.pbar.set(0)
        self.lbl_prog.configure(text="")
        self._worker = threading.Thread(target=self._run_grid,
                                        args=(rows, cols, interval, cpc, pause_wait),
                                        daemon=True)
        self._worker.start()
        self.after(300, self._hide_host)

    def _hide_host(self):
        if not self._alive:
            return
        try:
            # 记下原置顶状态，_restore_host 里原样还原
            self._host_topmost_before = bool(self.host.attributes("-topmost"))
        except Exception:
            self._host_topmost_before = None
        try:
            self.host.attributes("-topmost", False)
            self.host.withdraw()
        except Exception:
            pass

    def _run_grid(self, rows, cols, interval_ms, cpc, pause_wait_ms):
        interval = interval_ms / 1000.0
        pause_wait = pause_wait_ms / 1000.0
        x1, y1 = self._p1
        x3, y3 = self._p3
        cw = (x3 - x1) / cols
        ch = (y3 - y1) / rows
        total = rows * cols
        mode = self.tr("窗口相对") if self._hwnd else self.tr("屏幕绝对")

        def abort():
            return self._stop_flag or not self._gate()

        if self._p_pause:
            self._ui(self.set_status, self.tr("正在点击暂缓按钮…"), self._c("ORANGE"))
            sx = self._lock_left + self._p_pause[0] if self._hwnd else self._p_pause[0]
            sy = self._lock_top + self._p_pause[1] if self._hwnd else self._p_pause[1]
            if abort():
                return self._finish()
            set_cursor_pos(sx, sy)
            time.sleep(0.05)
            mouse_left_click()
            time.sleep(pause_wait)
            if abort():
                return self._finish()

        self._ui(self.set_status,
                 self.tr("运行中: %d×%d · %dms · %s") % (rows, cols, interval_ms, mode),
                 self._c("RED_HOVER"))

        done = 0
        for r in range(rows):
            for c in range(cols):
                if abort():
                    return self._finish()
                rx = x1 + cw * (c + 0.5)
                ry = y1 + ch * (r + 0.5)
                sx = self._lock_left + int(rx) if self._hwnd else int(rx)
                sy = self._lock_top + int(ry) if self._hwnd else int(ry)
                set_cursor_pos(sx, sy)
                time.sleep(0.02)
                for _ in range(cpc):
                    if abort():
                        return self._finish()
                    mouse_left_click()
                    time.sleep(interval)
                done += 1
                self._ui(self._on_progress, done, total)
        self._ui(self.set_status, self.tr("完成"), self._c("GREEN"))
        self._finish(done=True)

    def _on_progress(self, done, total):
        try:
            self.lbl_prog.configure(text="%d/%d" % (done, total))
            self.pbar.set(done / max(1, total))
        except Exception:
            pass

    def _finish(self, done=False):
        """线程侧收尾，全部转主线程执行。"""
        self._ui(self._finish_ui, done)

    def _finish_ui(self, done=False):
        self._running = False
        try:
            self.btn_start.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            self.btn_test.configure(state="normal")
            if done:
                self.pbar.set(1.0)
                self.lbl_prog.configure(text="")
        except Exception:
            pass
        self._restore_host()

    def _test_first_cell(self):
        """原版的「测试点首格」：只点第一格中心一下，用来事先核对落点。"""
        if not self._alive or self._running:
            return
        if not (self._p1 and self._p3):
            self.set_status(self.tr("请先捕获坐标"), self._c("ORANGE"))
            return
        try:
            rows = int(self.e_rows.get())
            cols = int(self.e_cols.get())
            if rows <= 0 or cols <= 0:
                raise ValueError
        except Exception:
            self.set_status(self.tr("参数必须是正整数"), self._c("RED_HOVER"))
            return
        if not self._hwnd:
            self._auto_find(silent=True)
        if self._hwnd:
            try:
                l, t, _, _ = get_window_rect(self._hwnd)
            except Exception:
                l = t = 0
        else:
            l = t = 0
        x1, y1 = self._p1
        cw = (self._p3[0] - x1) / cols
        ch = (self._p3[1] - y1) / rows
        set_cursor_pos(l + int(x1 + cw * 0.5), t + int(y1 + ch * 0.5))
        time.sleep(0.05)
        if not self._gate():
            return
        mouse_left_click()
        self.set_status(self.tr("已测试点击第 1 格中心"), self._c("GOLD"))

    def _ui(self, fn, *args):
        """线程 → 主线程。页面已销毁就静默丢弃，绝不抛 TclError。"""
        if not self._alive:
            return
        try:
            self.after(0, lambda: fn(*args))
        except Exception:
            pass

    # ------------------------------------------------------------ 停止键
    def _pick_stop_key(self):
        """避开哨兵自己的三个热键，绝不撞车。"""
        taken = set()
        for name in ("hotkey_start", "hotkey_stop", "hotkey_show"):
            v = str(getattr(self.host, name, "") or "").lower()
            if v:
                taken.add(v)
        for k in ("f9", "f8", "f5", "f4", "f3"):
            if k not in taken:
                return k
        return ""

    def _start_listener(self):
        if _kb is None:
            self._stop_key = ""
            try:
                self.lbl_hint.configure(text=self.tr("热键不可用，请用「停止」按钮结束"))
            except Exception:
                pass
            return
        self._stop_key = self._pick_stop_key()
        self._kb_down = False
        if self._stop_key:
            try:
                self.lbl_hint.configure(
                    text=self.tr("运行时会隐藏本窗口，按 %s 停止") % self._stop_key.upper())
            except Exception:
                pass
        else:
            try:
                self.lbl_hint.configure(text=self.tr("三个热键都被占用，运行时靠「停止」按钮"))
            except Exception:
                pass

        def on_press(key):
            # 注意：本函数跑在监听线程，只能往队列里投，绝不碰 Tk
            try:
                name = key.name if hasattr(key, "name") else str(key)
            except Exception:
                name = ""
            low = str(name).lower()
            if low == "esc":
                self._key_q.put("cancel")
                return
            if self._stop_key and low == self._stop_key and not self._kb_down:
                self._kb_down = True
                self._key_q.put("stop")

        def on_release(key):
            try:
                name = key.name if hasattr(key, "name") else str(key)
            except Exception:
                name = ""
            if self._stop_key and str(name).lower() == self._stop_key:
                self._kb_down = False

        try:
            self._listener = _kb.Listener(on_press=on_press, on_release=on_release)
            self._listener.daemon = True
            self._listener.start()
        except Exception:
            self._listener = None
            self._stop_key = ""

    def _poll_keys(self):
        """主线程消费按键队列，50ms 一轮（与哨兵现有节奏一致）。"""
        if not self._alive:
            return
        try:
            while True:
                ev = self._key_q.get_nowait()
                if ev == "stop":
                    self._stop()
                elif ev == "cancel" and self._pending_kind:
                    self._cancel_capture()
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            self.after(50, self._poll_keys)
        except Exception:
            pass

    def _stop(self):
        """停止键 / 停止按钮 / 关页 都走这里。"""
        if not self._alive:
            return
        self._stop_flag = True
        self._running = False
        try:
            self.btn_start.configure(state="normal")
            self.btn_stop.configure(state="disabled")
            self.btn_test.configure(state="normal")
        except Exception:
            pass
        self.set_status(self.tr("已停止"), self._c("ORANGE"))
        self.after(120, self._restore_host)

    # ------------------------------------------------------------ 关闭
    def _on_back(self):
        if self.on_close:
            self.on_close()

    def shutdown(self):
        """离开页面时调用：先断门控，再停线程，最后撤监听。"""
        self._alive = False          # L3 门控立刻失效
        self._stop_flag = True
        self._running = False
        self._pending_kind = None
        self._close_pick_overlay()
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None
        w = self._worker
        if w is not None and w.is_alive():
            try:
                w.join(timeout=0.6)
            except Exception:
                pass
        self._worker = None