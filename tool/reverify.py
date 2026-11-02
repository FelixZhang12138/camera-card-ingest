#!/usr/bin/env python3
"""从归档盘重新读一遍导入的文件、核对 MD5（不经过 Windows 刚写入的缓存）。可分段运行：
   python reverify.py <校验结果.csv> [每次最多秒数]
状态存在 <csv 同目录>/复核状态.json；全部 ok 才算真正通过。"""
import csv, hashlib, json, os, sys, time

src = sys.argv[1]
limit = float(sys.argv[2]) if len(sys.argv) > 2 else 0
archive = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(src))))  # <归档>/_导入记录/<名字>/校验结果.csv
drive_root = os.path.dirname(archive)
state = os.path.join(os.path.dirname(os.path.abspath(src)), '复核状态.json')
rows = list(csv.DictReader(open(src, encoding='utf-8-sig')))
st = json.load(open(state, encoding='utf-8')) if os.path.exists(state) else {}
t0, n, b = time.time(), 0, 0
for r in rows:
    if r['Dst'] in st:
        continue
    if limit and time.time() - t0 > limit:
        break
    p = r['Dst'] if os.name == 'nt' else os.path.join(drive_root, r['Dst'][3:].replace('\\', '/'))
    h = hashlib.md5()
    try:
        with open(p, 'rb') as f:
            for chunk in iter(lambda: f.read(4 << 20), b''):
                h.update(chunk)
        st[r['Dst']] = 'ok' if h.hexdigest() == r['SrcMD5'] else 'MISMATCH'
    except OSError as e:
        st[r['Dst']] = 'ERR ' + str(e)
    n += 1
    b += int(r['Size'])
with open(state, 'w', encoding='utf-8') as f:
    json.dump(st, f, ensure_ascii=False)
bad = [k for k, v in st.items() if v != 'ok']
el = max(time.time() - t0, 1)
print('本次 %d 个，%.1f GB，%.0f MB/s ｜ 已复核 %d/%d ｜ 有问题 %d' % (n, b / 1e9, b / 1e6 / el, len(st), len(rows), len(bad)))
for k in bad[:20]:
    print('  ', st[k], k)
if len(st) == len(rows) and not bad:
    print('全部复核一致。')
