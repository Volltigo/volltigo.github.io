"""Local watchdog: one owner per worker, no concurrent replay of live writes."""
import threading
import time
import json
from datetime import datetime, timezone

INTERVAL = 5
RESTART_DELAY = 60
LOCK = threading.RLock()
WORKERS = {}
STATE = {"checked_at": None, "workers": {}, "queue": {}, "active_per_hour_estimate": None}
SUPERVISOR = None

def register(name, target, args=()):
    with LOCK:
        if name not in WORKERS:
            WORKERS[name] = {"target": target, "args": args, "thread": None,
                             "next_start": 0, "starts": 0}

def ensure_workers(now):
    with LOCK:
        for name, spec in WORKERS.items():
            thread = spec["thread"]
            if thread is not None and thread.is_alive():
                continue
            if now < spec["next_start"]:
                continue
            spec["next_start"] = now + RESTART_DELAY
            spec["thread"] = threading.Thread(target=spec["target"], args=spec["args"],
                                                daemon=True, name=name)
            spec["thread"].start()
            spec["starts"] += 1
            print("VOLTIGO_WATCHDOG: WORKER " + json.dumps({"name": name, "starts": spec["starts"]}), flush=True)

def requeue_transient(c):
    return c.execute("""UPDATE allegro_queue SET attempted_count=0, updated_at=datetime('now','-5 minutes')
                       WHERE status='retry' AND COALESCE(offer_id,'')='' AND attempted_count>=6
                       AND julianday('now')-julianday(updated_at)>=1.0/24
                       AND (lower(reason) LIKE '%timeout%' OR lower(reason) LIKE '%timed out%'
                         OR lower(reason) LIKE '%connection%' OR reason LIKE '%HTTP 429%'
                         OR reason LIKE '%HTTP 50%' OR reason LIKE '%HTTP 408%'
                         OR reason LIKE '%HTTP 425%')""").rowcount

def snapshot():
    with LOCK:
        return dict(STATE)

def supervise():
    from catalog import db
    from monitoring import stored_snapshot
    from allegro_throttle import health as rate_health
    samples = []
    last_log = 0
    last_retry = -300
    last_progress = time.monotonic()
    previous = None
    while True:
        try:
            now = time.monotonic()
            ensure_workers(now)
            with db() as c:
                queue = dict(c.execute("SELECT status,COUNT(*) FROM allegro_queue GROUP BY status"))
                reasons = [{"status":r[0],"reason":r[1],"count":r[2]} for r in c.execute(
                    "SELECT status,substr(coalesce(reason,''),1,150),count(*) FROM allegro_queue "
                    "WHERE status IN ('hold','draft','blocked') GROUP BY 1,2 ORDER BY count(*) DESC LIMIT 12")]
                if now-last_retry >= 300:
                    count = requeue_transient(c)
                    c.commit()
                    last_retry = now
                    if count:
                        print("VOLTIGO_WATCHDOG: RETRIED " + str(count), flush=True)
            actual = stored_snapshot()
            counts = actual.get("counts") or {}
            active = counts.get("ACTIVE")
            stamp = actual.get("fetched_at")
            if isinstance(active,int) and stamp and (not samples or samples[-1][0]!=stamp):
                try:
                    ts=datetime.fromisoformat(stamp).timestamp()
                    samples.append((stamp,ts,active))
                    samples=[x for x in samples if ts-x[1]<=3600]
                except ValueError:
                    pass
            rate = None
            if len(samples)>1 and samples[-1][1]-samples[0][1]>=60:
                rate=round((samples[-1][2]-samples[0][2])*3600/(samples[-1][1]-samples[0][1]),1)
            signature=tuple(sorted(queue.items()))
            if signature!=previous:
                last_progress=now
                previous=signature
            with LOCK:
                state={"checked_at":datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "workers":{name:{"alive":bool(spec["thread"] and spec["thread"].is_alive()),
                                        "starts":spec["starts"]} for name,spec in WORKERS.items()},
                       "queue":queue,"allegro_active":active,"allegro_checked_at":stamp,
                       "active_per_hour_estimate":rate,"unchanged_queue_seconds":int(now-last_progress),
                       "api":rate_health(),"top_blockers":reasons}
                STATE.update(state)
            if now-last_log>=60:
                print("VOLTIGO_WATCHDOG: STATUS "+json.dumps(state),flush=True)
                last_log=now
        except Exception as exc:
            print("VOLTIGO_WATCHDOG: ERROR "+type(exc).__name__,flush=True)
        time.sleep(INTERVAL)

def start():
    global SUPERVISOR
    with LOCK:
        if SUPERVISOR is None or not SUPERVISOR.is_alive():
            SUPERVISOR=threading.Thread(target=supervise,daemon=True,name="voltigo-watchdog")
            SUPERVISOR.start()
