import tempfile
import unittest
import io
import wave
from pathlib import Path
from unittest.mock import patch

import gateway as g
import workflow as w


def tiny_wav():
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as f:
        f.setnchannels(1); f.setsampwidth(2); f.setframerate(32000)
        f.writeframes(b'\x00\x00' * 16000)
    return buf.getvalue()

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
        wav = tiny_wav()
        with tempfile.TemporaryDirectory() as tmp, patch.object(w,'local_frame',return_value=b'frame') as images, patch.object(w,'request',side_effect=[wav,RuntimeError('offline')]), patch.object(w,'ff',side_effect=lambda *args:Path(args[-1]).write_bytes(b'video')),patch.dict('os.environ',{'TTS_BASE':'test'}):
            args=(Path(tmp),w.storyboard('风起。雪落。天晴。日出。',{}),'local',lambda *a:None)
            with self.assertRaises(RuntimeError): w.episode(*args)
            with patch.object(w,'request',return_value=wav) as tts:
                final=w.episode(*args); self.assertTrue(final.exists()); self.assertEqual(tts.call_count,3); self.assertEqual(images.call_count,4)
                self.assertEqual(w.episode(*args),final);self.assertEqual(tts.call_count,3)

    def test_empty_audio_rejected(self):
        with self.assertRaises(ValueError):
            w.wav_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x00\x7d\x00\x00\x00\xfa\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00')

    def test_dialogue_is_not_punctuation(self):
        shots=w.storyboard('乔子目说道：“此怪名为如是。”（全场寂静）',{})
        self.assertTrue(all('乔子目' in s['narration'] or '如是' in s['narration'] or '寂静' in s['narration'] for s in shots))
        self.assertTrue(all(s['narration'].strip() for s in shots))
