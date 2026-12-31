# -*- coding: utf-8 -*-
"""
VideoShrink Suite — замена оригиналов перекодированными файлами.

Правила безопасности:
* заменяются только пары «оригинал -> сжатый» со статусом 'done' в state.json;
* перед заменой проверяется существование обоих файлов и совпадение длительности
  (допуск 0.5 с или 1%, как при приёмке после кодирования);
* оригинал НЕ удаляется, а перемещается в <output>/_video_shrink/originals_backup/
  с сохранением структуры папок — замену всегда можно откатить;
* на место оригинала перемещается сжатый MP4 (mtime наследуется от оригинала).
"""
import os
import shutil
from pathlib import Path

from .common import norm, human
from .core import probe_file, parse_probe, load_state, save_state


def collect_replaceable(out_root, tools):
    """Пары, готовые к замене. Возвращает list[dict]."""
    ffprobe = tools[1]
    state = load_state(out_root)
    out = []
    for key, rec in state.get('files', {}).items():
        if rec.get('status') != 'done':
            continue
        src = key
        dst = rec.get('out', '')
        if not dst or not os.path.exists(dst) or not os.path.exists(src):
            continue
        out.append(dict(src=src, out=dst, src_size=rec.get('src_size') or 0,
                        out_size=rec.get('out_size') or 0))
    out.sort(key=lambda x: -x['src_size'])
    return out


def backup_root(out_root):
    return Path(out_root) / '_video_shrink' / 'originals_backup'


def _backup_path(out_root, src):
    """<backup>/<диск>/<путь> — структура сохраняется."""
    drive, rest = os.path.splitdrive(str(src))
    label = (drive.replace(':', '').strip('\\/:') or 'disk') or 'disk'
    rel = rest.strip('\\/')
    parts = [p for p in rel.replace('/', '\\').split('\\') if p]
    return backup_root(out_root).joinpath(label, *parts)


def verify_pair(rec, tools):
    """Проверка пары перед заменой. Возвращает (ok, причина)."""
    ffprobe = tools[1]
    src, dst = rec['src'], rec['out']
    if norm(dst) == norm(src):
        return False, 'сжатый файл уже лежит на месте оригинала'
    try:
        a = parse_probe(probe_file(ffprobe, src), src)
        b = parse_probe(probe_file(ffprobe, dst), dst)
    except Exception as e:
        return False, f'не удалось прочитать метаданные: {e}'
    if a is None or b is None:
        return False, 'нет видеопотока в одном из файлов'
    da, db = a['dur'] or 0, b['dur'] or 0
    if da and db and abs(da - db) > max(0.5, da * 0.01):
        return False, f'длительности не совпадают: {da:.1f} c против {db:.1f} c'
    return True, ''


def replace_originals(records, out_root, tools, cancel, msg, verifier=None):
    """
    Замена. records — список dict со строками collect_replaceable()
    (+ опционально 'verify': True/False от предварительной проверки в UI).
    Возвращает dict-сводку.
    """
    state = load_state(out_root)
    n_ok = n_skip = n_err = 0
    saved_total = 0
    for rec in records:
        if cancel.is_set():
            msg('log', 'Замена остановлена пользователем.')
            break
        src, dst = rec['src'], rec['out']
        name = os.path.basename(src)
        key = norm(src)
        try:
            if verifier is not None and not verifier(rec):
                n_skip += 1
                msg('log', f'⊘ пропущено (снята отметка): {name}')
                continue
            ok, why = verify_pair(rec, tools)
            if not ok:
                n_err += 1
                msg('log', f'✗ {name}: {why}')
                continue
            bpath = _backup_path(out_root, src)
            if norm(str(bpath)) == norm(src):
                n_err += 1
                msg('log', f'✗ {name}: подозрительный путь резервной копии, пропуск')
                continue
            bpath.parent.mkdir(parents=True, exist_ok=True)
            # 0. сохранить дату изменения оригинала (после перемещения её уже не получить)
            try:
                mtime = os.path.getmtime(src)
            except OSError:
                mtime = None
            # 1. оригинал -> резервная копия
            shutil.move(src, str(bpath))
            # 2. сжатый файл -> на место оригинала (имя <stem>.mp4)
            final = Path(src).with_suffix('.mp4')
            if final.exists() and norm(str(final)) != norm(dst):
                # на месте оригинала уже есть другой mp4 — не перезаписывать вслепую
                stem, ext = os.path.splitext(final.name)
                n = 1
                while final.exists():
                    final = final.with_name(f'{stem}_{n}.mp4')
                    n += 1
            shutil.move(dst, str(final))
            if mtime:
                try:
                    os.utime(final, (mtime, mtime))
                except OSError:
                    pass
            # 3. обновить state.json
            srec = state['files'].get(key)
            if srec is not None:
                srec['status'] = 'replaced'
                srec['out'] = str(final)
                srec['backup'] = str(bpath)
                srec['replaced_ts'] = srec.get('ts', '')
            save_state(out_root, state)
            n_ok += 1
            saved_total += (rec.get('src_size')
                            or (os.path.getsize(bpath) if os.path.exists(bpath) else 0))
            msg('replaced', n_ok, name, str(bpath))
            msg('log', f'✓ {name}: заменён, оригинал в резерве: {bpath}')
        except Exception as e:
            n_err += 1
            msg('log', f'✗ {name}: {str(e)[:300]}')
    msg('replace_done', n_ok, n_err, n_skip, saved_total)
    return dict(ok=n_ok, err=n_err, skip=n_skip, saved=saved_total)


def fix_creation_dates(out_root, tools, cancel, msg):
    """Проставляет «Дату создания» сжатым файлам по дате съёмки из метаданных
    (для файлов, сжатых до появления этой функции). Обрабатывает записи state.json
    со статусами done/replaced. Возвращает (исправлено, пропущено, ошибок)."""
    from .common import set_win_creation_time, metadata_creation_epoch
    state = load_state(out_root)
    fixed = skipped = errors = 0
    for key, rec in state.get('files', {}).items():
        if cancel.is_set():
            break
        if rec.get('status') not in ('done', 'replaced'):
            continue
        out = rec.get('out', '')
        if not out or not os.path.exists(out):
            skipped += 1
            continue
        try:
            ct = metadata_creation_epoch(out, tools)
            if ct is None and rec.get('backup') and os.path.exists(rec['backup']):
                ct = metadata_creation_epoch(rec['backup'], tools)
            if ct is None:
                skipped += 1
                msg('log', f'⊘ нет даты в метаданных: {os.path.basename(out)}')
                continue
            if set_win_creation_time(out, ct):
                fixed += 1
                msg('log', f'✓ дата создания установлена: {os.path.basename(out)}')
            else:
                skipped += 1
        except Exception as e:
            errors += 1
            msg('log', f'✗ {os.path.basename(out)}: {str(e)[:200]}')
    return fixed, skipped, errors
