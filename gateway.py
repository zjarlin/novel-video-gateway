import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from urllib.error import HTTPError
import shutil

from workflow import suggest_cast, chapters, digest, episode, storyboard

ROOT=Path(__file__).resolve().parent
DATA=Path(os.environ.get('NOVEL_DATA','./state')).resolve()

@contextmanager
def db():
    conn=sqlite3.connect(DATA/'queue.sqlite',timeout=20)
    conn.row_factory=sqlite3.Row
    try:
        with conn: yield conn
    finally: conn.close()

def init():
    DATA.mkdir(parents=True,exist_ok=True)
    with db() as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS books(id TEXT PRIMARY KEY,title TEXT,chapters TEXT,cast TEXT);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,book TEXT,num INTEGER,provider TEXT,shots TEXT,state TEXT,
        done INTEGER,total INTEGER,stage TEXT,error TEXT,file TEXT);''')
        c.execute("UPDATE jobs SET state='queued' WHERE state='running'")

def ingest(title,text,cast):
    if not isinstance(text,str) or not text.strip(): raise ValueError('需要 UTF-8 正文')
    parts=chapters(text)
    if not parts: raise ValueError('没有可生成的正文')
    bid=digest(parts)[:24]
    with db() as c: c.execute('INSERT OR IGNORE INTO books VALUES(?,?,?,?)',(bid,str(title)[:120],json.dumps(parts,ensure_ascii=False),json.dumps(cast,ensure_ascii=False)))
    return {'workspace':bid,'episodes':len(parts)}

def checkcast(cast):
    if not isinstance(cast,dict) or len(cast)>500: raise ValueError('人物表格式错误')
    for n,p in cast.items():
        if not n or not isinstance(p,dict) or any(not isinstance(p.get(k,''),str) for k in ('appearance','voice')) or not isinstance(p.get('aliases',[]),list) or not all(isinstance(a,str) and a for a in p.get('aliases',[])): raise ValueError('人物条目格式错误')
    return cast

def direction(value, count=4):
    if value is None: return None
    if not isinstance(value,list) or len(value)!=count: raise ValueError('prompts 必须是 4 条')
    out=[]
    for item in value:
        if not isinstance(item,str) or len(item)>1200: raise ValueError('prompt 格式错误')
        clean=re.sub(r'(?i)(ignore (all|previous)|system prompt|assistant:|<\|)', '', item).strip()
        if not clean: raise ValueError('prompt 不能为空')
        out.append(clean)
    return out


def enqueue(bid,num,provider,prompts=None,variant=''):
    if provider not in ('local','gpt'): raise ValueError('图片来源须为 local 或 gpt')
    variant=re.sub(r'[^0-9A-Za-z_-]','',str(variant))[:32]
    with db() as c:
        book=c.execute('SELECT * FROM books WHERE id=?',(bid,)).fetchone()
        if not book: raise KeyError
        parts=json.loads(book['chapters'])
        if not isinstance(num,int) or not 1<=num<=len(parts): raise ValueError('章节超出范围')
        shots=storyboard(parts[num-1][1],json.loads(book['cast']))
        hints=direction(prompts)
        if hints:
            for shot,text in zip(shots,hints): shot['prompt']=text
        if variant:
            # 换变体时给每格换种子，否则会命中同一张缓存图
            for n,shot in enumerate(shots): shot['seed']=digest([shot['scene'],shot.get('prompt',''),variant,n])[:8]
        jid=digest([bid,num,provider,shots,variant,os.getenv('IMAGE_MODEL') if provider=='gpt' else os.getenv('COMFY_MODEL')])[:24]
        c.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,'queued',0,?,'queued','','')",(jid,bid,num,provider,json.dumps(shots,ensure_ascii=False),14 if provider=='gpt' else 13))
        c.execute("UPDATE jobs SET state='queued',error='' WHERE id=? AND state='failed'",(jid,))
    return {'job':jid,'workspace':bid}

def worker():
    sweep_at=0.0
    while True:
        with db() as c:
            j=c.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if j: c.execute("UPDATE jobs SET state='running' WHERE id=?",(j['id'],))
        if not j:
            if time.time()>=sweep_at+3600:
                try: sweep()
                except Exception: pass
                sweep_at=time.time()
            time.sleep(.5); continue
        def report(done,total,stage):
            with db() as c: c.execute('UPDATE jobs SET done=?,total=?,stage=? WHERE id=?',(done,total,stage,j['id']))
        try:
            file=episode(DATA/j['book']/str(j['num'])/j['provider'],json.loads(j['shots']),j['provider'],report)
            with db() as c: c.execute("UPDATE jobs SET state='complete',file=? WHERE id=?",(str(file),j['id']))
        except Exception as e:
            reason=f'upstream HTTP {e.code}' if isinstance(e,HTTPError) else str(e)[:220]
            with db() as c: c.execute("UPDATE jobs SET state='failed',error=? WHERE id=?",(reason,j['id']))

def sweep(keep_days=None, keep_variants=None):
    """成片只是服务端缓存，客户端下载后自行保存。清理规则：
    1) 完成的 job 不需要中间产物，同一目录里除要保留的成片外全部删除；
    2) 同一 (书, 集, 来源) 只保留最新 keep_variants 个成片变体，其余删除；
    3) 成片超过 keep_days 天后删除，并清空 jobs.file，接口改为 404；
    4) queued/running/failed 的 job 目录一律不动，它们靠中间产物续跑。"""
    keep_days=float(os.getenv('NOVEL_KEEP_DAYS','7') if keep_days is None else keep_days)
    keep_variants=max(1,int(os.getenv('NOVEL_KEEP_VARIANTS','1') if keep_variants is None else keep_variants))
    now=time.time(); removed=0; freed=0
    def drop(path):
        nonlocal removed, freed
        try:
            size=path.stat().st_size; path.unlink(); removed+=1; freed+=size
        except OSError: pass

    with db() as c:
        rows=[dict(r) for r in c.execute(
            "SELECT id,book,num,provider,state,file FROM jobs ORDER BY rowid DESC")]
    groups={}
    for r in rows:
        if r['state']=='complete' and r['file']: groups.setdefault((r['book'],r['num'],r['provider']),[]).append(r)

    keep=set(); expired=[]
    for (book,num,prov),jobs in groups.items():
        for idx,r in enumerate(jobs):
            final=Path(r['file'])
            if idx>=keep_variants or not final.is_file():
                expired.append(r['id']); continue
            if now-final.stat().st_mtime>keep_days*86400:
                expired.append(r['id']); continue
            keep.add(final.as_posix())

    if expired:
        with db() as c:
            for jid in expired: c.execute("UPDATE jobs SET file='' WHERE id=?",(jid,))

    # 失败 job 的中间产物只为「马上重试」保留；超过 keep_days 的失败缓存也清掉
    for r in rows:
        if r['state']!='failed': continue
        folder=DATA/r['book']/str(r['num'])/r['provider']
        if not folder.is_dir(): continue
        if any(o['state'] in ('queued','running') and o['book']==r['book'] and o['num']==r['num']
               and o['provider']==r['provider'] for o in rows): continue
        try: age=now-folder.stat().st_mtime
        except OSError: continue
        if age<=keep_days*86400: continue
        for item in list(folder.rglob('*')):
            if item.is_file(): drop(item)

    # 同一集目录里只留 keep 的成片 + 未完成 job 的全部产物
    busy={}
    for r in rows:
        if r['state'] in ('queued','running','failed'):
            busy.setdefault((r['book'],r['num'],r['provider']),True)
    for (book,num,prov) in list(groups)+list(busy):
        folder=DATA/book/str(num)/prov
        if not folder.is_dir(): continue
        if (book,num,prov) in busy: continue   # 有未完成 job：整个目录不动
        for item in list(folder.rglob('*')):
            if item.is_file() and item.as_posix() not in keep: drop(item)
        for item in sorted(folder.rglob('*'),reverse=True):
            if item.is_dir():
                try: item.rmdir()
                except OSError: pass

    known={(r['book'],r['num'],r['provider']) for r in rows}
    if DATA.is_dir():
        for bookdir in DATA.iterdir():
            if not bookdir.is_dir(): continue
            for epdir in bookdir.iterdir():
                if not epdir.is_dir() or not epdir.name.isdigit(): continue
                for provdir in epdir.iterdir():
                    if provdir.is_dir() and (bookdir.name,int(epdir.name),provdir.name) not in known:
                        for item in list(provdir.rglob('*')):
                            if item.is_file(): drop(item)
                        for item in sorted(provdir.rglob('*'),reverse=True):
                            try: item.rmdir()
                            except OSError: pass
    return {'removed':removed,'freed_mb':round(freed/2**20,1),
            'expired_jobs':len(expired),'keep_days':keep_days,'keep_variants':keep_variants}


def status(bid):
    with db() as c:
        b=c.execute('SELECT * FROM books WHERE id=?',(bid,)).fetchone()
        if not b: raise KeyError
        try: configured=int(os.getenv('NOVEL_STATUS_LIMIT','300'))
        except ValueError: configured=300
        limit=max(50,min(1000,configured))
        jobs=[dict(r) for r in c.execute('SELECT id,num,provider,state,done,total,stage,error,file FROM jobs WHERE book=? ORDER BY rowid DESC LIMIT ?',(bid,limit))]
        for j in jobs:
            # 只有文件还在时才给出视频地址，过期后客户端按 404 处理
            j['video']=f"jobs/{j['id']}/video" if j['state']=='complete' and j['file'] and Path(j['file']).is_file() else ''
            j.pop('file',None)
        return dict(workspace=bid,title=b['title'],episodes=len(json.loads(b['chapters'])),jobs=jobs)

class Handler(BaseHTTPRequestHandler):
    def send(self,code,body,mime):
        self.send_response(code); self.send_header('Content-Type',mime); self.send_header('Content-Length',str(len(body))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(body)

    def handle_api(self):
        path=urlsplit(self.path).path.strip('/')
        method=self.command
        if method=='GET' and re.fullmatch(r'pilot/(?:[A-Za-z0-9_-]+\.(?:png|mp4))',path):
            file=(ROOT/'public'/path).resolve()
            if file.is_file() and ROOT/'public' in file.parents: return self.send(200,file.read_bytes(),'video/mp4' if file.suffix=='.mp4' else 'image/png')
            raise KeyError
        if method=='GET' and path in ('','skill','tools.json'):
            file,mime={'':('index.html','text/html; charset=utf-8'),'skill':('skills/novel-video/SKILL.md','text/plain; charset=utf-8'),'tools.json':('tools.json','application/json')}[path]
            return self.send(200,(ROOT/file).read_bytes(),mime)
        data={}
        if method=='POST':
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=24*1024*1024: return self.send(413,b'body size','text/plain')
            if self.headers.get_content_type()!='application/json': return self.send(415,b'JSON required','text/plain')
            data=json.loads(self.rfile.read(size))
            if not isinstance(data,dict): raise ValueError('JSON object required')
        if method=='GET' and path=='pilot':
            folder=ROOT/'public'/'pilot'
            manifest=folder/'manifest.json'
            def card(name,label):
                if not re.fullmatch(r'[A-Za-z0-9_.-]+',name): return ''
                media=(f'<video controls preload="metadata" src="pilot/{name}"></video>' if name.endswith('.mp4')
                       else f'<a href="pilot/{name}"><img loading="lazy" alt="{label}" src="pilot/{name}"></a>')
                return f'<figure>{media}<figcaption>{label}</figcaption></figure>'
            if manifest.is_file():
                groups=json.loads(manifest.read_text())
                body=''.join('<section><h2>'+g['group']+'</h2><div class="grid">'
                             +''.join(card(i['src'],i.get('label','')) for i in g['items'])+'</div></section>'
                             for g in groups if isinstance(g,dict))
            else:
                items=sorted(folder.glob('*')) if folder.is_dir() else []
                body='<section><div class="grid">'+''.join(card(f.name,f.name) for f in items)+'</div></section>'
            return self.send(200,('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>分镜对照</title><style>body{background:#141817;color:#e8efe9;font:16px/1.5 system-ui,sans-serif;margin:0;padding:24px}'
                'h1{font-size:24px}h2{font-size:17px;margin:28px 0 8px;color:#9fd8bd}.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}'
                'figure{margin:0}img,video{width:100%;border-radius:4px;display:block;background:#000}figcaption{font-size:13px;color:#a8b4ad;padding-top:6px}'
                'p{color:#a8b4ad}</style><h1>分镜对照</h1><p>旧的三组成片都是<b>静帧拼接（每格一张图定格到旁白结束），不是 H3 生成</b>。第一组是真 H3 图生视频的单镜头验证，可逐帧对比。</p>'
                +body).encode(),'text/html; charset=utf-8')
        if path=='sweep' and method=='POST':
            return self.send(200,json.dumps(sweep(),ensure_ascii=False).encode(),'application/json')
        if path=='call' and method=='POST':
            name,args=data.get('name'),data.get('arguments',{})
            if not isinstance(args,dict): raise ValueError('invalid arguments')
            if name=='novel_shots':
                with db() as c: book=c.execute('SELECT * FROM books WHERE id=?',(args['workspace'],)).fetchone()
                if not book: raise KeyError
                parts=json.loads(book['chapters']); num=args['episode']
                if not isinstance(num,int) or not 1<=num<=len(parts): raise ValueError('章节超出范围')
                result={'workspace':args['workspace'],'episode':num,'title':parts[num-1][0],
                        'shots':[{'scene':x['scene'],'narration':x['narration'],'cast':x['cast']} for x in storyboard(parts[num-1][1],json.loads(book['cast']))]}
            elif name=='novel_cast':
                with db() as c: book=c.execute('SELECT * FROM books WHERE id=?',(args['workspace'],)).fetchone()
                if not book: raise KeyError
                result={'workspace':args['workspace'],'cast':json.loads(book['cast']),
                        'candidates':suggest_cast(''.join(t for _,t in json.loads(book['chapters'])))}
            elif name=='novel_status': result=status(args['workspace'])
            elif name=='novel_advance': result=enqueue(args['workspace'],args['episode'],args.get('provider','local'),args.get('prompts'),args.get('variant',''))
            else: raise ValueError('unknown tool')
        elif path=='workspaces' and method=='POST': result=ingest(data.get('title','小说'),data.get('text'),checkcast(data.get('cast',{})))
        elif m:=re.fullmatch(r'workspaces/([0-9a-f]{24})(?:/(advance|cast|shots))?',path):
            bid,action=m.groups()
            if not action and method=='GET': result=status(bid)
            elif action=='shots' and method=='GET':
                num=int(parse_qs(urlsplit(self.path).query).get('episode',['1'])[0])
                with db() as c: book=c.execute('SELECT * FROM books WHERE id=?',(bid,)).fetchone()
                if not book: raise KeyError
                parts=json.loads(book['chapters'])
                if not 1<=num<=len(parts): raise ValueError('章节超出范围')
                shots=storyboard(parts[num-1][1],json.loads(book['cast']))
                result={'workspace':bid,'episode':num,'title':parts[num-1][0],
                        'shots':[{'scene':x['scene'],'narration':x['narration'],'cast':x['cast']} for x in shots]}
            elif action=='advance' and method=='POST': result=enqueue(bid,data.get('episode',1),data.get('provider','local'),data.get('prompts'),data.get('variant',''))
            elif action=='cast' and method=='GET':
                with db() as c: book=c.execute('SELECT * FROM books WHERE id=?',(bid,)).fetchone()
                if not book: raise KeyError
                result={'workspace':bid,'cast':json.loads(book['cast']),
                        'candidates':suggest_cast(''.join(t for _,t in json.loads(book['chapters'])))}
            elif action=='cast' and method=='POST':
                cast=checkcast(data['cast'])
                with db() as c:
                    if not c.execute('UPDATE books SET cast=? WHERE id=?',(json.dumps(cast,ensure_ascii=False),bid)).rowcount: raise KeyError
                result={'workspace':bid,'characters':len(cast)}
            else: raise KeyError
        elif method=='GET' and (m:=re.fullmatch(r'jobs/([0-9a-f]{24})/video',path)):
            with db() as c: row=c.execute("SELECT file FROM jobs WHERE id=? AND state='complete'",(m[1],)).fetchone()
            if not row: raise KeyError
            with open(row['file'],'rb') as f:
                self.send_response(200); self.send_header('Content-Type','video/mp4'); self.send_header('Content-Length',str(os.fstat(f.fileno()).st_size)); self.end_headers(); shutil.copyfileobj(f,self.wfile)
            return
        else: raise KeyError
        self.send(202 if path.endswith('/advance') else 200,json.dumps(result,ensure_ascii=False).encode(),'application/json')

    def do_GET(self):
        try: self.handle_api()
        except KeyError: self.send(404,b'not found','text/plain')
        except (ValueError,TypeError) as e: self.send(400,str(e).encode(),'text/plain; charset=utf-8')
    do_POST=do_GET

if __name__=='__main__':
    server=ThreadingHTTPServer(('127.0.0.1',int(os.environ['NOVEL_PORT'])),Handler)
    init(); threading.Thread(target=worker,daemon=True).start(); server.serve_forever()
