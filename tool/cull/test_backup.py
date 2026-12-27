"""python -m unittest test_backup   （假卡、假备份盘，全在临时目录里）"""
import datetime as dt
import json
import os
import shutil
import tempfile
import unittest

TMP = tempfile.mkdtemp()
os.environ['CULL_STATE'] = os.path.join(TMP, 'state')
os.environ['CULL_ARCHIVE'] = os.path.join(TMP, 'disk', '相机原片')

import backup
import cull


def put(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(TMP, ignore_errors=True)
        self.card, self.arc = os.path.join(TMP, 'card'), os.environ['CULL_ARCHIVE']
        self.photos = os.path.join(self.arc, '照片')
        os.makedirs(self.photos)
        for n in ('A1.ARW', 'A1.JPG', 'A2.JPG', 'A3.JPG'):
            put(os.path.join(self.card, 'DCIM/101', n), n.encode() * 1000)
        self.shots = cull.collect_shots(self.card)
        self.ids = {s['name']: k for k, s in self.shots.items()}
        for i, s in enumerate(sorted(self.shots.values(), key=lambda s: s['name'])):
            s.update(time='2026-12-25T0%d:00:00.000' % (i + 1), cam='2026-12-25T0%d:00:00.000' % (i + 1), tz='+08:00',
                     sharp=1, dhash='%016x' % (0xffff << (i * 16)), flags=[], w=1, h=1, mean=9, hi=0, lo=0)
        self.state = cull.ensure_state(self.card, cull.WORK)
        cull._write_index(self.state, self.card, self.shots)
        a1, a2 = self.ids['A1.JPG'], self.ids['A2.JPG']
        self.picks = {'shots': {a1: '人', a2: '景'}, 'fine': {a2: True}, 'themes': {'2026-12-25': 'T'}, 'groups': {}}
        self.picks['groups'] = {g['id']: {'reviewed': True} for g in self.index()['groups']}
        self.save()

    def index(self, root=None):
        return cull.read_json(os.path.join(cull.state_dir(root or self.card, cull.WORK), 'index.json'), {})

    def save(self):
        cull.write_json(os.path.join(self.state, 'picks.json'), self.picks)

    def plan(self, kind='keep'):
        return backup.plan(self.card, self.state, self.arc, self.index(), self.picks, kind)

    def tree(self):
        return sorted(os.path.relpath(os.path.join(d, f), self.arc) for d, _, fs in os.walk(self.arc) for f in fs
                      if '_导入记录' not in d)


class Copy(Base):
    def test_keep_then_rest_then_safe(self):
        r = backup.run(self.plan())
        self.assertEqual((r['copied'], r['ok'], r['bad']), (3, 3, []))
        d = '照片/2026/2026-12-25/'
        self.assertEqual(self.tree(), [d + 'A1.ARW', d + 'A1.JPG', d + 'A2.JPG'])
        self.assertFalse(backup.card_status(self.card, self.state, self.arc)['safe'])
        backup.run(self.plan('rest'))
        self.assertIn('_初筛未保留/2026-12-25/A3.JPG', self.tree())
        self.assertTrue(backup.card_status(self.card, self.state, self.arc)['safe'])
        put(os.path.join(self.card, 'PRIVATE/M4ROOT/CLIP/C1.MP4'), b'v')
        self.assertFalse(backup.card_status(self.card, self.state, self.arc)['safe'])
        self.assertEqual(backup.run(self.plan())['copied'], 0)      # 再跑一次什么都不做

    def test_same_size_other_content_keeps_pair(self):
        old = os.path.join(self.photos, '2026/2026-12-25/A1.JPG')
        put(old, b'x' * 6000)
        backup.run(self.plan())
        self.assertEqual(open(old, 'rb').read(), b'x' * 6000)
        self.assertTrue({'照片/2026/2026-12-25/A1_1.JPG', '照片/2026/2026-12-25/A1_1.ARW'} <= set(self.tree()))

    def test_interrupted_resumes(self):
        real, n = backup._copy, []

        def boom(*a):
            n.append(1)
            if len(n) == 2:
                put(a[1] + '.partial', b'half')
                raise OSError(28, 'full')
            return real(*a)
        backup._copy = boom
        try:
            with self.assertRaises(OSError):
                backup.run(self.plan())
        finally:
            backup._copy = real
        r = backup.run(self.plan())
        self.assertEqual((r['copied'], r['ok']), (2, 3))
        self.assertFalse([f for f in self.tree() if '.partial' in f or '_1' in f])

    def test_corrupt_copy_is_caught_and_redone(self):
        real = backup._copy

        def corrupt(src, dst, st, tick):
            h = real(src, dst, st, tick)
            if dst.endswith('A2.JPG'):
                put(dst, b'z' * st.st_size)
            return h
        backup._copy = corrupt
        try:
            r = backup.run(self.plan())
        finally:
            backup._copy = real
        self.assertEqual([os.path.basename(b['rel']) for b in r['bad']], ['A2.JPG'])
        self.assertNotIn('照片/2026/2026-12-25/A2.JPG', self.tree())
        self.assertEqual(backup.run(self.plan())['bad'], [])

    def test_imported_before_under_other_date(self):
        backup.run(self.plan())
        os.remove(os.path.join(self.state, 'backup.json'))
        idx = self.index()
        for s in idx['shots']:
            s['date'] = '2026-12-24'
        p = backup.plan(self.card, self.state, self.arc, idx, self.picks)
        self.assertEqual(backup.summary(p)[0]['had'], 3)
        before = self.tree()
        self.assertEqual(backup.run(p)['copied'], 0)
        self.assertEqual(self.tree(), before)

    def test_same_name_and_size_but_another_photo(self):
        backup.run(self.plan())
        os.remove(os.path.join(self.state, 'backup.json'))
        put(os.path.join(self.card, 'DCIM/101/A1.ARW'), b'other!' * 1000)
        r = backup.run(self.plan())
        self.assertEqual((r['ok'], r['bad']), (3, []))
        d = os.path.join(self.photos, '2026/2026-12-25')
        self.assertEqual(open(os.path.join(d, 'A1.ARW'), 'rb').read(), b'A1.ARW' * 1000)
        self.assertEqual(open(os.path.join(d, 'A1_1.ARW'), 'rb').read(), b'other!' * 1000)
        self.assertTrue(os.path.exists(os.path.join(d, 'A1_1.JPG')))

    def test_unreadable_shot_goes_to_rest(self):
        idx = self.index()
        idx['shots'].append({'id': 'zz', 'name': 'BAD.ARW', 'rel': 'DCIM/101/BAD.ARW', 'error': 'x', 'date': '101', 'mtime': 1e9})
        put(os.path.join(self.card, 'DCIM/101/BAD.ARW'), b'bad')
        p = backup.plan(self.card, self.state, self.arc, idx, self.picks, 'rest')
        self.assertEqual([s['id'] for s in p['days']['2001-09-09']], ['zz'])


class Video(Base):
    def setUp(self):
        super().setUp()
        self.m4 = os.path.join(self.card, 'PRIVATE/M4ROOT')
        self.clip(b'v' * 5000)

    def clip(self, data):
        put(self.m4 + '/CLIP/C0001.MP4', data)
        put(self.m4 + '/CLIP/C0001M01.XML', b'<CreationDate value="2026-12-25T10:00:00+00:00"/>')
        put(self.m4 + '/SUB/C0001S03.MP4', data[:100])

    def vplan(self):
        return backup.plan_videos(self.card, self.state, self.arc, cull.card_videos(self.card))

    def test_backup_with_companions_then_safe(self):
        for k in ('keep', 'rest'):
            backup.run(self.plan(k))
        self.assertEqual(backup.card_status(self.card, self.state, self.arc)['videosLeft'], 1)
        r = backup.run(self.vplan())
        self.assertEqual((r['copied'], r['bad']), (3, []))
        d = '视频/2026/2026-12-25/'
        self.assertEqual([x for x in self.tree() if x.startswith('视频')], [d + 'C0001.MP4', d + 'C0001M01.XML', d + '代理/C0001S03.MP4'])
        self.assertTrue(backup.card_status(self.card, self.state, self.arc)['safe'])
        self.assertEqual(backup.summary(self.vplan())[0]['todo'], 0)
        os.remove(os.path.join(self.state, 'backup.json'))      # 只剩导入记录也认得
        self.assertEqual(backup.summary(self.vplan())[0]['had'], 3)

    def test_second_card_same_name_stays_matched(self):
        backup.run(self.vplan())
        shutil.rmtree(self.m4)
        self.clip(b'w' * 5000)
        self.assertEqual(backup.run(self.vplan())['bad'], [])
        new = os.path.join(self.arc, '视频/2026/2026-12-25/C0001_1.MP4')
        self.assertEqual(open(new, 'rb').read(), b'w' * 5000)
        self.assertTrue(cull.find_proxy(new).endswith('代理/C0001_1S03.MP4'))
        self.assertTrue(cull._sony_xml(new).endswith('C0001_1M01.XML'))

    def test_marks_follow(self):
        k = cull.sid('PRIVATE/M4ROOT/CLIP/C0001.MP4')
        cull.write_json(os.path.join(cull.ensure_state(self.card, cull.VWORK), 'picks.json'), {'clips': {k: 'keep'}, 'fine': {k: True}})
        videos = os.path.join(self.arc, '视频')
        cull.transfer_videos(self.card, videos, backup.run(self.vplan())['shots'])
        n = cull.sid('2026/2026-12-25/C0001.MP4')
        p = cull.read_json(os.path.join(cull.state_dir(videos, cull.VWORK), 'picks.json'), {})
        self.assertEqual((p['clips'], p['fine']), ({n: 'keep'}, {n: True}))

    def test_export_is_checked_and_not_repeated(self):
        videos, dest = os.path.join(self.arc, '视频'), os.path.join(TMP, 'edit')
        backup.run(self.vplan())
        rel = '2026/2026-12-25/C0001.MP4'
        w = cull.ensure_state(videos, cull.VWORK)
        cull.write_json(os.path.join(w, 'index.json'), {'clips': [{'id': 'v', 'rel': rel, 'name': 'C0001.MP4', 'size': 5000, 'date': '2026-12-25', 'cam': 'Sony'}]})
        cull.write_json(os.path.join(w, 'picks.json'), {'clips': {'v': 'keep'}, 'fine': {'v': True}})
        real = backup._copy

        def corrupt(src, dst, st, tick):
            h = real(src, dst, st, tick)
            put(dst, b'?' * st.st_size)
            return h
        backup._copy = corrupt
        try:
            self.assertEqual(cull.run_vexport(videos, dest)['bad'], ['C0001.MP4'])
        finally:
            backup._copy = real
        self.assertEqual(cull.run_vexport(videos, dest)['copied'], 1)
        self.assertEqual(open(os.path.join(dest, '2026-12-25/Sony_C0001.MP4'), 'rb').read(), b'v' * 5000)
        self.assertEqual(cull.plan_vexport(videos, dest)['ids'], [])


class Retouch(Base):
    def test_copy_checked_and_retried(self):
        dest = os.path.join(TMP, 'retouch')
        a2 = self.ids['A2.JPG']
        go = lambda: cull.run_apply(self.card, cull.plan_apply(self.card, dest, fine=True), fine=True)
        real = backup.md5
        backup.md5 = lambda *a: 'x'
        try:
            r = go()
        finally:
            backup.md5 = real
        self.assertEqual((r['copied'], len(r['bad'])), (0, 1))
        r = go()
        self.assertEqual((r['copied'], r['bad']), (1, []))
        out = os.path.join(dest, 'T/景/2026-12-25_A2.JPG')
        self.assertEqual(open(out, 'rb').read(), b'A2.JPG' * 1000)
        os.remove(out)
        self.assertEqual(go()['copied'], 0)     # 修完清掉的不再复制
        self.assertIn(a2, cull.read_json(os.path.join(self.state, 'applied_fine.json'), {}))


class Move(Base):
    def test_transfer_keeps_archive_choices(self):
        r = backup.run(self.plan())
        new = cull.transfer(self.card, self.photos, r['shots'])
        st = cull.state_dir(self.photos, cull.WORK)
        got = cull.read_json(os.path.join(st, 'picks.json'), {})
        a1, a2 = new[self.ids['A1.JPG']], new[self.ids['A2.JPG']]
        self.assertEqual(got['shots'], {a1: '人', a2: '景'})
        self.assertEqual((got['fine'], got['themes']), ({a2: True}, {'2026-12-25': 'T'}))
        self.assertEqual({s['id'] for s in self.index(self.photos)['shots']}, set(cull.collect_shots(self.photos)))
        self.assertTrue(all(got['groups'].get(g['id']) for g in self.index(self.photos)['groups']))
        got['shots'][a1], got['themes']['2026-12-25'] = '物', 'U'
        cull.write_json(os.path.join(st, 'picks.json'), got)
        cull.transfer(self.card, self.photos, r['shots'])
        again = cull.read_json(os.path.join(st, 'picks.json'), {})
        self.assertEqual((again['shots'][a1], again['themes']['2026-12-25']), ('物', 'U'))

    def test_old_labels_still_used_as_folders(self):
        self.picks['shots'][self.ids['A1.JPG']] = '人像'
        self.save()
        self.picks['fine'][self.ids['A1.JPG']] = True
        self.save()
        p = cull.plan_apply(self.card, os.path.join(TMP, 'edit'), fine=True)
        self.assertEqual({i['cat'] for i in p['items']}, {'人像', '景'})


class Zone(Base):
    def test_hong_kong_clock_in_london(self):
        self.assertEqual(cull.local_time('2026-12-25T02:10:00.000', '+08:00', 'Europe/London'), '2026-12-24T18:10:00.000')
        self.assertEqual(cull.local_time('2026-07-25T02:10:00.000', '+08:00', 'Europe/London'), '2026-07-24T19:10:00.000')

    def test_question_then_answer_moves_days(self):
        q = cull.time_question(self.card, 'Europe/London')
        self.assertEqual((q['camera'], q['days']), ('+08:00', ['2026-12-25']))
        cull.set_time_rule(self.card, '2026-12-25', 'Europe/London')
        self.assertEqual({s['date'] for s in self.index()['shots']}, {'2026-12-24'})
        self.assertIsNone(cull.time_question(self.card, 'Europe/London'))
        cull.set_time_rule(self.card, None, 'Europe/London')        # 改成按相机时间
        self.assertEqual({s['date'] for s in self.index()['shots']}, {'2026-12-25'})
        self.assertIsNone(cull.time_question(self.card, 'Europe/London'))
        self.assertIsNone(cull.time_question(self.card, 'Asia/Hong_Kong'))


if __name__ == '__main__':
    unittest.main()
