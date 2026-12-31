# -*- coding: utf-8 -*-
"""
VideoShrink Suite — каркас приложения: тема, вкладки, очередь сообщений, диалоги.
"""
import asyncio
import queue
import threading
import time
from pathlib import Path

import flet as ft

from ..common import load_settings, save_settings, human
from .tab_compress import TabCompress
from .tab_report import TabReport
from .tab_compare import TabCompare
from .tab_dupes import TabDupes
from .tab_diag import TabDiag

LOG_MAX_ROWS = 400

STATUS_RU = {'done': 'сжато', 'kept_original': 'оставлено как есть',
             'error': 'ошибок', 'pending': 'не сжато', 'replaced': 'заменено',
             'excluded': 'исключено'}


class App:
    def __init__(self, page: ft.Page):
        self.page = page
        self.st = load_settings()
        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.running = False
        self.inv = None              # последний анализ (inventory)
        self.result = None           # последняя сводка результата
        self.logfh = None

        page.title = 'VideoShrink Suite'
        page.theme_mode = ft.ThemeMode.DARK
        page.theme = ft.Theme(color_scheme_seed=ft.Colors.TEAL, font_family='Segoe UI')
        page.padding = 0
        try:
            page.window.width = 1280
            page.window.height = 920
            page.window.min_width = 1000
            page.window.min_height = 700
            page.window.title = 'VideoShrink Suite — сжатие домашнего видеоархива'
            page.update()
        except Exception:
            pass

        # ---------- общая панель прогресса/статуса ----------
        self.lbl_phase = ft.Text('Готов к работе. Начните с вкладки «Сжатие».',
                                 weight=ft.FontWeight.BOLD, size=14)
        self.bar_all = ft.ProgressBar(value=0, bar_height=6, color=ft.Colors.TEAL_400,
                                      bgcolor=ft.Colors.with_opacity(0.12, ft.Colors.TEAL))
        self.lbl_file = ft.Text('', size=12, color=ft.Colors.with_opacity(0.7, ft.Colors.WHITE))
        self.bar_file = ft.ProgressBar(value=0, bar_height=6, color=ft.Colors.AMBER_400,
                                       bgcolor=ft.Colors.with_opacity(0.12, ft.Colors.AMBER))
        self.log_list = ft.ListView(expand=True, spacing=1, padding=8, auto_scroll=True)

        # ---------- вкладки ----------
        self.tab_compress = TabCompress(self)
        self.tab_report = TabReport(self)
        self.tab_compare = TabCompare(self)
        self.tab_dupes = TabDupes(self)
        self.tab_diag = TabDiag(self)
        self._tabs = [self.tab_compress, self.tab_report, self.tab_compare,
                      self.tab_dupes, self.tab_diag]

        # левое вертикальное меню вместо верхней полосы вкладок
        self.nav = ft.NavigationRail(
            destinations=[
                ft.NavigationRailDestination(icon=ft.Icons.COMPRESS_OUTLINED,
                                             selected_icon=ft.Icons.COMPRESS,
                                             label='Сжатие'),
                ft.NavigationRailDestination(icon=ft.Icons.INSERT_CHART_OUTLINED,
                                             selected_icon=ft.Icons.INSERT_CHART,
                                             label='Отчёты'),
                ft.NavigationRailDestination(icon=ft.Icons.COMPARE_OUTLINED,
                                             selected_icon=ft.Icons.COMPARE,
                                             label='Сравнение'),
                ft.NavigationRailDestination(icon=ft.Icons.COPY_OUTLINED,
                                             selected_icon=ft.Icons.COPY,
                                             label='Дубликаты'),
                ft.NavigationRailDestination(icon=ft.Icons.BUILD_OUTLINED,
                                             selected_icon=ft.Icons.BUILD,
                                             label='Диагностика'),
            ],
            selected_index=0,
            label_type=ft.NavigationRailLabelType.ALL,
            on_change=self.on_nav,
            min_width=88,
        )
        self.view_host = ft.Container(content=self._tabs[0].view, expand=True)
        body = ft.Row([self.nav, self.view_host], spacing=0, expand=True)

        self.footer = ft.Container(
            ft.Column([
                self.lbl_phase,
                self.bar_all,
                self.lbl_file,
                self.bar_file,
                ft.Container(
                    self.log_list,
                    expand=True,
                    bgcolor=ft.Colors.with_opacity(0.08, ft.Colors.BLACK),
                    border_radius=6,
                    border=ft.Border.all(1, ft.Colors.with_opacity(0.12, ft.Colors.WHITE)),
                ),
            ], spacing=4, expand=True),
            height=210,
            padding=ft.Margin(left=12, right=12, top=6, bottom=10),
        )

        page.add(body, self.footer)
        page.run_task(self._poll_loop)
        page.run_thread(self._startup_status)

    def _startup_status(self):
        """При запуске: показать, что осталось с прошлого прогона."""
        try:
            out = self.st.get('output') or ''
            if not out:
                return
            import json as _json
            from pathlib import Path as _Path
            sp = _Path(out) / '_video_shrink' / 'state.json'
            if not sp.exists():
                return
            state = _json.loads(sp.read_text(encoding='utf-8'))
            counts = {}
            for rec in state.get('files', {}).values():
                s = rec.get('status', '?')
                counts[s] = counts.get(s, 0) + 1
            ip = _Path(out) / '_video_shrink' / 'inventory.json'
            n_inv = 0
            if ip.exists():
                try:
                    n_inv = len(_json.loads(ip.read_text(encoding='utf-8')).get('items', []))
                except Exception:
                    pass
            self.msg('log', 'Найдены данные прошлого прогона: ' +
                     ', '.join(f'{STATUS_RU.get(k, k)}: {v}' for k, v in sorted(counts.items())) +
                     (f'. Видео в последнем анализе: {n_inv}.' if n_inv else ''))
            self.msg('phase', 'Готов к работе. Данные прошлого прогона загружены — '
                              'отчёты на вкладке «Отчёты».')
        except Exception:
            pass

    # вкладки, на которых показывается нижняя панель (статус+журнал)
    FOOTER_TABS = (0, 3)

    def show_tab(self, idx):
        """Открыть вкладку по индексу (обновляет содержимое при открытии)."""
        self.nav.selected_index = idx
        self.view_host.content = self._tabs[idx].view
        self.footer.visible = idx in self.FOOTER_TABS
        if idx == 1:
            self.tab_report.rebuild()
        elif idx == 2:
            self.tab_compare.refresh()
        self.page.update()

    def on_nav(self, e=None):
        try:
            idx = self.nav.selected_index
        except Exception:
            return
        self.show_tab(idx)

    # ================= сообщения из рабочих потоков =================
    def msg(self, kind, *a):
        self.q.put((kind, a))

    async def _poll_loop(self):
        while True:
            dirty = False
            try:
                while True:
                    kind, a = self.q.get_nowait()
                    try:
                        self._dispatch(kind, a)
                    except Exception:
                        # одна ошибка не должна убивать весь интерфейс
                        import traceback
                        tb = traceback.format_exc()[-800:]
                        self.log_line('Внутренняя ошибка интерфейса: ' + str(a[0] if a else kind))
                        self.log_line(tb)
                    dirty = True
            except queue.Empty:
                pass
            if dirty:
                try:
                    self.page.update()
                except Exception:
                    pass
            await asyncio.sleep(0.15)

    def _dispatch(self, kind, a):
        for tab in self._tabs:
            if tab.on_message(kind, a):
                return
        if kind == 'log':
            self.log_line(a[0])
        elif kind == 'phase':
            self.lbl_phase.value = a[0]
        elif kind == 'scan_prog':
            i, total = a
            self.bar_all.value = (i / total) if total else 0
            self.lbl_phase.value = f'Анализ: {i}/{total}'
        elif kind == 'enc_total':
            self.bar_all.value = 0
        elif kind == 'enc_prog':
            done, total = a
            self.bar_all.value = (done / total) if total else 0
            self.lbl_phase.value = f'Сжатие: {done}/{total} файлов'
        elif kind == 'file_start':
            name, idx, total = a
            self.bar_file.value = 0
            self.lbl_file.value = f'[{idx}/{total}] {name}'
        elif kind == 'file_prog':
            pct, spd, name = a
            if pct is not None:
                self.bar_file.value = pct / 100.0
            if spd:
                self.lbl_file.value = (f'{name} · {pct:.0f}% · скорость {spd}'
                                       if pct is not None else f'{name} · скорость {spd}')
        elif kind == 'file_done':
            idx, total, status, name, src, out, reason = a
            if status == 'done' and src:
                self.log_line(f'✓ {name}: {human(src)} → {human(out)} '
                              f'(−{(1 - out / src) * 100:.0f}%)')
            elif status == 'done':
                self.log_line(f'✓ {name}')
            elif status == 'kept_original':
                self.log_line(f'≈ {name}: оставлен оригинал ({reason})')
            elif status == 'error':
                self.log_line(f'✗ {name}: ОШИБКА {str(reason)[:200]}')
        elif kind == 'finished':
            self.set_running(False)
            self.lbl_phase.value = 'Готово.' if not self.cancel.is_set() else 'Остановлено.'
            self.close_logfile()
            self.info('VideoShrink', a[1])
        elif kind == 'fatal':
            self.set_running(False)
            self.lbl_phase.value = 'Ошибка.'
            self.close_logfile()
            self.error('VideoShrink', a[0])

    # ================= журнал =================
    def log_line(self, text):
        row = ft.Text(text, size=11, selectable=True, font_family='Consolas',
                      color=ft.Colors.with_opacity(0.85, ft.Colors.WHITE))
        self.log_list.controls.append(row)
        if len(self.log_list.controls) > LOG_MAX_ROWS:
            del self.log_list.controls[:LOG_MAX_ROWS // 4]
        if self.logfh:
            try:
                self.logfh.write(time.strftime('%H:%M:%S ') + text + '\n')
                self.logfh.flush()
            except Exception:
                pass

    def open_logfile(self):
        wd = self.workdir()
        if not wd:
            return
        try:
            wd.mkdir(parents=True, exist_ok=True)
            self.logfh = open(wd / 'run.log', 'a', encoding='utf-8')
        except Exception:
            self.logfh = None

    def close_logfile(self):
        if self.logfh:
            try:
                self.logfh.close()
            except Exception:
                pass
            self.logfh = None

    # ================= состояние =================
    def save(self):
        save_settings(self.st)

    def set_running(self, on):
        self.running = on
        for tab in self._tabs:
            tab.on_running_changed(on)

    def workdir(self):
        out = self.st.get('output') or ''
        return Path(out) / '_video_shrink' if out else None

    # ================= диалоги =================
    def _dialog(self, title, content, actions, modal=True):
        self.page.show_dialog(ft.AlertDialog(
            modal=modal, title=ft.Text(title, size=16, weight=ft.FontWeight.BOLD),
            content=content, actions=actions,
            actions_padding=ft.Padding(left=8, right=8, bottom=8),
        ))

    def info(self, title, text):
        def close(e):
            self.page.pop_dialog()
        self._dialog(title, ft.Container(ft.Text(text, size=13, selectable=True), width=520),
                     [ft.FilledButton('OK', on_click=close)])

    def error(self, title, text):
        def close(e):
            self.page.pop_dialog()
        self._dialog(title,
                     ft.Container(ft.Text(text, size=13, selectable=True,
                                          color=ft.Colors.RED_300), width=520),
                     [ft.FilledButton('Понятно', on_click=close)])

    def confirm(self, title, text, on_yes, yes_label='Да', no_label='Отмена'):
        def yes(e):
            self.page.pop_dialog()
            on_yes()
        def no(e):
            self.page.pop_dialog()
        self._dialog(title, ft.Container(ft.Text(text, size=13, selectable=True), width=460),
                     [ft.TextButton(no_label, on_click=no),
                      ft.FilledButton(yes_label, on_click=yes)])

    def show_snack(self, text):
        self.page.show_dialog(ft.SnackBar(ft.Text(text, size=13), duration=4000))


def main(page: ft.Page):
    App(page)
