# -*- coding: utf-8 -*-
"""
VideoShrink Suite — единое приложение для сжатия домашнего видеоархива.
Запуск: двойной клик по VideoShrink.pyw или Запуск.bat
"""
import sys
from pathlib import Path

# пакет videoshrink лежит рядом с этим файлом
sys.path.insert(0, str(Path(__file__).resolve().parent))

import flet as ft          # noqa: E402
import flet_video          # noqa: E402  (регистрирует контрол Video)

from videoshrink.ui.app import main   # noqa: E402

if __name__ == '__main__':
    assets = Path(__file__).resolve().parent / 'assets'
    kwargs = dict(assets_dir=str(assets) if assets.exists() else None)
    if '--web' in sys.argv:                     # отладка: запустить в браузере
        kwargs.update(view=ft.AppView.WEB_BROWSER, host='127.0.0.1', port=8559)
    ft.run(main, **kwargs)
