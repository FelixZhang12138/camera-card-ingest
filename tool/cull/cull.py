#!/usr/bin/env python3
"""photo-cull: 本地批量选片工具（照片 + 视频）。

  python cull.py scan   <照片根目录>      扫描：缩略图、清晰度、曝光、连拍/相似分组（增量，可重复运行）
  python cull.py vscan  <视频根目录>      扫描视频：时长、分辨率、封面帧（需要 ffmpeg/ffprobe）
  python cull.py serve  <照片根目录> [--videos <视频根目录>]   打开本地选片网页（只需 Python 标准库）
  python cull.py apply  <照片根目录> [--dest <目录>]           把选中的照片复制到 _待修图/<分类>/
  python cull.py vapply <视频根目录>      把标记为"删除"的视频移动到 _待删除/（不真正删除）

原片永远只读：scan/serve/apply 不修改、不移动任何照片原片。
scan 依赖 Pillow + numpy；serve/apply/vapply 只依赖标准库。
"""
import argparse
import concurrent.futures as cf
import csv
import datetime as dt
import hashlib
import io
import json
import os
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
CATEGORIES = ['人像', '风景', '静物', '未分类']
WORK = '_选片'
ANALYSIS_VERSION = 2  # 改了分析方法就加 1，旧缓存自动作废
VWORK = '_视频总览'
HERE = os.path.dirname(os.path.abspath(__file__))
# 默认目录：本工具放在 <归档>/_工具/cull/ 时，照片 = <归档>/照片，视频 = <归档>/视频
ARCHIVE = os.path.dirname(os.path.dirname(HERE))
DEF_PHOTOS = os.path.join(ARCHIVE, '照片')
DEF_VIDEOS = os.path.join(ARCHIVE, '视频')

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
    """从 TIFF 类 RAW（ARW/NEF/CR2/DNG/PEF…）里取出最大的内嵌 JPEG 预览和拍摄时间。"""
    with open(path, 'rb') as f:
        data = f.read(64 * 1024 * 1024)
    ifds, e = _tiff_ifds(data)
    best, when = None, None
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
    if best is None:
        if path.lower().endswith('.raf') and data[:8] == b'FUJIFILM':
            off, ln = struct.unpack('>II', data[84:92])
            if data[off:off + 2] == b'\xff\xd8':
                return data[off:off + ln], when
        return None, when
    return data[best[0]:best[0] + best[1]], when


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
        if ext in RAW_EXT:
            blob, raw_when = raw_preview(src)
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
    work = os.path.join(root, WORK)
    cache = os.path.join(work, 'cache')
    os.makedirs(cache, exist_ok=True)
    prev = read_json(os.path.join(work, 'index.json'), {})
    old = {s['id']: s for s in prev.get('shots', [])} if prev.get('version') == ANALYSIS_VERSION else {}
    shots = collect_shots(root)
    jobs = []
    for k, s in shots.items():
        o = old.get(k)
        if o and o.get('size') == s['size'] and o.get('mtime') == s['mtime'] and 'error' not in o and 'time' in o \
                and os.path.exists(os.path.join(cache, k + '_s.jpg')):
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
    return {'duration': float(info.get('format', {}).get('duration') or 0),
            'vw': v.get('width'), 'vh': v.get('height'), 'fps': fps, 'codec': v.get('codec_name')}


def cmd_vscan(root):
    root = os.path.abspath(root)
    work = os.path.join(root, VWORK)
    cache = os.path.join(work, 'cache')
    os.makedirs(cache, exist_ok=True)
    old = {c['id']: c for c in read_json(os.path.join(work, 'index.json'), {}).get('clips', [])}
    clips = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.'))
        for fn in sorted(filenames):
            if os.path.splitext(fn)[1].lower() not in VIDEO_EXT:
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace('\\', '/')
            st = os.stat(os.path.join(root, rel))
            k = sid(rel)
            c = {'id': k, 'rel': rel, 'name': fn, 'date': os.path.basename(dirpath), 'size': st.st_size, 'mtime': st.st_mtime}
            o = old.get(k)
            if o and o.get('size') == c['size'] and os.path.exists(os.path.join(cache, k + '.jpg')):
                c.update({x: o.get(x) for x in ('duration', 'vw', 'vh', 'fps', 'codec')})
            else:
                c.update(_ffprobe(os.path.join(root, rel)))
                at = min(2.0, (c.get('duration') or 0) / 3)
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', '%.2f' % at, '-i', os.path.join(root, rel),
                                '-frames:v', '1', '-vf', 'scale=640:-2', '-q:v', '4', os.path.join(cache, k + '.jpg')],
                               capture_output=True, timeout=120)
                log('  %s  %s  %.0fs' % (c['date'], fn, c.get('duration') or 0))
            clips.append(c)
    write_json(os.path.join(work, 'index.json'), {'root': root, 'clips': clips,
                                                  'scanned': dt.datetime.now().isoformat(timespec='seconds')})
    log('完成：%d 段视频' % len(clips))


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
            Handler._idx = read_json(os.path.join(self.proot, WORK, 'index.json'), {}) if self.proot else {}
            Handler._byid = {s['id']: s for s in Handler._idx.get('shots', [])}
            Handler._vidx = read_json(os.path.join(self.vroot, VWORK, 'index.json'), {}) if self.vroot else {}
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
            return self._send(200, json.dumps(read_json(os.path.join(self.proot, WORK, 'picks.json'), {}) if self.proot else {}, ensure_ascii=False).encode('utf-8'))
        if p == '/api/vpicks':
            return self._send(200, json.dumps(read_json(os.path.join(self.vroot, VWORK, 'picks.json'), {}) if self.vroot else {}, ensure_ascii=False).encode('utf-8'))
        if p.startswith('/cache/') and self.proot:
            name = os.path.basename(p)
            return self._file(os.path.join(self.proot, WORK, 'cache', name), 'image/jpeg')
        if p.startswith('/vcache/') and self.vroot:
            return self._file(os.path.join(self.vroot, VWORK, 'cache', os.path.basename(p)), 'image/jpeg')
        if p.startswith('/orig/') and self.proot:
            s = Handler._byid.get(os.path.basename(p))
            if s and os.path.splitext(s['rel'])[1].lower() in JPG_EXT:
                return self._file(os.path.join(self.proot, s['rel']), 'image/jpeg')
            return self._file(os.path.join(self.proot, WORK, 'cache', os.path.basename(p) + '_l.jpg'), 'image/jpeg')
        if p.startswith('/video/') and self.vroot:
            c = Handler._vbyid.get(os.path.basename(p))
            return self._file(os.path.join(self.vroot, c['rel']) if c else None, 'video/mp4')
        return self._send(404, b'{}')

    def do_POST(self):
        p = urlparse(self.path).path
        n = int(self.headers.get('Content-Length') or 0)
        try:
            data = json.loads(self.rfile.read(n) or b'{}')
        except ValueError:
            return self._send(400, b'{"ok":false}')
        if p == '/api/picks' and self.proot:
            target = os.path.join(self.proot, WORK, 'picks.json')
        elif p == '/api/vpicks' and self.vroot:
            target = os.path.join(self.vroot, VWORK, 'picks.json')
        else:
            return self._send(404, b'{}')
        data['saved'] = dt.datetime.now().isoformat(timespec='seconds')
        with Handler.lock:
            write_json(target, data)
        return self._send(200, b'{"ok":true}')


def cmd_serve(root, vroot, port, open_browser=True):
    Handler.proot = os.path.abspath(root) if root else None
    Handler.vroot = os.path.abspath(vroot) if vroot else None
    if Handler.vroot and not os.path.exists(os.path.join(Handler.vroot, VWORK, 'index.json')):
        Handler.vroot = None
    if Handler.proot and not os.path.exists(os.path.join(Handler.proot, WORK, 'index.json')):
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


# ---------------------------------------------------------------- apply

def cmd_apply(root, dest, prefer_raw=True, redo_all=False):
    """只复制还没复制过的精选（记录在 _选片/applied.json），这样修完图把 _待修图 清空也不会重复复制。"""
    root = os.path.abspath(root)
    idx = read_json(os.path.join(root, WORK, 'index.json'), {})
    picks = read_json(os.path.join(root, WORK, 'picks.json'), {})
    applied_path = os.path.join(root, WORK, 'applied.json')
    applied = {} if redo_all else read_json(applied_path, {})
    byid = {s['id']: s for s in idx.get('shots', [])}
    chosen = {k: v for k, v in picks.get('shots', {}).items() if k not in applied}
    if not chosen:
        sys.exit('没有新的精选需要复制（已复制过的 %d 张不会重复复制；要全部重来用 --all）。' % len(applied))
    dest = os.path.abspath(dest or os.path.join(os.path.dirname(root), '_待修图'))
    rows, copied, skipped = [], 0, 0
    for k, cat in sorted(chosen.items(), key=lambda kv: (byid.get(kv[0], {}).get('date', ''), byid.get(kv[0], {}).get('time', ''))):
        s = byid.get(k)
        if not s:
            continue
        cat = cat if cat in CATEGORIES else '未分类'
        srcs = [s['raw']] if (prefer_raw and s.get('raw')) else [s['rel']]
        for rel in srcs:
            src = os.path.join(root, rel)
            name = '%s_%s' % (s['date'], os.path.basename(rel)) if s['date'] else os.path.basename(rel)
            dst = os.path.join(dest, cat, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
                skipped += 1
            else:
                shutil.copy2(src, dst)
                copied += 1
            rows.append([cat, s['date'], s.get('time', ''), rel.replace('/', os.sep), dst])
        applied[k] = {'cat': cat, 'at': dt.datetime.now().isoformat(timespec='seconds')}
        write_json(applied_path, applied)
    os.makedirs(dest, exist_ok=True)
    stamp = dt.datetime.now().strftime('%Y%m%d_%H%M')
    with open(os.path.join(dest, '精选清单_%s.csv' % stamp), 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['分类', '日期', '拍摄时间', '原片', '复制到'])
        w.writerows(rows)
    by = {}
    for r in rows:
        by[r[0]] = by.get(r[0], 0) + 1
    log('完成：新复制 %d 个，已存在跳过 %d 个 → %s' % (copied, skipped, dest))
    log('  ' + '  '.join('%s %d' % kv for kv in by.items()))


def cmd_vapply(root):
    root = os.path.abspath(root)
    idx = read_json(os.path.join(root, VWORK, 'index.json'), {})
    picks = read_json(os.path.join(root, VWORK, 'picks.json'), {}).get('clips', {})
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
        base = os.path.splitext(src)[0]
        companions = [src] + [base + 'M01.XML', base + 'M01.xml']
        d = os.path.dirname(src)
        proxy_dir = os.path.join(d, '代理')
        stem = os.path.splitext(os.path.basename(src))[0]
        if os.path.isdir(proxy_dir):
            companions += [os.path.join(proxy_dir, f) for f in os.listdir(proxy_dir) if f.upper().startswith(stem.upper() + 'S')]
        for c in companions:
            if os.path.exists(c):
                tgt = os.path.join(trash, os.path.relpath(c, root))
                os.makedirs(os.path.dirname(tgt), exist_ok=True)
                shutil.move(c, tgt)
        moved += 1
    log('已把 %d 段视频（连同 XML/代理）移到 %s ，确认无误后可手动删除该文件夹。' % (moved, trash))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('scan'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--workers', type=int, default=max(2, (os.cpu_count() or 2) - 1)); a.add_argument('--time-limit', type=int, default=0, help='秒；到时存好进度退出')
    a = sub.add_parser('vscan'); a.add_argument('root', nargs='?', default=DEF_VIDEOS)
    a = sub.add_parser('serve'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--videos', default=DEF_VIDEOS); a.add_argument('--port', type=int, default=8765); a.add_argument('--no-browser', action='store_true')
    a = sub.add_parser('apply'); a.add_argument('root', nargs='?', default=DEF_PHOTOS); a.add_argument('--dest'); a.add_argument('--jpg', action='store_true', help='复制 JPG 而不是 RAW'); a.add_argument('--all', action='store_true', help='忽略复制记录，全部重新复制')
    a = sub.add_parser('vapply'); a.add_argument('root', nargs='?', default=DEF_VIDEOS)
    x = ap.parse_args()
    if x.cmd == 'scan':
        cmd_scan(x.root, x.workers, x.time_limit)
    elif x.cmd == 'vscan':
        cmd_vscan(x.root)
    elif x.cmd == 'serve':
        cmd_serve(x.root, x.videos, x.port, not x.no_browser)
    elif x.cmd == 'apply':
        cmd_apply(x.root, x.dest, prefer_raw=not x.jpg, redo_all=x.all)
    elif x.cmd == 'vapply':
        cmd_vapply(x.root)


if __name__ == '__main__':
    main()
