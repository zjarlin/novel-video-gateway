#!/usr/bin/env python3
"""Rewrite specific shot prompts of a queued job, with a backup and an audit line."""
import json, sqlite3, sys, time, shutil, os

DB = '/var/lib/private/novel-video-gateway/queue.sqlite'
num = int(sys.argv[1])
changes = json.load(open(sys.argv[2]))   # {"3": "new prompt", "4": "..."}

backup = '%s.bak-%s' % (DB, time.strftime('%Y%m%d-%H%M%S'))
shutil.copy2(DB, backup)
db = sqlite3.connect(DB)
r = db.execute("select id,state,shots from jobs where num=? order by rowid desc limit 1", (num,)).fetchone()
jid, state, shots = r
if state != 'queued':
    print('REFUSING: ep%d newest job %s is %s, not queued' % (num, jid, state))
    sys.exit(1)
shots = json.loads(shots)
for k, v in changes.items():
    i = int(k) - 1
    print('ep%d shot%s' % (num, k))
    print('  old:', shots[i]['prompt'][:150])
    shots[i]['prompt'] = v
    print('  new:', v[:150])
db.execute("update jobs set shots=? where id=?", (json.dumps(shots, ensure_ascii=False), jid))
db.commit()
print('updated', jid, 'backup', backup)
