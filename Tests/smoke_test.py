# -*- coding: utf-8 -*-
"""
Smoke-тест UI: строит всё приложение с мок-страницей и прогоняет основные
взаимодействия с реальными данными инвентаря/состояния.
Запуск из корня репозитория:  python Tests/smoke_test.py
"""
import sys
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class FakePage:
    def __getattr__(self, name):
        return MagicMock()

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value)

    def update(self, *a, **k): pass

    def add(self, *a, **k): pass

    def run_task(self, *a, **k): pass

    def run_thread(self, *a, **k): pass

    def show_dialog(self, *a, **k): pass

    def pop_dialog(self, *a, **k): pass


def make_fake_data():
    out = Path('/tmp/vshrink_fake')
    wd = out / '_video_shrink'
    (wd / 'analysis').mkdir(parents=True, exist_ok=True)
    items = []
    for i in range(8):
        p = f'/tmp/vshrink_fake/video{i}.mp4'
        items.append(dict(path=p, name=f'video{i}.mp4', folder=str(out),
                          size=10_000_000 + i * 1000, mtime=0,
                          sig=f'{10000000 + i * 1000}:0', dur=60.0 + i,
                          codec='h264', v_index=0, w=1920, h=1080, dw=1920, dh=1080,
                          rot=0, fps=30.0, bitrate=4_000_000, bpp=0.07,
                          pix_fmt='yuv420p', hdr=False, dovi=False, hdr10=False,
                          acodecs=['aac'], ach=2, creation='2026-01-01',
                          category='FullHD', action='encode', reason=''))
    items.append(dict(items[0], path=f'{out}/vert.mov', name='vert.mov',
                      w=1080, h=1920, dw=1080, dh=1920, category='FullHD', codec='mpeg4'))
    items.append(dict(items[0], path=f'{out}/4k.mp4', name='4k.mp4',
                      w=3840, h=2160, dw=3840, dh=2160, category='4K'))
    inv = dict(ts='2026-01-01T10:00:00', items=items, errors=[],
               others_n=3, others_sz=12345, sources=[str(out)])
    state = {'files': {}}
    for it in items:
        state['files'][it['path'].lower()] = dict(
            sig=it['sig'], status='done', reason='', src_size=it['size'],
            out_size=it['size'] // 2, out=f'{out}/out/{it["name"]}',
            ts='2026-01-01T10:05:00')
    json.dump(inv, open(wd / 'inventory.json', 'w', encoding='utf-8'),
              ensure_ascii=False)
    json.dump(inv, open(wd / 'analysis' / 'inventory_2026-01-01_100000.json', 'w',
                        encoding='utf-8'), ensure_ascii=False)
    json.dump(state, open(wd / 'state.json', 'w', encoding='utf-8'), ensure_ascii=False)
    (out / 'out').mkdir(exist_ok=True)
    for it in items:                       # фиктивные сжатые файлы на диске
        Path(f'{out}/out/{it["name"]}').touch()
    return inv


def main():
    import flet as ft
    from videoshrink.ui.app import App

    page = FakePage()
    app = App(page)
    app.st['output'] = '/tmp/vshrink_fake'
    app.inv = make_fake_data()

    def step(name, fn):
        try:
            fn()
            print(f'OK   {name}')
            return True
        except Exception:
            import traceback
            traceback.print_exc()
            print(f'FAIL {name}')
            return False

    fails = 0

    def d(kind, *a):
        app._dispatch(kind, a)

    fails += not step('dispatch report_result', lambda: d('report_result'))
    fails += not step('dispatch report_scan', lambda: d('report_scan'))
    fails += not step('dispatch finished', lambda: d('finished', 'encode', 'Готово!'))
    fails += not step('dispatch fatal', lambda: d('fatal', 'тест ошибки'))
    fails += not step('dispatch excl_changed', lambda: d('excl_changed'))
    fails += not step('dispatch dup prog', lambda: d('prog', 3, 8, 'x.mp4'))
    fails += not step('dispatch dup groups', lambda: d('dup_groups', [], []))
    fails += not step('dispatch dup_done', lambda: d('dup_done', 'Готово', None))

    def scan_rebuild():
        app.tab_report.mode = 'scan'
        app.tab_report.rebuild()
        assert len(app.tab_report.scan_list.controls) >= 10
    fails += not step('report scan rebuild with data', scan_rebuild)

    def filter_test():
        app.tab_report.dd_filter.value = '4K'
        app.tab_report._fill_scan_list()
        assert len(app.tab_report.scan_list.controls) == 1
        app.tab_report.tf_search.value = 'video1'
        app.tab_report._fill_scan_list()
        assert len(app.tab_report.scan_list.controls) == 1
        app.tab_report.tf_search.value = ''
        app.tab_report.dd_filter.value = 'Все'
        app.tab_report._fill_scan_list()
    fails += not step('report filter+search', filter_test)

    def excl_flow():
        it = app.app_inv_item if hasattr(app, 'app_inv_item') else app.inv['items'][0]
        app.tab_report.toggle_exclusion(it, True)
        assert norm_(it['path']) in app.tab_report._excl_marks
        app.tab_report.apply_exclusions()
        assert norm_(it['path']) in {norm_(p) for p in app.st['exclusions']}
        app.tab_report.clear_exclusions()
        assert not app.st['exclusions']
    from videoshrink.common import norm as norm_
    fails += not step('exclusions mark->apply->clear', excl_flow)

    def hist_test():
        assert len(app.tab_report.dd_history.options) == 1
    fails += not step('history dropdown', hist_test)

    def result_rebuild():
        app.tab_report.mode = 'result'
        app.tab_report.rebuild()
        assert app.tab_report.result_list.controls
    fails += not step('result rebuild with data', result_rebuild)

    def replace_sel():
        r = app.tab_report._rows[0]
        app.tab_report.toggle_replace(r, True)
        assert len(app.tab_report._replace_sel) == 1
        app.tab_report.toggle_replace(r, False)
    fails += not step('replace toggle', replace_sel)

    def layout_wide():
        app.tab_compare._apply_layout(1920, 1080)
        assert type(app.tab_compare.media_area.content).__name__ == 'Column'

    def layout_vert():
        app.tab_compare._apply_layout(1080, 1920)
        assert type(app.tab_compare.media_area.content).__name__ == 'Row'

    def layout_toggle():
        app.tab_compare.toggle_layout()
        app.tab_compare.toggle_layout()
    fails += not step('compare layout wide->column', layout_wide)
    fails += not step('compare layout vertical->row', layout_vert)
    fails += not step('compare layout toggle', layout_toggle)

    fails += not step('compare load pair', lambda: app.tab_compare._load_pair(
        '/tmp/vshrink_fake/video0.mp4', '/tmp/vshrink_fake/out/video0.mp4'))

    def dupes_show():
        ditems = [dict(path=f'/tmp/d{i}.mp4', size=100 + i, dur=10.0, w=1920, h=1080,
                       codec='h264', br=2000, hashes=list(range(12))) for i in range(3)]
        app.tab_dupes._show_groups([('Точные копии (хэш и размер)', [0, 1, 2])], ditems)
        assert app.tab_dupes.results.controls
        gid = list(app.tab_dupes._members.keys())[0]
        app.tab_dupes._on_keep(gid, '/tmp/d1.mp4')
        assert app.tab_dupes._del[gid] == {'/tmp/d0.mp4', '/tmp/d2.mp4'}
    fails += not step('dupes groups + keep switch', dupes_show)

    def dupes_finish():
        app.tab_dupes.running = True
        app.tab_dupes.btn_run.disabled = True
        app.tab_dupes.on_message('dup_done', ('Готово', None))
        assert not app.tab_dupes.running
        assert not app.tab_dupes.btn_run.disabled
        assert app.tab_dupes.btn_stop.disabled
    fails += not step('dupes buttons reset on done', dupes_finish)

    fails += not step('diag messages', lambda: (app.tab_diag.on_message('diag_text', 'отчёт'),
                                                app.tab_diag.on_message('diag_done', ())))
    fails += not step('startup status', lambda: app._startup_status())

    def sort_items():
        from videoshrink.ui.tab_report import SORTS
        rows = [dict(name='b.mp4', size=10), dict(name='a.mov', size=900),
                dict(name='c.avi', size=100)]
        app.tab_report._sort_items(rows)          # имя А-Я
        assert [r['name'] for r in rows] == ['a.mov', 'b.mp4', 'c.avi']
        app.tab_report._sort_items(rows, type('DD', (), {'value': SORTS[2]})())
        assert [r['name'] for r in rows] == ['a.mov', 'c.avi', 'b.mp4']
        app.tab_report._sort_items(rows, type('DD', (), {'value': SORTS[3]})())
        assert [r['name'] for r in rows] == ['b.mp4', 'c.avi', 'a.mov']
    fails += not step('sorting name/size', sort_items)

    def select_all():
        app.tab_report.mode = 'result'
        app.tab_report.rebuild()
        app.tab_report.select_all_replace()
        n_done = sum(1 for r in app.tab_report._rows
                     if r['status'] == 'done' and __import__('os').path.exists(r['out']))
        assert len(app.tab_report._replace_sel) == n_done
        assert not app.tab_report.btn_replace.disabled
        app.tab_report.clear_replace_sel()
        assert not app.tab_report._replace_sel
        assert app.tab_report.btn_replace.disabled
    fails += not step('select all / clear selection', select_all)

    def replace_list_unpack():
        d('replace_list', [], ('ff', 'fp'))       # пустой список — не должно падать
        d('replace_list', [dict(src='x', out='y', src_size=1)], ('ff', 'fp'))
    fails += not step('replace_list unpack (баг №5)', replace_list_unpack)

    def nav_switch():
        app.show_tab(1)
        assert app.nav.selected_index == 1
        assert app.footer.visible is False      # Отчёты — без футера
        app.show_tab(0)
        assert app.footer.visible is True
        app.show_tab(2)
        assert app.footer.visible is False      # Сравнение
        app.show_tab(3)
        assert app.footer.visible is True       # Дубликаты
        app.show_tab(4)
        assert app.footer.visible is False      # Диагностика
        app.show_tab(0)
    fails += not step('nav switch + footer visibility', nav_switch)

    print('=' * 40)
    print('PASSED' if not fails else f'{fails} FAILURES')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()
