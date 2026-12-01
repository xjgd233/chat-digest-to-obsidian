import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import qq_digest as q

def row(seq, ts, text='作业明天截止', group='12'):
    return {'msgId': str(seq), 'msgSeq': str(seq), 'msgTime': str(ts),
            'peerUid': group, 'chatType': 2,
            'elements': [{'elementType': 1, 'textElement': {'content': text}}]}

class Source:
    def __init__(self, rows, stuck=False):
        self.rows = rows
        self.stuck = stuck
        self.calls = []
    def page(self, group, anchor):
        self.calls.append(group)
        return [r for r in self.rows if self.stuck or anchor is None or int(r['msgSeq'])<=anchor][:2]

class DigestTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = q.open_db(self.root/'db.sqlite')
        self.addCleanup(self.db.close)
        self.groups = {'12':'测试'}
        self.start, self.end = 100, 200
        self.rows = [row(5,193),row(4,183,'班级通知：按原时间'),row(3,140),row(2,120),row(1,90)]
    def run_round(self, source):
        return q.run_round(self.db, source, self.groups, self.start, self.end, self.root/'round.md')
    def test_pages_and_rerun(self):
        source = Source(self.rows)
        first = self.run_round(source)
        self.assertEqual(first['12']['inserted'],4)
        self.assertEqual(len(source.calls),3)
        old = (self.root/'round.md').read_text()
        second = self.run_round(source)
        self.assertEqual(second['12']['duplicates'],4)
        self.assertEqual((self.root/'round.md').read_text(),old)
    def test_full_page_rereads_shared_boundary(self):
        class Paged(Source):
            page_size=3
            def page(self,group,anchor):
                self.calls.append(anchor)
                return [r for r in self.rows if anchor is None or int(r['msgSeq'])<=anchor][:self.page_size]
        shared = row(3,139)
        shared['msgId']='99'
        source=Paged([*self.rows[:3],shared,*self.rows[3:]])
        result=self.run_round(source)['12']
        self.assertTrue(result['complete'])
        self.assertEqual(result['inserted'],5)
        self.assertEqual(source.calls,[None,3,2])
    def test_write_failure_and_retry(self):
        with patch.object(q,'save_report',side_effect=OSError):
            with self.assertRaises(OSError):
                self.run_round(Source(self.rows))
        self.assertEqual(self.db.execute('SELECT count(*) FROM report_progress').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM capture').fetchone()[0],1)
        self.run_round(Source(self.rows))
        self.assertEqual(self.db.execute('SELECT through FROM report_progress').fetchone()[0],200)
    def test_incomplete_then_recover(self):
        first=self.run_round(Source(self.rows,stuck=True))
        self.assertFalse(first['12']['complete'])
        self.assertIn('缺口',(self.root/'round.md').read_text())
        self.assertIsNone(self.db.execute('SELECT through FROM report_progress').fetchone())
        self.assertTrue(self.run_round(Source(self.rows))['12']['complete'])
    def test_gap_diagnosis_distinguishes_cursor_from_missing_sequences(self):
        cases = (
            (Source([row(5,193), row(3,140)]), '页内序号缺口 3→5'),
            (Source([row(5,193), row(4,183), row(2,120), row(1,90)]),
             '请求游标 3，返回序号 1–2'),
        )
        for source, diagnosis in cases:
            with self.subTest(diagnosis=diagnosis):
                result = self.run_round(source)['12']
                self.assertFalse(result['complete'])
                self.assertIn(diagnosis, result['issue'])
                self.assertIsNone(self.db.execute('SELECT through FROM report_progress').fetchone())
    def test_whitelist_before_persistence(self):
        self.assertFalse(q.accept_event(self.groups, {'post_type':'message','message_type':'private','group_id':'12'}))
        self.assertFalse(q.accept_event(self.groups, {'post_type':'message','message_type':'group','group_id':'13'}))
        self.assertTrue(q.accept_event(self.groups, {'post_type':'message','message_type':'group','group_id':'12'}))
        result=self.run_round(Source([row(5,193,group='13'),*self.rows[1:]]))
        self.assertFalse(result['12']['complete'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM messages').fetchone()[0],0)
    def test_later_window_cannot_skip_incomplete_first_round(self):
        self.run_round(Source(self.rows,stuck=True))
        result=q.run_round(self.db,Source([row(8,250),row(7,240),row(6,190)]),
                           self.groups,200,300,self.root/'next.md')
        self.assertFalse(result['12']['complete'])
        self.assertIsNone(self.db.execute('SELECT through FROM report_progress').fetchone())
    def test_inert_markdown_and_dates(self):
        text='通知：明天 [点我](https://example.com) <script>\n# 新标题'
        self.assertIn('&lt;script&gt;',q.safe_md(text))
        self.assertNotIn('[点我](',q.safe_md(text))
        self.assertEqual(q.explicit_date(text,q.timestamp('2026-11-25T23:59:59')),'2026-11-26')
        self.assertIsNone(q.explicit_date('明天或后天',200))
    def test_no_whitelist_and_native_error(self):
        empty=Source(self.rows)
        self.assertEqual(q.run_round(self.db,empty,{},100,200,self.root/'skip.md'),{})
        self.assertEqual(empty.calls,[])
        class Down(Source):
            def page(self,group,anchor):
                raise OSError('unavailable')
        self.assertFalse(self.run_round(Down([]))['12']['complete'])

if __name__ == '__main__':
    unittest.main()
