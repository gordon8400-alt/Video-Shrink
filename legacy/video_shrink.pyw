# -*- coding: utf-8 -*-
"""
VideoShrink v1.1 — умное сжатие домашнего видеоархива (HEVC через NVENC, NVIDIA RTX).
Оригиналы НИКОГДА не изменяются: результат пишется в отдельную папку.
Нужны только Python 3.9+ (со стандартным tkinter) и ffmpeg/ffprobe.
Новое в v1.1: проверка GPU/NVENC, авто-подбор рабочих настроек кодировщика,
резервное сжатие на CPU (libx265) при недоступном NVENC.
"""
import os, sys, re, json, time, html, queue, shutil, ntpath, threading, subprocess, webbrowser
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import deque

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext
except Exception:
    tk = None

APP_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = APP_DIR / "settings.json"
CF = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
MB = 1024 * 1024

VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".avi", ".divx", ".mkv", ".mts", ".m2ts", ".m2t",
              ".ts", ".3gp", ".3g2", ".wmv", ".asf", ".flv", ".f4v", ".mpg", ".mpeg",
              ".mpe", ".vob", ".webm", ".ogv", ".ogm", ".mod", ".tod", ".rm", ".rmvb"}
SKIP_CODECS = {"hevc", "av1", "vp9"}          # уже эффективные — не трогаем
COPY_AUDIO = {"aac", "mp3"}                  # эти аудиодорожки копируем без потерь
HDR_TRC = {"smpte2084", "arib-std-b67"}

DEFAULTS = dict(sources=[], output="", cq=28, jobs=2, min_size_mb=10, bpp_min=0.05,
                skip_hdr=True, downscale=False, ffmpeg_dir="", exclusions=[], cpu_fallback=False)

NV_FULL = ['-preset', 'p6', '-tune', 'hq', '-rc', 'vbr', '-multipass', 'qres',
           '-bf', '3', '-b_ref_mode', 'middle', '-spatial-aq', '1', '-temporal-aq', '1',
           '-aq-strength', '8', '-rc-lookahead', '32']
NV_SIMPLE = ['-preset', 'p5', '-rc', 'vbr']


def norm(p):  # ключ файла: регистронезависимый абсолютный путь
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
        clean = {k: v for k, v in st.items() if not k.startswith('_')}
        SETTINGS_FILE.write_text(json.dumps(clean, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def resolve_tools(st):
    """Возвращает (ffmpeg, ffprobe). Сначала PATH, потом папка из настроек."""
    d = st.get("ffmpeg_dir") or ""
    ff = shutil.which("ffmpeg") or (str(Path(d) / "ffmpeg.exe") if d and (Path(d) / "ffmpeg.exe").exists() else None)
    fp = shutil.which("ffprobe") or (str(Path(d) / "ffprobe.exe") if d and (Path(d) / "ffprobe.exe").exists() else None)
    if not ff or not fp:
        raise RuntimeError("Не найдены ffmpeg.exe / ffprobe.exe. Укажите папку с ними в настройках.")
    return ff, fp


def gpu_driver_version():
    """Версия драйвера NVIDIA через nvidia-smi (поставляется вместе с драйвером)."""
    exe = shutil.which('nvidia-smi')
    if not exe and os.name == 'nt':
        cand = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'nvidia-smi.exe'
        if cand.exists():
            exe = str(cand)
    if not exe:
        return None
    try:
        r = subprocess.run([exe, '--query-gpu=driver_version,name', '--format=csv,noheader'],
                           capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=15, creationflags=CF)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return None


def nvenc_selftest(ffmpeg):
    """Пробный 1-секундный encode на NVENC. Возвращает ('full'|'simple'|'none', текст_ошибки)."""
    base = [ffmpeg, '-hide_banner', '-nostdin', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=30:duration=1']
    tail = ['-an', '-f', 'null', '-']
    err = ''
    for mode, extra in (('full', NV_FULL), ('simple', NV_SIMPLE)):
        cmd = base + ['-c:v', 'hevc_nvenc', '-cq', '28', '-b:v', '0'] + extra + tail
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                               errors='replace', timeout=90, creationflags=CF)
            if r.returncode == 0:
                return mode, ''
            err = (r.stderr or '')[-500:]
        except Exception as e:
            err = str(e)[:300]
    return 'none', err


def human(n):
    if n is None:
        return "?"
    for u, d in (("ГБ", 1024**3), ("МБ", 1024**2), ("КБ", 1024)):
        if n >= d:
            return f"{n/d:.2f} {u}"
    return f"{n} Б"


def dur_str(s):
    if not s:
        return "?"
    s = int(s)
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return (f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}")


def classify(dw, dh):
    m = max(dw or 0, dh or 0)
    if m >= 3000: return "4K"
    if m >= 2200: return "2K"
    if m >= 1700: return "FullHD"
    if m >= 1100: return "HD"
    return "SD"


def probe_file(ffprobe, path):
    r = subprocess.run([ffprobe, "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", str(path)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=CF, timeout=120)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "ffprobe error")[-400:])
    return json.loads(r.stdout)


def parse_probe(raw, path):
    fmt = raw.get("format", {})
    streams = raw.get("streams", [])
    vs, vi = None, None
    for s in streams:
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic"):
            vs, vi = s, s.get("index", 0)
            break
    if vs is None:
        return None
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    size = int(fmt.get("size") or os.path.getsize(path))
    dur = float(fmt.get("duration") or vs.get("duration") or 0) or None
    w, h = int(vs.get("width") or 0), int(vs.get("height") or 0)
    rot = 0.0
    sds = vs.get("side_data_list") or []
    for sd in sds:
        if "rotation" in sd:
            rot = float(sd["rotation"])
    if not rot:
        try: rot = float((vs.get("tags") or {}).get("rotate") or 0)
        except Exception: rot = 0.0
    dw, dh = (h, w) if abs(rot) % 180 > 45 else (w, h)
    fps = 0.0
    for key in ("r_frame_rate", "avg_frame_rate"):
        try:
            a, b = (vs.get(key) or "0/0").split("/")
            if float(b): fps = float(a) / float(b)
            if fps > 0: break
        except Exception:
            pass
    br = float(fmt.get("bit_rate") or vs.get("bit_rate") or 0)
    if not br and dur: br = size * 8 / dur
    bpp = br / (w * h * fps) if (w and h and fps) else None
    pix = vs.get("pix_fmt") or ""
    ct, cp = vs.get("color_transfer") or "", vs.get("color_primaries") or ""
    dovi = any("DOVI" in (sd.get("side_data_type") or "") for sd in sds)
    hdr10 = ct in HDR_TRC or (cp == "bt2020" and ("10" in pix or "p010" in pix))
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    return dict(path=str(path), name=os.path.basename(str(path)), folder=os.path.dirname(str(path)),
                size=size, mtime=mtime, sig=f"{size}:{int(mtime)}", dur=dur,
                codec=vs.get("codec_name") or "?", v_index=vi, w=w, h=h, dw=dw, dh=dh, rot=rot,
                fps=round(fps, 3), bitrate=int(br), bpp=round(bpp, 4) if bpp else None,
                pix_fmt=pix, hdr=bool(hdr10 or dovi), dovi=dovi, hdr10=bool(hdr10),
                acodecs=[a.get("codec_name") or "?" for a in auds],
                ach=max([int(a.get("channels") or 2) for a in auds], default=2),
                creation=(fmt.get("tags") or {}).get("creation_time", ""),
                category=classify(dw, dh))


def decide(it, st):
    """Возвращает (action, reason). action: encode | skip"""
    if it["codec"] in SKIP_CODECS:
        return "skip", f"уже {it['codec'].upper()} — пережимать нечего"
    if it["dovi"]:
        return "skip", "Dolby Vision — нельзя пережать без потерь метаданных"
    if it["hdr"] and st["skip_hdr"]:
        return "skip", "HDR/10-bit — пропуск (настройка)"
    if it["size"] < st["min_size_mb"] * MB:
        return "skip", f"маленький файл (<{st['min_size_mb']} МБ)"
    if it["dur"] and it["dur"] < 2:
        return "skip", "короче 2 секунд"
    if it["codec"] == "h264" and it["bpp"] is not None and it["bpp"] < st["bpp_min"]:
        return "skip", "H.264 с уже низким битрейтом (кто-то сжал до нас)"
    return "encode", ""


def est_factor(it):
    if it["codec"] == "h264": return 0.40
    if it["codec"] in {"mpeg4", "msmpeg4v3", "msmpeg4v2", "wmv3", "vc1", "flv1", "mjpeg", "mpeg2video", "mpeg1video"}:
        return 0.30
    return 0.50


def scan_worker(sources, st, tools, cancel, msg, prev_items):
    _, ffprobe = tools
    items, errors, seen = [], [], set()
    others_n, others_sz = 0, 0
    files = []
    out_key = norm(st["output"]) if st["output"] else None
    for src in sources:
        for root, dirs, names in os.walk(src):
            if cancel.is_set(): break
            if out_key and (norm(root) == out_key or norm(root).startswith(out_key + os.sep)):
                dirs[:] = []
                continue
            for n in names:
                p = os.path.join(root, n)
                if os.path.splitext(n)[1].lower() in VIDEO_EXTS:
                    k = norm(p)
                    if k not in seen:
                        seen.add(k)
                        files.append(p)
                else:
                    try:
                        others_n += 1
                        others_sz += os.path.getsize(p)
                    except OSError:
                        pass
    total = len(files)
    msg("log", f"Найдено видеофайлов: {total}. Фото/прочее не трогаем: {others_n} шт, {human(others_sz)}")
    for i, p in enumerate(files):
        if cancel.is_set(): break
        k = norm(p)
        try:
            sz = os.path.getsize(p); mt = int(os.path.getmtime(p))
            sig = f"{sz}:{mt}"
            old = prev_items.get(k)
            if old and old.get("sig") == sig and old.get("codec"):
                it = dict(old); it["path"] = p
            else:
                raw = probe_file(ffprobe, p)
                it = parse_probe(raw, p)
                if it is None:
                    errors.append(dict(path=p, error="нет видеопотока"))
                    msg("scan_prog", i + 1, total)
                    continue
            it["action"], it["reason"] = decide(it, st)
            items.append(it)
        except Exception as e:
            errors.append(dict(path=p, error=str(e)[:300]))
        msg("scan_prog", i + 1, total)
        if (i + 1) % 25 == 0:
            msg("log", f"Анализ: {i+1}/{total}")
    inv = dict(ts=datetime.now().isoformat(timespec="seconds"), items=items, errors=errors,
               others_n=others_n, others_sz=others_sz, sources=list(sources))
    msg("log", f"Анализ завершён: {len(items)} видео, ошибок чтения: {len(errors)}")
    return inv

# ============================ HTML-ОТЧЁТЫ ============================

CSS = '''
body{font-family:'Segoe UI',Arial,sans-serif;background:#14171c;color:#dde3ea;margin:0;padding:24px;}
h1{font-size:22px} h2{font-size:18px;margin-top:34px;border-bottom:1px solid #2c333d;padding-bottom:6px}
a{color:#6db3ff;text-decoration:none} a:hover{text-decoration:underline}
table{border-collapse:collapse;width:100%;margin:10px 0;font-size:13px}
td,th{border:1px solid #2c333d;padding:5px 8px;text-align:left;vertical-align:top}
th{background:#1d222a} tr:nth-child(even){background:#191d24}
.sum td{font-size:15px}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;white-space:nowrap}
.b-enc{background:#173d24;color:#7ee29a}.b-skip{background:#3a3325;color:#e2c97e}.b-err{background:#43201f;color:#ff9c99}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px;margin:12px 0}
.card{background:#1b2027;border:1px solid #2c333d;border-radius:8px;padding:10px}
.card video{width:100%;max-height:240px;background:#000;border-radius:4px}
.card .meta{font-size:12px;color:#9aa7b5;margin:6px 0;word-break:break-all}
.card .name{font-size:13px;font-weight:600;word-break:break-all}
.btn{background:#2a3340;color:#dde3ea;border:1px solid #3d4a5c;border-radius:6px;padding:6px 14px;cursor:pointer;font-size:13px}
.btn:hover{background:#37424f}
.top{position:sticky;top:0;background:#14171cee;padding:10px 0;z-index:9;border-bottom:1px solid #2c333d}
.small{font-size:12px;color:#8b98a7}
details{margin:10px 0} summary{cursor:pointer;font-size:15px;color:#6db3ff}
label.ex{font-size:12px;color:#e2c97e;cursor:pointer}
'''

JS = '''
function upd(){document.getElementById('cnt').textContent=document.querySelectorAll('input.ex:checked').length;}
function toggleSec(id,el){document.querySelectorAll('#'+id+' input.ex').forEach(c=>{c.checked=el.checked});upd();}
function saveExcl(){
 const paths=[...document.querySelectorAll('input.ex:checked')].map(c=>c.dataset.path);
 if(!paths.length && !confirm('Ничего не отмечено. Сохранить пустой список (снять все исключения)?'))return;
 const blob=new Blob([JSON.stringify({exclude:paths},null,1)],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='exclusions.json';
 document.body.appendChild(a);a.click();a.remove();
 alert('Файл exclusions.json сохранён (обычно в папку Загрузки). Теперь в программе нажмите «Загрузить исключения» и выберите его.');
}
function copyPath(p){
 const t=document.createElement('textarea');t.value=p;document.body.appendChild(t);t.select();
 try{document.execCommand('copy');}catch(e){}
 t.remove();
}
'''


def esc(s):
    return html.escape(str(s))


def uri(p):
    try:
        return Path(p).resolve().as_uri()
    except Exception:
        return '#'


def link_file(p, text=None):
    return '<a href="' + uri(p) + '" target="_blank">' + esc(text or os.path.basename(p)) + '</a>'


def link_dir(p):
    return '<a href="' + uri(p) + '" target="_blank">папка</a>'


def badge(it):
    if it['action'] == 'encode':
        return '<span class="badge b-enc">в сжатие</span>'
    return '<span class="badge b-skip">пропуск: ' + esc(it['reason']) + '</span>'


def video_card(it):
    u = uri(it['path'])
    rotated = ' (повёрнуто)' if abs(it['rot']) % 180 > 45 else ''
    copy_js = json.dumps(it['path'])
    return ('<div class="card">'
            '<div class="name">' + esc(it['name']) + '</div>'
            '<video controls preload="none" src="' + u + '"></video>'
            '<div class="meta">' + str(it['dw']) + '×' + str(it['dh']) + rotated + ' · ' + it['codec'].upper() +
            ' · ' + human(it['size']) + ' · ' + dur_str(it['dur']) + ' · ' + str(it['bitrate'] // 1000) +
            ' кбит/с · ' + esc(it['creation'][:10]) + '</div>'
            '<div class="meta">' + esc(it['folder']) + '</div>'
            '<div>' + badge(it) + ' &nbsp; ' + link_file(it['path'], 'открыть файл') + ' · ' + link_dir(it['folder']) +
            ' · <a href="javascript:void(0)" onclick="copyPath(' + esc(copy_js) + ')">копировать путь</a></div>'
            '<div style="margin-top:6px"><label class="ex"><input type="checkbox" class="ex" data-path="' +
            esc(it['path']) + '" onchange="upd()"> исключить (не сжимать)</label></div></div>')


def row_simple(it):
    return ('<tr><td>' + link_file(it['path']) + '</td><td>' + esc(it['folder']) + '</td>'
            '<td>' + it['category'] + ' ' + str(it['dw']) + '×' + str(it['dh']) + '</td><td>' + esc(it['codec']) + '</td>'
            '<td>' + human(it['size']) + '</td><td>' + dur_str(it['dur']) + '</td>'
            '<td>' + (str(it['bitrate'] // 1000) if it['bitrate'] else '?') + '</td><td>' + badge(it) + '</td></tr>')


HEAD_ROW = '<tr><th>Файл</th><th>Папка</th><th>Разрешение</th><th>Кодек</th><th>Размер</th><th>Длит.</th><th>кбит/с</th><th>Статус</th></tr>'


def build_scan_report(inv, st, report_path):
    items = inv['items']
    enc = [i for i in items if i['action'] == 'encode']
    skip = [i for i in items if i['action'] == 'skip']
    sz_all = sum(i['size'] for i in items)
    sz_enc = sum(i['size'] for i in enc)
    est_new = sum(i['size'] * est_factor(i) for i in enc)
    dur_enc = sum(i['dur'] or 0 for i in enc)
    speed_map = {'4K': 1.6, '2K': 3.0, 'FullHD': 6.0, 'HD': 9.0, 'SD': 12.0}
    hours = sum((i['dur'] or 0) / speed_map[i['category']] for i in enc) / max(1, st['jobs']) / 3600
    p = []
    p.append("<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'><title>VideoShrink — анализ</title>")
    p.append('<style>' + CSS + '</style><script>' + JS + '</script></head><body>')
    p.append("<div class='top'><b>VideoShrink — отчёт анализа</b> &nbsp; "
             "<button class='btn' onclick='saveExcl()'>Сохранить файл исключений</button>"
             " &nbsp; отмечено: <b id='cnt'>0</b> &nbsp; <span class='small'>Отметьте ненужное → сохраните exclusions.json → "
             "в программе «Загрузить исключения». Само удаление файлов делайте вручную в проводнике.</span></div>")
    p.append('<h1>Анализ архива — ' + esc(inv['ts']) + '</h1><table class="sum">')
    p.append('<tr><td>Всего видео</td><td><b>' + str(len(items)) + '</b> шт, ' + human(sz_all) + '</td></tr>')
    p.append('<tr><td>Пойдёт в сжатие</td><td><b>' + str(len(enc)) + '</b> шт, ' + human(sz_enc) + ', длительность ' + dur_str(dur_enc) + '</td></tr>')
    p.append('<tr><td>Пропускается (уже эффективно / мелко / HDR)</td><td>' + str(len(skip)) + ' шт, ' + human(sz_all - sz_enc) + '</td></tr>')
    p.append('<tr><td>Фото и прочее (не трогаются)</td><td>' + str(inv['others_n']) + ' шт, ' + human(inv['others_sz']) + '</td></tr>')
    p.append('<tr><td>Ожидаемая экономия (грубая оценка)</td><td><b>≈ ' + human(sz_enc - est_new) + '</b> (сжимаемая часть станет ≈ ' + human(est_new) + ')</td></tr>')
    p.append('<tr><td>Примерное время сжатия (RTX 3080, потоков: ' + str(st['jobs']) + ')</td><td>≈ ' + f'{hours:.1f}' + ' ч</td></tr>')
    p.append('<tr><td>Ошибок чтения</td><td>' + str(len(inv['errors'])) + '</td></tr></table>')
    p.append("<p class='small'>Настройки: CQ=" + str(st['cq']) + ' (меньше = лучше качество, больше файл), пропуск HDR: ' +
             ('да' if st['skip_hdr'] else 'нет') + ', даунскейл &gt;FullHD: ' + ('да' if st['downscale'] else 'нет') +
             '.<br>Если встроенный плеер не играет файл (старый AVI/WMV) — «открыть файл» или «копировать путь» → обычный плеер. '
             'HEVC/AV1-превью играет в Chrome/Edge на вашей видеокарте.</p>')
    for cat, opened in (('4K', True), ('2K', True), ('FullHD', False)):
        group = sorted([i for i in items if i['category'] == cat], key=lambda x: -x['size'])
        if not group:
            continue
        gsz = sum(i['size'] for i in group)
        p.append('<h2>' + cat + ': ' + str(len(group)) + ' шт, ' + human(gsz) + '</h2>')
        p.append("<details " + ('open' if opened else '') + " id='sec" + cat + "'><summary>Показать/скрыть карточки · "
                 "<label class='ex' onclick='event.stopPropagation()'><input type='checkbox' onchange=\"toggleSec('sec" + cat + "',this)\"> отметить все в блоке</label></summary>")
        p.append("<div class='grid'>" + ''.join(video_card(i) for i in group) + '</div></details>')
    p.append('<h2>В сжатие — полный список (' + str(len(enc)) + ')</h2><details open><summary>Таблица</summary><table>' + HEAD_ROW)
    p.extend(row_simple(i) for i in sorted(enc, key=lambda x: -x['size']))
    p.append('</table></details>')
    reasons = {}
    for i in skip:
        reasons[i['reason']] = reasons.get(i['reason'], 0) + 1
    p.append('<h2>Пропускается (' + str(len(skip)) + ')</h2><p>' +
             ' · '.join(esc(k) + ': <b>' + str(v) + '</b>' for k, v in sorted(reasons.items(), key=lambda x: -x[1])) + '</p>')
    p.append('<details><summary>Таблица пропущенных</summary><table>' + HEAD_ROW)
    p.extend(row_simple(i) for i in sorted(skip, key=lambda x: -x['size']))
    p.append('</table></details>')
    if inv['errors']:
        p.append('<h2>Ошибки чтения</h2><table><tr><th>Файл</th><th>Ошибка</th></tr>')
        p.extend('<tr><td>' + link_file(e['path']) + '</td><td>' + esc(e['error']) + '</td></tr>' for e in inv['errors'])
        p.append('</table>')
    p.append('</body></html>')
    Path(report_path).write_text(''.join(p), encoding='utf-8')

# ============================ СЖАТИЕ ============================

def plan_target(src, out_root, used):
    """D:\Phone\DCIM\a.mov -> <out>\D\Phone\DCIM\a.mp4 (структура сохраняется, диски не путаются)."""
    drive, rest = ntpath.splitdrive(str(src))
    label = re.sub(r'[^\w\-.]', '_', drive.strip('\\/:')) or 'disk'
    parts = [x for x in rest.replace('/', '\\').split('\\') if x]
    stem = os.path.splitext(parts[-1])[0] if parts else 'video'
    folder = Path(out_root).joinpath(label, *parts[:-1])
    target = folder / (stem + '.mp4')
    n = 1
    while norm(target) in used:
        target = folder / (stem + '_' + str(n) + '.mp4')
        n += 1
    used.add(norm(target))
    return target


def build_cmd(it, st, ffmpeg, tmp, hw, mode='full'):
    """mode: 'full' — NVENC со всеми улучшениями качества; 'simple' — NVENC базовый
    (для старых драйверов); 'cpu' — libx265 на процессоре (медленный резерв)."""
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-y']
    if hw and mode != 'cpu':
        cmd += ['-hwaccel', 'cuda']            # декод на GPU, кадры в RAM (надёжно с поворотом)
    cmd += ['-i', it['path'], '-map', '0:' + str(it['v_index']), '-map', '0:a?',
            '-map_metadata', '0', '-map_chapters', '0', '-sn', '-dn']
    ten = ('10' in it['pix_fmt']) or it['hdr10']
    vf = []
    if st['downscale'] and max(it['dw'], it['dh']) > 1920:
        vf.append('scale=1920:-2' if it['dw'] >= it['dh'] else 'scale=-2:1920')
    if mode == 'cpu':
        cmd += ['-c:v', 'libx265', '-preset', 'veryfast', '-crf', str(max(20, st['cq'] - 2))]
        vf.append('format=yuv420p10le' if ten else 'format=yuv420p')
        if ten:
            cmd += ['-profile:v', 'main10']
    else:
        cmd += ['-c:v', 'hevc_nvenc', '-cq', str(st['cq']), '-b:v', '0']
        cmd += NV_FULL if mode == 'full' else NV_SIMPLE
        if ten:
            vf.append('format=p010le')
            cmd += ['-profile:v', 'main10']
        else:
            vf.append('format=nv12|yuv420p')
            cmd += ['-profile:v', 'main']
    cmd += ['-vf', ','.join(vf)]
    if it['hdr10'] and not st['skip_hdr']:
        cmd += ['-color_primaries', 'bt2020', '-color_trc', 'smpte2084', '-colorspace', 'bt2020nc']
    if it['acodecs'] and all(c in COPY_AUDIO for c in it['acodecs']):
        cmd += ['-c:a', 'copy']
    else:
        cmd += ['-c:a', 'aac', '-b:a', '256k' if it['ach'] > 2 else '160k']
    cmd += ['-tag:v', 'hvc1', '-movflags', '+faststart+use_metadata_tags', '-max_muxing_queue_size', '1024',
            '-progress', 'pipe:1', '-nostats', str(tmp)]
    return cmd


def run_ffmpeg(cmd, dur, cancel, procs, on_prog):
    """Запуск с разбором прогресса. Возвращает (rc, хвост_stderr)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding='utf-8', errors='replace', creationflags=CF)
    with procs[1]:
        procs[0].add(proc)
    err = deque(maxlen=40)

    def drain():
        for line in proc.stderr:
            err.append(line.rstrip())
    t = threading.Thread(target=drain, daemon=True)
    t.start()
    last = 0.0
    try:
        for line in proc.stdout:
            if cancel.is_set():
                proc.kill()
                break
            line = line.strip()
            if '=' not in line:
                continue
            k, v = line.split('=', 1)
            now = time.time()
            if k == 'out_time_us' and dur and now - last > 0.4:
                try:
                    pct = max(0.0, min(100.0, int(v) / 1e6 / dur * 100))
                    on_prog(pct, None)
                    last = now
                except ValueError:
                    pass
            elif k == 'speed':
                on_prog(None, v.strip())
        proc.wait()
        t.join(timeout=5)
    finally:
        with procs[1]:
            procs[0].discard(proc)
    return proc.returncode, '\n'.join(err)[-1200:]


def encode_one(it, target, st, tools, cancel, state, slock, msg, procs, idx, total, runtime, rlock):
    ffmpeg, ffprobe = tools
    key = norm(it['path'])
    tmp = target.with_name(target.stem + '.part.mp4')
    name = it['name']

    def finish(status, reason='', out_size=0):
        with slock:
            state['files'][key] = dict(sig=it['sig'], status=status, reason=reason,
                                       src_size=it['size'], out_size=out_size,
                                       out=str(target), ts=datetime.now().isoformat(timespec='seconds'))
            save_state(st['output'], state)
        msg('file_done', idx, total, status, name, it['size'], out_size, reason)

    if cancel.is_set():
        return
    if norm(target) == key:
        finish('error', 'целевой путь совпал с исходным (защита)')
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        on_prog = lambda pct, spd: msg('file_prog', pct, spd, name)
        msg('file_start', name, idx, total)
        # --- лестница попыток: NVENC полный -> NVENC упрощённый -> CPU (если разрешён) ---
        with rlock:
            mode0 = runtime['mode']
        if mode0 == 'full':
            attempts = [('full', True), ('simple', False)]
        elif mode0 == 'simple':
            attempts = [('simple', True), ('simple', False)]
        else:
            attempts = []
        if st.get('cpu_fallback'):
            attempts.append(('cpu', False))
        if not attempts:
            finish('error', 'NVENC недоступен. Обновите драйвер NVIDIA (кнопка «Проверка GPU/NVENC») '
                            'или включите галочку «резерв на CPU».')
            return
        rc, err, used = -1, '', None
        for j, (mode, hw) in enumerate(attempts):
            if cancel.is_set():
                break
            if j:
                msg('log', f'{name}: не вышло, пробую режим «{mode}»…')
            rc, err = run_ffmpeg(build_cmd(it, st, ffmpeg, tmp, hw, mode), it['dur'], cancel, procs, on_prog)
            if rc == 0:
                used = mode
                break
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
        if cancel.is_set():
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            return
        if used is None:
            hint = ''
            low = err.lower()
            if ('nvenc' in low or 'function not implemented' in low or 'cannot load' in low
                    or 'invalid argument' in low):
                hint = (' | Похоже, драйвер NVIDIA устарел для этого ffmpeg. Обновите драйвер GeForce, '
                        'перезагрузите ПК и нажмите «Проверка GPU/NVENC».')
            finish('error', err[-600:] + hint)
            return
        if used in ('full', 'simple'):
            with rlock:
                if used == 'full':
                    runtime['fails'] = 0
                else:
                    runtime['fails'] += 1
                    if runtime['mode'] == 'full' and runtime['fails'] >= 3:
                        runtime['mode'] = 'simple'
                        msg('log', 'Полные настройки NVENC стабильно не работают — '
                                   'переключаю весь прогон на упрощённые.')
        # --- проверка результата ---
        out_dur = None
        try:
            raw = probe_file(ffprobe, tmp)
            oi = parse_probe(raw, tmp)
            out_dur = oi['dur'] if oi else None
        except Exception:
            pass
        if it['dur'] and out_dur and abs(it['dur'] - out_dur) > max(0.5, it['dur'] * 0.01):
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            finish('error', f'длительность не совпала: {it["dur"]:.1f} -> {out_dur:.1f} c')
            return
        out_size = tmp.stat().st_size
        if out_size >= it['size'] * 0.90:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            finish('kept_original', f'выигрыш <10% ({human(out_size)} против {human(it["size"])})', it['size'])
            return
        os.replace(tmp, target)
        try: os.utime(target, (it['mtime'], it['mtime']))
        except OSError: pass
        finish('done', '', out_size)
    except Exception as e:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        finish('error', str(e)[:400])


def state_path(out_root):
    return Path(out_root) / '_video_shrink' / 'state.json'


def load_state(out_root):
    try:
        return json.loads(state_path(out_root).read_text(encoding='utf-8'))
    except Exception:
        return {'files': {}}


def save_state(out_root, state):
    try:
        p = state_path(out_root)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass


def encode_worker(inv, st, tools, cancel, msg):
    out_root = Path(st['output'])
    excl = {norm(p) for p in st.get('exclusions', [])}
    state = load_state(out_root)
    slock = threading.Lock()
    procs = (set(), threading.Lock())
    runtime = {'mode': st.get('_nv_mode', 'full'), 'fails': 0}
    rlock = threading.Lock()
    tasks, used = [], set()
    n_resume = n_excl = 0
    for it in inv['items']:
        if it['action'] != 'encode':
            continue
        target = plan_target(it['path'], out_root, used)
        key = norm(it['path'])
        if key in excl:
            n_excl += 1
            continue
        old = state['files'].get(key)
        if old and old.get('sig') == it['sig'] and old.get('status') in ('done', 'kept_original'):
            if old['status'] == 'done' and not os.path.exists(old.get('out', '')):
                pass                      # результат удалили — пережмём заново
            else:
                n_resume += 1
                continue
        tasks.append((it, target))
    total = len(tasks)
    msg('log', f'К сжатию: {total} файлов. Уже готово с прошлого раза: {n_resume}. Исключено вручную: {n_excl}.')
    msg('enc_total', total)
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, st['jobs'])) as ex:
        futs = []
        for i, (it, target) in enumerate(tasks):
            if cancel.is_set():
                break
            futs.append(ex.submit(encode_one, it, target, st, tools, cancel, state, slock, msg,
                                  procs, i + 1, total, runtime, rlock))
        for f in as_completed(futs):
            done += 1
            msg('enc_prog', done, total)
            try:
                f.result()
            except Exception as e:
                msg('log', 'Внутренняя ошибка: ' + str(e)[:300])
    with slock:
        save_state(out_root, state)
    return state

# ============================ ИТОГОВЫЙ ОТЧЁТ ============================

def build_result_report(inv, st, state, report_path):
    excl = {norm(p) for p in st.get('exclusions', [])}
    rows, per_root = [], {}
    enc = [i for i in inv['items'] if i['action'] == 'encode']
    tot_before = tot_after = 0
    n_done = n_kept = n_err = n_excl = n_pend = 0
    for it in enc:
        key = norm(it['path'])
        rec = state['files'].get(key)
        if key in excl:
            status, reason, out, out_size = 'excluded', 'исключено пользователем', '', it['size']
            n_excl += 1
        elif rec and rec.get('sig') == it['sig']:
            status = rec['status']; reason = rec.get('reason', ''); out = rec.get('out', '')
            out_size = rec.get('out_size') or it['size']
            if status == 'done' and not os.path.exists(out):
                status, out_size = 'pending', it['size']
            n_done += status == 'done'; n_kept += status == 'kept_original'
            n_err += status == 'error'; n_pend += status == 'pending'
        else:
            status, reason, out, out_size = 'pending', 'ещё не сжато', '', it['size']
            n_pend += 1
        tot_before += it['size']
        tot_after += out_size if status == 'done' else it['size']
        root = next((s for s in sorted(inv['sources'], key=len, reverse=True)
                     if key.startswith(norm(s) + os.sep) or key == norm(s)), inv['sources'][0] if inv['sources'] else '?')
        g = per_root.setdefault(root, [0, 0, 0])
        g[0] += 1; g[1] += it['size']; g[2] += out_size if status == 'done' else it['size']
        rows.append((it, status, reason, out, out_size))
    saved = tot_before - tot_after
    pct = (saved / tot_before * 100) if tot_before else 0
    p = []
    p.append("<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'><title>VideoShrink — результат</title>")
    p.append('<style>' + CSS + '</style></head><body>')
    p.append('<h1>Результат сжатия — ' + datetime.now().strftime('%d.%m.%Y %H:%M') + '</h1>')
    p.append('<table class="sum">')
    p.append('<tr><td>Сжато успешно</td><td><b>' + str(n_done) + '</b></td></tr>')
    p.append('<tr><td>Оставлен оригинал (выигрыш &lt;10%)</td><td>' + str(n_kept) + '</td></tr>')
    p.append('<tr><td>Исключено вручную</td><td>' + str(n_excl) + '</td></tr>')
    p.append('<tr><td>Ошибки</td><td>' + str(n_err) + '</td></tr>')
    p.append('<tr><td>Ещё не сжато</td><td>' + str(n_pend) + '</td></tr>')
    p.append('<tr><td>Было (сжимаемая часть)</td><td>' + human(tot_before) + '</td></tr>')
    p.append('<tr><td>Стало</td><td><b>' + human(tot_after) + '</b></td></tr>')
    p.append('<tr><td>Сэкономлено</td><td><b>' + human(saved) + f' (−{pct:.1f}%)</b></td></tr></table>')
    p.append('<p class="small">Оригиналы не изменялись. Результаты: ' + esc(st['output']) +
             '. Проверьте выборочно качество, ориентацию и звук, и только потом решайте судьбу оригиналов.</p>')
    p.append('<h2>По исходным папкам</h2><table><tr><th>Папка</th><th>Файлов</th><th>Было</th><th>Стало</th><th>Экономия</th></tr>')
    for root, (n, b, a) in sorted(per_root.items()):
        sv = b - a
        p.append('<tr><td>' + esc(root) + '</td><td>' + str(n) + '</td><td>' + human(b) + '</td><td>' +
                 human(a) + '</td><td>' + human(sv) + (f' (−{sv/b*100:.0f}%)' if b else '') + '</td></tr>')
    p.append('</table>')
    labels = {'done': 'Готово', 'kept_original': 'Оставлен оригинал', 'error': 'Ошибки',
              'excluded': 'Исключено', 'pending': 'Не сжато'}
    for status in ('done', 'kept_original', 'error', 'excluded', 'pending'):
        group = [r for r in rows if r[1] == status]
        if not group:
            continue
        p.append('<h2>' + labels[status] + ' (' + str(len(group)) + ')</h2>')
        opened = ' open' if status in ('done', 'error') else ''
        p.append('<details' + opened + '><summary>Таблица</summary><table>')
        p.append('<tr><th>Оригинал</th><th>Результат</th><th>Было</th><th>Стало</th><th>Δ</th><th>Примечание</th></tr>')
        for it, s, reason, out, out_size in sorted(group, key=lambda r: -r[0]['size']):
            delta = (it['size'] - out_size)
            dstr = (f'−{delta/it["size"]*100:.0f}%' if s == 'done' and it['size'] else '—')
            outcell = link_file(out, os.path.basename(out)) if out and os.path.exists(out) else '—'
            p.append('<tr><td>' + link_file(it['path']) + '</td><td>' + outcell + '</td><td>' +
                     human(it['size']) + '</td><td>' + (human(out_size) if s == 'done' else '—') +
                     '</td><td>' + dstr + '</td><td>' + esc(reason)[:500] + '</td></tr>')
        p.append('</table></details>')
    p.append('</body></html>')
    Path(report_path).write_text(''.join(p), encoding='utf-8')
    return dict(done=n_done, kept=n_kept, err=n_err, excl=n_excl, pend=n_pend,
                before=tot_before, after=tot_after, saved=saved, pct=pct)

# ============================ ГРАФИЧЕСКИЙ ИНТЕРФЕЙС ============================

class App:
    def __init__(self, root):
        self.root = root
        self.st = load_settings()
        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.running = False
        self.inv = None
        self.logfh = None
        root.title('VideoShrink v1.1 — сжатие домашнего видео (HEVC, NVIDIA NVENC)')
        root.geometry('940x820')
        root.minsize(880, 740)
        try:
            ttk.Style().theme_use('vista')
        except Exception:
            pass
        main = ttk.Frame(root, padding=10)
        main.pack(fill='both', expand=True)

        # --- 1. исходные папки ---
        f1 = ttk.LabelFrame(main, text=' 1. Папки с видео (можно несколько, обходятся со всеми подпапками) ', padding=8)
        f1.pack(fill='x')
        lb_fr = ttk.Frame(f1); lb_fr.pack(fill='x')
        self.lb = tk.Listbox(lb_fr, height=5, activestyle='none')
        sb = ttk.Scrollbar(lb_fr, orient='vertical', command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side='left', fill='x', expand=True); sb.pack(side='right', fill='y')
        for s in self.st['sources']:
            self.lb.insert('end', s)
        b1 = ttk.Frame(f1); b1.pack(fill='x', pady=(6, 0))
        ttk.Button(b1, text='Добавить папку…', command=self.add_src).pack(side='left')
        ttk.Button(b1, text='Убрать выбранную', command=self.del_src).pack(side='left', padx=6)

        # --- 2. результат ---
        f2 = ttk.LabelFrame(main, text=' 2. Папка для результатов (может быть на другом диске; оригиналы не трогаются) ', padding=8)
        f2.pack(fill='x', pady=(8, 0))
        self.v_out = tk.StringVar(value=self.st['output'])
        ttk.Entry(f2, textvariable=self.v_out).pack(side='left', fill='x', expand=True)
        ttk.Button(f2, text='Выбрать…', command=self.pick_out).pack(side='left', padx=6)
        ttk.Button(f2, text='Открыть', command=self.open_out).pack(side='left')

        # --- 3. настройки ---
        f3 = ttk.LabelFrame(main, text=' 3. Настройки (по умолчанию — оптимально, можно не трогать) ', padding=8)
        f3.pack(fill='x', pady=(8, 0))
        self.v_cq = tk.IntVar(value=self.st['cq'])
        self.v_jobs = tk.IntVar(value=self.st['jobs'])
        self.v_min = tk.IntVar(value=self.st['min_size_mb'])
        self.v_hdr = tk.BooleanVar(value=self.st['skip_hdr'])
        self.v_ds = tk.BooleanVar(value=self.st['downscale'])
        self.v_cpu = tk.BooleanVar(value=self.st.get('cpu_fallback', False))
        g = ttk.Frame(f3); g.pack(fill='x')
        ttk.Label(g, text='Качество CQ (26–30, меньше = лучше):').grid(row=0, column=0, sticky='w')
        ttk.Spinbox(g, from_=20, to=36, textvariable=self.v_cq, width=5).grid(row=0, column=1, padx=(4, 20))
        ttk.Label(g, text='Параллельных задач:').grid(row=0, column=2, sticky='w')
        ttk.Spinbox(g, from_=1, to=4, textvariable=self.v_jobs, width=5).grid(row=0, column=3, padx=4)
        ttk.Label(g, text='Пропускать файлы меньше (МБ):').grid(row=0, column=4, sticky='w')
        ttk.Spinbox(g, from_=1, to=500, textvariable=self.v_min, width=6).grid(row=0, column=5, padx=4)
        g2 = ttk.Frame(f3); g2.pack(fill='x', pady=(6, 0))
        ttk.Checkbutton(g2, text='Пропускать HDR/10-bit (рекомендуется)', variable=self.v_hdr).pack(side='left')
        ttk.Checkbutton(g2, text='Уменьшать больше FullHD до FullHD (ещё ~2× экономии, теряется разрешение)',
                        variable=self.v_ds).pack(side='left', padx=16)
        g2b = ttk.Frame(f3); g2b.pack(fill='x', pady=(2, 0))
        ttk.Checkbutton(g2b, text='Резерв: если NVENC недоступен — сжимать на процессоре (libx265, ОЧЕНЬ медленно)',
                        variable=self.v_cpu).pack(side='left')
        g3 = ttk.Frame(f3); g3.pack(fill='x', pady=(6, 0))
        self.lbl_excl = ttk.Label(g3, text='')
        self.lbl_excl.pack(side='left')
        ttk.Button(g3, text='Загрузить исключения…', command=self.load_excl).pack(side='left', padx=6)
        ttk.Button(g3, text='Сбросить', command=self.clear_excl).pack(side='left')
        g4 = ttk.Frame(f3); g4.pack(fill='x', pady=(6, 0))
        ttk.Label(g4, text='Папка с ffmpeg.exe (если не в PATH):').pack(side='left')
        self.v_ff = tk.StringVar(value=self.st['ffmpeg_dir'])
        ttk.Entry(g4, textvariable=self.v_ff, width=40).pack(side='left', padx=4)
        ttk.Button(g4, text='Выбрать…', command=self.pick_ff).pack(side='left')
        self.lbl_ff = ttk.Label(g4, text='')
        self.lbl_ff.pack(side='left', padx=8)
        self.upd_excl_lbl()
        self.check_ff()

        # --- кнопки запуска ---
        fr = ttk.Frame(main); fr.pack(fill='x', pady=10)
        self.btn_scan = ttk.Button(fr, text='ШАГ 1. Анализ + отчёт (ничего не меняет)', command=self.start_scan)
        self.btn_scan.pack(side='left', ipadx=8, ipady=6)
        self.btn_enc = ttk.Button(fr, text='ШАГ 2. Сжать (по результатам анализа)', command=self.start_encode)
        self.btn_enc.pack(side='left', padx=10, ipadx=8, ipady=6)
        self.btn_stop = ttk.Button(fr, text='СТОП', command=self.stop, state='disabled')
        self.btn_stop.pack(side='left', ipadx=8, ipady=6)
        self.btn_gpu = ttk.Button(fr, text='Проверка GPU/NVENC', command=self.gpu_test)
        self.btn_gpu.pack(side='left', padx=10, ipadx=8, ipady=6)

        # --- прогресс ---
        fp = ttk.Frame(main); fp.pack(fill='x')
        self.lbl_phase = ttk.Label(fp, text='Готов к работе. Начните с ШАГА 1.', font=('Segoe UI', 10, 'bold'))
        self.lbl_phase.pack(anchor='w')
        self.bar_all = ttk.Progressbar(fp, maximum=100)
        self.bar_all.pack(fill='x', pady=(2, 6))
        self.lbl_file = ttk.Label(fp, text='')
        self.lbl_file.pack(anchor='w')
        self.bar_file = ttk.Progressbar(fp, maximum=100)
        self.bar_file.pack(fill='x', pady=(2, 6))

        # --- журнал ---
        fl = ttk.LabelFrame(main, text=' Журнал ', padding=4)
        fl.pack(fill='both', expand=True)
        self.log = scrolledtext.ScrolledText(fl, height=12, state='disabled', wrap='none',
                                             font=('Consolas', 9), background='#101418', foreground='#c8d2dc')
        self.log.pack(fill='both', expand=True)
        root.protocol('WM_DELETE_WINDOW', self.on_close)
        root.after(100, self.poll)

    # ---------- обработчики ----------
    def add_src(self):
        d = filedialog.askdirectory(title='Папка с видео')
        if d:
            d = os.path.normpath(d)
            if d not in self.lb.get(0, 'end'):
                self.lb.insert('end', d)

    def del_src(self):
        for i in reversed(self.lb.curselection()):
            self.lb.delete(i)

    def pick_out(self):
        d = filedialog.askdirectory(title='Куда сохранять результаты')
        if d:
            self.v_out.set(os.path.normpath(d))

    def open_out(self):
        p = self.v_out.get().strip()
        if p and os.path.isdir(p):
            if os.name == 'nt':
                os.startfile(p)
            else:
                webbrowser.open(Path(p).as_uri())

    def pick_ff(self):
        d = filedialog.askdirectory(title='Папка, где лежат ffmpeg.exe и ffprobe.exe (обычно bin)')
        if d:
            self.v_ff.set(os.path.normpath(d))
            self.check_ff()

    def check_ff(self):
        try:
            resolve_tools(self.sync_settings(save=False))
            self.lbl_ff.configure(text='✓ найдено', foreground='green')
        except Exception:
            self.lbl_ff.configure(text='✗ не найдено', foreground='red')

    def load_excl(self):
        p = filedialog.askopenfilename(title='Файл exclusions.json из отчёта',
                                       filetypes=[('JSON', '*.json'), ('Все файлы', '*.*')])
        if not p:
            return
        try:
            data = json.loads(Path(p).read_text(encoding='utf-8'))
            lst = data.get('exclude', data) if isinstance(data, dict) else data
            self.st['exclusions'] = [str(x) for x in lst]
            self.upd_excl_lbl(); save_settings(self.st)
            self.log_line(f'Загружено исключений: {len(self.st["exclusions"])}')
        except Exception as e:
            messagebox.showerror('Исключения', f'Не удалось прочитать файл:\n{e}')

    def clear_excl(self):
        self.st['exclusions'] = []
        self.upd_excl_lbl(); save_settings(self.st)

    def upd_excl_lbl(self):
        self.lbl_excl.configure(text=f'Исключений: {len(self.st.get("exclusions", []))}')

    def sync_settings(self, save=True):
        st = self.st
        st['sources'] = list(self.lb.get(0, 'end'))
        st['output'] = self.v_out.get().strip()
        st['ffmpeg_dir'] = self.v_ff.get().strip()
        for var, key in ((self.v_cq, 'cq'), (self.v_jobs, 'jobs'), (self.v_min, 'min_size_mb')):
            try:
                st[key] = int(var.get())
            except Exception:
                pass
        st['skip_hdr'] = bool(self.v_hdr.get())
        st['downscale'] = bool(self.v_ds.get())
        st['cpu_fallback'] = bool(self.v_cpu.get())
        if save:
            save_settings(st)
        return st

    def validate(self):
        st = self.sync_settings()
        srcs = [s for s in st['sources'] if os.path.isdir(s)]
        if not srcs:
            messagebox.showwarning('Нет папок', 'Добавьте хотя бы одну существующую папку с видео.')
            return None
        if len(srcs) != len(st['sources']):
            messagebox.showwarning('Папки', 'Некоторые папки недоступны и будут пропущены.')
        st['sources'] = srcs
        if not st['output']:
            messagebox.showwarning('Нет результата', 'Укажите папку для результатов (можно на другом диске).')
            return None
        o = norm(st['output'])
        for s in srcs:
            sn = norm(s)
            if o == sn or o.startswith(sn + os.sep) or sn.startswith(o + os.sep):
                messagebox.showerror('Папки пересекаются',
                                     'Папка результатов не должна находиться внутри папок с видео (и наоборот).\n'
                                     'Выберите другое место.')
                return None
        Path(st['output']).mkdir(parents=True, exist_ok=True)
        (Path(st['output']) / '_video_shrink').mkdir(exist_ok=True)
        return st

    def workdir(self):
        return Path(self.st['output']) / '_video_shrink'

    # ---------- запуск ----------
    def set_running(self, on):
        self.running = on
        state = 'disabled' if on else 'normal'
        self.btn_scan.configure(state=state)
        self.btn_enc.configure(state=state)
        self.btn_gpu.configure(state=state)
        self.btn_stop.configure(state='normal' if on else 'disabled')

    def start_scan(self):
        st = self.validate()
        if not st or self.running:
            return
        try:
            tools = resolve_tools(st)
        except Exception as e:
            messagebox.showerror('ffmpeg', str(e)); return
        self.cancel.clear(); self.set_running(True)
        self.open_logfile()
        threading.Thread(target=self._scan_thread, args=(st, tools), daemon=True).start()

    def start_encode(self):
        st = self.validate()
        if not st or self.running:
            return
        try:
            tools = resolve_tools(st)
        except Exception as e:
            messagebox.showerror('ffmpeg', str(e)); return
        self.cancel.clear(); self.set_running(True)
        self.open_logfile()
        threading.Thread(target=self._enc_thread, args=(st, tools), daemon=True).start()

    def gpu_test(self):
        if self.running:
            return
        st = self.sync_settings()
        try:
            tools = resolve_tools(st)
        except Exception as e:
            messagebox.showerror('ffmpeg', str(e)); return
        self.cancel.clear(); self.set_running(True)
        self.lbl_phase.configure(text='Проверяю NVENC (пробное сжатие 1 секунды видео)…')
        threading.Thread(target=self._gpu_thread, args=(tools,), daemon=True).start()

    def stop(self):
        self.cancel.set()
        self.lbl_phase.configure(text='Останавливаю… текущие кодирования прерываются')
        self.btn_stop.configure(state='disabled')

    def open_logfile(self):
        try:
            self.logfh = open(self.workdir() / 'run.log', 'a', encoding='utf-8')
        except Exception:
            self.logfh = None

    # ---------- рабочие потоки ----------
    def msg(self, kind, *a):
        self.q.put((kind, a))

    def prev_items(self):
        try:
            inv = json.loads((self.workdir() / 'inventory.json').read_text(encoding='utf-8'))
            return {norm(i['path']): i for i in inv.get('items', [])}
        except Exception:
            return {}

    def do_scan(self, st, tools):
        self.msg('phase', 'Анализ архива…')
        inv = scan_worker(st['sources'], st, tools, self.cancel, self.msg, self.prev_items())
        self.inv = inv
        try:
            (self.workdir() / 'inventory.json').write_text(json.dumps(inv, ensure_ascii=False), encoding='utf-8')
        except Exception as e:
            self.msg('log', 'Не удалось сохранить inventory.json: ' + str(e))
        rep = self.workdir() / 'report_scan.html'
        build_scan_report(inv, st, rep)
        self.msg('report', str(rep))
        return inv

    def _scan_thread(self, st, tools):
        try:
            inv = self.do_scan(st, tools)
            enc = [i for i in inv['items'] if i['action'] == 'encode']
            head = 'Анализ остановлен, отчёт частичный.' if self.cancel.is_set() else 'Анализ готов.'
            s = f'{head} Видео: {len(inv["items"])}, в сжатие: {len(enc)} ({human(sum(i["size"] for i in enc))}).\nОтчёт открыт в браузере.'
            self.msg('finished', 'scan', s)
        except Exception as e:
            self.msg('fatal', f'Анализ прерван: {e}')

    def _gpu_thread(self, tools):
        try:
            drv = gpu_driver_version()
            self.msg('log', 'Драйвер NVIDIA: ' + (drv or 'не определён (nvidia-smi не найден)'))
            mode, err = nvenc_selftest(tools[0])
            if mode == 'full':
                s = 'NVENC работает, доступны полные настройки качества. Всё готово к сжатию.'
            elif mode == 'simple':
                s = ('NVENC работает с упрощёнными настройками (полные не поддержаны текущим драйвером).\n'
                     'Сжимать можно уже сейчас — качество почти то же.\n'
                     'Для максимального качества/скорости обновите драйвер NVIDIA.')
            else:
                s = ('NVENC НЕ запускается. Чаще всего причина — устаревший драйвер NVIDIA:\n'
                     'ffmpeg 9.x требует свежий драйвер GeForce.\n\n'
                     'Что сделать:\n'
                     '1. Обновите драйвер (NVIDIA App / GeForce Experience или nvidia.com/drivers,\n'
                     '   RTX 3080, Game Ready или Studio).\n'
                     '2. Перезагрузите ПК и снова нажмите «Проверка GPU/NVENC».\n\n'
                     'Если обновиться нельзя — включите галочку «Резерв на CPU» (медленно).\n\n'
                     'Текст ошибки ffmpeg:\n' + err[-400:])
            self.msg('finished', 'test', s)
        except Exception as e:
            self.msg('fatal', f'Проверка GPU не удалась: {e}')

    def _enc_thread(self, st, tools):
        try:
            drv = gpu_driver_version()
            self.msg('log', 'Драйвер NVIDIA: ' + (drv or 'не определён (nvidia-smi не найден)'))
            mode, err = nvenc_selftest(tools[0])
            st['_nv_mode'] = mode
            if mode == 'none' and not st.get('cpu_fallback'):
                self.msg('fatal', 'NVENC не запускается — сжатие остановлено, чтобы не гонять ошибки по всем файлам.\n\n'
                                  'Обновите драйвер NVIDIA (NVIDIA App или nvidia.com/drivers), перезагрузите ПК,\n'
                                  'затем «Проверка GPU/NVENC» и снова ШАГ 2.\n'
                                  'Либо включите галочку «Резерв на CPU» (очень медленно).\n\n'
                                  'Текст ошибки ffmpeg:\n' + err[-400:])
                return
            if mode == 'none':
                self.msg('log', 'NVENC недоступен — работаю на CPU (libx265). Это ОЧЕНЬ медленно.')
            elif mode == 'simple':
                self.msg('log', 'NVENC: полные настройки не поддержаны драйвером — использую упрощённые (качество почти то же).')
            else:
                self.msg('log', 'NVENC: OK, полные настройки качества.')
            if self.inv is None:
                try:
                    self.inv = json.loads((self.workdir() / 'inventory.json').read_text(encoding='utf-8'))
                    self.msg('log', 'Использую сохранённый анализ (inventory.json).')
                except Exception:
                    self.inv = self.do_scan(st, tools)
            for it in self.inv['items']:               # пересчитать решения под текущие настройки
                it['action'], it['reason'] = decide(it, st)
            self.msg('phase', 'Сжатие… Можно идти пить чай.')
            state = encode_worker(self.inv, st, tools, self.cancel, self.msg)
            rep = self.workdir() / 'report_result.html'
            summ = build_result_report(self.inv, st, state, rep)
            self.msg('report', str(rep))
            if self.cancel.is_set():
                s = 'Остановлено пользователем. Прогресс сохранён — следующий запуск продолжит с того же места.'
            else:
                s = (f'Готово! Сжато: {summ["done"]}, оставлено как есть: {summ["kept"]}, '
                     f'исключено: {summ["excl"]}, ошибок: {summ["err"]}.\n'
                     f'Было {human(summ["before"])} → стало {human(summ["after"])} '
                     f'(сэкономлено {human(summ["saved"])}, −{summ["pct"]:.1f}%).\n'
                     f'Итоговый отчёт открыт в браузере. Оригиналы не тронуты.')
            self.msg('finished', 'encode', s)
        except Exception as e:
            self.msg('fatal', f'Сжатие прервано: {e}')

    # ---------- очередь сообщений ----------
    def log_line(self, text):
        line = time.strftime('%H:%M:%S ') + text
        self.log.configure(state='normal')
        self.log.insert('end', line + '\n')
        if int(self.log.index('end-1c').split('.')[0]) > 2500:
            self.log.delete('1.0', '500.0')
        self.log.see('end')
        self.log.configure(state='disabled')
        if self.logfh:
            try:
                self.logfh.write(line + '\n'); self.logfh.flush()
            except Exception:
                pass

    def poll(self):
        try:
            for _ in range(200):
                kind, a = self.q.get_nowait()
                if kind == 'log':
                    self.log_line(a[0])
                elif kind == 'phase':
                    self.lbl_phase.configure(text=a[0])
                elif kind == 'scan_prog':
                    i, total = a
                    self.bar_all.configure(maximum=max(1, total), value=i)
                    self.lbl_phase.configure(text=f'Анализ: {i}/{total}')
                elif kind == 'enc_total':
                    self.bar_all.configure(maximum=max(1, a[0]), value=0)
                elif kind == 'enc_prog':
                    self.bar_all.configure(maximum=max(1, a[1]), value=a[0])
                    self.lbl_phase.configure(text=f'Сжатие: {a[0]}/{a[1]} файлов')
                elif kind == 'file_start':
                    name, idx, total = a
                    self.bar_file.configure(value=0)
                    self.lbl_file.configure(text=f'[{idx}/{total}] {name}')
                elif kind == 'file_prog':
                    pct, spd, name = a
                    if pct is not None:
                        self.bar_file.configure(value=pct)
                    if spd:
                        self.lbl_file.configure(text=f'{name} · {pct:.0f}% · скорость {spd}' if pct is not None else f'{name} · скорость {spd}')
                elif kind == 'file_done':
                    idx, total, status, name, src, out, reason = a
                    if status == 'done':
                        self.log_line(f'✓ {name}: {human(src)} → {human(out)} (−{(1-out/src)*100:.0f}%)')
                    elif status == 'kept_original':
                        self.log_line(f'≈ {name}: оставлен оригинал ({reason})')
                    elif status == 'error':
                        self.log_line(f'✗ {name}: ОШИБКА {reason[:200]}')
                elif kind == 'report':
                    try:
                        webbrowser.open(Path(a[0]).as_uri())
                    except Exception:
                        pass
                elif kind == 'finished':
                    self.set_running(False)
                    self.lbl_phase.configure(text='Готово.' if not self.cancel.is_set() else 'Остановлено.')
                    if self.logfh:
                        try: self.logfh.close()
                        except Exception: pass
                        self.logfh = None
                    messagebox.showinfo('VideoShrink', a[1])
                elif kind == 'fatal':
                    self.set_running(False)
                    self.lbl_phase.configure(text='Ошибка.')
                    if self.logfh:
                        try: self.logfh.close()
                        except Exception: pass
                        self.logfh = None
                    messagebox.showerror('VideoShrink', a[0])
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def on_close(self):
        if self.running:
            if not messagebox.askyesno('Идёт работа', 'Процесс ещё идёт. Остановить и выйти?'):
                return
            self.cancel.set()
            self.sync_settings()
            self.root.after(1500, self.root.destroy)
        else:
            self.sync_settings()
            self.root.destroy()


def main():
    if tk is None:
        if os.name == 'nt':
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, 'Не найден tkinter. Установите Python с python.org (галочка tcl/tk).',
                                             'VideoShrink', 0x10)
        else:
            print('tkinter не найден')
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
