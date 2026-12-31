# -*- coding: utf-8 -*-
"""
VideoShrink Suite — поиск одинаковых и похожих видео.
Точные копии (хэш) + похожие (перцептивные отпечатки кадров через ffmpeg).
"""
import os
import json
import hashlib
import threading
import subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from .common import MB, CF, VIDEO_EXTS, norm, human


def probe(fp, path):
    try:
        r = subprocess.run([fp, '-v', 'error', '-print_format', 'json',
                            '-show_format', '-show_streams', str(path)],
                           capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=60, creationflags=CF)
        data = json.loads(r.stdout or '{}')
    except Exception:
        return None
    fmt = data.get('format', {})
    v = None
    for s in data.get('streams', []):
        if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic'):
            v = s
            break
    if not v:
        return None
    dur = float(fmt.get('duration') or v.get('duration') or 0)
    w, h = int(v.get('width') or 0), int(v.get('height') or 0)
    br = int(fmt.get('bit_rate') or v.get('bit_rate') or 0)
    size = int(fmt.get('size') or os.path.getsize(path))
    if not br and dur:
        br = int(size * 8 / dur)
    return dict(dur=dur, w=w, h=h, codec=v.get('codec_name') or '?', br=br, size=size)


def dhash_block(block):
    bits = 0
    for r in range(8):
        base = r * 9
        for c in range(8):
            bits = (bits << 1) | (1 if block[base + c] > block[base + c + 1] else 0)
    return bits


def extract_hashes(ff, path, dur, samples, use_gpu, cancel):
    if not dur or dur <= 0:
        return []
    fps = samples / dur
    vf = f'fps={fps:.8f},scale=9:8,format=gray'
    base = [ff, '-hide_banner', '-nostdin', '-v', 'error']
    tail = ['-i', str(path), '-map', '0:v:0', '-an', '-sn', '-dn',
            '-vf', vf, '-f', 'rawvideo', '-pix_fmt', 'gray', '-']
    for hw in ([True, False] if use_gpu else [False]):
        if cancel.is_set():
            return []
        cmd = base + (['-hwaccel', 'cuda'] if hw else []) + tail
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=900, creationflags=CF)
        except Exception:
            continue
        if r.returncode == 0 and r.stdout:
            data = r.stdout
            n = len(data) // 72
            if n > 0:
                return [dhash_block(data[i * 72:(i + 1) * 72]) for i in range(n)]
    return []


def quick_hash(path):
    try:
        size = os.path.getsize(path)
        h = hashlib.blake2b(digest_size=16)
        h.update(str(size).encode())
        with open(path, 'rb') as f:
            h.update(f.read(2 * MB))
            if size > 4 * MB:
                f.seek(max(0, size - 2 * MB))
                h.update(f.read(2 * MB))
        return h.hexdigest()
    except Exception:
        return None


def hamming(a, b):
    return bin(a ^ b).count('1')


def best_match(ha, hb, thr):
    la, lb = len(ha), len(hb)
    if not la or not lb:
        return 0.0, 0
    if la > lb:
        ha, hb, la, lb = hb, ha, lb, la
    best = 0
    for off in range(lb - la + 1):
        m = 0
        for i in range(la):
            if hamming(ha[i], hb[off + i]) <= thr:
                m += 1
        if m > best:
            best = m
    return best / la, best


def quality_score(it):
    pixels = (it.get('w') or 0) * (it.get('h') or 0)
    br = it.get('br') or 0
    codec = (it.get('codec') or '').lower()
    bonus = 1.15 if codec in ('hevc', 'av1', 'vp9') else 1.0
    return pixels * (br ** 0.5) * bonus


def scan(sources, out_dir, samples, min_dur, jobs, use_gpu, cancel, msg, tools):
    """Извлечение отпечатков. Возвращает (items, errors)."""
    ff, fp = tools
    skip = {norm(out_dir)} if out_dir else set()
    files, seen = [], set()
    for src in sources:
        for root, dirs, names in os.walk(src):
            if cancel.is_set():
                break
            rn = norm(root)
            if any(rn == s or rn.startswith(s + os.sep) for s in skip):
                dirs[:] = []
                continue
            for n in names:
                if os.path.splitext(n)[1].lower() in VIDEO_EXTS:
                    p = os.path.join(root, n)
                    k = norm(p)
                    if k not in seen:
                        seen.add(k)
                        files.append(p)
    total = len(files)
    msg('log', f'Видеофайлов найдено: {total}')
    cache_dir = Path(out_dir) if out_dir else Path('.')
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / 'dup_cache.json'
    try:
        cache = json.loads(cache_file.read_text(encoding='utf-8'))
    except Exception:
        cache = {}
    items, errors = [], []
    lock = threading.Lock()
    done = [0]

    def work(p):
        if cancel.is_set():
            return
        try:
            st_ = os.stat(p)
            sig = f'{st_.st_size}:{int(st_.st_mtime)}'
            k = norm(p)
            with lock:
                c = cache.get(k)
            if c and c.get('sig') == sig and c.get('hashes') is not None:
                it = dict(c)
                it['path'] = p
            else:
                pr = probe(fp, p)
                if not pr or pr['dur'] < min_dur:
                    return
                hs = extract_hashes(ff, p, pr['dur'], samples, use_gpu, cancel)
                if not hs:
                    with lock:
                        errors.append(dict(path=p, error='не удалось извлечь кадры'))
                    return
                it = dict(path=p, sig=sig, size=pr['size'], dur=pr['dur'], w=pr['w'], h=pr['h'],
                          codec=pr['codec'], br=pr['br'], hashes=hs, samples=samples)
                with lock:
                    cache[k] = it
            with lock:
                items.append(it)
        except Exception as e:
            with lock:
                errors.append(dict(path=p, error=str(e)[:200]))
        finally:
            with lock:
                done[0] += 1
                d = done[0]
                # прогресс по каждому файлу: в статус, в журнал и в общую полосу
                msg('prog', d, total, os.path.basename(p))
                if d % 5 == 0 or d == total:
                    msg('log', f'[{d}/{total}] отпечатки: {os.path.basename(p)}')
                if d % 20 == 0 or d == total:
                    try:
                        cache_file.write_text(json.dumps(cache, ensure_ascii=False),
                                              encoding='utf-8')
                    except Exception:
                        pass

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        futs = [ex.submit(work, p) for p in files]
        for f in as_completed(futs):
            try:
                f.result()
            except Exception:
                pass
    try:
        cache_file.write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass
    msg('log', f'Отпечатки готовы: {len(items)}, ошибок: {len(errors)}')
    return items, errors


ALGO_HASH = 'hash'      # точные копии: размер + быстрый хэш
ALGO_FRAMES = 'frames'  # похожие: перцептивные отпечатки кадров
ALGO_NAME = 'name'      # одинаковое имя файла (без расширения)
ALGO_LABELS = {ALGO_HASH: 'Точные копии (хэш и размер)',
               ALGO_FRAMES: 'Похожие (кадры)',
               ALGO_NAME: 'Совпадение имён'}


def find_groups(items, thr, min_ratio, msg, algos=(ALGO_HASH, ALGO_FRAMES, ALGO_NAME)):
    """Ищет группы выбранными алгоритмами. Возвращает [(метка, [индексы]), ...]."""
    n = len(items)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    result = []
    exact_idx = set()

    # --- алгоритм 1: точные копии (размер + быстрый хэш краёв файла) ---
    if ALGO_HASH in algos:
        exact = []
        by_size = {}
        for i, it in enumerate(items):
            by_size.setdefault(it['size'], []).append(i)
        for size, idxs in by_size.items():
            if len(idxs) < 2:
                continue
            by_hash = {}
            for i in idxs:
                h = quick_hash(items[i]['path'])
                if h:
                    by_hash.setdefault(h, []).append(i)
            for h, group in by_hash.items():
                if len(group) > 1:
                    exact.append(group)
                    for i in group:
                        exact_idx.add(i)
                    for i in group[1:]:
                        union(group[0], i)
        msg('log', f'[хэш и размер] Точных копий (групп): {len(exact)}')
        if exact:
            result.append((ALGO_LABELS[ALGO_HASH], exact))

    # --- алгоритм 2: похожие по перцептивным отпечаткам кадров ---
    if ALGO_FRAMES in algos:
        band_map = {}
        for i, it in enumerate(items):
            for h in it['hashes']:
                for b in range(4):
                    band = (h >> (16 * b)) & 0xFFFF
                    band_map.setdefault((b, band), set()).add(i)
        cand = set()
        for s in band_map.values():
            if len(s) < 2 or len(s) > 300:
                continue
            lst = sorted(s)
            for a in range(len(lst)):
                for b in range(a + 1, len(lst)):
                    cand.add((lst[a], lst[b]))
        msg('log', f'[кадры] Пар-кандидатов на похожие: {len(cand)}')
        n_near = 0
        for (i, j) in cand:
            if find(i) == find(j):
                continue
            a, b = items[i], items[j]
            da, db = a['dur'], b['dur']
            if da and db:
                r = min(da, db) / max(da, db)
                if r < 0.8:
                    continue
            score, m = best_match(a['hashes'], b['hashes'], thr)
            if m >= 4 and score >= min_ratio:
                union(i, j)
                n_near += 1
        groups = {}
        for i in range(n):
            if i in exact_idx:
                continue
            groups.setdefault(find(i), []).append(i)
        near = [g for g in groups.values() if len(g) > 1]
        msg('log', f'[кадры] Похожих (групп): {len(near)}')
        if near:
            result.append((ALGO_LABELS[ALGO_FRAMES], near))

    # --- алгоритм 3: одинаковое имя файла (без расширения) ---
    if ALGO_NAME in algos:
        by_stem = {}
        for i, it in enumerate(items):
            stem = os.path.splitext(os.path.basename(it['path']))[0].lower().strip()
            by_stem.setdefault(stem, []).append(i)
        name_groups = [g for g in by_stem.values() if len(g) > 1]
        for g in name_groups:
            for i in g[1:]:
                union(g[0], i)
        msg('log', f'[имена] Групп с одинаковым именем: {len(name_groups)}')
        if name_groups:
            result.append((ALGO_LABELS[ALGO_NAME], name_groups))

    return result


def quarantine(files, quarantine_root, cancel, msg):
    """Перемещение файлов в карантин с сохранением структуры. Возвращает (ок, ошибок)."""
    ok = err = 0
    for p in files:
        if cancel.is_set():
            break
        try:
            drive = os.path.splitdrive(str(p))[0].replace(':', '') or 'disk'
            rel = os.path.relpath(str(p), os.path.splitdrive(str(p))[0] + os.sep)
            parts = [x for x in rel.replace('/', os.sep).split(os.sep) if x]
            dst = Path(quarantine_root) / drive
            if parts:
                dst = dst.joinpath(*parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                stem, ext = os.path.splitext(dst.name)
                n = 1
                while dst.exists():
                    dst = dst.with_name(f'{stem}_{n}{ext}')
                    n += 1
            shutil_move(p, str(dst))
            ok += 1
            msg('log', f'→ карантин: {p}')
        except Exception as e:
            err += 1
            msg('log', f'✗ карантин не удался: {p}: {e}')
    return ok, err


def shutil_move(src, dst):
    import shutil
    shutil.move(str(src), str(dst))
