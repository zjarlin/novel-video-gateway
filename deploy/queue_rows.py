import sqlite3
db = sqlite3.connect('file:/var/lib/private/novel-video-gateway/queue.sqlite?mode=ro', uri=True)
for num, jid, state in db.execute(
        "select num, id, state from jobs where num >= 1 order by num, rowid"):
    print('%s|%s|%s' % (num, jid, state))
