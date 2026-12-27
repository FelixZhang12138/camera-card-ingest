"""初筛后的备份：把卡上的照片复制到备份盘，再从卡和硬盘各重读一遍比对 MD5。

只读卡；备份盘只新增文件。留下的 → 照片/<年>/<日期>/，没留下的 → _初筛未保留/<日期>/，视频 → 视频/<年>/<日期>/。
账本（state/backup-<盘>.json，每块备份盘一份）记着每个文件到了哪一步，中断后接着来。只用标准库。
"""
import csv
import ctypes
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
PHOTO_EXT = {'.jpg', '.jpeg', '.hif', '.heif', '.heic', '.arw', '.cr2', '.cr3', '.nef', '.nrw', '.raf', '.orf',
             '.rw2', '.pef', '.srw', '.dng'}
VIDEO_EXT = {'.mp4', '.mov', '.mts', '.m2ts', '.avi', '.mxf'}
KEEP_DIR, REST_DIR, VIDEO_DIR, LOG_DIR = '照片', '_初筛未保留', '视频', '_导入记录'
CHUNK = 4 << 20


def _read(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path, obj):
    with open(path + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(path + '.tmp', path)


# ---------------------------------------------------------------- 不经过缓存的读写

if sys.platform == 'darwin':
    import fcntl
    _libc = ctypes.CDLL(None, use_errno=True)
    _libc.mmap.restype = ctypes.c_void_p
    _libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
    _libc.msync.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    _libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]

    def _uncached(f, evict=False):
        """F_NOCACHE 只管以后的读写；已经在内存里的要先用 msync(MS_INVALIDATE) 清掉，否则重读读到的是内存。"""
        fd = f.fileno()
        size = os.fstat(fd).st_size
        if evict and size:
            a = _libc.mmap(None, size, 1, 1, fd, 0)
            if a not in (None, ctypes.c_void_p(-1).value):
                _libc.msync(a, size, 2)
                _libc.munmap(a, size)
        fcntl.fcntl(fd, 48, 1)      # F_NOCACHE

    def _flush(f):
        try:
            fcntl.fcntl(f.fileno(), 51)     # F_FULLFSYNC
        except OSError:
            os.fsync(f.fileno())
else:
    def _uncached(f, evict=False):
        pass

    def _flush(f):
        os.fsync(f.fileno())


def md5(path, tick=None):
    h = hashlib.md5()
    with open(path, 'rb', buffering=0) as f:
        _uncached(f, evict=True)
        while True:
            b = f.read(CHUNK)
            if not b:
                return h.hexdigest()
            h.update(b)
            if tick:
                tick(len(b))


def _copy(src, dst, st, tick):
    """写 .partial，落盘后再改名。返回复制时算出的 MD5。"""
    h, part = hashlib.md5(), dst + '.partial'
    with open(src, 'rb', buffering=0) as i, open(part, 'wb', buffering=0) as o:
        _uncached(i)
        _uncached(o)
        while True:
            b = i.read(CHUNK)
            if not b:
                break
            h.update(b)
            m = memoryview(b)
            while m:
                m = m[o.write(m):]
            tick(len(b))
        _flush(o)
    os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.rename(part, dst)
    return h.hexdigest()


# ---------------------------------------------------------------- 计划

def _imported(archive):
    """以前的导入记录：(文件名, 大小) → 备份盘里的位置。用来认出早就备份过的照片，日期文件夹不同也认得。"""
    out = {}
    for p in glob.glob(os.path.join(glob.escape(os.path.join(archive, LOG_DIR)), '*', '校验结果.csv')):
        try:
            with open(p, encoding='utf-8-sig', newline='') as f:
                for r in csv.DictReader(f):
                    rel = (r.get('Dst') or '').replace('\\', '/').split('相机原片/', 1)[-1]
                    if r.get('Result') == '一致' and rel:
                        out.setdefault((os.path.basename(rel).lower(), int(r['Size'])), []).append(rel)
        except (OSError, ValueError, KeyError):
            continue
    return out


identity = os.path.abspath      # 认盘用；cull.py 会换成带卷 UUID 的


def _ledger_path(state, archive):
    return os.path.join(state, 'backup-%s.json' % hashlib.md5(identity(archive).encode('utf-8')).hexdigest()[:10])


def _ledger(state, archive):
    """这张卡在这块备份盘上的账本。每块盘各记各的：在甲盘校验过，不等于乙盘也有。
    以前只有一份 backup.json，没记是哪块盘：盘上的导入记录里也写着「一致」的才算这块盘的。"""
    p = _ledger_path(state, archive)
    if os.path.exists(p):
        return _read(p, {})
    legacy = _read(os.path.join(state, 'backup.json'), {})
    old = _imported(archive) if legacy else {}
    return {k: e for k, e in legacy.items()
            if e['state'] == 'ok' and e['dst'] in old.get((os.path.basename(e['dst']).lower(), e['stamp'][0]), [])}


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return -1


def _stamp(st):
    return [st.st_size, round(st.st_mtime, 2)]


def plan(root, state, archive, index, picks, kind='keep'):
    """kind='keep' 留下的；'rest' 看过但没留下的，以及读不出预览、网页里看不到的。不动任何文件。
    返回 {'days': {日期: [镜头…]}, 'unseen': {日期: 组数}}，镜头 = {'id','date','error','files':[{rel,size,stamp,state,…}]}"""
    led = _ledger(state, archive)
    old = _imported(archive)
    kept, seen = picks.get('shots', {}), set()
    unseen = {}
    for g in index.get('groups', []):
        if picks.get('groups', {}).get(g['id']):
            seen.update(g['shots'])
        elif not any(i in kept for i in g['shots']):
            unseen[g['date']] = unseen.get(g['date'], 0) + 1
    days = {}
    for s in index.get('shots', []):
        k = s['id']
        if (k in kept) != (kind == 'keep') or (kind == 'rest' and k not in seen and 'error' not in s):
            continue
        files = _files(root, archive, led, old, [(r, {}) for r in s.get('files') or [s['rel']]], kind)
        date = s.get('date') or ''
        if not DATE_RE.match(date):
            date = dt.datetime.fromtimestamp(s.get('mtime') or 0).strftime('%Y-%m-%d')
        days.setdefault(date, []).append({'id': k, 'date': date, 'name': s['name'], 'error': 'error' in s, 'files': files})
    return {'root': root, 'state': state, 'archive': archive, 'kind': kind, 'days': dict(sorted(days.items())), 'unseen': unseen}


def plan_videos(root, state, archive, clips):
    """clips = [{'id','date','name','files':[(卡上位置, {'stem':C0001,'sub':'代理'或''})…]}]，第一个文件是视频本身。"""
    led, old = _ledger(state, archive), _imported(archive)
    days = {}
    for c in clips:
        days.setdefault(c['date'], []).append(dict(c, error=False, files=_files(root, archive, led, old, c['files'], 'video')))
    return {'root': root, 'state': state, 'archive': archive, 'kind': 'video', 'days': dict(sorted(days.items())), 'unseen': {}}


def _folder(f, path):
    """这个文件所属的日期文件夹（代理多放了一层）。"""
    d = os.path.dirname(path)
    return d[:-len(f['sub']) - 1] if f.get('sub') and d.endswith('/' + f['sub']) else d


def _files(root, archive, led, old, items, kind):
    """一个镜头的每个文件：new 没备份；copied 复制了没校验；ok 校验过；had 以前导入过；missing 卡上没有了。"""
    files = []
    for rel, extra in items:
        try:
            st = os.stat(os.path.join(root, rel))
        except OSError:
            files.append(dict(extra, rel=rel, size=0, state='missing'))
            continue
        f = dict(extra, rel=rel, size=st.st_size, stamp=_stamp(st), mtime=st.st_mtime, state='new')
        e = led.get(rel)
        if e and e['stamp'] == f['stamp'] and (kind == 'rest' or e['kind'] == kind) \
                and _size(os.path.join(archive, e['dst'])) == st.st_size:
            f.update(state=e['state'], dst=e['dst'], md5=e['md5'], transferred=e.get('transferred'))
        files.append(f)
    # 以前导入过：整个镜头（RAW + JPG，视频 + XML + 代理）都在同一个文件夹里才算
    if files and all(f['state'] == 'new' for f in files):
        top = {'keep': KEEP_DIR + '/', 'video': VIDEO_DIR + '/', 'rest': ''}[kind]
        spots = [{_folder(f, r): r for r in old.get((os.path.basename(f['rel']).lower(), f['size']), []) if r.startswith(top)}
                 for f in files]
        for d in sorted(set(spots[0]).intersection(*spots[1:])):
            if all(_size(os.path.join(archive, x[d])) == f['size'] for x, f in zip(spots, files)):
                for x, f in zip(spots, files):
                    f.update(state='had', dst=x[d])
                break
    return files


def summary(p):
    out = []
    for d in sorted(set(p['days']) | set(p['unseen'])):
        fs = [f for s in p['days'].get(d, []) for f in s['files']]
        n = lambda *st: sum(1 for f in fs if f['state'] in st)
        out.append({'date': d, 'shots': len(p['days'].get(d, [])), 'files': len(fs), 'ok': n('ok'), 'had': n('had'),
                    'todo': n('new', 'copied'), 'missing': n('missing'), 'unseen': p['unseen'].get(d, 0),
                    'moved': all(f.get('transferred') for f in fs if f['state'] == 'ok'),
                    'bytes': sum(f['size'] for f in fs if f['state'] == 'new')})
    return out


def card_status(root, state, archive):
    """整张卡：校验过的、以前导入过的、还没备份的照片和视频。只有照片全部校验过、也没有漏掉的视频，才能说可以格式化。"""
    led, old = (_ledger(state, archive), _imported(archive)) if archive else ({}, {})
    r = {'photos': 0, 'ok': 0, 'had': 0, 'left': 0, 'videos': 0, 'videosLeft': 0}
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith('.') and x not in ('SUB', 'THMBNL')]
        for fn in files:
            ext = os.path.splitext(fn)[1].lower()
            if fn.startswith('.') or ext not in PHOTO_EXT | VIDEO_EXT:
                continue
            p = os.path.join(d, fn)
            st = os.stat(p)
            e = led.get(os.path.relpath(p, root).replace(os.sep, '/'))
            had = bool(archive) and any(_size(os.path.join(archive, x)) == st.st_size for x in old.get((fn.lower(), st.st_size), []))
            ok = bool(e and archive) and e['state'] == 'ok' and e['stamp'] == _stamp(st) \
                and _size(os.path.join(archive, e['dst'])) == st.st_size
            if ext in VIDEO_EXT:
                r['videos'] += 1
                r['videosLeft'] += not (ok or had)
                continue
            r['photos'] += 1
            if ok:
                r['ok'] += 1
            elif had:
                r['had'] += 1
            else:
                r['left'] += 1
    r['safe'] = r['photos'] > 0 and r['ok'] == r['photos'] and not r['videosLeft']
    return r


# ---------------------------------------------------------------- 执行

def _split(f):
    """C0001M01.XML → ('C0001', 'M01.XML')：编号加在中间，视频和它的 XML、代理才对得上。"""
    base = os.path.basename(f['rel'])
    stem = f.get('stem') or os.path.splitext(base)[0]
    return stem, base[len(stem):]


def _choose(root, archive, folder, files, half=()):
    """整个镜头用同一个编号（RAW 和 JPG 不拆开）。已存在且内容相同 = 已有；内容不同 → 下一个编号。"""
    n = 0
    for f in half:      # 同伴已经用了 _1、_2 就跟着用
        a, z = _split(f)
        b = os.path.basename(f['dst'])
        n = max(n, int(b[len(a):len(b) - len(z)].lstrip('_') or 0))
    while True:
        out = []
        for f in files:
            stem, tail = _split(f)
            dst = os.path.join(folder, f.get('sub') or '', stem + ('_%d' % n if n else '') + tail)
            if os.path.exists(dst):
                if _size(dst) != f['size'] or md5(dst) != md5(os.path.join(root, f['rel'])):
                    break
                out.append((dst, True))
            else:
                out.append((dst, False))
        else:
            return out
        n += 1


def run(p, days=None, label='', progress=None, note=''):
    """执行计划里选中的日期。返回 {'copied','ok','bad':[…],'record','shots':[已经全部校验过的镜头…]}。"""
    root, archive, kind = p['root'], p['archive'], p['kind']
    lpath = _ledger_path(p['state'], archive)
    led = _ledger(p['state'], archive)
    base = os.path.join(archive, {'keep': KEEP_DIR, 'rest': REST_DIR, 'video': VIDEO_DIR}[kind])
    shots = [s for d, ss in p['days'].items() if days is None or d in days for s in ss]
    work = [s for s in shots if any(f['state'] != 'ok' for f in s['files'])]
    todo = [f for s in work for f in s['files'] if f['state'] in ('new', 'copied', 'had')]
    copy_bytes = sum(f['size'] for f in todo if f['state'] == 'new')
    check_bytes = 2 * sum(f['size'] for f in todo)
    if copy_bytes and copy_bytes + (1 << 30) > shutil.disk_usage(archive).free:
        raise OSError('备份盘空间不够：需要 %.1f GB' % (copy_bytes / 1e9))
    prog = {'phase': 'copy', 'done': 0, 'total': copy_bytes + check_bytes, 'n': 0, 'files': len(todo), 'name': ''}

    def tick(n):
        prog['done'] += n
        if progress:
            progress(dict(prog))

    def lost(ex):
        if not os.path.isdir(os.path.join(archive, KEEP_DIR)):
            raise OSError('备份盘断开了。接好后再点一次，会接着做') from ex
        if not os.path.isdir(root):
            raise OSError('存储卡断开了。插好后再点一次，会接着做') from ex
        if getattr(ex, 'errno', None) in (28, 30):
            raise ex

    awake = None
    if sys.platform == 'darwin':
        try:
            awake = subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())])
        except OSError:
            pass
    bad, rows, copied = [], [], 0
    copy_s = check_s = disk_s = disk_b = 0
    try:
        while work:
            again, t0 = [], time.time()
            prog.update(phase='copy', n=0)
            for s in work:
                for f in s['files']:
                    if f['state'] == 'missing':
                        bad.append({'rel': f['rel'], 'why': '卡上找不到了'})
                if not any(f['state'] == 'new' for f in s['files']):
                    continue
                folder = os.path.join(base, *([s['date'][:4]] if kind != 'rest' else []), s['date'])
                rel_folder = os.path.relpath(folder, archive).replace(os.sep, '/')
                new = [f for f in s['files'] if f['state'] == 'new']
                half = [f for f in s['files'] if f['state'] in ('copied', 'ok') and _folder(f, f['dst']) == rel_folder]   # 上次只复制了一半的
                try:
                    os.makedirs(folder, exist_ok=True)
                    for f, (dst, there) in zip(new, _choose(root, archive, folder, new, half)):
                        prog.update(n=prog['n'] + 1, name=os.path.basename(f['rel']))
                        src = os.path.join(root, f['rel'])
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        if there:
                            f.update(state='had')
                            tick(f['size'])
                        else:
                            f['md5'] = _copy(src, dst, os.stat(src), tick)
                            f.update(state='copied')
                            copied += 1
                        f['dst'] = os.path.relpath(dst, archive).replace(os.sep, '/')
                        if f['state'] == 'copied':
                            led[f['rel']] = {'stamp': f['stamp'], 'dst': f['dst'], 'md5': f['md5'], 'state': 'copied', 'kind': kind}
                            _write(lpath, led)
                except OSError as ex:
                    lost(ex)
                    bad.append({'rel': new[0]['rel'], 'why': '复制失败：%s' % ex})
            t1 = time.time()
            prog.update(phase='check', n=0)
            for s in work:
                for f in s['files']:
                    if f['state'] not in ('copied', 'had'):
                        continue
                    src, dst = os.path.join(root, f['rel']), os.path.join(archive, f['dst'])
                    prog.update(n=prog['n'] + 1, name=os.path.basename(f['rel']))
                    try:
                        a = md5(src, tick)
                        t = time.time()
                        b = md5(dst, tick)
                        disk_s, disk_b = disk_s + time.time() - t, disk_b + f['size']
                    except OSError as ex:
                        lost(ex)
                        bad.append({'rel': f['rel'], 'why': '重读失败：%s' % ex})
                        continue
                    same = a == b and f.get('md5', a) == a
                    if not same and f['state'] == 'had' and f.get('sure') is None:
                        again.append(s)     # 同名同大小，其实是另一个文件（相机编号转了一圈）：当新的另存一份
                        break
                    rows.append([s['date'], f, a, b, same])
                    if same:
                        f.update(state_was=f['state'], state='ok', md5=a)
                        led[f['rel']] = {'stamp': f['stamp'], 'dst': f['dst'], 'md5': a, 'state': 'ok', 'kind': kind,
                                         'at': dt.datetime.now().isoformat(timespec='seconds')}
                    else:
                        bad.append({'rel': f['rel'], 'why': '和卡上的不一致'})
                        if f['state'] == 'copied':      # 这次自己写坏的半成品才删，早就在盘上的绝不动
                            os.remove(dst)
                        f['state_was'], f['state'] = f['state'], 'bad'
                        led.pop(f['rel'], None)
                    _write(lpath, led)
            t2 = time.time()
            copy_s, check_s = copy_s + t1 - t0, check_s + t2 - t1
            for s in again:
                for f in s['files']:
                    if f['state'] != 'missing':
                        if f['state'] == 'ok':
                            rows[:] = [r for r in rows if r[1] is not f]
                            led.pop(f['rel'], None)
                        f['state'] = 'new'
                        f['sure'] = True
                        prog['total'] += 3 * f['size']
                        for k in ('dst', 'md5', 'state_was'):
                            f.pop(k, None)
            work = again
        rec = None
        if rows or bad:
            rec = _record(p, label, rows, bad, shots, note, copy_s, check_s, disk_b / 1e6 / disk_s if disk_s else 0)
    finally:
        if awake:
            awake.terminate()
            awake.wait()
    return {'copied': copied, 'ok': sum(1 for r in rows if r[4]), 'bad': bad, 'record': rec,
            'shots': [s for s in shots if s['files'] and all(f['state'] == 'ok' for f in s['files'])]}


def mark_transferred(state, archive, rels):
    path = _ledger_path(state, archive)
    led = _ledger(state, archive)
    for r in rels:
        if r in led:
            led[r]['transferred'] = True
    _write(path, led)


def _record(p, label, rows, bad, shots, note, copy_s, check_s, speed):
    """和以前手动导入的记录同一格式；路径沿用 E:\\相机原片\\，reverify.py 能直接复核。"""
    vol = os.path.basename(p['root'].rstrip(os.sep)) or '卡'
    clean = lambda x: re.sub(r'[\\/:*?"<>|\s]+', '_', x).strip('_.')[:40]
    name = '_'.join(x for x in (dt.datetime.now().strftime('%Y-%m-%d_%H%M'), 'Mac' if sys.platform == 'darwin' else 'PC',
                                clean(vol), {'rest': '初筛未保留', 'video': '视频'}.get(p['kind']) or clean(label)) if x)
    out, n = os.path.join(p['archive'], LOG_DIR, name), 1
    while os.path.exists(out + ('_%d' % n if n > 1 else '')):
        n += 1
    out += '_%d' % n if n > 1 else ''
    os.makedirs(out)
    head = ['Kind', 'Date', 'Src', 'Dst', 'Size', 'Status']
    line = lambda d, f: ['video' if p['kind'] == 'video' else 'photo', d, 'SD卡/' + f['rel'], 'E:\\相机原片\\' + f['dst'].replace('/', '\\'), f['size'],
                         '已存在' if f.get('state_was') == 'had' else '已复制']
    for fn, h, rs in (('计划清单.csv', head, [line(d, f) for d, f, *_ in rows]),
                      ('校验结果.csv', head + ['SrcMD5', 'DstMD5', 'Result'],
                       [line(d, f) + [a, b, '一致' if ok else '不一致'] for d, f, a, b, ok in rows])):
        with open(os.path.join(out, fn), 'w', newline='', encoding='utf-8-sig') as fh:
            w = csv.writer(fh, quoting=csv.QUOTE_ALL)
            w.writerow(h)
            w.writerows(rs)
    good = sum(1 for r in rows if r[4])
    text = ['导入：' + os.path.basename(out), '来源：SD 卡 %s（选片台）' % vol,
            '目标：E:\\相机原片' + ('\\_初筛未保留（不进选片台）' if p['kind'] == 'rest' else ''),
            '文件：%d 个，%.1f GB（%s）' % (len(rows), sum(r[1]['size'] for r in rows) / 1e9,
                                       {'rest': '初筛没留下的', 'video': '视频，连同 XML 和代理'}.get(p['kind'], '初筛留下的')),
            '日期：%s' % '、'.join(sorted({r[0] for r in rows}))] + ([note] if note else []) + [
            '复制 %.1f 分钟，校验 %.1f 分钟（清掉缓存后从硬盘和卡各重读一遍，硬盘 %.0f MB/s）' % (copy_s / 60, check_s / 60, speed),
            '校验一致：%d    有问题：%d' % (good, len(bad))] + ['  %s：%s' % (b['rel'], b['why']) for b in bad]
    with open(os.path.join(out, '导入摘要.txt'), 'w', encoding='utf-8-sig') as fh:
        fh.write('\n'.join(text) + '\n')
    return out
