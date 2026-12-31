# -*- coding: utf-8 -*-
"""
Вкладка «Диагностика» — проверка GPU/NVENC и подробный отчёт прямо в приложении.
"""
import threading

import flet as ft

from ..common import resolve_tools, open_in_shell
from ..diag import run_diagnostics
from ..core import gpu_driver_version, nvenc_selftest


class TabDiag:
    def __init__(self, app):
        self.app = app
        self.report_text = ''
        self.running = False
        import threading as _th
        self.cancel = _th.Event()

        self.btn_full = ft.FilledButton('Полная диагностика NVENC', icon=ft.Icons.MONITOR_HEART,
                                        on_click=self.run_full)
        self.btn_quick = ft.OutlinedButton('Быстрая проверка GPU/NVENC', icon=ft.Icons.BOLT,
                                           on_click=self.run_quick)
        self.btn_stop = ft.OutlinedButton('СТОП', icon=ft.Icons.STOP_CIRCLE_OUTLINED,
                                          on_click=self.stop, disabled=True)
        self.btn_save = ft.OutlinedButton('Сохранить отчёт в файл…', icon=ft.Icons.SAVE_OUTLINED,
                                          on_click=self.save_report, disabled=True)
        self.btn_driver = ft.OutlinedButton('Драйвер NVIDIA', icon=ft.Icons.INFO_OUTLINE,
                                            on_click=self.show_driver)
        self.lbl_status = ft.Text('Проверьте NVENC, если сжатие не стартует или даёт ошибки.',
                                  size=12, color=ft.Colors.with_opacity(0.65, ft.Colors.WHITE))

        self.report = ft.Text('Отчёт появится здесь после проверки.', size=11,
                              selectable=True, font_family='Consolas',
                              color=ft.Colors.with_opacity(0.85, ft.Colors.WHITE))
        self.report_box = ft.Container(
            self.report,
            bgcolor=ft.Colors.with_opacity(0.08, ft.Colors.BLACK),
            border=ft.Border.all(1, ft.Colors.with_opacity(0.12, ft.Colors.WHITE)),
            border_radius=8, padding=10, expand=True,
        )
        self.view = ft.Container(
            ft.Column([
                ft.Row([self.btn_full, self.btn_quick, self.btn_stop, self.btn_driver,
                        self.btn_save, self.lbl_status], spacing=10, wrap=True),
                self.report_box,
            ], spacing=10, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            padding=14, expand=True,
        )

    # ================= действия =================
    def run_full(self, e=None):
        if self.running:
            return
        try:
            tools = resolve_tools(self.app.st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.running = True
        self.btn_full.disabled = True
        self.btn_quick.disabled = True
        self.btn_stop.disabled = False
        self.cancel.clear()
        self.report.value = 'Выполняется диагностика…\n\n'
        self.app.page.update()
        self.app.page.run_thread(self._full_thread, tools)

    def run_quick(self, e=None):
        if self.running:
            return
        try:
            tools = resolve_tools(self.app.st)
        except Exception as ex:
            self.app.error('ffmpeg', str(ex))
            return
        self.running = True
        self.btn_full.disabled = True
        self.btn_quick.disabled = True
        self.btn_stop.disabled = False
        self.cancel.clear()
        self.app.msg('phase', 'Проверяю NVENC (пробное сжатие 1 секунды видео)…')
        self.app.page.run_thread(self._quick_thread, tools)

    def stop(self, e=None):
        self.cancel.set()

    def show_driver(self, e=None):
        self.running = True
        self.btn_driver.disabled = True
        self.app.page.run_thread(self._driver_thread)

    def save_report(self, e=None):
        if not self.report_text:
            return
        from ..common import APP_DIR
        p = APP_DIR / 'nvenc_report.txt'
        try:
            p.write_text(self.report_text, encoding='utf-8')
            self.app.info('Диагностика', f'Отчёт сохранён:\n{p}')
            open_in_shell(p)
        except Exception as ex:
            self.app.error('Диагностика', f'Не удалось сохранить отчёт: {ex}')

    # ================= потоки =================
    def _driver_thread(self):
        try:
            drv = gpu_driver_version()
            self.report_text = ('Драйвер NVIDIA: ' +
                                (drv or 'не определён (nvidia-smi не найден). '
                                        'Проверьте установку драйвера.'))
            self.app.msg('diag_text', self.report_text)
            self.app.msg('diag_done')
        except Exception as ex:
            self.app.msg('fatal', f'Ошибка: {ex}')

    def _quick_thread(self, tools):
        try:
            drv = gpu_driver_version()
            lines = ['Драйвер NVIDIA: ' + (drv or 'не определён (nvidia-smi не найден)'), '']
            mode, err = nvenc_selftest(tools[0])
            if mode == 'full':
                lines.append('hevc_nvenc ПОЛНЫЙ: РАБОТАЕТ — доступны все настройки качества.')
            elif mode == 'simple':
                lines.append('hevc_nvenc ПОЛНЫЙ: не поддержан текущим драйвером.')
                lines.append('hevc_nvenc ПРОСТОЙ: РАБОТАЕТ — сжимать можно, качество почти то же.')
                lines.append('Для максимума качества обновите драйвер NVIDIA.')
            else:
                lines.append('NVENC НЕ запускается.')
                lines.append('Чаще всего причина — устаревший драйвер NVIDIA '
                             '(ffmpeg 9.x требует свежий драйвер GeForce).')
                lines.append('Обновите драйвер, перезагрузите ПК и повторите проверку.')
                lines.append('Или включите галочку «Резерв на CPU» (медленно).')
                lines.append('')
                lines.append('Текст ошибки ffmpeg:')
                lines.append(err[-800:])
            self.report_text = '\n'.join(lines)
            self.app.msg('diag_text', self.report_text)
            self.app.msg('diag_done')
        except Exception as ex:
            self.app.msg('fatal', f'Проверка GPU не удалась: {ex}')

    def _full_thread(self, tools):
        try:
            run_diagnostics(self.app.st, self.cancel, self.app.msg,
                            lambda text: self.app.msg('diag_text', text))
            self.app.msg('diag_done')
        except Exception as ex:
            self.app.msg('fatal', f'Диагностика прервана: {ex}')

    # ================= сообщения/состояние =================
    def on_message(self, kind, a):
        if kind == 'diag_text':
            self.report.value = a[0]
            self.report_text = a[0]
            return True
        if kind == 'diag_done':
            self.running = False
            self.btn_full.disabled = False
            self.btn_quick.disabled = False
            self.btn_stop.disabled = True
            self.btn_save.disabled = False
            self.lbl_status.value = 'Готово.'
            return True
        return False

    def on_running_changed(self, on):
        pass
