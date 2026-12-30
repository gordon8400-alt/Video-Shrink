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
