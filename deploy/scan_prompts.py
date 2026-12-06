#!/usr/bin/env python3
import sqlite3, json, re
db = sqlite3.connect('file:/var/lib/private/novel-video-gateway/queue.sqlite?mode=ro', uri=True)
bad = re.compile(r'\b(naked|nude|topless|undress\w*|bare-?chested|bare-?ass\w*)\b', re.I)
for jid, num, shots in db.execute("select id,num,shots from jobs where state in ('queued','running') order by num"):
    for i, s in enumerate(json.loads(shots), 1):
        p = s.get('prompt') or ''
        m = bad.findall(p)
        if m:
            print('ep%-2s shot%d  %d chars  hits=%s' % (num, i, len(s['narration']), m))
            print('   ', p[:190])
