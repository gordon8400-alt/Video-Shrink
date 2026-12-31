# -*- coding: utf-8 -*-
"""
make_portable.py — сборка ПОРТАТИВНОЙ версии VideoShrink Suite для Windows.

Создаёт папку VideoShrinkPortable с полностью автономным приложением:
  * встраиваемый Python (без установки в систему);
  * все библиотеки (flet, flet-video, flet-desktop) + встроенный клиент flet
    — интернет после сборки не нужен;
  * ffmpeg.exe и ffprobe.exe (приложение находит их автоматически).

Запускать на любой машине с интернетом и Python 3.10+:
    python make_portable.py              # -> VideoShrinkPortable/
    python make_portable.py --zip        # + упаковать в VideoShrinkPortable.zip

Полученную папку/архив можно копировать на флешку: запуск — Запуск.bat.
"""
import argparse
import glob
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'VideoShrinkPortable'

FLET_VERSION = '1.2.3'
PYTHON_VERSIONS = ['3.14.6', '3.14.2', '3.14.0', '3.13.9']   # первый найденный
FFMPEG_URL = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'


def download(url, dst):
    print(f'  скачиваю {url}')
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(url, dst)
    print(f'  -> {dst} ({dst.stat().st_size // 1024 // 1024} МБ)')
    return dst


def fetch_python_embed(tmp):
    last_err = None
    for ver in PYTHON_VERSIONS:
        url = f'https://www.python.org/ftp/python/{ver}/python-{ver}-embed-amd64.zip'
        try:
            z = download(url, tmp / f'python-{ver}-embed.zip')
            return z, ver
        except Exception as e:
            last_err = e
    raise RuntimeError('Не удалось скачать встраиваемый Python: ' + str(last_err))


def fetch_wheels(tmp, pyver):
    print('  загружаю Windows-колёса flet/flet-video/flet-desktop…')
    pyver_short = '.'.join(pyver.split('.')[:2])          # 3.14
    abi = 'cp' + pyver_short.replace('.', '')             # cp314
    subprocess.run([sys.executable, '-m', 'pip', 'download',
                    '--platform', 'win_amd64', '--python-version', pyver_short,
                    '--implementation', 'cp', '--abi', abi,
                    '--only-binary=:all:',
                    f'flet=={FLET_VERSION}', f'flet-video=={FLET_VERSION}',
                    f'flet-desktop=={FLET_VERSION}',
                    '-d', str(tmp / 'wheels')], check=True)
    wheels = glob.glob(str(tmp / 'wheels' / '*.whl'))
    if not wheels:
        raise RuntimeError('pip не вернул ни одного колеса')
    return wheels


def build():
    tmp = ROOT / '_portable_tmp'
    tmp.mkdir(exist_ok=True)

    if OUT.exists():
        print('Удаляю старую сборку…')
        shutil.rmtree(OUT)

    # ---- 1. встраиваемый Python ----
    print('[1/5] Встраиваемый Python…')
    py_zip, pyver = fetch_python_embed(tmp)
    pydir = OUT / 'python'
    pydir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(py_zip) as z:
        z.extractall(pydir)
    # включаем site-packages в ._pth (первая строка — системный zip)
    pth = list(pydir.glob('python*._pth'))[0]
    lines = [ln for ln in pth.read_text().splitlines() if ln.strip()]
    syszip = next((ln for ln in lines if ln.endswith('.zip')), 'python314.zip')
    pth.write_text(f'{syszip}\r\n.\r\nLib\\site-packages\r\nimport site\r\n',
                   encoding='ascii')
    (pydir / 'Lib' / 'site-packages').mkdir(parents=True, exist_ok=True)

    # ---- 2. библиотеки ----
    print('[2/5] Библиотеки (Windows-колёса)…')
    wheels = fetch_wheels(tmp, pyver)
    for w in wheels:
        with zipfile.ZipFile(w) as z:
            z.extractall(pydir / 'Lib' / 'site-packages')
    print(f'  установлено пакетов: {len(wheels)}')

    # ---- 3. клиент flet для Windows (офлайн) ----
    print('[3/5] Клиент flet (встроенный, для запуска без интернета)…')
    client = download(f'https://github.com/flet-dev/flet/releases/download/'
                      f'v{FLET_VERSION}/flet-windows.zip',
                      pydir / 'Lib' / 'site-packages' / 'flet_desktop' / 'app'
                      / 'flet-windows.zip')
    assert client.exists() and client.stat().st_size > 1_000_000

    # ---- 4. ffmpeg ----
    print('[4/5] ffmpeg/ffprobe…')
    ff_zip = download(FFMPEG_URL, tmp / 'ffmpeg.zip')
    ffbin = OUT / 'ffmpeg' / 'bin'
    ffbin.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(ff_zip) as z:
        for name in z.namelist():
            base = Path(name).name
            if base in ('ffmpeg.exe', 'ffprobe.exe'):
                with z.open(name) as src, open(ffbin / base, 'wb') as dst:
                    shutil.copyfileobj(src, dst)
    assert (ffbin / 'ffmpeg.exe').exists() and (ffbin / 'ffprobe.exe').exists()

    # ---- 5. приложение ----
    print('[5/5] Код приложения…')
    shutil.copytree(ROOT / 'videoshrink', OUT / 'videoshrink',
                    ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copy(ROOT / 'VideoShrink.pyw', OUT / 'VideoShrink.pyw')
    (OUT / 'Запуск.bat').write_bytes(
        b'@echo off\r\n'
        b'rem VideoShrink Suite portable launcher (ASCII only, CRLF)\r\n'
        b'setlocal\r\n'
        b'cd /d "%~dp0"\r\n'
        b'start "" "%~dp0python\\pythonw.exe" "%~dp0VideoShrink.pyw"\r\n')

    # чистка
    shutil.rmtree(tmp, ignore_errors=True)

    size = sum(f.stat().st_size for f in OUT.rglob('*') if f.is_file())
    print('=' * 50)
    print(f'Готово: {OUT}')
    print(f'Размер: {size / 1024 / 1024:.0f} МБ. Запуск: Запуск.bat '
          f'(ffmpeg найдётся автоматически).')


def make_zip():
    print('Упаковка в архив…')
    base = str(ROOT / 'VideoShrinkPortable')
    shutil.make_archive(base, 'zip', root_dir=ROOT, base_dir='VideoShrinkPortable')
    z = Path(base + '.zip')
    print(f'Архив: {z} ({z.stat().st_size / 1024 / 1024:.0f} МБ)')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--zip', action='store_true', help='дополнительно создать .zip')
    args = ap.parse_args()
    build()
    if args.zip:
        make_zip()
