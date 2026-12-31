# -*- coding: utf-8 -*-
"""
Вкладка «Сжатие» — главный рабочий процесс: анализ → сжатие → результат.
"""
import json
import os
import threading
from pathlib import Path

import flet as ft

from ..common import human, norm, resolve_tools
from ..core import (scan_worker, encode_worker, nvenc_selftest, gpu_driver_version,
                    decide, save_analysis_history, result_summary)


class TabCompress:
    def __init__(self, app):
        self.app = app
        self.src_paths = list(app.st.get('sources') or [])
        self.fp_dir = ft.FilePicker()

        # ---------- 1. исходные папки ----------
        self.src_list = ft.ListView(height=110, spacing=2, padding=4)
        self.btn_add_src = ft.OutlinedButton('Добавить папку…', icon=ft.Icons.CREATE_NEW_FOLDER,
                                             on_click=self.pick_src)
        self.btn_del_src = ft.OutlinedButton('Убрать выбранную', icon=ft.Icons.DELETE_OUTLINE,
                                             on_click=self.del_src)
        self._rebuild_src_list()

        # ---------- 2. папка результата ----------
        self.tf_out = ft.TextField(
            value=app.st.get('output') or '', label='Папка для результатов',
            hint_text='может быть на другом диске; оригиналы не трогаются',
            expand=True, on_blur=self.on_out_change)
        self.btn_pick_out = ft.OutlinedButton('Выбрать…', icon=ft.Icons.FOLDER_OPEN,
                                              on_click=self.pick_out)
        self.btn_open_out = ft.IconButton(ft.Icons.FOLDER, tooltip='Открыть папку',
                                          on_click=self.open_out)

        # ---------- 3. настройки ----------
        self.slider_cq = ft.Slider(min=20, max=36, value=app.st.get('cq', 28), divisions=16,
                                   label='{value}', on_change=self.on_cq)
        self.lbl_cq = ft.Text(f"Качество CQ: {app.st.get('cq', 28)}  (меньше = лучше качество, больше файл)",
                              size=12)
        self.slider_jobs = ft.Slider(min=1, max=4, value=app.st.get('jobs', 2), divisions=3,
                                     label='{value}', on_change=self.on_jobs)
        self.lbl_jobs = ft.Text(f"Параллельных задач: {app.st.get('jobs', 2)}", size=12)
        self.tf_min = ft.TextField(value=str(app.st.get('min_size_mb', 10)),
                                   label='Мин. размер, МБ', width=140,
                                   input_filter=ft.NumbersOnlyInputFilter())
        self.ck_hdr = ft.Checkbox(label='Пропускать HDR/10-bit (рекомендуется)',
                                  value=bool(app.st.get('skip_hdr', True)))
        self.ck_ds = ft.Checkbox(label='Уменьшать >FullHD до FullHD (ещё ~2× экономии)',
                                 value=bool(app.st.get('downscale', False)))
        self.ck_cpu = ft.Checkbox(label='Резерв: сжимать на CPU (libx265), если NVENC недоступен — ОЧЕНЬ медленно',
                                  value=bool(app.st.get('cpu_fallback', False)))
        self.tf_ff = ft.TextField(value=app.st.get('ffmpeg_dir') or '',
                                  label='Папка с ffmpeg.exe (если не в PATH)',
                                  expand=True, on_blur=self.on_ff_change)
        self.btn_pick_ff = ft.OutlinedButton('Выбрать…', on_click=self.pick_ff)
        self.lbl_ff = ft.Text('', size=12)
        self.lbl_excl = ft.Text('', size=12, color=ft.Colors.AMBER_200)

        # ---------- кнопки ----------
        self.btn_scan = ft.FilledButton('ШАГ 1. Анализ архива (ничего не меняет)',
                                        icon=ft.Icons.SEARCH, on_click=self.start_scan,
                                        style=ft.ButtonStyle(padding=ft.Padding(left=14, right=20, top=14, bottom=20)))
        self.btn_enc = ft.FilledButton('ШАГ 2. Сжать (по результатам анализа)',
                                       icon=ft.Icons.COMPRESS, on_click=self.start_encode,
                                       style=ft.ButtonStyle(padding=ft.Padding(left=14, right=20, top=14, bottom=20)))
        self.btn_stop = ft.OutlinedButton('СТОП', icon=ft.Icons.STOP_CIRCLE_OUTLINED,
                                          on_click=self.stop, disabled=True)
        self.btn_gpu = ft.OutlinedButton('Проверка GPU/NVENC', icon=ft.Icons.VIDEO_SETTINGS,
                                         on_click=self.gpu_test)

        self.view = ft.Container(
            ft.Column([
                self._card('1. Папки с видео (обходятся со всеми подпапками)', [
                    self.src_list,
                    ft.Row([self.btn_add_src, self.btn_del_src, self.lbl_excl], spacing=8),
                ]),
                self._card('2. Папка для результатов', [
                    ft.Row([self.tf_out, self.btn_pick_out, self.btn_open_out], spacing=8),
                ]),
                self._settings_tile(),
                ft.Row([self.btn_scan, self.btn_enc, self.btn_stop, self.btn_gpu],
                       spacing=10, wrap=True),
            ], spacing=10, scroll=ft.ScrollMode.AUTO, expand=True),
            padding=14, expand=True,
        )
        self.check_ff()

    def _settings_tile(self):
        """Скрываемый блок настроек (меняются редко)."""
        first_run = (not self.src_paths) or not (self.app.st.get('ffmpeg_dir')
                                                 or self.app.st.get('output'))
        return ft.ExpansionTile(
            title=ft.Text('3. Настройки (по умолчанию — оптимальные, можно не трогать)',
                          size=13, weight=ft.FontWeight.BOLD, color=ft.Colors.TEAL_200),
            expanded=bool(first_run),
            controls=[
                ft.Column([
                    ft.Row([ft.Container(self.lbl_cq, expand=True),
                            ft.Container(self.lbl_jobs, expand=True)], spacing=8),
                    ft.Row([ft.Container(self.slider_cq, expand=True),
                            ft.Container(self.slider_jobs, expand=True)], spacing=16),
                    ft.Row([self.tf_min, self.ck_hdr], spacing=16),
                    self.ck_ds,
                    self.ck_cpu,
                    ft.Row([self.tf_ff, self.btn_pick_ff, self.lbl_ff], spacing=8),
                ], spacing=8),
            ],
            controls_padding=ft.Padding(left=12, right=12, bottom=10),
        )

    # ----------------------------------------------------------------
    def _card(self, title, controls):
        return ft.Container(
            ft.Column([ft.Text(title, weight=ft.FontWeight.BOLD, size=13,
                               color=ft.Colors.TEAL_200), *controls], spacing=8),
            bgcolor=ft.Colors.with_opacity(0.06, ft.Colors.TEAL),
            border=ft.Border.all(1, ft.Colors.with_opacity(0.15, ft.Colors.TEAL)),
            border_radius=10, padding=12,
        )

    def _rebuild_src_list(self):
        self._src_rows = []
        for p in self.src_paths:
            row = ft.Container(
                ft.Row([
                    ft.Icon(ft.Icons.FOLDER_OUTLINED, size=16, color=ft.Colors.AMBER_300),
                    ft.Text(p, size=12, expand=True),
                ], spacing=6),
                border=ft.Border.all(1, ft.Colors.with_opacity(0.2, ft.Colors.WHITE)),
                border_radius=6, padding=6,
                on_click=lambda e, path=p: self._select_src(path),
                bgcolor=(ft.Colors.with_opacity(0.15, ft.Colors.TEAL)
                         if p == self._selected_src else None),
            )
            self._src_rows.append(row)
        self.src_list.controls = self._src_rows

    _selected_src = None

    def _select_src(self, path):
        self._selected_src = path
        self._rebuild_src_list()
        self.app.page.update()

    # ---------- обработчики ----------
    def pick_src(self, e=None):
        async def _do():
            d = await self.fp_dir.get_directory_path(dialog_title='Папка с видео')
            if d:
                d = str(Path(d))
                if d not in self.src_paths:
                    self.src_paths.append(d)
                    self._rebuild_src_list()
                self.app.page.update()
        self.app.page.run_task(_do)

    def del_src(self, e=None):
        if self._selected_src and self._selected_src in self.src_paths:
            self.src_paths.remove(self._selected_src)
            self._selected_src = None
            self._rebuild_src_list()
            self.app.page.update()

    def on_out_change(self, e=None):
        self.app.st['output'] = self.tf_out.value.strip()
        self.app.save()

    def pick_out(self, e=None):
        async def _do():
            d = await self.fp_dir.get_directory_path(dialog_title='Куда сохранять результаты')
            if d:
                self.tf_out.value = str(Path(d))
                self.on_out_change()
                self.app.page.update()
        self.app.page.run_task(_do)

    def open_out(self, e=None):
        from ..common import open_in_shell
        p = self.tf_out.value.strip()
        if p and Path(p).is_dir():
            open_in_shell(p)

    def on_cq(self, e=None):
        v = int(self.slider_cq.value)
        self.app.st['cq'] = v
        self.lbl_cq.value = f'Качество CQ: {v}  (меньше = лучше качество, больше файл)'
        self.app.save()

    def on_jobs(self, e=None):
        v = int(self.slider_jobs.value)
        self.app.st['jobs'] = v
        self.lbl_jobs.value = f'Параллельных задач: {v}'
        self.app.save()

    def on_ff_change(self, e=None):
        self.app.st['ffmpeg_dir'] = self.tf_ff.value.strip()
        self.app.save()
        self.check_ff()

    def pick_ff(self, e=None):
        async def _do():
            d = await self.fp_dir.get_directory_path(
                dialog_title='Папка, где лежат ffmpeg.exe и ffprobe.exe (обычно bin)')
            if d:
                self.tf_ff.value = str(Path(d))
                self.on_ff_change()
                self.app.page.update()
        self.app.page.run_task(_do)

    def check_ff(self):
        try:
            resolve_tools(self.sync_settings(save=False))
            self.lbl_ff.value = '✓ найдено'
            self.lbl_ff.color = ft.Colors.GREEN_300
        except Exception:
            self.lbl_ff.value = '✗ не найдено'
            self.lbl_ff.color = ft.Colors.RED_300

    def upd_excl_lbl(self):
        n = len(self.app.st.get('exclusions') or [])
        self.lbl_excl.value = f'Исключений: {n}' if n else ''

    def sync_settings(self, save=True):
        st = self.app.st
        st['sources'] = list(self.src_paths)
        st['output'] = self.tf_out.value.strip()
        st['ffmpeg_dir'] = self.tf_ff.value.strip()
        try:
            st['min_size_mb'] = int(self.tf_min.value)
        except Exception:
            pass
        st['skip_hdr'] = bool(self.ck_hdr.value)
        st['downscale'] = bool(self.ck_ds.value)
        st['cpu_fallback'] = bool(self.ck_cpu.value)
        if save:
            self.app.save()
        return st

    def validate(self):
        st = self.sync_settings()
        srcs = [s for s in st['sources'] if Path(s).is_dir()]
        if not srcs:
            self.app.error('Нет папок', 'Добавьте хотя бы одну существующую папку с видео.')
            return None
        if len(srcs) != len(st['sources']):
            self.app.info('Папки', 'Некоторые папки недоступны и будут пропущены.')
        st['sources'] = srcs
        if not st['output']:
            self.app.error('Нет результата', 'Укажите папку для результатов (можно на другом диске).')
            return None
        o = norm(st['output'])
        for s in srcs:
            sn = norm(s)
            if o == sn or o.startswith(sn + os.sep) or sn.startswith(o + os.sep):
                self.app.error('Папки пересекаются',
                               'Папка результатов не должна находиться внутри папок с видео '
                               '(и наоборот).\nВыберите другое место.')
                return None
        Path(st['output']).mkdir(parents=True, exist_ok=True)
        (Path(st['output']) / '_video_shrink').mkdir(exist_ok=True)
        return st

    # ---------- запуск ----------
    def start_scan(self, e=None):
        if self.app.running:
            return
        st = self.validate()
        if not st:
            return
        try:
            tools = resolve_tools(st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.app.cancel.clear()
        self.app.set_running(True)
        self.app.open_logfile()
        self.app.page.run_thread(self._scan_thread, st, tools)

    def start_encode(self, e=None):
        if self.app.running:
            return
        st = self.validate()
        if not st:
            return
        try:
            tools = resolve_tools(st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.app.cancel.clear()
        self.app.set_running(True)
        self.app.open_logfile()
        self.app.page.run_thread(self._enc_thread, st, tools)

    def gpu_test(self, e=None):
        if self.app.running:
            return
        st = self.sync_settings()
        try:
            tools = resolve_tools(st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.app.cancel.clear()
        self.app.set_running(True)
        self.app.msg('phase', 'Проверяю NVENC (пробное сжатие 1 секунды видео)…')
        self.app.page.run_thread(self._gpu_thread, tools)

    def stop(self, e=None):
        self.app.cancel.set()
        self.app.msg('phase', 'Останавливаю… текущие кодирования прерываются')

    def on_running_changed(self, on):
        self.btn_scan.disabled = on
        self.btn_enc.disabled = on
        self.btn_gpu.disabled = on
        self.btn_stop.disabled = not on

    # ---------- рабочие потоки ----------
    def _prev_items(self):
        wd = self.app.workdir()
        try:
            inv = json.loads((wd / 'inventory.json').read_text(encoding='utf-8'))
            return {norm(i['path']): i for i in inv.get('items', [])}
        except Exception:
            return {}

    def _scan_thread(self, st, tools):
        try:
            self.app.msg('phase', 'Анализ архива…')
            inv = scan_worker(st['sources'], st, tools, self.app.cancel, self.app.msg,
                              self._prev_items())
            self.app.inv = inv
            try:
                wd = Path(st['output']) / '_video_shrink'
                wd.mkdir(parents=True, exist_ok=True)
                (wd / 'inventory.json').write_text(
                    json.dumps(inv, ensure_ascii=False), encoding='utf-8')
                if save_analysis_history(st['output'], inv):
                    self.app.msg('log', 'Анализ сохранён в историю (вкладка «Отчёты»).')
            except Exception as ex:
                self.app.msg('log', 'Не удалось сохранить inventory.json: ' + str(ex))
            enc = [i for i in inv['items'] if i['action'] == 'encode']
            head = 'Анализ остановлен, отчёт частичный.' if self.app.cancel.is_set() else 'Анализ готов.'
            s = (f'{head} Видео: {len(inv["items"])}, в сжатие: {len(enc)} '
                 f'({human(sum(i["size"] for i in enc))}).\nОтчёт — вкладка «Отчёты».')
            self.app.msg('report_scan')
            self.app.msg('finished', 'scan', s)
        except Exception as ex:
            self.app.msg('fatal', f'Анализ прерван: {ex}')

    def _gpu_thread(self, tools):
        try:
            drv = gpu_driver_version()
            self.app.msg('log', 'Драйвер NVIDIA: ' + (drv or 'не определён (nvidia-smi не найден)'))
            mode, err = nvenc_selftest(tools[0])
            if mode == 'full':
                s = 'NVENC работает, доступны полные настройки качества. Всё готово к сжатию.'
            elif mode == 'simple':
                s = ('NVENC работает с упрощёнными настройками (полные не поддержаны текущим '
                     'драйвером).\nСжимать можно уже сейчас — качество почти то же.\n'
                     'Для максимального качества/скорости обновите драйвер NVIDIA.')
            else:
                s = ('NVENC НЕ запускается. Чаще всего причина — устаревший драйвер NVIDIA:\n'
                     'ffmpeg 9.x требует свежий драйвер GeForce.\n\n'
                     'Что сделать:\n'
                     '1. Обновите драйвер (NVIDIA App / GeForce Experience или nvidia.com/drivers).\n'
                     '2. Перезагрузите ПК и снова нажмите «Проверка GPU/NVENC».\n\n'
                     'Если обновиться нельзя — включите галочку «Резерв на CPU» (медленно).\n\n'
                     'Текст ошибки ffmpeg:\n' + err[-400:])
            self.app.msg('finished', 'test', s)
        except Exception as ex:
            self.app.msg('fatal', f'Проверка GPU не удалась: {ex}')

    def _enc_thread(self, st, tools):
        try:
            drv = gpu_driver_version()
            self.app.msg('log', 'Драйвер NVIDIA: ' + (drv or 'не определён (nvidia-smi не найден)'))
            mode, err = nvenc_selftest(tools[0])
            st['_nv_mode'] = mode
            if mode == 'none' and not st.get('cpu_fallback'):
                self.app.msg('fatal',
                             'NVENC не запускается — сжатие остановлено, чтобы не гонять ошибки '
                             'по всем файлам.\n\n'
                             'Обновите драйвер NVIDIA (NVIDIA App или nvidia.com/drivers), '
                             'перезагрузите ПК,\nзатем «Проверка GPU/NVENC» и снова ШАГ 2.\n'
                             'Либо включите галочку «Резерв на CPU» (очень медленно).\n\n'
                             'Текст ошибки ffmpeg:\n' + err[-400:])
                return
            if mode == 'none':
                self.app.msg('log', 'NVENC недоступен — работаю на CPU (libx265). Это ОЧЕНЬ медленно.')
            elif mode == 'simple':
                self.app.msg('log', 'NVENC: полные настройки не поддержаны драйвером — '
                                    'использую упрощённые (качество почти то же).')
            else:
                self.app.msg('log', 'NVENC: OK, полные настройки качества.')
            if self.app.inv is None:
                wd = Path(st['output']) / '_video_shrink'
                try:
                    self.app.inv = json.loads((wd / 'inventory.json').read_text(encoding='utf-8'))
                    self.app.msg('log', 'Использую сохранённый анализ (inventory.json).')
                except Exception:
                    self.app.msg('phase', 'Анализ архива…')
                    self.app.inv = scan_worker(st['sources'], st, tools, self.app.cancel,
                                               self.app.msg, self._prev_items())
                    wd.mkdir(parents=True, exist_ok=True)
                    (wd / 'inventory.json').write_text(
                        json.dumps(self.app.inv, ensure_ascii=False), encoding='utf-8')
                    save_analysis_history(st['output'], self.app.inv)
            for it in self.app.inv['items']:               # пересчёт решений под текущие настройки
                it['action'], it['reason'] = decide(it, st)
            self.app.msg('phase', 'Сжатие… Можно идти пить чай.')
            state = encode_worker(self.app.inv, st, tools, self.app.cancel, self.app.msg)
            # сводка считается прямо здесь, в потоке: не полагаемся на
            # асинхронную обработку сообщений интерфейсом (раньше это
            # приводило к «NoneType is not subscriptable» после завершения)
            try:
                summ = result_summary(self.app.inv, st, state)
                self.app.result = summ
                self.app.msg('report_result')
            except Exception as ex:
                self.app.msg('log', 'Не удалось построить сводку: ' + str(ex)[:200])
                summ = None
            if self.app.cancel.is_set():
                s = ('Остановлено пользователем. Прогресс сохранён — следующий запуск '
                     'продолжит с того же места.')
            elif summ is None:
                s = 'Готово. Детали — в журнале.'
            else:
                s = (f'Готово! Сжато: {summ["counts"].get("done", 0)}, '
                     f'оставлено как есть: {summ["counts"].get("kept_original", 0)}, '
                     f'исключено: {summ["counts"].get("excluded", 0)}, '
                     f'ошибок: {summ["counts"].get("error", 0)}.\n'
                     f'Было {human(summ["before"])} → стало {human(summ["after"])} '
                     f'(сэкономлено {human(summ["saved"])}, −{summ["pct"]:.1f}%).\n'
                     f'Итог — вкладка «Отчёты». Оригиналы не тронуты.')
            self.app.msg('finished', 'encode', s)
        except Exception as ex:
            self.app.msg('fatal', f'Сжатие прервано: {ex}')

    # ---------- сообщения ----------
    def on_message(self, kind, a):
        if kind in ('excl_changed',):
            self.upd_excl_lbl()
            return True
        return False
