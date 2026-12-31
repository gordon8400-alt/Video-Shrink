# -*- coding: utf-8 -*-
"""
Вкладка «Сравнение» — просмотр «до/после» внутри приложения (вместо браузера):
два синхронных плеера, покадровый шаг, общий таймкод.
"""
import os
from pathlib import Path

import flet as ft
import flet_video

from ..common import human, dur_str, norm, open_in_shell, resolve_tools
from ..core import probe_file, parse_probe, load_state


def _fmt_t(sec):
    sec = max(0, sec or 0)
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


def _dur(sec):
    return ft.Duration(milliseconds=int(round(sec * 1000)))


class TabCompare:
    def __init__(self, app):
        self.app = app
        self.fp_a = ft.FilePicker()
        self.fp_b = ft.FilePicker()
        self.pairs = []
        self.pair = None
        self.leader = 'a'
        self._guard_until = 0.0
        self._last_follow = 0.0
        self._src_dims = {'dw': 0, 'dh': 0}
        self.fps = 30.0
        self.dur_a = 0.0
        self.dur_b = 0.0
        self._updating_slider = False

        self.dd_pairs = ft.Dropdown(
            label='Готовые пары (оригинал → сжатый)', expand=True,
            options=[], on_select=self.on_pair_change)
        self.btn_refresh = ft.OutlinedButton('Обновить список', icon=ft.Icons.REFRESH,
                                             on_click=self.refresh)
        self.btn_manual = ft.OutlinedButton('Сравнить два файла…', icon=ft.Icons.FILE_OPEN,
                                            on_click=self.pick_manual)
        self.lbl_info = ft.Text('Выберите пару из списка или укажите два файла вручную.',
                                size=12, color=ft.Colors.with_opacity(0.65, ft.Colors.WHITE))

        self.video_a = flet_video.Video(
            playlist=[], fit=ft.BoxFit.CONTAIN, fill_color=ft.Colors.BLACK,
            controls=flet_video.MaterialDesktopVideoControls(),
            on_position_change=lambda e: self.on_pos('a', e),
            on_duration_change=lambda e: self.on_dur('a', e),
            expand=True, height=380,
        )
        self.video_b = flet_video.Video(
            playlist=[], fit=ft.BoxFit.CONTAIN, fill_color=ft.Colors.BLACK,
            controls=flet_video.MaterialDesktopVideoControls(),
            on_position_change=lambda e: self.on_pos('b', e),
            on_duration_change=lambda e: self.on_dur('b', e),
            expand=True, height=380,
        )
        self.panes_row = ft.Row([self._pane('ДО (оригинал)', self.video_a, 'a'),
                                 self._pane('ПОСЛЕ (сжатый)', self.video_b, 'b')],
                                spacing=10, expand=True)
        # раскладка: 'auto' | 'row' (вертикальные — рядом) | 'column' (широкие — друг под другом)
        self.layout_mode = 'auto'
        self.media_area = ft.Container(content=self.panes_row, expand=True)

        self.btn_play = ft.IconButton(ft.Icons.PLAY_CIRCLE, tooltip='Пуск/пауза оба',
                                      icon_size=32, on_click=self.toggle_play)
        self.btn_back = ft.IconButton(ft.Icons.REPLAY_5, tooltip='−5 секунд',
                                      on_click=lambda e: self.jump(-5))
        self.btn_fwd = ft.IconButton(ft.Icons.FORWARD_5, tooltip='+5 секунд',
                                     on_click=lambda e: self.jump(5))
        self.btn_prev = ft.IconButton(ft.Icons.SKIP_PREVIOUS, tooltip='Кадр назад',
                                      on_click=lambda e: self.step_frame(-1))
        self.btn_next = ft.IconButton(ft.Icons.SKIP_NEXT, tooltip='Кадр вперёд',
                                      on_click=lambda e: self.step_frame(1))
        self.slider = ft.Slider(min=0, max=1000, value=0, divisions=1000,
                                on_change=self.on_slider_seek)
        self.lbl_time = ft.Text('00:00 / 00:00', size=13, font_family='Consolas', width=150)
        self.dd_rate = ft.Dropdown(
            value='1', width=110, label='Скорость',
            options=[ft.DropdownOption('0.25'), ft.DropdownOption('0.5'),
                     ft.DropdownOption('1'), ft.DropdownOption('1.5'),
                     ft.DropdownOption('2')],
            on_select=self.on_rate)
        self.btn_resync = ft.OutlinedButton('Синхронизировать', icon=ft.Icons.SYNC,
                                            on_click=self.resync)
        self.btn_layout = ft.OutlinedButton('Раскладка: авто', icon=ft.Icons.GRID_VIEW,
                                            on_click=self.toggle_layout)

        self.view = ft.Container(
            ft.Column([
                ft.Row([self.dd_pairs, self.btn_refresh, self.btn_manual], spacing=10),
                self.lbl_info,
                self.media_area,
                ft.Row([
                    self.btn_play, self.btn_back, self.btn_fwd, self.btn_prev, self.btn_next,
                    ft.Container(self.slider, expand=True),
                    self.lbl_time, self.dd_rate, self.btn_resync, self.btn_layout,
                ], spacing=6, vertical_alignment=ft.CrossAxisAlignment.CENTER, wrap=True),
            ], spacing=8, expand=True),
            padding=14, expand=True,
        )
        # загрузка списка пар отложенно (нужны настройки/файлы)
        self.refresh()

    def _pane(self, title, video, tag):
        self._metas = getattr(self, '_metas', {})
        lbl = ft.Text('', size=11, color=ft.Colors.with_opacity(0.6, ft.Colors.WHITE),
                      selectable=True)
        self._metas[tag] = lbl
        pane = ft.Container(
            ft.Column([
                ft.Text(title, size=12, weight=ft.FontWeight.BOLD, color=ft.Colors.TEAL_200),
                video,
                lbl,
            ], spacing=4, expand=True),
            bgcolor=ft.Colors.with_opacity(0.06, ft.Colors.TEAL),
            border_radius=10, padding=8, expand=True,
        )
        if tag == 'a':
            self._pane_a = pane
        else:
            self._pane_b = pane
        return pane

    # ================= список пар =================
    def refresh(self, e=None):
        self.pairs = []
        out = self.app.st.get('output') or ''
        if out and Path(out, '_video_shrink', 'state.json').exists():
            try:
                state = load_state(out)
            except Exception:
                state = {'files': {}}
            for k, rec in state.get('files', {}).items():
                if rec.get('status') != 'done':
                    continue
                src, dst = k, rec.get('out', '')
                if src and dst and os.path.exists(src) and os.path.exists(dst):
                    self.pairs.append(dict(src=src, out=dst,
                                           name=os.path.basename(src),
                                           src_size=rec.get('src_size') or 0,
                                           out_size=rec.get('out_size') or 0))
            self.pairs.sort(key=lambda p: -(p['src_size'] or 0))
        opts = [ft.DropdownOption(key=str(i),
                                  text=f"{p['name']} ({human(p['src_size'])} → {human(p['out_size'])})")
                for i, p in enumerate(self.pairs)]
        self.dd_pairs.options = opts
        if not self.pairs:
            self.dd_pairs.value = None
            self.lbl_info.value = ('Готовых пар нет. Сожмите файлы (вкладка «Сжатие»), '
                                   'затем нажмите «Обновить список», или сравните два файла вручную.')
        self.app.page.update()

    def pick_manual(self, e=None):
        async def _do():
            r1 = await self.fp_a.pick_files(dialog_title='Видео ДО (оригинал)',
                                            allow_multiple=False)
            if not r1:
                return
            r2 = await self.fp_b.pick_files(dialog_title='Видео ПОСЛЕ (сжатое)',
                                            allow_multiple=False)
            if not r2:
                return
            self._load_pair(r1[0].path, r2[0].path, manual=True)
        self.app.page.run_task(_do)

    def on_pair_change(self, e=None):
        if self.dd_pairs.value is None:
            return
        p = self.pairs[int(self.dd_pairs.value)]
        self._load_pair(p['src'], p['out'])

    # ================= загрузка пары =================
    def _load_pair(self, src, out, manual=False):
        self.pair = dict(src=src, out=out)
        self.video_a.playlist = [flet_video.VideoMedia(resource=src)]
        self.video_b.playlist = [flet_video.VideoMedia(resource=out)]
        self.leader = 'a'
        self._guard_until = 0.0
        self.dur_a = self.dur_b = 0.0
        self._src_dims = {'dw': 0, 'dh': 0}
        self.slider.value = 0
        self.lbl_time.value = '00:00 / 00:00'
        name = os.path.basename(src)
        self.lbl_info.value = ('Сравнение: ' if manual else '') + name + \
            (' · крутие любое видео — второе повторит таймкод' if manual else '')
        for tag, path, size in (('a', src, None), ('b', out, None)):
            try:
                sz = os.path.getsize(path)
            except OSError:
                sz = 0
            self._metas[tag].value = f'{os.path.basename(path)} · {human(sz)} · {path}'
        # fps оригинала — для покадрового шага (в фоне)
        self.app.page.run_thread(self._probe_fps, src)
        self.app.page.update()

    def _probe_fps(self, src):
        try:
            tools = resolve_tools(self.app.st)
            raw = probe_file(tools[1], src)
            it = parse_probe(raw, src)
            if it and it.get('fps'):
                self.fps = max(5.0, float(it['fps']))
            if it:
                # как в старом скрипте: широкое видео — друг под другом,
                # вертикальное/квадратное — рядом
                self.app.msg('compare_layout', it.get('dw') or 0, it.get('dh') or 0)
        except Exception:
            pass

    # ================= раскладка =================
    def _build_layout(self, stacked):
        """stacked=True — видео друг под другом (широкоформатные);
        False — рядом (вертикальные)."""
        h = 300 if stacked else 420
        try:
            self.video_a.height = h
            self.video_b.height = h
        except Exception:
            pass
        self.panes_row.controls.clear()
        if stacked:
            area = ft.Column([self._pane_a, self._pane_b], spacing=10, expand=True)
        else:
            area = ft.Row([self._pane_a, self._pane_b], spacing=10, expand=True)
        self.media_area.content = area

    def _apply_layout(self, dw, dh):
        if self.layout_mode == 'row':
            stacked = False
        elif self.layout_mode == 'column':
            stacked = True
        else:
            stacked = (dw or 0) >= (dh or 1)
        self._build_layout(stacked)
        self.app.page.update()

    def toggle_layout(self, e=None):
        order = ['auto', 'row', 'column']
        nxt = order[(order.index(self.layout_mode) + 1) % 3]
        self.layout_mode = nxt
        names = {'auto': 'авто', 'row': 'рядом', 'column': 'друг под другом'}
        self.btn_layout.text = f'Раскладка: {names[nxt]}'
        dw = self._src_dims.get('dw', 0)
        dh = self._src_dims.get('dh', 0)
        self._apply_layout(dw, dh)

    # ================= синхронизация =================
    def _guarded(self):
        import time
        return time.monotonic() < self._guard_until

    def _set_guard(self, ms=180):
        import time
        self._guard_until = time.monotonic() + ms / 1000.0

    def on_dur(self, tag, e):
        d = e.data
        try:
            sec = float(d.in_seconds) if d else 0.0
        except Exception:
            sec = 0.0
        if tag == 'a':
            self.dur_a = sec
        else:
            self.dur_b = sec

    def on_pos(self, tag, e):
        try:
            sec = float(e.data.in_seconds) if e.data else 0.0
        except Exception:
            return
        if not self.pair:
            return
        d = self.dur_a or self.dur_b or 0
        if not self._updating_slider and tag == self.leader:
            if d > 0:
                self.slider.value = min(1000, max(0, sec / d * 1000))
            self.lbl_time.value = f'{_fmt_t(sec)} / {_fmt_t(d)}'
        # ведущий тянет за собой ведомого (не чаще 5 раз в секунду)
        if tag == self.leader and not self._guarded():
            import time as _t
            now = _t.monotonic()
            if now - self._last_follow > 0.2:
                self._last_follow = now
                other = self.video_b if tag == 'a' else self.video_a
                self.app.page.run_task(self._follow, other, sec)

    async def _follow(self, other, sec):
        try:
            pos = await other.get_current_position()
            if abs(float(pos.in_seconds) - sec) > 0.15:
                self._set_guard(200)
                await other.seek(_dur(sec))
        except Exception:
            pass

    # ================= управление =================
    async def toggle_play(self, e=None):
        self._set_guard(400)
        try:
            pa = await self.video_a.is_playing()
            pb = await self.video_b.is_playing()
            if pa or pb:
                await self.video_a.pause()
                await self.video_b.pause()
            else:
                await self.video_a.play()
                await self.video_b.play()
        except Exception as ex:
            self.app.log_line(f'Сравнение: {ex}')

    async def _seek_both(self, sec):
        self._set_guard(350)
        try:
            await self.video_a.pause()
            await self.video_b.pause()
            await self.video_a.seek(_dur(sec))
            await self.video_b.seek(_dur(sec))
        except Exception as ex:
            self.app.log_line(f'Сравнение: {ex}')

    def jump(self, delta):
        async def _do():
            try:
                pos = await self.video_a.get_current_position()
                sec = max(0.0, float(pos.in_seconds) + delta)
                d = self.dur_a or 0
                if d and sec > d - 0.1:
                    sec = max(0.0, d - 0.1)
                await self._seek_both(sec)
            except Exception:
                pass
        self.app.page.run_task(_do)

    def step_frame(self, sign):
        async def _do():
            try:
                pos = await self.video_a.get_current_position()
                sec = max(0.0, float(pos.in_seconds) + sign / max(5.0, self.fps))
                await self._seek_both(sec)
            except Exception:
                pass
        self.app.page.run_task(_do)

    def on_slider_seek(self, e=None):
        async def _do():
            d = self.dur_a or self.dur_b or 0
            if not d:
                return
            frac = float(self.slider.value or 0) / 1000.0
            await self._seek_both(frac * d)
        self.app.page.run_task(_do)

    def on_rate(self, e=None):
        try:
            r = float(self.dd_rate.value)
            self.video_a.playback_rate = r
            self.video_b.playback_rate = r
            self.app.page.update()
        except Exception:
            pass

    async def resync(self, e=None):
        try:
            pos = await self.video_a.get_current_position()
            self._set_guard(300)
            await self.video_b.seek(pos)
        except Exception as ex:
            self.app.log_line(f'Сравнение: {ex}')

    # ================= служебное =================
    def on_message(self, kind, a):
        return False

    def on_running_changed(self, on):
        pass
