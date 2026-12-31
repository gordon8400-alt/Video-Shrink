# -*- coding: utf-8 -*-
"""
Интеграционный тест ядра на реальных видео (нужен ffmpeg/ffprobe в PATH).
Создаёт тестовые клипы в /tmp/vshrink_test, проверяет полный цикл:
скан -> история -> кодирование (CPU) -> сводка -> замена оригиналов -> дубликаты.
Запуск из корня репозитория:  python Tests/core_test.py
"""
import sys
import json
import shutil
import subprocess
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BASE = Path('/tmp/vshrink_test')
SRC = BASE / 'src'
OUT = BASE / 'out'


def make_fixtures():
    if SRC.exists():
        shutil.rmtree(BASE)
    SRC.mkdir(parents=True)
    ff = shutil.which('ffmpeg')
    assert ff, 'ffmpeg не найден в PATH — тест требует его'
    base_cmd = ['-hide_banner', '-loglevel', 'error', '-y']
    subprocess.run([ff, *base_cmd,
                    '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=3',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '30',
                    '-c:a', 'aac', '-b:a', '64k', str(SRC / 'clip1.mov')], check=True)
    subprocess.run([ff, *base_cmd,
                    '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=3',
                    '-f', 'lavfi', '-i', 'sine=frequency=880:duration=3',
                    '-c:v', 'mpeg4', '-q:v', '10',
                    '-c:a', 'aac', '-b:a', '64k', str(SRC / 'clip2.avi')], check=True)
    shutil.copy(SRC / 'clip1.mov', SRC / 'dup_of_clip1.mov')
    (SRC / 'sub').mkdir(exist_ok=True)
    shutil.copy(SRC / 'clip1.mov', SRC / 'sub' / 'clip1.avi')   # то же имя, другая папка
    subprocess.run([ff, *base_cmd,
                    '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=4',
                    '-f', 'lavfi', '-i', 'sine=frequency=440:duration=4',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '20',
                    '-c:a', 'aac', '-b:a', '128k', str(SRC / 'big_h264.mp4')], check=True)


def main():
    from videoshrink.common import resolve_tools, norm
    from videoshrink.core import (scan_worker, encode_worker, result_summary,
                                  load_state, save_analysis_history,
                                  list_analysis_history, load_analysis_file,
                                  delete_analysis_file)
    from videoshrink.replace import collect_replaceable, replace_originals
    from videoshrink.dupes import scan as dupe_scan, find_groups

    make_fixtures()
    st = dict(sources=[str(SRC)], output=str(OUT), cq=28, jobs=2, min_size_mb=0,
              bpp_min=0.05, skip_hdr=True, downscale=False, ffmpeg_dir='',
              exclusions=[], cpu_fallback=True)
    tools = resolve_tools(st)
    cancel = threading.Event()

    def msg(kind, *a):
        if kind == 'log':
            print('  [log]', a[0])

    # 1. скан
    inv = scan_worker(st['sources'], st, tools, cancel, msg)
    assert len(inv['items']) == 5, f'ожидали 5 видео, нашли {len(inv["items"])}'
    assert {i['name']: i['action'] for i in inv['items']}['big_h264.mp4'] == 'encode'
    print('скан OK')

    # 2. история анализов
    assert save_analysis_history(st['output'], inv)
    hist = list_analysis_history(st['output'])
    assert hist, 'история пуста'
    assert len(load_analysis_file(st['output'], hist[0])['items']) == 5
    assert delete_analysis_file(st['output'], hist[0])
    assert not list_analysis_history(st['output'])
    print('история анализа OK')

    # 3. кодирование (в песочнице нет NVENC -> cpu_fallback)
    st['_nv_mode'] = 'none'
    state = encode_worker(inv, st, tools, cancel, msg)
    done = [r for r in state['files'].values() if r['status'] == 'done']
    assert done, 'нет успешно сжатых файлов'
    print(f'кодирование OK ({len(done)} файлов)')

    # 4. сводка
    summ = result_summary(inv, st, state)
    assert summ['counts'].get('done', 0) >= 1
    print('сводка OK:', summ['counts'])

    # 5. замена оригиналов
    pairs = collect_replaceable(st['output'], tools)
    assert pairs, 'нет пар для замены'
    rep = replace_originals([dict(src=p['src'], out=p['out'], src_size=p['src_size'])
                             for p in pairs], st['output'], tools, cancel, msg)
    assert rep['ok'] == len(pairs), rep
    assert rep['saved'] > 0
    state2 = load_state(st['output'])
    for p in pairs:
        assert Path(p['src']).with_suffix('.mp4').exists(), p['src']
        r = state2['files'].get(norm(p['src']))
        assert r['status'] == 'replaced' and Path(r['backup']).exists()
    print('замена оригиналов OK')

    # 6. дубликаты
    ditems, _ = dupe_scan([str(SRC)], str(OUT), 8, 1, 2, False, cancel, msg, tools)
    found = find_groups(ditems, 10, 0.7, msg)
    labels = {label: groups for label, groups in found}
    exact = labels.get('Точные копии (хэш и размер)', [])
    names = labels.get('Совпадение имён', [])
    assert len(exact) >= 1, 'точная копия (clip1/dup_of_clip1) не найдена'
    assert len(names) >= 1, 'имена clip1 в разных папках не сгруппированы'
    # один алгоритм
    found_hash = find_groups(ditems, 10, 0.7, msg, algos=['hash'])
    assert all(label == 'Точные копии (хэш и размер)' for label, _ in found_hash)
    print('дубликаты OK (хэш + имена)')

    print('=' * 40)
    print('ALL CORE TESTS PASSED')


if __name__ == '__main__':
    main()
