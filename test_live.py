import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import live


class LiveTest(unittest.TestCase):
    def test_poll(self):
        def window(text):
            return [dict(name='A', sessions=[], items=[dict(text=t) for t in text])]
        with tempfile.TemporaryDirectory() as folder, patch.object(live,'DB',Path(folder)/'test.db'), patch.object(live.wx,'capture',side_effect=[window(x) for x in ('ab','ab','bcd','cd','xy')]):
            with live.closing(live.connect()) as db:
                with db:
                    db.execute('UPDATE state SET enabled=1')
                previous = None
                for _ in range(5):
                    previous = live.poll(db,previous)
            first = live.read_updates(limit=2)
            self.assertTrue(first['has_more'])
            self.assertEqual([e['body']['text'] for e in first['events']], ['c','d'])
            last = live.read_updates(first['next_cursor'])
            self.assertEqual([e['kind'] for e in last['events']], ['view_changed'])
            self.assertFalse(live.read_updates(last['next_cursor'])['events'])

    def test_summary(self):
        prior = {('A','summary'):'old'}
        self.assertEqual(list(live.changes(prior,{('A','summary'):'new'})),[('A','summary_changed','new')])
        self.assertFalse(live.frame([dict(name=None,sessions=[dict(name='A',summary='x')]*2)]))
