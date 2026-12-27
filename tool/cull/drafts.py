"""非人像自动初稿（只在 Mac 上用）：待修图里的 RAW → 个人风格的全尺寸 JPG。
原片和待修图只读。初稿放 ~/Pictures/试修/<主题>/自动初稿/，确认后才复制到 ~/Pictures/修图/<主题>/。"""
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
PICS = os.path.expanduser(os.environ.get('CULL_PICTURES', '~/Pictures'))
SRC, TRY, DONE = (os.path.join(PICS, d) for d in ('待修图', '试修', '修图'))
STATE = os.path.join(PICS, '选片台', '状态', '初稿')
ENGINE_DIR = os.path.expanduser('~/Library/Application Support/选片台')
SKIP = {'人', '人像', '未分类'}      # 人像在像素蛋糕里修；没分类的可能是人像，也不自动调
TIERS = ('light', 'std', 'deep')
LOOKS = ('fog', 'night', 'plain')
STRENGTH = ('0.6', '1', '1.4')
VER = 4                        # 调色方法变了就加 1，旧初稿会提示重出
CALIBRATED = 'ILCE-7RM5'
SRGB = '/System/Library/ColorSync/Profiles/sRGB Profile.icc'
WORKERS = 3
lock = threading.RLock()
job = {'running': False}


def _read():
    try:
        with open(os.path.join(STATE, '初稿.json'), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _update(i, **kw):
    with lock:
        st = _read()
        st.setdefault(i, {}).update(kw)
        os.makedirs(STATE, exist_ok=True)
        p = os.path.join(STATE, '初稿.json')
        with open(p + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(p + '.tmp', p)


def scan(cats, raw_ext):
    """待修图里的 RAW，按最上层文件夹（主题）分。编号用文件名 + 大小，挪了位置也认得。"""
    out = {}
    for d, dirs, files in os.walk(SRC):
        dirs[:] = sorted(x for x in dirs if not x.startswith('.') and not (d == SRC and x == '初筛'))
        rel = os.path.relpath(d, SRC)
        parts = [] if rel == '.' else rel.split(os.sep)
        for fn in sorted(files):
            if fn.startswith('.') or os.path.splitext(fn)[1].lower() not in raw_ext or not parts:
                continue
            p = os.path.join(d, fn)
            cat = parts[-1] if parts[-1] in cats else ''
            sub = parts[1:]
            stem = os.path.splitext(fn)[0]
            out.setdefault(parts[0], []).append({
                'id': hashlib.sha1(('%s|%d' % (fn.lower(), os.path.getsize(p))).encode()).hexdigest()[:12],
                'src': p, 'name': stem, 'cat': cat, 'group': '/'.join(sub[:-1] if cat and sub else sub),
                'auto': bool(cat) and cat not in SKIP,
                'out': os.path.join(TRY, parts[0], '自动初稿', *sub, stem + '.jpg'),
                'final': os.path.join(DONE, parts[0], *sub, stem + '.jpg')})
    return out


def fresh(s):
    return bool(s.get('tier')) and s.get('ver') == VER


def listing(cats, raw_ext, folder=None):
    st, tree = _read(), scan(cats, raw_ext)
    folders = [{'name': k, 'auto': sum(i['auto'] for i in v), 'skip': sum(not i['auto'] for i in v),
                'ready': sum(i['auto'] and fresh(st.get(i['id'], {})) for i in v)} for k, v in tree.items()]
    items = []
    for i in tree.get(folder, []):
        if i['auto']:
            s = st.get(i['id'], {})
            items.append(dict({k: i[k] for k in ('id', 'name', 'cat', 'group')}, tier=s.get('tier'), old=bool(s.get('tier')) and not fresh(s), look=s.get('look'), k=s.get('k', '1'), v=s.get('v', 0),
                              pix=bool(s.get('pix')), done=bool(s.get('final')) and s.get('final_v') == s.get('v'),
                              model=s.get('model'), err=s.get('err')))
    return {'folders': folders, 'items': items, 'job': job, 'calibrated': CALIBRATED}


def engine():
    """把 develop.swift 编译一次存好；源码变了会自动重新编译。"""
    src = os.path.join(HERE, 'develop.swift')
    with open(src, 'rb') as f:
        exe = os.path.join(ENGINE_DIR, 'develop-' + hashlib.sha1(f.read()).hexdigest()[:10])
    if not os.path.isfile(exe):
        os.makedirs(ENGINE_DIR, exist_ok=True)
        try:
            r = subprocess.run(['swiftc', '-O', src, '-o', exe + '.tmp'], capture_output=True, text=True)
        except FileNotFoundError:
            raise RuntimeError('没有 swiftc：在终端运行 xcode-select --install 后再试')
        if r.returncode:
            raise RuntimeError('编译显影程序失败：' + r.stderr[-300:])
        os.replace(exe + '.tmp', exe)
    return exe


def start(cats, raw_ext, folders, ids=None, tier=None, look=None, k=None):
    """后台出初稿。ids 为空 = 这些文件夹里还没有初稿的；给了 ids 就重做这几张，只改指定的那一项。"""
    tree = scan(cats, raw_ext)
    st = _read()
    todo = []
    for f in folders:
        for i in tree.get(f, []):
            s = st.get(i['id'], {})
            if i['auto'] and (i['id'] in ids if ids is not None else not (fresh(s) and os.path.isfile(i['out']))):
                todo.append((i, {'tier': tier or s.get('tier') or 'auto', 'look': look or (s.get('look') if s.get('set_look') else None) or 'auto', 'strength': k or s.get('k') or '1'}))
    with lock:
        if job.get('running'):
            return False
        job.clear()
        job.update(running=True, n=0, total=len(todo), errors=0)

    def work():
        try:
            if todo:
                exe, q = engine(), queue.Queue()
                for t in todo:
                    q.put(t)
                ts = [threading.Thread(target=_feed, args=(exe, q)) for _ in range(min(WORKERS, len(todo)))]
                [t.start() for t in ts]
                [t.join() for t in ts]
                if job['n'] < job['total']:
                    job['error'] = '有 %d 张没处理完，再点一次会接着来' % (job['total'] - job['n'])
        except Exception as ex:
            job['error'] = str(ex) or type(ex).__name__
        job['running'] = False
    threading.Thread(target=work).start()
    return True


def _finish(path):
    """按像素蛋糕导出的档位存成片：轻压缩、颜色不降采样（4:4:4）、嵌入 sRGB 配置文件。没装 Pillow 就保留近乎无损的大文件。"""
    try:
        from PIL import Image
    except ImportError:
        return
    with Image.open(path) as im:
        im.load()
        icc = im.info.get('icc_profile')
        if not icc and os.path.isfile(SRGB):
            with open(SRGB, 'rb') as f:
                icc = f.read()
        im.save(path + '.partial', 'JPEG', quality=98, subsampling=0, icc_profile=icc, exif=im.info.get('exif', b''))
    os.replace(path + '.partial', path)


def _feed(exe, q):
    p = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8')
    try:
        while True:
            try:
                i, how = q.get_nowait()
            except queue.Empty:
                break
            os.makedirs(os.path.dirname(i['out']), exist_ok=True)
            os.makedirs(os.path.join(STATE, 'cache'), exist_ok=True)
            c = os.path.join(STATE, 'cache', i['id'])
            p.stdin.write(json.dumps(dict(how, src=i['src'], out=i['out'], prev=c + '.jpg', before=c + '_b.jpg'), ensure_ascii=False) + '\n')
            p.stdin.flush()
            line = p.stdout.readline()
            if not line:
                break
            r = json.loads(line)
            if r.get('ok'):
                try:
                    _finish(i['out'])
                except Exception as ex:          # 比如磁盘满了：记成出错，不留半成品
                    r = {'ok': False, 'err': '存成片出错：%s' % ex}
            with lock:
                old = _read().get(i['id'], {})
                if r.get('ok'):
                    if old.get('out') and old['out'] != i['out'] and os.path.isfile(old['out']) and '自动初稿' in old['out']:
                        os.remove(old['out'])      # 照片改了分类：旧位置那份初稿已经重做到新位置
                    _update(i['id'], name=i['name'], tier=r['tier'], look=r['look'], set_look=how['look'] != 'auto', k=how['strength'], ver=VER, out=i['out'], model=r.get('model'), v=old.get('v', 0) + 1, err=None)
                else:
                    job['errors'] += 1
                    _update(i['id'], name=i['name'], err=r.get('err') or '出错')
                job['n'] += 1
    finally:
        p.stdin.close()
        p.wait()


def mark(i, pix):
    if re.fullmatch(r'[0-9a-f]{12}', str(i)):
        _update(i, pix=bool(pix))


def cache(name):
    return os.path.join(STATE, 'cache', name) if re.fullmatch(r'[0-9a-f]{12}(_b)?\.jpg', name) else None


def confirm(cats, raw_ext, folder):
    """满意的复制到「修图」；标了「像素蛋糕」的，把 RAW 克隆一份（APFS 克隆，不占空间）放到一起，方便一次拖进去。"""
    st = _read()
    n = {'final': 0, 'pix': 0, 'same': 0}
    to_pix = os.path.join(TRY, folder, '回像素蛋糕')
    for i in scan(cats, raw_ext).get(folder, []):
        s = st.get(i['id'], {})
        if not i['auto'] or not fresh(s):
            continue
        if s.get('pix'):
            dst = os.path.join(to_pix, os.path.basename(i['src']))
            if not os.path.exists(dst):
                os.makedirs(to_pix, exist_ok=True)
                if subprocess.run(['cp', '-c', i['src'], dst], capture_output=True).returncode:
                    shutil.copy2(i['src'], dst)
            n['pix'] += 1
            continue
        if not os.path.isfile(i['out']):
            continue
        dst, ours = i['final'], s.get('final')
        if ours and os.path.isfile(ours) and os.path.getsize(ours) == s.get('final_size'):
            moved = os.path.join(os.path.dirname(dst), os.path.basename(ours))
            if moved != ours and not os.path.exists(moved):      # 确认后又改了分类：成片跟着挪
                os.makedirs(os.path.dirname(moved), exist_ok=True)
                os.rename(ours, moved)
                _update(i['id'], final=moved)
                ours = moved
            if s.get('final_v') == s.get('v'):
                n['same'] += 1
                continue
            dst = ours                             # 上次确认过、之后换了档：更新同一个文件
        else:
            stem, k = os.path.splitext(dst)[0], 2
            while os.path.exists(dst):             # 同名但不是我们放的（比如像素蛋糕导出的）：绝不覆盖
                dst = '%s_初稿%s.jpg' % (stem, '' if k == 2 else k)
                k += 1
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(i['out'], dst + '.partial')
        os.replace(dst + '.partial', dst)
        _update(i['id'], final=dst, final_size=os.path.getsize(dst), final_v=s.get('v'))
        n['final'] += 1
    return dict(n, dest=os.path.join(DONE, folder), pixdir=to_pix)
