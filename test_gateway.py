import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import gateway as g
import workflow as w

class WorkflowTest(unittest.TestCase):
    def test_workspace_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(g,'DATA',Path(tmp)):
            g.init()
            book=g.ingest('test','第一章 雪\n风起。第二天雪停。\n第二章 晴\n日出。',{})
            self.assertEqual(book['episodes'],2)
            self.assertEqual(book,g.ingest('renamed','第一章 雪\n风起。第二天雪停。\n第二章 晴\n日出。',{}))
            b=book['workspace']; first=g.enqueue(b,1,'local'); self.assertEqual(first,g.enqueue(b,1,'local'))
            with g.db() as c: c.execute("update jobs set state='running'")
            g.init(); self.assertEqual(g.status(b)['jobs'][0]['state'],'queued')

    def test_partial_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(w,'local_frame',return_value=b'frame') as images, patch.object(w,'request',side_effect=[b'wav',RuntimeError('offline')]), patch.object(w,'ff',side_effect=lambda *args:Path(args[-1]).write_bytes(b'video')),patch.dict('os.environ',{'TTS_BASE':'test'}):
            args=(Path(tmp),w.storyboard('风起。雪落。天晴。日出。',{}),'local',lambda *a:None)
            with self.assertRaises(RuntimeError): w.episode(*args)
            with patch.object(w,'request',return_value=b'wav') as tts:
                final=w.episode(*args); self.assertTrue(final.exists()); self.assertEqual(tts.call_count,3); self.assertEqual(images.call_count,4)
                self.assertEqual(w.episode(*args),final);self.assertEqual(tts.call_count,3)
