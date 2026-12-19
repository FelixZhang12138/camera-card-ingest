#!/usr/bin/env python3
"""photo-cull: 本地批量选片工具（照片 + 视频）。

  python cull.py scan    <照片根目录>     扫描：缩略图、清晰度、曝光、连拍/相似分组（增量，可重复运行）
  python cull.py vscan   <视频根目录>     扫描视频：时长、分辨率、封面、悬停预览帧（需要 ffmpeg/ffprobe）
  python cull.py serve   <照片根目录> [--videos <视频根目录>]   打开本地选片网页（只需 Python 标准库）
  python cull.py apply   <照片根目录> [--fine] [--dest <目录>]  初筛（或 --fine：精选）的照片复制到待修图/<分类>/
  python cull.py vexport <视频根目录> [--dest <目录>]          精筛选中的视频复制出来剪辑
  python cull.py vapply  <视频根目录>     把粗筛标记为"删除"的视频移动到 _待删除/（不真正删除）
  python cull.py menu                     Mac 上的菜单（选片台.command 调用）

两轮筛选：照片 = 初筛（要保留的）→ 精选（要修的）；视频 = 粗筛（保留/删除）→ 精筛（要剪的）。
原片永远只读：scan/serve/apply/vexport 不修改、不移动任何原片。
选片记录：Windows 上在 <根目录>/_选片、_视频总览；macOS 上一律写在 ~/Pictures/选片台/状态/ 里，
不写归档盘（NTFS 在 Mac 上只读）也不写 SD 卡；第一次会沿用盘上已有的记录和缓存。
scan 依赖 Pillow + numpy；vscan 的预览帧需要 Pillow；其余只依赖标准库。
"""
import argparse
import concurrent.futures as cf
import csv
import functools
import datetime as dt
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

JPG_EXT = {'.jpg', '.jpeg'}
HEIF_EXT = {'.hif', '.heif', '.heic'}
RAW_EXT = {'.arw', '.cr2', '.cr3', '.nef', '.nrw', '.raf', '.orf', '.rw2', '.pef', '.srw', '.dng'}
VIDEO_EXT = {'.mp4', '.mov', '.mts', '.m2ts', '.avi', '.mxf'}
SKIP_DIRS = {'_选片', '_视频总览', '_待修图', '_待删除', '_导入记录', '_工具', '代理'}
VSKIP_DIRS = SKIP_DIRS | {'SUB', 'THMBNL', 'MISC'}   # Sony 卡上的代理和封面不算视频
CATEGORIES = ['人像', '风景', '静物', '未分类']
WORK = '_选片'
ANALYSIS_VERSION = 3  # 改了分析方法就加 1，旧缓存自动作废
VWORK = '_视频总览'
SPRITE_FRAMES = 10    # 视频悬停预览：每段取几帧
HERE = os.path.dirname(os.path.abspath(__file__))
IS_MAC = sys.platform == 'darwin'
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
DJI_RE = re.compile(r'^DJI_(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})', re.I)


def _find_archive():
    """归档根目录（下面有 照片/ 视频/）：工具放在 <归档>/_工具/cull/ 时就是上两级；
    在 Mac 上从别处运行时，找 /Volumes/*/相机原片。"""
    here = os.path.dirname(os.path.dirname(HERE))
    if os.path.isdir(os.path.join(here, '照片')):
        return here
    if IS_MAC and os.path.isdir('/Volumes'):
        for v in sorted(os.listdir('/Volumes')):
            p = os.path.join('/Volumes', v, '相机原片')
            if os.path.isdir(os.path.join(p, '照片')):
                return p
    return here


ARCHIVE = _find_archive()
DEF_PHOTOS = os.path.join(ARCHIVE, '照片')
DEF_VIDEOS = os.path.join(ARCHIVE, '视频')
MAC_STATE = os.path.expanduser('~/Pictures/选片台/状态')
STATE_OVERRIDE = os.environ.get('CULL_STATE')  # 测试用：所有选片记录写到这个目录下


# ---------------------------------------------------------------- 选片记录放在哪

@functools.lru_cache(maxsize=None)
def _volume_key(root):
    """macOS：/Volumes/<盘>/... → '<盘名> <卷 UUID 前 8 位>/...'。
    SD 卡大多都叫 Untitled，加 UUID 才不会把两张卡的记录混在一起（相机里格式化后 UUID 会变）。"""
    parts = root.split(os.sep)
    if len(parts) > 2 and parts[1] == 'Volumes':
        mount = os.sep.join(parts[:3])
        uid = ''
        try:
            out = subprocess.run(['diskutil', 'info', '-plist', mount], capture_output=True, timeout=20).stdout
            info = plistlib.loads(out) if out else {}
            uid = (info.get('VolumeUUID') or info.get('DiskUUID') or '')[:8]
        except Exception:
            pass
        head = parts[2] + (' ' + uid if uid else '')
        return os.path.join(head, *parts[3:])
    return root.lstrip(os.sep)


@functools.lru_cache(maxsize=None)
def state_dir(root, kind):
    """kind = WORK（照片）或 VWORK（视频）。Windows/Linux：<根目录>/<kind>（和以前一样）；
    macOS：~/Pictures/选片台/状态/<盘名 UUID>/<路径>/<kind>，从不写归档盘或 SD 卡。"""
    root = os.path.abspath(root)
    if STATE_OVERRIDE:
        return os.path.join(STATE_OVERRIDE, root.strip(os.sep).replace(os.sep, '__'), kind)
    if IS_MAC:
        return os.path.join(MAC_STATE, _volume_key(root), kind)
    return os.path.join(root, kind)


def legacy_dir(root, kind):
    return os.path.join(os.path.abspath(root), kind)


def ensure_state(root, kind):
    """建好记录目录；第一次在 Mac 上用某个盘时，把盘上已有的 index/picks/applied 复制过来
    （缓存图不复制，读的时候回退到盘上的 cache/）。"""
    st = state_dir(root, kind)
    os.makedirs(os.path.join(st, 'cache'), exist_ok=True)
    leg = legacy_dir(root, kind)
    if os.path.normcase(st) != os.path.normcase(leg) and not os.path.exists(os.path.join(st, 'index.json')):
        for name in ('index.json', 'picks.json', 'applied.json'):
            src = os.path.join(leg, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(st, name))
                log('沿用盘上已有的 %s' % os.path.join(os.path.basename(leg), name))
    return st


@functools.lru_cache(maxsize=None)
def _legacy_cache_names(root, kind):
    """盘上旧缓存目录的文件名（只列一次：NTFS 在 Mac 上逐个 stat 很慢，而且它不会变）。"""
    try:
        return frozenset(os.listdir(os.path.join(legacy_dir(root, kind), 'cache')))
    except OSError:
        return frozenset()


def cache_file(root, kind, name):
    """先找本机记录目录里的缓存，没有再找盘上的旧缓存。"""
    p = os.path.join(state_dir(root, kind), 'cache', name)
    if os.path.isfile(p):
        return p
    leg = legacy_dir(root, kind)
    if os.path.normcase(leg) != os.path.normcase(state_dir(root, kind)) and name in _legacy_cache_names(root, kind):
        return os.path.join(leg, 'cache', name)
    return None

# 分组阈值（dHash 64 位海明距离）
BURST_SECONDS, BURST_HAM = 2.5, 22      # 连拍 / 包围曝光：时间极近，构图可以有变化
SIMILAR_SECONDS, SIMILAR_HAM = 60.0, 12  # 一分钟内重复构图


def log(*a):
    print(*a, flush=True)


def write_json(path, obj):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def sid(rel):
    return hashlib.sha1(rel.replace('\\', '/').lower().encode('utf-8')).hexdigest()[:12]


# ---------------------------------------------------------------- RAW 内嵌预览

def _tiff_ifds(data):
    """解析 TIFF 结构，返回所有 IFD（dict: tag -> (type, count, value_or_offset_bytes, value_offset)）"""
    if data[:2] == b'II':
        e = '<'
    elif data[:2] == b'MM':
        e = '>'
    else:
        return [], None
    sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 13: 4}
    first = struct.unpack(e + 'I', data[4:8])[0]
    todo, seen, out = [first], set(), []
    while todo:
        off = todo.pop()
        if off in seen or off <= 0 or off + 2 > len(data):
            continue
        seen.add(off)
        n = struct.unpack(e + 'H', data[off:off + 2])[0]
        if n > 1000:
            continue
        tags = {}
        for k in range(n):
            p = off + 2 + 12 * k
            if p + 12 > len(data):
                break
            tag, typ, cnt = struct.unpack(e + 'HHI', data[p:p + 8])
            size = sizes.get(typ, 1) * cnt
            voff = p + 8 if size <= 4 else struct.unpack(e + 'I', data[p + 8:p + 12])[0]
            tags[tag] = (typ, cnt, voff)
        out.append(tags)
        nxt_p = off + 2 + 12 * n
        if nxt_p + 4 <= len(data):
            todo.append(struct.unpack(e + 'I', data[nxt_p:nxt_p + 4])[0])
        for sub in (0x014A, 0x8769):  # SubIFDs, ExifIFD
            if sub in tags:
                typ, cnt, voff = tags[sub]
                for j in range(min(cnt, 8)):
                    q = voff + 4 * j
                    if q + 4 <= len(data):
                        todo.append(struct.unpack(e + 'I', data[q:q + 4])[0])
    return out, e


def _tag_int(data, e, ent):
    typ, cnt, voff = ent
    if typ == 3:
        return struct.unpack(e + 'H', data[voff:voff + 2])[0]
    return struct.unpack(e + 'I', data[voff:voff + 4])[0]


def raw_preview(path):
    """从 TIFF 类 RAW（ARW/NEF/CR2/DNG/PEF…）里取出最大的内嵌 JPEG 预览、TIFF 层方向和拍摄时间。"""
    with open(path, 'rb') as f:
        data = f.read(64 * 1024 * 1024)
    ifds, e = _tiff_ifds(data)
    best, when, orient = None, None, None
    for t in ifds:
        cands = []
        if 0x0201 in t and 0x0202 in t:
            cands.append((_tag_int(data, e, t[0x0201]), _tag_int(data, e, t[0x0202])))
        if t.get(0x0103) and _tag_int(data, e, t[0x0103]) in (6, 7) and 0x0111 in t and 0x0117 in t and t[0x0111][1] == 1:
            cands.append((_tag_int(data, e, t[0x0111]), _tag_int(data, e, t[0x0117])))
        for off, ln in cands:
            if 0 < off and ln > 1000 and off + ln <= len(data) and data[off:off + 2] == b'\xff\xd8':
                if best is None or ln > best[1]:
                    best = (off, ln)
        if 0x9003 in t and when is None:
            typ, cnt, voff = t[0x9003]
            when = data[voff:voff + cnt].split(b'\x00')[0].decode('ascii', 'ignore')
        # 内嵌预览常不带 EXIF orientation，方向记在 TIFF IFD 里（Sony ARW 竖拍 = 8）
        if orient is None and 0x0112 in t:
            o = _tag_int(data, e, t[0x0112])
            if 1 <= o <= 8:
                orient = o
    if best is None:
        if path.lower().endswith('.raf') and data[:8] == b'FUJIFILM':
            off, ln = struct.unpack('>II', data[84:92])
            if data[off:off + 2] == b'\xff\xd8':
                return data[off:off + ln], when, orient
        return None, when, orient
    return data[best[0]:best[0] + best[1]], when, orient


# ---------------------------------------------------------------- 单张分析

def _exif_time(img):
    try:
        ex = img.getexif()
        sub = ex.get_ifd(0x8769)
        s = sub.get(0x9003) or ex.get(0x0132)
        ss = str(sub.get(0x9291) or '').strip()
        if s:
            t = dt.datetime.strptime(str(s).strip()[:19], '%Y:%m:%d %H:%M:%S')
            if ss.isdigit():
                t += dt.timedelta(seconds=int(ss) / (10 ** len(ss)))
            return t
    except Exception:
        pass
    return None


def analyze(job):
    """在子进程里运行：生成缩略图/大图并计算指标。job = (shot_id, src_path, cache_dir, mtime)"""
    shot_id, src, cache_dir, mtime = job
    from PIL import Image, ImageOps
    import numpy as np
    try:
        ext = os.path.splitext(src)[1].lower()
        raw_when = None
        tiff_orient = None
        if ext in RAW_EXT:
            blob, raw_when, tiff_orient = raw_preview(src)
            if blob is None:
                return shot_id, {'error': '无法读取 RAW 内嵌预览'}
            img = Image.open(io.BytesIO(blob))
        else:
            if ext in HEIF_EXT:
                try:
                    import pillow_heif  # noqa
                    pillow_heif.register_heif_opener()
                except ImportError:
                    return shot_id, {'error': 'HEIF 需要 pip install pillow-heif'}
            img = Image.open(src)
        when = _exif_time(img)
        orient = 1
        try:
            orient = int(img.getexif().get(0x0112) or 1)
        except Exception:
            pass
        # RAW 的内嵌 JPEG 预览通常不带 EXIF orientation，方向记在 TIFF IFD 里；此时用 TIFF 方向
        orient_from_tiff = False
        if ext in RAW_EXT and orient == 1 and tiff_orient:
            orient = tiff_orient
            orient_from_tiff = True
        full_size = img.size
        # Sony 等相机的 JPG 是 MPO：文件末尾带一张约 1600px 的预览。只读这一小块，IO 少 20 倍以上。
        use_preview = False
        if getattr(img, 'n_frames', 1) > 1:
            try:
                img.seek(1)
                if min(img.size) >= 900:
                    use_preview = True
                else:
                    img.seek(0)
            except Exception:
                img.seek(0)
        if when is None and raw_when:
            try:
                when = dt.datetime.strptime(raw_when[:19], '%Y:%m:%d %H:%M:%S')
            except ValueError:
                pass
        if when is None:
            when = dt.datetime.fromtimestamp(mtime)
        if use_preview:
            img = img.convert('RGB')
            tr = {2: Image.FLIP_LEFT_RIGHT, 3: Image.ROTATE_180, 4: Image.FLIP_TOP_BOTTOM, 5: Image.TRANSPOSE,
                  6: Image.ROTATE_270, 7: Image.TRANSVERSE, 8: Image.ROTATE_90}.get(orient)
            if tr is not None:
                img = img.transpose(tr)
            if orient in (5, 6, 7, 8):
                full_size = (full_size[1], full_size[0])
        else:
            try:
                img.draft('RGB', (1600, 1600))
            except Exception:
                pass
            if orient_from_tiff:
                tr = {2: Image.FLIP_LEFT_RIGHT, 3: Image.ROTATE_180, 4: Image.FLIP_TOP_BOTTOM, 5: Image.TRANSPOSE,
                      6: Image.ROTATE_270, 7: Image.TRANSVERSE, 8: Image.ROTATE_90}.get(orient)
                if tr is not None:
                    img = img.transpose(tr)
            img = ImageOps.exif_transpose(img).convert('RGB')
            full_size = img.size if ext in RAW_EXT else full_size if orient not in (5, 6, 7, 8) else (full_size[1], full_size[0])
        big = img.copy()
        big.thumbnail((1600, 1600), Image.LANCZOS)
        big.save(os.path.join(cache_dir, shot_id + '_l.jpg'), quality=82)
        small = big.copy()
        small.thumbnail((480, 480), Image.LANCZOS)
        small.save(os.path.join(cache_dir, shot_id + '_s.jpg'), quality=78)

        g = np.asarray(big.convert('L'), dtype=np.float32)
        # 分块清晰度：拉普拉斯方差，取最清晰的几块（浅景深时背景虚不算糊）
        lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
        h, w = lap.shape
        tiles = []
        for r in range(6):
            for c in range(6):
                t = lap[r * h // 6:(r + 1) * h // 6, c * w // 6:(c + 1) * w // 6]
                if t.size:
                    tiles.append(float(t.var()))
        tiles.sort(reverse=True)
        sharp = sum(tiles[:3]) / 3.0
        mean = float(g.mean())
        hi = float((g >= 250).mean())
        lo = float((g <= 5).mean())
        # dHash 64 位
        d = np.asarray(big.convert('L').resize((9, 8), Image.BILINEAR), dtype=np.int16)
        bits = (d[:, 1:] > d[:, :-1]).flatten()
        dh = 0
        for b in bits:
            dh = (dh << 1) | int(b)
        flags = []
        if hi > 0.08:
            flags.append('过曝')
        if mean < 35 and lo > 0.35:
            flags.append('欠曝')
        return shot_id, {
            'time': when.isoformat(timespec='milliseconds'),
            'w': full_size[0], 'h': full_size[1],
            'sharp': round(sharp, 2), 'mean': round(mean, 1), 'hi': round(hi, 4), 'lo': round(lo, 4),
            'dhash': '%016x' % dh, 'flags': flags,
        }
    except Exception as ex:  # 损坏文件：跳过不中断
        return shot_id, {'error': '%s: %s' % (type(ex).__name__, ex)}


# ---------------------------------------------------------------- scan

def collect_shots(root):
    """遍历日期文件夹，把同名 JPG/HEIF + RAW 合并成一个"镜头"。"""
    shots = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.'))
        rel_dir = os.path.relpath(dirpath, root)
        by_base = {}
        for fn in sorted(filenames):
            ext = os.path.splitext(fn)[1].lower()
            if ext in JPG_EXT | HEIF_EXT | RAW_EXT:
                by_base.setdefault(os.path.splitext(fn)[0].lower(), []).append(fn)
        for base, fns in by_base.items():
            jpg = next((f for f in fns if os.path.splitext(f)[1].lower() in JPG_EXT), None)
            heif = next((f for f in fns if os.path.splitext(f)[1].lower() in HEIF_EXT), None)
            raw = next((f for f in fns if os.path.splitext(f)[1].lower() in RAW_EXT), None)
            preview = jpg or heif or raw
            rel = os.path.normpath(os.path.join(rel_dir, preview))
            st = os.stat(os.path.join(root, rel))
            date = os.path.basename(dirpath) if rel_dir != '.' else ''
            shots[sid(rel)] = {
                'id': sid(rel), 'date': date, 'name': preview,
                'rel': rel.replace('\\', '/'),
                'files': [os.path.normpath(os.path.join(rel_dir, f)).replace('\\', '/') for f in fns],
                'raw': os.path.normpath(os.path.join(rel_dir, raw)).replace('\\', '/') if raw else None,
                'size': st.st_size, 'mtime': st.st_mtime,
            }
    return shots


def ham(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count('1')


def build_groups(shots):
    order = sorted((s for s in shots.values() if 'error' not in s and 'time' in s),
                   key=lambda s: (s['date'], s['time'], s['name']))
    groups, cur, prev = [], None, None
    for s in order:
        t = dt.datetime.fromisoformat(s['time'])
        same = False
        if prev is not None and prev['date'] == s['date']:
            gap = abs((t - dt.datetime.fromisoformat(prev['time'])).total_seconds())
            h = ham(prev['dhash'], s['dhash'])
            same = (gap <= BURST_SECONDS and h <= BURST_HAM) or (gap <= SIMILAR_SECONDS and h <= SIMILAR_HAM)
        if not same:
            cur = {'date': s['date'], 'shots': []}
            groups.append(cur)
        cur['shots'].append(s['id'])
        prev = s
    import math
    for g in groups:
        members = [shots[i] for i in g['shots']]
        best = max(m['sharp'] for m in members) or 1.0
        for m in members:
            m['sharp_rel'] = round(m['sharp'] / best, 3)
            m['blurry'] = len(members) > 1 and m['sharp_rel'] < 0.35

        def score(m):
            return math.log(m['sharp'] + 1) - 0.8 * ('过曝' in m['flags']) - 0.8 * ('欠曝' in m['flags'])
        g['suggest'] = max(members, key=score)['id']
        g['id'] = 'g' + g['shots'][0]
    return groups


def _write_index(work, root, shots):
    # 文件夹名不是日期（SD 卡的 100MSDCF / 10051030、旧备份文件夹）时，用拍摄时间的日期
    for s in shots.values():
        if not DATE_RE.match(s.get('date') or '') and s.get('time'):
            s.setdefault('folder', s.get('date'))
            s['date'] = s['time'][:10]
    groups = build_groups(shots)
    dates = {}
    for g in groups:
        d = dates.setdefault(g['date'], {'date': g['date'], 'groups': 0, 'shots': 0})
        d['groups'] += 1
        d['shots'] += len(g['shots'])
    pending = sum(1 for s in shots.values() if 'time' not in s and 'error' not in s)
    write_json(os.path.join(work, 'index.json'), {
        'root': root, 'version': ANALYSIS_VERSION, 'scanned': dt.datetime.now().isoformat(timespec='seconds'), 'pending': pending,
        'shots': sorted(shots.values(), key=lambda s: (s['date'], s.get('time', ''), s['name'])),
        'groups': groups, 'dates': sorted(dates.values(), key=lambda d: d['date']),
        'categories': CATEGORIES,
    })
    return groups, dates, pending


def cmd_scan(root, workers, time_limit=0):
    """time_limit>0：到时间就存好进度退出，再运行一次会接着做。"""
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        sys.exit('找不到照片目录：%s' % root)
    work = ensure_state(root, WORK)
    cache = os.path.join(work, 'cache')
    prev = read_json(os.path.join(work, 'index.json'), {})
    old = {s['id']: s for s in prev.get('shots', [])} if prev.get('version') == ANALYSIS_VERSION else {}
    shots = collect_shots(root)
    jobs = []
    for k, s in shots.items():
        o = old.get(k)
        if o and o.get('size') == s['size'] and o.get('mtime') == s['mtime'] and 'error' not in o and 'time' in o \
                and cache_file(root, WORK, k + '_s.jpg') and cache_file(root, WORK, k + '_l.jpg'):
            s.update({x: o[x] for x in ('time', 'w', 'h', 'sharp', 'mean', 'hi', 'lo', 'dhash', 'flags')})
        else:
            jobs.append((k, os.path.join(root, s['rel']), cache, s['mtime']))
    jobs.sort(key=lambda j: shots[j[0]]['rel'])
    log('共 %d 个镜头，需要分析 %d 个（其余沿用缓存）' % (len(shots), len(jobs)))
    t0, done, last_ck = time.time(), 0, time.time()
    stopped = False
    if jobs:
        ex = cf.ProcessPoolExecutor(max_workers=workers)
        it = iter(jobs)
        running = set()
        try:
            while True:
                while len(running) < workers * 3 and not stopped:
                    j = next(it, None)
                    if j is None:
                        break
                    running.add(ex.submit(analyze, j))
                if not running:
                    break
                fin, running = cf.wait(running, return_when=cf.FIRST_COMPLETED)
                for f in fin:
                    k, res = f.result()
                    shots[k].update(res)
                    done += 1
                    if done % 50 == 0 or done == len(jobs):
                        el = time.time() - t0
                        log('  %d/%d  %.1f 张/秒  剩余约 %d 分钟' % (done, len(jobs), done / el, (len(jobs) - done) / (done / el) / 60))
                if time.time() - last_ck > 60:
                    _write_index(work, root, shots)
                    last_ck = time.time()
                if time_limit and time.time() - t0 > time_limit and not stopped:
                    stopped = True   # 不再提交新任务，等正在跑的做完
        finally:
            ex.shutdown(wait=True)
    groups, dates, pending = _write_index(work, root, shots)
    bad = [s for s in shots.values() if 'error' in s]
    if pending:
        log('本次先到这里：已分析 %d 个，还剩 %d 个。再运行一次 scan 会接着做。' % (done, pending))
    else:
        log('完成：%d 个镜头 → %d 组，%d 个日期，%d 个无法读取' % (len(shots), len(groups), len(dates), len(bad)))
    for s in bad[:20]:
        log('  跳过', s['rel'], s['error'])


# ---------------------------------------------------------------- vscan

def _ffprobe(path):
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams', path],
                             capture_output=True, timeout=60).stdout
        info = json.loads(out or b'{}')
    except Exception:
        return {}
    v = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), {})
    fps = v.get('avg_frame_rate', '0/1')
    try:
        a, b = fps.split('/')
        fps = round(int(a) / int(b), 2) if int(b) else 0
    except ValueError:
        fps = 0
    w, h = v.get('width'), v.get('height')
    rot = 0
    try:
        rot = int((v.get('tags') or {}).get('rotate') or 0)
        for sd in v.get('side_data_list') or []:
            if 'rotation' in sd:
                rot = int(sd['rotation'])
    except (TypeError, ValueError):
        pass
    if rot % 180 and w and h:   # 竖拍
        w, h = h, w
    tags = {k.lower(): str(val) for k, val in (info.get('format', {}).get('tags') or {}).items()}
    return {'duration': float(info.get('format', {}).get('duration') or 0),
            'vw': w, 'vh': h, 'fps': fps, 'codec': v.get('codec_name'),
            '_ctime': tags.get('creation_time', ''), '_tagtext': ' '.join(tags.values()).lower()}


def _clip_cam(fn, xml, tagtext=''):
    up = fn.upper()
    if DJI_RE.match(fn) or 'dji' in tagtext:
        return 'DJI'
    if xml or re.match(r'^C\d{4}', up):
        return 'Sony'
    if up.startswith('MVI_'):
        return 'Canon'
    if up.startswith('GX') or up.startswith('GH'):
        return 'GoPro'
    return '其他'


def _sony_xml(path):
    base = os.path.splitext(path)[0]
    for x in (base + 'M01.XML', base + 'M01.xml'):
        if os.path.isfile(x):
            return x
    return None


def _clip_date(dirpath, fn, xml, ctime, mtime):
    """日期优先级：日期文件夹名 → 大疆文件名里的时间 → Sony XML → 视频里的拍摄时间（UTC 转本地）→ 修改时间。"""
    d = os.path.basename(dirpath)
    if DATE_RE.match(d):
        return d
    m = DJI_RE.match(fn)
    if m:
        return '%s-%s-%s' % m.groups()[:3]
    if xml:
        try:
            with open(xml, encoding='utf-8', errors='ignore') as f:
                mm = re.search(r'<CreationDate value="(\d{4}-\d{2}-\d{2})', f.read(20000))
            if mm:
                return mm.group(1)
        except OSError:
            pass
    if ctime:
        try:
            t = dt.datetime.fromisoformat(ctime.replace('Z', '+00:00'))
            if t.tzinfo:
                t = t.astimezone()
            if t.year > 2000:
                return t.strftime('%Y-%m-%d')
        except ValueError:
            pass
    return dt.datetime.fromtimestamp(mtime).strftime('%Y-%m-%d')


def find_proxy(path):
    """低码率预览文件：Sony 归档后在 代理/<名>S03.MP4，卡上在 PRIVATE/M4ROOT/SUB/；大疆是同名 .LRF。"""
    d, fn = os.path.split(path)
    stem = os.path.splitext(fn)[0]
    for ext in ('.LRF', '.lrf'):
        if os.path.isfile(os.path.join(d, stem + ext)):
            return os.path.join(d, stem + ext)
    for pd in (os.path.join(d, '代理'), os.path.join(os.path.dirname(d), 'SUB')):
        if os.path.isdir(pd):
            for f in sorted(os.listdir(pd)):
                if re.match(re.escape(stem) + r'S\d{2}\.mp4$', f, re.I):
                    return os.path.join(pd, f)
    return None


def _make_sprite(src, duration, out):
    """悬停预览用：均匀取 SPRITE_FRAMES 帧拼成一张横条图（每帧单独快速定位，不解码整段视频）。"""
    try:
        from PIL import Image
    except ImportError:
        return 0
    frames = []
    tmp = out + '.f.jpg'
    for i in range(SPRITE_FRAMES):
        at = max(0.0, (duration or 0) * (i + 0.5) / SPRITE_FRAMES)
        r = subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', '%.2f' % at, '-i', src, '-frames:v', '1',
                            '-vf', 'scale=320:-2', '-q:v', '5', tmp], capture_output=True, timeout=120)
        if r.returncode == 0 and os.path.isfile(tmp):
            try:
                frames.append(Image.open(tmp).convert('RGB'))
            except Exception:
                pass
    if os.path.exists(tmp):
        os.remove(tmp)
    if not frames:
        return 0
    w, h = frames[0].size
    sheet = Image.new('RGB', (w * len(frames), h))
    for i, f in enumerate(frames):
        sheet.paste(f.resize((w, h)), (i * w, 0))
    sheet.save(out, quality=72)
    return len(frames)


def cmd_vscan(root, sprites=True):
    root = os.path.abspath(root)
    if not os.path.isdir(root):
        sys.exit('找不到视频目录：%s' % root)
    work = ensure_state(root, VWORK)
    cache = os.path.join(work, 'cache')
    old = {c['id']: c for c in read_json(os.path.join(work, 'index.json'), {}).get('clips', [])}
    paths = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in VSKIP_DIRS and not d.startswith('.'))
        for fn in sorted(filenames):
            if os.path.splitext(fn)[1].lower() in VIDEO_EXT and not fn.startswith('._'):
                paths.append((dirpath, fn))
    clips, t0, made = [], time.time(), 0
    for n, (dirpath, fn) in enumerate(paths, 1):
        full = os.path.join(dirpath, fn)
        rel = os.path.relpath(full, root).replace('\\', '/')
        st = os.stat(full)
        k = sid(rel)
        xml = _sony_xml(full)
        proxy = find_proxy(full)
        c = {'id': k, 'rel': rel, 'name': fn, 'size': st.st_size, 'mtime': st.st_mtime,
             'proxy': os.path.relpath(proxy, root).replace('\\', '/') if proxy else None}
        o = old.get(k)
        if o and o.get('size') == c['size'] and 'duration' in o and cache_file(root, VWORK, k + '.jpg'):
            c.update({x: o.get(x) for x in ('duration', 'vw', 'vh', 'fps', 'codec', 'date', 'cam', 'sprite')})
            if not c.get('cam'):
                c['cam'] = _clip_cam(fn, xml)
            if not c.get('date'):
                c['date'] = _clip_date(dirpath, fn, xml, '', st.st_mtime)
        else:
            info = _ffprobe(full)
            c.update({x: info.get(x) for x in ('duration', 'vw', 'vh', 'fps', 'codec')})
            c['cam'] = _clip_cam(fn, xml, info.get('_tagtext', ''))
            c['date'] = _clip_date(dirpath, fn, xml, info.get('_ctime', ''), st.st_mtime)
            at = min(2.0, (c.get('duration') or 0) / 3)
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', '%.2f' % at, '-i', proxy or full,
                            '-frames:v', '1', '-vf', 'scale=640:-2', '-q:v', '4', os.path.join(cache, k + '.jpg')],
                           capture_output=True, timeout=120)
            log('  [%d/%d] %s  %s  %s  %.0fs' % (n, len(paths), c['date'], c['cam'], fn, c.get('duration') or 0))
        if sprites and not (c.get('sprite') and cache_file(root, VWORK, k + '_sp.jpg')):
            c['sprite'] = _make_sprite(proxy or full, c.get('duration'), os.path.join(cache, k + '_sp.jpg'))
            made += 1
            if made % 10 == 0:
                log('  预览帧 %d 段（%d/%d）' % (made, n, len(paths)))
        clips.append(c)
        if time.time() - t0 > 60 and n % 20 == 0:   # 中途存一次，断了下次接着做
            write_json(os.path.join(work, 'index.json'), {'root': root, 'clips': clips + [old[x] for x in old if x not in {cc['id'] for cc in clips}],
                                                          'scanned': dt.datetime.now().isoformat(timespec='seconds')})
    clips.sort(key=lambda c: (c.get('date') or '', c['name']))
    write_json(os.path.join(work, 'index.json'), {'root': root, 'clips': clips,
                                                  'scanned': dt.datetime.now().isoformat(timespec='seconds')})
    from collections import Counter
    cams = Counter(c.get('cam') for c in clips)
    log('完成：%d 段视频（%s）' % (len(clips), '，'.join('%s %d' % kv for kv in cams.most_common())))


# ---------------------------------------------------------------- serve

class Handler(BaseHTTPRequestHandler):
    proot = None
    vroot = None
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def _send(self, code, body=b'', ctype='application/json; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store' if ctype.startswith('application/json') else 'max-age=3600')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            try:
                self.wfile.write(body)
            except (ConnectionError, OSError):
                pass

    def _file(self, path, ctype):
        if not path or not os.path.isfile(path):
            return self._send(404, b'not found', 'text/plain')
        size = os.path.getsize(path)
        rng = self.headers.get('Range')
        start, end = 0, size - 1
        if rng and rng.startswith('bytes='):
            a, _, b = rng[6:].partition('-')
            start = int(a) if a else max(0, size - int(b))
            end = int(b) if (a and b) else size - 1
            end = min(end, size - 1)
        length = end - start + 1
        self.send_response(206 if rng else 200)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(length))
        if rng:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.send_header('Cache-Control', 'max-age=3600')
        self.end_headers()
        if self.command == 'HEAD':
            return
        try:
            with open(path, 'rb') as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionError, OSError):
            pass

    def _index(self):
        if not hasattr(Handler, '_idx'):
            Handler._idx = read_json(os.path.join(state_dir(self.proot, WORK), 'index.json'), {}) if self.proot else {}
            Handler._byid = {s['id']: s for s in Handler._idx.get('shots', [])}
            Handler._vidx = read_json(os.path.join(state_dir(self.vroot, VWORK), 'index.json'), {}) if self.vroot else {}
            Handler._vbyid = {c['id']: c for c in Handler._vidx.get('clips', [])}
        return Handler._idx

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        p = unquote(urlparse(self.path).path)
        self._index()
        if p in ('/', '/index.html'):
            with open(os.path.join(HERE, 'review.html'), 'rb') as f:
                return self._send(200, f.read(), 'text/html; charset=utf-8')
        if p == '/api/index':
            return self._send(200, json.dumps(Handler._idx, ensure_ascii=False).encode('utf-8'))
        if p == '/api/vindex':
            return self._send(200, json.dumps(Handler._vidx, ensure_ascii=False).encode('utf-8'))
        if p == '/api/picks':
            return self._send(200, json.dumps(read_json(os.path.join(state_dir(self.proot, WORK), 'picks.json'), {}) if self.proot else {}, ensure_ascii=False).encode('utf-8'))
        if p == '/api/vpicks':
            return self._send(200, json.dumps(read_json(os.path.join(state_dir(self.vroot, VWORK), 'picks.json'), {}) if self.vroot else {}, ensure_ascii=False).encode('utf-8'))
        if p == '/api/info':
            return self._send(200, json.dumps({'photos': self.proot, 'videos': self.vroot, 'mac': IS_MAC,
                                               'photoDest': default_dest('photo-fine', self.proot), 'videoDest': default_dest('video', self.vroot)},
                                              ensure_ascii=False).encode('utf-8'))
        name = os.path.basename(p)
        if p.startswith('/cache/') and self.proot:
            return self._file(cache_file(self.proot, WORK, name), 'image/jpeg')
        if p.startswith('/vcache/') and self.vroot:
            return self._file(cache_file(self.vroot, VWORK, name), 'image/jpeg')
        if p.startswith('/orig/') and self.proot:
            s = Handler._byid.get(name)
            if s and os.path.splitext(s['rel'])[1].lower() in JPG_EXT:
                return self._file(os.path.join(self.proot, s['rel']), 'image/jpeg')
            return self._file(cache_file(self.proot, WORK, name + '_l.jpg'), 'image/jpeg')
        if p.startswith('/video/') and self.vroot:
            c = Handler._vbyid.get(name)
            return self._file(os.path.join(self.vroot, c['rel']) if c else None, 'video/mp4')
        if p.startswith('/vprev/') and self.vroot:   # 悬停播放：有代理（Sony S03 / 大疆 LRF）就用代理，快得多
            c = Handler._vbyid.get(name)
            rel = c and (c.get('proxy') or c['rel'])
            return self._file(os.path.join(self.vroot, rel) if rel else None, 'video/mp4')
        return self._send(404, b'{}')

    def do_POST(self):
        p = urlparse(self.path).path
        n = int(self.headers.get('Content-Length') or 0)
        try:
            data = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            return self._send(400, b'{"ok":false}')
        if p == '/api/picks' and self.proot:
            target = os.path.join(state_dir(self.proot, WORK), 'picks.json')
        elif p == '/api/vpicks' and self.vroot:
            target = os.path.join(state_dir(self.vroot, VWORK), 'picks.json')
        else:
            return self._send(404, b'{}')
        data['saved'] = dt.datetime.now().isoformat(timespec='seconds')
        with Handler.lock:
            write_json(target, data)
        return self._send(200, b'{"ok":true}')


def cmd_serve(root, vroot, port, open_browser=True):
    Handler.proot = os.path.abspath(root) if root else None
    Handler.vroot = os.path.abspath(vroot) if vroot else None
    for r, kind in ((Handler.proot, WORK), (Handler.vroot, VWORK)):
        if r and (os.path.exists(os.path.join(state_dir(r, kind), 'index.json')) or os.path.exists(os.path.join(legacy_dir(r, kind), 'index.json'))):
            ensure_state(r, kind)
    if Handler.vroot and not os.path.exists(os.path.join(state_dir(Handler.vroot, VWORK), 'index.json')):
        Handler.vroot = None
    if Handler.proot and not os.path.exists(os.path.join(state_dir(Handler.proot, WORK), 'index.json')):
        if not Handler.vroot:
            sys.exit('还没有扫描：先运行 python cull.py scan "%s"' % root)
        Handler.proot = None
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(('127.0.0.1', p), Handler)
            port = p
            break
        except OSError:
            continue
    url = 'http://127.0.0.1:%d/' % port
    log('选片网页：%s   （关掉这个窗口就停止；选择会自动保存）' % url)
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------- apply / export

def default_dest(kind, root=None):
    """photo = 初筛复制（以前的 _待修图）；photo-fine = 精选；video = 精筛视频。
    Mac 上放本机：~/Pictures/待修图、~/Movies/待剪辑（归档盘只读，SD 卡迟早要格式化）。"""
    if IS_MAC:
        return os.path.expanduser({'photo': '~/Pictures/待修图/初筛', 'photo-fine': '~/Pictures/待修图',
                                   'video': '~/Movies/待剪辑'}[kind])
    base = os.path.dirname(os.path.abspath(root)) if root else ARCHIVE
    return os.path.join(base, {'photo': '_待修图', 'photo-fine': '_待修图精选', 'video': '_待剪辑'}[kind])


def cmd_apply(root, dest, prefer_raw=True, redo_all=False, fine=False):
    """只复制还没复制过的（记录在 applied.json / applied_fine.json），修完图把目标文件夹清空也不会重复复制。
    fine=False：初筛选中的全部；fine=True：只复制精选（★ 要修的）。"""
    root = os.path.abspath(root)
    work = ensure_state(root, WORK)
    idx = read_json(os.path.join(work, 'index.json'), {})
    picks = read_json(os.path.join(work, 'picks.json'), {})
    applied_path = os.path.join(work, 'applied_fine.json' if fine else 'applied.json')
    applied = {} if redo_all else read_json(applied_path, {})
    byid = {s['id']: s for s in idx.get('shots', [])}
    kept = picks.get('shots', {})
    pool = {k: kept.get(k, '未分类') for k in picks.get('fine', {}) if picks['fine'][k]} if fine else kept
    chosen = {k: v for k, v in pool.items() if k not in applied}
    what = '精选' if fine else '初筛选中的照片'
    if not chosen:
        sys.exit('没有新的%s需要复制（已复制过的 %d 张不会重复复制；要全部重来用 --all）。' % (what, len(applied)))
    dest = os.path.abspath(dest or default_dest('photo-fine' if fine else 'photo', root))
    rows, copied, skipped = [], 0, 0
    for k, cat in sorted(chosen.items(), key=lambda kv: (byid.get(kv[0], {}).get('date', ''), byid.get(kv[0], {}).get('time', ''))):
        s = byid.get(k)
        if not s:
            continue
        cat = cat if cat in CATEGORIES else '未分类'
        srcs = [s['raw']] if (prefer_raw and s.get('raw')) else [s['rel']]
        for rel in srcs:
            src = os.path.join(root, rel)
            if not os.path.isfile(src):
                log('  找不到原片，跳过：%s' % rel)
                continue
            name = '%s_%s' % (s['date'], os.path.basename(rel)) if s['date'] else os.path.basename(rel)
            dst = os.path.join(dest, cat, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
                skipped += 1
            else:
                shutil.copy2(src, dst + '.partial')
                os.replace(dst + '.partial', dst)
                copied += 1
            rows.append([cat, s['date'], s.get('time', ''), rel.replace('/', os.sep), dst])
        applied[k] = {'cat': cat, 'at': dt.datetime.now().isoformat(timespec='seconds')}
        write_json(applied_path, applied)
    os.makedirs(dest, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d_%H%M')
    with open(os.path.join(dest, '%s清单_%s.csv' % ('精选' if fine else '初筛', stamp)), 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['分类', '日期', '拍摄时间', '原片', '复制到'])
        w.writerows(rows)
    by = {}
    for r in rows:
        by[r[0]] = by.get(r[0], 0) + 1
    log('完成：新复制 %d 个，已存在跳过 %d 个 → %s' % (copied, skipped, dest))
    log('  ' + '  '.join('%s %d' % kv for kv in by.items()))
    return dest


def _companions(root, c):
    """一段视频连带的文件：Sony XML。代理不复制（剪辑用原片）。"""
    src = os.path.join(root, c['rel'])
    x = _sony_xml(src)
    return [src] + ([x] if x else [])


def cmd_vexport(root, dest, redo_all=False):
    """把精筛选中的视频复制到 <dest>/<日期>/，原片不动。记录在 vexported.json，不重复复制。"""
    root = os.path.abspath(root)
    work = ensure_state(root, VWORK)
    idx = read_json(os.path.join(work, 'index.json'), {})
    picks = read_json(os.path.join(work, 'picks.json'), {})
    rec_path = os.path.join(work, 'vexported.json')
    done = {} if redo_all else read_json(rec_path, {})
    byid = {c['id']: c for c in idx.get('clips', [])}
    chosen = [k for k, v in picks.get('fine', {}).items() if v and k in byid and k not in done]
    if not chosen:
        sys.exit('没有新的精筛视频需要复制（已复制过的 %d 段不会重复；要全部重来用 --all）。' % len(done))
    dest = os.path.abspath(dest or default_dest('video', root))
    total = sum(byid[k]['size'] for k in chosen)
    log('要复制 %d 段，共 %.1f GB → %s' % (len(chosen), total / 1e9, dest))
    n = 0
    for k in sorted(chosen, key=lambda k: (byid[k].get('date') or '', byid[k]['name'])):
        c = byid[k]
        for src in _companions(root, c):
            if not os.path.isfile(src):
                log('  找不到，跳过：%s' % src)
                continue
            tag = (c.get('cam') or '') + '_' if c.get('cam') in ('DJI', 'Sony') else ''
            dst = os.path.join(dest, c.get('date') or '未知日期', tag + os.path.basename(src))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not (os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src)):
                shutil.copy2(src, dst + '.partial')
                os.replace(dst + '.partial', dst)
        done[k] = {'at': dt.datetime.now().isoformat(timespec='seconds')}
        write_json(rec_path, done)
        n += 1
        log('  [%d/%d] %s %s' % (n, len(chosen), c.get('date'), c['name']))
    log('完成：%d 段 → %s' % (n, dest))
    return dest


def cmd_vapply(root):
    root = os.path.abspath(root)
    if not os.access(root, os.W_OK):
        sys.exit('这个视频目录现在是只读的（Mac 上的 NTFS 盘就是这样），没法把标记删除的视频移走。\n'
                 '粗筛记录已经保存，等在 Windows 上或者盘能写的时候再运行这一步。')
    work = state_dir(root, VWORK)
    idx = read_json(os.path.join(work, 'index.json'), {})
    picks = read_json(os.path.join(work, 'picks.json'), {}).get('clips', {})
    byid = {c['id']: c for c in idx.get('clips', [])}
    trash = os.path.join(root, '_待删除')
    moved = 0
    for k, v in picks.items():
        if v != 'delete' or k not in byid:
            continue
        rel = byid[k]['rel']
        src = os.path.join(root, rel)
        if not os.path.exists(src):
            continue
        companions = _companions(root, byid[k])
        proxy = find_proxy(src)
        if proxy:
            companions.append(proxy)
        for c in companions:
            if os.path.exists(c):
                tgt = os.path.join(trash, os.path.relpath(c, root))
                os.makedirs(os.path.dirname(tgt), exist_ok=True)
                shutil.move(c, tgt)
        moved += 1
    log('已把 %d 段视频（连同 XML/代理）移到 %s ，确认无误后可手动删除该文件夹。' % (moved, trash))


# ---------------------------------------------------------------- Mac 菜单

def _ask(prompt, options):
    for i, (label, _) in enumerate(options, 1):
        print('  [%d] %s' % (i, label))
    while True:
        a = input(prompt).strip()
        if a.isdigit() and 1 <= int(a) <= len(options):
            return options[int(a) - 1][1]
        if a.lower() in ('q', ''):
            sys.exit(0)


def _sources():
    """可选的来源：/Volumes 下的归档盘（相机原片、旧的 635/备份图）、插着的 SD 卡，最后一项手动拖文件夹。"""
    out = []
    vols = sorted(os.listdir('/Volumes')) if os.path.isdir('/Volumes') else []
    for v in vols:
        base = os.path.join('/Volumes', v)
        arc = os.path.join(base, '相机原片')
        if os.path.isdir(os.path.join(arc, '照片')):
            out.append(('归档盘「%s」：相机原片（照片 + 视频）' % v, (os.path.join(arc, '照片'), os.path.join(arc, '视频'))))
        old = os.path.join(base, '635', '备份图')
        if os.path.isdir(old):
            out.append(('归档盘「%s」：旧照片 635/备份图' % v, (old, None)))
        if os.path.isdir(os.path.join(base, 'DCIM')) and not os.path.isdir(arc):
            out.append(('存储卡「%s」（直接读卡，只读）' % v, (base, base)))
    out.append(('其他文件夹（把文件夹拖进这个窗口）', None))
    return out


def cmd_menu():
    print('\n选片台\n')
    action = _ask('要做什么？输入数字回车（直接回车退出）：', [
        ('选片：照片（初筛 → 精选）和视频（粗筛 → 精筛）', 'serve'),
        ('把 ★精选照片 复制到 %s' % default_dest('photo-fine'), 'apply'),
        ('把 ★精筛视频 复制到 %s' % default_dest('video'), 'vexport')])
    print()
    src = _ask('从哪里？', _sources())
    if src is None:
        p = input('把文件夹拖进来，回车：').strip().strip('\'"').replace('\\ ', ' ')
        if not os.path.isdir(p):
            sys.exit('不是文件夹：%s' % p)
        src = (p, p)
    photos, videos = src
    if action == 'serve':
        if photos:
            try:
                import PIL, numpy  # noqa
                print('\n扫描照片（只看新增的；第一次扫一张卡要几分钟）…')
                cmd_scan(photos, max(2, (os.cpu_count() or 2) - 1))
            except ImportError:
                print('没装 Pillow/numpy，跳过照片扫描（用 选片台.command 启动会自动装）。')
        if videos:
            print('\n扫描视频（新视频要取封面和预览帧；第一次可能要十几分钟）…')
            cmd_vscan(videos)
        print()
        cmd_serve(photos, videos, 8765)
    elif action == 'apply':
        d = cmd_apply(photos, None, fine=True)
        if IS_MAC:
            subprocess.run(['open', d])
    elif action == 'vexport':
        if not videos:
            sys.exit('这个来源没有视频。')
        d = cmd_vexport(videos, None)
        if IS_MAC:
            subprocess.run(['open', d])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('scan'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--workers', type=int, default=max(2, (os.cpu_count() or 2) - 1)); a.add_argument('--time-limit', type=int, default=0, help='秒；到时存好进度退出')
    a = sub.add_parser('vscan'); a.add_argument('root', nargs='?', default=DEF_VIDEOS); a.add_argument('--no-sprites', action='store_true', help='不生成悬停预览帧')
    a = sub.add_parser('serve'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--videos', default=DEF_VIDEOS); a.add_argument('--port', type=int, default=8765); a.add_argument('--no-browser', action='store_true')
    a = sub.add_parser('apply'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--dest'); a.add_argument('--fine', action='store_true', help='只复制精选（★ 要修的）'); a.add_argument('--jpg', action='store_true', help='复制 JPG 而不是 RAW'); a.add_argument('--all', action='store_true', help='忽略复制记录，全部重新复制')
    a = sub.add_parser('vexport'); a.add_argument('root', nargs='?', default=DEF_VIDEOS); a.add_argument('--dest'); a.add_argument('--all', action='store_true')
    a = sub.add_parser('vapply'); a.add_argument('root', nargs='?', default=DEF_VIDEOS)
    sub.add_parser('menu')
    x = ap.parse_args()
    if x.cmd == 'scan':
        cmd_scan(x.root, x.workers, x.time_limit)
    elif x.cmd == 'vscan':
        cmd_vscan(x.root, sprites=not x.no_sprites)
    elif x.cmd == 'serve':
        cmd_serve(x.root, x.videos, x.port, not x.no_browser)
    elif x.cmd == 'apply':
        cmd_apply(x.root, x.dest, prefer_raw=not x.jpg, redo_all=x.all, fine=x.fine)
    elif x.cmd == 'vexport':
        cmd_vexport(x.root, x.dest, redo_all=x.all)
    elif x.cmd == 'vapply':
        cmd_vapply(x.root)
    elif x.cmd == 'menu':
        try:
            cmd_menu()
        except (KeyboardInterrupt, EOFError):
            print()


if __name__ == '__main__':
    main()
