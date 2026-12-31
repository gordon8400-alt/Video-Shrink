# -*- coding: utf-8 -*-
"""
Вкладка «Дубликаты» — поиск одинаковых/похожих видео и карантин (перемещение,
не удаление) прямо в приложении.
"""
import os
import threading
from pathlib import Path

import flet as ft

from ..common import human, dur_str, resolve_tools, open_in_shell
from ..dupes import (scan, find_groups, quality_score, quarantine,
                     ALGO_HASH, ALGO_FRAMES, ALGO_NAME, ALGO_LABELS)

GROUP_LIMIT_ROWS = 100


class TabDupes:
    def __init__(self, app):
        self.app = app
        self.fp_dir = ft.FilePicker()
        self.running = False
        import threading as _th
        self.cancel = _th.Event()
        self.groups = []          # (kind, [items])
        self._keep = {}           # group_id -> путь, который оставляем
        self._del = {}            # group_id -> set путей
        self._group_rows = []

        # ---------- папки ----------
        self.src_list = ft.ListView(height=100, spacing=2, padding=4)
        self.src_paths = []
        self.btn_add = ft.OutlinedButton('Добавить папку…', icon=ft.Icons.CREATE_NEW_FOLDER,
                                         on_click=self.add_src)
        self.btn_del = ft.OutlinedButton('Убрать', icon=ft.Icons.DELETE_OUTLINE,
                                         on_click=self.del_src)
        self.btn_from_vs = ft.OutlinedButton('Взять из настроек', icon=ft.Icons.DOWNLOAD,
                                             on_click=self.from_settings)
        self.tf_out = ft.TextField(value=app.st.get('dup_quarantine') or
                                   app.st.get('output') or '',
                                   label='Куда отчёт/кэш/карантин', expand=True)
        self.btn_out = ft.OutlinedButton('Выбрать…', on_click=self.pick_out)

        # ---------- настройки ----------
        self.tf_samples = ft.TextField(value=str(app.st.get('dup_samples', 12)),
                                       label='Кадров на видео', width=150,
                                       input_filter=ft.NumbersOnlyInputFilter())
        self.tf_thr = ft.TextField(value=str(app.st.get('dup_thr', 10)),
                                   label='Порог (меньше=строже)', width=170,
                                   input_filter=ft.NumbersOnlyInputFilter())
        self.tf_ratio = ft.TextField(value=str(app.st.get('dup_ratio', 0.7)),
                                     label='Мин. доля кадров', width=160)
        self.tf_min = ft.TextField(value=str(app.st.get('dup_min_dur', 3)),
                                   label='Мин. длительность, с', width=170,
                                   input_filter=ft.NumbersOnlyInputFilter())
        self.tf_jobs = ft.TextField(value=str(app.st.get('dup_jobs', 3)),
                                    label='Потоков', width=110,
                                    input_filter=ft.NumbersOnlyInputFilter())
        self.ck_gpu = ft.Checkbox(label='GPU-декод (быстрее)',
                                  value=bool(app.st.get('dup_gpu', True)))
        saved_algos = app.st.get('dup_algos') or [ALGO_HASH, ALGO_FRAMES]
        self.ck_algo_hash = ft.Checkbox(label=ALGO_LABELS[ALGO_HASH],
                                        value=ALGO_HASH in saved_algos)
        self.ck_algo_frames = ft.Checkbox(label=ALGO_LABELS[ALGO_FRAMES],
                                          value=ALGO_FRAMES in saved_algos)
        self.ck_algo_name = ft.Checkbox(label=ALGO_LABELS[ALGO_NAME],
                                        value=ALGO_NAME in saved_algos)

        # ---------- кнопки/прогресс ----------
        self.btn_run = ft.FilledButton('НАЙТИ ДУБЛИКАТЫ', icon=ft.Icons.COMPARE_ARROWS,
                                       on_click=self.start)
        self.btn_stop = ft.OutlinedButton('СТОП', icon=ft.Icons.STOP_CIRCLE_OUTLINED,
                                          on_click=self.stop, disabled=True)
        self.lbl_status = ft.Text('Готов к работе.', size=13, weight=ft.FontWeight.BOLD)

        # ---------- результаты ----------
        self.results = ft.Column([], scroll=ft.ScrollMode.AUTO, expand=True, spacing=6)
        self.btn_quarantine = ft.FilledButton(
            'Переместить отмеченные в карантин', icon=ft.Icons.MOVE_UP,
            on_click=self.quarantine_clicked, disabled=True,
            style=ft.ButtonStyle(bgcolor={ft.ControlState.DEFAULT: ft.Colors.ORANGE_700}))

        self.view = ft.Container(
            ft.Column([
                self._card('Папки для поиска (со всеми подпапками)', [
                    self.src_list,
                    ft.Row([self.btn_add, self.btn_del, self.btn_from_vs], spacing=8),
                ]),
                self._build_settings_tile(),
                ft.Row([self.btn_run, self.btn_stop, self.lbl_status], spacing=10,
                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                self._card('Найденные группы', [
                    ft.Row([self.btn_quarantine,
                            ft.Text('Карантин ПЕРЕМЕЩАЕТ файлы (не удаляет) в папку '
                                    '_Quarantine рядом с отчётом.', size=11,
                                    color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE))],
                           spacing=10, wrap=True),
                    self.results,
                ], expand=True),
            ], spacing=10, expand=True),
            padding=14, expand=True,
        )
        self.from_settings(silent=True)
        try:
            self._settings_tile.expanded = not (self.src_paths and self.tf_out.value)
        except Exception:
            pass

    def _build_settings_tile(self):
        """Скрываемый блок настроек поиска дубликатов."""
        return ft.ExpansionTile(
            title=ft.Text('Настройки поиска', size=13,
                          weight=ft.FontWeight.BOLD, color=ft.Colors.TEAL_200),
            controls=[
                ft.Column([
                    ft.Row([self.tf_out, self.btn_out], spacing=8),
                    ft.Row([self.tf_samples, self.tf_thr, self.tf_ratio,
                            self.tf_min, self.tf_jobs, self.ck_gpu],
                           spacing=10, wrap=True),
                ], spacing=8),
            ],
            controls_padding=ft.Padding(left=8, right=8, bottom=8),
        )

    def _card(self, title, controls, expand=False):
        col = ft.Column([ft.Text(title, weight=ft.FontWeight.BOLD, size=13,
                                 color=ft.Colors.TEAL_200), *controls],
                        spacing=8, expand=expand)
        return ft.Container(col,
                            bgcolor=ft.Colors.with_opacity(0.06, ft.Colors.TEAL),
                            border=ft.Border.all(1, ft.Colors.with_opacity(0.15, ft.Colors.TEAL)),
                            border_radius=10, padding=12, expand=expand)

    # ================= папки =================
    def _rebuild_src(self):
        self.src_list.controls = [
            ft.Row([ft.Icon(ft.Icons.FOLDER_OUTLINED, size=16, color=ft.Colors.AMBER_300),
                    ft.Text(p, size=12, expand=True)], spacing=6)
            for p in self.src_paths]
        self.app.page.update()

    def add_src(self, e=None):
        async def _do():
            d = await self.fp_dir.get_directory_path(dialog_title='Папка с видео')
            if d and d not in self.src_paths:
                self.src_paths.append(str(Path(d)))
                self._rebuild_src()
        self.app.page.run_task(_do)

    def del_src(self, e=None):
        if self.src_paths:
            self.src_paths.pop()
            self._rebuild_src()

    def from_settings(self, silent=False):
        self.src_paths = list(self.app.st.get('sources') or [])
        if self.app.st.get('output'):
            self.tf_out.value = self.app.st['output']
        self._rebuild_src()
        if not silent:
            self.app.show_snack('Папки взяты из настроек.')

    def pick_out(self, e=None):
        async def _do():
            d = await self.fp_dir.get_directory_path(
                dialog_title='Куда положить отчёт, кэш и карантин')
            if d:
                self.tf_out.value = str(Path(d))
                self.app.page.update()
        self.app.page.run_task(_do)

    # ================= поиск =================
    def start(self, e=None):
        if self.running:
            return
        srcs = [s for s in self.src_paths if Path(s).is_dir()]
        out = self.tf_out.value.strip()
        if not srcs:
            self.app.error('Нет папок', 'Добавьте папки для поиска.')
            return
        if not out:
            self.app.error('Нет отчёта', 'Укажите папку для отчёта и кэша.')
            return
        algos = []
        if self.ck_algo_hash.value:
            algos.append(ALGO_HASH)
        if self.ck_algo_frames.value:
            algos.append(ALGO_FRAMES)
        if self.ck_algo_name.value:
            algos.append(ALGO_NAME)
        if not algos:
            self.app.error('Дубликаты',
                           'Отметьте хотя бы один алгоритм поиска:\n'
                           'хэш и размер, кадры или совпадение имён.')
            return
        try:
            tools = resolve_tools(self.app.st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        # сохранить настройки
        def _int(tf, default):
            try:
                return int(float(tf.value))
            except Exception:
                return default
        def _float(tf, default):
            try:
                return float(str(tf.value).replace(',', '.'))
            except Exception:
                return default
        self.app.st['dup_samples'] = _int(self.tf_samples, 12)
        self.app.st['dup_thr'] = _int(self.tf_thr, 10)
        self.app.st['dup_ratio'] = _float(self.tf_ratio, 0.7)
        self.app.st['dup_min_dur'] = _int(self.tf_min, 3)
        self.app.st['dup_jobs'] = _int(self.tf_jobs, 3)
        self.app.st['dup_gpu'] = bool(self.ck_gpu.value)
        self.app.st['dup_algos'] = algos
        self.app.st['dup_quarantine'] = out
        self.app.save()

        self.cancel.clear()
        self.running = True
        self.btn_run.disabled = True
        self.btn_stop.disabled = False
        self.results.controls = []
        self.btn_quarantine.disabled = True
        self.app.page.update()
        self.app.page.run_thread(self._thread, srcs, out, tools, algos)

    def stop(self, e=None):
        self.cancel.set()

    def _thread(self, srcs, out, tools, algos):
        st = self.app.st
        msg = self.app.msg
        try:
            samples = st.get('dup_samples', 12)
            thr = st.get('dup_thr', 10)
            ratio = st.get('dup_ratio', 0.7)
            min_dur = st.get('dup_min_dur', 3)
            jobs = st.get('dup_jobs', 3)
            gpu = st.get('dup_gpu', True)
            msg('log', 'Извлекаю отпечатки кадров…')
            items, errors = scan(srcs, out, samples, min_dur, jobs, gpu,
                                 self.cancel, msg, tools)
            if self.cancel.is_set():
                msg('dup_done', 'Остановлено. Кэш сохранён.', None)
                return
            found = find_groups(items, thr, ratio, msg, algos=algos)
            groups = [(label, sorted(g, key=lambda g: -sum(items[i]['size'] for i in g)))
                      for label, g in found]
            msg('dup_groups', groups, items)
        except Exception as ex:
            msg('fatal', f'Поиск дубликатов прерван: {ex}')
            msg('dup_done', f'Ошибка: {str(ex)[:120]}', None)

    # ================= результаты =================
    def _show_groups(self, groups, items):
        self.groups = groups
        self._last_items = items
        prev_keep = dict(getattr(self, '_keep', {}))
        self._keep = {}
        self._del = {}
        self._members = {}
        self._group_rows = []
        for gi, (kind, idxs) in enumerate(groups):
            members = sorted([items[i] for i in idxs], key=quality_score, reverse=True)
            gid = f'{kind}{gi}'
            self._members[gid] = [m['path'] for m in members]
            # не сбрасывать выбор пользователя при перерисовке
            pk = prev_keep.get(gid)
            if pk in self._members[gid]:
                self._keep[gid] = pk
            else:
                self._keep[gid] = members[0]['path']
            self._del[gid] = {m['path'] for m in members if m['path'] != self._keep[gid]}
            waste = sum(m['size'] for m in members) - members[0]['size']
            rows = [ft.Text(f'{kind} #{gi + 1} — {len(members)} файла(ов), '
                            f'освободится ≈ {human(waste)}',
                            size=12, weight=ft.FontWeight.BOLD, color=ft.Colors.AMBER_200)]
            inner = []
            for j, m in enumerate(members):
                rec = ' (рекомендуем оставить)' if j == 0 else ''
                inner.append(self._member_row(m, rec))
            rg = ft.RadioGroup(content=ft.Column(inner, spacing=4),
                               value=self._keep[gid],
                               on_change=lambda e, g=gid: self._on_keep(g, e.control.value))
            rows.append(rg)
            self._group_rows.append(ft.Container(
                ft.Column(rows, spacing=4),
                bgcolor=ft.Colors.with_opacity(0.05, ft.Colors.TEAL),
                border_radius=8, padding=8))
        self.results.controls = self._group_rows[:GROUP_LIMIT_ROWS]
        self.btn_quarantine.disabled = not self._del
        if not groups:
            self.results.controls = [ft.Text('Дубликатов не найдено (или порог слишком '
                                             'строгий — попробуйте «мягче»).')]
        self.app.page.update()

    def _member_row(self, m, rec):
        msize = m.get('size') or 0
        meta = (f"{m['w']}×{m['h']} · {m['codec'].upper()} · "
                f"{m['br'] // 1000 if m['br'] else '?'} кбит/с · {human(msize)} · "
                f"{dur_str(m['dur'])}")
        return ft.Row([
            ft.Container(
                ft.Radio(value=m['path'], label='оставить',
                         label_position=ft.LabelPosition.LEFT,
                         label_style=ft.TextStyle(size=11)),
            ),
            ft.Column([
                ft.Row([ft.Text(os.path.basename(m['path']) + rec, size=12, expand=True,
                                selectable=True),
                        ft.Text('→ карантин', size=11, color=ft.Colors.ORANGE_200)
                        if any(m['path'] in d for d in self._del.values())
                        else ft.Text('', size=11)], spacing=6),
                ft.Text(meta, size=11, color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE),
                        selectable=True),
                ft.Text(m['path'], size=10, color=ft.Colors.with_opacity(0.45, ft.Colors.WHITE),
                        selectable=True),
            ], spacing=1, expand=True),
            ft.IconButton(ft.Icons.PLAY_ARROW, tooltip='Открыть в плеере', icon_size=18,
                          on_click=lambda e, p=m['path']: open_in_shell(p)),
        ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def _on_keep(self, gid, path):
        """Сменили «оставляемый» файл группы: прочие — в карантин."""
        if gid not in self._members:
            return
        self._keep[gid] = path
        self._del[gid] = {p for p in self._members[gid] if p != path}
        self._show_groups(self.groups, self._last_items)

    # ================= карантин =================
    def quarantine_clicked(self, e=None):
        files = [p for s in self._del.values() for p in s]
        if not files:
            return
        qroot = Path(self.tf_out.value.strip() or '.') / '_Quarantine'

        def do_it():
            self.app.page.run_thread(self._quarantine_thread, files, str(qroot))
        self.app.confirm(
            'Перемещение в карантин',
            f'Файлов будет перемещено: {len(files)}.\n\n'
            f'Куда: {qroot}\n\n'
            'Файлы будут ПЕРЕМЕЩЕНЫ (не удалены) с сохранением структуры папок. '
            'Проверить и вернуть можно в любой момент из проводника.',
            do_it, yes_label='Переместить')

    def _quarantine_thread(self, files, qroot):
        try:
            ok, err = quarantine(files, qroot, self.cancel, self.app.msg)
            self.app.msg('quarantine_done', ok, err)
        except Exception as ex:
            self.app.msg('fatal', f'Карантин прерван: {ex}')

    # ================= сообщения/состояние =================
    def on_message(self, kind, a):
        if kind == 'prog':
            d, total, name = a
            self.lbl_status.value = f'Идёт процесс создания отпечатков, подождите ({d}/{total})…'
            self.app.lbl_phase.value = f'Дубликаты: отпечатки {d}/{total}'
            self.app.bar_all.value = (d / total) if total else 0
            self.app.lbl_file.value = name
            return True
        if kind == 'dup_groups':
            groups, items = a
            self._show_groups(groups, items)
            self._finish()
            self.lbl_status.value = (f'Найдено групп: {len(groups)}.' if groups
                                     else 'Дубликатов не найдено.')
            self.app.lbl_phase.value = 'Поиск дубликатов завершён.'
            self.app.bar_all.value = 0
            return True
        if kind == 'dup_done':
            self._finish()
            self.app.lbl_phase.value = a[0]
            return True
        if kind == 'quarantine_done':
            ok, err = a
            self._finish()
            self.app.info('Карантин',
                          f'Перемещено: {ok}, ошибок: {err}.\n'
                          'Файлы лежат в папке _Quarantine, ничего не удалено.')
            self.app.page.run_thread(self._reload_after_quarantine)
            return True
        return False

    def _reload_after_quarantine(self):
        # перечитать список пар после перемещений
        try:
            self.refresh()
        except Exception:
            pass

    def _finish(self):
        self.running = False
        self.btn_run.disabled = False
        self.btn_stop.disabled = True

    def on_running_changed(self, on):
        # глобальный «running» не мешает поиску дубликатов: они независимы
        pass

    def refresh(self, e=None):
        pass
