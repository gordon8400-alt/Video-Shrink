# -*- coding: utf-8 -*-
"""
Диагностика NVENC для VideoShrink. Двойной клик -> отчёт nvenc_report.txt.
Ничего не изменяет: только читает параметры и делает пробные кодирования в память.
"""
import os, json, shutil, subprocess
from pathlib import Path

CF = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
HERE = Path(__file__).resolve().parent
REPORT = HERE / 'nvenc_report.txt'
L = []


def say(s=''):
    L.append(str(s))


def run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=timeout, creationflags=CF)
        return r.returncode, (r.stdout or '') + (r.stderr or '')
    except Exception as e:
        return -999, 'не удалось запустить: ' + str(e)


def file_ver(p):
    rc, out = run(['powershell', '-NoProfile', '-Command',
                   '(Get-Item -LiteralPath "' + str(p) + '").VersionInfo.FileVersion'], timeout=40)
    return out.strip() or '?' if rc == 0 else '?'


def candidates():
    """Все ffmpeg, которые могут использоваться: из настроек, из PATH, рядом со скриптом."""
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
        d = json.loads((HERE / 'settings.json').read_text(encoding='utf-8')).get('ffmpeg_dir') or ''
        if d:
            add(Path(d) / 'ffmpeg.exe')
    except Exception:
        pass
    w = shutil.which('ffmpeg')
    if w:
        add(w)
    add(HERE / 'ffmpeg.exe')
    return out


def dll_inventory(ff_list):
    say('=== Где лежат nvEncodeAPI64.dll и какие у них версии ===')
    sysroot = os.environ.get('SystemRoot', r'C:\Windows')
    paths = [Path(sysroot) / 'System32' / 'nvEncodeAPI64.dll',
             Path(sysroot) / 'SysWOW64' / 'nvEncodeAPI64.dll',
             HERE / 'nvEncodeAPI64.dll']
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
                say(f'  {p}\n      версия: {file_ver(p)}')
        except Exception:
            pass
    if not found:
        say('  ни одной не найдено (это подозрительно — драйверная должна быть в System32)')
    stray = [p for p in found if 'system32' not in str(p).lower() and 'driverstore' not in str(p).lower()]
    if stray:
        say('  ! ВНИМАНИЕ: есть посторонние копии вне System32/DriverStore — они могут перехватываться загрузкой:')
        for p in stray:
            say('      ' + str(p))
    say('')


TESTS = [
    ('hevc_nvenc МИНИМУМ (без наворотов)',
     ['-c:v', 'hevc_nvenc', '-preset', 'p1', '-rc', 'constqp', '-qp', '28']),
    ('hevc_nvenc ПРОСТОЙ (запасной режим программы)',
     ['-c:v', 'hevc_nvenc', '-preset', 'p5', '-rc', 'vbr', '-cq', '28', '-b:v', '0']),
    ('hevc_nvenc ПОЛНЫЙ (основной режим программы)',
     ['-c:v', 'hevc_nvenc', '-cq', '28', '-b:v', '0', '-preset', 'p6', '-tune', 'hq', '-rc', 'vbr',
      '-multipass', 'qres', '-bf', '3', '-b_ref_mode', 'middle', '-spatial-aq', '1',
      '-temporal-aq', '1', '-aq-strength', '8', '-rc-lookahead', '32']),
    ('h264_nvenc МИНИМУМ (проверка, работает ли NVENC вообще)',
     ['-c:v', 'h264_nvenc', '-preset', 'p1', '-rc', 'constqp', '-qp', '28']),
]
KEYS = ('nvenc', 'nvidia', 'driver', 'loaded', 'version', 'required', 'cuda',
        'error', 'cannot', 'failed', 'implement', 'unsupported', 'invalid')


def test_ff(ff):
    say('=' * 70)
    say('FFMPEG: ' + ff)
    rc, out = run([ff, '-hide_banner', '-version'], timeout=60)
    say(out.strip()[:600])
    say('')
    results = {}
    for title, opts in TESTS:
        cmd = [ff, '-hide_banner', '-v', 'verbose', '-nostdin', '-y',
               '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=1'] + opts + \
              ['-an', '-f', 'null', '-']
        rc, out = run(cmd, timeout=180)
        ok = (rc == 0)
        results[title.split()[0] + '|' + title.split()[1]] = ok
        say(f'--- {title}: {"РАБОТАЕТ" if ok else "ОШИБКА (код " + str(rc) + ")"}')
        important = [ln for ln in out.splitlines() if any(k in ln.lower() for k in KEYS)]
        for ln in important[-25:]:
            say('    ' + ln.strip())
        if not ok:
            say('    ...хвост вывода:')
            for ln in out.splitlines()[-8:]:
                say('    ' + ln.strip())
        say('')
    return results


def verdict(all_res):
    say('=' * 70)
    say('ВЫВОД')
    best = None
    for ff, res in all_res:
        hevc_min = res.get('hevc_nvenc|МИНИМУМ')
        hevc_full = res.get('hevc_nvenc|ПОЛНЫЙ')
        h264 = res.get('h264_nvenc|МИНИМУМ')
        say('  ' + ff)
        if hevc_full:
            say('     NVENC HEVC работает в полном режиме — всё в порядке, можно жать.')
            best = best or 'ok'
        elif hevc_min:
            say('     NVENC HEVC работает только в упрощённом режиме (программа откатится сама).')
            best = best or 'simple'
        elif h264:
            say('     H.264 через NVENC работает, а HEVC — нет. Странно для RTX 3080: скорее версия API/сборка.')
            best = best or 'hevc_only_fail'
        else:
            say('     NVENC не инициализируется вообще -> уровень драйвера/API/dll.')
            best = best or 'fail'
    say('')
    say('Что делать по итогу:')
    say('  * Если выше есть строка "The minimum required Nvidia driver for nvenc is X or newer" —')
    say('    ваш драйвер должен быть не старше X. Обновите драйвер NVIDIA (чистая установка) и перезагрузитесь.')
    say('  * Если обновлять драйвер не хотите — поставьте рядом сборку ffmpeg 7.1.x или 8.0 и укажите')
    say('    её папку в настройках VideoShrink (нужен патч приоритета папки, см. сообщение).')
    say('  * Если найдены посторонние nvEncodeAPI64.dll — переименуйте их (например, в .bak) и повторите проверку.')


def main():
    say('Диагностика NVENC — ' + __import__('time').strftime('%d.%m.%Y %H:%M'))
    say('')
    rc, out = run(['nvidia-smi', '--query-gpu=driver_version,name', '--format=csv,noheader'], timeout=30)
    say('nvidia-smi: ' + (out.strip() if rc == 0 else 'не удалось запустить (проверьте C:\\Windows\\System32\\nvidia-smi.exe)'))
    say('')
    ffs = candidates()
    if not ffs:
        say('ffmpeg.exe не найден ни в PATH, ни в настройках, ни рядом со скриптом.')
    dll_inventory(ffs)
    all_res = []
    for ff in ffs:
        try:
            all_res.append((ff, test_ff(ff)))
        except Exception as e:
            say('Сбой при проверке ' + ff + ': ' + str(e))
    if all_res:
        verdict(all_res)
    try:
        REPORT.write_text('\n'.join(L), encoding='utf-8')
    except Exception as e:
        print('Не удалось записать отчёт:', e)
        return
    try:
        if os.name == 'nt':
            os.startfile(str(REPORT))
        else:
            print('Отчёт:', REPORT)
    except Exception:
        pass
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        messagebox.showinfo('Диагностика NVENC',
                            'Готово. Отчёт открыт:\n' + str(REPORT) +
                            '\n\nПришлите этот файл — по нему видно точную причину.')
        r.destroy()
    except Exception:
        pass


if __name__ == '__main__':
    main()
