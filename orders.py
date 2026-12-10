"""Voltigo order watcher: read paid Allegro events and flag our own offers.

Read-only order discovery with event cursor and periodic checkout-form reconciliation.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

import requests
from flask import jsonify, render_template_string

from catalog import db, meta, setmeta
from saleplan import allegro_get
WATCH = os.getenv("VOLTIGO_ORDER_WATCH", "1") == "1"
POLL_SEC = max(120, int(os.getenv("VOLTIGO_ORDER_POLL_SEC", "180")))
STATE = {"running": False, "latest": "uruchamiam"}
MUTEX = threading.Lock()

VIEW = '''<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Voltigo — zamówienia</title>
<style>body{background:#0d1624;color:#edf6ff;font:16px system-ui;margin:0;padding:16px}main{max-width:780px;margin:auto}h1{font-size:30px}
section{padding:18px;margin:12px 0;background:#19283b;border:1px solid #33506b;border-radius:14px}.muted{color:#abc2d7}.num{font-size:30px;font-weight:800}
table{width:100%;border-collapse:collapse;display:block;overflow-x:auto}td,th{border-bottom:1px solid #344d66;padding:9px;font-size:13px;text-align:left}a{color:#9edbff}
</style></head><body><main><p><a href="/">← Panel Voltigo</a></p><h1>Zamówienia Allegro</h1>
<section><div class="num" id="count">—</div><p>Opłacone zamówienia dla ofert utworzonych przez Voltigo</p><p id="stat"></p></section>
<section><p class="muted">Odczyt działa automatycznie. Status realizacji i etykiet sprawdzisz w <a href="/homescreen">module HomeScreen</a>. Nie oznaczamy paczki jako wysłanej bez potwierdzenia przewoźnika.</p>
<div style="overflow-x:auto"><table><thead><tr><th>Numer zamówienia</th><th>Status</th><th>Oferta/SKU</th><th>Data</th></tr></thead><tbody id="rows"></tbody></table></div></section>
</main><script>async function refresh(){try{const r=await fetch('/api/orders/status');const d=await r.json();document.getElementById('count').textContent=d.count.toLocaleString('pl-PL');document.getElementById('stat').textContent=d.latest;document.getElementById('rows').textContent='';
for(let row of d.orders){let tr=document.createElement('tr');for(let v of [row.id,row.status,row.sku,row.updated_at]){let td=document.createElement('td');td.textContent=v||'';tr.appendChild(td)}document.getElementById('rows').appendChild(tr)}}catch(e){document.getElementById('stat').textContent=e.message}}
refresh();setInterval(refresh,20000)</script></body></html>'''


def init(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS voltigo_orders (
       id TEXT PRIMARY KEY, status TEXT, sku TEXT, updated_at TEXT, checked_at TEXT
    )""")
    conn.commit()


def fetch_one(token, order_id):
    code, body = allegro_get(token, "/order/checkout-forms/" + order_id)
    if code in (404,410):
        return None
    if code != 200:
        raise requests.RequestException("Checkout form HTTP "+str(code))
    item_ids = [str((x.get("offer") or {}).get("id") or "")
                for x in (body.get("lineItems") or [])]
    with db() as c:
        sql = "SELECT sku FROM allegro_queue WHERE offer_id IN (" + ",".join("?" for _ in item_ids) + ")"
        matched = c.execute(sql, tuple(item_ids)).fetchall() if item_ids else []
    if not matched:
        return None
    statuses = body.get("status", "")
    return {
        "id": order_id,
        "status": str(statuses)[:70],
        "sku": ", ".join(sorted(set(x["sku"] for x in matched)))[:180],
        "updated_at": str(body.get("updatedAt") or body.get("boughtAt") or "")[:45]
    }



def store_entry(entry):
    if not entry:
        return
    with db() as c:
        init(c)
        c.execute("""INSERT INTO voltigo_orders(id,status,sku,updated_at,checked_at)
            VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            status=excluded.status,sku=excluded.sku,
            updated_at=excluded.updated_at,checked_at=excluded.checked_at""",
            (entry["id"],entry["status"],entry["sku"],entry["updated_at"],datetime.now(timezone.utc).isoformat()))
        c.commit()


def reconcile_paid(token):
    # Independent sweep catches lost/malformed events and restores historic paid orders.
    # Limit a pass to 1000 records; only IDs, statuses and SKU are persisted.
    found = 0
    for offset in range(0, 1000, 100):
        code, data = allegro_get(token, "/order/checkout-forms",
                                 {"status":"READY_FOR_PROCESSING","limit":100,"offset":offset})
        if code != 200:
            raise requests.RequestException("Checkout list HTTP "+str(code))
        rows = data.get("checkoutForms") or []
        for order in rows:
            oid = str(order.get("id") or "")
            if not oid:
                continue
            with db() as c:
                known = c.execute("SELECT id FROM voltigo_orders WHERE id=?", (oid,)).fetchone()
            if known:
                continue
            entry = fetch_one(token, oid)
            if entry:
                store_entry(entry)
                found += 1
        if len(rows) < 100:
            break
    return found


def poll(valid_token):
    with MUTEX:
        STATE["running"] = True
    print("VOLTIGO_ORDERS: WATCH_STARTED", flush=True)
    last_sweep = 0
    try:
        while True:
            try:
                token = valid_token()
                if not token:
                    with MUTEX:
                        STATE["latest"] = "Allegro niepołączone"
                    time.sleep(POLL_SEC)
                    continue
                with db() as c:
                    init(c)
                    cursor = meta(c, "last_order_event_id")
                if time.monotonic() - last_sweep >= 600 or not last_sweep:
                    recovered = reconcile_paid(token)
                    last_sweep = time.monotonic()
                    print("VOLTIGO_ORDER_RECONCILE", recovered, flush=True)
                params = {"type": "READY_FOR_PROCESSING", "limit": 100}
                if cursor:
                    params["from"] = cursor
                code, payload = allegro_get(token, "/order/events", params)
                if code != 200:
                    with MUTEX:
                        STATE["latest"] = "API zamówień: HTTP " + str(code)
                    time.sleep(POLL_SEC)
                    continue
                events = payload.get("events") or []
                completed = 0
                latest_cursor = cursor
                for event in events:
                    eid = str(event.get("id") or "")
                    oid = str(((event.get("order") or {}).get("checkoutForm") or {}).get("id") or
                              (event.get("checkoutForm") or {}).get("id") or "")
                    if eid:
                        latest_cursor = eid
                    if not oid:
                        continue
                    entry = fetch_one(token, oid)
                    if entry:
                        store_entry(entry)
                        completed += 1
                if latest_cursor and latest_cursor != cursor:
                    with db() as c:
                        setmeta(c, "last_order_event_id", latest_cursor)
                        c.commit()
                with MUTEX:
                    STATE["latest"] = "Sprawdzono zamówienia. Nowych dla Voltigo: " + str(completed)
                if completed:
                    print("VOLTIGO_ORDERS: NEW", completed, flush=True)
                time.sleep(20 if len(events) == 100 else POLL_SEC)
            except (requests.RequestException, ValueError, OSError) as exc:
                with MUTEX:
                    STATE["latest"] = "Problem z odczytem Allegro; ponawiam automatycznie"
                print("VOLTIGO_ORDERS: RETRY", str(exc)[:120], flush=True)
                time.sleep(POLL_SEC)
    finally:
        with MUTEX:
            STATE["running"] = False


def register_orders(app, protected, valid_token):
    with db() as c:
        init(c)

    @app.get("/orders")
    @protected
    def orders_page():
        return render_template_string(VIEW)

    @app.get("/api/orders/status")
    @protected
    def orders_status():
        with db() as c:
            count = c.execute("SELECT COUNT(*) FROM voltigo_orders").fetchone()[0]
            rs = c.execute("""SELECT id,status,sku,updated_at FROM voltigo_orders
                              ORDER BY updated_at DESC LIMIT 50""").fetchall()
        with MUTEX:
            running = STATE["running"]
            latest = STATE["latest"]
        return jsonify(count=count, orders=[dict(x) for x in rs],
                       running=running, latest=latest,
                       supplier_order_api_connected=bool(os.getenv("HOMESCREEN_API_KEY")))

    if WATCH:
        threading.Thread(target=poll, args=(valid_token,),
                         daemon=True, name="voltigo-allegro-orders").start()
