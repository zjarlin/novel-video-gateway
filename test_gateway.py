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

    def test_direction_validation(self):
        self.assertEqual(g.direction([' a ','b','c','d'])[0],'a')
        for bad in (['a'], ['a','b','c',''], ['a','b','c',7]):
            with self.assertRaises(ValueError): g.direction(bad)
        self.assertIsNone(g.direction(None))

    def test_prompt_overrides_chinese_scene(self):
        shots=w.storyboard('老者说道：“灾星现世。”（众人惊惧）',{})
        shots[0]['prompt']='wide shot, snowy courtyard, old scholar, night'
        self.assertTrue(w.frame_prompt(shots[0]).startswith('wide shot'))
        self.assertNotIn('灾星', w.frame_prompt({**shots[1],'prompt':''}))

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

    def test_sweep_keeps_final_and_drops_intermediates(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(g,'DATA',Path(tmp)):
            g.init()
            bid=g.ingest('t','第一章 雪\n风起。雪落。天晴。日出。',{})['workspace']
            j=g.enqueue(bid,1,'local')
            folder=Path(tmp)/bid/'1'/'local'; folder.mkdir(parents=True)
            for name in ('frame1-a.png','voice1-a.wav','shot1-a.mp4','concat.txt'):
                (folder/name).write_bytes(b'x'*10)
            mp4=folder/'episode-a.mp4'; mp4.write_bytes(b'z'*10)
            with g.db() as c: c.execute("update jobs set state='complete',file=? where id=?",(str(mp4),j['job']))
            r=g.sweep(keep_days=7,keep_variants=1)
            self.assertEqual(r['expired_jobs'],0)
            self.assertTrue(mp4.exists())
            self.assertEqual([p.name for p in folder.iterdir()],['episode-a.mp4'])

    def test_sweep_keeps_failed_job_intermediates(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(g,'DATA',Path(tmp)):
            g.init()
            bid=g.ingest('t','第一章 雪\n风起。雪落。天晴。日出。',{})['workspace']
            j=g.enqueue(bid,1,'local')
            folder=Path(tmp)/bid/'1'/'local'; folder.mkdir(parents=True)
            (folder/'frame1-a.png').write_bytes(b'x'*10)
            with g.db() as c: c.execute("update jobs set state='failed' where id=?",(j['job'],))
            g.sweep(keep_days=7)
            self.assertTrue((folder/'frame1-a.png').exists())

    def test_sweep_keeps_one_variant_and_expires_old(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(g,'DATA',Path(tmp)):
            g.init()
            bid=g.ingest('t','第一章 雪\n风起。雪落。天晴。日出。',{})['workspace']
            a=g.enqueue(bid,1,'local',None,'a'); b=g.enqueue(bid,1,'local',None,'b')
            folder=Path(tmp)/bid/'1'/'local'; folder.mkdir(parents=True)
            import os as _os, time as _t
            for n,j in enumerate((a,b)):
                mp4=folder/f'episode-{n}.mp4'; mp4.write_bytes(b'z'*10)
                ts=_t.time()-(3600 if n==0 else 0); _os.utime(mp4,(ts,ts))
                with g.db() as c: c.execute("update jobs set state='complete',file=? where id=?",(str(mp4),j['job']))
            g.sweep(keep_days=7,keep_variants=1)
            self.assertEqual([p.name for p in folder.iterdir()],['episode-1.mp4'])

    def test_sweep_expires_old_episode(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(g,'DATA',Path(tmp)):
            g.init()
            bid=g.ingest('t','第一章 雪\n风起。雪落。天晴。日出。',{})['workspace']
            j=g.enqueue(bid,1,'local')
            folder=Path(tmp)/bid/'1'/'local'; folder.mkdir(parents=True)
            png=folder/'frame1-a.png'; png.write_bytes(b'x'*10)
            mp4=folder/'episode-a.mp4'; mp4.write_bytes(b'z'*10)
            old=1_600_000_000
            import os as _os; _os.utime(mp4,(old,old))
            with g.db() as c: c.execute("update jobs set state='complete',file=? where id=?",(str(mp4),j['job']))
            r=g.sweep(keep_days=1,keep_variants=1)
            self.assertEqual(r['expired_jobs'],1)
            self.assertFalse(mp4.exists()); self.assertFalse(png.exists())
            with g.db() as c:
                self.assertEqual(c.execute('select file from jobs where id=?',(j['job'],)).fetchone()[0],'')

    def test_sweep_expires_stale_failed_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(g,'DATA',Path(tmp)):
            g.init()
            bid=g.ingest('t','第一章 雪\n风起。雪落。天晴。日出。',{})['workspace']
            j=g.enqueue(bid,1,'local')
            folder=Path(tmp)/bid/'1'/'local'; folder.mkdir(parents=True)
            png=folder/'frame1-a.png'; png.write_bytes(b'x'*10)
            import os as _os; old=1_600_000_000
            _os.utime(png,(old,old)); _os.utime(folder,(old,old))
            with g.db() as c: c.execute("update jobs set state='failed' where id=?",(j['job'],))
            g.sweep(keep_days=1)
            self.assertFalse(png.exists())

    def test_chapters_keep_every_heading(self):
        text='序章 灾星现\n大雪。\n第一章 离城\n雪停。\n番外 旧事\n多年后。'
        parts=w.chapters(text)
        self.assertEqual([p[0] for p in parts],['序章 灾星现','第一章 离城','番外 旧事'])
