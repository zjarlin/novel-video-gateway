import base64
import wave
import io
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def digest(x):
    return hashlib.sha256(json.dumps(x, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def chapters(text):
    text = text.replace('\r\n', '\n').strip('\ufeff \n')
    headings = list(re.finditer(r'(?m)^\s*((?:第[零〇一二三四五六七八九十百千万两\d]+[章回节卷]|序章|终章|卷首语|楔子|引子|前言|后记|尾声|番外|Chapter\s+\d+)\s*[^\n]{0,60})$', text, re.I))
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


META = re.compile(r'(求收藏|求订阅|求推荐|求月票|求点击|求票|打赏|本章未完|点击下一页|新书开篇|新书上传|'
                   r'感谢.{0,12}(打赏|支持)|作者的话|更新说明|PS[:：]|ps[:：]|请多多支持|'
                   r'起点中文网|纵横中文网|创世中文网|QQ阅读|手机用户请|全文阅读|'
                   r'[一两三四五六七八九十\d]\s*更[，,。！!]|今r[iì]|明r[iì]|晚上还有|'
                   r'推荐票|月票|收藏本书|加入书架|章节报错|手机版阅读|'
                   # 作者贴在章节末尾的感言：「（一更完毕，大家多多支持…书评区留言，多谢大家）」
                   # 不含上一行的任何词，于是被当成正文念出来（2026-12-07 实测 ep7 shot4）。
                   r'更完毕|多谢大家|多多支持|拜谢|初稿|书评区|明天继续|求推荐|点击多多)')
NAME_VERB = re.compile(r'([\u4e00-\u9fff]{2,3})(?:低声说|低声问道|回答道|回答|问道|问说|说道|笑道|喊道|答道|叹道|喝道|叫道)')


def clean_name(word):
    # 「那和尚说」抓到的是「那和尚」，指标词要剥掉
    for prefix in ('那', '这', '此', '该', '其'):
        if len(word) > 2 and word.startswith(prefix):
            word = word[1:]
    return word if len(word) >= 2 else ''


def usable(sentence):
    text = sentence.strip().strip('（）()').strip()
    return bool(text) and bool(re.search(r'[\u4e00-\u9fff]', text)) and not META.search(text)


NARRATION_MIN_CHARS = int(os.getenv('NOVEL_NARRATION_MIN', '34'))


# 转载站常把敏感词写成带声调的拼音（龙xìng、生xìng、yīn间、rì子），TTS 会把它们
# 当作英文音节念出来，字幕也是一串乱码。按上下文还原；只认带声调的写法，正常英文不受影响。
# 有歧义的单字（娇/叫、妓/记、蜜/密）用相邻汉字做 bigram，避免把「是的」改成「侍的」。
_PINYIN_FIX = [
    (r'xì\s+ng', '性'), (r'chéng\s+rén', '成人'), (r'dú\s+lì', '独立'),
    (r'zì\s+yóu', '自由'), (r'zhōng\s+yāng', '中央'),
    ('zhongyāng', '中央'), ('zhōngyāng', '中央'), ('zìyou', '自由'),
    ('míhún', '迷魂'), ('chéngrén', '成人'), ('tǐngtǐng', '挺挺'), ('yòuhuò', '诱惑'),
    ('sèméngméng', '色蒙蒙'), ('dàngdàng', '荡荡'), ('mímí', '迷迷'), ('sèsè', '色色'),
    ('chūnsè', '春色'), ('dìdū', '帝都'), ('nǎinǎi', '奶奶'), ('仈jiǔ', '八九'),
    ('蛊huò', '蛊惑'), ('疑huò', '疑惑'),
    ('风sāo', '风骚'), ('sāo动', '骚动'),
    ('cāo纵', '操纵'), ('cāo控', '操控'), ('cāo心', '操心'),
    ('地xué', '地穴'), ('太阳xué', '太阳穴'),
    ('刺jī', '刺激'), ('jī动', '激动'),
    ('贪yù', '贪欲'), ('保护yù', '保护欲'), ('头痛yù裂', '头痛欲裂'),
    ('利yòu', '利诱'), ('随bō逐流', '随波逐流'), ('媳fù', '媳妇'), ('朱chún', '朱唇'),
    ('jǐng惕', '警惕'), ('shì女', '侍女'), ('shì卫', '侍卫'), ('jì院', '妓院'),
    ('甜mì', '甜蜜'), ('花mì', '花蜜'),
    ('nǎi茶', '奶茶'), ('马nǎi', '马奶'), ('小nǎi猫', '小奶猫'),
    ('钟rǔ石', '钟乳石'), ('rǔ沟', '乳沟'), ('sū脆', '酥脆'), ('sū麻', '酥麻'),
    ('jiāo小', '娇小'), ('jiāo蛮', '娇蛮'), ('jiāo喝', '叫喝'),
    # 单字已经是拼音、只留下相邻汉字做消歧：蠢蠢yù动、寡fù、tiǎn嘴唇、jiān笑、yòu人、
    # bō光、自sī、kù脚、jǐng觉、歌jì、jiāo笑（2026-12-07 全书 379 章扫描后仅剩这些）。
    ('yù动', '欲动'), ('fù鞭', '妇鞭'), ('tiǎn了', '舔了'), ('jiān笑', '奸笑'),
    ('yòu人', '诱人'), ('bō光', '波光'), ('自sī', '自私'), ('kù脚', '裤脚'),
    ('jǐng觉', '警觉'), ('歌jì', '歌妓'), ('jiāo笑', '娇笑'),
    ('爱yù', '爱欲'), ('贵fù', '贵妇'), ('舔了tiǎn嘴唇', '舔了舔嘴唇'), ('民jiān', '民间'),
    ('kù子', '裤子'), ('bō澜', '波澜'), ('窃窃sī语', '窃窃私语'), ('yòu饵', '诱饵'),
    ('jǐng告', '警告'), ('娼jì', '娼妓'),
    ('寡yù', '寡欲'), ('舔了tiǎn', '舔了舔'), ('行云jiān', '行云奸'), ('奔bō', '奔波'),
    ('引yòu', '引诱'), ('kù带', '裤带'), ('jǐng示', '警示'),
    # 还有一个「舔了tiǎn」：原文是「又舔了tiǎn嘴唇」，前面的替换已经吃掉了一个词，
    # 剩下的这个只能靠更长的上下文；yù言又止、jiān贼同理。
    ('tiǎn嘴唇', '舔嘴唇'), ('yù言又止', '欲言又止'), ('jiān贼', '奸贼'), ('舔了tiǎn', '舔了舔'),
    ('情yù', '情欲'), ('三yù', '三欲'), ('yù修', '欲修'), ('风雨yù来', '风雨欲来'),
    ('yīn', '阴'), ('rì', '日'), ('sè', '色'), ('xìng', '性'), ('jīng', '精'),
    ('lù', '露'), ('hún', '魂'), ('shè', '射'), ('mō', '摸'), ('jī', '激'),
    ('xué', '穴'), ('sāo', '骚'), ('cāo', '操'), ('tǐng', '挺'), ('chuáng', '床'),
    ('cháo', '潮'), ('dàng', '荡'), ('mí', '迷'), ('tuǐ', '腿'), ('xiōng', '胸'),
    ('huò', '惑'), ('chūn', '春'), ('chún', '唇'), ('yín', '淫'), ('méng', '蒙'),
    ('dú', '独'), ('lì', '立'), ('liáo', '撩'), ('jiǔ', '九'), ('nèn', '嫩'), ('luǒ', '裸'),
]
_PINYIN_RE = re.compile('|'.join('(?:%s)' % k for k, _ in sorted(_PINYIN_FIX, key=lambda kv: -len(kv[0]))))
# 键里可能有 `\s+` 这类正则片段，匹配到的文本里则可能是真空格：两边都去掉空白再比，
# 拼音内部本来就不该有空格。
_KEY_STRIP = re.compile(r'\\s[*+]|\s')
def _pin_key(text):
    return _KEY_STRIP.sub('', text)

_PINYIN_MAP = {_pin_key(k): v for k, v in _PINYIN_FIX}


def recover_pinyin(text):
    """Restore tone-marked pinyin that pirate chapter dumps use in place of hanzi."""
    return _PINYIN_RE.sub(lambda m: _PINYIN_MAP.get(_pin_key(m.group(0)), m.group(0)), text)


def narration_text(block, limit=60):
    """One narrator line out of the shot's sentences, cut at a sentence end, not mid-word.

    A bare ``[:60]`` used to slice through the middle of a clause ("百两黄金那得卖多少年奴"),
    which TTS reads as a truncated word and the subtitles show as a broken line. Keep whole
    sentences up to the limit; if a single sentence is longer than that, cut it at a comma so
    the audio still ends somewhere that sounds deliberate.
    """
    text = re.sub(r'[（）()「」『』“”"“”]', '', ''.join(block)).strip(' ，,、;；:：')
    text = recover_pinyin(text)
    if not text:
        return '画面渐暗。'
    if len(text) <= limit:
        return text
    head = text[:limit]
    floor = max(1, limit // 3)
    cut = max(head.rfind(ch) for ch in '。！？!?')
    if cut >= floor:
        return head[:cut + 1]
    cut = max(head.rfind(ch) for ch in '，,、；;')
    if cut >= floor:
        return head[:cut]
    return head


def storyboard(body, cast):
    # 只取含中文的完整句，剔除作者的话、求票、站点广告等元信息，避免污染配音与画面
    sentences = [t for s in re.findall(r'[^。！？!?\n]+[。！？!?]?[”」』]?', body) if usable(s) for t in [s.strip()]]
    if not sentences:
        raise ValueError('章节无正文')
    # 四格按句号均匀取点，但单句往往只有六七个字（「但那是刚才。」）：照抄会让一格只有
    # 2 秒旁白，而 H3 一镜最少 124 帧（5 秒），等于白烧一镜。取样句后继续往后收句，
    # 直到旁白够 NARRATION_MIN_CHARS 字或碰到下一格，保证每格讲得完一件事。
    names = [n for n in (clean_name(w) for w in NAME_VERB.findall(body)) if n]
    people = {**{n:{} for n in names}, **cast}
    anchors = [i * (len(sentences)-1) // 3 for i in range(4)] + [len(sentences)]
    shots = []
    pos = 0                      # where the previous shot stopped: shots must not overlap
    for i in range(4):
        j, stop = max(anchors[i], pos), anchors[i+1]
        j = min(j, len(sentences)-1)
        block = [sentences[j]]
        k = j + 1
        while k < len(sentences) and (k < stop or len(''.join(block)) < NARRATION_MIN_CHARS):
            block.append(sentences[k]); k += 1
        pos = k
        scene = ''.join(block)[:180]
        roles = [n for n,p in people.items() if any(a in scene for a in [n,*p.get('aliases',[])])]
        speaker = next((n for n in roles if re.search(re.escape(n)+r'.{0,4}(?:问|答|说|道)[：:，,]?\s*[“「]', scene)), None)
        spoken = narration_text(block)
        shots.append(dict(scene=scene, narration=spoken, cast=roles,
                          appearance=[people[n].get('appearance','') for n in roles],
                          voice=people.get(speaker,{}).get('voice','narrator')))
    return shots


NOT_NAME = set('''然后 随后 对着 看着 笑着 说着 此时 如今 忽然 突然 立刻 马上 缓缓 慢慢 轻轻 淡淡
冷冷 静静 默默 微微 匆匆 连忙 急忙 赶紧 当下 顿时 随即 继而 接着 于是 所以 但是 可是 不过 而且 同时 一同 一起 各自
并且 因为 如果 虽然 即便 只要 只有 刚刚 刚才 现在 以前 之后 之前 心中 心里 眼中 脸上 声音 语气
目光 神色 表情 闻言 随即 当下 不由 不由 只得 只好 竟然 居然 果然 依然 仍旧 依旧 仍然 始终 一直
哈哈大笑 哈哈 一声 一边 一头 一脸 一身 一时 一天 双手 众人 众人 所有人 大家 自己 对方 对方'''.split())
NAME_BAD = set('的地得着了过吗呢吧啊呀哦嗯哈么这那么很挺太更最又还也都在有没不')
NAME_PREFIX = tuple('便后对只才也又就正却都还并而且但然则因所被把让给跟和与及之其此该那这向从朝冲为以于至冷忙见')
NAME_SUFFIX = ('开口','轻声','低声','沉声','大声','小声','一声','冷声','缓缓','慢慢','淡淡','笑着','冷','忙','见',
               '说着','看着','的话','语气','声音','神色','表情','目光','脸上','眼中','心中','心里')


def is_name(word):
    if word in NOT_NAME or len(word) < 2: return False
    if any(ch in NAME_BAD for ch in word): return False
    if word.startswith(NAME_PREFIX) or word.endswith(NAME_SUFFIX): return False
    return True


def suggest_cast(text, limit=12):
    # 只统计有明确说话动作、且不像副词/虚词的名字，避免把「然后说道」当成人物
    counts = {}
    for raw in NAME_VERB.findall(text):
        name = clean_name(raw)
        if name and is_name(name): counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{'name': n, 'mentions': c} for n, c in ranked[:limit]]


def request(url, payload=None, key=''):
    headers = {'Content-Type':'application/json'}
    if key:
        headers['Authorization'] = 'Bearer '+key
    req = urllib.request.Request(url, None if payload is None else json.dumps(payload).encode(),headers)
    with urllib.request.urlopen(req, timeout=420) as r:
        return r.read()


SHOT_SIZES = ('wide establishing shot', 'medium shot', 'close-up', 'low angle medium shot')


def frame_prompt(shot):
    if shot.get('prompt'):
        return shot['prompt']
    # 没有英文提示时不要塞中文原文：SDXL 会把中文当成噪声，退化成抽象水墨。
    roles = ', '.join(a for a in shot['appearance'] if a)
    size = SHOT_SIZES[int(digest(shot['scene'])[:8], 16) % len(SHOT_SIZES)]
    base = size + ', cinematic still, ancient Chinese period setting, natural window light, film grain'
    return base + (', ' + roles if roles else '')


def sheet(shots):
    prompt = ('Create an exactly 2 by 2 borderless storyboard, four equal panels in reading order. '
              'Chinese period film, natural anatomy, physically grounded light, historically coherent costumes; '
              'same actor and clothes across cuts, distinct shot sizes, no lettering.\n' +
              '\n'.join(f'{i+1}. {frame_prompt(s)}' for i,s in enumerate(shots)))
    data = json.loads(request(os.environ['IMAGE_BASE'].rstrip('/')+'/images/generations',
        dict(model=os.environ['IMAGE_MODEL'],n=1,size='1024x1536',prompt=prompt), os.environ['IMAGE_KEY']))
    return base64.b64decode(data['data'][0]['b64_json'],validate=True)


# 写实摄影底模（CyberRealistic / RealVisXL 一类，SDXL 架构）吃自然语言，不吃 booru 标签。
# 之前那套 1boy/1girl/male focus 是给 NoobAI 这种二次元底模的补丁，对写实模型只会把画面拉成插画，已移除。
# 默认写实摄影风格（另一个会话的改动）。COMFY_STYLE 可整体覆盖，用来复现旧缓存或做 A/B。
# 注意：风格串参与帧缓存键，换风格会让旧的帧/片段缓存全部失效（等价于换一个变体）。
LOCAL_STYLE = os.getenv('COMFY_STYLE') or (
    "photorealistic cinematic film still, ancient Chinese period drama, natural skin texture, "
    "physically accurate light, shallow depth of field, 35mm lens, subtle grain, "
    "historically coherent hanfu costume, real human proportions, ")
LEGACY_STYLE = ("masterpiece, best quality, very aesthetic, cinematic lighting, detailed background, "
                "chinese clothes, hanfu, ancient china, realistic proportions, human, ")


MALE_WORDS = ('man', 'men', 'boy', 'male', 'elderly', 'old ', 'scholar', 'king', 'emperor', 'monk',
              'priest', 'general', 'soldier', 'father', 'brother', 'husband', 'lord', 'master',
              'disciple', 'astronomer', 'official', 'servant', 'guard', 'bandit', 'taoist')
FEMALE_WORDS = ('woman', 'women', 'girl', 'female', 'lady', 'queen', 'princess', 'mother', 'sister',
                'wife', 'concubine', 'maid', 'nun', 'goddess')


def local_subject(text, scene=""):
    # 写实模型按语义理解主体，这里只用自然语言把年龄/性别钉住，不再用 danbooru 标签。
    low = text.lower()
    male = sum(low.count(w) for w in MALE_WORDS)
    female = sum(low.count(w) for w in FEMALE_WORDS)
    if male and male >= female:
        if any(w in low for w in ("elderly", "old man", "old scholar", "grey beard", "white beard")):
            return "an elderly man with a weathered wrinkled face and a grey beard, "
        return "a man, "
    if female:
        return "a woman, "
    return ""


LOCAL_NEGATIVE = ("anime, manga, cartoon, illustration, 2d, cel shading, cgi, 3d render, digital painting, "
                  "airbrushed skin, plastic skin, doll-like face, big anime eyes, worst quality, low quality, "
                  "lowres, blurry, jpeg artifacts, text, watermark, signature, username, logo, "
                  "deformed anatomy, extra digits, bad hands, fused fingers, extra limbs, "
                  "modern clothing, zippers, plastic objects, oversized breasts, chibi, furry, anthro, "
                  "animal head, animal ears, tail, muzzle")


def local_frame(shot):
    base,key = os.environ['COMFY_BASE'].rstrip('/'),os.environ['COMFY_KEY']
    def node(kind, **inputs): return dict(class_type=kind,inputs=inputs)
    wf={'1':node('DiffusersLoader',model_path=os.environ['COMFY_MODEL']),
        '3':node('CLIPTextEncode',clip=['1',1],text=LOCAL_STYLE+local_subject(frame_prompt(shot))+frame_prompt(shot)),
        '4':node('CLIPTextEncode',clip=['1',1],text=LOCAL_NEGATIVE),
        '5':node('EmptyLatentImage',width=832,height=1216,batch_size=1),
        '6':node('KSampler',model=['1',0],positive=['3',0],negative=['4',0],latent_image=['5',0],seed=int(shot.get('seed') or digest(shot)[:8],16),steps=28,cfg=int(os.getenv("COMFY_CFG","5")),sampler_name='euler_ancestral',scheduler='normal',denoise=1),
        '7':node('VAEDecode',samples=['6',0],vae=['1',2]),'8':node('SaveImage',images=['7',0],filename_prefix='novel-gateway')}
    busy=int(os.getenv('COMFY_BUSY_SECONDS','0'))
    if busy:
        q=json.loads(request(base+'/queue',key=key))
        if len(q.get('queue_running',[]))+len(q.get('queue_pending',[]))>busy:
            raise ValueError(f'ComfyUI 队列已有 {len(q.get("queue_running",[]))+len(q.get("queue_pending",[]))} 个任务，超过 COMFY_BUSY_SECONDS={busy}，稍后重试')
    pid=json.loads(request(base+'/prompt',{'prompt':wf},key))['prompt_id']
    deadline=time.time()+float(os.getenv('COMFY_WAIT_SECONDS','900'))
    while time.time()<deadline:
        h=json.loads(request(base+'/history/'+pid,key=key)).get(pid,{})
        if h.get('status',{}).get('status_str')=='error': raise ValueError('ComfyUI 生成失败')
        if h.get('outputs',{}).get('8'):
            image=h['outputs']['8']['images'][0]
            return request(base+'/view?'+urllib.parse.urlencode(image),key=key)
        time.sleep(2)
    raise TimeoutError('ComfyUI 排队超时（COMFY_WAIT_SECONDS）')


H3_UNET = 'minimax_h3_fl2va_pruned_int8_convrot.safetensors'
H3_CLIP = 'qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors'
H3_VAE = 'minimax_h3_video_vae_int8_convrot.safetensors'
H3_AVAE = 'minimax_h3_audio_vae_fp32.safetensors'
H3_LORA = 'minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors'
# Controlled A/B on one keyframe, seed 4242, 124 frames (2026-12-07):
#   "subtle natural motion, slow camera push-in"  -> mean |dY| 2.92, 35.8% near-duplicates
#   "strong motion, pushes in briskly and pans..." -> mean |dY| 8.07,  0.8% near-duplicates
# Same seed, same frame: the wording alone is the difference between "moving" and "a still
# that flickers". H3 renders what the sentence asks for; a wide landscape with "subtle" reads
# as a frozen frame even though no two frames are identical. Keep "subtle" only for shots that
# genuinely should barely move (a face by a lamp), and even then name one concrete motion.
MOTION_SUFFIX = ('; the camera pushes in slowly and keeps moving, wind pushes the hair and cloth, '
                 'snow drives through the frame from the left, the branches sway, no text')
# For shots with a person or an object in frame: something must visibly change.
MOTION_STRONG = ('; strong clear motion, the camera pushes in and pans across the scene, '
                 'the subject turns and moves with visible effort, loose cloth and hair are '
                 'blown by the wind, snow and dust sweep through the foreground, no text')
# A shot that deliberately holds still; still gets one concrete motion so it is not a freeze.
MOTION_STILL = ('; the camera drifts very slowly to the side, the subject breathes and blinks, '
                'the lamp flame flickers and shadows shift across the wall, fine snow drifts '
                'in the air, no text')


def motion_suffix(shot):
    """Pick the motion wording for a shot: explicit per-shot override, else by shot kind."""
    explicit = (shot.get('motion') or '').strip()
    if explicit:
        return '; ' + explicit
    text = (frame_prompt(shot) or '').lower()
    # A close-up holds the frame by nature; everything else (wide, medium, action) needs the
    # strong wording, because "subtle" measured 2.9 |dY| with 36% near-duplicates above.
    if any(k in text for k in ('close-up', 'close up', 'portrait')) and \
            not any(k in text for k in ('wide', 'establishing', 'action', 'fights', 'runs')):
        return MOTION_STILL
    return MOTION_STRONG


def h3_enabled():
    return os.getenv('H3_ENABLE', '').lower() in ('1', 'true', 'yes')


def h3_frames(seconds):
    """把旁白时长换成模型训练过的 17k+5 帧网格，限制在 124..362（约 5..15 秒）。"""
    raw = max(124, min(362, int(float(seconds) * 24) + 12))
    return ((raw - 5 + 16) // 17) * 17 + 5


def multipart_upload(name, data, base, key):
    boundary = '----novel' + digest([name, len(data)])[:16]
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode() + data + b'\r\n'
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue\r\n').encode()
    body += f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(base + '/upload/image', body,
        {'Content-Type': 'multipart/form-data; boundary=' + boundary, 'Authorization': 'Bearer ' + key})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())['name']


def h3_fallback():
    """默认不降级：H3 失败就让整集失败并保留已完成的帧/配音，避免静帧冒充动态成片。
    只有显式 H3_FALLBACK=1 才允许回退静帧，且回退产物使用独立缓存键，之后严格重试会重新生成。"""
    return os.getenv('H3_FALLBACK', '').lower() in ('1', 'true', 'yes')



TELA_BASE = os.getenv('TELA_BASE', 'http://127.0.0.1:8032')
TELA_START = os.getenv('TELA_START', '')          # shell command that launches `tela-rocm serve`
TELA_HEALTH_TIMEOUT = int(os.getenv('TELA_HEALTH_TIMEOUT', '600'))


def tela_ready(wait=True):
    """True when the tela job API answers /health; with TELA_START, boot it once and wait."""
    import urllib.error
    deadline = time.time() + TELA_HEALTH_TIMEOUT
    started = False
    while True:
        try:
            with urllib.request.urlopen(TELA_BASE + '/health', timeout=5) as r:
                return json.loads(r.read()).get('ok', False)
        except Exception:
            if not wait or time.time() > deadline:
                return False
        if TELA_START and not started:
            subprocess.Popen(TELA_START, shell=True)
            started = True
        time.sleep(2)


def tela_render_tag():
    """Everything that changes the pixels of a tela render, without the conditioning image.

    Server and caller must agree on it: tela folds it into the job id, so bumping the tag
    (or upgrading the decode path) makes the old server-side artefact unreachable instead
    of being silently reused.
    """
    # H3_RENDER_TAG is the single documented knob for "the decode path changed"; it already
    # gates the local segment cache, so folding it here keeps both sides in step.
    return '|'.join((os.getenv('H3_RENDER_TAG', 'tiled-vae-1'), str(H3_UNET),
                     os.getenv('H3_STEPS', '6')))


def tela_h3_video(image, prompt, width, height, length, seed, steps):
    """POST a first-frame i2v job, poll it, return the mp4 bytes.

    The POST is idempotent on the server (the job id is a hash of the request), which is what
    makes a retry cheap: if the clip was already rendered, the server answers ``done`` and we
    only download it; if it is still rendering, it answers ``running`` and we attach to it.
    Without that, restarting this gateway threw away up to 35 minutes of DCU time per shot --
    measured on 2026-12-07, when job 0fa0d0bf81764387 finished at 01:41 and the same shot was
    re-rendered from scratch at 01:54.
    """
    render_tag = tela_render_tag()
    boundary = '----tela' + digest([len(image), prompt])[:16]
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="frame.png"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode() + image + b'\r\n'
    for k, v in (('prompt', prompt), ('width', width), ('height', height),
                 ('frames', length), ('seed', seed), ('steps', steps),
                 ('render_tag', render_tag)):
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode()
    body += f'--{boundary}--\r\n'.encode()
    req = urllib.request.Request(TELA_BASE + '/v1/videos/i2v', body,
                                 {'Content-Type': 'multipart/form-data; boundary=' + boundary})
    with urllib.request.urlopen(req, timeout=180) as r:
        job = json.loads(r.read())['id']
    deadline = time.time() + float(os.getenv('TELA_WAIT_SECONDS', '3600'))
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(TELA_BASE + '/v1/videos/' + job, timeout=30) as r:
                st = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            # The job was lost with the server process (only possible for a job that had not
            # finished: a finished one is rebuilt from disk). Re-submit rather than abort.
            with urllib.request.urlopen(req, timeout=180) as r:
                job = json.loads(r.read())['id']
            time.sleep(5)
            continue
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            # tela restarts (or the ssh tunnel blips) between polls; the job id still resolves
            # on the other side, so keep waiting instead of failing a 35-minute render.
            time.sleep(5)
            continue
        if st['status'] == 'error':
            raise ValueError('tela 渲染失败：' + str(st.get('error')))
        if st['status'] == 'done':
            with urllib.request.urlopen(TELA_BASE + st['files']['video'], timeout=300) as r:
                clip = r.read()
            if os.getenv('TELA_CLEANUP', '1') == '1':
                try:
                    urllib.request.urlopen(urllib.request.Request(
                        TELA_BASE + '/v1/videos/' + job, method='DELETE'), timeout=30).read()
                except Exception:
                    pass
            return clip
        time.sleep(5)
    raise TimeoutError('tela 渲染超时（TELA_WAIT_SECONDS）')


def h3_video(shot, image, seconds):
    """用 H3 图生视频把静帧变成带运动的片段，返回 mp4 字节。失败由 episode 决定是否降级。"""
    if os.getenv('H3_BACKEND', 'tela').lower() == 'tela':
        if not tela_ready(wait=True):
            if os.getenv('H3_BACKEND_STRICT', '0') == '1':
                raise RuntimeError('tela 后端不可用（TELA_BASE=%s）' % TELA_BASE)
        else:
            seconds = min(float(seconds), float(os.getenv('H3_MAX_SECONDS', '15')))
            # image is PNG bytes, so it can never go through json.dumps; hash it separately
            seed = shot.get('seed') or hashlib.sha256(image).hexdigest()[:8]
            return tela_h3_video(image, frame_prompt(shot) + motion_suffix(shot), 512, 768,
                                 h3_frames(seconds), int(seed, 16),
                                 int(os.getenv('H3_STEPS', '6')))
    base, key = os.environ['COMFY_BASE'].rstrip('/'), os.environ['COMFY_KEY']
    name = 'novel-' + hashlib.sha256(image).hexdigest()[:20] + '.png'
    multipart_upload(name, image, base, key)
    seconds = min(float(seconds), float(os.getenv('H3_MAX_SECONDS', '15')))
    length = h3_frames(seconds)
    prompt = frame_prompt(shot) + motion_suffix(shot)
    def node(kind, **inputs): return dict(class_type=kind, inputs=inputs)
    wf = {
        '6': node('UNETLoader', unet_name=os.getenv('H3_MODEL', H3_UNET), weight_dtype='default'),
        '13': node('CLIPLoader', clip_name=H3_CLIP, type='minimax', device='default'),
        '11': node('VAELoader', vae_name=H3_VAE),
        '24': node('VAELoader', vae_name=H3_AVAE),
        '30': node('LoadImage', image=name),
        '104': node('MiniMaxH3ImageToVideo', clip=['13', 0], vae=['11', 0], prompt=prompt,
                    width=512, height=768, length=length, first_frame=['30', 0]),
        '15': node('RandomNoise', noise_seed=int(shot.get('seed') or digest([shot.get('scene', ''), name])[:8], 16)),
        '17': node('KSamplerSelect', sampler_name='res_multistep'),
        '121': node('LoraLoaderModelOnly', model=['6', 0], lora_name=H3_LORA, strength_model=1.0),
        '16': node('BasicGuider', model=['121', 0], conditioning=['104', 0]),
        '9': node('BasicScheduler', scheduler='simple', steps=int(os.getenv('H3_STEPS', '6')), denoise=1.0, model=['121', 0]),
        '14': node('SamplerCustomAdvanced', noise=['15', 0], guider=['16', 0], sampler=['17', 0],
                   sigmas=['9', 0], latent_image=['104', 1]),
        '10': node('VAEDecode', samples=['14', 0], vae=['11', 0]),
        '23': node('VAEDecodeAudio', samples=['14', 0], vae=['24', 0]),
        '91': node('CreateVideo', images=['10', 0], audio=['23', 0], fps=24),
        '92': node('SaveVideo', video=['91', 0], filename_prefix='novel/h3', format='auto', codec='auto'),
    }
    busy = int(os.getenv('H3_BUSY_SECONDS', os.getenv('COMFY_BUSY_SECONDS', '0')))
    if busy:
        q = json.loads(request(base + '/queue', key=key))
        if len(q.get('queue_running', [])) + len(q.get('queue_pending', [])) > busy:
            raise ValueError('H3 队列已有 %d 个任务，超过 H3_BUSY_SECONDS=%d，稍后重试'
                             % (len(q.get('queue_running', [])) + len(q.get('queue_pending', [])), busy))
    pid = json.loads(request(base + '/prompt', {'prompt': wf}, key))['prompt_id']
    deadline = time.time() + float(os.getenv('H3_WAIT_SECONDS', '3600'))
    while time.time() < deadline:
        h = json.loads(request(base + '/history/' + pid, key=key)).get(pid, {})
        if h.get('status', {}).get('status_str') == 'error':
            raise ValueError('H3 生成失败')
        out = h.get('outputs', {}).get('92', {}).get('images') or []
        if out:
            return request(base + '/view?' + urllib.parse.urlencode(out[0]), key=key)
        time.sleep(5)
    raise TimeoutError('H3 排队/生成超时（H3_WAIT_SECONDS）')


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


def _still(path, img, wav, seconds):
    ff('-loop','1','-framerate','24','-i',img,'-i',wav,
       '-vf','scale=512:768:force_original_aspect_ratio=increase,crop=512:768,setsar=1',
       '-t',f'{seconds:.2f}','-threads','2','-c:v','libx264','-preset','veryfast','-pix_fmt','yuv420p',
       '-c:a','aac','-ar','32000','-ac','1',path)
    return path


def motion_summary(deltas, cut_ratio=6.0, cut_floor=40.0):
    """Summarise per-interval luma deltas: mean, median, and whether one is a hard cut.

    Two different failures look alike in a mean: a shot that barely moves (everything ~1
    unit) and a shot that moves well but jumps once (a cut to another scene). The eye sees
    the second as "the shot broke", so report the largest interval beside the mean and call
    out an outlier when it is both far above the median and visible on its own.

    Thresholds come from measured clips: ep3/ep4 shots peak at 1.6-3.6x their median (camera
    and subject motion), while ep4 shot3 peaks at 10.4x/80.9 units -- the model cutting from
    the mother to a tree trunk mid-shot (2026-12-07). 6x and 40/255 sit between the two.
    """
    if not deltas:
        return None
    ordered = sorted(deltas)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    peak = max(deltas)
    at = deltas.index(peak) + 1
    return {'mean': round(sum(deltas) / n, 2), 'median': round(median, 2),
            'peak': round(peak, 2), 'peak_at': at,
            'hard_cut': bool(median > 0 and peak > cut_ratio * median and peak > cut_floor)}


def clip_motion(path):
    """Mean per-frame luma delta of a clip in 0-255 units; None when it cannot be measured.

    H3 happily renders a wide landscape that barely moves: "subtle natural motion" on a
    snowstorm settles around 1 luma unit per frame after a few seconds, which the eye reads
    as a frozen frame even though no two frames are identical (ep3 shot 1 measured exactly
    that on 2026-12-07). Measuring per shot keeps it visible in the job stage instead of
    being discovered after a two-hour episode.
    """
    summary = clip_stats(path)
    return None if summary is None else summary['mean']


def clip_stats(path):
    """motion_summary() of a clip, or None when the clip cannot be decoded."""
    try:
        import numpy as np
    except Exception:
        return None
    try:
        raw=subprocess.run(['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-i',str(path),
                            '-vf','scale=128:192','-f','rawvideo','-pix_fmt','gray',
                            '-fps_mode','passthrough','-'],
                           capture_output=True, check=True, timeout=300).stdout
        fr=np.frombuffer(raw, dtype=np.uint8).reshape(-1, 192, 128).astype(np.int16)
        if len(fr) < 2: return None
        deltas=[float(x) for x in np.abs(np.diff(fr, axis=0)).mean(axis=(1, 2))]
        return motion_summary(deltas)
    except Exception:
        return None


def _fit_clip(path, raw, wav, seconds):
    """H3 原始片段按旁白时长裁/循环到对齐，再换成本地旁白音轨。

    `raw` 是取回来的原始片段，**不删**：tela 取回后立刻删掉服务端副本（TELA_CLEANUP），
    所以这一步之后再失败，磁盘上这份是唯一的拷贝。片段名由缓存键决定，重试时直接连到
    同一份，不会再花一次 GPU 时间。
    """
    ff('-i',raw,'-i',wav,'-filter_complex',
       '[0:v]scale=512:768:force_original_aspect_ratio=increase,crop=512:768,setsar=1,fps=24,'
       'tpad=stop_mode=clone:stop_duration=30[v]',
       '-map','[v]','-map','1:a','-t',f'{seconds:.2f}','-threads','2','-c:v','libx264','-preset','veryfast',
       '-pix_fmt','yuv420p','-c:a','aac','-ar','32000','-ac','1',path)
    return path


def h3_raw_recipe(image_name, shot, fallback, seconds, prompt_text):
    """Everything that changes the pixels of the raw H3 clip, and nothing else.

    This is the raw clip's cache key. The old spelling was ``digest(recipe[:-4])``, a
    negative slice of the segment recipe: when e73d818 appended the prompt to that list the
    slice silently stopped covering the render tag, the model, the steps and the prompt, so
    bumping H3_RENDER_TAG re-fitted the stale clip instead of re-rendering it. Naming the
    inputs explicitly is the fix; keep this list append-only and never reorder it.

    ``seconds`` only enters through the 17k+5 frame grid: two voice timings that ask for the
    same frame count render the same clip, so they may share it.
    """
    return [image_name, 'h3-fb' if fallback else 'h3', shot.get('seed',''),
            os.getenv('H3_BACKEND','tela'), os.getenv('H3_RENDER_TAG','tiled-vae-1'),
            os.getenv('H3_MODEL',H3_UNET), os.getenv('H3_STEPS','6'),
            h3_frames(seconds), prompt_text]


def episode(folder, shots, provider, report):
    folder.mkdir(parents=True,exist_ok=True)
    done=0
    motion = h3_enabled()
    fell_back = []
    # H3 不增加步骤：每个镜头仍是「帧 -> 配音 -> 片段」三步，只是片段从定格换成 H3。
    total = 14 if provider == 'gpt' else 13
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
        img=step(f'frame{i+1}','.png',
                 [board.name,frame_prompt(s)] if board else [os.getenv('COMFY_MODEL'),LOCAL_STYLE,LOCAL_NEGATIVE,frame_prompt(s)],
                 lambda p:ff('-i',board,'-vf',crop,'-frames:v',1,p) if board else local_frame(s))
        voices=json.loads(os.getenv('VOICE_PROFILES','{}'))
        if s['voice']!='narrator' and s['voice'] not in voices: raise ValueError('未配置角色音色: '+s['voice'])
        profile=voices.get(s['voice'],{})
        wav=step(f'voice{i+1}','.wav',[s['narration'],s['voice'],profile],lambda _:request(os.environ['TTS_BASE'].rstrip('/')+'/',
                 dict(profile,text=s['narration'],text_language='zh')))
        seconds=wav_seconds(wav)
        if motion:
            # 让 H3 动起来：静帧 -> 动态片段。默认严格：H3 失败即整集失败（帧/配音已缓存，可重试）。
            # H3_FALLBACK=1 才允许静帧降级，回退产物用单独的缓存键，之后严格模式不会误命中。
            fallback=h3_fallback()
            # The backend belongs in the cache key: a tela clip and a ComfyUI clip for the same
            # frame/voice are different renders. H3_RENDER_TAG bumps every time the decode path
            # changes, so a fixed-episode retry cannot silently reuse pre-fix segments.
            # The exact text sent to H3 belongs in the key: img.name only carries the still
            # prompt, so editing MOTION_SUFFIX used to be a silent no-op (old segments won).
            prompt_text=frame_prompt(s)+motion_suffix(s)
            # This list is the segment file name and it is frozen: reordering or adding an
            # element renames every shot on disk and re-renders episodes that are already
            # paid for. Do not touch it; new render inputs go into h3_raw_recipe() instead.
            recipe=[img.name,wav.name,seconds,'h3-fb' if fallback else 'h3',s.get('seed',''),
                    os.getenv('H3_BACKEND','tela'),os.getenv('H3_RENDER_TAG','tiled-vae-1'),
                    os.getenv('H3_MODEL',H3_UNET),os.getenv('H3_STEPS','6'),prompt_text]
            # The raw clip has its own key, and that key must hold *every* input that changes
            # the pixels -- render tag, model, steps, prompt, frame count -- because a retry
            # asks "may I reuse the bytes on disk?". It must not hold the voice or its timing:
            # re-dubbing a shot never needs another 35 minutes of DCU time.
            render=h3_raw_recipe(img.name,s,fallback,seconds,prompt_text)
            raw=folder/(f'h3raw{i+1}-'+digest(render)[:24]+'.mp4')

            def produce_motion(p, img=img, sec=seconds, shot=s, fallback=fallback, raw=raw):
                # tela deletes its copy as soon as we download (TELA_CLEANUP=1), so the bytes
                # written here are the only copy. Never let a later ffmpeg failure or a restart
                # send us back to the DCU for another 35 minutes.
                try:
                    if not raw.exists():
                        tmp=raw.with_suffix('.partial.mp4')
                        tmp.write_bytes(h3_video(shot, img.read_bytes(), sec))
                        tmp.replace(raw)
                        stats=clip_stats(raw)
                        if stats is not None:
                            note=f'shot{i+1}:dY={stats["mean"]:g}'
                            if stats['hard_cut']:
                                note+=f' (hard-cut@{stats["peak_at"]} {stats["peak"]:g} vs median {stats["median"]:g})'
                            elif stats['mean'] < 1.5:
                                note+=' (near-static)'
                            report(done, total, note)
                except Exception as e:
                    if not fallback:
                        raise ValueError(f'镜头{i+1} H3 生成失败（未启用 H3_FALLBACK，不降级静帧）: {str(e)[:120]}') from e
                    fell_back.append(i+1)
                    report(done, total, f'shot{i+1}-still-fallback:{str(e)[:60]}')
                    return _still(p, img, wav, sec)
                return _fit_clip(p, raw, wav, sec)
            segments.append(step(f'shot{i+1}','.mp4',recipe,produce_motion))
        else:
            segments.append(step(f'shot{i+1}','.mp4',[img.name,wav.name,seconds],lambda p:ff('-loop','1','-framerate','24','-i',img,'-i',wav,
                     '-vf','scale=512:768:force_original_aspect_ratio=increase,crop=512:768,setsar=1','-t',f'{seconds:.2f}','-threads','2','-c:v','libx264','-preset','veryfast','-pix_fmt','yuv420p','-c:a','aac','-ar','32000','-ac','1',p)))
    listing=folder/'concat.txt'; listing.write_text(''.join(f"file '{p.name}'\n" for p in segments))
    final=step('episode','.mp4',[p.name for p in segments],lambda p:ff('-f','concat','-safe','1','-i',listing,'-c','copy','-movflags','+faststart',p))
    report(total,total,('complete:h3-fallback' if fell_back else 'complete:h3') if motion else 'complete')
    return final
