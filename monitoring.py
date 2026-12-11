"""Read-only Voltigo observability: exact Allegro totals, queue, stock and order counts.

All seller data is available only behind the existing admin login. A compact
count-only snapshot is periodically written to Railway logs for support checks.
No tokens, customer records or supplier credentials are logged.
"""
import json
import threading
import time
from datetime import datetime, timezone

import requests
from flask import jsonify, render_template_string

from catalog import db, meta, setmeta
from pricing import pricing_ready
from saleplan import allegro_get
from offers_dashboard import record_active, throughput

STATUSES = ("ACTIVE", "ACTIVATING", "INACTIVE", "ENDED")
REFRESH_SECONDS = 60
LOCK = threading.Lock()
STATE = {"running": False, "latest_error": "", "last_attempt": None}

PAGE = """
<!doctype html><html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Voltigo — Centrum dowodzenia</title>
<style>
*{box-sizing:border-box}body{font:16px system-ui,Arial,sans-serif;background:#0d1624;color:#edf6ff;margin:0;padding:16px}
main{max-width:980px;margin:auto}h1{font-size:29px;margin:12px 0 4px}h2{font-size:18px}
small,.muted{color:#abc0d5}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.card,.box{background:#19283b;border:1px solid #34506b;border-radius:14px;padding:18px;margin:10px 0}
.card strong{display:block;font-size:33px;margin:8px 0}.card span{font-size:14px;color:#b8cce1}
button,a.action{border:0;background:#f47a19;color:white;border-radius:9px;padding:12px 15px;display:inline-block;text-decoration:none;font-weight:bold;cursor:pointer}
a{color:#a6e2ff}pre{background:#0b1523;padding:14px;overflow-x:auto;border-radius:10px;font-size:13px}
.warn{color:#ffd47d}.ok{color:#80eabb}header{display:flex;justify-content:space-between;align-items:center;gap:12px}
</style></head><body><main>
<header><div><h1>Voltigo — Centrum dowodzenia</h1><p class="muted">Dane bezpośrednio z Allegro i bazy Voltigo</p></div><a href="/">Start</a></header>
<div id="message" class="warn">Wczytuję dane…</div>
<section class="grid">
<a class="card" href="/offers?status=ALL"><span>Wszystkie oferty</span><strong id="allOffers">—</strong><small>Otwórz listę</small></a><a class="card" href="/offers?status=ACTIVE"><span>AKTYWNE na Allegro (potwierdzone)</span><strong id="active">—</strong><small>Otwórz listę</small></a>
<a class="card" href="/offers?status=ACTIVE"><span>Tempo netto aktywnych ofert</span><strong id="pace">—</strong><small id="paceNote">Cel 1000/h</small></a>
<a class="card" href="/offers?status=ACTIVATING"><span>W trakcie aktywacji</span><strong id="activating">—</strong><small>Otwórz listę</small></a>
<a class="card" href="/offers?status=INACTIVE"><span>Szkice na Allegro</span><strong id="inactive">—</strong><small>Otwórz listę</small></a>
<a class="card" href="/offers?status=ENDED"><span>Zakończone na Allegro</span><strong id="ended">—</strong><small>Otwórz listę</small></a>
<div class="card"><span>Produkty HomeScreen w bazie</span><strong id="products">—</strong></div>
<div class="card"><span>Znane oferty w kolejce</span><strong id="queue">—</strong></div>
<div class="card"><span>Problemy z wystawianiem</span><strong id="blocked">—</strong></div>
<div class="card"><span>Zamówienia odnotowane</span><strong id="orders">—</strong></div>
</section>
<section class="box"><h2>Aktualizacja i ceny</h2><p id="fresh"></p>
<p id="pricing"></p><button id="refresh" onclick="refreshNow()">Sprawdź Allegro teraz</button>
</section>
<section class="box"><h2>Kolejka i błędy</h2><pre id="details"></pre></section>
</main><script>
const el=(id)=>document.getElementById(id);
const fmt=(v)=>v===null||v===undefined?'—':Number(v).toLocaleString('pl-PL');
async function load(){
try{
 const r=await fetch('/api/monitor/status',{credentials:'same-origin'});
 const d=await r.json();if(!r.ok)throw Error(d.error||'Błąd');
 const a=d.allegro||{}, s=a.counts||{}, q=d.local||{};
 const t=d.throughput||{};el('allOffers').textContent=fmt(Object.keys(s).length===4?Object.values(s).reduce((a,b)=>a+b,0):null);el('pace').textContent=t.net_per_hour==null?'—':fmt(t.net_per_hour)+'/h';el('paceNote').textContent=t.stale?'Brak świeżych danych':t.minutes?'Pomiar '+fmt(t.minutes)+' min · cel 1000/h':'Zbieranie danych';
 el('active').textContent=fmt(s.ACTIVE);el('activating').textContent=fmt(s.ACTIVATING);
 el('inactive').textContent=fmt(s.INACTIVE);el('ended').textContent=fmt(s.ENDED);
 el('products').textContent=fmt(q.products);el('queue').textContent=fmt(q.queue_total);
 el('blocked').textContent=fmt(q.queue_status?.blocked||0);el('orders').textContent=fmt(q.orders);
 el('message').textContent=a.error?'Nie udało się potwierdzić aktualnych ofert: '+a.error:
   a.fetched_at?'Dane potwierdzone w Allegro: '+a.fetched_at:'Trwa pierwsze pobieranie z Allegro';
 el('fresh').textContent='Ostatnie potwierdzenie: '+(a.fetched_at||'brak')+
   ' | Import HomeScreen: '+(q.catalog_last_sync||'brak')+
   ' | Kontrola ofert: '+(q.inventory_last_check||'brak');
 el('pricing').textContent='Kontrola cen: '+(q.pricing_ready?'gotowa':'wymaga konfiguracji')+
   ' ('+(q.pricing_note||'—')+')';
 el('details').textContent=JSON.stringify({statusy_kolejki:q.queue_status,
   powody_bledow:q.blocked_reasons,nadzor:d.watchdog,ostatni_blad_monitora:a.error||null},null,2);
 el('refresh').disabled=Boolean(d.running);
}catch(e){el('message').textContent=e.message}
}
async function refreshNow(){
el('refresh').disabled=true;
try{const r=await fetch('/api/monitor/refresh',{method:'POST',
 headers:{'X-Requested-With':'Voltigo'},credentials:'same-origin'});
 const d=await r.json();if(!r.ok)throw Error(d.error||'Błąd');
 el('message').textContent='Pobieram najnowsze liczby bezpośrednio z Allegro…';
}catch(e){el('message').textContent=e.message}
setTimeout(load,1500);
}
load();setInterval(load,5000);
</script></body></html>
"""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_stats():
    with db() as c:
        products = c.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        queue = {}
        blocked_reasons = []
        if "allegro_queue" in tables:
            queue = {row[0]: row[1] for row in c.execute(
                "SELECT status,COUNT(*) FROM allegro_queue GROUP BY status")}
            blocked_reasons = [
                {"reason": str(row[0] or "(bez powodu)")[:100], "count": row[1]}
                for row in c.execute(
                    "SELECT reason,COUNT(*) FROM allegro_queue WHERE status='blocked' "
                    "GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 6")]
        orders = (c.execute("SELECT COUNT(*) FROM voltigo_orders").fetchone()[0]
                  if "voltigo_orders" in tables else 0)
        catalog_last_sync = meta(c, "last_success", "")
        inventory_last_check = meta(c, "inventory_last_check", "")
    pricing_ok, pricing_note = pricing_ready()
    return {
        "products": products,
        "queue_total": sum(queue.values()),
        "queue_status": queue,
        "blocked_reasons": blocked_reasons,
        "orders": orders,
        "catalog_last_sync": catalog_last_sync,
        "inventory_last_check": inventory_last_check,
        "pricing_ready": pricing_ok,
        "pricing_note": pricing_note,
    }


def stored_snapshot():
    with db() as c:
        saved = meta(c, "monitor_allegro_snapshot", "")
    if not saved:
        return {"counts": {}, "fetched_at": None, "error": None}
    try:
        value = json.loads(saved)
        return value if isinstance(value, dict) else {"counts": {}, "fetched_at": None}
    except (ValueError, TypeError):
        return {"counts": {}, "fetched_at": None, "error": "Błędny zapis monitoringu"}


def live_price_sample(token):
    """Read published prices directly from the seller API; no offer writes."""
    code, body = allegro_get(token, "/sale/offers", {"publication.status":"ACTIVE","limit":10})
    if code != 200:
        return None
    sample = []
    with db() as c:
        for offer in body.get("offers") or []:
            oid = str(offer.get("id") or "")
            sku = str((offer.get("external") or {}).get("id") or "")
            price = (offer.get("sellingMode") or {}).get("price") or {}
            if not oid or not price.get("amount") or (offer.get("publication") or {}).get("status") != "ACTIVE":
                continue
            row = c.execute("SELECT ean,name FROM products WHERE sku=? LIMIT 1",(sku,)).fetchone() if sku else None
            sample.append({"id":oid,"sku":sku,"ean":str(row["ean"] or "") if row else "",
                           "name":str(offer.get("name") or (row["name"] if row else "")),
                           "price":str(price["amount"]),"currency":str(price.get("currency") or "")})
    return sample


def fetch_allegro_totals(valid_token):
    token = valid_token()
    if not token:
        raise ValueError("Brak ważnego połączenia OAuth Allegro")
    totals = {}
    for status in STATUSES:
        code, result = allegro_get(token, "/sale/offers",
                                   {"publication.status": status, "limit": 1})
        if code != 200:
            raise ValueError("Allegro API HTTP " + str(code) + " dla " + status)
        total = result.get("totalCount")
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError("Allegro nie zwróciło licznika totalCount dla " + status)
        totals[status] = total
    return totals


def refresh_snapshot(valid_token):
    if not LOCK.acquire(blocking=False):
        return False
    STATE["running"] = True
    STATE["last_attempt"] = utc_now()
    try:
        counts = fetch_allegro_totals(valid_token)
        snapshot = {"counts": counts, "fetched_at": utc_now(), "error": None}
        with db() as c:
            setmeta(c, "monitor_allegro_snapshot", json.dumps(snapshot))
            c.commit()
        record_active(counts["ACTIVE"])
        STATE["latest_error"] = ""
        if not STATE.get("price_sample_logged"):
            try:
                token = valid_token()
                sample = live_price_sample(token) if token else None
                if sample:
                    print("VOLTIGO_LIVE_PRICES: " + json.dumps(sample,ensure_ascii=False),flush=True)
                    STATE["price_sample_logged"] = True
            except Exception as exc:
                print("VOLTIGO_LIVE_PRICES: ERROR " + type(exc).__name__,flush=True)
        local = local_stats()
        print("VOLTIGO_MONITOR: SNAPSHOT " + json.dumps({
            "checked_at": snapshot["fetched_at"],
            "allegro": counts,
            "catalog_products": local["products"],
            "queue_total": local["queue_total"],
            "queue_status": local["queue_status"],
            "orders": local["orders"],
            "pricing_ready": local["pricing_ready"]
        }, ensure_ascii=False), flush=True)
    except (requests.RequestException, ValueError, TypeError, OSError) as exc:
        STATE["latest_error"] = str(exc)[:160]
        print("VOLTIGO_MONITOR: ERROR " + STATE["latest_error"], flush=True)
    finally:
        STATE["running"] = False
        LOCK.release()
    return True


def register_monitoring(app, protected, valid_token):
    @app.get("/monitor")
    @protected
    def monitor_page():
        return render_template_string(PAGE)

    @app.get("/api/monitor/status")
    @protected
    def monitor_status():
        snapshot = stored_snapshot()
        snapshot["error"] = STATE["latest_error"] or snapshot.get("error")
        from watchdog import snapshot as watchdog_snapshot
        return jsonify(allegro=snapshot, local=local_stats(), watchdog=watchdog_snapshot(), throughput=throughput(),
                       running=STATE["running"],
                       last_attempt=STATE["last_attempt"],
                       refresh_interval_seconds=REFRESH_SECONDS)

    @app.post("/api/monitor/refresh")
    @protected
    def monitor_refresh():
        if STATE["running"] or LOCK.locked():
            return jsonify(ok=True, already_running=True), 202
        threading.Thread(target=refresh_snapshot, args=(valid_token,),
                         daemon=True, name="voltigo-monitor-manual").start()
        return jsonify(ok=True, started=True), 202

    def scheduler():
        time.sleep(5)
        while True:
            refresh_snapshot(valid_token)
            time.sleep(REFRESH_SECONDS)

    from watchdog import register
    register("voltigo-allegro-monitor", scheduler)
