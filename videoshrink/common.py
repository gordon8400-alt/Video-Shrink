# -*- coding: utf-8 -*-
"""
VideoShrink Suite — общие вспомогательные функции.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

MB = 1024 * 1024
CF = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".avi", ".divx", ".mkv", ".mts", ".m2ts", ".m2t",
              ".ts", ".3gp", ".3g2", ".wmv", ".asf", ".flv", ".f4v", ".mpg", ".mpeg",
              ".mpe", ".vob", ".webm", ".ogv", ".ogm", ".mod", ".tod", ".rm", ".rmvb"}

APP_DIR = Path(__file__).resolve().parent.parent      # папка рядом с VideoShrink.pyw
SETTINGS_FILE = APP_DIR / "settings.json"

DEFAULTS = dict(sources=[], output="", cq=28, jobs=2, min_size_mb=10, bpp_min=0.05,
                skip_hdr=True, downscale=False, ffmpeg_dir="", exclusions=[],
                cpu_fallback=False, dup_samples=12, dup_thr=10, dup_ratio=0.7,
                dup_min_dur=3, dup_jobs=3, dup_gpu=True, dup_quarantine="")


def norm(p):
    """Ключ файла: регистронезависимый абсолютный путь."""
    return os.path.normcase(os.path.abspath(str(p)))


def load_settings():
    st = dict(DEFAULTS)
    try:
        st.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    return st


def save_settings(st):
    try:
        clean = {k: v for k, v in st.items() if k in DEFAULTS}
        SETTINGS_FILE.write_text(json.dumps(clean, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
    except Exception:
        pass


def resolve_tools(st):
    """Возвращает (ffmpeg, ffprobe): сначала PATH, потом папка из настроек."""
    d = st.get("ffmpeg_dir") or ""
    ff = shutil.which("ffmpeg") or (str(Path(d) / "ffmpeg.exe")
                                    if d and (Path(d) / "ffmpeg.exe").exists() else None)
    fp = shutil.which("ffprobe") or (str(Path(d) / "ffprobe.exe")
                                     if d and (Path(d) / "ffprobe.exe").exists() else None)
    if not ff or not fp:
        raise RuntimeError("Не найдены ffmpeg.exe / ffprobe.exe.\n"
                           "Укажите папку с ними в настройках (вкладка «Сжатие») или добавьте в PATH.")
    return ff, fp


def open_in_shell(p):
    """Открыть файл или папку системным плеером/проводником."""
    try:
        if os.name == "nt":
            os.startfile(str(p))  # noqa
        else:
            subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def set_win_creation_time(path, epoch_seconds):
    """Windows: задать файлу время СОЗДАНИЯ (Explorer «Дата создания»).
    ffmpeg этого не умеет — используется WinAPI через ctypes (без зависимостей).
    На других ОС — тихий no-op."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        epoch = int(epoch_seconds)
        if epoch <= 0:
            return False
        # FILETIME = интервалы по 100 нс с 1601-01-01 UTC
        ft64 = (epoch + 11644473600) * 10_000_000

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        GENERIC_WRITE = 0x40000000
        FILE_SHARE_READ = 1
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class _FT(ctypes.Structure):
            _fields_ = [("dwLow", wintypes.DWORD), ("dwHigh", wintypes.DWORD)]

        h = kernel32.CreateFileW(str(path), GENERIC_WRITE, FILE_SHARE_READ, None,
                                 OPEN_EXISTING, 0, None)
        if h == INVALID_HANDLE_VALUE or h is None:
            return False
        try:
            ft = _FT(ft64 & 0xFFFFFFFF, (ft64 >> 32) & 0xFFFFFFFF)
            # меняем только время создания (mtime уже выставлен os.utime)
            return bool(kernel32.SetFileTime(h, ctypes.byref(ft), None, None))
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return False


def preserve_creation_time(src, dst):
    """Задать dst время создания файла src (Windows)."""
    try:
        return set_win_creation_time(dst, os.stat(str(src)).st_ctime)
    except Exception:
        return False


def human(n):
    if not n:
        return "?"
    for u, d in (("ГБ", 1024 ** 3), ("МБ", 1024 ** 2), ("КБ", 1024)):
        if n >= d:
            return f"{n / d:.2f} {u}"
    return f"{n} Б"


def dur_str(s):
    if not s:
        return "?"
    s = int(s)
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def classify(dw, dh):
    m = max(dw or 0, dh or 0)
    if m >= 3000:
        return "4K"
    if m >= 2200:
        return "2K"
    if m >= 1700:
        return "FullHD"
    if m >= 1100:
        return "HD"
    return "SD"
