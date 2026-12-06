import os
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

    def test_motion_wording_scales_with_the_shot(self):
        """One still + one seed: "subtle" measured 2.9 |dY| / 36% near-dups, strong 8.1 / 0.8%."""
        wide = w.motion_suffix({'prompt': 'Wide establishing shot of a snowy pass, night'})
        medium = w.motion_suffix({'prompt': 'Medium shot of a monk in a market'})
        close = w.motion_suffix({'prompt': 'Close-up of a woman by an oil lamp'})
        action = w.motion_suffix({'prompt': 'Close-up, then the man fights and runs'})
        self.assertIs(wide, w.MOTION_STRONG)
        self.assertIs(medium, w.MOTION_STRONG)
        self.assertIs(close, w.MOTION_STILL)
        self.assertIs(action, w.MOTION_STRONG, 'a close-up with action must not hold still')
        self.assertNotIn('subtle', w.MOTION_STRONG + w.MOTION_STILL)

    def test_motion_override_is_used_verbatim(self):
        shot = {'prompt': 'Wide shot', 'motion': 'the river floods the street'}
        self.assertEqual(w.motion_suffix(shot), '; the river floods the street')

    def test_motion_summary_flags_a_cut_but_not_a_push_in(self):
        """A mean hides the difference between "moves well" and "jumps once".

        Measured 2026-12-07: ep4 shot3 has mean |dY| 8.4 yet the model cut from the mother
        to a tree trunk at interval 34 (80.9 units, 10.4x the median). ep3/ep4 shots peak at
        1.6-3.6x their median. The stage line must say which one happened.
        """
        smooth = [3.0] * 200 + [10.5]
        cut = [7.74] * 225 + [80.86]
        still = [0.9] * 100
        self.assertFalse(w.motion_summary(smooth)['hard_cut'])
        flagged = w.motion_summary(cut)
        self.assertTrue(flagged['hard_cut'])
        self.assertEqual(flagged['peak_at'], 226)
        self.assertFalse(w.motion_summary(still)['hard_cut'])
        self.assertIsNone(w.motion_summary([]))
        self.assertEqual(w.motion_summary(smooth)['mean'], 3.04)

    def test_h3_frame_grid(self):
        for sec, expected in ((3.0,124),(5.0,141),(8.0,209),(20.0,362)):
            self.assertEqual(w.h3_frames(sec), expected, sec)
        self.assertLessEqual(w.h3_frames(3.0), w.h3_frames(8.0))
        self.assertEqual(w.h3_frames(6.0) % 17, 5)

    def test_raw_clip_key_covers_every_render_input(self):
        """h3raw-* is the "may I reuse the bytes on disk?" key, so it must move with anything
        that changes the pixels -- and must not move with the voice timing.

        Regression: e73d818 appended the prompt to the segment recipe and the raw key was
        ``digest(recipe[:-4])``, so it silently stopped covering the prompt, the render tag,
        the model and the steps. Bumping H3_RENDER_TAG then re-fitted the stale clip instead
        of re-rendering it.
        """
        shot = {'prompt': 'wide', 'seed': 'ab12'}
        base = dict(image_name='frame1-aa.png', shot=shot, fallback=False, seconds=5.0,
                    prompt_text='wide; strong clear motion')
        keys = {}

        def raw(**over):
            with patch.dict('os.environ', {'H3_RENDER_TAG': 'tiled-vae-1', 'H3_BACKEND': 'tela'}, clear=False):
                return w.digest(w.h3_raw_recipe(**{**base, **over}))

        keys['base'] = raw()
        keys['prompt'] = raw(prompt_text='wide; the river floods the street')
        with patch.dict('os.environ', {'H3_RENDER_TAG': 'tiled-vae-2'}):
            keys['tag'] = w.digest(w.h3_raw_recipe(**base))
        with patch.dict('os.environ', {'H3_STEPS': '8'}):
            keys['steps'] = w.digest(w.h3_raw_recipe(**base))
        with patch.dict('os.environ', {'H3_BACKEND': 'comfy'}):
            keys['backend'] = w.digest(w.h3_raw_recipe(**base))
        keys['seed'] = raw(shot={**shot, 'seed': 'cd34'})
        keys['frame'] = raw(image_name='frame2-aa.png')
        keys['fallback'] = raw(fallback=True)

        for name in ('prompt', 'tag', 'steps', 'backend', 'seed', 'frame', 'fallback'):
            self.assertNotEqual(keys['base'], keys[name], f'{name} must invalidate the raw clip')

        # A voice change that asks for the same 17k+5 frame count is the same render.
        self.assertEqual(keys['base'], raw(seconds=5.2))
        self.assertNotEqual(keys['base'], raw(seconds=9.0))

    def test_tela_i2v_seed_survives_binary_frame(self):
        """PNG bytes are not JSON-serialisable; the seed must be derived without json.dumps."""
        import hashlib
        seen = {}

        def fake_tela(image, prompt, width, height, frames, seed, steps):
            seen.update(seed=seed, frames=frames, bytes=len(image))
            return b'mp4'

        with patch.object(w, 'tela_ready', return_value=True), \
             patch.object(w, 'tela_h3_video', side_effect=fake_tela), \
             patch.dict('os.environ', {'H3_BACKEND': 'tela'}, clear=False):
            shot = {'scene': 'snow', 'narration': 'x', 'prompt': 'wide', 'seed': ''}
            self.assertEqual(w.h3_video(shot, b'\x89PNG\r\n', 5.0), b'mp4')
        self.assertEqual(seen['bytes'], 6)
        self.assertEqual(seen['frames'], w.h3_frames(5.0))
        self.assertEqual(seen['seed'], int(hashlib.sha256(b'\x89PNG\r\n').hexdigest()[:8], 16))

    def test_tela_render_tag_travels_with_the_request(self):
        """The server folds the tag into the job id; a mismatch would resurrect old clips."""
        import json as _json
        import urllib.request as _ur
        seen = {}

        class _Resp:
            def __init__(self, payload): self.payload = payload
            def read(self): return _json.dumps(self.payload).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class _Bytes:
            def __init__(self, payload): self.payload = payload
            def read(self): return self.payload
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout=None):
            if isinstance(req, _ur.Request):          # the POST
                seen['body'] = req.data
                return _Resp({'id': 'j1', 'status': 'queued'})
            if req.endswith('/j1'):                   # the status poll
                return _Resp({'status': 'done', 'files': {'video': '/v1/videos/j1/video.mp4'}})
            return _Bytes(b'MP4')                     # the download

        with patch.object(w.urllib.request, 'urlopen', side_effect=fake_urlopen), \
             patch.dict('os.environ', {'H3_RENDER_TAG': 'tiled-vae-9', 'TELA_CLEANUP': '0'}, clear=False):
            w.tela_h3_video(b'\x89PNG', 'p', 512, 768, 124, 1, 6)
        self.assertIn(b'name="render_tag"', seen['body'])
        self.assertIn(b'tiled-vae-9', seen['body'])

    def test_tela_lost_job_is_resubmitted(self):
        """A job that died with the server (unfinished) must be re-posted, not aborted."""
        import json as _json
        import urllib.error as _err
        import urllib.request as _ur
        calls = {'post': 0, 'get': 0}

        class _Resp:
            def __init__(self, payload): self.payload = payload
            def read(self): return _json.dumps(self.payload).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout=None):
            if isinstance(req, _ur.Request) and req.get_method() == 'POST':
                calls['post'] += 1
                return _Resp({'id': 'j%d' % calls['post'], 'status': 'queued'})
            if req.endswith('/j1'):
                calls['get'] += 1
                raise _err.HTTPError(req, 404, 'unknown job', {}, None)
            if req.endswith('/j2'):
                return _Resp({'status': 'done', 'files': {'video': '/v1/videos/j2/video.mp4'}})
            return _Resp({'status': 'done', 'files': {'video': '/v1/videos/j2/video.mp4'}})

        # the audio/video download path returns bytes, not JSON: give it its own branch
        def fake_urlopen2(req, timeout=None):
            if not isinstance(req, _ur.Request):
                if req.endswith('/video.mp4'):
                    class _B:
                        def read(self): return b'MP4'
                        def __enter__(self): return self
                        def __exit__(self, *a): return False
                    return _B()
            return fake_urlopen(req, timeout)

        with patch.object(w.urllib.request, 'urlopen', side_effect=fake_urlopen2), \
             patch.object(w.time, 'sleep', return_value=None), \
             patch.dict('os.environ', {'TELA_CLEANUP': '0'}, clear=False):
            self.assertEqual(w.tela_h3_video(b'\x89PNG', 'p', 512, 768, 124, 1, 6), b'MP4')
        self.assertEqual(calls['post'], 2, 'the lost job must be submitted again')

    def test_h3_failure_is_strict_by_default(self):
        wav = tiny_wav()
        with tempfile.TemporaryDirectory() as tmp, patch.object(w,'local_frame',return_value=b'frame'),              patch.object(w,'request',return_value=wav),              patch.object(w,'h3_video',side_effect=ValueError('boom')),              patch.dict('os.environ',{'TTS_BASE':'test','H3_ENABLE':'1'},clear=False):
            os.environ.pop('H3_FALLBACK',None)
            args=(Path(tmp),w.storyboard('风起。雪落。天晴。日出。',{}),'local',lambda *a:None)
            with self.assertRaises(ValueError) as ctx: w.episode(*args)
            self.assertIn('H3_FALLBACK',str(ctx.exception))
            self.assertFalse(list(Path(tmp).glob('shot*.mp4')))

    def test_h3_fallback_is_opt_in_and_separately_cached(self):
        wav = tiny_wav()
        def fake_ff(*args):
            Path(args[-1]).write_bytes(b'video')
        with tempfile.TemporaryDirectory() as tmp, patch.object(w,'local_frame',return_value=b'frame'),              patch.object(w,'request',return_value=wav), patch.object(w,'ff',side_effect=fake_ff),              patch.object(w,'h3_video',side_effect=ValueError('boom')),              patch.dict('os.environ',{'TTS_BASE':'test','H3_ENABLE':'1','H3_FALLBACK':'1'},clear=False):
            final=w.episode(Path(tmp),w.storyboard('风起。雪落。天晴。日出。',{}),'local',lambda *a:None)
            self.assertTrue(final.exists())
            self.assertTrue(list(Path(tmp).glob('shot*.mp4')))
        with tempfile.TemporaryDirectory() as tmp, patch.object(w,'local_frame',return_value=b'frame'),              patch.object(w,'request',return_value=wav),              patch.object(w,'h3_video',side_effect=RuntimeError('bad')),              patch.dict('os.environ',{'TTS_BASE':'test','H3_ENABLE':'1'},clear=False):
            os.environ.pop('H3_FALLBACK',None)
            with self.assertRaises(ValueError): w.episode(Path(tmp),w.storyboard('风起。雪落。天晴。日出。',{}),'local',lambda *a:None)

    def test_h3_disabled_by_default(self):
        with patch.dict('os.environ',{},clear=False):
            os.environ.pop('H3_ENABLE',None)
            self.assertFalse(w.h3_enabled())

    def test_empty_audio_rejected(self):
        with self.assertRaises(ValueError):
            w.wav_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x00\x7d\x00\x00\x00\xfa\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00')

    def test_narration_is_whole_sentences_not_a_slice(self):
        """A 6-char sentence made a 2-second shot; a bare [:60] cut mid-clause.

        Both H3's floor (124 frames = 5 s) and the TTS cadence assume a shot carries a
        complete thought, so storyboard() grows a short sample up to NARRATION_MIN_CHARS
        and narration_text() only cuts on sentence or clause boundaries.
        """
        body = ('但那是刚才。' + '就在乔子目做出了官钱许诺后，甄有义心中这才真的动摇了，'
                '他心里想到，百两黄金那得卖多少年奴隶，我实在心太善了。'
                '那男婴十分健壮，大声的哭着，身体四肢与凡人一般无二！')
        shots = w.storyboard(body, {})
        for shot in shots:
            self.assertGreaterEqual(len(shot['narration']), 20, shot['narration'])
        self.assertFalse(any(s['narration'].endswith('奴') for s in shots),
                         'a cut must not land in the middle of a word')
        self.assertTrue(any(s['narration'].startswith('但那是刚才') for s in shots),
                        'the anchor sentence must stay at the head of its shot')

    def test_author_sign_off_at_the_end_of_a_chapter_is_not_narration(self):
        """The last line of a chapter is often "（一更完毕…书评区留言，多谢大家）".

        None of the old META words matched it, so it was read aloud as the closing shot of
        several episodes (measured on 2026-12-07, ch7 of the sample novel).
        """
        body = ('这是一个妖魔横行的乱世，人们对此早已习以为常。'
                '刘伯伦点了点头，然后苦笑道：“可能是吧。”'
                '（一更完毕，大家多多支持，另现在大家看到的只是初稿，'
                '欢迎大家踊跃在书评区留言，多谢大家。）')
        shots = w.storyboard(body, {})
        for shot in shots:
            self.assertNotIn('更完毕', shot['narration'])
            self.assertNotIn('书评区', shot['narration'])
            self.assertNotIn('多谢大家', shot['narration'])
        self.assertTrue(any('妖魔横行' in s['narration'] for s in shots))

    def test_tone_marked_pinyin_is_restored_before_tts(self):
        """Repost sites swap sensitive hanzi for tone-marked pinyin; TTS would read it as English.

        Measured on ch7 of the sample novel: "唯有龙xìng最yín" and "刘伯伦生xìng豪爽" were
        sent to TTS verbatim as the opening shots of the episode.
        """
        self.assertEqual(w.recover_pinyin('唯有龙xìng最yín。'), '唯有龙性最淫。')
        self.assertEqual(w.recover_pinyin('刘伯伦生xìng豪爽'), '刘伯伦生性豪爽')
        self.assertEqual(w.recover_pinyin('在yīn间地府，rì子艰难'), '在阴间地府，日子艰难')
        self.assertEqual(w.recover_pinyin('完全dú lì的一篇故事'), '完全独立的一篇故事')
        self.assertEqual(w.recover_pinyin('大殿zhōng yāng'), '大殿中央')
        self.assertEqual(w.recover_pinyin('风sāo，地xué，刺jī'), '风骚，地穴，刺激')
        self.assertEqual(w.recover_pinyin('吃的是sū脆的烤蝎子'), '吃的是酥脆的烤蝎子')
        # 英文正文与已有的中文不得被改写
        self.assertEqual(w.recover_pinyin('yes ok fine, natural light'), 'yes ok fine, natural light')
        self.assertEqual(w.recover_pinyin('他笑眯眯的说道'), '他笑眯眯的说道')
        self.assertEqual(w.recover_pinyin('是的，没有别的'), '是的，没有别的')

    def test_narration_text_prefers_sentence_then_clause_boundaries(self):
        long_one = '第一句话说完了。第二句话还没说完就超过限制了所以只能在这里截断它'
        out = w.narration_text([long_one], limit=14)
        self.assertEqual(out, '第一句话说完了。')
        out2 = w.narration_text(['甲乙丙丁，戊己庚辛壬癸，子丑寅卯辰巳午未'], limit=10)
        self.assertEqual(out2, '甲乙丙丁')
        self.assertEqual(w.narration_text(['就是。'], limit=60), '就是。')
        self.assertEqual(w.narration_text(['  '], limit=60), '画面渐暗。')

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
