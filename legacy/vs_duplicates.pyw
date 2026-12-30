# -*- coding: utf-8 -*-
"""
vs_duplicates.pyw — поиск одинаковых и похожих видео для VideoShrink.
Точные копии (хэш) + похожие (перцептивные отпечатки кадров через ffmpeg).
Оригиналы не удаляются: отчёт + bat-файл ПЕРЕМЕЩЕНИЯ в карантин.
Только стандартная библиотека Python + ffmpeg/ffprobe.
"""
import os, sys, json, time, html, queue, shutil, hashlib, threading, subprocess, webbrowser
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, scrolledtext
except Exception:
    tk = None

HERE = Path(__file__).resolve().parent
CF = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
MB = 1024 * 1024
VIDEO_EXTS = {'.mp4', '.m4v', '.mov', '.avi', '.divx', '.mkv', '.mts', '.m2ts', '.m2t',
              '.ts', '.3gp', '.3g2', '.wmv', '.asf', '.flv', '.f4v', '.mpg', '.mpeg',
              '.mpe', '.vob', '.webm', '.ogv', '.ogm', '.mod', '.tod', '.rm', '.rmvb'}


def norm(p):
    return os.path.normcase(os.path.abspath(str(p)))


def human(n):
    if not n:
        return '?'
    for u, d in (('ГБ', 1024**3), ('МБ', 1024**2), ('КБ', 1024)):
        if n >= d:
            return f'{n/d:.2f} {u}'
    return f'{n} Б'


def dur_str(s):
    if not s:
        return '?'
    s = int(s)
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


def esc(s):
    return html.escape(str(s))


def uri(p):
    try:
        return Path(p).resolve().as_uri()
    except Exception:
        return '#'


def resolve_tools():
    d = ''
    try:
        d = json.loads((HERE / 'settings.json').read_text(encoding='utf-8')).get('ffmpeg_dir') or ''
    except Exception:
        pass
    ff = shutil.which('ffmpeg') or (str(Path(d) / 'ffmpeg.exe') if d and (Path(d) / 'ffmpeg.exe').exists() else None)
    fp = shutil.which('ffprobe') or (str(Path(d) / 'ffprobe.exe') if d and (Path(d) / 'ffprobe.exe').exists() else None)
    if not ff or not fp:
        raise RuntimeError('Не найдены ffmpeg.exe / ffprobe.exe. Укажите папку в настройках VideoShrink или добавьте в PATH.')
    return ff, fp


def probe(fp, path):
    try:
        r = subprocess.run([fp, '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams', str(path)],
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
    cache_dir = Path(out_dir) if out_dir else HERE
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
            st = os.stat(p)
            sig = f'{st.st_size}:{int(st.st_mtime)}'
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
                if done[0] % 10 == 0 or done[0] == total:
                    msg('prog', done[0], total)
                    try:
                        cache_file.write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')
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


def find_groups(items, thr, min_ratio, msg):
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

    exact = []
    by_size = {}
    for i, it in enumerate(items):
        by_size.setdefault(it['size'], []).append(i)
    exact_idx = set()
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
    msg('log', f'Точных копий (групп): {len(exact)}')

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
    msg('log', f'Пар-кандидатов на похожие: {len(cand)}')
    near_pairs = []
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
            near_pairs.append((i, j, score))
    groups = {}
    for i in range(n):
        if i in exact_idx:
            continue
        groups.setdefault(find(i), []).append(i)
    near = [g for g in groups.values() if len(g) > 1]
    msg('log', f'Похожих (групп): {len(near)}')
    return exact, near


CSS = '''
body{font-family:'Segoe UI',Arial,sans-serif;background:#14171c;color:#dde3ea;margin:0;padding:24px}
h1{font-size:22px}h2{font-size:18px;margin-top:30px;border-bottom:1px solid #2c333d;padding-bottom:6px}
a{color:#6db3ff;text-decoration:none}a:hover{text-decoration:underline}
table{border-collapse:collapse;width:100%;margin:10px 0;font-size:13px}
td,th{border:1px solid #2c333d;padding:5px 8px;text-align:left;vertical-align:top}
th{background:#1d222a}tr:nth-child(even){background:#191d24}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#173d24;color:#7ee29a}
.small{font-size:12px;color:#8b98a7}
.btn{background:#2a3340;color:#dde3ea;border:1px solid #3d4a5c;border-radius:6px;padding:6px 14px;cursor:pointer;font-size:13px}
.btn:hover{background:#37424f}
.top{position:sticky;top:0;background:#14171cee;padding:10px 0;z-index:9;border-bottom:1px solid #2c333d}
'''

JS = '''
function exportSel(){
 var sel=[...document.querySelectorAll('input.del:checked')].map(c=>c.dataset.path);
 if(!sel.length){alert('Ничего не отмечено.');return;}
 var keep=[...document.querySelectorAll('input.keep:checked')].map(c=>c.dataset.path);
 var blob=new Blob([JSON.stringify({quarantine:sel,keep:keep},null,1)],{type:'application/json'});
 var a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='duplicates_selection.json';
 document.body.appendChild(a);a.click();a.remove();
 var lines=['@echo off','chcp 65001 >nul','setlocal','set "Q=%~dp0_Quarantine"','echo Перемещаю отмеченное в карантин: %Q%','echo.'];
 sel.forEach(function(p){
   var drive=(p.substr(0,2).replace(':',''))||'disk';
   var rest=p.substr(3).split('\\\\').join('/').split('/');
   var parts=rest.map(function(x){return x.replace(/[^\\w\\-. ]/g,'_');}).filter(Boolean);
   var rel=drive+'\\\\'+parts.join('\\\\');
   var dst='%Q%\\\\'+rel;
   var dir=dst.substring(0,dst.lastIndexOf('\\\\'));
   lines.push('if exist "'+p+'" (');
   lines.push('  if not exist "'+dir+'" mkdir "'+dir+'"');
   lines.push('  move /-Y "'+p+'" "'+dst+'"');
   lines.push(')');
 });
 lines.push('echo.');lines.push('echo Готово. Файлы перемещены в карантин, НЕ удалены.');lines.push('pause');
 var b2=new Blob([lines.join('\\r\\n')],{type:'application/octet-stream'});
 var a2=document.createElement('a');a2.href=URL.createObjectURL(b2);a2.download='Карантин.bat';
 document.body.appendChild(a2);a2.click();a2.remove();
 alert('Сохранены duplicates_selection.json и Карантин.bat (обычно в Загрузки).\\nПросмотрите bat перед запуском: он ПЕРЕМЕЩАЕТ файлы в папку _Quarantine рядом с собой, ничего не удаляет.');
}
function keepChanged(radio){
 var g=radio.dataset.group;
 document.querySelectorAll('input.del[data-group="'+g+'"]').forEach(function(c){c.checked=(c.dataset.path!==radio.dataset.path);});
}
'''


def build_report(exact, near, items, out_dir, thr, min_ratio):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmp_script = HERE / 'vs_compare.pyw'
    p = []
    p.append('<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>VideoShrink — дубликаты</title>')
    p.append('<style>' + CSS + '</style><script>' + JS + '</script></head><body>')
    p.append('<div class="top"><b>VideoShrink — поиск дубликатов</b> &nbsp;'
             '<button class="btn" onclick="exportSel()">Экспорт: JSON + Карантин.bat</button>'
             ' &nbsp;<span class="small">Отметьте, что убрать. Bat ПЕРЕМЕЩАЕТ в карантин, не удаляет. '
             'Папка результатов VideoShrink исключена из поиска.</span></div>')
    p.append('<h1>Отчёт — ' + time.strftime('%d.%m.%Y %H:%M') + '</h1>')
    p.append('<p class="small">Порог Хэмминга: ' + str(thr) + ', мин. доля совпавших кадров: ' + str(min_ratio) +
             '. «Похожие» = пережатые/уменьшенные/пересохранённые копии. Сильно обрезанные или повёрнутые могут не найтись.</p>')

    def render_group(gidx, idxs, kind):
        members = sorted([items[i] for i in idxs], key=quality_score, reverse=True)
        keep = members[0]
        waste = sum(m['size'] for m in members) - keep['size']
        p.append('<h2>' + kind + ' #' + str(gidx) + ' — ' + str(len(members)) + ' файла(ов), освободится ≈ ' + human(waste) + '</h2>')
        p.append('<table><tr><th>Оставить</th><th>В карантин</th><th>Файл</th><th>Разрешение</th><th>Кодек</th>'
                 '<th>Битрейт</th><th>Размер</th><th>Длит.</th><th>Действия</th></tr>')
        gname = kind + str(gidx)
        for j, m in enumerate(members):
            path = m['path']
            rec = ' <span class="badge">рекомендуем оставить</span>' if j == 0 else ''
            keep_checked = ' checked' if j == 0 else ''
            del_checked = '' if j == 0 else ' checked'
            cmp_link = ''
            if cmp_script.exists() and j > 0:
                u = uri(cmp_script) + '?--pair=' + quote(path, safe='') + '&--pair=' + quote(keep['path'], safe='')
                cmp_link = ' · <a href="' + u + '">сравнить с лучшим</a>'
            p.append('<tr>'
                     '<td><input type="radio" class="keep" name="keep_' + gname + '" data-group="' + gname + '" data-path="' + esc(path) + '"' + keep_checked + ' onchange="keepChanged(this)"></td>'
                     '<td><input type="checkbox" class="del" data-group="' + gname + '" data-path="' + esc(path) + '"' + del_checked + '></td>'
                     '<td><a href="' + uri(path) + '" target="_blank">' + esc(os.path.basename(path)) + '</a>' + rec + '<br><span class="small">' + esc(os.path.dirname(path)) + '</span></td>'
                     '<td>' + str(m['w']) + '×' + str(m['h']) + '</td>'
                     '<td>' + esc(m['codec']) + '</td>'
                     '<td>' + (str(m['br'] // 1000) + ' кбит/с' if m['br'] else '?') + '</td>'
                     '<td>' + human(m['size']) + '</td>'
                     '<td>' + dur_str(m['dur']) + '</td>'
                     '<td><a href="' + uri(os.path.dirname(path)) + '" target="_blank">папка</a>' + cmp_link + '</td>'
                     '</tr>')
        p.append('</table>')

    if not exact and not near:
        p.append('<h2>Дубликатов не найдено</h2><p>Архив чистый (или порог слишком строгий — попробуйте «мягче»).</p>')
    gi = 0
    for g in sorted(exact, key=lambda g: -sum(items[i]['size'] for i in g)):
        gi += 1
        render_group(gi, g, 'Точные копии')
    gi = 0
    for g in sorted(near, key=lambda g: -sum(items[i]['size'] for i in g)):
        gi += 1
        render_group(gi, g, 'Похожие')
    p.append('</body></html>')
    report = out_dir / 'duplicates_report.html'
    report.write_text(''.join(p), encoding='utf-8')
    return report


class App:
    def __init__(self, root):
        self.root = root
        root.title('VideoShrink — поиск одинаковых видео')
        root.geometry('900x720')
        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.running = False
        main = ttk.Frame(root, padding=10)
        main.pack(fill='both', expand=True)
        f1 = ttk.LabelFrame(main, text=' Папки для поиска (со всеми подпапками) ', padding=8)
        f1.pack(fill='x')
        lf = ttk.Frame(f1)
        lf.pack(fill='x')
        self.lb = tk.Listbox(lf, height=5)
        sb = ttk.Scrollbar(lf, orient='vertical', command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side='left', fill='x', expand=True)
        sb.pack(side='right', fill='y')
        b1 = ttk.Frame(f1)
        b1.pack(fill='x', pady=(6, 0))
        ttk.Button(b1, text='Добавить папку…', command=self.add_src).pack(side='left')
        ttk.Button(b1, text='Убрать', command=self.del_src).pack(side='left', padx=6)
        ttk.Button(b1, text='Взять из VideoShrink', command=self.from_settings).pack(side='left')
        f2 = ttk.LabelFrame(main, text=' Куда положить отчёт и кэш (папка результатов VideoShrink исключается из поиска) ', padding=8)
        f2.pack(fill='x', pady=(8, 0))
        self.v_out = tk.StringVar()
        ttk.Entry(f2, textvariable=self.v_out).pack(side='left', fill='x', expand=True)
        ttk.Button(f2, text='Выбрать…', command=self.pick_out).pack(side='left', padx=6)
        f3 = ttk.LabelFrame(main, text=' Настройки ', padding=8)
        f3.pack(fill='x', pady=(8, 0))
        self.v_samples = tk.IntVar(value=12)
        self.v_thr = tk.IntVar(value=10)
        self.v_ratio = tk.DoubleVar(value=0.7)
        self.v_min = tk.IntVar(value=3)
        self.v_jobs = tk.IntVar(value=3)
        self.v_gpu = tk.BooleanVar(value=True)
        g = ttk.Frame(f3)
        g.pack(fill='x')
        ttk.Label(g, text='Кадров на видео:').grid(row=0, column=0, sticky='w')
        ttk.Spinbox(g, from_=6, to=32, textvariable=self.v_samples, width=5).grid(row=0, column=1, padx=4)
        ttk.Label(g, text='Порог (меньше=строже):').grid(row=0, column=2, sticky='w')
        ttk.Spinbox(g, from_=4, to=20, textvariable=self.v_thr, width=5).grid(row=0, column=3, padx=4)
        ttk.Label(g, text='Мин. доля кадров:').grid(row=0, column=4, sticky='w')
        ttk.Spinbox(g, from_=0.4, to=0.95, increment=0.05, textvariable=self.v_ratio, width=5).grid(row=0, column=5, padx=4)
        g2 = ttk.Frame(f3)
        g2.pack(fill='x', pady=(6, 0))
        ttk.Label(g2, text='Мин. длительность (с):').pack(side='left')
        ttk.Spinbox(g2, from_=1, to=60, textvariable=self.v_min, width=5).pack(side='left', padx=4)
        ttk.Label(g2, text='Потоков:').pack(side='left', padx=(12, 0))
        ttk.Spinbox(g2, from_=1, to=6, textvariable=self.v_jobs, width=5).pack(side='left', padx=4)
        ttk.Checkbutton(g2, text='GPU-декод (быстрее)', variable=self.v_gpu).pack(side='left', padx=12)
        fr = ttk.Frame(main)
        fr.pack(fill='x', pady=10)
        self.btn_run = ttk.Button(fr, text='НАЙТИ ДУБЛИКАТЫ', command=self.start)
        self.btn_run.pack(side='left', ipadx=10, ipady=6)
        self.btn_stop = ttk.Button(fr, text='СТОП', command=self.stop, state='disabled')
        self.btn_stop.pack(side='left', padx=8, ipadx=10, ipady=6)
        ttk.Button(fr, text='Открыть отчёт', command=self.open_report).pack(side='left')
        self.lbl = ttk.Label(main, text='Готов к работе.', font=('Segoe UI', 10, 'bold'))
        self.lbl.pack(anchor='w')
        self.bar = ttk.Progressbar(main, maximum=100)
        self.bar.pack(fill='x', pady=(2, 6))
        fl = ttk.LabelFrame(main, text=' Журнал ', padding=4)
        fl.pack(fill='both', expand=True)
        self.log = scrolledtext.ScrolledText(fl, height=10, state='disabled', font=('Consolas', 9),
                                             background='#101418', foreground='#c8d2dc')
        self.log.pack(fill='both', expand=True)
        self.report_path = None
        self.from_settings(silent=True)
        root.after(100, self.poll)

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
        d = filedialog.askdirectory(title='Куда положить отчёт и кэш')
        if d:
            self.v_out.set(os.path.normpath(d))

    def from_settings(self, silent=False):
        try:
            st = json.loads((HERE / 'settings.json').read_text(encoding='utf-8'))
        except Exception:
            if not silent:
                messagebox.showinfo('VideoShrink', 'settings.json не найден рядом со скриптом.')
            return
        self.lb.delete(0, 'end')
        for s in st.get('sources', []):
            self.lb.insert('end', s)
        if st.get('output'):
            self.v_out.set(st['output'])
        if not silent:
            self.log_line('Папки взяты из настроек VideoShrink.')

    def log_line(self, t):
        self.log.configure(state='normal')
        self.log.insert('end', time.strftime('%H:%M:%S ') + t + '\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def msg(self, kind, *a):
        self.q.put((kind, a))

    def start(self):
        if self.running:
            return
        srcs = [s for s in self.lb.get(0, 'end') if os.path.isdir(s)]
        out = self.v_out.get().strip()
        if not srcs:
            messagebox.showwarning('Нет папок', 'Добавьте папки для поиска.')
            return
        if not out:
            messagebox.showwarning('Нет отчёта', 'Укажите папку для отчёта и кэша.')
            return
        try:
            tools = resolve_tools()
        except Exception as e:
            messagebox.showerror('ffmpeg', str(e))
            return
        self.cancel.clear()
        self.running = True
        self.btn_run.configure(state='disabled')
        self.btn_stop.configure(state='normal')
        threading.Thread(target=self._thread, args=(srcs, out, tools), daemon=True).start()

    def stop(self):
        self.cancel.set()
        self.btn_stop.configure(state='disabled')

    def _thread(self, srcs, out, tools):
        try:
            samples = int(self.v_samples.get())
            thr = int(self.v_thr.get())
            ratio = float(self.v_ratio.get())
            min_dur = int(self.v_min.get())
            jobs = int(self.v_jobs.get())
            gpu = bool(self.v_gpu.get())
            self.msg('log', 'Извлекаю отпечатки кадров…')
            items, errors = scan(srcs, out, samples, min_dur, jobs, gpu, self.cancel, self.msg, tools)
            if self.cancel.is_set():
                self.msg('done', 'Остановлено. Кэш сохранён.')
                return
            exact, near = find_groups(items, thr, ratio, self.msg)
            rep = build_report(exact, near, items, out, thr, ratio)
            self.report_path = rep
            self.msg('log', 'Отчёт: ' + str(rep))
            self.msg('done', f'Готово. Точных копий: {len(exact)} групп, похожих: {len(near)} групп. Отчёт открыт.')
        except Exception as e:
            self.msg('done', 'Ошибка: ' + str(e))

    def open_report(self):
        if self.report_path and os.path.exists(self.report_path):
            webbrowser.open(Path(self.report_path).as_uri())
        else:
            out = self.v_out.get().strip()
            p = Path(out) / 'duplicates_report.html'
            if p.exists():
                webbrowser.open(p.as_uri())
            else:
                messagebox.showinfo('Отчёт', 'Отчёт ещё не создан.')

    def poll(self):
        try:
            for _ in range(200):
                kind, a = self.q.get_nowait()
                if kind == 'log':
                    self.log_line(a[0])
                elif kind == 'prog':
                    i, total = a
                    self.bar.configure(maximum=max(1, total), value=i)
                    self.lbl.configure(text=f'Отпечатки: {i}/{total}')
                elif kind == 'done':
                    self.running = False
                    self.btn_run.configure(state='normal')
                    self.btn_stop.configure(state='disabled')
                    self.lbl.configure(text=a[0])
                    if self.report_path and os.path.exists(self.report_path):
                        webbrowser.open(Path(self.report_path).as_uri())
                    messagebox.showinfo('Дубликаты', a[0])
        except queue.Empty:
            pass
        self.root.after(100, self.poll)


def main():
    if tk is None:
        print('tkinter не найден')
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()