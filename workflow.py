import base64
import wave
import io
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path


def digest(x):
    return hashlib.sha256(json.dumps(x, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def chapters(text):
    text = text.replace('\r\n', '\n').strip('\ufeff \n')
    headings = list(re.finditer(r'(?m)^\s*((?:第[零〇一二三四五六七八九十百千万两\d]+[章回节卷]|序章|卷首语|楔子|尾声|番外|Chapter\s+\d+)\s*[^\n]{0,60})$', text, re.I))
    parts = []
    pos, title = 0, '开篇'
    for h in headings:
        if text[pos:h.start()].strip():
            parts.append((title, text[pos:h.start()].strip()))
        title, pos = h[1].strip(), h.end()
    if text[pos:].strip():
        parts.append((title, text[pos:].strip()))
    if not headings:
        parts = [(f'第{i//3200+1}节', text[i:i+3200]) for i in range(0,len(text),3200)]
    return parts


def storyboard(body, cast):
    # 只取含中文的最短完整句，避免把括号、符号和空句送进配音
    sentences = [s.strip() for s in re.findall(r'[^。！？!?\n]+[。！？!?]?[”」』]?', body) if re.search(r'[\u4e00-\u9fff]', s)]
    if not sentences:
        raise ValueError('章节无正文')
    names = re.findall(r'([\u4e00-\u9fff]{2,3})(?:低声说|回答道|问道|说道|答道)', body)
    people = {**{n:{} for n in names}, **cast}
    shots = []
    for i in range(4):
        j = i * (len(sentences)-1) // 3
        scene = sentences[j][:180]
        roles = [n for n,p in people.items() if any(a in scene for a in [n,*p.get('aliases',[])])]
        speaker = next((n for n in roles if re.search(re.escape(n)+r'.{0,4}(?:问|答|说|道)[：:，,]?\s*[“「]', scene)), None)
        spoken = re.sub(r'[（）()「」『』“”"「」]', '', scene)[:60].strip() or '画面渐暗。'
        shots.append(dict(scene=scene, narration=spoken, cast=roles,
                          appearance=[people[n].get('appearance','') for n in roles],
                          voice=people.get(speaker,{}).get('voice','narrator')))
    return shots


def request(url, payload=None, key=''):
    headers = {'Content-Type':'application/json'}
    if key:
        headers['Authorization'] = 'Bearer '+key
    req = urllib.request.Request(url, None if payload is None else json.dumps(payload).encode(),headers)
    with urllib.request.urlopen(req, timeout=420) as r:
        return r.read()


def frame_prompt(shot):
    return shot['scene']+'。人物设定：'+'；'.join(shot['appearance'])


def sheet(shots):
    prompt = ('Create an exactly 2 by 2 borderless storyboard, four equal panels in reading order. '
              'Chinese period film, natural anatomy, physically grounded light, historically coherent costumes; '
              'same actor and clothes across cuts, distinct shot sizes, no lettering.\n' +
              '\n'.join(f'{i+1}. {frame_prompt(s)}' for i,s in enumerate(shots)))
    data = json.loads(request(os.environ['IMAGE_BASE'].rstrip('/')+'/images/generations',
        dict(model=os.environ['IMAGE_MODEL'],n=1,size='1024x1536',prompt=prompt), os.environ['IMAGE_KEY']))
    return base64.b64decode(data['data'][0]['b64_json'],validate=True)


def local_frame(shot):
    base,key = os.environ['COMFY_BASE'].rstrip('/'),os.environ['COMFY_KEY']
    def node(kind, **inputs): return dict(class_type=kind,inputs=inputs)
    wf={'1':node('DiffusersLoader',model_path=os.environ['COMFY_MODEL']),
        '2':node('CLIPSetLastLayer',clip=['1',1],stop_at_clip_layer=-2),
        '3':node('CLIPTextEncode',clip=['2',0],text='cinematic chinese ink painting, '+frame_prompt(shot)),
        '4':node('CLIPTextEncode',clip=['2',0],text='text, watermark, signature, modern clothing'),
        '5':node('EmptyLatentImage',width=832,height=1216,batch_size=1),
        '6':node('KSampler',model=['1',0],positive=['3',0],negative=['4',0],latent_image=['5',0],seed=int(digest(shot)[:8],16),steps=26,cfg=6,sampler_name='euler_ancestral',scheduler='normal',denoise=1),
        '7':node('VAEDecode',samples=['6',0],vae=['1',2]),'8':node('SaveImage',images=['7',0],filename_prefix='novel-gateway')}
    pid=json.loads(request(base+'/prompt',{'prompt':wf},key))['prompt_id']
    for _ in range(600):
        h=json.loads(request(base+'/history/'+pid,key=key)).get(pid,{})
        if h.get('status',{}).get('status_str')=='error': raise ValueError('ComfyUI 生成失败')
        if h.get('outputs',{}).get('8'):
            image=h['outputs']['8']['images'][0]
            return request(base+'/view?'+urllib.parse.urlencode(image),key=key)
        time.sleep(2)
    raise TimeoutError('ComfyUI 等待超时')


def wav_bytes(payload):
    try:
        with wave.open(io.BytesIO(payload)) as wav:
            if wav.getnframes() < wav.getframerate() // 2: raise ValueError()
            wav.readframes(1)
    except Exception:
        raise ValueError('TTS 返回的音频为空或损坏')
    return payload


def wav_seconds(path):
    with wave.open(str(path)) as wav: return wav.getnframes()/wav.getframerate()


def ff(*args):
    subprocess.run(['ffmpeg','-nostdin','-y','-loglevel','error','-filter_threads','1',*map(str,args)], check=True,timeout=900)


def episode(folder, shots, provider, report):
    folder.mkdir(parents=True,exist_ok=True)
    done=0
    total=14 if provider=='gpt' else 13
    def step(kind, ext, recipe, produce):
        nonlocal done
        path=folder/(kind+'-'+digest(recipe)[:24]+ext)
        report(done,total,kind)
        if not path.exists():
            tmp=path.with_suffix('.partial'+ext)
            result=produce(tmp)
            if isinstance(result,bytes): tmp.write_bytes(result)
            if not tmp.is_file() or not tmp.stat().st_size: raise ValueError('空产物: '+kind)
            tmp.replace(path)
        done+=1
        return path
    board=None
    if provider=='gpt':
        board=step('board','.png',[os.getenv('IMAGE_MODEL'),[frame_prompt(s) for s in shots]],lambda _:sheet(shots))
    segments=[]
    for i,s in enumerate(shots):
        crop=f'crop=iw/2:ih/2:{i%2}*iw/2:{i//2}*ih/2'
        img=step(f'frame{i+1}','.png',[board.name if board else os.getenv('COMFY_MODEL'),frame_prompt(s)],
                 lambda p:ff('-i',board,'-vf',crop,'-frames:v',1,p) if board else local_frame(s))
        voices=json.loads(os.getenv('VOICE_PROFILES','{}'))
        if s['voice']!='narrator' and s['voice'] not in voices: raise ValueError('未配置角色音色: '+s['voice'])
        profile=voices.get(s['voice'],{})
        wav=step(f'voice{i+1}','.wav',[s['narration'],s['voice'],profile],lambda _:request(os.environ['TTS_BASE'].rstrip('/')+'/',
                 dict(profile,text=s['narration'],text_language='zh')))
        seconds=wav_seconds(wav)
        segments.append(step(f'shot{i+1}','.mp4',[img.name,wav.name,seconds],lambda p:ff('-loop','1','-framerate','24','-i',img,'-i',wav,
                 '-vf','scale=512:768:force_original_aspect_ratio=increase,crop=512:768,setsar=1','-t',f'{seconds:.2f}','-threads','2','-c:v','libx264','-preset','veryfast','-pix_fmt','yuv420p','-c:a','aac','-ar','32000','-ac','1',p)))
    listing=folder/'concat.txt'; listing.write_text(''.join(f"file '{p.name}'\n" for p in segments))
    final=step('episode','.mp4',[p.name for p in segments],lambda p:ff('-f','concat','-safe','1','-i',listing,'-c','copy','-movflags','+faststart',p))
    report(total,total,'complete'); return final
