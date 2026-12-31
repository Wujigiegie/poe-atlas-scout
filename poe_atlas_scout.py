# -*- coding: utf-8 -*-
"""
舆图兵营侦察 · PoeAtlasScout
在 PoE2 舆图（窗口全屏）上自己找出所有「招募前哨」光圈，逐个悬停读 tooltip，
命中目标兵种就在**游戏画面上直接标注兵种名**；一处都没有就横幅提示「未发现」。

沿用《像素哨兵》已验证的做法：DPI 声明、串行抓屏、灰度、0.7*NCC+0.3*IoU 打分、
OCR 懒加载 + 内存流、框选带 6× 放大镜、热键/配置/日志滚动。
只做：截屏 / 图像识别 / OCR / SetCursorPos 移动光标。不点击、不按键、不注入、不读内存。
"""
import asyncio
import ctypes
import difflib
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw, ImageGrab, ImageOps, ImageTk
import tkinter as tk
import tkinter.font as tkfont

APP_NAME = "舆图兵营侦察"
APP_VER = "0.4.1"
START_TAB = "运行"        # 启动时打开哪个标签页（--tabset 可切到「更多设置」）

BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
# 打包成单文件 exe 后：资源可能压在 exe 内部（_MEIPASS）。优先用 exe 旁边的 assets（用户可替换），
# 找不到再退到打包内置的那份，保证纯 exe 单独拷走也能跑。
_ASSET_CANDIDATES = [os.path.join(BASE_DIR, "assets")]
if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
    _ASSET_CANDIDATES.append(os.path.join(sys._MEIPASS, "assets"))
ASSETS_DIR = next((_p for _p in _ASSET_CANDIDATES if os.path.isdir(_p)), _ASSET_CANDIDATES[0])
SAMPLES_DIR = os.path.join(BASE_DIR, "samples")
SHOTS_DIR = os.path.join(BASE_DIR, "shots")
ICONS_DIR = os.path.join(ASSETS_DIR, "atlas_icons")   # 光圈样本库（可多个，全屏匹配用）
ICON_TPL_SIZE = 30                                     # 样本统一缩放到这个尺寸
LOGS_DIR = os.path.join(BASE_DIR, "logs")
SAVES_DIR = os.path.join(BASE_DIR, "saves")           # 自定义文字 JSON 的导出/导入目录
LAST_FRAME_NAME = "last_scan.png"      # 每屏只留一张快照，下次按开始前删
APP_ICO = os.path.join(ASSETS_DIR, "app.ico")        # 多尺寸程序图标（256/128/64/48/32/24/16）
APP_UI_PNG = os.path.join(ASSETS_DIR, "app_ui.png")  # 界内小尺寸 logo 用
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
UNITS_PATH = os.path.join(BASE_DIR, "units.json")
SUSPECT_PATH = os.path.join(BASE_DIR, "units_suspect.json")   # OCR 读到但词库没有的名字，独立存放，不参与匹配

for _d in (ASSETS_DIR, SAMPLES_DIR, SHOTS_DIR, LOGS_DIR, SAVES_DIR):
    os.makedirs(_d, exist_ok=True)


def resource(*p):
    return os.path.join(BASE_DIR, *p)


# ---------------------------------------------------------------- 主题（对齐像素哨兵）
BG = "#141110"
CARD = "#1E1917"
CARD2 = "#2A2320"
RED = "#C0392B"
RED_HOVER = "#D0453A"
GOLD = "#D9A441"
GOLD_DIM = "#A08F63"
TEXT = "#EDE4D8"
TEXT_DIM = "#C6B9AA"
BORDER = "#4A3B34"
BORDER_HI = "#6B544A"
GREEN = "#93C08A"
ORANGE = "#E8903C"
HOVER = "#3A2E29"
BAR = "#0E0B0A"

FONT_TITLE = ("Microsoft YaHei UI", 21, "bold")
FONT_SUB = ("Microsoft YaHei UI", 12)
FONT_LABEL = ("Microsoft YaHei UI", 14)
FONT_SMALL = ("Microsoft YaHei UI", 12)
FONT_SECTION = ("Microsoft YaHei UI", 14, "bold")
FONT_MONO = ("Consolas", 14)
FONT_BTN = ("Microsoft YaHei UI", 14, "bold")

TRANS_KEY = "#010203"     # 标注层透明色，画布上不用的颜色


# ---------------------------------------------------------------- 基础
def enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def now_str(fmt="%H:%M:%S"):
    return datetime.now().strftime(fmt)


class Logger:
    """按天分文件的日志：只保留最近 keep_days 天，单日文件超 max_bytes 再滚动备份。

    另带 sink：所有写进文件的内容同时推给界面日志（界面只保留最近若干行）。
    """

    def __init__(self, path, max_bytes=512 * 1024, backups=2, keep_days=7):
        self.base = path
        self.dir = os.path.dirname(path) or "."
        stem, ext = os.path.splitext(os.path.basename(path))
        self.stem, self.ext = stem, ext or ".log"
        self.max_bytes, self.backups, self.keep_days = max_bytes, backups, keep_days
        self._lock = threading.Lock()
        self._day = ""
        self.path = path
        self.sinks = []
        self.purge()

    def _path_for(self, day):
        return os.path.join(self.dir, "%s-%s%s" % (self.stem, day, self.ext))

    def purge(self):
        """删掉超过 keep_days 天的日志文件（含老版本的无日期文件）。"""
        cutoff = time.time() - self.keep_days * 86400
        try:
            names = os.listdir(self.dir)
        except OSError:
            return
        for fn in names:
            if not fn.startswith(self.stem) or not fn.endswith(self.ext):
                continue
            fp = os.path.join(self.dir, fn)
            try:
                if os.path.getmtime(fp) < cutoff:
                    os.remove(fp)
            except OSError:
                pass

    def add_sink(self, fn):
        """界面日志钩子：fn(text)，由调用方保证线程安全（一般是往队列里塞）。"""
        self.sinks.append(fn)

    def _rotate(self):
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return
        for i in range(self.backups - 1, 0, -1):
            src, dst = "%s.%d" % (self.path, i), "%s.%d" % (self.path, i + 1)
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        try:
            os.replace(self.path, self.path + ".1")
        except OSError:
            pass

    def __call__(self, msg):
        day = now_str("%Y%m%d")
        stamp = now_str("%Y-%m-%d %H:%M:%S")
        with self._lock:
            if day != self._day:
                self._day = day
                self.path = self._path_for(day)
                self.purge()
            try:
                self._rotate()
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write("[%s] %s\n" % (stamp, msg))
            except OSError:
                pass
        for fn in list(self.sinks):
            try:
                fn("[%s] %s" % (now_str(), msg))
            except Exception:
                pass


LOG = Logger(os.path.join(LOGS_DIR, "atlas_scout.log"))


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if data is not None else default
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


DEFAULT_CONFIG = {
    "threshold": 0.80,
    "scales": [0.94, 1.0, 1.06],
    "settle_ms": 450,
    "tt_delay_ms": 150,
    "hover_try_max": 3,
    "tt_auto": False,
    "tt_dx": -341, "tt_dy": 72, "tt_w": 730, "tt_h": 262,
    "ui_left": 150, "ui_right": 3290, "ui_top": 95, "ui_bottom": 1235,
    "margin_px": 30,
    "interval_ms": 1000,
    "idle_ms": 5000,
    "sound": True,
    "keep_shots": 0,
    "marker_font": 16,
    "mark_all": True,
    "continuous": False,
    "game_title": "Path of Exile",
    "hotkeys": {"start": "<f7>", "pause": "<f8>", "stop": "<f9>",
                "show": "<f6>", "confirm": "<f10>"},
    "window": "660x730",
    "window_pos": "",
    "topmost": True,
    "overlay": True,
    "match_mode": "text",
    "adv_open": False,
    "sample_path": "",
    "debug_save_shot": False,
    "keep_last_frame": True,     # 每次扫描只留一张"本屏快照"，下次按开始前删掉
    # ---- 自动连扫：拖一屏 → 扫一屏 → 再拖，直到次数用完或拖不动
    "sweep": False,              # 连扫总开关
    "sweep_path": "line",        # line=按一个方向拖到底 / snake=蛇形来回
    "sweep_dir": "right",        # line 模式的方向：right/left/up/down
    "sweep_max": 10,             # 最多拖几次（0=不限，只靠"拖不动"停）
    "sweep_step": 2600,          # 单次拖动像素（屏宽 3440 时约 0.76 屏，留 ~24% 重叠）
    "sweep_run": 3,              # snake 模式每行拖几次再换行
    "sweep_settle_ms": 650,      # 拖完等画面稳定再截图
    "sweep_still": 1.0,          # 帧差低于这个值算"没拖动"（到底了）
    "sweep_stop_still": 2,       # 连续几次"没拖动"就停
    "sweep_return": True,        # line 模式扫完反向拖回起点
    "stop_on_hit": True,         # 连扫时某一屏命中了目标，就整轮终止（不是暂停）
    # ---- 开扫前先在舆图搜索框里打关键词（可选，只做一次）
    "search_on": False,
    "search_x": 0,               # 搜索框位置（物理坐标，用「取点」按钮点一下记录）
    "search_y": 0,
    "search_text": "",
    "search_close_x": 1720,      # 打完字点这里收起搜索框（别落到城堡节点上）
    "search_close_y": 760,
    "search_check": True,        # 打字前先 OCR 看框里有没有关键词，有就跳过（省得每次 F7 重打）
    "search_roi": [],            # 框选出来的搜索框区域 [x0,y0,x1,y1]（物理坐标，框选一次就有）
    "search_clear_x": 0,         # 框里文字右边的「×」清除按钮位置（物理坐标，取点后用）
    "search_clear_y": 0,
    "search_roi_w": 460,         # 没框选时退化成"以输入点为中心向右 460、上下各 22"
    "search_roi_h": 44,
    "search_force": False,       # 界面「重打关键词」按一下，下一轮强制重走输入流程
}

# 界面提示里显示的热键名（<f7> -> F7），随配置刷新
HK_LABEL = {"start": "F7", "pause": "F8", "stop": "F9", "show": "F6", "confirm": "F10"}


def hk_refresh(cfg):
    for _k in list(HK_LABEL):
        _v = str((cfg.get("hotkeys") or {}).get(_k) or "")
        if _v:
            HK_LABEL[_k] = _v.strip("<>").upper()


def hk_label(key):
    return HK_LABEL.get(key, "?")


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    raw = load_json(CONFIG_PATH, {})
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg:
                cfg[k] = v
    return cfg


# ---------------------------------------------------------------- 抓屏
_grab_lock = threading.Lock()
_user32 = ctypes.windll.user32
_gdi32 = ctypes.windll.gdi32


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32)]


def screen_origin():
    """虚拟桌面左上角（多屏时可能为负）。"""
    return _user32.GetSystemMetrics(76), _user32.GetSystemMetrics(77)


def grab_screen(box=None):
    """串行 BitBlt 抓屏（不带 CAPTUREBLT），这样自己画的透明标注层不会被抓进来。"""
    with _grab_lock:
        vx, vy = screen_origin()
        vw = _user32.GetSystemMetrics(78)
        vh = _user32.GetSystemMetrics(79)
        hdc = _user32.GetDC(0)
        mdc = _gdi32.CreateCompatibleDC(hdc)
        bmp = _gdi32.CreateCompatibleBitmap(hdc, vw, vh)
        old = _gdi32.SelectObject(mdc, bmp)
        SRCCOPY = 0x00CC0020
        _gdi32.BitBlt(mdc, 0, 0, vw, vh, hdc, vx, vy, SRCCOPY)

        bi = _BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bi.biWidth, bi.biHeight = vw, -vh
        bi.biPlanes, bi.biBitCount, bi.biCompression = 1, 32, 0
        buf = ctypes.create_string_buffer(vw * vh * 4)
        _gdi32.GetDIBits(mdc, bmp, 0, vh, buf, ctypes.byref(bi), 0)

        _gdi32.SelectObject(mdc, old)
        _gdi32.DeleteObject(bmp)
        _gdi32.DeleteDC(mdc)
        _user32.ReleaseDC(0, hdc)

        arr = np.frombuffer(buf.raw, dtype=np.uint8).reshape(vh, vw, 4)[:, :, 2::-1]
        img = Image.fromarray(np.ascontiguousarray(arr), "RGB")
        if box:
            x0, y0, x1, y1 = [int(v) for v in box]
            x0, x1 = max(0, x0 - vx), min(vw, x1 - vx)
            y0, y1 = max(0, y0 - vy), min(vh, y1 - vy)
            img = img.crop((x0, y0, x1, y1))
        return img


def looks_black(img, thresh=6.0):
    small = img.convert("L").resize((64, 36), Image.BILINEAR)
    return float(np.asarray(small, dtype=np.float32).mean()) < thresh


def to_gray_np(img, size=None):
    im = img.convert("L")
    if size and im.size != size:
        im = im.resize(size, Image.BILINEAR)
    return np.asarray(im, dtype=np.float32)


# ---------------------------------------------------------------- 模板匹配（纯 numpy）
def _fft_size(n):
    p = 1
    while p < n:
        p <<= 1
    return p


def _win_sum(int_img, th, tw):
    return (int_img[th:, tw:] - int_img[:-th, tw:]
            - int_img[th:, :-tw] + int_img[:-th, :-tw])


def _fft_corr(img, kern, out_shape):
    H, W = img.shape
    kh, kw = kern.shape
    fh, fw = _fft_size(H + kh - 1), _fft_size(W + kw - 1)
    full = np.fft.irfft2(np.fft.rfft2(img, s=(fh, fw)) * np.fft.rfft2(kern[::-1, ::-1], s=(fh, fw)),
                         s=(fh, fw))
    return full[kh - 1:kh - 1 + out_shape[0], kw - 1:kw - 1 + out_shape[1]]


def masked_ncc_map(gray, tpl, mask):
    """只在 mask（光圈发光区）上算归一化互相关，全图一次 FFT 出结果。

    地理背景完全不参与：窗口方差按 mask 内像素统计，模板按 mask 内去均值。
    比"整块像素相关"稳得多——同一光圈换个地形照样高分。
    """
    H, W = gray.shape
    th, tw = tpl.shape
    mk = mask.astype(np.float64)
    n = float(mk.sum())
    if n < 8:
        return ncc_map(gray, tpl)
    out_shape = (H - th + 1, W - tw + 1)
    g64 = gray.astype(np.float64)
    s1 = _fft_corr(g64, mk, out_shape)              # 窗口内 mask 区域灰度和
    s2 = _fft_corr(g64 * g64, mk, out_shape)
    varI = np.maximum(s2 - s1 * s1 / n, 0.0)
    tmean = float((tpl.astype(np.float64) * mk).sum() / n)
    tm = (tpl.astype(np.float64) - tmean) * mk
    cov = _fft_corr(g64, tm, out_shape)
    denom = np.sqrt(varI) * np.sqrt(max(float((tm * tm).sum()), 1e-12))
    out = np.divide(cov, denom, out=np.zeros(out_shape), where=denom > 1e-9)
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def icon_mask(tpl):
    """样本前景掩膜——按用户要求先关闭，沿用旧的整块像素比较。

    需要恢复时删掉下面这行 return None，下面的逻辑就会生效（只拿亮部算相关）。
    """
    return None
    if tpl is None or tpl.size == 0:
        return None
    m = tpl > 150
    frac = float(m.sum()) / float(m.size)
    # 亮部太少（没框到光圈）或太多（整块都是亮的实心徽章，掩膜没意义）→ 不用掩膜
    if frac < 0.03 or frac > 0.45:
        return None
    mm = m.copy()
    mm[1:, :] |= m[:-1, :]
    mm[:-1, :] |= m[1:, :]
    mm[:, 1:] |= m[:, :-1]
    mm[:, :-1] |= m[:, 1:]
    return mm


def _prep_gray(gray):
    """整帧的公共中间量（灰度 double / 亮度积分图 / 平方积分图）。

    多尺度扫描时这堆东西与模板无关，算一次给各尺度复用，省掉大头。
    """
    H, W = gray.shape
    g64 = gray.astype(np.float64)
    pad = np.zeros((H + 1, W + 1), np.float64)
    pad[1:, 1:] = g64
    S = pad.cumsum(0).cumsum(1)
    pad2 = np.zeros((H + 1, W + 1), np.float64)
    pad2[1:, 1:] = g64 * g64
    S2 = pad2.cumsum(0).cumsum(1)
    return (g64, S, S2)


def ncc_map(gray, tpl, mask=None, prep=None):
    """等价 cv2.TM_CCOEFF_NORMED；给了 mask 就把模板背景权重清零（近似掩膜相关）。"""
    H, W = gray.shape
    th, tw = tpl.shape
    n = float(th * tw)
    out_shape = (H - th + 1, W - tw + 1)

    if prep is not None:
        g64, S, S2 = prep
    else:
        g64, S, S2 = _prep_gray(gray)

    sumI = _win_sum(S, th, tw)
    varI = np.maximum(_win_sum(S2, th, tw) - sumI * sumI / n, 0.0)

    tplc = tpl.astype(np.float64) - float(tpl.mean())
    if mask is not None:
        tplc = tplc * mask.astype(np.float64)
    tpl_ss = float((tplc * tplc).sum())
    corr = _fft_corr(g64, tplc, out_shape)
    denom = np.sqrt(varI) * np.sqrt(max(tpl_ss, 1e-12))
    out = np.divide(corr, denom, out=np.zeros(out_shape), where=denom > 1e-9)
    return np.clip(out, -1.0, 1.0).astype(np.float32)


def _local_score(gray, tpl, y, x, mask=None):
    """哨兵口径：score = 0.7*NCC + 0.3*IoU（亮部掩膜 >150）。

    有 mask 时 NCC 只在光圈发光区上算，背景地形不参与。
    """
    th, tw = tpl.shape
    if y < 0 or x < 0 or y + th > gray.shape[0] or x + tw > gray.shape[1]:
        return -1.0, -1.0, 0.0
    a = gray[y:y + th, x:x + tw]
    if mask is not None and int(mask.sum()) >= 8:
        aa = a[mask].astype(np.float64)
        tt = tpl[mask].astype(np.float64)
    else:
        aa = a.astype(np.float64)
        tt = tpl.astype(np.float64)
    aa = aa - float(aa.mean())
    tt = tt - float(tt.mean())
    den = float(np.sqrt((aa * aa).sum()) * np.sqrt((tt * tt).sum()))
    ncc = float((aa * tt).sum() / den) if den > 1e-9 else -1.0
    m1, m2 = a > 150, tpl > 150
    union = int((m1 | m2).sum())
    iou = float((m1 & m2).sum()) / union if union else 0.0
    return 0.7 * max(ncc, 0.0) + 0.3 * iou, ncc, iou


def _resize_tpl(tpl, tw, th):
    return np.asarray(Image.fromarray(tpl.astype(np.uint8)).resize((tw, th), Image.BILINEAR),
                      dtype=np.float32)


def find_icons(gray, tpl, scales, threshold, nms_dist=45, radius=6, mask=None):
    H, W = gray.shape
    th0, tw0 = tpl.shape
    # 粗筛用标准 NCC（快、召回高）；掩膜只在最后逐点精评时用，避免窗口方差被背景拖低
    coarse_thr = max(0.40, threshold - 0.14)
    prep = _prep_gray(gray)          # 整帧公共量算一次，各尺度复用
    cands, tpl_by_scale = [], {}
    for s in scales:
        th, tw = max(6, int(round(th0 * s))), max(6, int(round(tw0 * s)))
        if th >= H or tw >= W:
            continue
        t = tpl if (th, tw) == (th0, tw0) else _resize_tpl(tpl, tw, th)
        msk = mask if t is tpl else (
            _resize_tpl(mask.astype(np.float32) * 255.0, tw, th) > 100 if mask is not None else None)
        tpl_by_scale[s] = (t, msk)
        m = (masked_ncc_map(gray, t, msk) if msk is not None
             else ncc_map(gray, t, None, prep=prep))
        ys, xs = np.where(m >= coarse_thr)
        if len(ys) == 0:
            continue
        vals = m[ys, xs]
        for k in np.argsort(-vals)[:150]:
            cands.append((float(vals[k]), int(xs[k]), int(ys[k]), s, tw, th))
    if not cands:
        return []
    cands.sort(key=lambda t: -t[0])

    kept, tried = [], []
    # 主扫的档位是离散的（0.88/0.94/1.00），真实图标尺度常落在两档之间，
    # 分数就会被拖到 0.75 上下的尴尬区。所以候选定位后，在附近再细扫一遍尺度，
    # 把"尺度没踩准"这一项误差消掉，分数才反映"是不是真的是光圈"。
    fine_cache = {}

    def _tpl_at(fs):
        key = round(fs, 3)
        got = fine_cache.get(key)
        if got is not None:
            return got
        fth, ftw = max(6, int(round(th0 * fs))), max(6, int(round(tw0 * fs)))
        if (fth, ftw) == (th0, tw0):
            got = (tpl, mask)
        else:
            got = (_resize_tpl(tpl, ftw, fth),
                   (_resize_tpl(mask.astype(np.float32) * 255.0, ftw, fth) > 100
                    if mask is not None else None))
        fine_cache[key] = got
        return got

    for _, x, y, s, tw, th in cands:
        t, msk = tpl_by_scale[s]
        cx, cy = x + tw // 2, y + th // 2
        if any((cx - tx) ** 2 + (cy - ty) ** 2 <= (nms_dist // 2) ** 2 for tx, ty in tried):
            continue
        tried.append((cx, cy))
        best = (-1.0, -1.0, 0.0, cx, cy, s)
        for fs in (s - 0.04, s - 0.02, s, s + 0.02, s + 0.04):
            if fs < 0.66 or fs > 1.12:
                continue
            ft, fmsk = _tpl_at(fs)
            fth, ftw = ft.shape
            for dy in range(-radius, radius + 1, 3):
                for dx in range(-radius, radius + 1, 3):
                    px, py = cx + dx - ftw // 2, cy + dy - fth // 2
                    sc, ncc, iou = _local_score(gray, ft, py, px, fmsk)
                    if sc > best[0]:
                        best = (sc, ncc, iou, px + ftw // 2, py + fth // 2, fs)
        if best[0] >= threshold:
            if all((best[3] - k["x"]) ** 2 + (best[4] - k["y"]) ** 2 > nms_dist ** 2 for k in kept):
                kept.append({"x": best[3], "y": best[4], "score": best[0],
                             "ncc": best[1], "iou": best[2], "scale": best[5]})
    kept.sort(key=lambda d: -d["score"])
    return kept


def find_icons_multi(gray, templates, scales, threshold, nms_dist=45, radius=6):
    """多模板全屏匹配：每个样本各自扫一遍，再按分数合并去重。

    templates: [(name, arr)] 或 [(name, arr, mask), ...]；
    只要画面里有像任意一个样本的位置就算一个光圈。
    """
    pool = []
    for item in templates:
        if len(item) >= 3:
            name, tpl, msk = item[0], item[1], item[2]
        else:
            name, tpl, msk = item[0], item[1], None
        if tpl is None or tpl.size == 0:
            continue
        try:
            ks = find_icons(gray, tpl, scales, threshold, nms_dist=nms_dist,
                            radius=radius, mask=msk)
        except Exception:
            continue
        for k in ks:
            k["tmpl"] = name
        pool.extend(ks)
    if not pool:
        return []
    pool.sort(key=lambda d: -d["score"])
    kept = []
    for k in pool:
        if all((k["x"] - o["x"]) ** 2 + (k["y"] - o["y"]) ** 2 > nms_dist ** 2 for o in kept):
            kept.append(k)
    return kept


def filter_inner(points, cfg, half_w=25, half_h=25):
    """只按「图标中心点」判是否落在可玩区域内。

    以前要求整块 130×120 都在区域内，屏幕最右/最下那种光圈会被整块判出去
    （用户就碰到“最右边那个圈认不出来”）。圆圈被裁一半也不该核，但中心在区内
    就说明它是个能悬停到的完整光圈，所以这里只判中心。
    """
    left = cfg["ui_left"] + cfg["margin_px"]
    right = cfg["ui_right"] - cfg["margin_px"]
    top = cfg["ui_top"] + cfg["margin_px"]
    bottom = cfg["ui_bottom"] - cfg["margin_px"]
    out = []
    for p in points:
        if not (left <= p["x"] <= right):
            continue
        if not (top <= p["y"] <= bottom):
            continue
        out.append(p)
    return out


# ---------------------------------------------------------------- 样本比对（哨兵同款口径）
def compare_arrays(ref, cur, max_shift=2):
    """ref/cur 为同形状灰度 float 数组；返回 0~1 分。"""
    if ref.shape != cur.shape or ref.size == 0:
        return 0.0
    mr = ref > 150
    best = 0.0
    for dy in range(-max_shift, max_shift + 1):
        for dx in range(-max_shift, max_shift + 1):
            c = np.roll(np.roll(cur, dy, axis=0), dx, axis=1)
            a = ref - ref.mean()
            b = c - c.mean()
            den = float(np.sqrt((a * a).sum()) * np.sqrt((b * b).sum()))
            ncc = float((a * b).sum() / den) if den > 1e-9 else 0.0
            mc = c > 150
            union = int((mr | mc).sum())
            iou = float((mr & mc).sum()) / union if union else 0.0
            best = max(best, 0.7 * max(ncc, 0.0) + 0.3 * iou)
    return best


# ---------------------------------------------------------------- 位移估计
def estimate_shift(prev_gray, cur_gray):
    a = prev_gray - prev_gray.mean()
    b = cur_gray - cur_gray.mean()
    if a.std() < 1e-6 or b.std() < 1e-6:
        return 0, 0, 0.0
    R = np.fft.fft2(a) * np.conj(np.fft.fft2(b))
    R /= np.abs(R) + 1e-9
    r = np.fft.ifft2(R).real
    h, w = r.shape
    iy, ix = np.unravel_index(np.argmax(r), r.shape)
    dy = iy - h if iy > h // 2 else iy
    dx = ix - w if ix > w // 2 else ix
    return int(dx), int(dy), float(r.max())


def _shift_ref(gray):
    return gray[::4, ::4].copy()


# ---------------------------------------------------------------- tooltip
def _longest_run(flags, min_len=8):
    best, start = (0, 0), None
    for i, v in enumerate(flags):
        if v and start is None:
            start = i
        elif not v and start is not None:
            if i - start > best[1] - best[0]:
                best = (start, i)
            start = None
    if start is not None and len(flags) - start > best[1] - best[0]:
        best = (start, len(flags))
    return best if best[1] - best[0] >= min_len else None


def locate_tooltip(gray, cx, cy, cfg):
    H, W = gray.shape
    if cfg.get("tt_auto"):
        y0, y1 = max(0, cy + 30), min(H, cy + 460)
        x0, x1 = max(0, cx - 470), min(W, cx + 470)
        if y1 - y0 > 60 and x1 - x0 > 120:
            sub = gray[y0:y1, x0:x1]
            dark = sub < 72
            rrun = _longest_run(dark.mean(axis=1) > 0.45, min_len=40)
            if rrun:
                ry0, ry1 = rrun
                crun = _longest_run(dark[ry0:ry1].mean(axis=0) > 0.75, min_len=120)
                if crun:
                    rx0, rx1 = crun
                    box = (x0 + rx0, max(cy + 36, y0 + ry0 - 58), x0 + rx1, y0 + ry1)
                    if box[2] - box[0] >= 240 and box[3] - box[1] >= 90:
                        return box, "auto"
    dx, dy = cfg["tt_dx"], cfg["tt_dy"]
    box = (cx + dx, cy + dy, cx + dx + cfg["tt_w"], cy + dy + cfg["tt_h"])
    return (max(0, box[0]), max(0, box[1]), min(W, box[2]), min(H, box[3])), "offset"


def tooltip_score(gray_crop):
    if gray_crop.size == 0:
        return 0.0
    return float((gray_crop < 78).mean()) * 0.8 + min(float((gray_crop > 120).mean()) * 2.0, 0.2)


# ---------------------------------------------------------------- OCR
class Ocr:
    def __init__(self, log=LOG):
        self._engine = None
        self._loop = None
        self._mod = {}
        self.err = ""
        self.log = log
        self._lock = threading.Lock()

    def ensure(self):
        if self._engine is not None:
            return True
        with self._lock:
            if self._engine is not None:
                return True
            try:
                from winrt.windows.media.ocr import OcrEngine
                from winrt.windows.graphics.imaging import BitmapDecoder
                from winrt.windows.storage.streams import InMemoryRandomAccessStream, DataWriter

                self._loop = asyncio.new_event_loop()
                eng = OcrEngine.try_create_from_user_profile_languages()
                if eng is None:
                    self.err = "系统没有可用的 OCR 语言包"
                    self.log("OCR 引擎不可用：" + self.err)
                    return False
                self._mod = {"D": BitmapDecoder, "S": InMemoryRandomAccessStream, "W": DataWriter}
                self._engine = eng
                self.log("OCR 就绪：%s" % eng.recognizer_language.language_tag)
                return True
            except Exception as e:
                self.err = "%s: %s" % (type(e).__name__, e)
                self.log("OCR 初始化异常：" + self.err)
                return False

    async def _async(self, png, with_boxes=False):
        stream = self._mod["S"]()
        w = self._mod["W"](stream.get_output_stream_at(0))
        w.write_bytes(png)
        await w.store_async()
        await w.flush_async()
        dec = await self._mod["D"].create_async(stream)
        bmp = await dec.get_software_bitmap_async()
        res = await self._engine.recognize_async(bmp)
        words = []
        if with_boxes:
            try:
                for line in res.lines:
                    for wd in line.words:
                        r = wd.bounding_rect
                        words.append((wd.text or "", float(r.x), float(r.y),
                                      float(r.width), float(r.height)))
            except Exception:
                words = []
        try:
            stream.close()
        except Exception:
            pass
        return (res.text or "", words)

    def recognize(self, img):
        if not self.ensure():
            return ""
        import io
        buf = io.BytesIO()
        ocr_preprocess(img).save(buf, format="PNG")
        try:
            return self._loop.run_until_complete(self._async(buf.getvalue()))[0]
        except Exception as e:
            self.log("OCR 异常：%s: %s" % (type(e).__name__, e))
            return ""

    def recognize_ex(self, img):
        """返回 (文本, [(词, x, y, w, h)])；坐标已换算回原图（去掉放大倍数）。"""
        if not self.ensure():
            return "", []
        import io
        scale = 3 if img.width < 300 else 2
        buf = io.BytesIO()
        ocr_preprocess(img).save(buf, format="PNG")
        try:
            text, words = self._loop.run_until_complete(self._async(buf.getvalue(), True))
        except Exception as e:
            self.log("OCR 异常：%s: %s" % (type(e).__name__, e))
            return "", []
        words = [(t, x / scale, y / scale, w / scale, h / scale) for (t, x, y, w, h) in words]
        return text, words


def ocr_preprocess(img):
    im = img.convert("RGB")
    scale = 3 if im.width < 300 else 2
    im = im.resize((im.width * scale, im.height * scale), Image.LANCZOS)
    return ImageOps.autocontrast(ImageOps.grayscale(im), cutoff=1.0)


CJK = r"\u4e00-\u9fff"


def normalize_text(text):
    if not text:
        return ""
    s = text.replace("：", ":").replace("，", ",").replace("．", ".").replace("\n", " ")
    s = re.sub(r"(?<=[%s])\s+(?=[%s])" % (CJK, CJK), "", s)
    s = re.sub(r"(?<=[%s])\s+" % CJK, "", s)
    s = re.sub(r"\s+(?=[%s])" % CJK, "", s)
    s = re.sub(r"\s+([:,;.!])", r"\1", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def extract_units_text(text):
    s = normalize_text(text)
    m = re.search(r"Recruit[s]?\s*:\s*(.+)", s, re.I)
    if m:
        return m.group(1).strip()
    m = re.search(r"招募\s*:\s*(.+)", s)
    if m:
        return m.group(1).strip()
    return s


# 繁→简 归一字表：兵种名里常见的繁体字，让一份词条同时吃简中/繁中 tooltip
_PAIRS = (
    "長长 劍剑 標标 槍枪 鬥斗 蠻蛮 靈灵 獸兽 衛卫 騎骑 鎧铠 樹树 術术 師师 獄狱 鐵铁 鋼钢 龍龙 鷹鹰 獵猎 戰战 擊击 殺杀 屍尸 遺遗 眾众 傑杰 傷伤 優优 兒儿 內内 兩两 劇剧 動动 務务 勝胜 勞劳 勢势 區区 華华 協协 單单 嚴严 團团 圍围 園园 圓圆 圖图 聖圣 場场 壞坏 壯壮 聲声 殼壳 處处 備备 復复 應应 戲戏 戶户 執执 掃扫 採采 換换 損损 搖摇 撐撑 敵敌 數数 斷断 時时 曉晓 會会 東东 極极 構构 樣样 樓楼 歐欧 殘残 毀毁 氣气 決决 沒没 淨净 準准 滅灭 溫温 灣湾 無无 營营 爾尔 牆墙 獎奖 獨独 現现 環环 產产 畫画 異异 當当 療疗 發发 盜盗 監监 盤盘 砲炮 禦御 種种 積积 穩稳 競竞 筆笔 節节 築筑 簡简 類类 紀纪 紅红 級级 純纯 細细 終终 組组 結结 絕绝 統统 絲丝 綠绿 網网 緊紧 線线 練练 總总 織织 繼继 續续 罰罚 職职 聯联 聽听 脅胁 腦脑 腳脚 臉脸 艦舰 藝艺 藥药 蘇苏 號号 蟲虫 衝冲 補补 裝装 裡里 複复 見见 覽览 親亲 覺觉 觀观 計计 訂订 記记 許许 設设 評评 詞词 試试 話话 詳详 認认 語语 說说 課课 調调 談谈 請请 論论 謀谋 護护 讀读 變变 讓让 讚赞 負负 財财 責责 敗败 貨货 購购 賽赛 贏赢 躍跃 車车 軍军 軟软 較较 載载 輔辅 輕轻 輛辆 輪轮 輸输 轉转 轟轰 農农 邊边 遷迁 選选 還还 這这 連连 進进 遊游 運运 過过 達达 遠远 適适 遲迟 鄉乡 鄰邻 釋释 針针 釘钉 鈴铃 銀银 銅铜 銷销 鋒锋 錦锦 錢钱 鍋锅 鎖锁 鏈链 鏡镜 鐘钟 鑄铸 鑑鉴 門门 閉闭 開开 間间 閱阅 陽阳 陰阴 陣阵 陸陆 險险 隱隐 隻只 雖虽 電电 靜静 頂顶 項项 順顺 須须 頭头 頻频 顆颗 題题 額额 顏颜 願愿 風风 飛飞 餘余 館馆 馬马 驅驱 驗验 體体 髮发 鮮鲜 雞鸡 離离 難难 雲云 響响 頁页 齊齐 齒齿 龜龟 麼么 寶宝 寫写 專专 導导 歲岁 歷历 災灾 烏乌 煙烟 爐炉 狀状 盡尽 幾几 廢废 廟庙 蠱蛊 觸触 謎谜 貓猫 賊贼 贈赠 趨趋 軀躯 軌轨 轄辖 辯辩 迴回 醜丑 錯错 錘锤 鍵键 閃闪 閣阁 闆板 雜杂 韌韧 頸颈 駐驻 騰腾 驕骄 奧奥 峽峡 嶺岭 巖岩 佈布 併并 來来 倉仓 側侧 傭佣 儘尽 兇凶 冊册 刪删 卻却 厲厉 參参 叢丛 吳吴 呂吕 喚唤 喪丧 壇坛 壓压 壘垒 實实 寬宽 對对 尋寻 屆届 層层 幣币 幫帮 幹干 廣广 廠厂 廳厅 彈弹 彌弥 彎弯 徑径 從从 懸悬 懷怀 懶懒 搶抢 擾扰 攝摄 斃毙 晉晋 晝昼 暢畅 暫暂 曆历 條条 楊杨 楓枫 榮荣 橋桥 機机 橫横 檢检 櫃柜 欄栏 權权 歡欢 滿满 潤润 濕湿 濟济 瀾澜 灑洒 燈灯 燭烛 燦灿 爭争 爺爷 獲获 獻献 璽玺 甕瓮 畢毕 瘋疯 癢痒 盞盏 盧卢 碼码 磚砖 礙碍 禮礼 禍祸 禱祷 稱称 穀谷 窮穷 竊窃 篤笃 籃篮 籌筹 籤签 糧粮 紋纹 納纳 綁绑 經经 綿绵 緒绪 縛缚 縫缝 縮缩 縱纵 繞绕 繡绣 繩绳 繪绘 纏缠 纖纤 羅罗 義义 聞闻 肅肃 腸肠 膚肤 腫肿 膩腻 臨临 艙舱 荊荆 莊庄 萬万 葦苇 葉叶 蓋盖 蓮莲 蔣蒋 蔥葱 蕭萧 薑姜 薩萨 藍蓝 蘆芦 蘋苹 蘭兰 虛虚 蠶蚕 製制 褲裤 襯衬 襲袭 規规 視视 討讨 訓训 訪访 訴诉 診诊 註注 証证 詩诗 該该 誇夸 誠诚 誰谁 誼谊 諮咨 謂谓 講讲 謝谢 謙谦 謹谨 證证 識识 譜谱 議议 譽誉 豐丰 豬猪 貢贡 貧贫 貪贪 貴贵 買买 貸贷 費费 貼贴 貿贸 賀贺 資资 賈贾 賓宾 賜赐 賞赏 賠赔 賢贤 賣卖 賤贱 賦赋 質质 賬账 賭赌 賴赖 賺赚 趙赵 趕赶 跡迹 踐践 輝辉 輯辑 轎轿 辦办 辭辞 遙遥 遼辽 邁迈 郵邮 醫医 鉤钩 銘铭 鋪铺 錄录 錫锡 鍛锻 鎮镇 鑰钥 鑲镶 閏闰 閑闲 閘闸 閥阀 闊阔 闡阐 陳陈 隊队 階阶 隕陨 際际 隨随 隴陇 雙双 霧雾 預预 頑顽 頒颁 頓顿 頗颇 領领 顧顾 顫颤 顯显 飯饭 飲饮 飾饰 飽饱 飼饲 餅饼 養养 駕驾 駛驶 騷骚 驚惊 驟骤 髒脏 鬆松 鬧闹 鬱郁 魚鱼 鯊鲨 鯨鲸 鳥鸟 鳴鸣 鴉鸦 鴻鸿 鹽盐 麗丽 麥麦 黃黄 點点 黨党 熾炽 茲兹 鍊链 問问 們们 個个 來来 後后 從从 傲傲 談谈 姬姬 她們 牠它 貞贞 徵征 礎础 荒荒 縫缝 術术 獵猎 鬥斗 鬥斗 屍尸 訝讶 劇剧 嚇吓 擺摆 撲扑 擁拥 擔担 據据 擠挤 擴扩 攔拦 斂敛 暫暂 暈晕 曠旷 樞枢 樁桩 櫥橱 櫻樱 殲歼 氈毡 濁浊 濃浓 瀉泻 灘滩 燙烫 爍烁 犢犊 瓊琼 疇畴 皚皑 睏困 矚瞩 硯砚 竄窜 箏筝 粵粤 糰团 綴缀 緝缉 緞缎 繃绷 罈坛 耬耧 聳耸 臍脐 芻刍 萊莱 蠟蜡 襖袄 覓觅 譚谭 讒谗 貯贮 賄贿 賂赂 賒赊 贅赘 贓赃 贖赎 躊踌 躋跻 躡蹑 軋轧 軛轭 軸轴 軼轶 軾轼 輒辄 輓挽 輟辍 輦辇 轅辕 轆辘 轍辙 辮辫 逕迳 鄒邹 鄔邬 鄖郧 鄲郸 鄴邺 鄺邝 醞酝 釁衅 釵钗 鈍钝 鈔钞 鈕钮 鈞钧 鈣钙 鈦钛 鈷钴 鉀钾 鉑铂 鉗钳 鉚铆 鉛铅 鉞钺 鉸铰 銑铣 銖铢 銓铨 銬铐 銳锐 銻锑 銼锉 鋁铝 鋤锄 鋸锯 錐锥 錒锕 錕锟 錠锭 錨锚 錳锰 錶表 鍍镀 鍔锷 鍘铡 鍬锹 鍰锾 鎂镁 鎊镑 鎔镕 鎘镉 鎢钨 鎦镏 鎩铩 鎬镐 鎰镒 鎳镍 鎵镓 鏃镞 鏌镆 鏗铿 鏘锵 鏜镗 鏞镛 鏟铲 鏢镖 鏤镂 鏨錾 鏵铧 鏽锈 鐐镣 鐓镦 鐙镫 鐫镌 鐮镰 鐲镯 鐳镭 鐸铎 鐺铛 鑊镬 鑣镳 鑪炉 鑷镊 鑼锣 鑽钻 鑾銮 閂闩 閆闫 閔闵 闈闱 闐阗 闞阚 陘陉 陝陕 陞升 隉陧 靄霭 靚靓 鞏巩 韁缰 韃鞑 韋韦 韙韪 韜韬 韞韫 頊顼 頌颂 頎颀 頒颁 頜颌 頡颉 頤颐 頷颔 頹颓 顎颚 顓颛 顛颠 顢颟 顥颢 顱颅 颯飒 颱台 颳刮 颶飓 颼飕 飆飙 飢饥 飩饨 飪饪 飭饬 飴饴 餃饺 餉饷 餌饵 餑饽 餒馁 餓饿 餚肴 餛馄 餞饯 餡馅 餬糊 餵喂 餾馏 餿馊 饃馍 饅馒 饈馐 饋馈 饌馔 饑饥 饒饶 饗飨 饜餍 饞馋 饢馕 馮冯 馱驮 馳驰 馴驯 駁驳 駒驹 駕驾 駙驸 駛驶 駝驼 駟驷 駭骇 駱骆 駿骏 騁骋 騅骓 騎骑 騏骐 騙骗 騫骞 騮骝 騰腾 騷骚 騾骡 驁骜 驂骖 驃骠 驅驱 驊骅 驍骁 驕骄 驗验 驚惊 驛驿 驟骤 驢驴 驥骥 驪骊 骯肮 髏髅 髖髋 鬍胡 鬚须 鬢鬓 鬮阄 魘魇 魎魉 魯鲁 魷鱿 鮑鲍 鮫鲛 鮭鲑 鮮鲜 鯉鲤 鯊鲨 鯉鲤 鯽鲫 鰓鳃 鰥鳏 鰭鳍 鰱鲢 鰲鳌 鰻鳗 鱔鳝 鱗鳞 鱘鲟 鱷鳄 鱸鲈 鳥鸟 鳩鸠 鳳凤 鳴鸣 鳶鸢 鴆鸩 鴉鸦 鴕鸵 鴛鸳 鴣鸪 鴦鸯 鴨鸭 鴻鸿 鴿鸽 鵑鹃 鵝鹅 鵬鹏 鵰雕 鵲鹊 鶉鹑 鶯莺 鶴鹤 鷗鸥 鷲鹫 鷹鹰 鷺鹭 鸚鹦 鸛鹳 鸞鸾 鹹咸 鹼碱 鹽盐 麗丽 麥麦 麵面 黃黄 點点 黨党 黴霉 黷黩 黽黾 鼇鳌 鼴鼹 齊齐 齋斋 齏齑 齒齿 齡龄 齣出 齦龈 齪龊 齬龉 齲龋 齷龌 龍龙 龔龚 龕龛 龜龟"
)
_FAN2JIAN = {}
for _kv in _PAIRS.split():
    if len(_kv) == 2:
        _FAN2JIAN[ord(_kv[0])] = _kv[1]
del _kv

# 补表：上面那张大字表漏掉的高频字（惡、亞 之类），2026-12-28 用「石像惡魔」搜不到暴露出来。
# 只补充缺的，已有的不覆盖。
_PAIRS2 = (
    "惡恶 亞亚 與与 於于 為为 亂乱 創创 儀仪 億亿 凍冻 凱凯 別别 剛刚 劃划 勁劲 匯汇 "
    "員员 啟启 喬乔 嗎吗 嘗尝 噴喷 囑嘱 堅坚 墳坟 墮堕 墻墙 嬰婴 孫孙 寧宁 寢寝 "
    "岡冈 島岛 嶼屿 巒峦 帥帅 帶带 庫库 廬庐 憶忆 戀恋 掛挂 揚扬 撥拨 擇择 擋挡 攜携 "
    "樂乐 燒烧 糾纠 維维 範范 簽签 蹤踪 屆届 層层 歸归 淺浅 湯汤 溝沟 漁渔 漢汉 澤泽 "
    "濱滨 濤涛 瀟潇 熒荧 燙烫 燼烬 犧牺 猻狲 獸兽 瑪玛 瑤瑶 璣玑 甦苏 疊叠 痙痉 "
    "癘疠 癱瘫 盃杯 蓋盖 皺皱 皺皱 盪荡 硯砚 碩硕 磚砖 禰祢 穀谷 窯窑 竪竖 筍笋 "
    "箋笺 箔箔 簾帘 籐藤 紳绅 絨绒 綢绸 緋绯 緬缅 縈萦 縴纤 繭茧 繳缴 罌罂 羥羟 "
    "翹翘 耮耢 聶聂 脅胁 脈脉 脛胫 腎肾 腫肿 膠胶 膽胆 臘腊 艤舣 莢荚 萬万 葷荤 "
    "蔭荫 蕁荨 蕒荬 薈荟 薔蔷 藎荩 藪薮 蘚藓 虛虚 虜虏 蛺蛱 蝟猬 螄蛳 蟄蛰 蟬蝉 "
    "蠍蝎 蠔蚝 蠻蛮 衊蔑 襪袜 襯衬 覈核 覦觎 覬觊 覲觐 觴觞 訃讣 訕讪 訖讫 詎讵 "
    "詛诅 詫诧 詼诙 誅诛 誆诓 誌志 誣诬 誦诵 誨诲 說说 諸诸 諾诺 謀谋 諄谆 諒谅 "
    "諛谀 諜谍 諦谛 諫谏 諭谕 諮咨 諱讳 諳谙 諺谚 諼谖 諷讽 謄誊 謅诌 謊谎 謎谜 "
    "謠谣 謨谟 謫谪 謬谬 謳讴 謹谨 譏讥 譖谮 譙谯 譫谵 譭毁 譯译 議议 譴谴 護护 "
    "譿谉 讅审 讎雠 讒谗 讖谶 讜谠 豈岂 豎竖 豬猪 貓猫 貳贰 賁贲 貰贳 費费 賃赁 "
    "賅赅 賈贾 賑赈 賚赉 賡赓 賤贱 賧赕 賫赍 賮赆 賰赇 賳则 貲赀 貶贬 貽贻 賓宾 "
    "賻赙 贄贽 贅赘 贇赟 齎赍 贐赆 贓赃 贔赑 贗赝 贊赞 贛赣 贜赃 赬赪 趲趱 踐践 "
    "躂跶 躉趸 躑踯 躚跹 躪躏 軀躯 車车 軋轧 軌轨 軍军 軒轩 軔轫 軟软 軛轭 軫轸 "
    "軲轱 軸轴 軻轲 軼轶 軾轼 較较 輅辂 載载 輊轾 輒辄 輓挽 輔辅 輕轻 輜辎 輝辉 "
    "輛辆 輟辍 輦辇 輩辈 輪轮 輬辌 輯辑 輸输 輻辐 輾辗 輿舆 轀辒 轂毂 轄辖 轅辕 "
    "轆辘 轉转 轍辙 轎轿 轔辚 轟轰 轡辔 轢轹 轤轳"
)
for _kv in _PAIRS2.split():
    if len(_kv) == 2 and ord(_kv[0]) not in _FAN2JIAN:
        _FAN2JIAN[ord(_kv[0])] = _kv[1]
del _kv


# OCR 拆字修复：小字号下，一个左右结构的字常被认成「偏旁 + 右半边」两个字。
# 依据 2026-12-28 日志：扫到「蝮蛇部落」时 OCR 读出「蝮虫它部落」（蛇 → 虫 它），
# 与词库名相似度只有 0.667 过不了模糊兜底，于是被判未命中。这里先把拆开的字合回来。
_OCR_MERGE = (
    ("虫它", "蛇"),
    ("虫圭", "蛙"),
    ("虫帛", "蝠"),
    ("虫矦", "猴"),
)


def ocr_merge(s):
    s = s or ""
    for a, b in _OCR_MERGE:
        s = s.replace(a, b)
    return s


def squash(s):
    s = re.sub(r"\s+", "", ocr_merge(s or "")).casefold()
    return s.translate(_FAN2JIAN)



def match_units(unit_text, units):
    if not unit_text:
        return None, ""
    flat = squash(unit_text)
    for u in units:
        if not u.get("on", True):
            continue
        custom = (u.get("src") == "custom")
        # 同一条词可以挂多个写法：poe2db 的繁中名和游戏里显示的名字常不一样
        # （例：poe2db「盲信熾天使」 vs 游戏「盲信六翼天使」），别名放 alias 字段，逗号或斜杠分隔。
        _al = (u.get("alias") or "").replace("，", ",").replace("／", ",").replace("/", ",")
        names = [(u.get("zh") or "").strip(), (u.get("en") or "").strip()]
        names += [p.strip() for p in _al.split(",") if p.strip()]
        for alias in names:
            a = squash(alias)
            if not a:
                continue
            if custom or len(a) > 2:
                # 自定义库是「你自己的文字」，短到两个字也按包含匹配（官方库的 2 字词仍要求整段相等）
                if a in flat:
                    return u, alias
            elif flat == a:
                return u, alias
    # OCR 偶尔把一两个字认错（四→匹、巨→臣、士→土），做一次近似匹配兜底。
    # 阈值按名字长度微调：长名字被认错一两个字的相对损失更小，短名字要求更严。
    best, best_r, best_name = None, 0.0, ""
    for u in units:
        if not u.get("on", True):
            continue
        _al = (u.get("alias") or "").replace("，", ",").replace("／", ",").replace("/", ",")
        cand = [(u.get("zh") or ""), (u.get("en") or "")]
        cand += [p.strip() for p in _al.split(",") if p.strip()]
        for name in cand:
            a = squash(name)
            if len(a) < 3:
                continue
            r = difflib.SequenceMatcher(None, a, flat).ratio()
            # 名字越长，容忍度略高（8 字以上允许 0.68，4~7 字要求 0.75）
            need = 0.68 if len(a) >= 8 else (0.72 if len(a) >= 5 else 0.78)
            if r >= need and r > best_r:
                best, best_r, best_name = u, r, a
    if best is not None:
        return best, best.get("zh") or ""
    return None, ""


# ---------------------------------------------------------------- 鼠标
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_cursor_pos():
    p = _POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return int(p.x), int(p.y)


def set_cursor_pos(x, y):
    ctypes.windll.user32.SetCursorPos(int(x), int(y))


def park_cursor_center():
    """收尾把光标停到画面中央：停在屏幕边缘会把舆图拖着走、画面错位。"""
    u = ctypes.windll.user32
    sw = u.GetSystemMetrics(0) or 1920
    sh = u.GetSystemMetrics(1) or 1080
    set_cursor_pos(sw // 2, sh // 2)
    return sw // 2, sh // 2


# ---- 真·鼠标输入（SendInput）：比 SetCursorPos 靠谱，游戏认这种位移
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUT_UNION)]


def _send_move_abs(x, y):
    """发一条绝对坐标的鼠标移动输入（只移动，不点击）。"""
    u = ctypes.windll.user32
    sw = u.GetSystemMetrics(78) or u.GetSystemMetrics(0)   # SM_CXVIRTUALSCREEN
    sh = u.GetSystemMetrics(79) or u.GetSystemMetrics(1)
    ox = u.GetSystemMetrics(76)
    oy = u.GetSystemMetrics(77)
    nx = int(round((x - ox) * 65535.0 / max(1, sw - 1)))
    ny = int(round((y - oy) * 65535.0 / max(1, sh - 1)))
    flags = 0x0001 | 0x8000 | 0x4000                      # MOVE | ABSOLUTE | VIRTUALDESK
    inp = _INPUT(type=0, u=_INPUT_UNION(mi=_MOUSEINPUT(nx, ny, 0, flags, 0, None)))
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_left_button(down=True):
    """发一条左键按下/抬起输入（只按不移动，配合 _send_move_abs 拼拖动）。"""
    u = ctypes.windll.user32
    flags = 0x0002 if down else 0x0004        # MOUSEEVENTF_LEFTDOWN / LEFTUP
    inp = _INPUT(type=0, u=_INPUT_UNION(mi=_MOUSEINPUT(0, 0, 0, flags, 0, None)))
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


_PHYS_SIZE = {"w": 0, "h": 0}


def phys_size():
    """物理分辨率（截图、识别、用户取点都用这一套坐标）。每次都实测，别缓存 ——
    进程 DPI 感知设置前后 GetSystemMetrics 会给不同答案，缓存住会拿到虚拟尺寸。"""
    try:
        w, h = grab_screen().size
        return int(w), int(h)
    except Exception:
        return (_user32.GetSystemMetrics(0) or 1920, _user32.GetSystemMetrics(1) or 1080)


def find_search_box(shot, near=None):
    """在一张截图里自动找出舆图搜索框（那圈金色描边矩形）。

    做法：只留"金色"像素（R 高、G 中、B 低、R>G>B），再对这块掩膜做行/列投影 ——
    框子的两条竖边和两条横边是整条连贯的，投影峰值远高于文字、放大镜、地图图钉那些碎点。
    返回 (x0, y0, x1, y1) 物理坐标；找不到返回 None。

    near=(x, y) 时只在那附近找（快、也更不容易被地图上的金色图钉误导）。
    """
    try:
        im = shot.convert("RGB")
        W, H = im.size
        if near:
            cx, cy = int(near[0]), int(near[1])
            x0 = max(0, cx - 300); x1 = min(W, cx + 300)
            y0 = max(0, cy - 70);  y1 = min(H, cy + 90)
        else:
            x0, y0, x1, y1 = 0, 0, W, min(H, int(H * 0.35))
        a = np.asarray(im.crop((x0, y0, x1, y1)), dtype=np.int16)
        R, G, B = a[..., 0], a[..., 1], a[..., 2]
        gold = ((R >= 120) & (R <= 255) & (G >= 90) & (G <= 215)
                & (B <= 118) & (R - B >= 50) & (G - B >= 22))
        if int(gold.sum()) < 200:
            return None
        col = gold.sum(axis=0)      # 每一列有多少金色像素 → 竖边的列会很高
        row = gold.sum(axis=1)      # 每一行 → 横边的行会很高

        def two_peaks(proj, min_gap, min_val):
            idx = np.argsort(proj)[::-1][:60]
            best = None
            for i in idx:
                if proj[i] < min_val:
                    break
                for j in idx:
                    if abs(int(j) - int(i)) >= min_gap and proj[j] >= min_val:
                        cand = (min(int(i), int(j)), max(int(i), int(j)),
                                float(proj[i]) + float(proj[j]))
                        if best is None or cand[2] > best[2]:
                            best = cand
                        break
            return best

        px = two_peaks(col, 120, 18)     # 左右两条竖边
        py = two_peaks(row, 18, 18)      # 上下两条横边
        if not px or not py:
            return None
        bx0, bx1 = px[0] + x0, px[1] + x0
        by0, by1 = py[0] + y0, py[1] + y0
        w, h = bx1 - bx0, by1 - by0
        if not (140 <= w <= 480 and 24 <= h <= 96):
            return None
        return (max(0, bx0 - 3), max(0, by0 - 3), min(W, bx1 + 4), min(H, by1 + 4))
    except Exception:
        return None


def box_mask(gray_img):
    """把搜索框那块图变成"文字笔画掩膜"（96×16 的 0/1）。

    搜索框底色半透明、框外地图会动，直接比灰度差根本不能用（实测差 20~40 全是背景在变）。
    文字是亮白描边、背景暗，所以只保留最亮的那一撮像素，背景怎么变都不影响。
    """
    try:
        a = np.asarray(gray_img.convert("L"), dtype=np.float32)
        if a.size < 100:
            return None
        thr = max(140.0, float(np.percentile(a, 90)))
        m = (a >= thr).astype(np.uint8) * 255
        small = Image.fromarray(m).resize((96, 16), Image.BILINEAR)
        return (np.asarray(small, dtype=np.float32) >= 128.0).astype(np.float32)
    except Exception:
        return None


def sig_diff(a, b):
    """两个掩膜的差异百分比（0=完全一样，越大越不像）。"""
    try:
        if a is None or b is None or a.shape != b.shape:
            return 999.0
        return float(np.abs(a - b).mean() * 100.0)
    except Exception:
        return 999.0


def _send_vk(vk, times=1, hold=0.03):
    """发普通按键（vk，如 0x08 Backspace）：用来清空搜索框里的旧字。"""
    u = ctypes.windll.user32
    for _ in range(int(times)):
        down = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0, 0, None)))
        up = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(vk, 0, 0x0002, 0, None)))
        arr = (_INPUT * 2)(down, up)
        u.SendInput(2, arr, ctypes.sizeof(_INPUT))
        time.sleep(hold)


def kw_in_text(cur, want):
    """搜索框里读到的文字 cur 是不是已经含有目标关键词 want（繁简/空格不敏感）。

    OCR 常漏字，所以除了"完全包含"，还按最长公共子串覆盖率兜底。
    """
    c = squash(cur or "")
    w = squash(want or "")
    if not w:
        return False
    if w in c:
        return True
    # 框里比目标短很多 → 那是简写或别的词，不能算命中（会让高亮范围变宽）
    if len(c) < int(len(w) * 0.7):
        return False
    import difflib
    sm = difflib.SequenceMatcher(None, c, w)
    m = sm.find_longest_match(0, len(c), 0, len(w))
    return m.size >= max(2, int(round(len(w) * 0.8)))


def click_at(x, y, physical=True, hold=0.045):
    """把光标移过去点一下左键（点舆图搜索框 / 点空白处收起）。

    x,y 默认按**物理像素**（跟截图、跟识别坐标同一套），发送前折回本进程的虚拟口径。
    """
    x, y = int(x), int(y)
    if physical:
        pw, ph = phys_size()
        vw = _user32.GetSystemMetrics(0) or pw
        vh = _user32.GetSystemMetrics(1) or ph
        x = int(round(x * vw / float(max(1, pw))))
        y = int(round(y * vh / float(max(1, ph))))
    move_cursor(x, y, jiggle=False)
    time.sleep(0.05)
    _send_move_abs(x, y)
    time.sleep(0.03)
    _send_left_button(True)
    time.sleep(hold)
    _send_left_button(False)


def _send_text(text):
    """逐字符发 unicode 键盘输入（KEYEVENTF_UNICODE），中文也能进游戏输入框。

    不用 WM_CHAR：游戏不认投递消息，只认真正的键盘输入流。
    """
    u = ctypes.windll.user32
    for ch in str(text):
        code = ord(ch)
        down = _INPUT(type=1, u=_INPUT_UNION(
            ki=_KEYBDINPUT(0, code, 0x0004, 0, None)))            # KEYEVENTF_UNICODE
        up = _INPUT(type=1, u=_INPUT_UNION(
            ki=_KEYBDINPUT(0, code, 0x0004 | 0x0002, 0, None)))   # + KEYEVENTF_KEYUP
        arr = (_INPUT * 2)(down, up)
        u.SendInput(2, arr, ctypes.sizeof(_INPUT))
        time.sleep(0.045)


def move_cursor(x, y, jiggle=True, steps=12):
    """像人一样一段一段移过去（游戏要看到连续的鼠标位移才弹 tooltip）。"""
    x, y = int(x), int(y)
    if jiggle:
        x0, y0 = get_cursor_pos()
        dx, dy = x - x0, y - y0
        try:
            for i in range(1, steps + 1):
                t = i / float(steps)
                _send_move_abs(int(x0 + dx * t), int(y0 + dy * t))
                time.sleep(0.006)
        except Exception:
            pass
    try:
        _send_move_abs(x, y)
    except Exception:
        set_cursor_pos(x, y)


def drag_map(dx, dy, log=None, alive=None):
    """在地图上按左键拖一段距离（模拟真人：按下 → 分几十小步移动 → 松开）。

    舆图平移是指哪打哪，鼠标移多少地图就移多少，所以拖 dx 像素 = 换 dx 像素的新视野。
    坐标口径：dx/dy 用**物理像素**（跟截图、跟识别坐标同一套），
    发送前按 虚拟屏/物理屏 的比例折回，绕开本进程 DPI-unaware 的换算陷阱。
    """
    u = ctypes.windll.user32
    try:
        pw, ph = grab_screen().size            # 物理分辨率（= 截图尺寸，识别坐标就是这套）
    except Exception:
        pw, ph = (u.GetSystemMetrics(0) or 1920), (u.GetSystemMetrics(1) or 1080)
    vw = u.GetSystemMetrics(0) or pw           # 本进程视角的虚拟尺寸（高 DPI 下更小）
    vh = u.GetSystemMetrics(1) or ph
    kx, ky = float(vw) / max(1, pw), float(vh) / max(1, ph)

    # 光标绝不贴近屏幕边缘：拖动矩形整体平移进安全区，跨度超出可用区就等比例压缩。
    # （之前那套 clamp 会把向上的拖拽起点算到屏幕外：sy=720-1838/2=-199，
    #   系统把光标夹到 y=0，游戏看到光标撞顶就整段撤销——这就是"贴边回弹、动作变形"。）
    M = 90
    avail_x, avail_y = pw - 2 * M, ph - 2 * M
    scale = 1.0
    if abs(dx) > avail_x:
        scale = min(scale, avail_x / float(abs(dx)))
    if abs(dy) > avail_y:
        scale = min(scale, avail_y / float(abs(dy)))
    if scale < 1.0:
        dx, dy = int(round(dx * scale)), int(round(dy * scale))
        if log is not None:
            log("拖距超出屏幕安全区，本次压缩为 (%+d,%+d)" % (dx, dy))

    sx_ = float(pw) / 2 - dx / 2.0
    sy_ = float(ph) / 2 - dy / 2.0
    ex_ = sx_ + dx
    ey_ = sy_ + dy
    if sx_ < M:
        s = M - sx_; sx_ += s; ex_ += s
    elif ex_ > pw - M:
        s = ex_ - (pw - M); sx_ -= s; ex_ -= s
    if sy_ < M:
        s = M - sy_; sy_ += s; ey_ += s
    elif ey_ > ph - M:
        s = ey_ - (ph - M); sy_ -= s; ey_ -= s
    sx_, sy_, ex_, ey_ = [int(round(v)) for v in (sx_, sy_, ex_, ey_)]
    dx, dy = ex_ - sx_, ey_ - sy_

    sx, sy = int(sx_ * kx), int(sy_ * ky)
    ex, ey = int(ex_ * kx), int(ey_ * ky)

    move_cursor(sx, sy, jiggle=False)
    time.sleep(0.08)
    _send_left_button(True)
    time.sleep(0.06)
    # 步长压到 ~16px/步、16ms 一步（≈1000px/s）：太快游戏会跟不满，
    # 松手后地图就"回弹"到没跟上的位置——用户反馈的抖动/回弹就是这个。
    span = max(abs(ex - sx), abs(ey - sy))
    n = max(30, min(170, int(span / 16)))
    try:
        for i in range(1, n + 1):
            if alive is not None and not alive():
                break
            t = i / float(n)
            _send_move_abs(int(sx + (ex - sx) * t), int(sy + (ey - sy) * t))
            time.sleep(0.016)
        time.sleep(0.09)                 # 到终点先停一下，让游戏把最后的位移处理完再松手
    finally:
        _send_left_button(False)
    return int(dx), int(dy)


def measure_shift(before_shot, after_shot):
    """实测两张截图之间画面内容的位移（物理像素）。返回 (dx, dy, 峰值)。

    裁掉四周 10% 的界面边框再比，免得固定的 UI 把相位相关拉偏。
    拖动到底时 dx/dy 会接近 0，可以据此判断"没拖到位 / 回弹"。
    """
    try:
        def _g(img):
            w, h = img.size
            box = (int(w * 0.1), int(h * 0.1), int(w * 0.9), int(h * 0.9))
            return to_gray_np(img.crop(box))
        dx, dy, pk = estimate_shift(_shift_ref(_g(before_shot)), _shift_ref(_g(after_shot)))
        return int(dx) * 4, int(dy) * 4, float(pk)
    except Exception:
        return 0, 0, 0.0


# 8 个拖动方向：值是两个轴上的单位向量，斜向按 1/√2 折算，
# 这样「拖 N 像素」指的是沿这个方向的**总位移**，斜拖不会因为两轴都走满而拖出 √2 倍。
_DIRVEC = {
    "right": (1.0, 0.0), "left": (-1.0, 0.0), "up": (0.0, -1.0), "down": (0.0, 1.0),
    "ur": (0.7071, -0.7071), "dr": (0.7071, 0.7071),
    "ul": (-0.7071, -0.7071), "dl": (-0.7071, 0.7071),
}
DIR_CN = {"right": "向右", "left": "向左", "up": "向上", "down": "向下",
          "ur": "右上", "dr": "右下", "ul": "左上", "dl": "左下"}
ORTHO = ("right", "left", "up", "down")


def dir_vec(d, step):
    """方向 + 距离 → (dx, dy) 物理像素增量。"""
    fx, fy = _DIRVEC.get(str(d or "right").lower(), (1.0, 0.0))
    return int(round(step * fx)), int(round(step * fy))


def frame_diff(a, b):
    """两张截图的平均亮度差（缩到 1/8 灰度再比，快且不受单点噪声干扰）。

    地图真的平移过 → 差值几个数量级；拖到边界拖不动 → 画面几乎一样，差值 <1。
    """
    try:
        ga = to_gray_np(a.resize((a.width // 8 or 1, a.height // 8 or 1), Image.BILINEAR))
        gb = to_gray_np(b.resize((b.width // 8 or 1, b.height // 8 or 1), Image.BILINEAR))
        if ga.shape != gb.shape:
            return 99.0
        return float(np.abs(ga - gb).mean())
    except Exception:
        return 99.0


def foreground_hwnd():
    u = ctypes.windll.user32
    u.GetForegroundWindow.restype = ctypes.c_void_p
    return int(u.GetForegroundWindow() or 0)


def _win_rect(hwnd):
    u = ctypes.windll.user32

    class _R(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                    ("r", ctypes.c_long), ("b", ctypes.c_long)]

    rr = _R()
    u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rr))
    return rr.l, rr.t, rr.r, rr.b


def _is_cloaked(hwnd):
    """被 DWM 遮蔽（UWP/隐藏）的窗口看不见但可能是“前台”。"""
    try:
        dwm = ctypes.windll.dwmapi
        val = ctypes.c_int(0)
        dwm.DwmGetWindowAttribute(ctypes.c_void_p(hwnd), 14,      # DWMWA_CLOAKED
                                  ctypes.byref(val), ctypes.sizeof(val))
        return val.value != 0
    except Exception:
        return False


def _is_real_game_window(hwnd):
    u = ctypes.windll.user32
    if u.IsIconic(ctypes.c_void_p(hwnd)):
        return False
    if _is_cloaked(hwnd):
        return False
    l, t, r, b = _win_rect(hwnd)
    return (r - l) >= 900 and (b - t) >= 600


def find_game_window(title_sub="Path of Exile"):
    """按标题找游戏窗口，优先返回“真的能看见”的那个（非最小化、非被遮蔽、够大）。"""
    u = ctypes.windll.user32
    u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    u.IsWindowVisible.restype = ctypes.c_bool
    needle = (title_sub or "").lower()
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _lparam):
        if not u.IsWindowVisible(ctypes.c_void_p(hwnd)):
            return True
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(ctypes.c_void_p(hwnd), buf, 256)
        t = buf.value or ""
        if needle and needle in t.lower():
            found.append((hwnd, t))
        return True

    u.EnumWindows(cb, 0)
    if not found:
        return 0, ""
    for hwnd, t in found:                       # 先挑真正可见的
        if _is_real_game_window(hwnd):
            return hwnd, t
    return found[0]


def focus_game_window(title_sub="Path of Exile", log=LOG, tries=4):
    """把游戏窗口真正顶到前台并拿到焦点；返回窗口句柄（0 = 失败）。

    注意：SetForegroundWindow 返回 True 只代表调用成功，不代表焦点真的过去了，
    所以每一步之后都用 GetForegroundWindow 复核。
    """
    hwnd, title = find_game_window(title_sub)
    if not hwnd:
        log("没找到游戏窗口（标题含 %r），不做置前" % title_sub)
        return 0
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    u.GetForegroundWindow.restype = ctypes.c_void_p
    u.GetWindowThreadProcessId.restype = ctypes.c_ulong
    SW_RESTORE, SW_MINIMIZE = 9, 6
    h = ctypes.c_void_p(hwnd)

    def ok():
        return (int(u.GetForegroundWindow() or 0) == hwnd) and _is_real_game_window(hwnd)

    u.ShowWindow(h, SW_RESTORE)          # 最小化了就先还原，还原完才谈焦点
    time.sleep(0.35)
    for i in range(tries):
        if ok():
            log("游戏已在前台：%s" % title)
            return hwnd
        u.ShowWindow(h, SW_RESTORE)
        fg = int(u.GetForegroundWindow() or 0)
        tid_cur = k.GetCurrentThreadId()
        tid_fg = u.GetWindowThreadProcessId(ctypes.c_void_p(fg), None) if fg else 0
        attached = False
        if tid_fg and tid_fg != tid_cur:
            attached = bool(u.AttachThreadInput(tid_cur, tid_fg, True))
        try:
            u.BringWindowToTop(h)
            u.SetForegroundWindow(h)
        finally:
            if attached:
                u.AttachThreadInput(tid_cur, tid_fg, False)
        time.sleep(0.30)
        if ok():
            log("游戏窗口置前成功（第 %d 次）：%s" % (i + 1, title))
            return hwnd
        # 前台锁最狠的一招：最小化再还原
        u.ShowWindow(h, SW_MINIMIZE)
        time.sleep(0.15)
        u.ShowWindow(h, SW_RESTORE)
        u.BringWindowToTop(h)
        time.sleep(0.40)
        if ok():
            log("游戏窗口置前成功（最小化还原）：%s" % title)
            return hwnd
    if u.IsIconic(h):
        log("游戏窗口是最小化状态，没还原开（%s）" % title)
    else:
        log("游戏窗口没能拿到前台焦点（%s）——先手动点一下游戏画面再按 %s" % (title, hk_label("start")))
    return 0


# ---------------------------------------------------------------- 标注层（透明 · 点击穿透 · 不被截屏）
class Overlay:
    def __init__(self, master, cfg):
        self.cfg = cfg
        self.top = tk.Toplevel(master)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        try:
            self.top.attributes("-transparentcolor", TRANS_KEY)
        except tk.TclError:
            pass
        self.sw = self.top.winfo_screenwidth()
        self.sh = self.top.winfo_screenheight()
        self.top.geometry("%dx%d+0+0" % (self.sw, self.sh))
        self.canvas = tk.Canvas(self.top, width=self.sw, height=self.sh,
                                bg=TRANS_KEY, highlightthickness=0, bd=0)
        self.canvas.place(x=0, y=0, width=self.sw, height=self.sh)
        self._make_clickthrough()
        # 先真映射一次把画布撑到全屏，再收起；否则画在 (2400,200) 之类的位置会被 1×1 画布裁掉
        self.top.deiconify()
        self.top.update()
        self._exclude_from_capture()
        self.top.withdraw()
        self.enabled = True
        self._items = []
        self._banner = None
        self._banner_color = GOLD
        self._quiet = False
        self._progress = ""

    def _make_clickthrough(self):
        try:
            u = ctypes.windll.user32
            u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.GetAncestor.restype = ctypes.c_void_p
            u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u.GetWindowLongW.restype = ctypes.c_long
            u.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
            u.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.SetWindowDisplayAffinity.restype = ctypes.c_bool

            wid = ctypes.c_void_p(self.top.winfo_id())
            self.hwnd = u.GetAncestor(wid, 2) or self.top.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
            WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x08000000, 0x80
            ex = u.GetWindowLongW(ctypes.c_void_p(self.hwnd), GWL_EXSTYLE)
            u.SetWindowLongW(ctypes.c_void_p(self.hwnd), GWL_EXSTYLE,
                             ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        except Exception as e:
            self.hwnd = 0
            LOG("标注层初始化异常：%s" % e)

    def _exclude_from_capture(self):
        """让抓屏 API 拿不到这一层。窗口每次显隐后都可能失效，所以每次 show 都重设一遍。"""
        try:
            u = ctypes.windll.user32
            u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.GetAncestor.restype = ctypes.c_void_p
            u.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.SetWindowDisplayAffinity.restype = ctypes.c_bool
            # 句柄每次都重新解析：映射前后 wrapper 可能不是同一个
            hwnd = u.GetAncestor(ctypes.c_void_p(self.top.winfo_id()), 2) or self.top.winfo_id()
            self.hwnd = hwnd
            self._capture_excluded = bool(
                u.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), 0x00000011))
            if not getattr(self, "_logged_excl", False):
                self._logged_excl = True
                LOG("标注层抓屏排除：%s" % ("已生效" if self._capture_excluded else "不可用"))
        except Exception as e:
            self._capture_excluded = False
            LOG("标注层排除异常：%s" % e)

    def clear(self):
        self.canvas.delete("all")

    def show(self):
        if not self.enabled:
            return
        self.top.deiconify()
        self.top.lift()
        self.top.attributes("-topmost", True)
        self.top.update()      # withdraw 过的 overrideredirect 窗口要整帧更新才会真正重绘
        self._make_clickthrough()    # 显隐之后穿透样式可能在，也可能没了 —— 每次重建一遍
        self._exclude_from_capture()

    def hide(self):
        self._items, self._banner, self._progress = [], None, ""
        try:
            self.canvas.delete("all")
        except Exception:
            pass
        self.top.withdraw()

    def clear_all(self):
        """收起标注：清画布 + 把窗口藏掉（否则会留一层全屏顶层，把鼠标点击全吃掉）。"""
        self.hide()

    def set_enabled(self, on):
        self.enabled = bool(on)
        if not self.enabled:
            self.clear()
            self.hide()

    def set_quiet(self, flag):
        """读 tooltip 的那一瞬间先把标注藏起来，抓完立刻恢复 —— 双保险。"""
        self._quiet = bool(flag)
        if self._quiet:
            self.top.withdraw()
        elif self.enabled:
            self.show()
            self._redraw()

    def set_progress(self, text):
        """扫描中的小角标（右上角），不干扰地图。"""
        self._progress = text or ""
        if not self._progress and not self._items and not self._banner:
            self.clear_all()          # 没东西要画了就藏起来，别挡点击
            return
        self._redraw()

    def redraw(self):
        self._redraw()

    def _redraw(self):
        if not self.enabled or getattr(self, "_quiet", False):
            return
        self.show()
        self._paint()

    def draw(self, items, banner=None, banner_color=GOLD):
        """items: [{'x','y','text','hit'}] —— 直接标在游戏画面上。"""
        self._items = list(items)
        self._banner, self._banner_color = banner, banner_color
        if not self.enabled:
            self.clear()
            self.hide()
            return
        if getattr(self, "_quiet", False):
            return
        self.show()
        self._paint()

    def _paint(self):
        self.clear()
        fs = int(self.cfg.get("marker_font", 16))
        font = ("Microsoft YaHei UI", fs, "bold")
        for it in self._items:
            x, y = int(it["x"]), int(it["y"])
            hit = it.get("hit")
            edge = it.get("edge")
            label = it.get("text") or ""
            color = GOLD if hit else ("#E8903C" if edge else "#8C8377")
            r = 26 if hit else 16
            if hit:
                self.canvas.create_oval(x - 34, y - 34, x + 34, y + 34, outline="#5A4520", width=1)
                self.canvas.create_oval(x - 26, y - 26, x + 26, y + 26, outline=GOLD, width=3)
            elif edge:
                self.canvas.create_oval(x - 22, y - 22, x + 22, y + 22,
                                        outline="#E8903C", width=2, dash=(5, 3))
            else:
                self.canvas.create_oval(x - 15, y - 15, x + 15, y + 15,
                                        outline="#7A716A", width=2, dash=(3, 2))
            if not label:
                continue
            tw = max(60, int(len(label) * fs * 1.05) + 18)
            ty = y - r - 12
            if ty - fs < 6:
                ty = y + r + 20
            self.canvas.create_rectangle(x - tw // 2, ty - fs - 4, x + tw // 2, ty + fs - 2,
                                         fill="#100C0A", outline=color, width=1)
            self.canvas.create_text(x, ty, text=label, fill=color, font=font)
        if self._progress:
            self._paint_progress()
        if self._banner:
            self._draw_banner(self._banner, self._banner_color)

    def _paint_progress(self):
        txt = self._progress
        fs = 15
        tw = max(120, int(len(txt) * fs * 1.05) + 30)
        x1, y1 = self.sw - tw - 26, 22
        self.canvas.create_rectangle(x1, y1, x1 + tw, y1 + 38, fill="#0E0B0A",
                                     outline="#5A4520", width=1)
        self.canvas.create_text(x1 + tw // 2, y1 + 19, text=txt, fill=GOLD_DIM,
                                font=("Microsoft YaHei UI", fs, "bold"))

    def _draw_banner(self, text, color):
        fs = 18
        tw = max(300, int(len(text) * fs * 1.05) + 76)
        cx, cy = self.sw // 2, 66
        self.canvas.create_rectangle(cx - tw // 2, cy - 30, cx + tw // 2, cy + 30,
                                     fill="#0E0B0A", outline=color, width=2)
        self.canvas.create_text(cx, cy, text=text, fill=color,
                                font=("Microsoft YaHei UI", fs, "bold"))


# ---------------------------------------------------------------- 底部操作条（独立小窗，只有它收点击）
class ActionBar:
    """全屏标注层是点击穿透的，所以确认按钮必须放在一个独立的小窗里。"""

    def __init__(self, master, on_confirm):
        self.master = master
        self.on_confirm = on_confirm
        self.top = tk.Toplevel(master)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        try:
            self.top.attributes("-transparentcolor", TRANS_KEY)
        except tk.TclError:
            pass
        self.sw = self.top.winfo_screenwidth()
        self.sh = self.top.winfo_screenheight()
        self.w, self.h = 620, 74
        x = (self.sw - self.w) // 2
        y = self.sh - self.h - 46
        self.top.geometry("%dx%d+%d+%d" % (self.w, self.h, x, y))
        self.canvas = tk.Canvas(self.top, width=self.w, height=self.h, bg=TRANS_KEY,
                                highlightthickness=0, bd=0, cursor="hand2")
        self.canvas.place(x=0, y=0, width=self.w, height=self.h)
        self.canvas.bind("<Button-1>", self._click)
        self.top.bind("<Escape>", lambda e: self.on_confirm())
        self.top.deiconify()
        self.top.update()
        self._exclude()
        self.top.withdraw()

    def _exclude(self):
        try:
            u = ctypes.windll.user32
            u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.GetAncestor.restype = ctypes.c_void_p
            u.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.SetWindowDisplayAffinity.restype = ctypes.c_bool
            hwnd = u.GetAncestor(ctypes.c_void_p(self.top.winfo_id()), 2) or self.top.winfo_id()
            u.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), 0x11)
        except Exception:
            pass

    def show(self, text, tip="画面一变标记就会失准，重新扫描即可重算"):
        # 宽度按标题实际像素宽度算：以前固定 620，长标题会被右侧按钮压住（看不清字）
        tf = tkfont.Font(family="Microsoft YaHei UI", size=14, weight="bold")
        btn_w = 138
        pad = 22
        title_w = tf.measure(text)
        self.w = max(560, min(self.sw - 80, title_w + btn_w + pad * 3))
        self.h = 74
        x = (self.sw - self.w) // 2
        y = self.sh - self.h - 46
        self.top.geometry("%dx%d+%d+%d" % (self.w, self.h, x, y))
        self.canvas.configure(width=self.w, height=self.h)
        self.canvas.place(x=0, y=0, width=self.w, height=self.h)

        self.canvas.delete("all")
        self.canvas.create_rectangle(1, 1, self.w - 2, self.h - 2, fill="#0E0B0A",
                                     outline=GOLD, width=2)
        text_w = self.w - btn_w - pad * 2 - 12
        show_text = text
        if tf.measure(show_text) > text_w:                 # 太长就截断，绝不压到按钮上
            while show_text and tf.measure(show_text + "…") > text_w:
                show_text = show_text[:-1]
            show_text += "…"
        self.canvas.create_text(pad, 24, anchor="w", text=show_text, fill=GOLD,
                                font=("Microsoft YaHei UI", 14, "bold"))
        self.canvas.create_text(pad, 50, anchor="w", text=tip, fill="#8C8377",
                                font=("Microsoft YaHei UI", 11))
        # 按钮区（整条都能点，按钮只是视觉提示）
        bx0, by0, bx1, by1 = self.w - btn_w - 14, 15, self.w - 14, self.h - 15
        self.canvas.create_rectangle(bx0, by0, bx1, by1, fill="#241C10", outline=GOLD, width=1)
        self.canvas.create_text((bx0 + bx1) // 2, (by0 + by1) // 2,
                                text="知道了 " + hk_label("confirm"),
                                fill=GOLD, font=("Microsoft YaHei UI", 14, "bold"))
        self.top.deiconify()
        self.top.lift()
        self.top.attributes("-topmost", True)
        self.top.update()
        self._exclude()

    def hide(self):
        try:
            self.top.withdraw()
        except Exception:
            pass

    def _click(self, _e=None):
        try:
            self.on_confirm()
        except Exception:
            pass


# ---------------------------------------------------------------- 框选屏幕区域（带 6× 放大镜）
class RegionPicker:
    def __init__(self, master, on_done, on_cancel=None, tip="拖拽鼠标框选区域        Esc 取消"):
        self.master, self.on_done, self.on_cancel = master, on_done, on_cancel
        self.shot = grab_screen()
        self.shot_w, self.shot_h = self.shot.size

        self.top = tk.Toplevel(master)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.sw = self.top.winfo_screenwidth()
        self.sh = self.top.winfo_screenheight()
        self.kx = self.sw / self.shot_w if self.shot_w else 1
        self.ky = self.sh / self.shot_h if self.shot_h else 1
        self.top.geometry("%dx%d+0+0" % (self.sw, self.sh))
        self.top.configure(bg="#000000")

        dark = Image.eval(self.shot.convert("RGB"), lambda p: int(p * 0.32))
        if abs(self.kx - 1) > 1e-6 or abs(self.ky - 1) > 1e-6:
            dark = dark.resize((self.sw, self.sh), Image.LANCZOS)
        self.dark_photo = ImageTk.PhotoImage(dark)

        self.canvas = tk.Canvas(self.top, width=self.sw, height=self.sh,
                                highlightthickness=0, bg="#000000", cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, anchor="nw", image=self.dark_photo)
        self.canvas.create_rectangle(0, 0, self.sw, 46, fill=BAR, outline="")
        self.canvas.create_text(self.sw // 2, 23, text=tip, fill=GOLD,
                                font=("Microsoft YaHei UI", 14, "bold"))

        self.x0 = self.y0 = None
        self.rect_id = self.size_id = None
        self.LENS_ZOOM, self.LENS_SRC = 6, 22
        self.lens_photo = None
        self.canvas.bind("<Motion>", self._update_lens)
        self.canvas.bind("<ButtonPress-1>", self._on_down)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_up)
        self.top.bind("<Escape>", self._cancel)
        self.top.focus_force()
        try:
            self.top.grab_set()
        except Exception:
            pass

    def _update_lens(self, e):
        mx, my = e.x, e.y
        half = self.LENS_SRC // 2
        cx = min(max(mx / self.kx, half), self.shot_w - half)
        cy = min(max(my / self.ky, half), self.shot_h - half)
        crop = self.shot.crop((int(cx - half), int(cy - half),
                               int(cx + half), int(cy + half))).convert("RGB")
        dw = max(24, round(self.LENS_SRC * self.LENS_ZOOM / self.kx))
        dh = max(24, round(self.LENS_SRC * self.LENS_ZOOM / self.ky))
        self.lens_photo = ImageTk.PhotoImage(crop.resize((dw, dh), Image.NEAREST))
        off = 18
        px, py = mx + off, my + off
        if px + dw > self.sw - 8:
            px = mx - off - dw
        if py + dh > self.sh - 8:
            py = my - off - dh
        self.canvas.delete("lens")
        self.canvas.create_image(px, py, anchor="nw", image=self.lens_photo, tag="lens")
        self.canvas.create_line(px, py + dh // 2, px + dw, py + dh // 2, fill=GOLD, width=1, tag="lens")
        self.canvas.create_line(px + dw // 2, py, px + dw // 2, py + dh, fill=GOLD, width=1, tag="lens")
        ly = (py + dh + 4) if py + dh + 16 < self.sh else py - 18
        self.canvas.create_text(px, ly, anchor="nw", text="(%d, %d)" % (mx, my),
                                fill=GOLD, font=("Consolas", 11, "bold"), tag="lens")

    def _on_down(self, e):
        self.x0, self.y0 = e.x, e.y
        for i in (self.rect_id, self.size_id):
            if i:
                self.canvas.delete(i)
        self._update_lens(e)

    def _on_drag(self, e):
        if self.x0 is None:
            return
        x1, x2 = sorted((self.x0, e.x))
        y1, y2 = sorted((self.y0, e.y))
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(x1, y1, x2, y2, outline=GOLD, width=2, dash=(4, 2))
        if self.size_id:
            self.canvas.delete(self.size_id)
        ty = y1 - 14 if y1 > 70 else y2 + 14
        self.size_id = self.canvas.create_text(x1 + 6, ty, anchor="w", text="%d × %d" % (x2 - x1, y2 - y1),
                                              fill=GOLD, font=("Consolas", 12, "bold"))
        self._update_lens(e)

    def _on_up(self, e):
        if self.x0 is None:
            return
        x1, x2 = sorted((self.x0, e.x))
        y1, y2 = sorted((self.y0, e.y))
        if x2 - x1 < 6 or y2 - y1 < 6:
            self._cancel()
            return
        box = (int(x1 / self.kx), int(y1 / self.ky), int(x2 / self.kx), int(y2 / self.ky))
        self._close()
        self.on_done(box)

    def _cancel(self, event=None):
        self._close()
        if self.on_cancel:
            self.on_cancel()

    def _close(self):
        try:
            self.top.grab_release()
            self.top.destroy()
        except Exception:
            pass
        try:
            self.master.deiconify()
            self.master.lift()
        except Exception:
            pass


# ---------------------------------------------------------------- 核心引擎
class Engine:
    def __init__(self, cfg, units, ui_queue, log=LOG):
        self.cfg, self.units, self.q, self.log = cfg, units, ui_queue, log
        self.ocr = Ocr(log)
        self._alive = False
        self._paused = False
        self._thread = None
        self.template = None
        self.checked = []
        self.items = []            # 本轮所有已检查项（含未命中）
        self.found = []            # 命中的
        self.stats = {"rounds": 0, "icons": 0, "checked": 0, "hits": 0, "edge": 0}
        self.sweep_screens = []     # 连扫模式下每屏的命中记录
        self.game_hwnd = 0
        self.focus_warned = False
        # 判定方式：text=读 tooltip 里的兵种名（关键词/词表）；image=拿 tooltip 区域跟样本比相似度
        self.match_mode = cfg.get("match_mode", "text")
        self.sample_ref = None
        self.sample_name = ""
        self.load_template()

    def template_ok(self):
        return bool(self.templates)

    def load_template(self, path=None):
        """载入光圈样本库：assets\\atlas_icons\\*.png 全部当模板；库空才退回内置徽章。

        每个样本都带一张「亮部掩膜」，匹配时只看光圈发光那一圈，舆图背景怎么变都不干扰。
        """
        cands = []
        base = os.path.join(ASSETS_DIR, "template_badge.png")
        if os.path.exists(base):
            cands.append(base)                    # 内置圆盘固定排第一：圆圈里那枚永不畸变的图案
        if path:
            cands.append(path)
        if os.path.isdir(ICONS_DIR):
            for fn in sorted(os.listdir(ICONS_DIR)):
                if fn.lower().endswith(".png"):
                    cands.append(os.path.join(ICONS_DIR, fn))
        has_builtin = os.path.exists(base)
        if not cands and has_builtin:
            cands.append(base)
        self.templates = []
        for p in cands:
            try:
                arr = np.asarray(Image.open(p).convert("L"), dtype=np.float32)
            except Exception:
                continue
            if arr.size < 16:
                continue
            self.templates.append((os.path.basename(p), arr, icon_mask(arr)))
        self.template = self.templates[0][1] if self.templates else None
        if self.templates:
            self.log("光圈样本 %d 个：%s" % (len(self.templates),
                                            ", ".join("%s %dx%d%s" % (n, a.shape[1], a.shape[0],
                                                                      "" if mk is not None else "(无掩膜)")
                                                      for n, a, mk in self.templates[:6])))
        else:
            self.log("光圈样本为空：请先框选一个光圈取样")
        return bool(self.templates)

    def _crop_icon(self, img):
        """按原样居中裁方、统一缩放到 ICON_TPL_SIZE（用户要求的旧口径，先不动）。"""
        w, h = img.size
        side = max(8, min(w, h))
        l, t = (w - side) // 2, (h - side) // 2
        return img.crop((l, t, l + side, t + side)).resize(
            (ICON_TPL_SIZE, ICON_TPL_SIZE), Image.LANCZOS)

    def eval_templates(self, gray=None, limit=30):
        """在当前画面上回测样本库：返回 (命中数, 最高分)。给用户看采样质量。"""
        if not self.templates:
            return 0, 0.0
        try:
            if gray is None:
                gray = to_gray_np(grab_screen())
            hits = find_icons_multi(gray, self.templates, self.cfg["scales"],
                                    float(self.cfg["threshold"]))
        except Exception as e:
            self.log("样本回测失败：%s" % e)
            return 0, 0.0
        top = max([h["score"] for h in hits], default=0.0)
        self.log("样本回测：当前画面命中 %d 处，最高分 %.3f（阈值 %.2f）"
                 % (len(hits), top, float(self.cfg["threshold"])))
        return len(hits), top

    def add_icon_template(self, box, name=None):
        """把框选的一小块存成光圈样本（自动对准发光弧 → 统一 30×30），之后全屏都拿它比。"""
        img = grab_screen(box).convert("L")
        img = self._crop_icon(img)
        try:
            os.makedirs(ICONS_DIR, exist_ok=True)
        except Exception:
            pass
        name = name or ("icon_%s.png" % datetime.now().strftime("%Y%m%d_%H%M%S"))
        path = os.path.join(ICONS_DIR, name)
        img.save(path)
        self.load_template()
        self.log("新增光圈样本：%s（现有 %d 个）" % (name, len(self.templates)))
        self.eval_templates()                     # 采完立刻回测，告诉用户这个样本好不好用
        return name

    def clear_icon_templates(self):
        for fn in (os.listdir(ICONS_DIR) if os.path.isdir(ICONS_DIR) else []):
            if fn.lower().endswith(".png"):
                try:
                    os.remove(os.path.join(ICONS_DIR, fn))
                except Exception:
                    pass
        self.load_template()
        self.log("光圈样本已清空（%d 个）" % len(self.templates))

    def remove_icon_template(self, idx):
        """删掉第 idx 个样本：样本目录里的连文件一起删；内置圆盘只从内存移除。"""
        try:
            name = self.templates[idx][0]
        except Exception:
            return
        path = os.path.join(ICONS_DIR, name)
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
            self.load_template()
        else:
            try:
                self.templates.pop(idx)
            except Exception:
                return
            self.template = self.templates[0][1] if self.templates else None
        self.log("移除光圈样本：%s（剩 %d 个）" % (name, len(self.templates)))

    def emit(self, kind, **kw):
        kw["kind"] = kind
        # 界面日志同时落盘：出问题时能直接看文件定位，不用靠界面滚动。
        # 注意不能再 put 一次：LOG 的 sink 本来就把这条塞进界面队列了，
        # 两边都塞会让界面每行日志出现两次（用户贴的日志就是这个现象）。
        if kind == "log" and kw.get("text"):
            LOG(kw["text"])
            return
        self.q.put(kw)

    # ---- 控制
    def start(self):
        if self._alive:
            return
        self._alive, self._paused = True, False
        self._stop_now = False
        self._hit_stop = False       # 连扫时"命中即停"留下的标记
        self._pass_complete = False
        self._frame_saved = False
        self.checked, self.items, self.found = [], [], []
        # 每次按开始先把上一屏的快照删掉，只留本次的
        try:
            old = os.path.join(LOGS_DIR, LAST_FRAME_NAME)
            if os.path.exists(old):
                os.remove(old)
        except Exception:
            pass
        self._thread = threading.Thread(target=self._run, name="scout", daemon=True)
        self._thread.start()

    def stop(self):
        self._alive = False

    def toggle_pause(self):
        self._paused = not self._paused
        self.emit("state", text="已暂停" if self._paused else "扫描中")

    def _wait(self, seconds, step=0.03):
        t_end = time.time() + seconds
        while self._alive and time.time() < t_end:
            time.sleep(step)

    # ---- 主循环
    def _search_roi(self):
        """搜索框的读取区域（物理坐标）。

        优先用框选的矩形；没框选就用「输入点」和「清除×点」两点自动推出一个紧贴搜索框的
        （x 从放大镜左边到 × 右边，y 以两点中线上下各 25）—— 千万别再用"点 + 460 宽"，
        那会把框外半透明的地图也框进来，地图一动像素差异就二三十，白白触发重打。
        """
        cfg = self.cfg
        r = cfg.get("search_roi") or []
        try:
            if len(r) == 4 and int(r[2]) - int(r[0]) >= 40 and int(r[3]) - int(r[1]) >= 10:
                return tuple(int(v) for v in r)
        except Exception:
            pass
        bx, by = int(cfg.get("search_x", 0) or 0), int(cfg.get("search_y", 0) or 0)
        kx, ky = int(cfg.get("search_clear_x", 0) or 0), int(cfg.get("search_clear_y", 0) or 0)
        pw, ph = phys_size()
        if bx > 0 and by > 0 and kx > 0 and ky > 0:
            x0, x1 = min(bx, kx) - 45, max(bx, kx) + 14
            yc = int((by + ky) / 2)
            return (max(0, x0), max(0, yc - 26), min(pw, x1), min(ph, yc + 26))
        if bx <= 0 and by <= 0:
            return None
        w = int(cfg.get("search_roi_w", 240) or 240)
        h = int(cfg.get("search_roi_h", 50) or 50)
        x0, y0 = max(0, bx - 40), max(0, by - h // 2)
        return (x0, y0, min(pw, x0 + w), min(ph, y0 + h))

    def _read_box(self):
        """OCR 读搜索框里现在的文字。"""
        box = self._search_roi()
        if not box:
            return ""
        try:
            return (self.ocr.recognize(grab_screen(box)) or "").strip()
        except Exception:
            return ""

    def _box_sig(self, box):
        """搜索框文字指纹（亮色笔画掩膜），判断框里内容有没有变。"""
        return box_mask(grab_screen(box))

    @staticmethod
    def _sig_diff(a, b):
        return sig_diff(a, b)

    def _apply_search(self):
        """按开始后的第一个动作：确保舆图搜索框里正好是我们要的关键词。

        判断分三层，从省事到费事：
        1) 这一轮运行里我刚打过同一个词、且框内像素跟打完时几乎一样 → 直接跳过（不点不读不动光标）；
        2) OCR 读框内文字，已经含这个关键词 → 跳过并记住基线；
        3) 都不成立 → 点 × 清空 → 点框内空白 → 输入 → 点别处收起 → 记下基线。
        OCR 在这块小字上很容易读碎（日志里"底 身 處""） 招 身 處 72@"就是），
        所以只拿它当参考，真正的判据是像素指纹 + 本轮运行状态。
        """
        cfg = self.cfg
        if not cfg.get("search_on"):
            return
        if cfg.get("search_force"):          # 界面点「重打关键词」时强制走一遍
            cfg["search_force"] = False
            self._search_state = None
            self.log("手动要求重打关键词")
        text = str(cfg.get("search_text") or "").strip()
        box = self._search_roi()
        if not box:
            self.log("没设搜索框位置（请先「框选 搜索框」），跳过输入关键词")
            return
        bx, by = int(cfg.get("search_x", 0) or 0), int(cfg.get("search_y", 0) or 0)
        if bx <= 0 and by <= 0:                     # 没单独取输入点就用框中心偏左
            bx = int(box[0] + (box[2] - box[0]) * 0.35)
            by = int((box[1] + box[3]) / 2)
        cx, cy = int(cfg.get("search_close_x", 1720)), int(cfg.get("search_close_y", 760))

        # ---- 1) 这一轮已经打过同一个词，且框里像素没变 → 直接跳过，一个动作都不做
        st = getattr(self, "_search_state", None)
        if text and st and st.get("text") == text and list(st.get("roi") or []) == list(box):
            d = self._sig_diff(self._box_sig(box), st.get("sig"))
            if d < 6.0:
                self.log("搜索框内容跟上次打完时一致（笔画差异 %.1f%%），跳过打字，直接识别" % d)
                return
            self.log("搜索框内容变了（笔画差异 %.1f%%），重新处理关键词" % d)

        # ---- 2) OCR 参考：已经含关键词就不动它
        cur = self._read_box()
        self.log("搜索框现有文字（参考）：%s" % (cur or "（空）"))
        if text and cfg.get("search_check", True) and cur and kw_in_text(cur, text):
            self.log("关键词已经在框里，跳过打字，直接开始识别")
            self._search_state = {"text": text, "roi": list(box), "sig": self._box_sig(box)}
            return

        # ---- 3) 有残留文字 → 点 × 清干净（点完复查，最多两次）
        kx, ky = int(cfg.get("search_clear_x", 0) or 0), int(cfg.get("search_clear_y", 0) or 0)
        if cur and kx > 0 and ky > 0:
            for i in range(2):
                self.log("点清除× (%d,%d)%s" % (kx, ky, "" if i == 0 else " 再试"))
                click_at(kx, ky)
                self._wait(0.40)
                cur = self._read_box()
                if not cur:
                    self.log("搜索框已清空")
                    break
                self.log("框里还有残留：%s" % cur)
            if cur:
                self.log("× 没清干净，改为退格清 %d 次" % 24)
                click_at(bx, by)
                self._wait(0.25)
                _send_vk(0x08, 24)
                self._wait(0.20)

        self.log("④ 点框内空白 (%d,%d)" % (bx, by))
        click_at(bx, by)
        self._wait(0.40)
        if text:
            self.log("⑤ 输入「%s」" % text)
            _send_text(text)
            self._wait(0.35)
            got = self._read_box()
            self.log("输入后框里读到（参考）：%s" % (got or "（空）"))
        self.log("⑥ 点地图别处 (%d,%d) 收起搜索框" % (cx, cy))
        click_at(cx, cy)
        self._wait(0.55)
        # 收起之后再取指纹：聚焦态和非聚焦态的边框不一样，基线必须取在"稳态"下
        self._search_state = {"text": text, "roi": list(box), "sig": self._box_sig(box)}

    def _run(self):
        start_pos = get_cursor_pos()
        self.log("开始扫描，光标起始 (%d,%d)" % start_pos)
        self.emit("state", text="扫描中")
        title = self.cfg.get("game_title", "Path of Exile")
        self.game_hwnd = focus_game_window(title, log=self.log)
        if not self.game_hwnd:
            self.log("拿不到游戏焦点，先退回，等用户手动点一下游戏")
            self.emit("need_focus", text=("先手动点一下游戏画面，再按 %s" % hk_label("start")))
            self._alive = False
            self.emit("state", text="已停止")
            return
        finished_pass = False
        try:
            self._apply_search()          # 先打关键词，再识别
            if not self._alive:
                return
            if self.cfg.get("sweep"):
                self._run_sweep()
                return
            while self._alive:
                n = self._one_round()
                self.stats["rounds"] += 1
                self.emit("stats", **self.stats)
                if (n == 0 or getattr(self, "_pass_complete", False)) \
                        and not self.cfg.get("continuous", False):
                    # 这一屏已经查完，不连扫 —— 交回给用户看结果
                    finished_pass = True
                    self.emit("done", items=self.items, hits=self.found,
                              icons=self.stats.get("icons", 0), checked=len(self.checked))
                    self.log("本轮核对完毕：识别 %d 个光圈，命中 %d 个"
                             % (self.stats.get("icons", 0), len(self.found)))
                    break
                if getattr(self, "_stop_now", False):
                    # 只有用户主动「停止」才走到这里（命中不再自动收手）
                    finished_pass = True
                    self.emit("done", items=self.items, hits=self.found,
                              icons=self.stats.get("icons", 0), checked=len(self.checked))
                    break
                wait = self.cfg["interval_ms"] if n else self.cfg["idle_ms"]
                t_end = time.time() + wait / 1000.0
                while self._alive and time.time() < t_end:
                    time.sleep(0.05)
        except Exception:
            self.log("主循环异常：\n" + traceback.format_exc())
            self.emit("state", text="异常停止")
        finally:
            self._alive = False
            self.emit("progress", i=0, n=0)
            try:
                # 不再恢复原光标位置（原位常贴屏幕边缘，移回去会把地图拖着走）
                cx, cy = park_cursor_center()
                self.log("光标已归位到画面中央 (%d,%d)" % (cx, cy))
            except Exception:
                pass
            self.emit("state", text="已停止")

    def _drag_segs(self, ddx, ddy, log, tag=""):
        """按 <=700px 一段分段拖动，每段拖完实测画面位移。

        返回 (累计实测位移, 是否撞到边界)。撞边时最后一段被游戏撤销（回弹），
        累计值只算真正走掉的部分，所以调用方不会误以为视野已经前进了。
        """
        segs = max(1, int(round(max(abs(ddx), abs(ddy)) / 700.0)))
        sdx = int(round(ddx / float(segs)))
        sdy = int(round(ddy / float(segs)))
        settle = float(self.cfg.get("sweep_settle_ms", 650)) / 1000.0
        still_thr = float(self.cfg.get("sweep_still", 1.0))
        moved = 0.0
        edge = False
        for k in range(segs):
            if not self._alive:
                break
            before = grab_screen()
            move_cursor(1720, 720, jiggle=False)   # 从屏幕中央起手，绝不靠近边缘
            self._wait(0.15)
            adx, ady = drag_map(sdx, sdy, log=log, alive=lambda: self._alive)
            self._wait(settle)
            after = grab_screen()
            diff = frame_diff(before, after)
            mdx, mdy, _pk = measure_shift(before, after)
            log("拖动%s 第 %d/%d 段（要 %+d,%+d · 实际 %+d,%+d）帧差 %.2f 参考位移 %.0fpx"
                % (tag, k + 1, segs, sdx, sdy, adx, ady, diff, max(abs(mdx), abs(mdy))))
            # 撞边判定只看帧差：画面真的平移过 → 帧差 10~30；地图到边拖不动 → <1。
            # 相位相关在整幅地图上不可靠（固定 HUD、残影 tooltip 会把峰拉回 0），
            # 之前拿它判"没动"，结果每段都被误判撞边、拖一下就被复位 = 原地左右互拖。
            if diff < still_thr:
                edge = True
                log("这一段画面几乎没变（帧差 %.2f）→ 撞到地图边界，停止拖图" % diff)
                self._wait(0.30)
                break
            moved += 1
            self._wait(0.12)
        wx, wy = sdx * (int(round(moved)) if moved else 0), sdy * (int(round(moved)) if moved else 0)
        log("拖动%s 累计约 %+d,%+d px（设定 %+d,%+d）%s"
            % (tag, wx, wy, ddx, ddy, "（撞边界）" if edge else ""))
        return wx, wy, edge

    def _run_sweep(self):
        """自动连扫：扫本屏 → 拖一屏 → 再扫，直到次数用完 / 拖不动 / 用户停。

        每屏结果单独记（swp_screens），因为地图一被拖动，上一屏的坐标就全失效了，
        画面上的标注只能属于当前这一屏，所以每换屏都清空上一屏的标注。
        """
        cfg = self.cfg
        path = str(cfg.get("sweep_path", "line") or "line")
        direction = str(cfg.get("sweep_dir", "right") or "right").lower()
        if direction not in _DIRVEC:
            direction = "right"
        step = int(cfg.get("sweep_step", 2600) or 2600)
        limit = max(1, min(10, int(cfg.get("sweep_max", 10) or 10)))
        run = max(1, int(cfg.get("sweep_run", 3) or 3))
        settle = max(200, int(cfg.get("sweep_settle_ms", 650) or 650)) / 1000.0
        still_thr = float(cfg.get("sweep_still", 1.0) or 1.0)
        still_max = max(1, int(cfg.get("sweep_stop_still", 2) or 2))
        # 斜向没有"行"的概念，蛇形会自动退回单向（日志里说明）
        if path == "snake" and direction not in ORTHO:
            log("方向设成了斜向（%s），蛇形换行没法定义，本次按单向拖" % DIR_CN.get(direction, direction))
            path = "line"

        def vec(d, px):
            return dir_vec(d, px)

        def perpendicular(d, px):
            # 蛇形换行：横向左右拖，纵向就往下走；上下拖就横向换列
            return {"right": (0, px), "left": (0, px),
                    "down": (px, 0), "up": (-px, 0)}.get(d, (0, px))

        log = self.log
        total_drags = 0
        walked_x, walked_y = 0, 0     # 累计真正拖走的位移，收尾按它反向复位
        still_hits = 0
        screens = 0
        done_marks = []          # 全部屏命中的汇总：[(屏号, 名字, x, y)]
        self.sweep_screens = []
        log("连扫开始：路径=%s 方向=%s 单次=%dpx 上限=%d次"
            % ("蛇形" if path == "snake" else "单向", DIR_CN.get(direction, direction),
               step, limit))

        cur = direction
        while self._alive:
            screens += 1
            self.checked, self.items, self.found = [], [], []
            self._pass_complete = False
            self._frame_saved = False        # 每屏都存一张快照（按屏号另存）
            self.emit("state", text="扫描中 · 第 %d 屏" % screens)
            log("──── 第 %d 屏开始 ────" % screens)
            n = self._one_round()
            self.stats["rounds"] += 1
            self.emit("stats", **self.stats)

            hits_now = [(it.get("unit") or "", it["x"], it["y"])
                        for it in self.found if it.get("hit")]
            self.sweep_screens.append({"screen": screens, "hits": hits_now,
                                       "icons": self.stats.get("icons", 0)})
            done_marks += [(screens, u, x, y) for (u, x, y) in hits_now]
            log("第 %d 屏结果：识别 %d 个光圈，命中 %d 个%s"
                % (screens, self.stats.get("icons", 0), len(hits_now),
                   ("（" + "、".join(sorted(set(u for u, _x, _y in hits_now))) + "）") if hits_now else ""))
            self.emit("found", items=self.items, hits=self.found,
                      icons=self.stats.get("icons", 0), checked=len(self.checked), todo=0)

            # 命中即停：这一屏只要找到目标，整轮连扫直接终止，不再往后拖 ——
            # 用户要的是"找到就停并把结果报出来"，不是暂停。
            eff_hits = [it for it in self.found if it.get("hit")]
            if self.cfg.get("stop_on_hit", True) and eff_hits:
                names = {}
                for it in eff_hits:
                    names[it.get("unit") or "?"] = names.get(it.get("unit") or "?", 0) + 1
                log("第 %d 屏命中 %s —— 按「命中即停」终止整轮连扫"
                    % (screens, "、".join("%s×%d" % (k, v) for k, v in names.items())))
                self._hit_stop = True
                break

            if not self._alive or getattr(self, "_stop_now", False):
                break
            if limit and total_drags >= limit:
                log("连扫结束：已拖满设定的 %d 次" % limit)
                break

            # 决定这一步往哪拖
            if path == "snake":
                d = cur if (total_drags % run) < run - 1 or run <= 1 else None
                if d is None:
                    ddx, ddy = perpendicular(cur, step)      # 换行
                    cur = {"right": "left", "left": "right"}.get(cur, cur)
                else:
                    ddx, ddy = vec(d, step)
            else:
                ddx, ddy = vec(direction, step)

            # 拖动前把光标从圈上挪开，免得 tooltip 挡着画面、也免得拖到图标上
            move_cursor(1720, 720, jiggle=False)
            self._wait(0.15)
            total_drags += 1
            # 分小段拖（<=700px/段）：撞到地图边界时游戏会把整段拖拽整段撤销（回弹），
            # 小段拖撞边只损失最后一段，而且每段都能从帧差看出有没有真的移动。
            wx, wy, edge_out = self._drag_segs(ddx, ddy, log, " %d 次" % total_drags)
            walked_x += wx
            walked_y += wy
            if edge_out or (abs(wx) + abs(wy) == 0):
                still_hits += 1
                log("这一下没拖动，疑似到地图边界 %d/%d" % (still_hits, still_max))
                if still_hits >= still_max:
                    log("连扫结束：连续 %d 次拖不动，到边了" % still_hits)
                    break
            else:
                still_hits = 0
            self._wait(0.10)

        # 收尾：单向模式尽量拖回起点。判定看的是"这一趟有没有命中"——
        # 全程没找到 → 复位，视角回原处；只要有命中（不管是不是命中即停）→ 绝不复位，
        # 否则标注全跟着地图漂走，用户找不到刚标出来的那个圈。
        if (self.cfg.get("sweep_return", True) and path != "snake"
                and total_drags > 0 and self._alive
                and not done_marks and not getattr(self, "_hit_stop", False)):
            try:
                for _i in range(total_drags):
                    if abs(walked_x) + abs(walked_y) < 100:
                        break
                    bx, by, _e = self._drag_segs(-walked_x, -walked_y, log, " 复位%d" % (_i + 1))
                    walked_x += bx
                    walked_y += by
                    self._wait(0.20)
                log("已反向拖回起点（回拉约 %+d,%+d）" % (-walked_x, -walked_y))
            except Exception as e:
                log("拖回起点失败：%s" % e)

        # 汇总
        if done_marks:
            summary = {}
            for _s, u, _x, _y in done_marks:
                summary[u] = summary.get(u, 0) + 1
            tail = "；".join("%s ×%d" % (k, v) for k, v in sorted(summary.items()))
            log("连扫汇总：共扫 %d 屏，命中 %d 个 —— %s%s"
                % (screens, len(done_marks), tail,
                   "（命中即停，已停在命中这一屏）" if getattr(self, "_hit_stop", False) else ""))
        else:
            log("连扫汇总：共扫 %d 屏，没有命中目标兵种" % screens)
        self.emit("done", items=self.items, hits=self.found,
                  icons=self.stats.get("icons", 0), checked=len(self.checked),
                  sweep=self.sweep_screens)

    def _one_round(self):
        frame = grab_screen()
        # 本屏快照：每轮扫描只存第一帧（问题就出在这帧上），下一次按开始会先删掉
        if self.cfg.get("keep_last_frame", True) and not getattr(self, "_frame_saved", False):
            try:
                os.makedirs(LOGS_DIR, exist_ok=True)
                p = os.path.join(LOGS_DIR, LAST_FRAME_NAME)
                if os.path.exists(p):
                    os.remove(p)
                frame.save(p)
                self._frame_saved = True
                self.log("本屏快照已存：logs\\%s（%d×%d）" % (LAST_FRAME_NAME, frame.width, frame.height))
            except Exception as e:
                self.log("本屏快照保存失败：%s" % e)
        if self.cfg.get("debug_save_shot"):
            # 诊断用：只存一次这一帧原图，方便比对"程序看到的画面"和"用户看到的画面"
            try:
                os.makedirs(LOGS_DIR, exist_ok=True)
                p = os.path.join(LOGS_DIR, "round_%s.png" % datetime.now().strftime("%H%M%S"))
                frame.save(p)
                self.log("诊断帧已保存：%s（%d×%d）" % (p, frame.width, frame.height))
            except Exception as e:
                self.log("诊断帧保存失败：%s" % e)
            self.cfg["debug_save_shot"] = False
            try:
                save_json(CONFIG_PATH, self.cfg)
            except Exception:
                pass
        if looks_black(frame):
            self.emit("log", text="抓到全黑画面：请把游戏设成无边框窗口 / 窗口化全屏")
            self._wait(1.0)
            return 0
        gray = to_gray_np(frame)
        t0 = time.time()
        cands = filter_inner(find_icons_multi(gray, self.templates, self.cfg["scales"],
                                              self.cfg["threshold"]),
                             self.cfg)
        dt = time.time() - t0
        self.stats["icons"] = len(cands)
        self.emit("log", text="第 %d 轮：识别出 %d 个光圈（%d 个模板，用时 %.1fs），开始逐个核对"
                  % (self.stats["rounds"] + 1, len(cands), len(self.templates), dt))
        if cands:
            # 每个候选的分数/尺度都写日志：漏没漏、差多少分，一眼能看出来（也方便我精调尺度）
            detail = " ".join("%.2f@(%d,%d)s%.2f" % (c["score"], c["x"], c["y"], c.get("scale", 1.0))
                              for c in cands[:12])
            self.emit("log", text="候选明细：" + detail)

        todo = [c for c in cands if not self._is_checked(c["x"], c["y"])]
        todo.sort(key=lambda c: (c["y"] // 120, c["x"]))
        self.emit("found", items=self.items, hits=self.found, icons=len(cands),
                  checked=len(self.checked), todo=len(todo))
        if not todo:
            return 0

        prev_ref = _shift_ref(gray)
        count = 0
        total_todo = len(todo)
        for i, c in enumerate(todo):
            if not self._alive:
                break
            while self._paused and self._alive:
                time.sleep(0.05)
            self.emit("progress", i=i + 1, n=total_todo, icons=len(cands))
            self._probe_one(frame, c)
            self.checked.append((c["x"], c["y"]))
            count += 1

            frame2 = grab_screen()
            if looks_black(frame2):
                continue
            g2 = to_gray_np(frame2)
            dx, dy, pk = estimate_shift(prev_ref, _shift_ref(g2))
            prev_ref = _shift_ref(g2)
            if pk < 0.08 or abs(dx) > 200 or abs(dy) > 200:
                self.log("画面大幅变化 dx=%d dy=%d 峰=%.2f，重新定位" % (dx, dy, pk))
                self.emit("log", text="画面变化较大，重新定位")
                self.checked = []
                break
            if abs(dx) >= 2 or abs(dy) >= 2:
                for c2 in todo[i + 1:]:
                    c2["x"] += dx
                    c2["y"] += dy
                self.checked = [(x + dx, y + dy) for (x, y) in self.checked]
                for it in self.items:
                    it["x"] += dx
                    it["y"] += dy
            frame = frame2

        self.emit("found", items=self.items, hits=self.found, icons=len(cands),
                  checked=len(self.checked), todo=max(0, total_todo - count))
        # 这一屏的圈是否已经全部核完：核完就别再重扫一遍全屏等下一轮，
        # 否则从“最后一个圈读完”到“出结论”要多等一次全屏匹配（用户嫌慢就在这）。
        self._pass_complete = (total_todo > 0 and count == total_todo)
        return count

    def _is_checked(self, x, y, tol=12):
        return any((x - cx) ** 2 + (y - cy) ** 2 <= tol * tol for cx, cy in self.checked)

    def _probe_one(self, frame, cand):
        cfg = self.cfg
        x, y = cand["x"], cand["y"]

        # 复核徽章还在（用模板原尺寸裁一块来比）
        th, tw = self.template.shape if self.template is not None else (0, 0)
        if th:
            # 复核必须用「命中时的那个尺度」——命中多来自 0.92/1.08 档，
            # 拿原尺寸硬比会因尺度差被判死（之前 5 个光圈全被这条挡掉）。
            sc = float(cand.get("scale") or 1.0)
            cth = max(6, int(round(th * sc)))
            ctw = max(6, int(round(tw * sc)))
            tpl_c = self.template if (cth, ctw) == (th, tw) else _resize_tpl(self.template, ctw, cth)
            hh, hw = cth // 2, ctw // 2
            crop = frame.crop((x - hw, y - hh, x - hw + ctw, y - hh + cth)).convert("L")
            if crop.size == (ctw, cth):
                a = np.asarray(crop, dtype=np.float32)
                if a.std() > 1e-6:
                    aa = (a - a.mean()) / (a.std() + 1e-9)
                    tt = (tpl_c - tpl_c.mean()) / (tpl_c.std() + 1e-9)
                    if float((aa * tt).mean()) < 0.45:
                        self.log("复核失败 (%d,%d) 尺度%.2f" % (x, y, sc))
                        return

        x, y = self._align_candidate(frame, cand)

        # 悬停之前必须确认游戏还在前台，否则 tooltip 根本不会弹
        if self.game_hwnd and foreground_hwnd() != self.game_hwnd:
            self.log("游戏掉到后台了，重新置前")
            if not focus_game_window(self.cfg.get("game_title", "Path of Exile"), log=self.log):
                self.emit("need_focus", text=("游戏窗口没拿到焦点，先手动点一下游戏再按 %s" % hk_label("start")))
                self._alive = False
                return

        item = {"x": x, "y": y, "text": "", "hit": False}
        text = ""
        # 模板现在匹配的是「圆盘徽记」，它的中心就是判定基准；实测 tooltip 触发区在
        # 圆盘中心正下方 +45~+65 px（用户实测两端都出提示），所以先直上 +55 一把到位，
        # 不稳再在 ±20 内微调，最后才退回老九宫格兜底 —— 第一个光圈也不该再瞎试半天。
        bias = tuple(cfg.get("hover_bias") or (0, 0))
        offs = []
        if bias != (0, 0):
            offs.append(bias)
        offs += [tuple(o) for o in (cfg.get("hover_offsets") or [])]
        offs += [(0, 55), (0, 45), (0, 65), (0, 50), (0, 60),
                 (13, 55), (-13, 55), (13, 45), (-13, 45),
                 (0, 39), (0, 26), (13, 26), (-13, 26), (26, 26),
                 (0, 75), (0, 85), (0, 13), (26, 0), (-26, 0), (0, -13), (0, 0)]
        seen = set()
        tried = 0
        miss = 0
        # 贴边的光圈：tooltip 是从光标下方向上/下方展开的，靠屏幕底/顶的圈会被裁掉，
        # 试几次读不到就别耗着了（用户要求：试 2~3 次取不到就放弃，并提示自己去看）。
        max_try = max(1, int(cfg.get("hover_try_max", 3) or 3))
        for ox, oy in offs:
            if (ox, oy) in seen:
                continue
            seen.add((ox, oy))
            px, py = x + ox, y + oy
            move_cursor(px, py)
            # 第一次按用户设定等；后面的偏移快试，最后一轮再给足时间
            if tried == 0:
                wait = cfg["settle_ms"] / 1000.0
            elif (ox, oy) == (0, 0):
                wait = 0.85            # 兜底那一把给足时间
            else:
                wait = 0.36
            tried += 1
            self._wait(wait)
            self._wait(cfg["tt_delay_ms"] / 1000.0)
            if not self._alive:
                return
            shot = None
            self.emit("quiet", on=True)
            try:
                self._wait(0.07)          # 给界面线程一点时间把标注收起来
                shot = grab_screen()
            finally:
                self.emit("quiet", on=False)
            if shot is None or looks_black(shot):
                continue
            text, _box = self._read_tooltip(shot, px, py, cfg)
            if text:
                if (ox, oy) != bias:
                    cfg["hover_bias"] = [ox, oy]
                    learned = [o for o in (cfg.get("hover_offsets") or [])
                               if tuple(o) != (ox, oy)]
                    cfg["hover_offsets"] = [[ox, oy]] + learned[:3]
                    try:
                        save_json(CONFIG_PATH, cfg)
                    except OSError:
                        pass
                    self.log("悬停偏移校正为 (%+d,%+d)" % (ox, oy))
                x, y = px, py
                item["x"], item["y"] = x, y
                break
            miss += 1
            if miss >= max_try:
                break
        if not text:
            edge = miss >= max_try
            if edge:
                item["edge"] = True
                item["text"] = "贴边·自看"
                self.stats["edge"] = self.stats.get("edge", 0) + 1
                self.log("贴边读不到提示框 (%d,%d)：已试 %d 次，这个圈自己去看看" % (x, y, miss))
            else:
                self.log("没有提示框 (%d,%d)" % (x, y))
            self.items.append(item)
            self.emit("row", row={"x": x, "y": y, "unit": "", "hit": False,
                                  "text": item.get("text") or "", "edge": edge,
                                  "icons": self.stats.get("icons", 0),
                                  "checked": len(self.checked),
                                  "hitn": len(self.found)})
            self._cleanup_cursor(x, y)
            return

        if self.match_mode == "image" and self.sample_ref is not None:
            # 画面相似度：tooltip 区域直接跟样本比（不靠 OCR 认字）
            sc = self._sample_score(shot, x, y, cfg)
            thr = float(cfg.get("image_threshold", 0.80))
            unit = {"zh": (self.sample_name or "样本"), "en": ""} if sc >= thr else None
            unit_text = "相似度 %.3f / 阈值 %.2f" % (sc, thr)
        else:
            unit_text = extract_units_text(text)
            unit, _alias = match_units(unit_text, self.units)
            if not unit and len(unit_text) < 5:      # OCR 偶尔抽风，同一位置再读一次
                shot2 = None
                self.emit("quiet", on=True)
                try:
                    self._wait(0.05)
                    shot2 = grab_screen()
                finally:
                    self.emit("quiet", on=False)
                if shot2 is not None:
                    t2, _b2 = self._read_tooltip(shot2, x, y, cfg)
                    if t2:
                        u2_text = extract_units_text(t2)
                        u2, _a2 = match_units(u2_text, self.units)
                        if u2:
                            unit, unit_text, text = u2, u2_text, t2
        item["text"] = unit_text
        item["hit"] = bool(unit)
        item["unit"] = (unit.get("zh") or unit.get("en")) if unit else ""
        if unit:
            item["text"] = item["unit"]
            self.stats["hits"] += 1
            self.found.append(dict(item))
            # 一屏之内不"命中即停"：要把识别出的光圈全部核一遍再汇总（第一个就停会漏后面的圈）。
            # 「命中即停」只在连扫层生效——某一屏找到目标就整轮终止，见 _run_sweep。
            self.log("命中 %s (%d,%d)" % (item["unit"], x, y))
            self._beep()
        else:
            self.log("未命中 (%d,%d) 读到=%s" % (x, y, unit_text or "(空)"))
            raw = normalize_text(text)
            self.collect_unknown(unit_text, has_marker=("Recruit" in raw or "招募" in raw))
        self.items.append(item)
        self.emit("row", row={"x": x, "y": y, "unit": item.get("unit", ""),
                              "hit": item["hit"], "text": item["text"],
                              "icons": self.stats.get("icons", 0),
                              "checked": len(self.checked),
                              "hitn": len(self.found)})
        self._cleanup_cursor(x, y)

    def _align_candidate(self, frame, cand):
        return cand["x"], cand["y"]

    def _sample_score(self, shot, x, y, cfg):
        """画面相似度模式：把当前图标下方的 tooltip 区域跟 ④ 的样本比（哨兵口径）。"""
        ref = self.sample_ref
        if ref is None or shot is None:
            return 0.0
        W, H = shot.size
        l = max(0, int(x + cfg.get("tt_dx", -341)))
        t = max(0, int(y + cfg.get("tt_dy", 72)))
        r = min(W, l + int(cfg.get("tt_w", 730)))
        b = min(H, t + int(cfg.get("tt_h", 262)))
        if r - l < 40 or b - t < 40:
            return 0.0
        cur = to_gray_np(shot.crop((l, t, r, b)))
        if cur.shape != ref.shape:
            cur = to_gray_np(Image.fromarray(cur.astype(np.uint8)).resize(ref.shape[::-1]))
        try:
            return float(compare_arrays(ref, cur))
        except Exception:
            return 0.0

    def _read_tooltip(self, shot, x, y, cfg):
        """在图标下方那块宽裕区域里找提示框；认“招募 / Recruits”这几个字，
        并且用 OCR 词坐标校验提示框确实挂在这个图标下面（防止读到上一个图标残留的框）。"""
        W, H = shot.size
        tries_box = [
            (cfg["tt_dx"], cfg["tt_dy"], cfg["tt_w"], cfg["tt_h"] + 120),
            (cfg["tt_dx"] - 50, cfg["tt_dy"] - 45, cfg["tt_w"] + 100, cfg["tt_h"] + 240),
        ]
        for dx, dy, w, h in tries_box:
            box = (max(0, x + dx), max(0, y + dy),
                   min(W, x + dx + w), min(H, y + dy + h))
            if box[2] - box[0] < 120 or box[3] - box[1] < 80:
                continue
            try:
                t, words = self.ocr.recognize_ex(shot.crop(box))
            except Exception:
                continue
            if not t:
                continue
            raw = normalize_text(t).lower()
            if not ("招募" in t or "recruit" in raw):
                continue
            if not self._tooltip_belongs(words, box, x, y, cfg):
                self.log("提示框位置对不上（可能是残留），跳过")
                continue
            return t, box
        return "", None

    def _tooltip_belongs(self, words, box, x, y, cfg):
        """用“招募前哨 / Recruits”这行字的坐标判断这个框是不是挂在当前图标上。"""
        if not words:
            return True                      # 拿不到坐标就不拦
        bx, by = box[0], box[1]
        for t, wx, wy, ww, wh in words:
            s = normalize_text(t or "").lower()
            if ("招募" in s) or ("recruit" in s):
                cx = bx + wx + ww / 2.0
                cy = by + wy + wh / 2.0
                if abs(cx - x) <= 240 and -40 <= (cy - y) <= 320:
                    return True
        return False

    def collect_unknown(self, text, has_marker=False):
        """读到「招募: xxx」但没命中词库时，把名字记到独立的 units_suspect.json。
        绝不写回 units.json —— OCR 认错的字（例：「蝮虫它部落」）不能污染官方词库，
        由用户核对后再决定要不要加进自定义库。"""
        t = (text or "").strip()
        if not has_marker or len(t) < 2 or len(t) > 14:
            return
        if "招募" in t or "前哨" in t or "Recruit" in t:
            return
        if not re.fullmatch(r"[%sA-Za-z' \-]+" % CJK, t):
            return
        flat = squash(t)
        for u in self.units:
            if squash(u.get("zh")) == flat or squash(u.get("en")) == flat:
                return
            # 和已有词长得太像，多半是 OCR 认错了一个字，不要收进来
            for alias in (u.get("zh"), u.get("en")):
                a = squash(alias or "")
                if len(a) >= 3 and difflib.SequenceMatcher(None, a, flat).ratio() >= 0.62:
                    return
        try:
            sus = load_json(SUSPECT_PATH, {"items": []})
            items = sus.get("items") or []
            if any((it.get("zh") or "") == t for it in items):
                return
            items.append({"zh": t, "seen": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "note": "OCR 读到但不在词库，核对后决定是否加进自定义库"})
            save_json(SUSPECT_PATH, {"_说明": "疑似兵种名（OCR 读到的、词库没有的），不参与匹配", "items": items})
        except Exception as e:
            self.log("疑似库写入失败：%s" % e)
            return
        self.log("疑似新名记入 units_suspect.json：%s（未参与匹配）" % t)

    def _cleanup_cursor(self, x, y):
        """读完一个圈之后收尾。

        原来这里会把光标往右下挪 (x+260, y+220)「让提示框消失」—— 这一步有两个坑：
        ① 圈靠右上/右下时这 260/220 直接顶到屏幕边缘，光标被夹在边界上乱跳；
        ② 万一某次左键抬起事件丢了，游戏还认为左键按着，光标一动整幅地图就跟着被拖走。
        其实提示框是跟鼠标走的，光标一旦移开就自动消失，根本不需要专门挪一下；
        读提示时也已经按位置校验过归属（残留会报"位置对不上，跳过"）。

        现在改成：先问系统「左键现在到底是不是按着的」，只有真按着才补发抬起。
        之前是无条件补发一条 LEFTUP —— 没有 DOWN 只有 UP，PoE2 把它当成一次点击，
        光标又正好停在刚悬停的那个光圈上（兵营/城堡节点），于是弹出该节点的面板，
        把后续圈全顶掉。正常情况这里一条鼠标事件都不该发。
        """
        try:
            if ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000:   # VK_LBUTTON 仍按着
                _send_left_button(False)
                self.log("收尾：检测到左键还按着，补发一次抬起")
        except Exception:
            pass
        self._wait(0.25)

    def _beep(self):
        if not self.cfg.get("sound"):
            return
        try:
            import winsound
            winsound.Beep(880, 80)
            winsound.Beep(1320, 100)
        except Exception:
            pass


UNITS_NOTE = ("兵种词表。两个库：src=official 为官方库（poe2db / 拆包表预置）；"
              "src=custom 为你自己的文字库（可以不是兵种）。匹配时两库合并。"
              "zh=游戏内显示名；en=英文；family=族别；on=是否参与匹配。")


def normalize_units(units):
    """给每条补 src（官方/自定义），并统一类型。老文件里 family=自定义/未确认、note=手动添加 的算自定义库。"""
    for u in units:
        if not isinstance(u, dict):
            continue
        u["zh"] = (u.get("zh") or "").strip()
        u["en"] = (u.get("en") or "").strip()
        u["family"] = u.get("family") or ""
        u["on"] = bool(u.get("on", True))
        if "src" not in u:
            fam = u.get("family") or ""
            note = u.get("note") or ""
            u["src"] = "custom" if (fam in ("自定义", "未确认") or "手动" in note) else "official"
    return units



def save_units(units):
    save_json(UNITS_PATH, {"_说明": UNITS_NOTE, "units": units, "blacklist": []})


def apply_checklist(units, rows_in):
    """按导入文件「原样恢复」清单。返回 (打开条数, 新增条目数, 认不出的条数)。

    语义是整份还原，不是合并：先把所有条目置为未勾选，再照文件逐条打开。
    文件里的条目按 zh（简繁不敏感）匹配现有词表；zh 对不上再按 en 匹配；
    两个都对不上且 zh 有值，就当自定义文字补进来（名字照样能参与匹配）。"""
    for u in units:
        u["on"] = False
    idx_zh, idx_en = {}, {}
    for u in units:
        k = squash(u.get("zh"))
        if k and k not in idx_zh:
            idx_zh[k] = u
        e = str(u.get("en") or "").strip().lower()
        if e and e not in idx_en:
            idx_en[e] = u
    on_n = add_n = miss = 0
    for r in (rows_in or []):
        if not isinstance(r, dict):
            miss += 1
            continue
        zh = str(r.get("zh") or r.get("name") or r.get("text") or "").strip()
        en = str(r.get("en") or "").strip()
        src = str(r.get("src") or "")
        want = bool(r.get("on", True))
        hit = idx_zh.get(squash(zh)) if zh else None
        if hit is None and en:
            hit = idx_en.get(en.lower())
        if hit is not None:
            hit["on"] = want
            if want:
                on_n += 1
            if en and not hit.get("en"):
                hit["en"] = en
            if zh and not (hit.get("zh") or "").strip():
                hit["zh"] = zh
            continue
        if not zh:
            miss += 1
            continue
        fam = str(r.get("family") or ("自定义" if src == "custom" else "官方库没有·按文字"))
        units.append({"zh": zh, "en": en, "family": fam, "on": want,
                      "note": str(r.get("note") or "导入"), "src": "custom"})
        idx_zh[squash(zh)] = units[-1]
        add_n += 1
        if want:
            on_n += 1
    return on_n, add_n, miss


# ---------------------------------------------------------------- UI
def build_ui(cfg, engine, q, on_quit):
    import customtkinter as ctk
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")
    hk_refresh(cfg)   # 先按 config 校准热键名，否则按钮上仍是写死的 F7/F8/F9 默认值

    root = ctk.CTk()
    root.title("%s  v%s" % (APP_NAME, APP_VER))
    # 程序图标：标题栏小图、任务栏、Alt+Tab 全走 assets\app.ico（内含 16/24/32 加粗简化档）
    try:
        root.iconbitmap(APP_ICO)
    except Exception:
        try:
            root.iconphoto(True, tk.PhotoImage(file=APP_UI_PNG))
        except Exception:
            pass
    # 宽度锁在窄窗范围：读上次的尺寸但夹在 600~700，别让内容把窗口撑宽
    try:
        _ww, _hh = [int(v) for v in (cfg.get("window") or "660x660").lower().split("x")]
    except Exception:
        _ww, _hh = 660, 660
    _ww = max(600, min(680, _ww))
    _hh = max(520, min(1100, _hh))
    root.geometry("%dx%d" % (_ww, _hh))

    def clamp_to_screen():
        """窗口跑到屏幕外时（记忆位置与 DPI 缩放不符、或手动摆出去了）拉回可见区。
        否则 deiconify 之后窗口确实"显示了"，但人眼看不到，按 F6 也唤不出来。"""
        try:
            _sw2 = int(_user32.GetSystemMetrics(0))
            _sh2 = int(_user32.GetSystemMetrics(1))
            root.update_idletasks()
            w, h = root.winfo_width(), root.winfo_height()
            x, y = root.winfo_x(), root.winfo_y()
            nx, ny = x, y
            if _sw2 and w > 0 and (x < 0 or x > _sw2 - 120 or x + w > _sw2 + 8):
                nx = max(0, _sw2 - w - 20)
            if _sh2 and h > 0 and (y < 0 or y + h > _sh2 + 8):
                ny = max(0, _sh2 - h - 20)
            if (nx, ny) != (x, y):
                root.geometry("+%d+%d" % (nx, ny))
                return True
        except Exception:
            pass
        return False
    root.minsize(600, 520)
    root.maxsize(700, 1150)
    # 位置：记住上次的位置；但绝不落在屏幕左半边——默认贴右手边
    try:
        _sw = int(_user32.GetSystemMetrics(0))
        _sh = int(_user32.GetSystemMetrics(1))
    except Exception:
        _sw, _sh = 0, 0
    try:
        _sc = float(ctk.ScalingTracker.get_window_scaling(root)) or 1.0
    except Exception:
        _sc = 1.0
    _px = _py = None
    _pos = cfg.get("window_pos")
    if _pos:
        try:
            _px, _py = [int(v) for v in str(_pos).split(",")]
        except Exception:
            _px = _py = None
    if _px is None or _py is None or (_sw and _px < _sw * 0.5 - 120) \
            or (_sw and (_px > _sw - 160 or _px + _ww * _sc > _sw + 20)) \
            or (_sh and (_py < -20 or _py > _sh - 200)):
        # 没记忆过 / 记忆位置跑到左半边 → 放到屏幕右侧、垂直偏上
        if _sw:
            _px = max(0, _sw - int(round(_ww * _sc)) - 40)
            _py = min(max(60, int(_sh * 0.12)), max(60, _sh - int(round(_hh * _sc)) - 60)) if _sh else 120
        else:
            _px, _py = 1200, 120
    root.geometry("+%d+%d" % (_px, _py))
    clamp_to_screen()          # 记忆位置若落到屏外（DPI 缩放换算不一致时会），先拉回来
    root.configure(fg_color=BG)

    state = {"overlay": None, "picker": None}

    # ---------------- 头部
    head = ctk.CTkFrame(root, fg_color=BG, corner_radius=0)
    head.pack(fill="x", padx=16, pady=(10, 2))
    try:
        _head_img = ctk.CTkImage(light_image=Image.open(APP_UI_PNG),
                                 dark_image=Image.open(APP_UI_PNG), size=(26, 26))
    except Exception:
        _head_img = None
    ctk.CTkLabel(head, text=" 舆图兵营侦察", font=("Microsoft YaHei UI", 19, "bold"),
                 image=_head_img, compound="left",
                 text_color=GOLD).pack(side="left")

    lbl_status = ctk.CTkLabel(head, text="空闲", font=FONT_SMALL, text_color=TEXT_DIM)
    lbl_status.pack(side="right", pady=(6, 0))

    # 置顶开关：挑兵种/没开始时窗口浮在游戏上面，开扫后自动躲后台
    var_top = ctk.BooleanVar(value=bool(cfg.get("topmost", True)))

    def apply_topmost():
        try:
            root.attributes("-topmost", bool(var_top.get()))
        except Exception:
            pass

    def on_topmost():
        cfg["topmost"] = bool(var_top.get())
        save_json(CONFIG_PATH, cfg)
        apply_topmost()

    ctk.CTkSwitch(head, text="置顶", variable=var_top, font=FONT_SMALL, width=88,
                  progress_color=GOLD, text_color=TEXT_DIM,
                  command=on_topmost).pack(side="right", padx=(0, 14))

    # ---------------- 顶部标签栏：居左的分段标签（自绘，比 CTkTabview 好看且可控）
    tabbar = ctk.CTkFrame(root, fg_color=BG, corner_radius=0)
    tabbar.pack(fill="x", padx=12, pady=(0, 2))

    holder = ctk.CTkFrame(root, fg_color=BG, corner_radius=0)
    holder.pack(fill="both", expand=True, padx=10, pady=(0, 8))

    page_run = ctk.CTkFrame(holder, fg_color=BG, corner_radius=0)
    page_set = ctk.CTkFrame(holder, fg_color=BG, corner_radius=0)
    page_click = ctk.CTkFrame(holder, fg_color=BG, corner_radius=0)   # 连点页（模块按需创建）

    body = ctk.CTkScrollableFrame(page_run, fg_color=BG, corner_radius=0)
    body.pack(fill="both", expand=True)

    setbody = ctk.CTkScrollableFrame(page_set, fg_color=BG, corner_radius=0)
    setbody.pack(fill="both", expand=True)

    # ---------------- 网格连点页（照《像素哨兵》的做法：独立模块 quickgrid_page.py，
    # 配置写自己的 clicker_config.json；离开页面=立即关掉面板，线程、监听、令牌全部失效）
    clicker = {"panel": None, "page": None, "closing": False}

    def clicker_close():
        """关页 = 连点彻底失效：先撤令牌（root._clicker_panel=None），再停线程撤监听，最后销毁控件。"""
        if clicker["closing"]:
            return
        clicker["closing"] = True
        try:
            p = clicker["panel"]
            clicker["panel"] = None
            try:
                root._clicker_panel = None       # 令牌先失效，残留线程再也发不出点击
            except Exception:
                pass
            if p is not None:
                try:
                    p.shutdown()
                except Exception:
                    LOG("关闭连点页失败（已忽略）")
            w = clicker["page"]
            clicker["page"] = None
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
        finally:
            clicker["closing"] = False

    def clicker_open():
        if clicker["panel"] is not None:
            return
        try:
            from quickgrid_page import GridClickerPanel
        except Exception as ex:
            LOG("连点模块加载失败：%s" % ex)
            return
        pal = {"BG": BG, "CARD": CARD, "CARD2": CARD2, "BORDER": BORDER,
               "BORDER_HI": BORDER_HI, "RED": RED, "RED_HOVER": RED_HOVER,
               "GOLD": GOLD, "GOLD_DIM": BORDER_HI, "TEXT": TEXT, "TEXT_DIM": TEXT_DIM,
               "GREEN": GREEN, "ORANGE": ORANGE, "HOVER": HOVER, "BAR": BAR,
               "INPUT": CARD2, "CANVAS_BG": BAR}
        try:
            pg = ctk.CTkFrame(page_click, fg_color=BG, corner_radius=0)
            pg.pack(fill="both", expand=True)
            clicker["page"] = pg
            clicker["panel"] = GridClickerPanel(
                pg, host=root, tr=lambda s: s,
                config_path=os.path.join(BASE_DIR, "clicker_config.json"),
                palette=pal, on_close=lambda: set_tab("运行"))
            root._clicker_panel = clicker["panel"]
            LOG("连点页已打开")
        except Exception as ex:
            LOG("打开连点页失败：%s" % ex)
            clicker_close()

    # 连点页要读主窗口的置顶开关和热键名（它自己挑停止键时避开我们这几个）
    try:
        root.var_top = var_top
        _hk = cfg.get("hotkeys") or {}
        root.hotkey_start = str(_hk.get("start") or "")
        root.hotkey_stop = str(_hk.get("stop") or "")
        root.hotkey_show = str(_hk.get("show") or "")
    except Exception:
        pass

    TAB_PAGES = {"运行": page_run, "更多设置": page_set, "连点": page_click}
    TAB_BTN = {}
    TAB_BAR = {}

    def set_tab(name):
        name = name if name in TAB_PAGES else "运行"
        try:
            LOG("切换标签 → %s" % name)
        except Exception:
            pass
        for n, pg in TAB_PAGES.items():
            if n == name:
                pg.pack(fill="both", expand=True)
            else:
                pg.pack_forget()
        if name == "连点":
            clicker_open()
        else:
            clicker_close()
        for n, b in TAB_BTN.items():
            on = (n == name)
            try:
                b.configure(text_color=GOLD if on else TEXT_DIM,
                            font=("Microsoft YaHei UI", 15, "bold") if on else ("Microsoft YaHei UI", 14))
            except Exception:
                pass
            try:
                TAB_BAR[n].configure(fg_color=GOLD if on else BG)
            except Exception:
                pass

    def _mk_tab(name, label):
        box = ctk.CTkFrame(tabbar, fg_color="transparent", width=112, height=34)
        box.pack(side="left", padx=(0, 2))
        box.pack_propagate(False)
        b = ctk.CTkButton(box, text=label, height=28, corner_radius=8,
                          fg_color="transparent", hover_color=CARD,
                          text_color=TEXT_DIM, font=("Microsoft YaHei UI", 14),
                          border_width=0, command=lambda: set_tab(name))
        b.pack(fill="x", padx=2, pady=(0, 3))
        bar = ctk.CTkFrame(box, fg_color=BG, height=3, corner_radius=2)
        bar.pack(fill="x", padx=18)
        TAB_BTN[name] = b
        TAB_BAR[name] = bar

    _mk_tab("运行", "运行")
    _mk_tab("更多设置", "更多设置")
    _mk_tab("连点", "连点")
    set_tab("运行")
    if START_TAB != "运行":
        # 等布局算完再切页，否则滚动区初值算错、首屏会被裁掉一截
        root.after(120, lambda: set_tab(START_TAB))

    def card(title, sub=None, head=None):
        c = ctk.CTkFrame(body, fg_color=CARD, corner_radius=12)
        c.pack(fill="x", pady=(6, 0))
        h = ctk.CTkFrame(c, fg_color="transparent")
        h.pack(fill="x", padx=16, pady=(10, 2))
        ctk.CTkLabel(h, text=title, font=FONT_SECTION, text_color=TEXT, anchor="w").pack(side="left")
        if sub:
            ctk.CTkLabel(h, text="  " + sub, font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
        if head:                      # 让调用方往标题行右侧挂按钮（批量操作之类，离列表越远越不会误点）
            try:
                head(h)
            except Exception:
                pass
        return c

    def row(parent, pady=4):
        f = ctk.CTkFrame(parent, fg_color="transparent")
        f.pack(fill="x", padx=16, pady=pady)
        return f

    def fcard(title, sub="", open_=False, on_toggle=None):
        """可折叠卡片：默认收起，点标题右侧按钮展开（日志/参数这类不常看的东西）。"""
        c = ctk.CTkFrame(body, fg_color=CARD, corner_radius=10, border_width=1, border_color=BORDER)
        c.pack(fill="x", pady=(6, 0))
        h = ctk.CTkFrame(c, fg_color="transparent")
        h.pack(fill="x", padx=16, pady=(8, 8))
        ctk.CTkLabel(h, text=title, font=FONT_SECTION, text_color=TEXT, anchor="w").pack(side="left")
        if sub:
            ctk.CTkLabel(h, text="  " + sub, font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
        inner = ctk.CTkFrame(c, fg_color="transparent")
        st = {"open": bool(open_), "body": inner}

        def toggle():
            st["open"] = not st["open"]
            if st["open"]:
                inner.pack(fill="x", pady=(0, 6))
                btn.configure(text="收起 ▴")
            else:
                inner.pack_forget()
                btn.configure(text="展开 ▾")
            if on_toggle:
                try:
                    on_toggle(st["open"])
                except Exception:
                    pass

        btn = ctk.CTkButton(h, text="收起 ▴" if st["open"] else "展开 ▾", width=70, height=24,
                            font=FONT_SMALL, fg_color="transparent", hover_color=HOVER,
                            border_width=1, border_color=BORDER, text_color=TEXT_DIM,
                            command=toggle)
        btn.pack(side="right")
        if st["open"]:
            inner.pack(fill="x", pady=(0, 6))
        return c, inner, toggle

    # ---------------- ① 运行
    c1 = card("① 运行", "开始后在游戏画面上直接标注")
    r = row(c1, (6, 2))
    btn_start = ctk.CTkButton(r, text=("开始 " + hk_label("start")), width=112, height=44, font=FONT_BTN,
                              fg_color=GOLD, hover_color="#E8B95A", text_color="#1A1208")
    btn_start.pack(side="left")
    btn_pause = ctk.CTkButton(r, text=("暂停 " + hk_label("pause")), width=104, height=44, font=FONT_BTN,
                              fg_color=CARD2, hover_color=HOVER, border_width=1,
                              border_color=BORDER_HI, text_color=TEXT)
    btn_pause.pack(side="left", padx=8)
    btn_stop = ctk.CTkButton(r, text=("停止 " + hk_label("stop")), width=112, height=44, font=FONT_BTN,
                             fg_color=RED, hover_color=RED_HOVER, text_color="#fff")
    btn_stop.pack(side="left")
    lbl_prog = ctk.CTkLabel(r, text="", font=FONT_MONO, text_color=GOLD_DIM)
    lbl_prog.pack(side="right")

    # 本轮结果：一行大字结论 + 命中列表（点一下把光标移过去，不用记坐标）
    res_box = ctk.CTkFrame(c1, fg_color="#181312", corner_radius=8, height=128)
    res_box.pack(fill="x", padx=16, pady=(2, 6))
    res_box.pack_propagate(False)
    lbl_found = ctk.CTkLabel(res_box, text="—", font=("Microsoft YaHei UI", 15, "bold"),
                             text_color=GOLD_DIM, anchor="w")
    lbl_found.pack(fill="x", padx=10, pady=(4, 0))
    res_list = ctk.CTkFrame(res_box, fg_color="transparent")
    res_list.pack(fill="both", expand=True)
    ctk.CTkLabel(res_list, text="（还没扫过）", font=FONT_SMALL, text_color="#6E655E",
                 anchor="w").pack(fill="x", padx=10, pady=2)

    def jump_to(x, y):
        if engine._alive:
            add_log(("扫描中不跳转，先按 %s 停" % hk_label("stop")))
            return
        set_cursor_pos(int(x), int(y))
        add_log("光标已移到该处")

    def fill_results(hits):
        for w in res_list.winfo_children():
            w.destroy()
        if not hits:
            ctk.CTkLabel(res_list, text="（本轮没有命中）", font=FONT_SMALL,
                         text_color="#6E655E", anchor="w").pack(fill="x", padx=10, pady=2)
            return
        grid = ctk.CTkFrame(res_list, fg_color="transparent")
        grid.pack(fill="both", expand=True, padx=4, pady=2)
        grid.grid_columnconfigure(0, weight=1, uniform="hit")
        grid.grid_columnconfigure(1, weight=1, uniform="hit")
        for i, it in enumerate(hits[:8]):
            name = it.get("unit") or it.get("text") or "?"
            ctk.CTkButton(grid, text=name, height=26, corner_radius=13,
                          font=("Microsoft YaHei UI", 12), fg_color="#2E2318",
                          hover_color="#3E3018", text_color=GOLD, anchor="w",
                          command=lambda xx=it["x"], yy=it["y"]: jump_to(xx, yy)
                          ).grid(row=i // 2, column=i % 2, padx=3, pady=2, sticky="ew")
        if len(hits) > 8:
            ctk.CTkLabel(res_list, text="…另有 %d 处（画面上都标了）" % (len(hits) - 8),
                         font=FONT_SMALL, text_color="#6E655E", anchor="w").pack(fill="x", padx=10)

    r = row(c1, (0, 4))
    var_overlay = ctk.BooleanVar(value=bool(cfg.get("overlay", True)))

    def on_opt_change():
        """任何开关/数值一动就立刻存盘，重启后保持上次的选择。"""
        try:
            apply_cfg()
        except Exception:
            pass
        ov = state["overlay"]
        if ov:
            ov.set_enabled(bool(var_overlay.get()))

    ctk.CTkSwitch(r, text="画面标注", variable=var_overlay, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM,
                  command=on_opt_change).pack(side="left")
    var_sound = ctk.BooleanVar(value=cfg.get("sound", True))
    ctk.CTkSwitch(r, text="提示音", variable=var_sound, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM,
                  command=on_opt_change).pack(side="left", padx=14)
    var_markall = ctk.BooleanVar(value=cfg.get("mark_all", True))
    ctk.CTkSwitch(r, text="灰点标记", variable=var_markall, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM,
                  command=on_opt_change).pack(side="left")
    var_cont = ctk.BooleanVar(value=cfg.get("continuous", False))
    ctk.CTkSwitch(r, text="一直扫", variable=var_cont, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM,
                  command=on_opt_change).pack(side="left", padx=14)
    e_font = ctk.CTkEntry(r, width=44, justify="center")
    e_font.insert(0, str(cfg.get("marker_font", 16)))
    e_font.pack(side="left", padx=(6, 0))
    e_font.bind("<KeyRelease>", lambda e: on_opt_change())

    # ---------------- ② 目标兵种（搜索 + 下拉点选 + 已选标签）
    def _bulk_btns(h):
        """「清空已选 / 只看已确认 / 全部选中」挂在标题行右侧：
        原先它们紧贴已选列表上沿，点最上排词条特别容易误触。"""
        ctk.CTkButton(h, text="清空已选", width=80, height=26, font=FONT_SMALL, fg_color="transparent",
                      hover_color=HOVER, border_width=1, border_color=BORDER, text_color=TEXT_DIM,
                      command=lambda: set_all(False, include_custom=True)).pack(side="right", padx=(4, 0))
        ctk.CTkButton(h, text="只看已确认", width=96, height=26, font=FONT_SMALL, fg_color="transparent",
                      hover_color=HOVER, border_width=1, border_color=GOLD_DIM, text_color=TEXT,
                      command=lambda: set_all(True, confirmed_only=True)).pack(side="right", padx=(4, 0))
        ctk.CTkButton(h, text="全部选中", width=84, height=26, font=FONT_SMALL, fg_color="transparent",
                      hover_color=HOVER, border_width=1, border_color=BORDER_HI, text_color=TEXT,
                      command=lambda: set_all(True)).pack(side="right")

    c2 = card("② 目标兵种", head=_bulk_btns)
    ctk.CTkLabel(c2, text="「添加兵种」打关键字 → 点 ▼ 从官方库点选；「自定义文字」＝你自己的词，两库合并参与匹配",
                 font=FONT_SMALL, text_color=TEXT_DIM, anchor="w", justify="left",
                 wraplength=576).pack(fill="x", padx=16, pady=(2, 2))

    # 匹配方式：只认 tooltip 里读出来的兵种名（画面相似度那套按用户要求整块去掉）
    cfg["match_mode"] = "text"
    engine.match_mode = "text"

    # 两行统一排版：说明列定宽 + 输入框定宽 + 右侧按钮定宽，保证上下两行左右对齐
    LBL_W, IN_W, BTN_W = 84, 392, 88

    def field_row(label, placeholder, btn_text, btn_cmd, pady):
        r = row(c2, pady)
        ctk.CTkLabel(r, text=label, width=LBL_W, font=FONT_SECTION, text_color=TEXT,
                     anchor="w").pack(side="left")
        # 不用 textvariable：CTkEntry 一旦绑 StringVar，placeholder 逻辑就失效
        e = ctk.CTkEntry(r, height=38, width=IN_W,
                         placeholder_text=placeholder, font=FONT_LABEL)
        e.pack(side="left", padx=(0, 8))
        b = ctk.CTkButton(r, text=btn_text, width=BTN_W, height=34, font=FONT_LABEL,
                          fg_color=CARD2, hover_color=HOVER, border_width=1,
                          border_color=GOLD, text_color=GOLD, command=btn_cmd)
        b.pack(side="left")
        return e, b

    # 添加兵种：只能从库里点选（想加新词请用下面的「自定义文字」）
    e_add, btn_drop = field_row("添加兵种", "输入关键字，点 ▼ 展开", "▼", None, (6, 2))

    # 自定义文字：不一定兵种，随便一段文字都行，加入后和官方兵种一起参与匹配
    e_txt, btn_join = field_row("自定义文字", "任意文字（可以不是兵种）",
                                "＋ 加入", lambda: add_custom(e_txt.get()), (2, 2))

    # 已选：只剩标题 + 计数（清空/只看已确认/全部选中 已挪到卡片标题行右侧）
    r_sel = row(c2, (8, 2))
    ctk.CTkLabel(r_sel, text="已选", font=FONT_SMALL, text_color=GOLD_DIM).pack(side="left", padx=(0, 8))
    lbl_count = ctk.CTkLabel(r_sel, text="", font=FONT_SMALL, text_color=GOLD_DIM)
    lbl_count.pack(side="left")

    picked_wrap = ctk.CTkFrame(c2, fg_color="#141010", corner_radius=8, height=180)
    picked_wrap.pack(fill="x", padx=16, pady=(0, 10))
    picked_wrap.pack_propagate(False)
    picked_box = ctk.CTkScrollableFrame(picked_wrap, fg_color="transparent", height=180)
    picked_box.pack(fill="both", expand=True)

    def unit_label(u):
        zh = u.get("zh") or ("(%s 繁体待补)" % (u.get("en") or "?"))
        fam = u.get("family") or "其他"
        return zh, fam

    def filtered(kw=""):
        # 搜索框简繁通吃：「恶魔」要能搜到「石像惡魔」，所以两边都过一遍 squash（去空格＋繁转简）
        kw_n = squash(kw or "")
        out = []
        for u in engine.units:
            zh, fam = unit_label(u)
            hay = "%s %s %s" % (zh, u.get("en") or "", fam)
            if kw_n and kw_n not in squash(hay):
                continue
            out.append(u)
        return out

    def _sync_picked_scroll():
        """列表重排后：内容放得下就把右侧滚动条收起来、视图回顶部；
        放不下才显示滚动条。否则清空后滚动条还挂着，新内容得手动上滚才看得见。"""
        try:
            cv = picked_box._parent_canvas
            sb = picked_box._scrollbar
            cv.update_idletasks()
            bbox = cv.bbox("all")
            content_h = (bbox[3] - bbox[1]) if bbox else 0
            need = content_h > cv.winfo_height() + 2
            if need:
                cv.configure(scrollregion=(0, 0, bbox[2], bbox[3]))
                sb.grid()                      # 放不下：显示滚动条
            else:
                sb.grid_remove()               # 放得下：收掉滚动条
                cv.yview_moveto(0.0)
                cv.configure(scrollregion=(0, 0, max(bbox[2], 1) if bbox else 1,
                                           max(content_h, 1)))
        except Exception:
            pass

    def fill_picked():
        for w in picked_box.winfo_children():
            w.destroy()
        picked = [u for u in engine.units if u.get("on", True)]
        if not picked:
            ctk.CTkLabel(picked_box, text="（空 —— 上面下拉里点选兵种，或用「自定义文字」加入）",
                         font=FONT_SMALL, text_color="#6E655E", anchor="w").pack(fill="x", padx=10, pady=10)
            try:
                picked_box._parent_canvas.yview_moveto(0.0)
            except Exception:
                pass
            root.after(60, _sync_picked_scroll)
            return
        grid = ctk.CTkFrame(picked_box, fg_color="transparent")
        grid.pack(fill="both", expand=True, padx=6, pady=4)
        grid.grid_columnconfigure(0, weight=1, uniform="chip")
        grid.grid_columnconfigure(1, weight=1, uniform="chip")
        for i, u in enumerate(picked):
            zh, fam = unit_label(u)
            custom = (u.get("src") == "custom")
            chip = ctk.CTkFrame(grid, fg_color=("#16241F" if custom else "#241D19"),
                                corner_radius=13, height=28)
            chip.grid(row=i // 2, column=i % 2, padx=3, pady=2, sticky="ew")
            chip.pack_propagate(False)
            ctk.CTkButton(chip, text="×", width=18, height=18, corner_radius=9,
                          font=("Microsoft YaHei UI", 11), fg_color="transparent",
                          hover_color="#5A2A24", text_color="#B98279",
                          command=lambda uu=u: unpick_unit(uu)).pack(side="left", padx=(7, 2))
            ctk.CTkLabel(chip, text=("文 · " if custom else "") + zh,
                         font=("Microsoft YaHei UI", 12),
                         text_color=("#8FD3C6" if custom else TEXT),
                         anchor="w").pack(side="left", padx=(2, 6))
        # 内容变了：回到顶部并按需取舍滚动条（否则残留滚动位置压住新内容和最上面几行）
        try:
            picked_box._parent_canvas.yview_moveto(0.0)
        except Exception:
            pass
        root.after(60, _sync_picked_scroll)

    # ---- 候选下拉：弹出窗体（做装工具那种），输入即筛、点箭头展开、点一下勾选
    pop = {"win": None, "lb": None, "items": [], "lock": False}

    def _pop_close():
        w = pop["win"]
        pop["win"] = None
        pop["lb"] = None
        pop["items"] = []
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def _pop_watch():
        """弹层显示期间盯着鼠标：鼠标离开「输入框 + ▼ + 弹层」这块，且前台已经换成别的程序，
        就自动收起 —— 像系统下拉一样，点别处就关，绝不赖在别人窗口上面。"""
        if pop["win"] is None:
            return
        try:
            _user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            px, py = root.winfo_pointerxy()
            inside = False
            for wd in (e_add, btn_drop, pop["win"]):
                if wd is None:
                    continue
                try:
                    x1, y1 = wd.winfo_rootx(), wd.winfo_rooty()
                    if (x1 - 3 <= px <= x1 + wd.winfo_width() + 3
                            and y1 - 3 <= py <= y1 + wd.winfo_height() + 3):
                        inside = True
                        break
                except Exception:
                    pass
            if not inside:
                try:
                    fg = _user32.GetForegroundWindow()
                    pid = ctypes.c_ulong(0)
                    _user32.GetWindowThreadProcessId(ctypes.c_void_p(fg), ctypes.byref(pid))
                    same = (pid.value == os.getpid())
                except Exception:
                    same = False
                if not same:
                    _pop_close()
                    return
        except Exception:
            pass
        root.after(220, _pop_watch)

    def _row_text(u):
        zh, fam = unit_label(u)
        mark = "✔" if u.get("on", True) else "　"
        tag = "文 " if u.get("src") == "custom" else ""
        return "  %s %s%s　· %s" % (mark, tag, zh, fam)

    def _pop_show(items):
        if not items:
            _pop_close()
            return
        pop["items"] = items
        win = pop["win"]
        if win is None:
            win = tk.Toplevel(root)
            win.withdraw()
            win.overrideredirect(True)
            try:
                win.transient(root)
            except Exception:
                pass
            win.configure(bg=GOLD_DIM)
            lb = tk.Listbox(win, activestyle="none", borderwidth=0, highlightthickness=0,
                            bg="#161211", fg="#E6DFD5", selectbackground="#3E3018",
                            selectforeground=GOLD, font=("Microsoft YaHei UI", 12),
                            exportselection=False, takefocus=0)
            lb.pack(fill="both", expand=True, padx=1, pady=1)

            def _hover(e):
                i2 = lb.nearest(e.y)
                if lb.curselection() != (i2,):
                    lb.selection_clear(0, "end")
                    lb.selection_set(i2)

            lb.bind("<Motion>", _hover)
            lb.bind("<Button-1>", _pop_click)
            lb.bind("<ButtonRelease-1>", lambda e: "break")
            lb.bind("<Escape>", lambda e: (_pop_close(), "break")[1])
            pop["win"], pop["lb"] = win, lb
        lb = pop["lb"]
        lb.delete(0, "end")
        for u in items:
            lb.insert("end", _row_text(u))
        try:
            x = e_add.winfo_rootx()
            w = max(e_add.winfo_width() + btn_drop.winfo_width() + 4, 300)
            y = e_add.winfo_rooty() + e_add.winfo_height() + 2
            h = min(len(items), 8) * 24 + 8
            sh = root.winfo_screenheight()
            if y + h > sh - 40:
                y = max(10, e_add.winfo_rooty() - h - 2)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            LOG("下拉定位异常：\n" + traceback.format_exc())
        win.deiconify()
        win.lift()
        # 层级必须跟主窗一致：主窗开着「置顶」时，非 topmost 的弹层会被主窗整个压在下面
        # （2026-12-29 现场验证：弹层窗口确实建出来了、604x200、列表也填了，但全屏截图里
        # 那块位置显示的是主窗内容 —— 用户看到的就是"下拉打开但里面全空"）。
        # 主窗没置顶时弹层也不置顶，避免像以前那样赖在浏览器/游戏上面挡住别人。
        try:
            win.attributes("-topmost", bool(root.attributes("-topmost")))
        except Exception:
            pass
        root.after(220, _pop_watch)
        lb.selection_clear(0, "end")
        if items:
            lb.selection_set(0)
            lb.see(0)
            lb.yview_moveto(0)

    def _kw():
        try:
            return (e_add.get() or "").strip().lower()
        except Exception:
            return ""

    def _set_kw(txt=""):
        """回填/清空关键字框；lock 期间不触发下拉刷新，避免刚收起又弹出"""
        pop["lock"] = True
        try:
            e_add.delete(0, "end")
            if txt:
                e_add.insert(0, txt)
            e_add.icursor("end")
        finally:
            pop["lock"] = False

    def sug_refresh(show_all=False):
        # 点 ▼ / 点输入框 = 展开全表（忽略输入框里已有的字）；打字 = 按关键字筛
        kw = "" if show_all else _kw()
        if not show_all and not kw:
            _pop_close()
            return
        items = filtered(kw)
        if kw:
            head = [u for u in items if unit_label(u)[0].lower().startswith(kw)]
            items = head + [u for u in items if u not in head]
        _pop_show(items[:80])

    def _pop_click(event=None):
        lb = pop["lb"]
        if lb is None:
            return "break"
        i2 = None
        if event is not None and hasattr(event, "y"):
            try:
                i2 = lb.nearest(event.y)
            except Exception:
                i2 = None
        if i2 is None:
            cur = lb.curselection()
            i2 = cur[0] if cur else None
        if i2 is None or not (0 <= i2 < len(pop["items"])):
            return "break"
        u = pop["items"][i2]
        _toggle(u)
        # 下拉框常规行为：点完立刻收起，选中的名字回填到输入框
        zh = unit_label(u)[0]
        _pop_close()
        _set_kw(zh)
        try:
            e_add.focus_set()
        except Exception:
            pass
        return "break"

    def _drop_toggle():
        if pop["win"] is not None:
            _pop_close()
        else:
            sug_refresh(show_all=True)

    def _global_click(event=None):
        """点弹层或输入框以外的地方就收起"""
        if pop["win"] is None:
            return
        try:
            wid = event.widget if event is not None else None
            if wid is not None and (wid is pop["lb"] or str(wid).startswith(str(pop["win"]))):
                return
            px, py = root.winfo_pointerxy()
            for wd in (e_add, btn_drop, pop["win"]):
                if wd is None:
                    continue
                x1, y1 = wd.winfo_rootx(), wd.winfo_rooty()
                if x1 <= px <= x1 + wd.winfo_width() and y1 <= py <= y1 + wd.winfo_height():
                    return
            _pop_close()
        except Exception:
            pass

    def sug_enter(event=None):
        """回车 = 勾选/取消弹层里第一条，绝不新建词条；勾完同样收起"""
        if pop["win"] is None:
            sug_refresh()
            return "break"
        if pop["items"]:
            u = pop["items"][0]
            _toggle(u)
            _pop_close()
            _set_kw(unit_label(u)[0])
        return "break"

    def _toggle(u):
        u["on"] = not u.get("on", True)
        save_units(engine.units)
        refresh_units()
        lbl_tip.configure(text=("已选中 " if u["on"] else "已取消 ") + unit_label(u)[0],
                          text_color=(GREEN if u["on"] else TEXT_DIM))

    def update_count():
        off = [u for u in engine.units if u.get("src") != "custom"]
        cus = [u for u in engine.units if u.get("src") == "custom"]
        lbl_count.configure(text="官方 %d/%d · 文字 %d/%d" % (
            sum(1 for u in off if u.get("on", True)), len(off),
            sum(1 for u in cus if u.get("on", True)), len(cus)))

    def pick_unit(u):
        u["on"] = True
        save_units(engine.units)
        refresh_units()
        lbl_tip.configure(text="已选中 " + unit_label(u)[0], text_color=GREEN)

    def unpick_unit(u):
        u["on"] = False
        save_units(engine.units)
        refresh_units()
        lbl_tip.configure(text="已移除 " + unit_label(u)[0], text_color=TEXT_DIM)

    def set_all(on, confirmed_only=False, include_custom=False):
        hit = 0
        for u in engine.units:
            if u.get("src") == "custom" and not include_custom:
                continue          # 「全部选中」只动官方库，不碰你自建的文字
            if confirmed_only and not u.get("zh"):
                continue
            u["on"] = bool(on)
            hit += 1
        save_units(engine.units)
        refresh_units()
        if not on and include_custom:
            lbl_tip.configure(text="已清空：官方 %d 条 + 自定义文字一并取消" % hit,
                              text_color=TEXT_DIM)
        else:
            lbl_tip.configure(text="官方兵种已全部选中" if on else "官方兵种已全部取消",
                              text_color=TEXT_DIM)

    def add_custom(w=None):
        w = (w if isinstance(w, str) else e_txt.get()) or ""
        w = w.strip()
        if not w:
            return
        for u in engine.units:
            if u.get("src") == "custom" and squash(u.get("zh")) == squash(w):
                u["on"] = True
                save_units(engine.units)
                refresh_units()
                lbl_tip.configure(text="自定义库里已有「%s」，已勾选" % w, text_color=GOLD)
                return
        engine.units.append({"zh": w, "en": "", "family": "自定义", "on": True,
                             "note": "自定义文字", "src": "custom"})
        save_units(engine.units)
        try:
            e_txt.delete(0, "end")
        except Exception:
            pass
        refresh_units()
        try:
            picked_box._parent_canvas.yview_moveto(1.0)
        except Exception:
            pass
        lbl_tip.configure(text="已加入自定义库「%s」并勾选（官方库不受影响）" % w, text_color=GOLD)

    def _on_kw_key(*_a):
        if pop.get("lock"):
            return
        sug_refresh()

    # ---------------- 清单保存 / 恢复（默认目录 saves\，文件名和目录都能自己选）
    def export_words():
        items = list(engine.units)
        if not items:
            lbl_tip.configure(text="词表是空的，没东西可存", text_color=TEXT_DIM)
            return
        from tkinter import filedialog
        default_name = "兵种清单_%s.json" % datetime.now().strftime("%Y%m%d-%H%M")
        path = filedialog.asksaveasfilename(
            title="保存清单（自己命名、自己选目录）",
            initialdir=SAVES_DIR, initialfile=default_name,
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json"), ("全部文件", "*.*")])
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        sel = [u for u in items if u.get("on", True)]
        payload = {
            "_说明": ("「目标兵种」页的完整清单：官方库 + 你的自定义文字，on=true 表示当时勾选。"
                      "导入时按这份文件原样恢复勾选（先把全部置为未选，再照文件逐条打开），"
                      "名字对不上的会以文字形式补进来。zh 是名字，en/family 可留空。"),
            "app": APP_NAME,
            "ver": APP_VER,
            "saved": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "count_all": len(items),
            "count_on": len(sel),
            "items": [{"zh": u.get("zh") or "",
                       "en": u.get("en") or "",
                       "family": u.get("family") or "",
                       "src": u.get("src") or "official",
                       "on": bool(u.get("on", True))} for u in items],
        }
        try:
            save_json(path, payload)
        except OSError as ex:
            lbl_tip.configure(text="保存失败：%s" % ex, text_color=RED)
            return
        LOG("保存清单 %d 条（勾选 %d）→ %s" % (len(items), len(sel), path))
        lbl_tip.configure(text="已保存，勾选 %d 条 → %s" % (len(sel), os.path.basename(path)),
                          text_color=GREEN)

    def import_words():
        LOG("导入：打开文件选择框")
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="选择要恢复的清单 JSON", initialdir=SAVES_DIR,
            filetypes=[("JSON 文件", "*.json"), ("全部文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as ex:
            lbl_tip.configure(text="读不了这个文件：%s" % ex, text_color=RED)
            return
        # 兼容：{items:[...]} / {words:[...]} / {units:[...]} / 直接数组
        if isinstance(data, list):
            rows_in = data
        elif isinstance(data, dict):
            rows_in = data.get("items") or data.get("words") or data.get("units") or []
        else:
            rows_in = []
        on_n, add_n, miss = apply_checklist(engine.units, rows_in)
        save_units(engine.units)
        refresh_units()
        LOG("恢复清单：勾选 %d 条、补入 %d 条、认不出 %d 条（%s）"
            % (on_n, add_n, miss, os.path.basename(path)))
        lbl_tip.configure(text="已恢复：勾选 %d · 补入 %d · 认不出 %d" % (on_n, add_n, miss),
                          text_color=(GREEN if on_n else TEXT_DIM))

    # 清单存盘：放在「已选」展示框下面，两个按钮做大一点
    r_io = ctk.CTkFrame(c2, fg_color="#191313", corner_radius=8)
    r_io.pack(fill="x", padx=16, pady=(0, 12))
    in_io = ctk.CTkFrame(r_io, fg_color="transparent")
    in_io.pack(fill="x", padx=10, pady=8)
    ctk.CTkButton(in_io, text="保存清单", width=150, height=36, font=FONT_LABEL,
                  corner_radius=6,
                  fg_color="#2B2116", hover_color="#3A2C1C", border_width=1,
                  border_color=GOLD, text_color=GOLD,
                  command=export_words).pack(side="left")
    ctk.CTkButton(in_io, text="恢复清单", width=150, height=36, font=FONT_LABEL,
                  corner_radius=6,
                  fg_color="transparent", hover_color=HOVER, border_width=1,
                  border_color=BORDER_HI, text_color=TEXT,
                  command=import_words).pack(side="left", padx=(10, 0))
    lbl_tip = ctk.CTkLabel(in_io, text="存成 JSON，名字/目录随便选；默认在 saves\\",
                           font=FONT_SMALL, text_color=TEXT_DIM,
                           wraplength=380, justify="left", anchor="w")
    lbl_tip.pack(side="left", padx=(14, 0))

    e_add.bind("<KeyRelease>", _on_kw_key)
    e_add.bind("<Button-1>", lambda e: root.after(10, lambda: sug_refresh(show_all=True)))
    e_add.bind("<Return>", lambda e: sug_enter())
    e_add.bind("<Escape>", lambda e: (_pop_close(), "break")[1])
    btn_drop.configure(command=_drop_toggle)
    e_txt.bind("<Return>", lambda e: (add_custom(e_txt.get()), "break")[1])
    root.bind_all("<Button-1>", _global_click, add="+")

    def refresh_units():
        fill_picked()
        update_count()

    refresh_units()

    # ---------------- 更多设置页（识别参数 / 快捷键 / 样本 / 日志）
    c_adv = ctk.CTkFrame(setbody, fg_color=CARD, corner_radius=10,
                         border_width=1, border_color=BORDER)
    c_adv.pack(fill="x", pady=(6, 6))
    adv = ctk.CTkFrame(c_adv, fg_color="transparent")
    adv.pack(fill="x", pady=(2, 6))

    ctk.CTkLabel(adv, text="识别参数", font=FONT_LABEL, text_color=GOLD_DIM,
                 anchor="w").pack(fill="x", padx=16, pady=(2, 2))
    c3b = ctk.CTkFrame(adv, fg_color="transparent")
    c3b.pack(fill="x")
    r = row(c3b, (4, 8))
    def num_entry(parent, label, value, width=70):
        ctk.CTkLabel(parent, text=label, font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
        e = ctk.CTkEntry(parent, width=width, justify="center")
        e.insert(0, str(value))
        e.pack(side="left", padx=(6, 18))
        return e
    e_settle = num_entry(r, "悬停稳定ms", cfg["settle_ms"])
    e_interval = num_entry(r, "轮间隔ms", cfg["interval_ms"])
    e_keep = num_entry(r, "存证截图(0=不存)", cfg["keep_shots"], 60)
    r_auto = row(adv, (4, 4))
    var_auto = ctk.BooleanVar(value=cfg.get("tt_auto", False))
    ctk.CTkSwitch(r_auto, text="提示框自动定位（不用手填偏移）", variable=var_auto, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM).pack(side="left")

    # ---- 自动连扫：拖一屏 → 扫一屏，参数都留在这里，随时可调
    ctk.CTkLabel(adv, text="自动连扫（拖一屏 → 扫一屏，直到次数用完或拖不动为止）",
                 font=FONT_LABEL, text_color=GOLD_DIM, anchor="w").pack(fill="x", padx=16, pady=(10, 2))

    _PAT_CN = {"line": "单向", "snake": "蛇形"}

    def _sw_save():
        try:
            save_json(CONFIG_PATH, cfg)
        except Exception:
            pass

    r_sw = row(adv, (4, 4))
    var_sweep = ctk.BooleanVar(value=bool(cfg.get("sweep", False)))

    def on_sweep():
        cfg["sweep"] = bool(var_sweep.get())
        _sw_save()
        add_log("自动连扫：%s" % ("开（按开始会连续拖屏）" if cfg["sweep"] else "关"))

    ctk.CTkSwitch(r_sw, text="启用", variable=var_sweep, command=on_sweep, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM).pack(side="left", padx=(0, 14))

    ctk.CTkLabel(r_sw, text="路径", font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
    om_pat = ctk.CTkOptionMenu(r_sw, values=list(_PAT_CN.values()), width=84, height=26,
                               font=FONT_SMALL, fg_color=CARD2, button_color=CARD2,
                               button_hover_color=HOVER, text_color=TEXT,
                               dropdown_fg_color=CARD2, dropdown_text_color=TEXT)
    om_pat.set(_PAT_CN.get(cfg.get("sweep_path", "line"), "单向"))
    om_pat.pack(side="left", padx=(6, 14))

    def on_pat(v):
        for k2, c2 in _PAT_CN.items():
            if c2 == v:
                cfg["sweep_path"] = k2
        _sw_save()

    om_pat.configure(command=on_pat)

    ctk.CTkLabel(r_sw, text="方向", font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
    om_dir = ctk.CTkOptionMenu(r_sw, values=[DIR_CN[k] for k in ("right", "left", "up", "down",
                                                               "ur", "dr", "ul", "dl")],
                               width=84, height=26,
                               font=FONT_SMALL, fg_color=CARD2, button_color=CARD2,
                               button_hover_color=HOVER, text_color=TEXT,
                               dropdown_fg_color=CARD2, dropdown_text_color=TEXT)
    om_dir.set(DIR_CN.get(cfg.get("sweep_dir", "right"), "向右"))
    om_dir.pack(side="left", padx=(6, 0))

    def on_dir(v):
        for k2, c2 in DIR_CN.items():
            if c2 == v:
                cfg["sweep_dir"] = k2
        _sw_save()

    om_dir.configure(command=on_dir)

    r_sw2 = row(adv, (4, 8))

    ctk.CTkLabel(r_sw2, text="拖几屏", font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
    om_max = ctk.CTkOptionMenu(r_sw2, values=[str(i) for i in range(1, 11)], width=64, height=26,
                               font=FONT_SMALL, fg_color=CARD2, button_color=CARD2,
                               button_hover_color=HOVER, text_color=TEXT,
                               dropdown_fg_color=CARD2, dropdown_text_color=TEXT)

    def on_max(v):
        try:
            cfg["sweep_max"] = max(1, min(10, int(v)))
        except Exception:
            cfg["sweep_max"] = 10
        _sw_save()

    om_max.set(str(max(1, min(10, int(cfg.get("sweep_max", 10) or 10)))))
    om_max.pack(side="left", padx=(6, 16))
    om_max.configure(command=on_max)

    def num_sw(parent, label, key, width=64):
        ctk.CTkLabel(parent, text=label, font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
        e = ctk.CTkEntry(parent, width=width, justify="center", font=FONT_SMALL)
        e.insert(0, str(cfg.get(key)))
        e.pack(side="left", padx=(6, 16))

        def commit(_ev=None):
            try:
                v = int(str(e.get()).strip())
            except Exception:
                e.delete(0, "end")
                e.insert(0, str(cfg.get(key)))
                return
            cfg[key] = max(0, v)
            _sw_save()

        e.bind("<Return>", commit)
        e.bind("<FocusOut>", commit)
        return e

    num_sw(r_sw2, "单次像素", "sweep_step", 62)
    num_sw(r_sw2, "蛇形每行次数", "sweep_run", 52)

    r_sw3 = row(adv, (0, 4))
    var_stop = ctk.BooleanVar(value=bool(cfg.get("stop_on_hit", True)))

    def on_stop():
        cfg["stop_on_hit"] = bool(var_stop.get())
        _sw_save()
        add_log("连扫命中即停：%s" % ("开" if cfg["stop_on_hit"] else "关（会一直拖完所有屏）"))

    ctk.CTkSwitch(r_sw3, text="命中即停（连扫时某一屏找到目标就整轮终止，不再往下拖）",
                  variable=var_stop, command=on_stop, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM).pack(side="left")

    lbl_sw = ctk.CTkLabel(adv, text="单次 2600px ≈ 0.76 屏，留 24% 重叠防漏贴边的圈；拖不动会自动停。"
                                    "下拉选完即存，数字框按回车即存。",
                          font=FONT_SMALL, text_color="#8C8278", anchor="w", justify="left",
                          wraplength=600)
    lbl_sw.pack(fill="x", padx=16, pady=(2, 8))

    # ---- 开扫先打关键词：按开始 → 点搜索框 → 打字 → 点地图别处 → 再识别
    ctk.CTkLabel(adv, text="开扫先打关键词（按开始后自动：点搜索框 → 输入字串 → 点地图别处收起，然后识别）",
                 font=FONT_LABEL, text_color=GOLD_DIM, anchor="w",
                 wraplength=600, justify="left").pack(fill="x", padx=16, pady=(10, 2))

    r_sq1 = row(adv, (4, 6))
    var_search = ctk.BooleanVar(value=bool(cfg.get("search_on", False)))

    def on_search():
        cfg["search_on"] = bool(var_search.get())
        _sw_save()
        add_log("开扫打关键词：%s" % ("开" if cfg["search_on"] else "关"))

    ctk.CTkSwitch(r_sq1, text="启用", variable=var_search, command=on_search, font=FONT_SMALL,
                  progress_color=GOLD, text_color=TEXT_DIM).pack(side="left", padx=(0, 12))

    lbl_sr_pos = ctk.CTkLabel(r_sq1, font=FONT_SMALL, text_color=TEXT_DIM)
    lbl_sr_pos.pack(side="left")
    btn_roi = ctk.CTkButton(r_sq1, text="框选 搜索框", width=104, height=26, font=FONT_SMALL,
                            fg_color=CARD2, hover_color=HOVER, text_color=TEXT)
    btn_roi.pack(side="left", padx=(8, 6))
    btn_auto = ctk.CTkButton(r_sq1, text="自动识别", width=80, height=26, font=FONT_SMALL,
                             fg_color=CARD2, hover_color=HOVER, text_color=TEXT)
    btn_auto.pack(side="left")

    def _refresh_sq_labels():
        box = cfg.get("search_roi") or []
        if len(box) == 4:
            lbl_sr_pos.configure(text="框 %d,%d～%d,%d" % (int(box[0]), int(box[1]),
                                                          int(box[2]), int(box[3])))
        else:
            lbl_sr_pos.configure(text="搜索框未框选")
        lbl_in_pos.configure(text="输入 %d,%d" % (int(cfg.get("search_x") or 0),
                                                int(cfg.get("search_y") or 0)))
        lbl_ck_pos.configure(text="清除× %d,%d" % (int(cfg.get("search_clear_x") or 0),
                                                  int(cfg.get("search_clear_y") or 0)))
        lbl_cl_pos.configure(text="关闭 %d,%d" % (int(cfg.get("search_close_x") or 0),
                                                 int(cfg.get("search_close_y") or 0)))

    def _pick_pt(kx, ky, name):
        add_log("取点「%s」：3 秒内把鼠标停在游戏的那个位置别动…" % name)

        def _work():
            time.sleep(2.4)
            vx, vy = get_cursor_pos()
            pw, ph = phys_size()
            vw = ctypes.windll.user32.GetSystemMetrics(0) or pw
            vh = ctypes.windll.user32.GetSystemMetrics(1) or ph
            px = int(round(vx * pw / float(max(1, vw))))
            py = int(round(vy * ph / float(max(1, vh))))
            cfg[kx], cfg[ky] = px, py
            _sw_save()
            add_log("取点完成「%s」→ (%d,%d)" % (name, px, py))
            try:
                root.after(0, _refresh_sq_labels)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _pick_roi():
        add_log("框选搜索框：整个框（含右边的 ×）都框进去，拖完自动记下")

        def _done(b):
            cfg["search_roi"] = [int(v) for v in b]
            # 顺手把"输入点"设到框内偏左的空白处，用户可以再单独微调
            cfg["search_x"] = int(b[0] + (b[2] - b[0]) * 0.35)
            cfg["search_y"] = int((b[1] + b[3]) / 2)
            _sw_save()
            add_log("搜索框区域已框选 %d,%d～%d,%d" % (b[0], b[1], b[2], b[3]))
            try:
                root.after(0, _refresh_sq_labels)
            except Exception:
                pass

        try:
            root.withdraw()          # 先把主窗藏起来，别挡住要框选的游戏画面
            root.after(260, lambda: RegionPicker(
                root, _done, None, tip="把舆图的搜索框整个框进来（含最右边的 ×）      Esc 取消"))
        except Exception as e:
            root.deiconify()
            add_log("框选失败：%s" % e)

    btn_roi.configure(command=lambda: root.after(60, _pick_roi))

    def _auto_roi():
        add_log("自动识别搜索框：从当前画面找那圈金色边框…")

        def _work():
            try:
                focus_game_window(cfg.get("game_title", "Path of Exile"))
            except Exception:
                pass
            time.sleep(0.25)
            shot = grab_screen()
            near = None
            try:
                sx_, sy_ = int(cfg.get("search_x") or 0), int(cfg.get("search_y") or 0)
                if sx_ > 0 and sy_ > 0:
                    near = (sx_, sy_)
            except Exception:
                near = None
            box = find_search_box(shot, near)
            if not box and near:
                box = find_search_box(shot, (near[0], near[1]))
            if not box:
                add_log("自动识别失败：没找到金色边框，请用「框选 搜索框」手动拖一次")
                return
            cfg["search_roi"] = [int(v) for v in box]
            if int(cfg.get("search_x") or 0) <= 0:
                cfg["search_x"] = int(box[0] + (box[2] - box[0]) * 0.35)
                cfg["search_y"] = int((box[1] + box[3]) / 2)
            _sw_save()
            add_log("自动识别到搜索框 %d,%d～%d,%d（%d×%d）"
                    % (box[0], box[1], box[2], box[3], box[2] - box[0], box[3] - box[1]))
            try:
                root.after(0, _refresh_sq_labels)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True).start()

    btn_auto.configure(command=_auto_roi)

    r_sq2 = row(adv, (4, 4))
    lbl_in_pos = ctk.CTkLabel(r_sq2, font=FONT_SMALL, text_color=TEXT_DIM)
    lbl_in_pos.pack(side="left")
    ctk.CTkButton(r_sq2, text="取点 输入处", width=88, height=24, font=FONT_SMALL,
                  fg_color=CARD2, hover_color=HOVER, text_color=TEXT,
                  command=lambda: _pick_pt("search_x", "search_y", "输入处")).pack(side="left", padx=(6, 14))
    lbl_ck_pos = ctk.CTkLabel(r_sq2, font=FONT_SMALL, text_color=TEXT_DIM)
    lbl_ck_pos.pack(side="left")
    ctk.CTkButton(r_sq2, text="取点 清除×", width=88, height=24, font=FONT_SMALL,
                  fg_color=CARD2, hover_color=HOVER, text_color=TEXT,
                  command=lambda: _pick_pt("search_clear_x", "search_clear_y", "清除×")).pack(side="left", padx=(6, 14))
    lbl_cl_pos = ctk.CTkLabel(r_sq2, font=FONT_SMALL, text_color=TEXT_DIM)
    lbl_cl_pos.pack(side="left")
    ctk.CTkButton(r_sq2, text="取点 关闭处", width=88, height=24, font=FONT_SMALL,
                  fg_color=CARD2, hover_color=HOVER, text_color=TEXT,
                  command=lambda: _pick_pt("search_close_x", "search_close_y", "关闭处")).pack(side="left", padx=(6, 0))

    r_sq3 = row(adv, (4, 4))
    ctk.CTkLabel(r_sq3, text="关键词", font=FONT_SMALL, text_color=TEXT_DIM).pack(side="left")
    e_sq = ctk.CTkEntry(r_sq3, width=300, height=26, font=FONT_SMALL)
    e_sq.insert(0, str(cfg.get("search_text") or ""))
    e_sq.pack(side="left", padx=(6, 8))

    def _commit_sq(_ev=None):
        cfg["search_text"] = e_sq.get().strip()
        _sw_save()
        add_log("关键词已存：%s" % (cfg["search_text"] or "（空）"))

    e_sq.bind("<Return>", _commit_sq)
    e_sq.bind("<FocusOut>", _commit_sq)

    def _force_sq():
        cfg["search_force"] = True
        cfg["search_text"] = e_sq.get().strip()
        add_log("已标记：下次按开始会强制重打关键词「%s」" % (cfg["search_text"] or "（空）"))

    ctk.CTkButton(r_sq3, text="下次重打", width=76, height=26, font=FONT_SMALL,
                  fg_color=CARD2, hover_color=HOVER, text_color=TEXT,
                  command=_force_sq).pack(side="left")

    ctk.CTkLabel(adv, text="点「自动识别」让程序自己找那圈金色边框（搜索框位置固定，一次就够）；\n"
                           "找不到再手动「框选 搜索框」，把整条框连同右边 × 都框进去。\n"
                           "按开始时会比框里的文字笔画：跟上次打完的一样就跳过不打字，有别的字先点 × 清空再输入。\n"
                           "关闭处取地图空白位置，别落在城堡节点上（会弹出招募面板）。关键词按回车保存。",
                 font=FONT_SMALL, text_color="#8C8278", anchor="w", justify="left").pack(
        fill="x", padx=16, pady=(2, 8))
    _refresh_sq_labels()

    # ---- 快捷键（可自定义，改完点应用立即生效并记住）
    ctk.CTkLabel(adv, text="快捷键（填 F7 / F8… 或任意单键，不能重复）", font=FONT_LABEL,
                 text_color=GOLD_DIM, anchor="w").pack(fill="x", padx=16, pady=(10, 2))
    c_hk = ctk.CTkFrame(adv, fg_color="transparent")
    c_hk.pack(fill="x")
    hk_row = ctk.CTkFrame(c_hk, fg_color="transparent")
    hk_row.pack(fill="x", padx=16, pady=(4, 0))
    hk_vars = {}
    for _k, _cn in (("start", "开始"), ("pause", "暂停"), ("stop", "停止"),
                    ("show", "显隐"), ("confirm", "收起")):
        cell = ctk.CTkFrame(hk_row, fg_color="transparent")
        cell.pack(side="left", padx=(0, 6))
        ctk.CTkLabel(cell, text=_cn, font=FONT_SMALL, text_color=TEXT_DIM).pack()
        _v = ctk.StringVar(value=hk_label(_k))
        ctk.CTkEntry(cell, width=56, height=26, justify="center", font=FONT_SMALL,
                     textvariable=_v).pack()
        hk_vars[_k] = _v
    lbl_hk = ctk.CTkLabel(c_hk, text="", font=FONT_SMALL, text_color=TEXT_DIM, anchor="w")
    lbl_hk.pack(fill="x", padx=16)

    def _norm_hk(s):
        t = str(s or "").strip().strip("<").strip(">").strip().lower()
        return ("<%s>" % t) if t else ""

    def apply_hotkeys():
        new = {}
        for _k, _v in hk_vars.items():
            _s = _norm_hk(_v.get())
            if not _s:
                lbl_hk.configure(text="有快捷键没填", text_color=RED_HOVER)
                return
            new[_k] = _s
        _dup = sorted(set(s for s in new.values() if list(new.values()).count(s) > 1))
        if _dup:
            lbl_hk.configure(text="有重复的键：%s（每个键只能干一件事）"
                             % "、".join(d.strip("<>").upper() for d in _dup),
                             text_color=RED_HOVER)
            return
        cfg["hotkeys"] = new
        hk_refresh(cfg)
        try:
            save_json(CONFIG_PATH, cfg)
        except Exception:
            pass
        for _b, _k in ((btn_start, "start"), (btn_pause, "pause"), (btn_stop, "stop")):
            try:
                _b.configure(text={"start": "开始 ", "pause": "暂停 ", "stop": "停止 "}[_k]
                             + hk_label(_k))
            except Exception:
                pass
        rl = state.get("reload_hotkeys")
        if rl:
            try:
                ok = rl()
            except Exception:
                ok = False
            lbl_hk.configure(text="已保存并生效" if ok else "已保存，但重新注册失败（看日志）",
                             text_color=GREEN if ok else RED_HOVER)
        else:
            lbl_hk.configure(text="已保存（重启后生效）", text_color=GREEN)

    ctk.CTkButton(c_hk, text="应用快捷键", width=112, height=28, font=FONT_SMALL,
                  fg_color=CARD2, hover_color=HOVER, border_width=1, border_color=GOLD,
                  text_color=GOLD, command=apply_hotkeys
                  ).pack(anchor="w", padx=16, pady=(6, 10))

    # ---- 光圈样本库（照像素哨兵的做法：框选取样 → 缩略图列表 → 点开看 / 删）
    ctk.CTkLabel(adv, text="光圈样本库（取圆圈里面那块不变形的方块，不含圆环边缘）",
                 font=FONT_LABEL, text_color=GOLD_DIM, anchor="w").pack(fill="x", padx=16, pady=(10, 2))
    lbl_icons = ctk.CTkLabel(adv, text="", font=FONT_SMALL, text_color=TEXT_DIM, anchor="w")
    lbl_icons.pack(fill="x", padx=16)

    # 相似度阈值也收在这一框里
    r = row(adv, (4, 2))
    ctk.CTkLabel(r, text="相似度阈值", font=FONT_LABEL, text_color=TEXT_DIM, width=88,
                 anchor="w").pack(side="left")
    lbl_th = ctk.CTkLabel(r, text="%.2f" % float(cfg["threshold"]), font=FONT_MONO,
                          text_color=GOLD, width=52)
    lbl_th.pack(side="right")

    def on_th(v):
        cfg["threshold"] = round(float(v), 2)
        lbl_th.configure(text="%.2f" % cfg["threshold"])
        try:
            save_json(CONFIG_PATH, cfg)
        except Exception:
            pass

    s_th = ctk.CTkSlider(adv, from_=0.30, to=0.95, number_of_steps=65, command=on_th,
                         progress_color=GOLD, button_color=GOLD, button_hover_color="#E8B95a")
    s_th.set(max(0.30, min(0.95, float(cfg["threshold"]))))
    s_th.pack(fill="x", padx=16, pady=(0, 4))

    r = row(adv, (2, 6))
    ctk.CTkButton(r, text="框选光圈取样", width=120, height=30, font=FONT_SMALL, fg_color=CARD2,
                  hover_color=HOVER, border_width=1, border_color=GOLD, text_color=GOLD,
                  command=lambda: pick_region(on_pick_icon,
                                              "框住光圈中间那枚圆盘图案取样（Esc 取消）")
                  ).pack(side="left")
    ctk.CTkButton(r, text="用内置方块", width=104, height=30, font=FONT_SMALL, fg_color="transparent",
                  hover_color=HOVER, border_width=1, border_color=BORDER, text_color=TEXT_DIM,
                  command=lambda: use_builtin()
                  ).pack(side="left", padx=6)
    ctk.CTkButton(r, text="测一次", width=72, height=30, font=FONT_SMALL, fg_color="transparent",
                  hover_color=HOVER, border_width=1, border_color=BORDER, text_color=TEXT,
                  command=lambda: test_now()
                  ).pack(side="left")
    ctk.CTkButton(r, text="清空", width=60, height=30, font=FONT_SMALL, fg_color="transparent",
                  hover_color=HOVER, border_width=1, border_color=BORDER, text_color=TEXT_DIM,
                  command=lambda: clear_all()
                  ).pack(side="left", padx=6)

    strip = ctk.CTkFrame(adv, fg_color="#0C0A09", corner_radius=8, height=94)
    strip.pack(fill="x", padx=16, pady=(6, 2))
    strip.pack_propagate(False)
    lbl_strip = ctk.CTkLabel(adv, text="", font=("Consolas", 11), text_color=GOLD_DIM, anchor="w")
    lbl_strip.pack(fill="x", padx=16, pady=(0, 2))

    _thumb_refs = []

    def _arr_to_img(arr):
        a = np.asarray(arr, dtype=np.float32)
        if a.ndim == 3:
            a = a[..., 0]
        return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).convert("RGB")

    def _rebuild_icon_strip():
        for w in strip.winfo_children():
            w.destroy()
        _thumb_refs.clear()
        tpls = engine.templates
        n = len(tpls)
        if not n:
            ctk.CTkLabel(strip, text="（还没有样本：点「用内置圆盘」或自己框选一枚）",
                         font=FONT_SMALL, text_color=TEXT_DIM).pack(pady=34)
            lbl_icons.configure(text="现有样本 0 个", text_color=TEXT_DIM)
            return
        lbl_icons.configure(
            text="现有样本 %d 个（全屏命中任意一个即算光圈；点缩略图看大图 / 删除）" % n,
            text_color=GOLD)
        for i, tpl in enumerate(tpls):
            name, arr = tpl[0], tpl[1]
            im = _arr_to_img(arr)
            th = im.copy()
            th.thumbnail((76, 64), Image.LANCZOS)
            ph = ctk.CTkImage(light_image=th, dark_image=th, size=th.size)
            _thumb_refs.append(ph)
            cell = ctk.CTkFrame(strip, fg_color=CARD2, corner_radius=6, width=84, height=78)
            cell.pack(side="left", padx=(8, 0), pady=8)
            cell.pack_propagate(False)
            btn = ctk.CTkButton(cell, image=ph, text="", width=th.size[0], height=th.size[1],
                                fg_color="transparent", hover_color=HOVER,
                                command=lambda k=i: _show_icon(k))
            btn.pack(expand=True, pady=(8, 0))
            num = ctk.CTkLabel(cell, text="%d" % (i + 1), font=("Consolas", 9),
                               text_color=GOLD_DIM)
            num.place(x=4, y=2)
            num.bind("<Button-1>", lambda e, k=i: _show_icon(k))

    def _show_icon(k):
        try:
            name, arr = engine.templates[k][0], engine.templates[k][1]
        except Exception:
            return
        im = _arr_to_img(arr)
        z = max(2, int(340 / max(1, max(im.width, im.height))))
        big = im.resize((im.width * z, im.height * z), Image.NEAREST)
        win = ctk.CTkToplevel(root)
        win.title("样本 %d" % (k + 1))
        try:
            win.iconbitmap(APP_ICO)     # 弹窗也用同一套图标，别露 python 默认图标
        except Exception:
            pass
        win.configure(fg_color="#141010")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        ph = ctk.CTkImage(light_image=big, dark_image=big, size=big.size)
        win._ph = ph
        ctk.CTkLabel(win, image=ph, text="").pack(padx=16, pady=(16, 6))
        ctk.CTkLabel(win, text="%s　%d×%d（放大 %d 倍）" % (name, im.width, im.height, z),
                     font=FONT_SMALL, text_color=TEXT_DIM).pack()
        br = ctk.CTkFrame(win, fg_color="transparent")
        br.pack(pady=10)

        def _del():
            try:
                engine.remove_icon_template(k)
            except Exception:
                pass
            try:
                win.destroy()
            except Exception:
                pass
            _rebuild_icon_strip()

        ctk.CTkButton(br, text="删除这张", width=90, height=28, font=FONT_SMALL,
                      fg_color="transparent", hover_color=HOVER, border_width=1,
                      border_color=RED_HOVER, text_color=RED_HOVER, command=_del
                      ).pack(side="left", padx=4)
        ctk.CTkButton(br, text="关闭", width=76, height=28, font=FONT_SMALL,
                      fg_color=CARD2, hover_color=HOVER, border_width=1, border_color=BORDER,
                      text_color=TEXT, command=win.destroy).pack(side="left", padx=4)
        try:
            win.update_idletasks()
            win.geometry("+%d+%d" % (root.winfo_rootx() - 40, root.winfo_rooty() + 90))
        except Exception:
            pass

    def pick_region(cb, tip):
        root.withdraw()
        root.after(140, lambda: RegionPicker(root, cb, None, tip=tip))

    def on_pick_icon(box):
        try:
            engine.add_icon_template(box)
        except Exception as e:
            lbl_strip.configure(text="取样失败：%s" % e, text_color=RED_HOVER)
            return
        _rebuild_icon_strip()
        n, top = engine.eval_templates()
        lbl_strip.configure(text="已加样本 · 当前画面命中 %d 处，最高 %.2f" % (n, top),
                            text_color=GREEN if n else ORANGE)

    def use_builtin():
        p = os.path.join(ASSETS_DIR, "template_badge.png")
        if not os.path.exists(p):
            lbl_strip.configure(text="内置圆盘文件不见啦", text_color=RED_HOVER)
            return
        engine.load_template(p)
        _rebuild_icon_strip()
        lbl_strip.configure(text="已载入内置方块 %d 个（可点缩略图看它长什么样）"
                            % len(engine.templates), text_color=GOLD_DIM)

    def clear_all():
        engine.clear_icon_templates()
        _rebuild_icon_strip()
        lbl_strip.configure(text="已清空自取样本（内置圆盘保留）", text_color=TEXT_DIM)

    def test_now():
        if not engine.templates:
            lbl_strip.configure(text="还没有样本", text_color=RED_HOVER)
            return
        lbl_strip.configure(text="正在全屏回测…", text_color=GOLD_DIM)

        def _w():
            n, top = engine.eval_templates()
            root.after(0, lambda: lbl_strip.configure(
                text="回测：命中 %d 处，最高 %.2f（阈值 %.2f）"
                     % (n, top, float(cfg["threshold"])),
                text_color=GREEN if n else RED_HOVER))

        threading.Thread(target=_w, daemon=True).start()

    _rebuild_icon_strip()

    # ---- 运行日志
    ctk.CTkLabel(adv, text="运行日志", font=FONT_LABEL, text_color=GOLD_DIM,
                 anchor="w").pack(fill="x", padx=16, pady=(10, 2))
    c5b = ctk.CTkFrame(adv, fg_color="transparent")
    c5b.pack(fill="x")
    logbox = ctk.CTkTextbox(c5b, fg_color="#0F0C0B", text_color=TEXT_DIM, font=("Consolas", 11),
                            height=130, corner_radius=8)
    logbox.pack(fill="x", padx=16, pady=(4, 12))

    def add_log(text):
        line = text if text.startswith("[") else "[%s] %s" % (now_str(), text)
        logbox.insert("end", line + "\n")
        logbox.see("end")
        if int(logbox.index("end-1c").split(".")[0]) > 420:   # 界面只留最近 400 行
            logbox.delete("1.0", "20.0")

    # 文件日志（LOG）里的每条关键信息同时进界面日志；跨线程只往队列塞
    LOG.add_sink(lambda m: q.put({"kind": "log", "text": m}))

    # ---------------- 行为
    def apply_cfg():
        try:
            cfg["settle_ms"] = max(50, int(float(e_settle.get())))
            cfg["interval_ms"] = max(100, int(float(e_interval.get())))
            cfg["keep_shots"] = max(0, int(float(e_keep.get())))
            cfg["marker_font"] = min(40, max(10, int(float(e_font.get()))))
        except ValueError:
            pass
        cfg["sound"] = bool(var_sound.get())
        cfg["mark_all"] = bool(var_markall.get())
        cfg["continuous"] = bool(var_cont.get())
        cfg["overlay"] = bool(var_overlay.get())
        cfg["tt_auto"] = bool(var_auto.get())
        save_json(CONFIG_PATH, cfg)

    def render_marks(items, hits, icons=0):
        ov = state["overlay"]
        if not ov:
            return
        if not var_overlay.get():
            ov.set_enabled(False)
            return
        ov.set_enabled(True)
        marks = []
        for it in items:
            if it.get("hit"):
                marks.append({"x": it["x"], "y": it["y"], "text": it.get("unit") or it.get("text"),
                              "hit": True})
            elif it.get("edge"):
                marks.append({"x": it["x"], "y": it["y"], "text": "贴边·自看",
                              "hit": False, "edge": True})
            elif var_markall.get():
                marks.append({"x": it["x"], "y": it["y"], "text": "", "hit": False})
        hits = [h for h in (hits or []) if h.get("hit")]
        if hits:
            cnt = {}
            for h in hits:
                cnt[h.get("unit") or h.get("text")] = cnt.get(h.get("unit") or h.get("text"), 0) + 1
            banner = "找到 " + " · ".join("%s ×%d" % (k, v) for k, v in cnt.items())
            if icons:
                banner = "识别 %d 个光圈 · " % icons + banner
            ov.draw(marks, banner=banner, banner_color=GOLD)
            lbl_found.configure(text=banner, text_color=GOLD)
            lbl_status.configure(text="命中", text_color=GREEN)
        else:
            checked = len(items)
            if icons:
                banner = "识别 %d 个光圈 · 已核 %d 个 · 暂未发现目标" % (icons, checked)
            else:
                banner = "未发现目标兵种（已检查 %d 处）" % checked if checked else "未发现目标兵种"
            ov.draw(marks, banner=banner, banner_color="#C0B6A8")
            lbl_found.configure(text=banner, text_color=TEXT_DIM)
            lbl_status.configure(text="扫描中" if engine._alive else "空闲", text_color=TEXT_DIM)

    # ---- 结果确认 / 回到窗体
    state["bar"] = None
    state["pending"] = None

    def restore_window(text=None, color=None):
        if engine._alive:
            if getattr(engine, "found", None):
                # 已经命中、用户按 F10/点了操作条：先把扫描停掉再回窗体
                # （以前这里直接 return，命中后引擎还在跑下一轮，按键被吞掉，看着像“没反应”）
                engine.stop()
                state["pending"] = state["pending"] or (text, color)
                root.after(200, lambda: restore_window(text, color))
                return
            return                       # 还在扫、也没命中：别抢窗口
        state["pending"] = None
        if state["bar"]:
            state["bar"].hide()
        ov = state["overlay"]
        if ov:
            ov.clear_all()              # 必须真的藏起来：全屏顶层留着会把点击全吃掉
        if text:
            lbl_found.configure(text=text, text_color=color or TEXT_DIM)
        lbl_prog.configure(text="")
        lbl_status.configure(text="空闲", text_color=TEXT_DIM)
        try:
            set_tab("运行")          # 弹回来一定落在结果页，别停在设置页找不到结果
        except Exception:
            pass
        try:
            root.deiconify()
            root.lift()
            apply_topmost()
            root.focus_force()
            clamp_to_screen()         # 位置记忆把人弄到屏外时，强制拉回可见区
        except Exception:
            pass

    def confirm_marks():
        """收起热键 / 点操作条：收起标注、回到窗体。"""
        restore_window()

    def do_start():
        p = clicker["panel"]
        if p is not None and callable(getattr(p, "is_running", None)) and p.is_running():
            add_log("连点正在跑：先到「连点」页按停止再开扫（两边同时动光标会打架）")
            return
        apply_cfg()
        try:
            set_tab("运行")            # 开扫前回到运行页，结果就在眼前
        except Exception:
            pass
        if not engine.template_ok():
            add_log("还没有光圈样本：先在「更多设置 → 光圈样本库」里框选取样")
            return
        state["pending"] = None
        if state["bar"]:
            state["bar"].hide()
        ov = state["overlay"]
        if ov:
            ov.draw([], banner=None)
            ov.set_progress("准备中…")
        engine.start()
        lbl_status.configure(text="扫描中", text_color=GREEN)
        add_log("开始扫描" + ("（一直扫）" if cfg.get("continuous") else "（扫完会停）"))
        root.withdraw()                        # 自己先躲开，别挡光圈
        root.after(160, lambda: focus_game_window(cfg.get("game_title", "Path of Exile")))

    def do_pause():
        engine.toggle_pause()
        lbl_status.configure(text="已暂停" if engine._paused else "扫描中")

    def do_stop():
        engine.stop()
        ov = state["overlay"]
        if ov:
            ov.clear_all()
        add_log("已停止")
        # 按停止就是“我看完了/结束”：必须把窗体还回来，别停在隐藏状态，
        # 否则命中之后一按停止，标注清了、窗口也不见，看着像什么都没发生。
        root.after(180, lambda: restore_window(*(state["pending"] or ("已停止", TEXT_DIM))))

    btn_start.configure(command=do_start)
    btn_pause.configure(command=do_pause)
    btn_stop.configure(command=do_stop)

    # ---------------- 队列
    def pump():
        try:
            while True:
                m = q.get_nowait()
                k = m.get("kind")
                ov = state["overlay"]
                if k == "log":
                    add_log(m["text"])
                elif k == "found":
                    items = m.get("items") or []
                    hits = m.get("hits") or []
                    icons = m.get("icons") or 0
                    render_marks(items, hits, icons)
                    fill_results(hits)
                elif k == "row":
                    row = m["row"]
                    # 命中本身已由引擎写进日志（含坐标），这里不再重复加一行
                    icons, ckd = row.get("icons") or 0, row.get("checked") or 0
                    htn = row.get("hitn") or 0
                    if icons:
                        lbl_found.configure(
                            text="识别 %d 个光圈 · 已核 %d 个 · 命中 %d 个" % (icons, ckd, htn),
                            text_color=GOLD if htn else TEXT_DIM)
                elif k == "progress":
                    i, n = m.get("i", 0), m.get("n", 0)
                    icons = m.get("icons") or 0
                    if i and n:
                        lbl_prog.configure(text="%d / %d" % (i, n))
                        if ov:
                            ov.set_progress(("识别 %d 个 · " % icons if icons else "")
                                            + "核对 %d/%d" % (i, n))
                    else:
                        lbl_prog.configure(text="")
                        if ov:
                            ov.set_progress("")
                elif k == "done":
                    sweep = m.get("sweep") or []
                    if len(sweep) > 1:
                        # 连扫模式：按屏汇总。画面只保留最后一屏的标注（拖动过坐标就失效了）
                        items_s = m.get("items") or []
                        hits_s = m.get("hits") or []
                        render_marks(items_s, hits_s, m.get("icons") or 0)
                        fill_results(hits_s)
                        per, tot = [], {}
                        for sc in sweep:
                            nm = {}
                            for u2, _x2, _y2 in (sc.get("hits") or []):
                                nm[u2] = nm.get(u2, 0) + 1
                            per.append(("第%d屏 " % sc.get("screen", 0))
                                       + ("、".join("%s×%d" % (a2, b2) for a2, b2 in nm.items())
                                          if nm else "无"))
                            for a2, b2 in nm.items():
                                tot[a2] = tot.get(a2, 0) + b2
                        if tot:
                            head2 = "连扫 %d 屏，命中 %s" % (
                                len(sweep), "、".join("%s×%d" % (a2, b2) for a2, b2 in sorted(tot.items())))
                        else:
                            head2 = "连扫 %d 屏，没有目标兵种" % len(sweep)
                        add_log(head2 + "｜" + "；".join(per))
                        lbl_found.configure(text=head2, text_color=(GOLD if tot else TEXT_DIM))
                        lbl_status.configure(text=head2, text_color=TEXT_DIM)
                        if ov:
                            ov.set_progress("")
                        state["pending"] = (head2, GOLD if tot else TEXT_DIM)
                        if state["bar"] is None:
                            state["bar"] = ActionBar(root, confirm_marks)
                        state["bar"].show(head2 + "　按 " + hk_label("confirm") + " 或点这里收起")
                        if not tot:
                            root.after(900, lambda: restore_window(*state["pending"]) if state["pending"] else None)
                        continue
                    items = m.get("items") or []
                    hits = m.get("hits") or []
                    icons = m.get("icons") or 0
                    checked = m.get("checked") or len(items)
                    nedge = len([it for it in items if it.get("edge")])
                    edge_tail = ("　⚠ %d 个贴边读不到提示，自己看" % nedge) if nedge else ""
                    render_marks(items, hits, icons)
                    fill_results(hits)
                    if hits:
                        cnt = {}
                        for h in hits:
                            key = h.get("unit") or h.get("text") or "?"
                            cnt[key] = cnt.get(key, 0) + 1
                        head = "找到 " + " · ".join("%s ×%d" % (a, b) for a, b in cnt.items())
                        if icons:
                            head = "识别 %d 个光圈（逐个核完）→ " % icons + head
                        lbl_found.configure(text=head + edge_tail + "　按 " + hk_label("confirm") + " 收起来",
                                            text_color=GOLD)
                        if state["bar"] is None:
                            state["bar"] = ActionBar(root, confirm_marks)
                        if ov:
                            ov.set_progress("")
                        state["bar"].show(head + edge_tail + "　按 " + hk_label("confirm") + " 或点这里收起")
                        state["pending"] = (head + edge_tail, GOLD)
                        add_log(head + edge_tail + "；画面已标注，按 " + hk_label("confirm") + " 收起")
                    else:
                        if icons:
                            msg = "识别 %d 个光圈，逐个核过 %d 个，未发现目标兵种" % (icons, checked)
                        else:
                            msg = "未发现目标兵种（已检查 %d 处）" % checked if checked else "未发现目标兵种"
                        msg += edge_tail
                        lbl_found.configure(text=msg, text_color=ORANGE if nedge else TEXT_DIM)
                        lbl_status.configure(text=msg, text_color=TEXT_DIM)
                        add_log(msg)
                        state["pending"] = (msg, TEXT_DIM)
                        # 没命中：扫描已经结束，直接把主窗体弹回来，方便马上扫下一屏
                        root.after(900, lambda: restore_window(*state["pending"]) if state["pending"] else None)
                elif k == "state":
                    if m["text"] == "已停止" and state["pending"]:
                        lbl_status.configure(text=state["pending"][0],
                                             text_color=state["pending"][1])
                    else:
                        lbl_status.configure(text=m["text"])
                    if m["text"] == "已停止":
                        lbl_prog.configure(text="")
                        if ov:
                            ov.set_progress("")
                        if not state["pending"] and not root.winfo_viewable():
                            root.after(150, lambda: restore_window())
                elif k == "need_focus":
                    msg = m.get("text") or "游戏窗口没拿到焦点"
                    add_log(msg)
                    state["pending"] = (msg, RED_HOVER)
                    lbl_found.configure(text=msg, text_color=RED_HOVER)
                    if state["bar"]:
                        state["bar"].hide()
                    root.after(120, lambda: restore_window(msg, RED_HOVER))
                elif k == "units_changed":
                    refresh_units()
                elif k == "quiet":
                    if ov:
                        ov.set_quiet(m.get("on"))
        except queue.Empty:
            pass
        root.after(50, pump)

    root.after(50, pump)

    def on_close():
        apply_cfg()
        try:
            # winfo_* 是物理像素，config 里存逻辑尺寸（下次 geometry 直接用）
            try:
                _sc = float(ctk.ScalingTracker.get_window_scaling(root)) or 1.0
            except Exception:
                _sc = 1.0
            cfg["window"] = "%dx%d" % (round(root.winfo_width() / _sc),
                                       round(root.winfo_height() / _sc))
            cfg["window_pos"] = "%d,%d" % (root.winfo_x(), root.winfo_y())
            save_json(CONFIG_PATH, cfg)
        except Exception:
            pass
        if state["overlay"]:
            state["overlay"].hide()
        try:
            clicker_close()          # 退出前先把连点收摊：停线程、撤监听，别让鼠标点完程序还在点
        except Exception:
            pass
        engine.stop()
        on_quit()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(150, apply_topmost)
    root.after(200, lambda: state.__setitem__("overlay", Overlay(root, cfg)))
    return root, dict(start=do_start, stop=do_stop, pause=do_pause,
                      confirm=confirm_marks, state=state)


# ---------------------------------------------------------------- 热键
def start_hotkeys(cfg, actions, log=LOG):
    try:
        from pynput import keyboard
    except Exception as e:
        log("热键不可用：%s" % e)
        return None

    def show_toggle():
        root = actions.get("root")
        if root is None:
            return
        if root.state() == "withdrawn" or not root.winfo_viewable():
            root.deiconify()
            root.lift()
            clamp_to_screen()      # 万一位置在屏外，按 F6 唤出时先拉回可见区，别“显示”到看不见的地方
        else:
            root.withdraw()

    def confirm():
        cb = actions.get("confirm")
        if cb:
            cb()

    def noop():
        return

    # 热键回调跑在 pynput 自己的线程里，直接动 Tk 控件会抛异常/静默失效
    # （表现就是按 F7 后页面没切、结果不刷新）。统一丢回 Tk 主线程执行。
    def _post(fn):
        def _wrapped():
            r = actions.get("root")
            if r is None:
                return
            try:
                r.after(0, fn)
            except Exception:
                try:
                    fn()
                except Exception:
                    pass
        return _wrapped

    hk_refresh(cfg)
    funcs = {
        "start": _post(lambda: actions["start"]()),
        "pause": _post(lambda: actions["pause"]()) if actions.get("pause") else noop,
        "stop": _post(lambda: actions["stop"]()),
        "show": _post(show_toggle),
        "confirm": _post(confirm),
    }
    # 同一按键只能绑一个动作：撞了只保留先注册的，并在日志里说清楚
    hk_map = {}
    owner = {}
    names = {"start": "开始", "pause": "暂停", "stop": "停止", "show": "显隐", "confirm": "收起标注"}
    for _k in ("start", "pause", "stop", "show", "confirm"):
        _key = str((cfg.get("hotkeys") or {}).get(_k) or "").strip().lower()
        if not _key:
            continue
        if _key in owner:
            log("热键冲突：%s 和 %s 都设成了 %s，%s 不生效（在「更多设置 → 快捷键」里改）"
                % (names[owner[_key]], names[_k], _key.upper(), names[_k]))
            continue
        owner[_key] = _k
        hk_map[_key] = funcs[_k]
    if not hk_map:
        log("没有可用热键")
        return None
    try:
        hk = keyboard.GlobalHotKeys(hk_map)
        hk.start()
        log("热键已注册：" + " / ".join("%s %s" % (k.upper(), names[v]) for k, v in owner.items()))
        return hk
    except Exception as e:
        log("热键注册失败：%s" % e)
        return None


# ---------------------------------------------------------------- 自检
def selftest(img_path=None):
    cfg = load_config()
    units = normalize_units(load_json(UNITS_PATH, {"units": []}).get("units", []))
    img_path = img_path or os.path.join(SAMPLES_DIR, "ref_src1.png")
    print("== 自检 ==")
    tpl = np.asarray(Image.open(os.path.join(ASSETS_DIR, "template_badge.png")).convert("L"),
                     dtype=np.float32)
    print("模板：", tpl.shape, "阈值 %.2f 尺度 %s" % (cfg["threshold"], cfg["scales"]))
    frame = Image.open(img_path).convert("RGB")
    t0 = time.time()
    hits = find_icons(to_gray_np(frame), tpl, cfg["scales"], cfg["threshold"])
    print("检出 %d 个，用时 %.2fs" % (len(hits), time.time() - t0))
    inner = filter_inner(hits, cfg)
    print("完整可悬停 %d 个（贴边丢掉 %d 个）" % (len(inner), len(hits) - len(inner)))
    for i, h in enumerate(inner, 1):
        print("  %2d (%4d,%4d) score=%.3f ncc=%.3f iou=%.3f" % (i, h["x"], h["y"], h["score"], h["ncc"], h["iou"]))

    tp = os.path.join(SAMPLES_DIR, "ref_src2_tooltip.png")
    if os.path.exists(tp):
        f2 = Image.open(tp).convert("RGB")
        box, how = locate_tooltip(to_gray_np(f2), 1741, 578, cfg)
        print("tooltip(%s)：" % how, box)
        text = Ocr().recognize(f2.crop(box))
        ut = extract_units_text(text)
        unit, alias = match_units(ut, units)
        print("OCR：", repr(text))
        print("兵种段：", repr(ut), "→", (unit or {}).get("zh"), "| alias=", alias)


def main(argv):
    enable_dpi_awareness()
    global START_TAB
    if "--tabset" in argv:                    # 开发期：直接打开「更多设置」页
        START_TAB = "更多设置"
    if "--tabclick" in argv:                  # 开发期：直接打开「连点」页
        START_TAB = "连点"
    if "--selftest" in argv:
        i = argv.index("--selftest")
        selftest(argv[i + 1] if len(argv) > i + 1 else None)
        return

    cfg = load_config()
    if "--debugshot" in argv:                 # 下次扫描时把程序看到的那一帧存下来
        cfg["debug_save_shot"] = True
        LOG("--debugshot：下一次扫描会把程序抓到的画面存到 logs\\round_*.png")
    units = normalize_units(load_json(UNITS_PATH, {"units": []}).get("units", []))
    q = queue.Queue()
    engine = Engine(cfg, units, q)
    root, actions = build_ui(cfg, engine, q, lambda: None)
    actions["root"] = root
    hk = start_hotkeys(cfg, actions)

    def _reload_hotkeys():
        """界面上改完快捷键后热重载监听（不用重启程序）。"""
        nonlocal hk
        try:
            if hk is not None:
                hk.stop()
        except Exception:
            pass
        hk = start_hotkeys(cfg, actions)
        return hk is not None

    actions["state"]["reload_hotkeys"] = _reload_hotkeys
    LOG("启动 %s v%s" % (APP_NAME, APP_VER))
    if "--autostart" in argv:                 # 启动即开扫（调试/无人值守用）
        LOG("--autostart：1.2s 后自动开始扫描")
        root.after(1200, actions["start"])
    try:
        root.mainloop()
    finally:
        if hk:
            try:
                hk.stop()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        main(sys.argv)
    except Exception:
        LOG("未捕获异常：\n" + traceback.format_exc())
        raise






