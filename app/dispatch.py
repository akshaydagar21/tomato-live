"""Durable SQL queue consumer. API handlers enqueue; only this worker makes offers."""
import asyncio
import logging
import time
from .service import dispatch_one, emit

log=logging.getLogger(__name__)

def mark_offline(db,settings):
    now=time.time()
    cutoff=now-settings.offline_after
    with db.read() as conn:
        exists=conn.execute("SELECT 1 FROM actors WHERE role='rider' AND offline_notified=0 AND last_seen<=? LIMIT 1",(cutoff,)).fetchone()
    if not exists:
        return
    with db.write() as conn:
        rows=conn.execute("SELECT id FROM actors WHERE role='rider' AND offline_notified=0 AND last_seen<=?",(cutoff,)).fetchall()
        for rider in rows:
            conn.execute("UPDATE actors SET offline_notified=1 WHERE id=?",(rider["id"],))
            for order in conn.execute("SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(rider["id"],)):
                emit(conn,order,"offline",settings,now)

def drain(db,settings):
    with db.read() as conn:
        ids=[r[0] for r in conn.execute("SELECT order_id FROM dispatch_jobs WHERE due_at<=? ORDER BY due_at LIMIT 100",(time.time(),))]
    for order_id in ids:
        try:
            dispatch_one(db,settings,order_id)
        except Exception:
            log.exception("Dispatch failed for %s; durable job will retry",order_id)
    mark_offline(db,settings)
    return len(ids)

async def worker(db,settings):
    while True:
        try:
            count=await asyncio.to_thread(drain,db,settings)
            await asyncio.sleep(.01 if count>=100 else settings.worker_poll)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Dispatch queue iteration failed")
            await asyncio.sleep(1)
