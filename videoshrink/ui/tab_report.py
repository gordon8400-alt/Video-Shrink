# -*- coding: utf-8 -*-
"""
Вкладка «Отчёты» — отчёт анализа и отчёт результата прямо в приложении
(без браузера), плюс замена оригиналов перекодированными файлами.
"""
import os
import json
import threading
from pathlib import Path

import flet as ft

from ..common import human, dur_str, norm, open_in_shell
from ..core import est_factor, result_summary, load_state
from ..replace import collect_replaceable, replace_originals

STATUS_LABELS = {
    'done': 'Сжато', 'kept_original': 'Оставлен оригинал', 'error': 'Ошибка',
    'excluded': 'Исключено', 'pending': 'Не сжато', 'replaced': 'Заменён',
}
STATUS_COLORS = {
    'done': ft.Colors.GREEN_300, 'kept_original': ft.Colors.BLUE_200,
    'error': ft.Colors.RED_300, 'excluded': ft.Colors.GREY_400,
    'pending': ft.Colors.AMBER_200, 'replaced': ft.Colors.PURPLE_200,
}
CATS = ['Все', 'В сжатие', 'Пропуск', '4K', '2K', 'FullHD', 'HD', 'SD']


class TabReport:
    def __init__(self, app):
        self.app = app
        self.fp_file = ft.FilePicker()
        self._rows = []            # строки результата
        self._replace_sel = set()  # пути на замену
        self._replace_verified = {}

        # ---------- режим ----------
        self.mode = 'scan'
        self.seg_mode = ft.SegmentedButton(
            segments=[ft.Segment('scan', label=ft.Text('Отчёт анализа')),
                      ft.Segment('result', label=ft.Text('Отчёт результата'))],
            selected={'scan'}, allow_empty_selection=False,
            on_change=self.on_mode_change)

        self.summary_box = ft.Row([], spacing=10, wrap=True)
        self.body = ft.Column([ft.Text('Пока нет данных. Запустите анализ на вкладке «Сжатие».',
                                       color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE))],
                              expand=True, scroll=ft.ScrollMode.AUTO)

        self.view = ft.Container(
            ft.Column([
                ft.Row([self.seg_mode,
                        ft.IconButton(ft.Icons.REFRESH, tooltip='Обновить',
                                      on_click=self.refresh_clicked)], spacing=10),
                self.summary_box,
                self.body,
            ], spacing=10, expand=True),
            padding=14, expand=True,
        )

    # ================= переключение режима =================
    def on_mode_change(self, e=None):
        sel = self.seg_mode.selected or set()
        self.mode = 'result' if 'result' in sel else 'scan'
        self.rebuild()

    def refresh_clicked(self, e=None):
        self.rebuild()

    def on_running_changed(self, on):
        pass

    # ================= сборка =================
    def rebuild(self):
        if self.mode == 'scan':
            self._rebuild_scan()
        else:
            self._rebuild_result()
        self.app.page.update()

    # ---------- отчёт анализа ----------
    def _rebuild_scan(self):
        inv = self.app.inv
        if not inv:
            wd = self.app.workdir()
            try:
                inv = json.loads((wd / 'inventory.json').read_text(encoding='utf-8'))
                self.app.inv = inv
            except Exception:
                inv = None
        self.summary_box.controls = []
        if not inv:
            self.body.controls = [ft.Text('Пока нет данных. Запустите анализ на вкладке «Сжатие».',
                                          color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE))]
            return
        items = inv['items']
        enc = [i for i in items if i['action'] == 'encode']
        skip = [i for i in items if i['action'] == 'skip']
        sz_all = sum(i['size'] for i in items)
        sz_enc = sum(i['size'] for i in enc)
        est_new = sum(i['size'] * est_factor(i) for i in enc)
        speed_map = {'4K': 1.6, '2K': 3.0, 'FullHD': 6.0, 'HD': 9.0, 'SD': 12.0}
        hours = sum((i['dur'] or 0) / speed_map[i['category']] for i in enc) \
            / max(1, self.app.st.get('jobs', 2)) / 3600
        self.summary_box.controls = [
            self._stat('Всего видео', f"{len(items)} шт · {human(sz_all)}", ft.Colors.BLUE_200),
            self._stat('В сжатие', f"{len(enc)} шт · {human(sz_enc)}", ft.Colors.GREEN_300),
            self._stat('Пропуск', f'{len(skip)} шт · {human(sz_all - sz_enc)}',
                       ft.Colors.AMBER_200),
            self._stat('Ожидаемая экономия', f'≈ {human(sz_enc - est_new)}', ft.Colors.TEAL_200),
            self._stat('Время сжатия', f'≈ {hours:.1f} ч', ft.Colors.PURPLE_200),
        ]
        self.summary_box.controls.append(
            self._stat('Ошибки чтения', str(len(inv['errors'])),
                       ft.Colors.RED_300 if inv['errors'] else ft.Colors.GREY_400))

        self.dd_filter = ft.Dropdown(
            value='Все', options=[ft.DropdownOption(c) for c in CATS],
            label='Фильтр', width=160, on_select=lambda e: self._fill_scan_list())
        self.tf_search = ft.TextField(label='Поиск по имени', width=240, expand=True,
                                      on_select=lambda e: self._fill_scan_list())
        self.lbl_sel = ft.Text('', size=12, color=ft.Colors.AMBER_200)
        btn_clear = ft.OutlinedButton('Сбросить исключения', icon=ft.Icons.CLEAR_ALL,
                                      on_click=self.clear_exclusions)
        body_col = ft.Column([
            ft.Row([self.dd_filter, self.tf_search, self.lbl_sel, btn_clear], spacing=10),
            ft.Container(ft.ListView([], expand=True, spacing=4, padding=2),
                         expand=True),
        ], spacing=8, expand=True)
        self.body.controls = [body_col]
        self.scan_list = body_col.controls[1].content
        self._fill_scan_list()

    def _stat(self, label, value, color):
        return ft.Container(
            ft.Column([ft.Text(value, size=15, weight=ft.FontWeight.BOLD, color=color),
                       ft.Text(label, size=11,
                               color=ft.Colors.with_opacity(0.65, ft.Colors.WHITE))],
                      spacing=1),
            bgcolor=ft.Colors.with_opacity(0.07, ft.Colors.WHITE),
            border_radius=8, padding=ft.Padding(left=8, right=14, top=8, bottom=14),
        )

    def _fill_scan_list(self):
        inv = self.app.inv
        if not inv:
            return
        flt = self.dd_filter.value if hasattr(self, 'dd_filter') else 'Все'
        q = (self.tf_search.value or '').lower() if hasattr(self, 'tf_search') else ''
        excl = {norm(p) for p in self.app.st.get('exclusions') or []}
        rows = []
        for it in inv['items']:
            if flt == 'В сжатие' and it['action'] != 'encode':
                continue
            if flt == 'Пропуск' and it['action'] != 'skip':
                continue
            if flt in ('4K', '2K', 'FullHD', 'HD', 'SD') and it['category'] != flt:
                continue
            if q and q not in it['name'].lower():
                continue
            rows.append(it)
        controls = []
        for it in rows:
            is_excl = norm(it['path']) in excl
            controls.append(self._scan_row(it, is_excl))
        self.scan_list.controls = controls
        n_excl = len(self.app.st.get('exclusions') or [])
        self.lbl_sel.value = f'Исключений: {n_excl}'
        self.app.page.update()

    def _scan_row(self, it, is_excl):
        status_color = (ft.Colors.RED_300 if it['action'] == 'skip'
                        else ft.Colors.GREEN_300)
        meta = (f"{it['category']} {it['dw']}×{it['dh']} · {it['codec'].upper()} · "
                f"{human(it['size'])} · {dur_str(it['dur'])} · "
                f"{it['bitrate'] // 1000} кбит/с · {str(it['creation'])[:10]}")
        reason = '' if it['action'] == 'encode' else f" · {it['reason']}"
        hdr = ' · HDR' if it['hdr'] else ''
        cb = ft.Checkbox(value=is_excl, tooltip='Исключить из сжатия',
                         on_change=lambda e, it_=it: self.toggle_exclusion(it_, e.control.value))
        return ft.Container(
            ft.Row([
                cb,
                ft.Column([
                    ft.Row([
                        ft.Icon(ft.Icons.VIDEO_FILE_OUTLINED, size=16, color=ft.Colors.TEAL_200),
                        ft.Text(it['name'], size=13, weight=ft.FontWeight.W_500, expand=True,
                                selectable=True),
                        ft.Text(('в сжатие' + reason) if it['action'] == 'encode'
                                else ('пропуск' + reason),
                                size=11, color=status_color),
                    ], spacing=6),
                    ft.Text(meta + hdr, size=11,
                            color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE), selectable=True),
                ], spacing=2, expand=True),
                ft.IconButton(ft.Icons.PLAY_ARROW, tooltip='Открыть в плеере',
                              icon_size=18, on_click=lambda e, p=it['path']: open_in_shell(p)),
                ft.IconButton(ft.Icons.FOLDER_OPEN, tooltip='Открыть папку',
                              icon_size=18,
                              on_click=lambda e, p=it['folder']: open_in_shell(p)),
            ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=ft.Colors.with_opacity(0.05 if it['action'] == 'encode' else 0.02,
                                        ft.Colors.TEAL),
            border_radius=8, padding=ft.Padding(left=4, right=10, top=4, bottom=10),
        )

    def toggle_exclusion(self, it, checked):
        lst = list(self.app.st.get('exclusions') or [])
        k = norm(it['path'])
        lst = [p for p in lst if norm(p) != k]
        if checked:
            lst.append(it['path'])
        self.app.st['exclusions'] = lst
        self.app.save()
        self.app.msg('excl_changed')

    def clear_exclusions(self, e=None):
        self.app.st['exclusions'] = []
        self.app.save()
        self._fill_scan_list()
        self.app.msg('excl_changed')
        self.app.page.update()

    # ---------- отчёт результата ----------
    def _rebuild_result(self):
        self.summary_box.controls = []
        inv = self.app.inv
        if not inv:
            self.body.controls = [ft.Text('Сначала запустите анализ и сжатие.',
                                          color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE))]
            return
        st = self.app.st
        wd = self.app.workdir()
        state = load_state(st['output'])
        summ = result_summary(inv, st, state)
        self.app.result = summ
        self._rows = summ['rows']
        self._replace_sel = set()
        self._replace_verified = {}

        self.summary_box.controls = [
            self._stat('Сжато успешно', str(summ['counts'].get('done', 0)), ft.Colors.GREEN_300),
            self._stat('Оставлен оригинал', str(summ['counts'].get('kept_original', 0)),
                       ft.Colors.BLUE_200),
            self._stat('Ошибки', str(summ['counts'].get('error', 0)),
                       ft.Colors.RED_300 if summ['counts'].get('error') else ft.Colors.GREY_400),
            self._stat('Было', human(summ['before']), ft.Colors.WHITE),
            self._stat('Стало', human(summ['after']), ft.Colors.WHITE),
            self._stat('Сэкономлено', f"{human(summ['saved'])} (−{summ['pct']:.1f}%)",
                       ft.Colors.TEAL_200),
        ]

        # таблица по исходным папкам
        tbl_rows = []
        for root, (n, b, a) in sorted(summ['per_root'].items()):
            sv = b - a
            tbl_rows.append(ft.DataRow(cells=[
                ft.DataCell(ft.Text(str(root), size=11, expand=True)),
                ft.DataCell(ft.Text(str(n), size=11)),
                ft.DataCell(ft.Text(human(b), size=11)),
                ft.DataCell(ft.Text(human(a), size=11)),
                ft.DataCell(ft.Text(f'{human(sv)} (−{sv / b * 100:.0f}%)' if b else '—', size=11)),
            ]))
        per_root_table = ft.DataTable(
            columns=[ft.DataColumn(ft.Text('Папка', size=11, weight=ft.FontWeight.BOLD)),
                     ft.DataColumn(ft.Text('Файлов', size=11, weight=ft.FontWeight.BOLD)),
                     ft.DataColumn(ft.Text('Было', size=11, weight=ft.FontWeight.BOLD)),
                     ft.DataColumn(ft.Text('Стало', size=11, weight=ft.FontWeight.BOLD)),
                     ft.DataColumn(ft.Text('Экономия', size=11, weight=ft.FontWeight.BOLD))],
            rows=tbl_rows,
            heading_row_height=32, data_row_min_height=30, data_row_max_height=44,
        )

        # кнопки замены
        self.btn_replace = ft.FilledButton(
            'Заменить отмеченные оригиналы перекодированными',
            icon=ft.Icons.SWAP_HORIZONTAL_CIRCLE, on_click=self.replace_clicked,
            style=ft.ButtonStyle(bgcolor={ft.ControlState.DEFAULT: ft.Colors.RED_700}),
            disabled=True)
        self.btn_check_replace = ft.OutlinedButton('Найти готовые к замене',
                                                   icon=ft.Icons.CHECKLIST,
                                                   on_click=self.find_replaceable)
        self.lbl_replace = ft.Text('Замена: отметьте сжатые файлы со статусом «Сжато» и нажмите '
                                   '«Найти готовые к замене».', size=12,
                                   color=ft.Colors.with_opacity(0.7, ft.Colors.WHITE))

        self.result_list = ft.ListView([], expand=True, spacing=4, padding=2)
        self._fill_result_list()

        self.body.controls = [ft.Column([
            per_root_table if tbl_rows else ft.Text(''),
            ft.Container(
                ft.Column([
                    ft.Text('Замена оригиналов', weight=ft.FontWeight.BOLD, size=13,
                            color=ft.Colors.RED_200),
                    ft.Row([self.btn_check_replace, self.btn_replace, self.lbl_replace],
                           spacing=10, wrap=True),
                ], spacing=6),
                bgcolor=ft.Colors.with_opacity(0.06, ft.Colors.RED),
                border=ft.Border.all(1, ft.Colors.with_opacity(0.2, ft.Colors.RED)),
                border_radius=10, padding=10,
            ),
            self.result_list,
        ], spacing=10, expand=True)]
        self.app.page.update()

    def _fill_result_list(self):
        controls = []
        for r in self._rows:
            controls.append(self._result_row(r))
        self.result_list.controls = controls
        self.app.page.update()

    def _result_row(self, r):
        it = r['item']
        st_name = STATUS_LABELS.get(r['status'], r['status'])
        color = STATUS_COLORS.get(r['status'], ft.Colors.GREY_400)
        delta = ''
        if r['status'] == 'done' and it['size']:
            delta = f" · −{(it['size'] - r['out_size']) / it['size'] * 100:.0f}%"
        meta = (f"{it['category']} {it['dw']}×{it['dh']} · {it['codec'].upper()} · "
                f"{human(it['size'])} · {dur_str(it['dur'])}")
        row_ctl = ft.Row([
            ft.Column([
                ft.Row([
                    ft.Icon(ft.Icons.VIDEO_FILE_OUTLINED, size=16, color=ft.Colors.TEAL_200),
                    ft.Text(it['name'], size=13, weight=ft.FontWeight.W_500, expand=True,
                            selectable=True),
                    ft.Text(st_name + delta, size=11, color=color),
                ], spacing=6),
                ft.Text(meta, size=11, color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE),
                        selectable=True),
            ], spacing=2, expand=True),
            ft.IconButton(ft.Icons.PLAY_ARROW, tooltip='Открыть оригинал в плеере',
                          icon_size=18, on_click=lambda e, p=it['path']: open_in_shell(p)),
            ft.IconButton(ft.Icons.MOVIE, tooltip='Открыть сжатый файл в плеере',
                          icon_size=18,
                          on_click=lambda e, p=r['out']: open_in_shell(p) if p and os.path.exists(p) else None),
        ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        if r['status'] == 'done' and r['out'] and os.path.exists(r['out']):
            cb = ft.Checkbox(tooltip='Отметить для замены оригинала',
                             on_change=lambda e, r_=r: self.toggle_replace(r_, e.control.value))
            row_ctl.controls.insert(0, cb)
        return ft.Container(row_ctl,
                            bgcolor=ft.Colors.with_opacity(0.05, ft.Colors.TEAL),
                            border_radius=8, padding=ft.Padding(left=4, right=10, top=4, bottom=10))

    def toggle_replace(self, r, checked):
        if checked:
            self._replace_sel.add(norm(r['out']))
        else:
            self._replace_sel.discard(norm(r['out']))
        n = len(self._replace_sel)
        self.lbl_replace.value = (f'Отмечено для замены: {n}' if n
                                  else 'Замена: отметьте файлы или нажмите '
                                       '«Проверить и отметить готовые».')
        self.btn_replace.disabled = n == 0
        self.app.page.update()

    def find_replaceable(self, e=None):
        """Проверка: какие «Сжато»-пары реально готовы к замене."""
        try:
            from ..common import resolve_tools
            tools = resolve_tools(self.app.st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.app.msg('phase', 'Проверяю готовые к замене…')
        self.app.page.run_thread(self._find_replaceable_thread, tools)

    def _find_replaceable_thread(self, tools):
        try:
            out_root = self.app.st['output']
            pairs = collect_replaceable(out_root, tools)
            self.app.msg('replace_list', (pairs, tools))
        except Exception as ex:
            self.app.msg('fatal', f'Не удалось получить список: {ex}')

    # ---------- двойное предупреждение и запуск ----------
    def replace_clicked(self, e=None):
        n = len(self._replace_sel)
        if not n:
            self.app.info('Замена', 'Ничего не отмечено.')
            return

        def step2():
            self._replace_warning2(n)
        self.app.confirm(
            'Замена оригиналов — предупреждение 1 из 2',
            f'Будет заменено файлов: {n}.\n\n'
            'На место каждого оригинала встанет сжатый MP4.\n'
            'Оригиналы НЕ удаляются — они перемещаются в папку\n'
            '"_video_shrink\\originals_backup" внутри папки результатов.\n\n'
            'Продолжить?',
            step2, yes_label='Продолжить')

    def _replace_warning2(self, n):
        """Второе предупреждение: обязательная галочка подтверждения."""
        ck = ft.Checkbox(
            label='Я понимаю: оригиналы переедут в резервную папку, а на их месте окажутся '
                  'сжатые MP4.')
        btn_cancel = ft.TextButton('Отмена', on_click=lambda e: self.app.page.pop_dialog())
        btn_go = ft.FilledButton(f'Заменить: {n} файл(ов)', disabled=True)

        def on_ck(e):
            btn_go.disabled = not ck.value
            self.app.page.update()
        ck.on_change = on_ck

        def go(e):
            self.app.page.pop_dialog()
            self._do_replace()

        btn_go.on_click = go
        self.app._dialog(
            'ПОДТВЕРЖДЕНИЕ замены — шаг 2 из 2',
            ft.Container(ft.Column([
                ft.Text(f'Последний шаг. Файлов к замене: {n}.', size=13),
                ck,
            ], spacing=10), width=480),
            [btn_cancel, btn_go])

    def _do_replace(self):
        records = self._sel_records()
        if not records:
            return
        try:
            from ..common import resolve_tools
            tools = resolve_tools(self.app.st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.app.cancel.clear()
        self.app.msg('phase', 'Заменяю оригиналы…')
        self.app.page.run_thread(self._replace_thread, records, tools)

    def _sel_records(self):
        out = []
        for r in self._rows:
            if r['status'] == 'done' and norm(r['out']) in self._replace_sel:
                out.append(dict(src=r['item']['path'], out=r['out'],
                                src_size=r['item']['size']))
        return out

    def _replace_thread(self, records, tools):
        out_root = self.app.st['output']
        try:
            summ = replace_originals(records, out_root, tools, self.app.cancel, self.app.msg)
            self.app.msg('replace_summary', summ)
        except Exception as ex:
            self.app.msg('fatal', f'Замена прервана: {ex}')

    # ================= сообщения =================
    def on_message(self, kind, a):
        if kind in ('report_scan', 'report_result'):
            self.rebuild()
            self.app.tabs.selected_index = 1
            return True
        if kind == 'replace_list':
            pairs, tools = a
            self._apply_replace_candidates(pairs, tools)
            return True
        if kind == 'replace_summary':
            summ = a[0]
            self.mode = 'result'
            self.seg_mode.selected = {'result'}
            self.rebuild()
            self.app.info('Замена оригиналов',
                          f"Заменено: {summ['ok']}, ошибок: {summ['err']}, "
                          f"пропущено: {summ['skip']}.\n"
                          f"Оригиналы сохранены в папке originals_backup "
                          f"(освобождено {human(summ['saved'])}).")
            return True
        if kind == 'replaced':
            _, name, bpath = a
            self.app.lbl_phase.value = f'Замена… готово файлов: {name}'
            return True
        return False

    def _apply_replace_candidates(self, pairs, tools):
        """Отметить готовые пары; снять отметку с проблемных (проверка длительности)."""
        by_out = {norm(p['out']): p for p in pairs}
        valid, bad = 0, 0
        new_sel = set()
        for r in self._rows:
            if r['status'] != 'done':
                continue
            k = norm(r['out'])
            if k in by_out:
                ok, why = True, ''
                try:
                    from ..replace import verify_pair
                    ok, why = verify_pair(by_out[k], tools)
                except Exception as ex:
                    ok, why = False, str(ex)
                if ok:
                    new_sel.add(k)
                    valid += 1
                else:
                    bad += 1
                    self.app.msg('log', f"⊘ {r['item']['name']}: не готово к замене ({why})")
        self._replace_sel = new_sel
        # перерисовать список, чтобы появились галочки
        self._fill_result_list()
        self.btn_replace.disabled = valid == 0
        self.lbl_replace.value = (f'Готово к замене: {valid}' +
                                  (f', проблемных снято с отметки: {bad}' if bad else ''))
        self.app.msg('phase', 'Проверка готовых к замене завершена.')
        self.app.page.update()
