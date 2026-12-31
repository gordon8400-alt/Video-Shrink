# -*- coding: utf-8 -*-
"""
Вкладка «Отчёты» — отчёт анализа и отчёт результата прямо в приложении
(без браузера): списки файлов, просмотр видео в окне, исключения галочками,
история анализов, замена оригиналов перекодированными файлами.
"""
import os
import json
import threading
from pathlib import Path

import flet as ft
import flet_video

from ..common import human, dur_str, norm, open_in_shell, resolve_tools
from ..core import (est_factor, result_summary, load_state,
                    list_analysis_history, load_analysis_file, delete_analysis_file)
from ..replace import collect_replaceable, replace_originals, fix_creation_dates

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
SORTS = ['По имени (А-Я)', 'По имени (Я-А)', 'По размеру (убыв.)', 'По размеру (возр.)']
ROW_LIMIT = 300   # Column не виртуализирован — ограничиваем количество строк


class TabReport:
    def __init__(self, app):
        self.app = app
        self._rows = []            # строки результата
        self._replace_sel = set()  # пути на замену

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
                              expand=True)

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

    # ================= история анализов =================
    def _history_row(self, inv):
        """Строка с выпадающим списком сохранённых анализов."""
        files = list_analysis_history(self.app.st.get('output') or '')
        opts = [ft.DropdownOption(f) for f in files]
        self.dd_history = ft.Dropdown(
            label='История анализов', expand=True,
            options=opts,
            value=(opts[0].key if opts else None),
            on_select=lambda e: None,
        )
        btn_load = ft.OutlinedButton('Загрузить выбранный', icon=ft.Icons.FOLDER_OPEN,
                                     on_click=self.load_history,
                                     disabled=not opts)
        btn_del = ft.IconButton(ft.Icons.DELETE_OUTLINE, tooltip='Удалить выбранный анализ',
                                on_click=self.delete_history, disabled=not opts)
        cur = inv.get('ts', '') if inv else ''
        return ft.Container(
            ft.Row([
                ft.Icon(ft.Icons.HISTORY, size=16, color=ft.Colors.TEAL_200),
                self.dd_history,
                btn_load, btn_del,
                ft.Text(f'Текущий: {cur}' if cur else '', size=11,
                        color=ft.Colors.with_opacity(0.55, ft.Colors.WHITE)),
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=ft.Colors.with_opacity(0.05, ft.Colors.TEAL),
            border_radius=8, padding=8,
        )

    def load_history(self, e=None):
        fn = getattr(self.dd_history, 'value', None)
        if not fn:
            return
        try:
            inv = load_analysis_file(self.app.st.get('output') or '', fn)
            self.app.inv = inv
            self._excl_marks = set()
            self.mode = 'scan'
            self.seg_mode.selected = {'scan'}
            self.rebuild()
            self.app.show_snack(f'Загружен анализ: {fn}')
        except Exception as ex:
            self.app.error('История', f'Не удалось загрузить анализ: {ex}')

    def delete_history(self, e=None):
        fn = getattr(self.dd_history, 'value', None)
        if not fn:
            return

        def do_del():
            try:
                delete_analysis_file(self.app.st.get('output') or '', fn)
                self.app.show_snack(f'Удалён анализ: {fn}')
                self.rebuild()
            except Exception as ex:
                self.app.error('История', f'Не удалось удалить: {ex}')
        self.app.confirm('Удаление анализа',
                         f'Удалить сохранённый анализ?\n{fn}\n\n'
                         '(state.json и сжатые файлы не трогаются)',
                         do_del, yes_label='Удалить')

    # ---------- отчёт анализа ----------
    def _load_inv(self):
        inv = self.app.inv
        if not inv:
            wd = self.app.workdir()
            try:
                inv = json.loads((wd / 'inventory.json').read_text(encoding='utf-8'))
                self.app.inv = inv
            except Exception:
                inv = None
        return inv

    def _rebuild_scan(self):
        inv = self._load_inv()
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
            self._stat('Ошибки чтения', str(len(inv['errors'])),
                       ft.Colors.RED_300 if inv['errors'] else ft.Colors.GREY_400),
        ]

        self.dd_filter = ft.Dropdown(
            value='Все', options=[ft.DropdownOption(c) for c in CATS],
            label='Фильтр', width=170, on_select=lambda e: self._fill_scan_list())
        self.dd_sort = ft.Dropdown(
            value=SORTS[0], options=[ft.DropdownOption(c) for c in SORTS],
            label='Сортировка', width=210, on_select=lambda e: self._fill_scan_list())
        self.tf_search = ft.TextField(label='Поиск по имени', width=220,
                                      on_change=lambda e: self._fill_scan_list())
        self.lbl_sel = ft.Text('', size=12, color=ft.Colors.AMBER_200)
        btn_add_excl = ft.FilledButton('Добавить в исключения', icon=ft.Icons.PLAYLIST_ADD_CHECK,
                                       on_click=self.apply_exclusions)
        btn_clear = ft.OutlinedButton('Сбросить исключения', icon=ft.Icons.CLEAR_ALL,
                                      on_click=self.clear_exclusions)
        self.scan_list = ft.Column([], scroll=ft.ScrollMode.AUTO, expand=True, spacing=4)
        body_col = ft.Column([
            self._history_row(inv),
            ft.Row([self.dd_filter, self.dd_sort, self.tf_search, self.lbl_sel,
                    btn_add_excl, btn_clear], spacing=10, wrap=True),
            self.scan_list,
        ], spacing=8, expand=True)
        self.body.controls = [body_col]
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
        if not inv or not hasattr(self, 'scan_list'):
            return
        if not hasattr(self, '_excl_marks'):
            self._excl_marks = set()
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
        self._sort_items(rows)
        controls = []
        for it in rows:
            is_excl = (norm(it['path']) in excl
                       or norm(it['path']) in getattr(self, '_excl_marks', set()))
            controls.append(self._scan_row(it, is_excl))
        if not controls:
            controls = [ft.Text('Ничего не найдено по фильтру.', size=12,
                                color=ft.Colors.with_opacity(0.5, ft.Colors.WHITE))]
        elif len(controls) > ROW_LIMIT:
            controls = controls[:ROW_LIMIT] + [ft.Text(
                f'Показаны первые {ROW_LIMIT} из {len(rows)} файлов — уточните фильтр или поиск.',
                size=11, color=ft.Colors.with_opacity(0.55, ft.Colors.WHITE))]
        self.scan_list.controls = controls
        self._upd_sel_label()
        self.app.page.update()

    def _upd_sel_label(self):
        n_excl = len(self.app.st.get('exclusions') or [])
        n_mark = len(getattr(self, '_excl_marks', ()))
        parts = []
        if n_mark:
            parts.append(f'Отмечено галочками: {n_mark}')
        parts.append(f'Исключений: {n_excl}')
        self.lbl_sel.value = ' · '.join(parts)

    def _sort_items(self, rows, dd=None):
        """Сортировка строк анализа (flat) и результата (dict с ключом 'item')."""
        dd = dd or getattr(self, 'dd_sort', None)
        val = dd.value if dd is not None else SORTS[0]

        def name_of(x):
            it = x.get('item', x)
            return str(it.get('name', '')).lower()

        def size_of(x):
            it = x.get('item', x)
            return it.get('size', 0) or 0

        if val == SORTS[1]:
            rows.sort(key=name_of, reverse=True)
        elif val == SORTS[2]:
            rows.sort(key=size_of, reverse=True)
        elif val == SORTS[3]:
            rows.sort(key=size_of)
        else:
            rows.sort(key=name_of)

    def _scan_row(self, it, is_excl):
        status_color = (ft.Colors.RED_300 if it['action'] == 'skip'
                        else ft.Colors.GREEN_300)
        meta = (f"{it['category']} {it['dw']}×{it['dh']} · {it['codec'].upper()} · "
                f"{human(it['size'])} · {dur_str(it['dur'])} · "
                f"{it['bitrate'] // 1000} кбит/с · {str(it['creation'])[:10]}")
        reason = '' if it['action'] == 'encode' else f" · {it['reason']}"
        hdr = ' · HDR' if it['hdr'] else ''
        cb = ft.Checkbox(value=is_excl,
                         tooltip='Отметить для исключения, затем кнопка «Добавить в исключения»',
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
                ft.IconButton(ft.Icons.PLAY_CIRCLE_OUTLINE, tooltip='Просмотр в приложении',
                              icon_size=20, icon_color=ft.Colors.TEAL_200,
                              on_click=lambda e, p=it['path']: self.preview_file(p, it['name'])),
                ft.IconButton(ft.Icons.PLAY_ARROW, tooltip='Открыть в системном плеере (VLC/MPC-HC)',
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
        """Галочка только помечает файл; применение — кнопкой «Добавить в исключения»."""
        k = norm(it['path'])
        if checked:
            self._excl_marks.add(k)
        else:
            self._excl_marks.discard(k)
        self._upd_sel_label()
        self.app.page.update()

    def apply_exclusions(self, e=None):
        """Применить отметки галочками к списку исключений."""
        marks = getattr(self, '_excl_marks', set())
        if not marks:
            self.app.show_snack('Ничего не отмечено галочками.')
            return
        lst = list(self.app.st.get('exclusions') or [])
        have = {norm(p) for p in lst}
        added = 0
        for m in marks:
            if m not in have:
                lst.append(m)
                added += 1
        self.app.st['exclusions'] = lst
        self.app.save()
        self.app.msg('excl_changed')
        self._upd_sel_label()
        self.app.page.update()
        self.app.show_snack(f'Добавлено в исключения: {added} (всего {len(lst)}).')

    def clear_exclusions(self, e=None):
        self.app.st['exclusions'] = []
        self._excl_marks = set()
        self.app.save()
        self._fill_scan_list()
        self.app.msg('excl_changed')
        self.app.page.update()

    # ---------- просмотр видео в приложении ----------
    def preview_file(self, path, name, note=''):
        """Диалог с видеоплеером прямо в приложении."""
        if not path or not os.path.exists(path):
            self.app.info('Просмотр', 'Файл не найден на диске.')
            return

        async def _do():
            v = flet_video.Video(
                playlist=[flet_video.VideoMedia(resource=str(path))],
                fit=ft.BoxFit.CONTAIN, fill_color=ft.Colors.BLACK,
                controls=flet_video.MaterialDesktopVideoControls(),
                expand=True, height=430,
            )
            meta = []
            try:
                tools = resolve_tools(self.app.st)
                from ..core import probe_file, parse_probe
                it = parse_probe(probe_file(tools[1], path), path)
                if it:
                    meta.append(f"{it['category']} {it['dw']}×{it['dh']} · "
                                f"{it['codec'].upper()} · {human(it['size'])} · "
                                f"{dur_str(it['dur'])}")
            except Exception:
                pass
            dlg = ft.AlertDialog(
                modal=False,
                title=ft.Text(name[:70], size=15, weight=ft.FontWeight.BOLD),
                content=ft.Container(
                    ft.Column([
                        v,
                        ft.Text(' · '.join(meta) + (f' · {note}' if note else ''),
                                size=11, color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE),
                                selectable=True),
                    ], spacing=6, tight=True),
                    width=860,
                ),
                actions=[ft.FilledButton('Закрыть', on_click=lambda e: self.app.page.pop_dialog())],
            )
            self.app.page.show_dialog(dlg)
        self.app.page.run_task(_do)

    # ---------- отчёт результата ----------
    def _rebuild_result(self):
        self.summary_box.controls = []
        inv = self._load_inv()
        if not inv:
            self.body.controls = [ft.Text('Сначала запустите анализ и сжатие.',
                                          color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE))]
            return
        st = self.app.st
        state = load_state(st['output'])
        summ = result_summary(inv, st, state)
        self.app.result = summ
        self._rows = summ['rows']
        self._replace_sel = set()

        self.summary_box.controls = [
            self._stat('Сжато успешно', str(summ['counts'].get('done', 0)), ft.Colors.GREEN_300),
            self._stat('Оставлен оригинал', str(summ['counts'].get('kept_original', 0)),
                       ft.Colors.BLUE_200),
            self._stat('Заменено', str(summ['counts'].get('replaced', 0)), ft.Colors.PURPLE_200),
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
                ft.DataCell(ft.Text(str(root), size=11)),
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
        self.btn_check_replace = ft.OutlinedButton('Проверить и отметить готовые',
                                                   icon=ft.Icons.CHECKLIST,
                                                   on_click=self.find_replaceable)
        self.btn_sel_all = ft.OutlinedButton('Выбрать все', icon=ft.Icons.SELECT_ALL,
                                             on_click=self.select_all_replace)
        self.btn_sel_none = ft.OutlinedButton('Снять выбор', icon=ft.Icons.CLEAR_ALL,
                                              on_click=self.clear_replace_sel)
        self.btn_fix_dates = ft.OutlinedButton('Исправить даты создания (по метаданным)',
                                               icon=ft.Icons.EVENT_AVAILABLE,
                                               on_click=self.fix_dates_clicked)
        self.dd_sort_r = ft.Dropdown(
            value=SORTS[0], options=[ft.DropdownOption(c) for c in SORTS],
            label='Сортировка', width=210,
            on_select=lambda e: self._fill_result_list())
        self.lbl_replace = ft.Text('Замена: «Выбрать все» → «Проверить и отметить готовые» '
                                   '→ «Заменить…».', size=12,
                                   color=ft.Colors.with_opacity(0.7, ft.Colors.WHITE))

        self.result_list = ft.Column([], scroll=ft.ScrollMode.AUTO, expand=True, spacing=4)
        self._fill_result_list()

        self.body.controls = [ft.Column([
            per_root_table if tbl_rows else ft.Text(''),
            ft.Container(
                ft.Column([
                    ft.Text('Замена оригиналов', weight=ft.FontWeight.BOLD, size=13,
                            color=ft.Colors.RED_200),
                    ft.Row([self.btn_check_replace, self.btn_replace, self.btn_sel_all,
                            self.btn_sel_none, self.btn_fix_dates, self.dd_sort_r,
                            self.lbl_replace],
                           spacing=10, wrap=True),
                ], spacing=6),
                bgcolor=ft.Colors.with_opacity(0.06, ft.Colors.RED),
                border=ft.Border.all(1, ft.Colors.with_opacity(0.2, ft.Colors.RED)),
                border_radius=10, padding=10,
            ),
            self.result_list,
        ], spacing=10, expand=True)]

    def _fill_result_list(self):
        rows = list(self._rows)
        self._sort_items(rows, getattr(self, 'dd_sort_r', None))
        controls = [self._result_row(r) for r in rows]
        if not controls:
            controls = [ft.Text('Нет файлов в сжатии.', size=12,
                                color=ft.Colors.with_opacity(0.5, ft.Colors.WHITE))]
        elif len(controls) > ROW_LIMIT:
            controls = controls[:ROW_LIMIT] + [ft.Text(
                f'Показаны первые {ROW_LIMIT} из {len(rows)} файлов — '
                'уточните сортировку или поиск.',
                size=11, color=ft.Colors.with_opacity(0.55, ft.Colors.WHITE))]
        self.result_list.controls = controls

    def _result_row(self, r):
        it = r['item']
        st_name = STATUS_LABELS.get(r['status'], r['status'])
        color = STATUS_COLORS.get(r['status'], ft.Colors.GREY_400)
        delta = ''
        if r['status'] == 'done' and it['size']:
            delta = f" · −{(it['size'] - r['out_size']) / it['size'] * 100:.0f}%"
        meta = (f"{it['category']} {it['dw']}×{it['dh']} · {it['codec'].upper()} · "
                f"{human(it['size'])}" +
                (f" → {human(r['out_size'])}" if r['status'] == 'done' else ''))
        out_exists = r['out'] and os.path.exists(r['out'])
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
            ft.IconButton(ft.Icons.PLAY_CIRCLE_OUTLINE,
                          tooltip='Просмотр оригинала в приложении',
                          icon_size=20, icon_color=ft.Colors.TEAL_200,
                          on_click=lambda e, p=it['path']: self.preview_file(p, it['name'])),
            ft.IconButton(ft.Icons.MOVIE,
                          tooltip='Просмотр сжатого файла в приложении' if out_exists
                          else 'Сжатый файл не найден',
                          icon_size=20,
                          icon_color=ft.Colors.GREEN_200 if out_exists else ft.Colors.GREY_500,
                          on_click=lambda e, p=r['out']: self.preview_file(p, it['name'],
                                                                           note='сжатый файл')
                          if out_exists else None),
            ft.IconButton(ft.Icons.PLAY_ARROW, tooltip='Открыть оригинал в системном плеере',
                          icon_size=18, on_click=lambda e, p=it['path']: open_in_shell(p)),
        ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER)
        if r['status'] == 'done' and out_exists:
            cb = ft.Checkbox(tooltip='Отметить для замены оригинала',
                             value=norm(r['out']) in self._replace_sel,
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
        self._upd_replace_label()

    def _upd_replace_label(self):
        n = len(self._replace_sel)
        self.lbl_replace.value = (f'Отмечено для замены: {n}' if n
                                  else 'Замена: «Выбрать все» или галочками, затем '
                                       '«Проверить и отметить готовые».')
        self.btn_replace.disabled = n == 0
        self.app.page.update()

    def select_all_replace(self, e=None):
        """Отметить все сжатые файлы, которые есть на диске."""
        for r in self._rows:
            if (r['status'] == 'done' and r['out']
                    and os.path.exists(r['out'])):
                self._replace_sel.add(norm(r['out']))
        self._fill_result_list()
        self._upd_replace_label()

    def clear_replace_sel(self, e=None):
        self._replace_sel.clear()
        self._fill_result_list()
        self._upd_replace_label()

    def fix_dates_clicked(self, e=None):
        """Проставить «Дату создания» уже сжатым файлам по дате съёмки из метаданных."""
        if not self.app.st.get('output'):
            self.app.info('Даты', 'Сначала укажите папку результатов.')
            return
        try:
            tools = resolve_tools(self.app.st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return

        def do_it():
            self.app.page.run_thread(self._fix_dates_thread, tools)
        self.app.confirm(
            'Исправление дат создания',
            'У сжатых файлов (статусы «Сжато» и «Заменён») будет установлена «Дата '
            'создания» = дате съёмки из метаданных видео. Операция безопасна и не '
            'меняет содержимое файлов. Продолжить?',
            do_it, yes_label='Исправить')

    def _fix_dates_thread(self, tools):
        try:
            self.app.msg('phase', 'Исправляю даты создания…')
            fixed, skipped, errors = fix_creation_dates(self.app.st['output'], tools,
                                                        self.app.cancel, self.app.msg)
            self.app.msg('replace_summary', dict(ok=fixed, err=errors, skip=skipped,
                                                 saved=0, dates_only=True))
        except Exception as ex:
            self.app.msg('fatal', f'Исправление дат прервано: {ex}')

    def find_replaceable(self, e=None):
        """Проверка: какие «Сжато»-пары реально готовы к замене."""
        try:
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
            self.app.msg('replace_list', pairs, tools)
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
        if kind == 'report_scan':
            self.mode = 'scan'
            self.seg_mode.selected = {'scan'}
            self.rebuild()
            self.app.show_tab(1)
            return True
        if kind == 'report_result':
            self.mode = 'result'
            self.seg_mode.selected = {'result'}
            self.rebuild()
            self.app.show_tab(1)
            return True
        if kind == 'replace_list':
            if len(a) < 2 or not isinstance(a[1], tuple):
                return True
            pairs, tools = a
            self._apply_replace_candidates(pairs, tools)
            if not pairs:
                self.app.info('Замена',
                              'Готовых к замене пар не найдено.\n'
                              'Нужны файлы со статусом «Сжато», у которых на диске есть '
                              'и оригинал, и сжатая копия.')
            return True
        if kind == 'replace_summary':
            summ = a[0]
            self.mode = 'result'
            self.seg_mode.selected = {'result'}
            self.rebuild()
            if summ.get('dates_only'):
                self.app.info('Исправление дат',
                              f"Обновлено дат: {summ['ok']}, без даты в метаданных: "
                              f"{summ['skip']}, ошибок: {summ['err']}.\n"
                              f"Проверьте «Дату создания» в свойствах файлов.")
            else:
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
