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


def enqueue(bid,num,provider,prompts=None):
    if provider not in ('local','gpt'): raise ValueError('图片来源须为 local 或 gpt')
    with db() as c:
        book=c.execute('SELECT * FROM books WHERE id=?',(bid,)).fetchone()
        if not book: raise KeyError
        parts=json.loads(book['chapters'])
        if not isinstance(num,int) or not 1<=num<=len(parts): raise ValueError('章节超出范围')
        shots=storyboard(parts[num-1][1],json.loads(book['cast']))
        hints=direction(prompts)
        if hints:
            for shot,text in zip(shots,hints): shot['prompt']=text
        jid=digest([bid,num,provider,shots,os.getenv('IMAGE_MODEL') if provider=='gpt' else os.getenv('COMFY_MODEL')])[:24]
        c.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,'queued',0,?,'queued','','')",(jid,bid,num,provider,json.dumps(shots,ensure_ascii=False),14 if provider=='gpt' else 13))
        c.execute("UPDATE jobs SET state='queued',error='' WHERE id=? AND state='failed'",(jid,))
    return {'job':jid,'workspace':bid}

def worker():
    while True:
        with db() as c:
            j=c.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
            if j: c.execute("UPDATE jobs SET state='running' WHERE id=?",(j['id'],))
        if not j:
            time.sleep(.5); continue
        def report(done,total,stage):
            with db() as c: c.execute('UPDATE jobs SET done=?,total=?,stage=? WHERE id=?',(done,total,stage,j['id']))
        try:
            file=episode(DATA/j['book']/str(j['num'])/j['provider'],json.loads(j['shots']),j['provider'],report)
            with db() as c: c.execute("UPDATE jobs SET state='complete',file=? WHERE id=?",(str(file),j['id']))
        except Exception as e:
            reason=f'upstream HTTP {e.code}' if isinstance(e,HTTPError) else str(e)[:220]
            with db() as c: c.execute("UPDATE jobs SET state='failed',error=? WHERE id=?",(reason,j['id']))

def status(bid):
    with db() as c:
        b=c.execute('SELECT * FROM books WHERE id=?',(bid,)).fetchone()
        if not b: raise KeyError
        jobs=[dict(r) for r in c.execute('SELECT id,num,provider,state,done,total,stage,error FROM jobs WHERE book=? ORDER BY rowid DESC LIMIT 50',(bid,))]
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
            folder=ROOT/'public'/'pilot'; items=sorted(folder.glob('*')) if folder.is_dir() else []
            cards=''.join((f'<video controls src="pilot/{f.name}"></video>' if f.suffix=='.mp4' else f'<img alt="{f.name}" src="pilot/{f.name}">') for f in items)
            return self.send(200,('<meta charset="utf-8"><title>GPT pilot</title><style>body{background:#1b1f1d;color:#eef;font:16px sans-serif;margin:24px}img,video{max-width:100%;display:block;margin:0 0 18px}</style><h1>GPT 分镜对照</h1>'+cards).encode(),'text/html; charset=utf-8')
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
            elif name=='novel_advance': result=enqueue(args['workspace'],args['episode'],args.get('provider','local'),args.get('prompts'))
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
            elif action=='advance' and method=='POST': result=enqueue(bid,data.get('episode',1),data.get('provider','local'),data.get('prompts'))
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
