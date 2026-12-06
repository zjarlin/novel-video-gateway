#!/usr/bin/env python3
"""Print one episode's four narration lines, their frame counts, and the motion suffix.

Read-only. Run it on the gateway host, where workflow.py and queue.sqlite live:

    python3 deploy/plan_ep.py 12          # human readable
    python3 deploy/plan_ep.py 12 --json   # machine readable

Why: the four `prompts` in `novel_advance` are matched to the four shots by position, and
`workflow.motion_suffix()` appends its own motion wording to whatever you write. So look at
the narration first, then write a visual sentence for *that* beat, and never repeat the
suffix. A shot whose narration is under ~5 seconds still costs a 124-frame render, so check
the frame count before queueing.
"""
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.getenv('NOVEL_HOME', '/opt/novel-video-gateway'))
import workflow as w

DB = os.getenv('NOVEL_DB', '/var/lib/private/novel-video-gateway/queue.sqlite')


def main():
    n = int(sys.argv[1])
    db = sqlite3.connect('file:%s?mode=ro' % DB, uri=True)
    book = db.execute('select id from books order by rowid limit 1').fetchone()[0]
    title, body = json.loads(db.execute('select chapters from books where id=?', (book,)).fetchone()[0])[n - 1]
    shots = w.storyboard(body, {})
    out = []
    for i, s in enumerate(shots, 1):
        out.append({'shot': i, 'chars': len(s['narration']), 'narration': s['narration'],
                    'frames': w.h3_frames(len(s['narration']) / 4.2),
                    'suffix': w.motion_suffix(s).strip('; ')})
    if '--json' in sys.argv:
        print(json.dumps({'episode': n, 'title': title, 'shots': out}, ensure_ascii=False, indent=1))
        return
    print('ep%d %s  (%d chars)' % (n, title, len(body)))
    for s in out:
        print('\n[%d] %d 字  ~%d 帧' % (s['shot'], s['chars'], s['frames']))
        print('  旁白:', s['narration'])
        print('  后缀:', s['suffix'])


main()
