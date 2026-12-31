# -*- coding: utf-8 -*-
"""
VideoShrink Suite — ядро: анализ архива, решение о сжатии, кодирование (NVENC/CPU),
состояние (state.json). Оригиналы НИКОГДА не изменяются.
"""
import os
import re
import json
import time
import threading
import subprocess
import ntpath
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import deque

from .common import (MB, CF, VIDEO_EXTS, norm, human, dur_str, classify)

SKIP_CODECS = {"hevc", "av1", "vp9"}          # уже эффективные — не трогаем
COPY_AUDIO = {"aac", "mp3"}                   # эти аудиодорожки копируем без потерь
HDR_TRC = {"smpte2084", "arib-std-b67"}

NV_FULL = ['-preset', 'p6', '-tune', 'hq', '-rc', 'vbr', '-multipass', 'qres',
           '-bf', '3', '-b_ref_mode', 'middle', '-spatial-aq', '1', '-temporal-aq', '1',
           '-aq-strength', '8', '-rc-lookahead', '32']
NV_SIMPLE = ['-preset', 'p5', '-rc', 'vbr']


def gpu_driver_version():
    """Версия драйвера NVIDIA через nvidia-smi."""
    exe = shutil_exe = __import__('shutil').which('nvidia-smi')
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


# ============================ АНАЛИЗ ============================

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
        try:
            rot = float((vs.get("tags") or {}).get("rotate") or 0)
        except Exception:
            rot = 0.0
    dw, dh = (h, w) if abs(rot) % 180 > 45 else (w, h)
    fps = 0.0
    for key in ("r_frame_rate", "avg_frame_rate"):
        try:
            a, b = (vs.get(key) or "0/0").split("/")
            if float(b):
                fps = float(a) / float(b)
            if fps > 0:
                break
        except Exception:
            pass
    br = float(fmt.get("bit_rate") or vs.get("bit_rate") or 0)
    if not br and dur:
        br = size * 8 / dur
    bpp = br / (w * h * fps) if (w and h and fps) else None
    pix = vs.get("pix_fmt") or ""
    ct, cp = vs.get("color_transfer") or "", vs.get("color_primaries") or ""
    dovi = any("DOVI" in (sd.get("side_data_type") or "") for sd in sds)
    hdr10 = ct in HDR_TRC or (cp == "bt2020" and ("10" in pix or "p010" in pix))
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    try:
        # на Windows st_ctime — это время СОЗДАНИЯ файла; на других ОС не используется
        ctime = os.stat(path).st_ctime if os.name == 'nt' else mtime
    except OSError:
        ctime = mtime
    return dict(path=str(path), name=os.path.basename(str(path)),
                ctime=ctime,
                folder=os.path.dirname(str(path)),
                size=size, mtime=mtime, sig=f"{size}:{int(mtime)}", dur=dur,
                codec=vs.get("codec_name") or "?", v_index=vi, w=w, h=h, dw=dw, dh=dh,
                rot=rot, fps=round(fps, 3), bitrate=int(br),
                bpp=round(bpp, 4) if bpp else None,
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
    if it["codec"] == "h264":
        return 0.40
    if it["codec"] in {"mpeg4", "msmpeg4v3", "msmpeg4v2", "wmv3", "vc1", "flv1", "mjpeg",
                       "mpeg2video", "mpeg1video"}:
        return 0.30
    return 0.50


def scan_worker(sources, st, tools, cancel, msg, prev_items=None):
    """Обход папок + ffprobe. Возвращает inventory dict."""
    _, ffprobe = tools
    prev_items = prev_items or {}
    items, errors, seen = [], [], set()
    others_n, others_sz = 0, 0
    files = []
    out_key = norm(st["output"]) if st["output"] else None
    for src in sources:
        for root, dirs, names in os.walk(src):
            if cancel.is_set():
                break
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
        if cancel.is_set():
            break
        k = norm(p)
        try:
            sz = os.path.getsize(p)
            mt = int(os.path.getmtime(p))
            sig = f"{sz}:{mt}"
            old = prev_items.get(k)
            if old and old.get("sig") == sig and old.get("codec"):
                it = dict(old)
                it["path"] = p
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
            msg("log", f"Анализ: {i + 1}/{total}")
    inv = dict(ts=datetime.now().isoformat(timespec="seconds"), items=items, errors=errors,
               others_n=others_n, others_sz=others_sz, sources=list(sources))
    msg("log", f"Анализ завершён: {len(items)} видео, ошибок чтения: {len(errors)}")
    return inv


# ============================ СЖАТИЕ ============================

def plan_target(src, out_root, used):
    """D:\\Phone\\DCIM\\a.mov -> <out>\\D\\Phone\\DCIM\\a.mp4 (структура сохраняется)."""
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
    """mode: 'full' — NVENC со всеми улучшениями; 'simple' — NVENC базовый;
    'cpu' — libx265 на процессоре (медленный резерв)."""
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-y']
    if hw and mode != 'cpu':
        cmd += ['-hwaccel', 'cuda']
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
        cmd += ['-color_primaries', 'bt2020', '-color_trc', 'smpte2084',
                '-colorspace', 'bt2020nc']
    if it['acodecs'] and all(c in COPY_AUDIO for c in it['acodecs']):
        cmd += ['-c:a', 'copy']
    else:
        cmd += ['-c:a', 'aac', '-b:a', '256k' if it['ach'] > 2 else '160k']
    cmd += ['-tag:v', 'hvc1', '-movflags', '+faststart+use_metadata_tags',
            '-max_muxing_queue_size', '1024', '-progress', 'pipe:1', '-nostats', str(tmp)]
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


def state_path(out_root):
    return Path(out_root) / '_video_shrink' / 'state.json'


# ============================ ИСТОРИЯ АНАЛИЗА ============================

def save_analysis_history(out_root, inv):
    """Сохраняет анализ в <out>/_video_shrink/analysis/inventory_<дата>.json."""
    try:
        d = Path(out_root) / '_video_shrink' / 'analysis'
        d.mkdir(parents=True, exist_ok=True)
        ts = (inv.get('ts') or datetime.now().isoformat(timespec='seconds')) \
            .replace(':', '-').replace('T', '_')
        (d / f'inventory_{ts}.json').write_text(
            json.dumps(inv, ensure_ascii=False), encoding='utf-8')
        return True
    except Exception:
        return False


def list_analysis_history(out_root):
    """Список сохранённых анализов: [(имя_файла, ts), ...] — новые сверху."""
    try:
        d = Path(out_root) / '_video_shrink' / 'analysis'
        out = []
        for f in sorted(d.glob('inventory_*.json'), reverse=True):
            out.append(f.name)
        return out
    except Exception:
        return []


def load_analysis_file(out_root, filename):
    p = Path(out_root) / '_video_shrink' / 'analysis' / filename
    return json.loads(p.read_text(encoding='utf-8'))


def delete_analysis_file(out_root, filename):
    p = Path(out_root) / '_video_shrink' / 'analysis' / filename
    if p.exists() and p.parent == Path(out_root) / '_video_shrink' / 'analysis':
        p.unlink()
        return True
    return False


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
    tmp = Path(str(tmp))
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
            finish('error', 'NVENC недоступен. Обновите драйвер NVIDIA (вкладка «Диагностика»), '
                            'или включите галочку «резерв на CPU».')
            return
        rc, err, used = -1, '', None
        for j, (mode, hw) in enumerate(attempts):
            if cancel.is_set():
                break
            if j:
                msg('log', f'{name}: не вышло, пробую режим «{mode}»…')
            rc, err = run_ffmpeg(build_cmd(it, st, ffmpeg, tmp, hw, mode), it['dur'],
                                 cancel, procs, on_prog)
            if rc == 0:
                used = mode
                break
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        if cancel.is_set():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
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
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            finish('error', f'длительность не совпала: {it["dur"]:.1f} -> {out_dur:.1f} c')
            return
        out_size = tmp.stat().st_size
        if out_size >= it['size'] * 0.90:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            finish('kept_original',
                   f'выигрыш <10% ({human(out_size)} против {human(it["size"])})', it['size'])
            return
        os.replace(tmp, target)
        try:
            os.utime(target, (it['mtime'], it['mtime']))
        except OSError:
            pass
        # «Дата создания» файла: сначала реальная дата съёмки из метаданных
        # контейнера (creation_time), затем время создания файла-оригинала.
        # ffmpeg сам этого не делает — используется WinAPI.
        from .common import set_win_creation_time, parse_creation_epoch
        ct = parse_creation_epoch(it.get('creation')) or it.get('ctime') or it.get('mtime')
        set_win_creation_time(target, ct)
        finish('done', '', out_size)
    except Exception as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        finish('error', str(e)[:400])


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
    msg('log', f'К сжатию: {total} файлов. Уже готово с прошлого раза: {n_resume}. '
               f'Исключено вручную: {n_excl}.')
    msg('enc_total', total)
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, st['jobs'])) as ex:
        futs = []
        for i, (it, target) in enumerate(tasks):
            if cancel.is_set():
                break
            futs.append(ex.submit(encode_one, it, target, st, tools, cancel, state, slock,
                                  msg, procs, i + 1, total, runtime, rlock))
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


# ============================ СВОДКА РЕЗУЛЬТАТА ============================

def result_summary(inv, st, state):
    """Сводка без HTML: статусы по файлам 'encode' + итоговые цифры."""
    excl = {norm(p) for p in st.get('exclusions', [])}
    rows, per_root = [], {}
    enc = [i for i in inv['items'] if i['action'] == 'encode']
    tot_before = tot_after = 0
    for it in enc:
        key = norm(it['path'])
        rec = state['files'].get(key)
        if key in excl:
            status, reason, out, out_size = 'excluded', 'исключено пользователем', '', it['size']
        elif rec and rec.get('sig') == it['sig']:
            status = rec['status']
            reason = rec.get('reason', '')
            out = rec.get('out', '')
            out_size = rec.get('out_size') or it['size']
            if status == 'done' and not os.path.exists(out):
                status, out_size = 'pending', it['size']
        else:
            status, reason, out, out_size = 'pending', 'ещё не сжато', '', it['size']
        tot_before += it['size']
        tot_after += out_size if status == 'done' else it['size']
        root = next((s for s in sorted(inv['sources'], key=len, reverse=True)
                     if key.startswith(norm(s) + os.sep) or key == norm(s)),
                    inv['sources'][0] if inv['sources'] else '?')
        g = per_root.setdefault(root, [0, 0, 0])
        g[0] += 1
        g[1] += it['size']
        g[2] += out_size if status == 'done' else it['size']
        rows.append(dict(item=it, status=status, reason=reason, out=out, out_size=out_size))
    saved = tot_before - tot_after
    pct = (saved / tot_before * 100) if tot_before else 0
    counts = {}
    for r in rows:
        counts[r['status']] = counts.get(r['status'], 0) + 1
    return dict(rows=rows, per_root=per_root, before=tot_before, after=tot_after,
                saved=saved, pct=pct, counts=counts)
