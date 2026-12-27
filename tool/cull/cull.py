#!/usr/bin/env python3
"""photo-cull: 本地批量选片工具（照片 + 视频）。

  python cull.py scan    <照片根目录>     扫描：缩略图、清晰度、曝光、连拍/相似分组（增量，可重复运行）
  python cull.py vscan   <视频根目录>     扫描视频：时长、分辨率、封面、悬停预览帧（需要 ffmpeg/ffprobe）
  python cull.py serve   <照片根目录> [--videos <视频根目录>]   打开本地选片网页（只需 Python 标准库）
  python cull.py apply   <照片根目录> [--fine] [--dest <目录>]  初筛（或 --fine：精选）的照片复制到待修图/<主题或日期>/<分类>/
  python cull.py vexport <视频根目录> [--dest <目录>]          精筛选中的视频复制出来剪辑
  python cull.py vapply  <视频根目录>     把粗筛标记为"删除"的视频移动到 _待删除/（不真正删除）
  python cull.py menu                     Mac 上的菜单（选片台.command 调用）

两轮筛选：照片 = 初筛（要保留的，打人/物/景）→ 备份 → 精筛（能放进作品集、要修的）；视频 = 粗筛（保留/删除）→ 精筛（要剪的）。
原片永远只读：scan/serve/apply/vexport 不修改、不移动任何原片。
选片记录：Windows 上在 <根目录>/_选片、_视频总览；macOS 上一律写在 ~/Pictures/选片台/状态/ 里，
不写 SD 卡；归档盘只在「备份初筛」时新增照片和导入记录（backup.py）。第一次会沿用盘上已有的记录和缓存。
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
import mmap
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
from urllib.parse import parse_qs, unquote, urlparse

import backup
import drafts

JPG_EXT = {'.jpg', '.jpeg'}
HEIF_EXT = {'.hif', '.heif', '.heic'}
RAW_EXT = {'.arw', '.cr2', '.cr3', '.nef', '.nrw', '.raf', '.orf', '.rw2', '.pef', '.srw', '.dng'}
VIDEO_EXT = {'.mp4', '.mov', '.mts', '.m2ts', '.avi', '.mxf'}
SKIP_DIRS = {'_选片', '_视频总览', '_待修图', '_待删除', '_导入记录', '_工具', '代理'}
VSKIP_DIRS = SKIP_DIRS | {'SUB', 'THMBNL', 'MISC'}   # Sony 卡上的代理和封面不算视频
# 标签只有三个，数字键 1–3，「未分类」是 0。旧照片上的旧标签原样保留，照常显示和复制
FALLBACK_CAT = '未分类'
CATEGORIES = ['人', '物', '景', FALLBACK_CAT]
OLD_CATS = ['人像', '风景', '静物', '人文', '建筑', '街景', '夜景', '室内', '美食']
WORK = '_选片'
ANALYSIS_KEYS = ('time', 'w', 'h', 'sharp', 'mean', 'hi', 'lo', 'dhash', 'flags')
ANALYSIS_VERSION = 3  # 改了分析方法就加 1，旧缓存自动作废
VWORK = '_视频总览'
SPRITE_FRAMES = 10    # 视频悬停预览：每段取几帧
HERE = os.path.dirname(os.path.abspath(__file__))
IS_MAC = sys.platform == 'darwin'
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
TZ_RE = re.compile(r'^[+-]\d\d:\d\d$')
DJI_RE = re.compile(r'^DJI_(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})', re.I)


def in_trial(path):
    return bool(path) and os.path.abspath(path).startswith(TRIAL + os.sep)


def _auto_archive():
    """没有自己选过时的归档根目录（下面有 照片/ 视频/）：工具放在 <归档>/_工具/cull/ 时就是上两级；
    在 Mac 上从别处运行时，找 /Volumes/*/相机原片。"""
    if os.environ.get('CULL_ARCHIVE'):      # 测试用
        return os.environ['CULL_ARCHIVE']
    here = os.path.dirname(os.path.dirname(HERE))
    if os.path.isdir(os.path.join(here, '照片')):
        return here
    if IS_MAC and os.path.isdir('/Volumes'):
        for v in sorted(os.listdir('/Volumes')):
            p = os.path.join('/Volumes', v, '相机原片')
            if os.path.isdir(os.path.join(p, '照片')):
                return p
    return here


# 试用：几张照片的副本，备份盘、待修图、选片记录全在这一个文件夹里，和真的互不相干
TRIAL = os.path.expanduser('~/Pictures/选片台/试用')
TRIAL_CARD, TRIAL_ARCHIVE = os.path.join(TRIAL, '存储卡'), os.path.join(TRIAL, '备份盘', '相机原片')
ARCHIVE = _auto_archive()
DEF_PHOTOS = os.path.join(ARCHIVE, '照片')
DEF_VIDEOS = os.path.join(ARCHIVE, '视频')
MAC_STATE = os.path.expanduser('~/Pictures/选片台/状态')
STATE_OVERRIDE = os.environ.get('CULL_STATE')  # 测试用：所有选片记录写到这个目录下


# ---------------------------------------------------------------- 选片记录放在哪

def _volume_key(root):
    """macOS：/Volumes/<盘>/... → '<盘名> <卷 UUID 前 8 位>/...'。
    SD 卡大多都叫 Untitled，加 UUID 才不会把两张卡的记录混在一起（相机里格式化后 UUID 会变）。"""
    parts = root.split(os.sep)
    if len(parts) > 2 and parts[1] == 'Volumes':
        uid = _vol(os.sep.join(parts[:3]))[:8]
        return os.path.join(parts[2] + (' ' + uid if uid else ''), *parts[3:])
    return root.lstrip(os.sep)


backup.identity = lambda p: _volume_key(os.path.abspath(p))


@functools.lru_cache(maxsize=None)
def state_dir(root, kind):
    """kind = WORK（照片）或 VWORK（视频）。Windows/Linux：<根目录>/<kind>（和以前一样）；
    macOS：~/Pictures/选片台/状态/<盘名 UUID>/<路径>/<kind>，从不写归档盘或 SD 卡。"""
    root = os.path.abspath(root)
    if in_trial(root):
        return os.path.join(TRIAL, '记录', os.path.relpath(root, TRIAL).replace(os.sep, '__'), kind)
    if STATE_OVERRIDE:
        return os.path.join(STATE_OVERRIDE, root.strip(os.sep).replace(os.sep, '__'), kind)
    if IS_MAC:
        return os.path.join(MAC_STATE, _volume_key(root), kind)
    return os.path.join(root, kind)


def settings_path(root):
    """分类设置：Mac 上所有盘和卡共用一份；Windows 上放在归档盘的 _选片 里。"""
    if STATE_OVERRIDE:
        return os.path.join(STATE_OVERRIDE, '设置.json')
    if IS_MAC:
        return os.path.join(os.path.dirname(MAC_STATE), '设置.json')
    return os.path.join(state_dir(root, WORK), '设置.json')


# ---------------------------------------------------------------- 存储位置：备份盘、待修图、待剪辑都可以自己选（Mac）

PLACE_LOCK = threading.Lock()
PLACES = {'archive': '备份盘', 'photo-fine': '待修图', 'video': '待剪辑', 'source': '其他来源'}


@functools.lru_cache(maxsize=None)
def _uuid(mount, sig):
    out = subprocess.run(['diskutil', 'info', '-plist', mount], capture_output=True, timeout=20).stdout
    info = plistlib.loads(out)
    return info.get('VolumeUUID') or info['DiskUUID']      # 没有就报错，不缓存


def _mount(path):
    p = path.split(os.sep)
    return os.sep.join(p[:3]) if len(p) > 2 and p[1] == 'Volumes' else ''


def _vol(mount):
    """盘的卷 UUID。sig 变了就重新问，同名的另一块盘不会认错。没插着或没有 UUID → 空字符串。"""
    try:
        st = os.stat(mount)
        return _uuid(mount, (st.st_dev, st.st_ino, getattr(st, 'st_birthtime', 0))) if os.path.ismount(mount) else ''
    except Exception:
        return ''


def _places_file(trial):
    return os.path.join(TRIAL, '记录', '位置.json') if trial else settings_path(HERE)


def _saved_places(trial=False):
    return (read_json(_places_file(trial), {}).get('places') or {}) if IS_MAC else {}


def place(kind, root=None):
    """这一步存到哪里：{'path', 'custom' 自己选的, 'offline' 盘没插着}。盘改了名字也按 UUID 找回来；
    选过的盘没插着时绝不悄悄换成别的盘。"""
    trial = in_trial(root)
    got = _saved_places(trial).get(kind)
    if not got:
        path = default_dest(kind, root) if kind != 'archive' else TRIAL_ARCHIVE if trial else _auto_archive()
        return {'path': path, 'custom': False, 'offline': kind == 'archive' and not os.path.isdir(os.path.join(path, '照片'))}
    path, uid = got['path'], got.get('vol')
    m = _mount(path)
    offline = bool(m) and not (os.path.ismount(m) and (not uid or _vol(m) == uid))
    if offline and uid:
        for v in sorted(os.listdir('/Volumes')):
            if _vol('/Volumes/' + v) == uid:
                path, offline = '/Volumes/' + v + path[len(m):], False
                break
    if kind == 'archive' and not os.path.isdir(os.path.join(path, '照片')):
        offline = True
    return {'path': path, 'custom': True, 'offline': offline}


def _find_archive(root=None):
    return place('archive', root)['path']


def ready_dest(kind, root):
    p = place(kind, root)
    if p['offline']:
        raise OSError('%s在「%s」，这块盘没插着。插上再试，或者换一个位置' % (PLACES[kind], _mount(p['path']).split(os.sep)[-1]))
    return p['path']


def _free(path):
    while not os.path.isdir(path):
        path = os.path.dirname(path)
    return shutil.disk_usage(path).free


def places_info(root=None):
    out = []
    for k in ('archive', 'photo-fine', 'video'):
        p = place(k, root)
        out.append(dict(p, kind=k, name=PLACES[k], free=None if p['offline'] else _free(p['path'])))
    return out


def _within(a, b):
    a, b = (os.path.realpath(x).rstrip(os.sep) + os.sep for x in (a, b))
    return a.startswith(b)


def set_place(kind, path, trial=False):
    """path=None：恢复默认。备份盘、待修图、待剪辑选中的如果是一整块盘或放了别的东西的文件夹，就在里面用同名的子文件夹，
    不和别的文件混在一起。不合适就抛 ValueError，什么都不改。"""
    f = _places_file(trial)
    saved = _saved_places(trial)
    if path is None:
        saved.pop(kind, None)
    else:
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            raise ValueError('找不到这个文件夹')
        root = TRIAL_CARD if trial else None
        if kind == 'source':
            if path in (os.sep, '/Volumes', '/Users', os.path.expanduser('~')):
                raise ValueError('范围太大了，选放照片的那个文件夹')
        else:
            names = [n for n in os.listdir(path) if n != '.DS_Store']
            own = os.path.basename(path) == '相机原片' or '_导入记录' in names if kind == 'archive' \
                else os.path.basename(path) == PLACES[kind] or (not names and not os.path.ismount(path))
            up = path
            while up != os.sep:
                if os.path.isdir(os.path.join(up, 'DCIM')):
                    raise ValueError('这是存储卡，不能存到卡上')
                up = os.path.dirname(up)
            if not os.access(path, os.W_OK):
                raise ValueError('这个位置只能读，不能写入')
            path = path if own else os.path.join(path, '相机原片' if kind == 'archive' else PLACES[kind])
        if trial and not in_trial(path):
            raise ValueError('试用时只能选「试用」文件夹里面的位置，免得和真的照片混在一起')
        if not trial and _within(path, TRIAL):
            raise ValueError('这是试用文件夹，点「重新开始」会清空，换一个位置')
        at = {k: place(k, root)['path'] for k in ('archive', 'photo-fine', 'video')}
        src = TRIAL_CARD if trial else (saved.get('source') or {}).get('path')
        if kind == 'source':
            src = path
        else:
            at[kind] = path
        if src and any(_within(src, p) or _within(p, src) for p in at.values()):
            raise ValueError('照片来源和存放位置不能是同一个文件夹，也不能一个套着另一个')
        for k in ('photo-fine', 'video'):       # 套在一起的话，原片会被当成副本
            if _within(at['archive'], at[k]) or any(_within(at[k], os.path.join(at['archive'], d)) for d in ('照片', '视频', '_初筛未保留')):
                raise ValueError('%s不能和备份盘的原片放在一起，换一个文件夹' % PLACES[k])
        if kind == 'archive':
            os.makedirs(os.path.join(path, '照片'), exist_ok=True)
        saved[kind] = {'path': path, 'vol': _vol(_mount(path)) if _mount(path) else ''}
    os.makedirs(os.path.dirname(f), exist_ok=True)
    write_json(f, dict(read_json(f, {}), places=saved))
    state_dir.cache_clear()


def safe_name(name, limit=40):
    """把用户输入变成 Windows 和 Mac 都能用的文件夹名；不能用时返回空字符串。"""
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', str(name or ''))
    n = re.sub(r'\s+', ' ', n).strip(' .')[:limit].strip(' .')
    if re.match(r'^(con|prn|aux|nul|com\d|lpt\d)$', n, re.I):
        n += '_'
    return n


def safe_theme(theme):
    """主题可以用 / 分层，比如 旅行/Day1；每一层各自清理，最多 3 层。"""
    return '/'.join([x for x in map(safe_name, re.split(r'[/\\]', str(theme or ''))) if x][:3])


def clean_categories(cats):
    out = []
    for c in cats if isinstance(cats, list) else []:
        c = safe_name(c, 12)
        if c and c != FALLBACK_CAT and c not in out:
            out.append(c)
    return out[:40] + [FALLBACK_CAT]


def known_categories(root):
    """认得出的所有标签（文件夹名）：现在的三个、以前默认的、以前自己加过的。"""
    return set(CATEGORIES) | set(OLD_CATS) | set(clean_categories(read_json(settings_path(root), {}).get('categories')))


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
    # 用 mmap 只读文件头和预览图那几段（约 1–5 MB），不用把几十 MB 的 RAW 整个读进来
    with open(path, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return _raw_preview(data, path)


def _raw_preview(data, path):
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


def exif_tz(path):
    """照片里记的时区，比如 '+08:00'；没有就返回空字符串。"""
    try:
        if os.path.splitext(path)[1].lower() in RAW_EXT:
            with open(path, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
                for t in _tiff_ifds(data)[0]:
                    for tag in (0x9011, 0x9010):
                        if tag in t:
                            typ, cnt, voff = t[tag]
                            v = data[voff:voff + cnt].split(b'\x00')[0].decode('ascii', 'ignore').strip()
                            if TZ_RE.match(v):
                                return v
            return ''
        from PIL import Image
        with Image.open(path) as img:
            sub = img.getexif().get_ifd(0x8769)
        v = str(sub.get(0x9011) or sub.get(0x9010) or '').strip('\x00 ')
        return v if TZ_RE.match(v) else ''
    except Exception:
        return ''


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

def _walk(top):
    """和 os.walk 一样用（可改 dirnames 来剪枝），但每一项都用 stat 判断是不是文件夹：
    Paragon NTFS（Mac）的 readdir 会把文件夹报成文件，os.walk 会因此整个跳过它们。"""
    dirs, files = [], []
    for n in os.listdir(top):
        (dirs if os.path.isdir(os.path.join(top, n)) else files).append(n)
    yield top, dirs, files
    for d in dirs:
        p = os.path.join(top, d)
        if not os.path.islink(p):
            yield from _walk(p)


def collect_shots(root):
    """遍历日期文件夹，把同名 JPG/HEIF + RAW 合并成一个"镜头"。"""
    shots = {}
    for dirpath, dirnames, filenames in _walk(root):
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


def is_card(root):
    return 'DCIM' in root.split(os.sep) or os.path.isdir(os.path.join(root, 'DCIM')) or is_picked(root)


def is_picked(root):
    """自己选的来源文件夹：和存储卡一样，先初筛再备份。"""
    return bool(root) and (_saved_places().get('source') or {}).get('path') == os.path.abspath(root)


def mac_zone():
    return os.path.realpath('/etc/localtime').split('zoneinfo/')[-1]


def local_time(cam, tz, zone):
    """相机时间 + 照片里的时区 → 当地时间。"""
    from zoneinfo import ZoneInfo
    return dt.datetime.fromisoformat(cam + tz).astimezone(ZoneInfo(zone)).replace(tzinfo=None).isoformat(timespec='milliseconds')


def _apply_time(work, shots):
    """卡上的照片：按用户选的规则换算时间和日期。cam 是相机原来的时间，永远不变，所以可以反复改。"""
    rule = read_json(os.path.join(work, 'time.json'), {})
    for s in shots.values():
        if not s.get('time'):
            continue
        cam = s.setdefault('cam', s['time'])
        s['time'] = local_time(cam, s['tz'], rule['zone']) if rule.get('from') and s.get('tz') and cam[:10] >= rule['from'] else cam
        if 'folder' in s:
            s['date'] = s['time'][:10]


def time_question(root, zone=None):
    """相机时区和这台电脑不一样、还没回答过 → 要问的内容；否则 None。"""
    zone, work = zone or mac_zone(), state_dir(root, WORK)
    rule = read_json(os.path.join(work, 'time.json'), {})
    if not is_card(root) or rule.get('from'):
        return None
    days, camera = {}, ''
    for s in read_json(os.path.join(work, 'index.json'), {}).get('shots', []):
        cam, tz = s.get('cam'), s.get('tz')
        if cam and tz and cam[:10] > rule.get('upto', '') and local_time(cam, tz, zone)[:16] != cam[:16]:
            days[cam[:10]] = days.get(cam[:10], 0) + 1
            camera = tz
    if not days:
        return None
    # 先猜最近一次出行：从最后一天往前，隔 3 天以上没拍就算上一段
    ds = sorted(days)
    guess = ds[-1]
    for d in reversed(ds):
        if (dt.date.fromisoformat(guess) - dt.date.fromisoformat(d)).days > 3:
            break
        guess = d
    return {'camera': camera, 'zone': zone, 'days': ds, 'guess': guess}


def set_time_rule(root, start, zone=None):
    """start = 从相机日期哪天起按当地时间；None = 全部按相机时间。"""
    work = state_dir(root, WORK)
    idx = read_json(os.path.join(work, 'index.json'), {})
    shots = {s['id']: s for s in idx.get('shots', [])}
    write_json(os.path.join(work, 'time.json'), {'from': start, 'zone': zone or mac_zone(),
                                                 'upto': max([s['cam'][:10] for s in shots.values() if s.get('cam')] or [''])})
    _write_index(work, root, shots, idx.get('version'))


def _write_index(work, root, shots, version=ANALYSIS_VERSION):
    # 文件夹名不是日期（SD 卡的 100MSDCF / 10051030、旧备份文件夹）时，用拍摄时间的日期
    for s in shots.values():
        if not DATE_RE.match(s.get('date') or '') and s.get('time'):
            s.setdefault('folder', s.get('date'))
            s['date'] = s['time'][:10]
    if is_card(root):
        _apply_time(work, shots)
    groups = build_groups(shots)
    dates = {}
    for g in groups:
        d = dates.setdefault(g['date'], {'date': g['date'], 'groups': 0, 'shots': 0})
        d['groups'] += 1
        d['shots'] += len(g['shots'])
    pending = sum(1 for s in shots.values() if 'time' not in s and 'error' not in s)
    write_json(os.path.join(work, 'index.json'), {
        'root': root, 'version': version, 'scanned': dt.datetime.now().isoformat(timespec='seconds'), 'pending': pending,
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
    jobs, card = [], is_card(root)
    for k, s in shots.items():
        o = old.get(k)
        if o and o.get('size') == s['size'] and o.get('mtime') == s['mtime'] and 'error' not in o and 'time' in o \
                and cache_file(root, WORK, k + '_s.jpg') and cache_file(root, WORK, k + '_l.jpg'):
            s.update({x: o[x] for x in ANALYSIS_KEYS + ('cam', 'tz') if x in o})
            if card and 'cam' in o:
                s['time'] = o['cam']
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
    if card:
        need = [s for s in shots.values() if 'time' in s and 'tz' not in s]
        if need:
            log('读取 %d 张照片的时区…' % len(need))
            with cf.ThreadPoolExecutor(4) as ex:
                for s, tz in zip(need, ex.map(lambda s: exif_tz(os.path.join(root, s['rel'])), need)):
                    s['tz'] = tz
    groups, dates, pending = _write_index(work, root, shots)
    bad = [s for s in shots.values() if 'error' in s]
    if pending:
        log('本次先到这里：已分析 %d 个，还剩 %d 个。再运行一次 scan 会接着做。' % (done, pending))
    else:
        log('完成：%d 个镜头 → %d 组，%d 个日期，%d 个无法读取' % (len(shots), len(groups), len(dates), len(bad)))
    for s in bad[:20]:
        log('  跳过', s['rel'], s['error'])


# ---------------------------------------------------------------- 备份后：把选片结果转到备份盘的记录里

def transfer(card, photos, items):
    """items = backup.run 返回的、已经全部校验过的镜头。缩略图和分析结果直接搬过去，不用重新扫描。
    备份盘那边已有的标签、主题、精选不覆盖。返回 {卡上的 id: 备份盘里的 id}。"""
    cw, aw = state_dir(card, WORK), ensure_state(photos, WORK)
    src = {s['id']: s for s in read_json(os.path.join(cw, 'index.json'), {}).get('shots', [])}
    cp = read_json(os.path.join(cw, 'picks.json'), {})
    ppath = os.path.join(aw, 'picks.json')
    idx, picks = read_json(os.path.join(aw, 'index.json'), {}), read_json(ppath, {})
    shots = {s['id']: s for s in idx.get('shots', [])}
    for k in ('shots', 'groups', 'fine', 'themes'):
        picks.setdefault(k, {})
    if os.path.exists(ppath):
        shutil.copy2(ppath, os.path.join(aw, 'picks_转入前_%s.json' % dt.datetime.now().strftime('%Y%m%d_%H%M%S')))
    ids = {}
    for it in items:
        s = src.get(it['id'])
        if not s or it['id'] not in cp.get('shots', {}):
            continue
        dst = {f['rel']: f['dst'].split('/', 1)[1] for f in it['files']}      # 去掉开头的 照片/
        rel = dst[s['rel']]
        n = ids[it['id']] = sid(rel)
        day = os.path.basename(os.path.dirname(rel))
        if n not in shots:
            st = os.stat(os.path.join(photos, rel))
            shots[n] = dict({x: s[x] for x in ANALYSIS_KEYS + ('cam', 'tz') if x in s}, id=n, date=day, name=os.path.basename(rel),
                            rel=rel, files=[dst[f] for f in s['files']], raw=dst.get(s['raw']), size=st.st_size, mtime=st.st_mtime)
            for x in ('_s.jpg', '_l.jpg'):
                c = cache_file(card, WORK, it['id'] + x)
                if c:
                    shutil.copy2(c, os.path.join(aw, 'cache', n + x))
        if n not in picks['shots']:
            picks['shots'][n] = cp['shots'][it['id']]
            if cp.get('fine', {}).get(it['id']):
                picks['fine'][n] = True
        if cp.get('themes', {}).get(s['date']) and not picks['themes'].get(day):
            picks['themes'][day] = cp['themes'][s['date']]
    if ids:
        new = set(ids.values())
        for g in _write_index(aw, photos, shots, idx.get('version', ANALYSIS_VERSION))[0]:
            if new & set(g['shots']):
                picks['groups'].setdefault(g['id'], {'reviewed': True})
        write_json(ppath, picks)
        backup.mark_transferred(cw, os.path.dirname(photos), [f['rel'] for it in items if it['id'] in ids for f in it['files']])
    return ids


def card_videos(card, clips=()):
    """卡上的每段视频，连同 Sony 的 XML 和代理、大疆的 LRF。规则和 ingest-card.ps1 一样。"""
    date = {c['rel']: c.get('date') for c in clips}
    out = []
    for d, dirs, files in _walk(card):
        dirs[:] = sorted(x for x in dirs if x not in ('SUB', 'THMBNL') and not x.startswith('.'))
        for fn in sorted(files):
            if fn.startswith('.') or os.path.splitext(fn)[1].lower() not in VIDEO_EXT:
                continue
            full = os.path.join(d, fn)
            rel = lambda p: os.path.relpath(p, card).replace(os.sep, '/')
            stem, xml, proxy = os.path.splitext(fn)[0], _sony_xml(full), find_proxy(full)
            fs = [(rel(full), {'stem': stem, 'sub': ''})]
            if xml:
                fs.append((rel(xml), {'stem': stem, 'sub': ''}))
            if proxy:
                fs.append((rel(proxy), {'stem': stem, 'sub': '' if os.path.dirname(proxy) == d else '代理'}))
            out.append({'id': sid(rel(full)), 'name': fn, 'files': fs,
                        'date': date.get(rel(full)) or _clip_date(d, fn, xml, '', os.stat(full).st_mtime)})
    return out


def transfer_videos(card, videos, items):
    """卡上给视频做的标记（保留、删除、★）带到备份盘那边，已有的不覆盖。"""
    cp = read_json(os.path.join(state_dir(card, VWORK), 'picks.json'), {})
    path = os.path.join(ensure_state(videos, VWORK), 'picks.json')
    picks, n = read_json(path, {}), 0
    for k in ('clips', 'fine'):
        picks.setdefault(k, {})
    for it in items:
        new, mark = sid(it['files'][0]['dst'].split('/', 1)[1]), cp.get('clips', {}).get(it['id'])
        if mark and new not in picks['clips']:
            picks['clips'][new], n = mark, n + 1
            if cp.get('fine', {}).get(it['id']):
                picks['fine'][new] = True
    if n:
        write_json(path, picks)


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
    for dirpath, dirnames, filenames in _walk(root):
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
    job = {'running': False}
    open = {'running': False}    # 首页正在打开（扫描）哪个来源
    uid = None      # 打开时那张卡 / 那块盘的编号
    _idx = None
    card = None      # 切到备份盘之前打开的那张卡 (照片, 视频)

    def log_message(self, *a):
        pass

    def _send(self, code, body=b'', ctype='application/json; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store' if ctype.startswith(('application/json', 'text/html')) else 'max-age=3600')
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
        idx = Handler._idx
        if idx is None:
            idx = read_json(os.path.join(state_dir(self.proot, WORK), 'index.json'), {}) if self.proot else {}
            Handler._byid = {s['id']: s for s in idx.get('shots', [])}
            Handler._vidx = read_json(os.path.join(state_dir(self.vroot, VWORK), 'index.json'), {}) if self.vroot else {}
            Handler._vbyid = {c['id']: c for c in Handler._vidx.get('clips', [])}
            Handler._idx = idx
        return idx

    def _json(self, obj, code=200):
        return self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'))

    def _start_apply(self, move, draft=False, again=False):
        """在后台线程里复制，网页轮询 /api/apply 看进度。一次只跑一个。"""
        with Handler.lock:
            if Handler.job.get('running'):
                return False
            Handler.job = {'running': True, 'n': 0, 'total': 0, 'name': ''}
        root = self.proot

        def work():
            job = Handler.job
            try:
                plan = plan_apply(root, ready_dest('photo-fine', root), fine=True, again=again)
                res = run_apply(root, plan, fine=True, move=move,
                                progress=lambda n, t, name: job.update(n=n, total=t, name=name))
                job.update(res)
                if draft and IS_MAC:     # 复制完接着给非人像出初稿
                    tops = sorted({i['folder'].split('/')[0] for i in plan['items'] if i['status'] == 'copy'})
                    if tops and drafts.start(self._cats(), RAW_EXT, tops):
                        job['draft'] = tops[0]
            except Exception as ex:
                job['error'] = str(ex) or type(ex).__name__
            job['running'] = False
        threading.Thread(target=work).start()
        return True

    def _start_vexport(self, again=False):
        with Handler.lock:
            if Handler.job.get('running'):
                return False
            Handler.job = {'running': True, 'type': 'video', 'n': 0, 'total': 0, 'name': ''}
        root = self.vroot

        def work():
            job = Handler.job
            try:
                job.update(run_vexport(root, ready_dest('video', root), lambda n, t, name: job.update(n=n, total=t, name=name), again))
            except Exception as ex:
                job['error'] = str(ex) or type(ex).__name__
            job['running'] = False
        threading.Thread(target=work).start()
        return True

    def _backup_info(self):
        root = self.proot
        if swapped():
            return {'swapped': True}
        at = place('archive', root)
        arc, ok = at['path'], not at['offline']
        q = time_question(root)
        r = {'archive': arc if ok else None, 'question': q, 'picked': is_picked(root),
             'lost': _mount(arc).split(os.sep)[-1] if at['custom'] and not ok else ''}
        if ok:
            st, idx = state_dir(root, WORK), self._index()
            picks = read_json(os.path.join(st, 'picks.json'), {})
            for k in ('keep', 'rest'):
                r[k] = backup.summary(backup.plan(root, st, arc, idx, picks, k))
            r['video'] = backup.summary(backup.plan_videos(root, st, arc, card_videos(root, Handler._vidx.get('clips', []))))
            r['card'] = backup.card_status(root, st, arc)
            r['free'] = shutil.disk_usage(arc).free
        return r

    def _start_backup(self, days, kind):
        root = self.proot
        if swapped() or time_question(root):
            return False
        at = place('archive', root)
        arc = at['path']
        if at['offline']:
            return False
        with Handler.lock:
            if Handler.job.get('running'):
                return False
            Handler.job = {'running': True, 'type': 'backup', 'kind': kind, 'total': 0, 'done': 0}
        st, idx = state_dir(root, WORK), self._index()
        picks = read_json(os.path.join(st, 'picks.json'), {})
        themes = [safe_theme(picks.get('themes', {}).get(d, '')) for d in days]
        label = '_'.join(dict.fromkeys(t.replace('/', '_') for t in themes if t)) or '_'.join(days[:3])
        rule = read_json(os.path.join(st, 'time.json'), {})
        note = '日期：相机日期 %s 起换算成当地时间（%s）' % (rule['from'], rule['zone']) if rule.get('from') else ''

        def work():
            job = Handler.job
            try:
                plan = backup.plan_videos(root, st, arc, card_videos(root, Handler._vidx.get('clips', []))) if kind == 'video' \
                    else backup.plan(root, st, arc, idx, picks, kind)
                res = backup.run(plan, set(days), label, job.update, note if kind != 'video' else '')
                shots = res.pop('shots')
                job.update(res)
                if kind == 'video' and shots:
                    job['phase'] = 'move'
                    videos = os.path.join(arc, '视频')
                    transfer_videos(root, videos, shots)
                    if shutil.which('ffmpeg'):
                        _run_scan('vscan', videos)      # 备份盘的视频页才看得到新的
                if kind == 'keep':
                    job['phase'] = 'move'
                    photos = os.path.join(arc, '照片')
                    ids = transfer(root, photos, shots)
                    job.update(ids=ids, photos=photos, day=min((s['date'] for s in shots), default=''))
                    if res['record']:       # 标签和主题跟着备份走，换硬盘、换电脑都不丢
                        now = read_json(os.path.join(state_dir(photos, WORK), 'picks.json'), {})
                        write_json(os.path.join(res['record'], '选片记录.json'),
                                   {'themes': {d: now['themes'].get(d) for d in days if now['themes'].get(d)},
                                    'shots': {f['dst']: now['shots'].get(ids[s['id']]) for s in shots if s['id'] in ids for f in s['files']}})
            except Exception as ex:
                job['error'] = (ex.strerror if isinstance(ex, OSError) and ex.strerror else str(ex)) or type(ex).__name__
            job['running'] = False
        threading.Thread(target=work).start()
        return True

    def _set_source(self, to):
        """备份完从备份盘接着精筛；也能回到卡。"""
        if to == 'archive':
            arc = _find_archive(self.proot)
            new = (os.path.join(arc, '照片'), os.path.join(arc, '视频'))
            if not os.path.exists(os.path.join(state_dir(new[0], WORK), 'index.json')):
                return False
        elif Handler.card and os.path.isdir(Handler.card[0]):
            new = Handler.card
        else:
            return False
        with Handler.lock:
            if Handler.job.get('running'):
                return False
            if self.proot and is_card(self.proot):
                Handler.card = (self.proot, self.vroot)
            Handler.proot, v = new
            Handler.vroot = v if v and os.path.exists(os.path.join(state_dir(v, VWORK), 'index.json')) else None
            Handler.job = {'running': False}
            Handler._idx, Handler.uid = None, _uid(new[0])
        return True

    def _cats(self):
        return known_categories(self.proot or HERE)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        p = unquote(urlparse(self.path).path)
        self._index()
        if p == '/api/sources':
            return self._json({'sources': sources(), 'open': Handler.open, 'busy': bool(Handler.job.get('running')),
                               'places': places_info() if IS_MAC else []})
        if p in ('/', '/index.html', '/home'):
            with open(os.path.join(HERE, 'review.html' if (self.proot or self.vroot) and p != '/home' else 'home.html'), 'rb') as f:
                return self._send(200, f.read(), 'text/html; charset=utf-8')
        if p == '/drafts' and IS_MAC:
            with open(os.path.join(HERE, 'drafts.html'), 'rb') as f:
                return self._send(200, f.read(), 'text/html; charset=utf-8')
        if p == '/api/drafts' and IS_MAC:
            return self._json(drafts.listing(self._cats(), RAW_EXT, parse_qs(urlparse(self.path).query).get('folder', [None])[0]))
        if p.startswith('/draft/') and IS_MAC:
            return self._file(drafts.cache(os.path.basename(p)), 'image/jpeg')
        if p == '/api/index':
            return self._json(self._index())
        if p == '/api/vindex':
            return self._send(200, json.dumps(Handler._vidx, ensure_ascii=False).encode('utf-8'))
        if p == '/api/picks':
            return self._send(200, json.dumps(read_json(os.path.join(state_dir(self.proot, WORK), 'picks.json'), {}) if self.proot else {}, ensure_ascii=False).encode('utf-8'))
        if p == '/api/vpicks':
            return self._send(200, json.dumps(read_json(os.path.join(state_dir(self.vroot, VWORK), 'picks.json'), {}) if self.vroot else {}, ensure_ascii=False).encode('utf-8'))
        if p == '/api/settings':
            return self._json({'categories': CATEGORIES, 'version': 2})
        if p == '/api/plan' and self.proot:
            try:
                return self._json(plan_summary(plan_apply(self.proot, ready_dest('photo-fine', self.proot), fine=True)))
            except OSError as ex:
                return self._json({'error': str(ex)})
        if p == '/api/vplan' and self.vroot:
            try:
                return self._json(plan_vexport(self.vroot, ready_dest('video', self.vroot)))
            except OSError as ex:
                return self._json({'error': str(ex)})
        if p == '/api/apply':
            return self._json(Handler.job)
        if p == '/api/backup' and IS_MAC and self.proot and is_card(self.proot):
            return self._json(self._backup_info())
        if p == '/api/info':
            return self._send(200, json.dumps({'photos': self.proot, 'videos': self.vroot, 'mac': IS_MAC,
                                               'trial': in_trial(self.proot), 'videoBusy': bool(Handler.open.get('video')), 'card': bool(IS_MAC and self.proot and is_card(self.proot)), 'question': time_question(self.proot) if IS_MAC and self.proot else None,
                                               'backTo': bool(Handler.card and self.proot != Handler.card[0]),
                                               'picked': is_picked(self.proot)},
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
        origin = self.headers.get('Origin')
        if origin and urlparse(origin).netloc != self.headers.get('Host'):   # 只接受选片网页自己发来的请求
            return self._send(403, b'{"ok":false}')
        n = int(self.headers.get('Content-Length') or 0)
        try:
            data = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            return self._send(400, b'{"ok":false}')
        if not isinstance(data, dict):
            return self._send(400, b'{"ok":false}')
        if p.startswith('/api/drafts/') and IS_MAC:
            folder, ids = str(data.get('folder') or ''), data.get('ids')
            if p.endswith('/run'):
                ok = lambda key, allowed: data.get(key) if data.get(key) in allowed else None
                return self._json({'ok': drafts.start(self._cats(), RAW_EXT, [folder], set(map(str, ids)) if isinstance(ids, list) else None,
                                                      ok('tier', drafts.TIERS), ok('look', drafts.LOOKS), ok('k', drafts.STRENGTH))})
            if p.endswith('/mark'):
                drafts.mark(data.get('id'), data.get('pix'))
                return self._json({'ok': True})
            if p.endswith('/confirm'):
                try:
                    return self._json(dict(drafts.confirm(self._cats(), RAW_EXT, folder), ok=True))
                except OSError as ex:
                    return self._json({'ok': False, 'error': str(ex)})
            if p.endswith('/open') and folder in drafts.scan(self._cats(), RAW_EXT):
                d = {'final': os.path.join(drafts.DONE, folder), 'pix': os.path.join(drafts.TRY, folder, '回像素蛋糕')}.get(data.get('what'))
                if d and os.path.isdir(d):
                    subprocess.run(['open', d])
                return self._json({'ok': True})
            return self._send(404, b'{}')
        if p == '/api/open':
            return self._json(open_source(str(data.get('path') or ''), bool(data.get('scan')), bool(data.get('reset'))))
        if p == '/api/place' and IS_MAC and data.get('kind') in PLACES:
            if Handler.job.get('running') or Handler.open.get('running') or Handler.open.get('video'):
                return self._json({'ok': False, 'error': '正在读取或复制，等它做完再换'})
            try:
                with PLACE_LOCK:        # 不用 Handler.lock：第一次读某块盘时系统会问要不要允许，等的时候不能卡住保存
                    set_place(data['kind'], data.get('path') and str(data['path']), in_trial(str(data.get('root') or '')))
            except (ValueError, OSError) as ex:
                return self._json({'ok': False, 'error': getattr(ex, 'strerror', None) or str(ex)})
            return self._json({'ok': True})
        # 网页打开着、来源却已经换了（比如从卡换到备份盘）：旧网页的保存会盖掉另一边的记录，一律拒绝
        mine = self.vroot if p == '/api/vpicks' else self.proot
        if mine and unquote(self.headers.get('X-Root') or '') != mine:
            return self._json({'ok': False, 'stale': True}, 409)
        if p == '/api/source':
            return self._json({'ok': self._set_source(data.get('to'))})
        if p == '/api/time' and self.proot and is_card(self.proot):
            start = data.get('from')
            if start is not None and not DATE_RE.match(str(start)):
                return self._send(400, b'{"ok":false}')
            with Handler.lock:
                if Handler.job.get('running'):
                    return self._json({'ok': False})
                set_time_rule(self.proot, start)
                Handler._idx = None
            return self._json({'ok': True})
        if p == '/api/backup' and IS_MAC and self.proot and is_card(self.proot):
            days = [d for d in data.get('days') or [] if DATE_RE.match(str(d))]
            return self._json({'ok': bool(days) and self._start_backup(days, data['kind'] if data.get('kind') in ('rest', 'video') else 'keep')})
        if p == '/api/apply' and self.proot:
            return self._json({'ok': self._start_apply(set(map(str, data.get('move') or [])) if isinstance(data.get('move'), list) else False, bool(data.get('draft')), bool(data.get('again')))})
        if p == '/api/vexport' and self.vroot:
            return self._json({'ok': self._start_vexport(bool(data.get('again')))})
        if p == '/api/reveal' and self.proot:
            try:
                d = ready_dest('video', self.vroot) if data.get('kind') == 'video' else ready_dest('photo-fine', self.proot)
                os.makedirs(d, exist_ok=True)
            except OSError as ex:
                return self._json({'ok': False, 'error': str(ex)})
            if os.path.isdir(d):
                if IS_MAC:
                    subprocess.run(['open', d])
                elif hasattr(os, 'startfile'):
                    os.startfile(d)
            return self._json({'ok': os.path.isdir(d)})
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


def _uid(root):
    """/Volumes 下的盘：现在插着的是哪一张（卡大多都叫 Untitled，只看名字会认错）。"""
    if not (IS_MAC and (root or '').startswith('/Volumes/')):
        return None
    return _volume_key(os.sep.join(root.split(os.sep)[:3]))


def swapped():
    return Handler.uid is not None and _uid(Handler.proot) != Handler.uid


def sources():
    """首页列出的来源：插着的卡、自己选的文件夹、备份盘、试用。"""
    out = []
    for v in sorted(os.listdir('/Volumes')) if IS_MAC else []:
        base = os.path.join('/Volumes', v)
        if os.path.isdir(os.path.join(base, '相机原片', '照片')):
            out.append({'kind': 'archive', 'name': v, 'path': os.path.join(base, '相机原片', '照片')})
        elif os.path.isdir(os.path.join(base, 'DCIM')):
            out.append({'kind': 'card', 'name': v, 'path': base})
    src, arc = (_saved_places().get('source') or {}).get('path'), place('archive')
    if src and os.path.isdir(src) and not any(s['path'] == src for s in out):
        out.append({'kind': 'folder', 'name': os.path.basename(src), 'path': src})
    photos = os.path.join(arc['path'], '照片')
    if arc['custom'] and not arc['offline'] and not any(s['path'] == photos for s in out):
        up = os.path.dirname(arc['path'])
        out.append({'kind': 'archive', 'name': os.path.basename(up) or up, 'path': photos})
    if os.path.isdir(TRIAL_CARD):
        out.append({'kind': 'trial', 'name': '试用', 'path': TRIAL_CARD})
    return sorted(out, key=lambda s: ('card', 'folder', 'archive', 'trial').index(s['kind']))


def _run_scan(cmd, root):
    """在子进程里扫描，把「n/总数」读出来给首页显示。"""
    p = subprocess.Popen([sys.executable, '-B', '-u', os.path.abspath(__file__), cmd, root], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8')
    last = ''
    for line in p.stdout:
        last = line.strip() or last
        m = re.search(r'(\d+)/(\d+)', line) if cmd == 'scan' else None
        if m:
            Handler.open.update(n=int(m[1]), total=int(m[2]))
        m = re.search(r'需要分析 (\d+) 个', line)
        if m:
            Handler.open.update(n=0, total=int(m[1]))
    if p.wait():
        raise RuntimeError(last or '扫描失败')


def open_source(path, scan=False, reset=False):
    src = next((s for s in sources() if s['path'] == path), None)
    if not src:
        return {'ok': False, 'error': '找不到了，是不是拔掉了？'}
    with Handler.lock:
        if Handler.job.get('running'):
            return {'ok': False, 'error': '正在备份或复制，等它做完再换。'}
        if Handler.open.get('running') or Handler.open.get('video'):
            return {'ok': False, 'error': '还在读取上一个，稍等一下。'}
        Handler.open = {'running': True, 'path': path, 'n': 0, 'total': 0}

    def work():
        st = Handler.open
        try:
            for f in (state_dir, _legacy_cache_names):     # App 一直开着，盘可能换过
                f.cache_clear()
            if src['kind'] == 'trial':
                if reset:
                    for d in ('备份盘', '待修图', '记录'):
                        shutil.rmtree(os.path.join(TRIAL, d), ignore_errors=True)
                os.makedirs(os.path.join(TRIAL_ARCHIVE, '照片'), exist_ok=True)
            has = lambda r, k: os.path.exists(os.path.join(state_dir(r, k), 'index.json'))
            ensure_state(path, WORK)
            if src['kind'] != 'archive' or scan or not has(path, WORK):
                _run_scan('scan', path)
            video = {'card': path, 'folder': path, 'trial': path, 'archive': os.path.join(os.path.dirname(path), '视频')}.get(src['kind'])
            with Handler.lock:
                Handler.proot, Handler.vroot = path, video if video and has(video, VWORK) else None
                Handler.card, Handler.job, Handler._idx, Handler.uid = None, {'running': False}, None, _uid(path)
            if video and (src['kind'] != 'archive' or scan) and os.path.isdir(video) and shutil.which('ffmpeg'):    # 视频慢，放到后面读，不耽误看照片
                st.update(video=True)
                st['running'] = False
                _run_scan('vscan', video)
                with Handler.lock:
                    if Handler.proot == path and has(video, VWORK):
                        Handler.vroot, Handler._idx = video, None
        except Exception as ex:
            st['error'] = str(ex) or type(ex).__name__
        st.update(running=False, video=False)
    threading.Thread(target=work, daemon=True).start()
    return {'ok': True}


def cmd_app(port):
    """Mac 应用用：不带来源启动，先到首页。应用退出（标准输入关闭）时跟着退出。"""
    def wait():
        sys.stdin.buffer.read()
        os._exit(0)
    threading.Thread(target=wait, daemon=True).start()
    cmd_serve(None, None, port, open_browser=False)


def cmd_serve(root, vroot, port, open_browser=True, page=''):
    Handler.proot = os.path.abspath(root) if root else None
    Handler.vroot = os.path.abspath(vroot) if vroot else None
    for r, kind in ((Handler.proot, WORK), (Handler.vroot, VWORK)):
        if r and (os.path.exists(os.path.join(state_dir(r, kind), 'index.json')) or os.path.exists(os.path.join(legacy_dir(r, kind), 'index.json'))):
            ensure_state(r, kind)
    if Handler.vroot and not os.path.exists(os.path.join(state_dir(Handler.vroot, VWORK), 'index.json')):
        Handler.vroot = None
    if Handler.proot and not os.path.exists(os.path.join(state_dir(Handler.proot, WORK), 'index.json')):
        if not Handler.vroot and not page:
            sys.exit('还没有扫描：先运行 python cull.py scan "%s"' % root)
        Handler.proot = None
    Handler.uid = _uid(Handler.proot)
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
        threading.Timer(0.8, lambda: webbrowser.open(url + page)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------- apply / export

def default_dest(kind, root=None):
    """photo = 初筛复制（以前的 _待修图）；photo-fine = 精选；video = 精筛视频。
    Mac 上放本机：~/Pictures/待修图、~/Movies/待剪辑（SD 卡迟早要格式化）。"""
    if in_trial(root):
        return os.path.join(TRIAL, '待修图' if kind != 'video' else '待剪辑')
    if IS_MAC:
        return os.path.expanduser({'photo': '~/Pictures/待修图/初筛', 'photo-fine': '~/Pictures/待修图',
                                   'video': '~/Movies/待剪辑'}[kind])
    base = os.path.dirname(os.path.abspath(root)) if root else ARCHIVE
    return os.path.join(base, {'photo': '_待修图', 'photo-fine': '_待修图精选', 'video': '_待剪辑'}[kind])


def _dest_index(dest, skip=()):
    """待修图里现有的文件：(去掉日期前缀的文件名, 大小) → 路径。用来认出以前复制过、后来被挪过位置的副本。"""
    out = {}
    if not os.path.isdir(dest):
        return out
    for dirpath, dirnames, filenames in _walk(dest):
        if os.path.samefile(dirpath, dest):
            dirnames[:] = [d for d in dirnames if d not in skip]
        dirnames[:] = [d for d in dirnames if not d.startswith('.')]
        for fn in filenames:
            if fn.startswith('.') or fn.endswith('.partial'):
                continue
            p = os.path.join(dirpath, fn)
            try:
                out.setdefault((re.sub(r'^\d{4}-\d{2}-\d{2}_', '', fn).lower(), os.path.getsize(p)), p)
            except OSError:
                pass
    return out


def plan_apply(root, dest=None, prefer_raw=True, redo_all=False, fine=False, again=False):
    """算出每张选中的照片该去哪里，不动任何文件。目标 = <dest>/<主题或日期>/<分类>/<日期>_<文件名>。
    status：copy 要复制；done 已在正确位置；move 复制过，但分类或主题后来改了；
            gone 复制过、现在不在待修图里（修完清掉了，或者换了位置）；again=True 时改成 copy，再复制一份。"""
    root = os.path.abspath(root)
    work = state_dir(root, WORK)
    picks = read_json(os.path.join(work, 'picks.json'), {})
    applied = {} if redo_all or again else read_json(os.path.join(work, 'applied_fine.json' if fine else 'applied.json'), {})
    byid = {s['id']: s for s in read_json(os.path.join(work, 'index.json'), {}).get('shots', [])}
    kept = picks.get('shots', {})
    pool = {k: kept.get(k) for k, v in picks.get('fine', {}).items() if v} if fine else kept
    dest = os.path.abspath(dest or default_dest('photo-fine' if fine else 'photo', root))
    here = _dest_index(dest, skip=('初筛',) if fine else ())
    cats = known_categories(root) | {safe_name(c, 12) for c in kept.values()}

    items, guess = [], {}
    for k, cat in pool.items():
        s = byid.get(k)
        if not s:
            continue
        rel = s['raw'] if (prefer_raw and s.get('raw')) else s['rel']
        size = s['size'] if rel == s['rel'] else None
        if size is None:
            try:
                size = os.path.getsize(os.path.join(root, rel))
            except OSError:
                size = 0
        base = os.path.basename(rel)
        old = here.get((base.lower(), size))
        if old:
            top = os.path.relpath(old, dest).split(os.sep)[:-1]
            if top and top[-1] in cats:
                top.pop()
            if top and top[0] not in cats and not DATE_RE.match(top[0]):
                g = guess.setdefault(s['date'], {})
                g['/'.join(top)] = g.get('/'.join(top), 0) + 1
        items.append({'id': k, 'date': s['date'], 'time': s.get('time', ''), 'rel': rel, 'size': size, 'old': old,
                      'cat': safe_name(cat, 12) or FALLBACK_CAT,
                      'name': '%s_%s' % (s['date'], base) if s['date'] else base})
    # 没填主题的日期：如果这天的照片已经放在某个主题文件夹里，就沿用它
    guess = {d: max(g, key=g.get) for d, g in guess.items()}
    themes = picks.get('themes', {})
    for it in items:
        d = it['date']
        theme = safe_theme(themes[d]) if d in themes else guess.get(d, '')
        it['folder'] = theme or d or '未知日期'
        it['dir'] = os.path.join(dest, *it['folder'].split('/'), it['cat'])
        if it['old'] and not redo_all:
            # samefile：Mac 和 Windows 的文件夹名不分大小写，trip 和 Trip 是同一个
            it['status'] = 'done' if os.path.isdir(it['dir']) and os.path.samefile(os.path.dirname(it['old']), it['dir']) else 'move'
        else:
            it['status'] = 'gone' if it['id'] in applied else 'copy'
    items.sort(key=lambda i: (i['date'], i['time'], i['name']))
    return {'dest': dest, 'items': items, 'guess': guess}


def plan_summary(plan):
    """给网页和命令行看的汇总：每天一行，分类计数。"""
    days = {}
    for it in plan['items']:
        d = days.setdefault(it['date'], {'date': it['date'], 'folder': it['folder'], 'copy': {}, 'move': {}, 'done': 0, 'gone': 0})
        if it['status'] in ('copy', 'move'):
            c = d[it['status']]
            c[it['cat']] = c.get(it['cat'], 0) + 1
        else:
            d[it['status']] += 1
    n = lambda st: sum(1 for i in plan['items'] if i['status'] == st)
    try:
        p = plan['dest']
        while not os.path.isdir(p):
            p = os.path.dirname(p)
        free = shutil.disk_usage(p).free
    except OSError:
        free = None
    return {'dest': plan['dest'], 'guess': plan['guess'], 'days': [days[d] for d in sorted(days)],
            'copy': n('copy'), 'move': n('move'), 'done': n('done'), 'gone': n('gone'), 'free': free,
            'bytes': sum(i['size'] for i in plan['items'] if i['status'] == 'copy')}


def _place(dirname, name, size):
    """目标路径；同名同大小 = 已经在了；同名但不是同一个文件 → 加 _2，绝不覆盖。返回 (路径, 是否已存在)。"""
    stem, ext = os.path.splitext(name)
    n = 1
    while True:
        p = os.path.join(dirname, name if n == 1 else '%s_%d%s' % (stem, n, ext))
        if not os.path.exists(p):
            return p, False
        if os.path.getsize(p) == size:
            return p, True
        n += 1


def _drop_if_empty(d, dest):
    """移走照片后留下的空文件夹（只剩 .DS_Store 也算空）顺手删掉，一直到待修图这一层为止。"""
    while os.path.normcase(d) != os.path.normcase(dest) and d.startswith(dest + os.sep):
        try:
            left = os.listdir(d)
            if any(n != '.DS_Store' for n in left):
                return
            for n in left:
                os.remove(os.path.join(d, n))
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def copy_checked(src, dst):
    """复制，落盘后从硬盘重读一遍比对。不一致就删掉这个副本，返回 False。"""
    h = backup._copy(src, dst, os.stat(src), lambda n: None)
    if backup.md5(dst) == h:
        return True
    os.remove(dst)
    return False


def run_apply(root, plan, fine=False, move=False, redo_all=False, progress=None):
    """按 plan 复制（move=True 时也移动已复制过的副本；move=日期集合时只移动这些天的）。原片只读。每完成一张就记一次，断了可以接着来。"""
    root, dest = os.path.abspath(root), plan['dest']
    work = ensure_state(root, WORK)
    path = os.path.join(work, 'applied_fine.json' if fine else 'applied.json')
    applied = read_json(path, {})
    todo = [i for i in plan['items'] if i['status'] == 'copy' or
            (i['status'] == 'move' and (move is True or (move and i['date'] in move)))]
    need = sum(i['size'] for i in todo if i['status'] == 'copy')
    os.makedirs(dest, exist_ok=True)
    if need > shutil.disk_usage(dest).free:
        raise OSError('磁盘空间不够：需要 %.1f GB，只剩 %.1f GB' % (need / 1e9, shutil.disk_usage(dest).free / 1e9))
    res = {'copied': 0, 'moved': 0, 'skipped': 0, 'missing': [], 'bad': []}
    rows = []
    for n, it in enumerate(todo, 1):
        os.makedirs(it['dir'], exist_ok=True)
        if it['status'] == 'move':
            dst, there = _place(it['dir'], os.path.basename(it['old']), it['size'])
            if there:
                res['skipped'] += 1
            else:
                os.rename(it['old'], dst)
                _drop_if_empty(os.path.dirname(it['old']), dest)
                res['moved'] += 1
        else:
            src = os.path.join(root, it['rel'])
            if not os.path.isfile(src):
                res['missing'].append(it['rel'])
                _drop_if_empty(it['dir'], dest)
                if progress:
                    progress(n, len(todo), it['name'])
                continue
            dst, there = _place(it['dir'], it['name'], os.path.getsize(src))
            if there:
                res['skipped'] += 1
            elif copy_checked(src, dst):
                res['copied'] += 1
            else:
                res['bad'].append(it['name'])
                _drop_if_empty(it['dir'], dest)
                if progress:
                    progress(n, len(todo), it['name'])
                continue
        rows.append([it['folder'], it['cat'], it['date'], it['time'], it['rel'].replace('/', os.sep), dst])
        applied[it['id']] = {'cat': it['cat'], 'folder': it['folder'], 'at': dt.datetime.now().isoformat(timespec='seconds')}
        write_json(path, applied)
        if progress:
            progress(n, len(todo), it['name'])
    if rows:
        stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
        with open(os.path.join(dest, '%s清单_%s.csv' % ('精选' if fine else '初筛', stamp)), 'w', newline='', encoding='utf-8-sig') as f:
            w = csv.writer(f)
            w.writerow(['文件夹', '分类', '日期', '拍摄时间', '原片', '复制到'])
            w.writerows(rows)
    return res


def cmd_apply(root, dest, prefer_raw=True, redo_all=False, fine=False, move=False, ask=False):
    """只复制还没复制过的（记录在 applied.json / applied_fine.json），修完图把目标文件夹清空也不会重复复制。
    fine=False：初筛选中的全部；fine=True：只复制精选（★ 要修的）。"""
    root = os.path.abspath(root)
    ensure_state(root, WORK)
    plan = plan_apply(root, dest, prefer_raw, redo_all, fine)
    sm = plan_summary(plan)
    what = '精选' if fine else '初筛选中的照片'
    if sm['move'] and not move:
        log('另有 %d 张以前复制过，但现在的位置和分类 / 主题对不上；要一起挪进新文件夹就加 --move（已经导入像素蛋糕的别挪）。' % sm['move'])
    if not sm['copy'] and not (move and sm['move']):
        sys.exit('没有新的%s需要复制（已复制过的 %d 张不会重复复制；要全部重来用 --all）。' % (what, sm['done'] + sm['gone'] + sm['move']))
    log('要复制 %d 张，共 %.1f GB → %s' % (sm['copy'], sm['bytes'] / 1e9, sm['dest']))
    for d in sm['days']:
        if d['copy']:
            log('  %s  %s/  %s' % (d['date'], d['folder'], '  '.join('%s %d' % kv for kv in d['copy'].items())))
    log('（文件夹名默认是日期；想用主题，在选片网页顶部的「主题」里填）')
    if ask and input('回车开始，输入 q 取消：').strip().lower() == 'q':
        sys.exit(0)
    try:
        res = run_apply(root, plan, fine, move, redo_all,
                        lambda n, t, name: log('  %d/%d  %s' % (n, t, name)) if n % 10 == 0 or n == t else None)
    except OSError as ex:
        sys.exit('复制中断：%s\n已复制的不会丢，再运行一次会接着来。' % ex)
    log('完成：新复制 %d 张，移动 %d 张，已存在跳过 %d 张 → %s' % (res['copied'], res['moved'], res['skipped'], sm['dest']))
    if res['bad']:
        log('  复制后和原片不一致，已删掉副本：%d 张，再运行一次会重试' % len(res['bad']))
    if res['missing']:
        log('  找不到原片，没有复制：%d 张（%s…）' % (len(res['missing']), res['missing'][0]))
    return sm['dest']


def _vname(c):
    return (c['cam'] + '_' if c.get('cam') in ('DJI', 'Sony') else '') + os.path.basename(c['rel'])


def _companions(root, c):
    """一段视频连带的文件：Sony XML。代理不复制（剪辑用原片）。"""
    src = os.path.join(root, c['rel'])
    x = _sony_xml(src)
    return [src] + ([x] if x else [])


def plan_vexport(root, dest, redo_all=False):
    """★ 精筛视频里还没复制过的，按日期列出来。"""
    work = state_dir(root, VWORK)
    byid = {c['id']: c for c in read_json(os.path.join(work, 'index.json'), {}).get('clips', [])}
    done = {} if redo_all else read_json(os.path.join(work, 'vexported.json'), {})
    fine = [k for k, v in read_json(os.path.join(work, 'picks.json'), {}).get('fine', {}).items() if v and k in byid]
    todo = sorted((byid[k] for k in fine if k not in done), key=lambda c: (c.get('date') or '', c['name']))
    days = {}
    for c in todo:
        days[c.get('date') or '未知日期'] = days.get(c.get('date') or '未知日期', 0) + 1
    return {'dest': dest, 'ids': [c['id'] for c in todo], 'days': days, 'done': len(fine) - len(todo),
            'gone': sum(1 for k in fine if k in done and not os.path.exists(os.path.join(dest, byid[k].get('date') or '未知日期', _vname(byid[k])))),
            'bytes': sum(c['size'] for c in todo), 'free': _free(dest)}


def run_vexport(root, dest, progress=None, redo_all=False):
    """把 ★ 精筛视频复制到 <dest>/<日期>/ 并校验，原片不动。记录在 vexported.json，不重复复制。"""
    work = ensure_state(root, VWORK)
    plan = plan_vexport(root, dest, redo_all)
    if plan['bytes'] > plan['free']:
        raise OSError('磁盘空间不够：需要 %.1f GB，只剩 %.1f GB' % (plan['bytes'] / 1e9, plan['free'] / 1e9))
    byid = {c['id']: c for c in read_json(os.path.join(work, 'index.json'), {}).get('clips', [])}
    rec_path = os.path.join(work, 'vexported.json')
    done = read_json(rec_path, {})
    res = {'copied': 0, 'skipped': 0, 'missing': [], 'bad': []}
    for n, k in enumerate(plan['ids'], 1):
        c = byid[k]
        if progress:
            progress(n - 1, len(plan['ids']), c['name'])
        main = os.path.join(root, c['rel'])
        if not os.path.isfile(main):
            res['missing'].append(c['rel'])
            continue
        folder = os.path.join(dest, c.get('date') or '未知日期')
        os.makedirs(folder, exist_ok=True)
        tag = c['cam'] + '_' if c.get('cam') in ('DJI', 'Sony') else ''
        ok = True
        for i, src in enumerate(_companions(root, c)):
            dst, there = _place(folder, tag + os.path.basename(src), os.path.getsize(src))
            if not there and not copy_checked(src, dst):
                ok = False
            elif i == 0:
                res['skipped' if there else 'copied'] += 1
        if not ok:
            res['bad'].append(c['name'])
            continue
        done[k] = {'at': dt.datetime.now().isoformat(timespec='seconds')}
        write_json(rec_path, done)
        if progress:
            progress(n, len(plan['ids']), c['name'])
    return res


def cmd_vexport(root, dest, redo_all=False):
    root = os.path.abspath(root)
    ensure_state(root, VWORK)
    dest = os.path.abspath(dest or default_dest('video', root))
    plan = plan_vexport(root, dest, redo_all)
    if not plan['ids']:
        sys.exit('没有新的精筛视频需要复制（已复制过的 %d 段不会重复；要全部重来用 --all）。' % plan['done'])
    log('要复制 %d 段，共 %.1f GB → %s' % (len(plan['ids']), plan['bytes'] / 1e9, dest))
    res = run_vexport(root, dest, lambda n, t, name: log('  [%d/%d] %s' % (n, t, name)), redo_all)
    log('完成：新复制 %d 段，已经在了 %d 段 → %s' % (res['copied'], res['skipped'], dest))
    for k, why in (('missing', '找不到原片'), ('bad', '复制后不一致，再运行一次会重试')):
        if res[k]:
            log('  %s：%s' % (why, '、'.join(res[k])))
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
        ('选片：照片（初筛 → 备份 → 精筛）和视频（粗筛 → 精筛）', 'serve'),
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
        d = cmd_apply(photos, None, fine=True, ask=True)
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
    a = sub.add_parser('apply'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--dest'); a.add_argument('--fine', action='store_true', help='只复制精选（★ 要修的）'); a.add_argument('--jpg', action='store_true', help='复制 JPG 而不是 RAW'); a.add_argument('--all', action='store_true', help='忽略复制记录，全部重新复制'); a.add_argument('--move', action='store_true', help='以前复制过、但分类或主题改了的副本，也挪到新文件夹')
    a = sub.add_parser('vexport'); a.add_argument('root', nargs='?', default=DEF_VIDEOS); a.add_argument('--dest'); a.add_argument('--all', action='store_true')
    a = sub.add_parser('vapply'); a.add_argument('root', nargs='?', default=DEF_VIDEOS)
    a = sub.add_parser('drafts', help='非人像自动初稿（Mac）'); a.add_argument('--port', type=int, default=8765); a.add_argument('--no-browser', action='store_true')
    sub.add_parser('menu')
    a = sub.add_parser('app'); a.add_argument('--port', type=int, default=8765)
    x = ap.parse_args()
    if x.cmd == 'scan':
        cmd_scan(x.root, x.workers, x.time_limit)
    elif x.cmd == 'vscan':
        cmd_vscan(x.root, sprites=not x.no_sprites)
    elif x.cmd == 'serve':
        cmd_serve(x.root, x.videos, x.port, not x.no_browser)
    elif x.cmd == 'apply':
        cmd_apply(x.root, x.dest, prefer_raw=not x.jpg, redo_all=x.all, fine=x.fine, move=x.move)
    elif x.cmd == 'vexport':
        cmd_vexport(x.root, x.dest, redo_all=x.all)
    elif x.cmd == 'vapply':
        cmd_vapply(x.root)
    elif x.cmd == 'drafts':
        cmd_serve(None, None, x.port, not x.no_browser, page='drafts')
    elif x.cmd == 'app':
        cmd_app(x.port)
    elif x.cmd == 'menu':
        try:
            cmd_menu()
        except (KeyboardInterrupt, EOFError):
            print()


if __name__ == '__main__':
    main()
