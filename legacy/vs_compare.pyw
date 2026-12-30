# -*- coding: utf-8 -*-
"""
vs_compare.pyw — просмотр «до/после» для VideoShrink.
Два видео с синхронным таймкодом в браузере. Только стандартная библиотека Python.
Запуск: двойной клик (GUI) или  pyw vs_compare.pyw --pair "до.mp4" "после.mp4"
"""
import os, sys, json, html, shutil, hashlib, subprocess, webbrowser
from pathlib import Path
from urllib.parse import unquote

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except Exception:
    tk = None

HERE = Path(__file__).resolve().parent
CF = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
MB = 1024 * 1024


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


def find_ffprobe():
    try:
        d = json.loads((HERE / 'settings.json').read_text(encoding='utf-8')).get('ffmpeg_dir') or ''
        if d and (Path(d) / 'ffprobe.exe').exists():
            return str(Path(d) / 'ffprobe.exe')
    except Exception:
        pass
    return shutil.which('ffprobe')


def probe(path):
    """Метаданные файла; при отсутствии ffprobe — минимум по размеру."""
    info = dict(path=str(path), name=os.path.basename(str(path)),
                size=os.path.getsize(path) if os.path.exists(path) else 0,
                dur=0.0, fps=30.0, w=0, h=0, dw=0, dh=0, codec='?', br=0)
    exe = find_ffprobe()
    if not exe:
        return info
    try:
        r = subprocess.run([exe, '-v', 'error', '-print_format', 'json',
                            '-show_format', '-show_streams', str(path)],
                           capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=60, creationflags=CF)
        data = json.loads(r.stdout or '{}')
    except Exception:
        return info
    fmt = data.get('format', {})
    v = None
    for s in data.get('streams', []):
        if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic'):
            v = s
            break
    if not v:
        return info
    info['dur'] = float(fmt.get('duration') or v.get('duration') or 0)
    info['codec'] = v.get('codec_name') or '?'
    info['w'] = int(v.get('width') or 0)
    info['h'] = int(v.get('height') or 0)
    rot = 0.0
    for sd in (v.get('side_data_list') or []):
        if 'rotation' in sd:
            rot = float(sd['rotation'])
    if not rot:
        try:
            rot = float((v.get('tags') or {}).get('rotate') or 0)
        except Exception:
            rot = 0.0
    info['dw'], info['dh'] = (info['h'], info['w']) if abs(rot) % 180 > 45 else (info['w'], info['h'])
    for key in ('r_frame_rate', 'avg_frame_rate'):
        try:
            a, b = (v.get(key) or '0/0').split('/')
            if float(b):
                info['fps'] = float(a) / float(b)
                break
        except Exception:
            pass
    try:
        info['br'] = int(fmt.get('bit_rate') or v.get('bit_rate') or 0)
    except Exception:
        pass
    if not info['br'] and info['dur']:
        info['br'] = int(info['size'] * 8 / info['dur'])
    return info


def uri(p):
    try:
        return Path(p).resolve().as_uri()
    except Exception:
        return '#'


TPL = r"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>До / После — __NAME__</title>
<style>
body{font-family:'Segoe UI',Arial,sans-serif;background:#14171c;color:#dde3ea;margin:0;padding:14px}
h1{font-size:17px;margin:0 0 4px}
.small{font-size:12px;color:#8b98a7}
.bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;background:#1b2027;border:1px solid #2c333d;border-radius:8px;padding:8px;margin:10px 0}
button,select{background:#2a3340;color:#dde3ea;border:1px solid #3d4a5c;border-radius:6px;padding:5px 10px;cursor:pointer;font-size:13px}
button:hover{background:#37424f}
#seek{flex:1;min-width:200px}
#wrap{display:flex;gap:12px}
.pane{flex:1;min-width:0;background:#1b2027;border:1px solid #2c333d;border-radius:8px;padding:8px}
.vbox{overflow:auto;max-height:80vh;background:#000;border-radius:4px}
video{display:block;width:100%}
.lbl{font-size:13px;font-weight:600;margin-bottom:6px}
.meta{font-size:12px;color:#9aa7b5;margin-top:6px;word-break:break-all}
a{color:#6db3ff}
#time{font-variant-numeric:tabular-nums;font-size:13px;min-width:150px}
</style></head><body>
<h1>__NAME__</h1>
<div class="small">Крутите любое видео — второе повторяет таймкод. Пробел = пуск/пауза, ←/→ = ±5 с, «,» / «.» = покадрово.
Если файл не играет (старый AVI/WMV) — откройте его обычным плеером по ссылке под видео.</div>
<div class="bar">
<button id="play">▶ Пуск / пауза</button>
<button id="back">−5 с</button><button id="fwd">+5 с</button>
<button id="prev">◀ кадр</button><button id="next">кадр ▶</button>
<input type="range" id="seek" min="0" max="1000" value="0">
<span id="time">0:00 / 0:00</span>
<select id="rate"><option value="0.25">0.25×</option><option value="0.5">0.5×</option><option value="1" selected>1×</option><option value="2">2×</option></select>
<button id="layout">Раскладка</button><button id="zoom">Масштаб: вписать</button><button id="resync">Синхронизировать</button>
</div>
<div id="wrap">
<div class="pane"><div class="lbl">ДО (оригинал)</div><div class="vbox"><video id="a" src="__UA__" controls preload="auto"></video></div><div class="meta">__MA__ · <a href="__UA__" target="_blank">открыть файл</a></div></div>
<div class="pane"><div class="lbl">ПОСЛЕ (сжатое)</div><div class="vbox"><video id="b" src="__UB__" controls preload="auto"></video></div><div class="meta">__MB__ · <a href="__UB__" target="_blank">открыть файл</a></div></div>
</div>
<script>
var A=document.getElementById('a'),B=document.getElementById('b');
var leader=A,guard=false,gt=0;
var FPS=__FPS__;
var seek=document.getElementById('seek'),timeEl=document.getElementById('time');
function fmt(t){t=Math.max(0,t||0);var m=Math.floor(t/60),s=Math.floor(t%60);return m+':'+(s<10?'0':'')+s;}
function mark(v){leader=v;}
function guardOn(){guard=true;clearTimeout(gt);gt=setTimeout(function(){guard=false;},180);}
function other(v){return v===A?B:A;}
function setTime(v,t){var d=v.duration||0;t=Math.max(0,d?Math.min(t,d-0.05):t);guardOn();try{v.currentTime=t;}catch(e){}}
function follow(src){if(guard)return;var o=other(src);if(Math.abs(o.currentTime-src.currentTime)>0.04)setTime(o,src.currentTime);}
[A,B].forEach(function(v){
 v.addEventListener('seeking',function(){mark(v);follow(v);});
 v.addEventListener('seeked',function(){follow(v);});
 v.addEventListener('play',function(){mark(v);if(guard)return;var o=other(v);if(o.paused){guardOn();o.play().catch(function(){});}});
 v.addEventListener('pause',function(){if(guard)return;var o=other(v);if(!o.paused){guardOn();o.pause();}});
 v.addEventListener('ratechange',function(){if(guard)return;var o=other(v);guardOn();o.playbackRate=v.playbackRate;});
});
setInterval(function(){
 var d=Math.min(A.duration||0,B.duration||0);
 if(d>0){seek.max=1000;seek.value=Math.round((leader.currentTime/d)*1000);timeEl.textContent=fmt(leader.currentTime)+' / '+fmt(d);}
 var o=other(leader);
 if(!leader.paused&&!o.paused&&o.readyState>=2&&Math.abs(o.currentTime-leader.currentTime)>0.15)setTime(o,leader.currentTime);
},250);
seek.addEventListener('input',function(){var d=Math.min(A.duration||0,B.duration||0);var t=(seek.value/1000)*d;setTime(A,t);setTime(B,t);});
document.getElementById('play').onclick=function(){if(A.paused||B.paused){A.play().catch(function(){});B.play().catch(function(){});}else{A.pause();B.pause();}};
function jump(dt){setTime(A,A.currentTime+dt);setTime(B,B.currentTime+dt);}
function step(n){A.pause();B.pause();jump(n/FPS);}
document.getElementById('back').onclick=function(){jump(-5);};
document.getElementById('fwd').onclick=function(){jump(5);};
document.getElementById('prev').onclick=function(){step(-1);};
document.getElementById('next').onclick=function(){step(1);};
document.getElementById('rate').onchange=function(e){var r=parseFloat(e.target.value);guardOn();A.playbackRate=r;B.playbackRate=r;};
document.getElementById('resync').onclick=function(){setTime(B,A.currentTime);};
var stacked=__STACK__;
function applyLayout(){document.getElementById('wrap').style.flexDirection=stacked?'column':'row';}
document.getElementById('layout').onclick=function(){stacked=!stacked;applyLayout();};
var zoom=0,zl=['вписать','100%','200%'];
function applyZoom(){[A,B].forEach(function(v){var w=v.videoWidth||0;if(zoom===0||!w){v.style.width='100%';}else{v.style.width=Math.round(w*(zoom===1?1:2))+'px';}});}
document.getElementById('zoom').onclick=function(){zoom=(zoom+1)%3;this.textContent='Масштаб: '+zl[zoom];applyZoom();};
A.addEventListener('loadedmetadata',applyZoom);B.addEventListener('loadedmetadata',applyZoom);
document.addEventListener('keydown',function(e){
 if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT')return;
 if(e.code==='Space'){e.preventDefault();document.getElementById('play').click();}
 else if(e.code==='ArrowLeft'){e.preventDefault();jump(-5);}
 else if(e.code==='ArrowRight'){e.preventDefault();jump(5);}
 else if(e.key===','){step(-1);}
 else if(e.key==='.'){step(1);}
});
applyLayout();applyZoom();
</script></body></html>"""


def meta_str(i):
    parts = []
    if i['dw'] and i['dh']:
        parts.append(f"{i['dw']}×{i['dh']}")
    parts.append(i['codec'].upper())
    parts.append(human(i['size']))
    parts.append(dur_str(i['dur']))
    if i['br']:
        parts.append(f"{i['br']//1000} кбит/с")
    return html.escape(' · '.join(parts) + ' · ' + i['path'])


def make_page(a, b, out_dir):
    ia, ib = probe(a), probe(b)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.md5((norm(a) + '|' + norm(b)).encode('utf-8')).hexdigest()[:8]
    safe = ''.join(c if c.isalnum() or c in '-_.' else '_' for c in Path(a).stem)[:50]
    page = out_dir / f'cmp_{safe}_{key}.html'
    fps = ia['fps'] if ia['fps'] and ia['fps'] > 1 else 30.0
    stacked = 'true' if (ia['dw'] or 0) >= (ia['dh'] or 1) else 'false'
    s = TPL
    for k, v in (('__NAME__', html.escape(ia['name'])), ('__UA__', uri(a)), ('__UB__', uri(b)),
                 ('__MA__', meta_str(ia)), ('__MB__', meta_str(ib)),
                 ('__FPS__', f'{fps:.3f}'), ('__STACK__', stacked)):
        s = s.replace(k, v)
    page.write_text(s, encoding='utf-8')
    return page


def read_pairs(folder):
    wd = Path(folder) / '_video_shrink'
    try:
        state = json.loads((wd / 'state.json').read_text(encoding='utf-8'))
    except Exception:
        return []
    inv = {}
    try:
        data = json.loads((wd / 'inventory.json').read_text(encoding='utf-8'))
        for i in data.get('items', []):
            inv[norm(i['path'])] = i
    except Exception:
        pass
    pairs = []
    for k, rec in state.get('files', {}).items():
        if rec.get('status') != 'done':
            continue
        out = rec.get('out', '')
        if not out or not os.path.exists(out) or not os.path.exists(k):
            continue
        it = inv.get(k, {})
        pairs.append(dict(src=k, out=out, name=os.path.basename(k),
                          src_size=rec.get('src_size') or it.get('size') or 0,
                          out_size=rec.get('out_size') or 0))
    pairs.sort(key=lambda p: -(p['src_size'] or 0))
    return pairs


def build_index(pages, out_dir):
    rows = []
    for title, page in pages:
        rows.append('<tr><td><a href="' + page.name + '">' + html.escape(title) + '</a></td></tr>')
    s = ('<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><title>Сравнения до/после</title>'
         '<style>body{font-family:Segoe UI,Arial;background:#14171c;color:#dde3ea;padding:24px}'
         'a{color:#6db3ff}table{border-collapse:collapse}td{border:1px solid #2c333d;padding:6px 10px}</style>'
         '</head><body><h1>Сравнения до/после (' + str(len(pages)) + ')</h1><table>'
         + ''.join(rows) + '</table></body></html>')
    p = Path(out_dir) / 'index.html'
    p.write_text(s, encoding='utf-8')
    return p


class App:
    def __init__(self, root):
        self.root = root
        root.title('VideoShrink — сравнение до/после')
        root.geometry('900x600')
        self.pairs = []
        main = ttk.Frame(root, padding=10)
        main.pack(fill='both', expand=True)
        f1 = ttk.LabelFrame(main, text=' Папка результатов VideoShrink (внутри неё _video_shrink) ', padding=8)
        f1.pack(fill='x')
        self.v_dir = tk.StringVar()
        ttk.Entry(f1, textvariable=self.v_dir).pack(side='left', fill='x', expand=True)
        ttk.Button(f1, text='Выбрать…', command=self.pick).pack(side='left', padx=6)
        ttk.Button(f1, text='Обновить', command=self.load).pack(side='left')
        f2 = ttk.Frame(main)
        f2.pack(fill='both', expand=True, pady=8)
        cols = ('name', 'a', 'b', 'd')
        self.tv = ttk.Treeview(f2, columns=cols, show='headings', height=16)
        for c, t, w in (('name', 'Файл', 420), ('a', 'Было', 100), ('b', 'Стало', 100), ('d', 'Экономия', 90)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, anchor='w' if c == 'name' else 'e')
        sb = ttk.Scrollbar(f2, orient='vertical', command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        self.tv.bind('<Double-1>', lambda e: self.open_sel())
        f3 = ttk.Frame(main)
        f3.pack(fill='x')
        ttk.Button(f3, text='Открыть сравнение', command=self.open_sel).pack(side='left', ipadx=8, ipady=4)
        ttk.Button(f3, text='Сгенерировать все + оглавление', command=self.gen_all).pack(side='left', padx=8, ipadx=8, ipady=4)
        ttk.Button(f3, text='Сравнить любые два файла…', command=self.manual).pack(side='left', ipadx=8, ipady=4)
        self.status = ttk.Label(main, text='Выберите папку результатов.')
        self.status.pack(anchor='w', pady=(8, 0))
        try:
            d = json.loads((HERE / 'settings.json').read_text(encoding='utf-8')).get('output') or ''
            if d and (Path(d) / '_video_shrink').exists():
                self.v_dir.set(d)
                self.load()
        except Exception:
            pass

    def pick(self):
        d = filedialog.askdirectory(title='Папка результатов VideoShrink')
        if d:
            self.v_dir.set(os.path.normpath(d))
            self.load()

    def load(self):
        self.tv.delete(*self.tv.get_children())
        d = self.v_dir.get().strip()
        if not d:
            return
        self.pairs = read_pairs(d)
        for i, p in enumerate(self.pairs):
            delta = ''
            if p['src_size'] and p['out_size']:
                delta = f"−{(1 - p['out_size']/p['src_size'])*100:.0f}%"
            self.tv.insert('', 'end', iid=str(i), values=(p['name'], human(p['src_size']), human(p['out_size']), delta))
        self.status.configure(text=f'Готовых пар: {len(self.pairs)}. Двойной клик — открыть сравнение.')

    def out_dir(self):
        return Path(self.v_dir.get().strip()) / '_video_shrink' / 'compare'

    def open_sel(self):
        sel = self.tv.selection()
        if not sel:
            messagebox.showinfo('Сравнение', 'Выберите строку в списке.')
            return
        p = self.pairs[int(sel[0])]
        try:
            page = make_page(p['src'], p['out'], self.out_dir())
            webbrowser.open(page.as_uri())
        except Exception as e:
            messagebox.showerror('Ошибка', str(e))

    def gen_all(self):
        if not self.pairs:
            messagebox.showinfo('Сравнение', 'Список пуст.')
            return
        pages = []
        for p in self.pairs:
            try:
                pages.append((p['name'], make_page(p['src'], p['out'], self.out_dir())))
            except Exception:
                pass
        idx = build_index(pages, self.out_dir())
        self.status.configure(text=f'Сгенерировано страниц: {len(pages)}')
        webbrowser.open(idx.as_uri())

    def manual(self):
        a = filedialog.askopenfilename(title='Видео ДО (оригинал)')
        if not a:
            return
        b = filedialog.askopenfilename(title='Видео ПОСЛЕ (сжатое)')
        if not b:
            return
        out = self.out_dir() if self.v_dir.get().strip() else HERE / '_compare'
        try:
            page = make_page(a, b, out)
            webbrowser.open(page.as_uri())
        except Exception as e:
            messagebox.showerror('Ошибка', str(e))


def main():
    args = sys.argv[1:]
    if len(args) >= 3 and args[0] == '--pair':
        a, b = unquote(args[1]), unquote(args[2])
        page = make_page(a, b, HERE / '_compare')
        webbrowser.open(page.as_uri())
        return
    if tk is None:
        print('tkinter не найден')
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
