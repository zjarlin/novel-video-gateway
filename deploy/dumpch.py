import sqlite3, json, sys
# usage: dumpch.py <episode-number>   (1-based, matching novel_advance)
n = int(sys.argv[1])
import os
DB = os.getenv('NOVEL_DB', '/var/lib/private/novel-video-gateway/queue.sqlite')
BOOK = os.getenv('BOOK', '3c630b1eed1f1c0a18937839')
c = sqlite3.connect('file:%s?mode=ro' % DB, uri=True)
r = c.execute('select chapters from books where id=?', (BOOK,)).fetchone()
ch = json.loads(r[0])
title, body = ch[n-1]
open(os.getenv('CH_OUT', f'/root/ch{n}.txt'), 'w').write(body)
print(json.dumps({'episode': n, 'title': title, 'chars': len(body)}, ensure_ascii=False))
