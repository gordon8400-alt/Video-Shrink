# -*- coding: utf-8 -*-
"""
VideoShrink Suite — диагностика NVENC (порт «Диагностика NVENC.pyw»).
Ничего не изменяет: только читает параметры и делает пробные кодирования.
"""
import os
import json
import shutil
import subprocess
import time
from pathlib import Path

from .common import CF, APP_DIR


def _run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=timeout, creationflags=CF)
        return r.returncode, (r.stdout or '') + (r.stderr or '')
    except Exception as e:
        return -999, 'не удалось запустить: ' + str(e)


def _file_ver(p):
    rc, out = _run(['powershell', '-NoProfile', '-Command',
                    '(Get-Item -LiteralPath "' + str(p) + '").VersionInfo.FileVersion'], timeout=40)
    return out.strip() or '?' if rc == 0 else '?'


def _candidates(settings):
    """Все ffmpeg, которые могут использоваться: из настроек, из PATH, рядом с приложением."""
    out, seen = [], set()

    def add(p):
        try:
            k = os.path.normcase(os.path.abspath(str(p)))
            if k not in seen and Path(p).exists():
                seen.add(k)
                out.append(str(p))
        except Exception:
            pass
    try:
        d = (settings or {}).get('ffmpeg_dir') or ''
        if d:
            add(Path(d) / 'ffmpeg.exe')
    except Exception:
        pass
    w = shutil.which('ffmpeg')
    if w:
        add(w)
    add(APP_DIR / 'ffmpeg.exe')
    return out


def _dll_inventory(ff_list, say):
    say('=== Где лежат nvEncodeAPI64.dll и какие у них версии ===')
    sysroot = os.environ.get('SystemRoot', r'C:\Windows')
    paths = [Path(sysroot) / 'System32' / 'nvEncodeAPI64.dll',
             Path(sysroot) / 'SysWOW64' / 'nvEncodeAPI64.dll',
             APP_DIR / 'nvEncodeAPI64.dll']
    for ff in ff_list:
        paths.append(Path(ff).parent / 'nvEncodeAPI64.dll')
    for d in os.environ.get('PATH', '').split(os.pathsep):
        if d:
            paths.append(Path(d) / 'nvEncodeAPI64.dll')
    try:
        repo = Path(sysroot) / 'System32' / 'DriverStore' / 'FileRepository'
        paths += sorted(repo.glob('nv*/nvEncodeAPI64.dll'))[:12]
    except Exception:
        pass
    found, seen = [], set()
    for p in paths:
        try:
            k = os.path.normcase(str(p))
            if k in seen:
                continue
            seen.add(k)
            if p.exists():
                found.append(p)
                say(f'  {p}\n      версия: {_file_ver(p)}')
        except Exception:
            pass
    if not found:
        say('  ни одной не найдено (это подозрительно — драйверная должна быть в System32)')
    stray = [p for p in found
             if 'system32' not in str(p).lower() and 'driverstore' not in str(p).lower()]
    if stray:
        say('  ! ВНИМАНИЕ: есть посторонние копии вне System32/DriverStore — '
            'они могут перехватываться загрузкой:')
        for p in stray:
            say('      ' + str(p))
    say('')


TESTS = [
    ('hevc_nvenc МИНИМУМ (без наворотов)',
     ['-c:v', 'hevc_nvenc', '-preset', 'p1', '-rc', 'constqp', '-qp', '28']),
    ('hevc_nvenc ПРОСТОЙ (запасной режим программы)',
     ['-c:v', 'hevc_nvenc', '-preset', 'p5', '-rc', 'vbr', '-cq', '28', '-b:v', '0']),
    ('hevc_nvenc ПОЛНЫЙ (основной режим программы)',
     ['-c:v', 'hevc_nvenc', '-cq', '28', '-b:v', '0', '-preset', 'p6', '-tune', 'hq',
      '-rc', 'vbr', '-multipass', 'qres', '-bf', '3', '-b_ref_mode', 'middle',
      '-spatial-aq', '1', '-temporal-aq', '1', '-aq-strength', '8', '-rc-lookahead', '32']),
    ('h264_nvenc МИНИМУМ (проверка, работает ли NVENC вообще)',
     ['-c:v', 'h264_nvenc', '-preset', 'p1', '-rc', 'constqp', '-qp', '28']),
]
KEYS = ('nvenc', 'nvidia', 'driver', 'loaded', 'version', 'required', 'cuda',
        'error', 'cannot', 'failed', 'implement', 'unsupported', 'invalid')


def run_diagnostics(settings, cancel, msg, say):
    """Полная диагностика. say(line) — вывод в UI. Возвращает текст отчёта."""
    lines = []
    L = lines.append
    L('Диагностика NVENC — ' + time.strftime('%d.%m.%Y %H:%M'))
    L('')
    rc, out = _run(['nvidia-smi', '--query-gpu=driver_version,name', '--format=csv,noheader'],
                   timeout=30)
    L('nvidia-smi: ' + (out.strip() if rc == 0 else
                        'не удалось запустить (проверьте C:\\Windows\\System32\\nvidia-smi.exe)'))
    L('')
    say('\n'.join(lines))
    ffs = _candidates(settings)
    if not ffs:
        L('ffmpeg.exe не найден ни в PATH, ни в настройках, ни рядом с приложением.')
    _dll_inventory(ffs, lambda s: (L(s), msg('diag_text', '\n'.join(lines))))
    all_res = []
    for ff in ffs:
        if cancel.is_set():
            break
        L('=' * 70)
        L('FFMPEG: ' + ff)
        rc, out = _run([ff, '-hide_banner', '-version'], timeout=60)
        L(out.strip()[:600])
        L('')
        say('\n'.join(lines))
        results = {}
        for title, opts in TESTS:
            if cancel.is_set():
                break
            cmd = [ff, '-hide_banner', '-v', 'verbose', '-nostdin', '-y',
                   '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=1'] \
                + opts + ['-an', '-f', 'null', '-']
            rc, out = _run(cmd, timeout=180)
            ok = (rc == 0)
            results[title.split()[0] + '|' + title.split()[1]] = ok
            L(f'--- {title}: {"РАБОТАЕТ" if ok else "ОШИБКА (код " + str(rc) + ")"}')
            important = [ln for ln in out.splitlines() if any(k in ln.lower() for k in KEYS)]
            for ln in important[-25:]:
                L('    ' + ln.strip())
            if not ok:
                L('    ...хвост вывода:')
                for ln in out.splitlines()[-8:]:
                    L('    ' + ln.strip())
            L('')
            say('\n'.join(lines))
        all_res.append((ff, results))
    if all_res:
        L('=' * 70)
        L('ВЫВОД')
        for ff, res in all_res:
            hevc_min = res.get('hevc_nvenc|МИНИМУМ')
            hevc_full = res.get('hevc_nvenc|ПОЛНЫЙ')
            h264 = res.get('h264_nvenc|МИНИМУМ')
            L('  ' + ff)
            if hevc_full:
                L('     NVENC HEVC работает в полном режиме — всё в порядке, можно жать.')
            elif hevc_min:
                L('     NVENC HEVC работает только в упрощённом режиме (программа откатится сама).')
            elif h264:
                L('     H.264 через NVENC работает, а HEVC — нет. Странно для RTX: '
                  'скорее версия API/сборка.')
            else:
                L('     NVENC не инициализируется вообще -> уровень драйвера/API/dll.')
        L('')
        L('Что делать по итогу:')
        L('  * Если выше есть строка "The minimum required Nvidia driver for nvenc is X or newer" —')
        L('    ваш драйвер должен быть не старше X. Обновите драйвер NVIDIA (чистая установка) '
          'и перезагрузитесь.')
        L('  * Если найдены посторонние nvEncodeAPI64.dll — переименуйте их (например, в .bak) '
          'и повторите проверку.')
    report = '\n'.join(lines)
    try:
        (APP_DIR / 'nvenc_report.txt').write_text(report, encoding='utf-8')
    except Exception:
        pass
    msg('diag_text', report)
    return report
