"""HomeScreen full catalogue import for Voltigo.

Downloads all rows from the configured HomeScreen CSV to an on-disk SQLite
database. No offers are published to Allegro by this module.
"""
import csv
import io
import json
import os
import re
import sqlite3
import threading
import time
import zlib
from xml_catalog import xml_rows
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import jsonify, render_template_string, request

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "voltigo_catalog.sqlite3"
FEED_URL = (os.getenv("HOMESCREEN_XML_URL", "").strip()
            or os.getenv("HOMESCREEN_CSV_URL", "").strip())
FEED_FORMAT = os.getenv("HOMESCREEN_FEED_FORMAT", "auto").strip().lower()
MIN_ROWS = max(1, int(os.getenv("HOMESCREEN_MIN_ROWS", "1")))
SYNC_HOURS = max(1, int(os.getenv("HOMESCREEN_SYNC_HOURS", "6")))
STATE_LOCK = threading.Lock()
STATE = {"running": False, "processed": 0, "started": None, "error": None, "last_attempt_ts": 0}

HTML = r'''<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Voltigo — katalog HomeScreen</title>
<style>body{background:#0d1624;color:#edf6ff;font:16px system-ui;margin:0;padding:16px}
main{max-width:900px;margin:auto}h1{font-size:28px}.muted{color:#abc2d7}.panel{background:#19283b;border:1px solid #33506b;border-radius:14px;padding:18px;margin:14px 0}
button,a.action{display:inline-block;background:#ff791e;color:#fff;padding:12px 16px;border:0;border-radius:10px;font-weight:700;font-size:15px;text-decoration:none}
button:disabled{opacity:.5}input{width:100%;padding:12px;box-sizing:border-box;border-radius:8px;font-size:16px;background:#fff;border:0;color:#111}
table{width:100%;border-collapse:collapse;display:block;overflow-x:auto}td,th{border-bottom:1px solid #31445a;padding:9px;text-align:left;font-size:13px}th{color:#a7bfd3}
.stat{font-size:28px;font-weight:800}.ok{color:#6edba3}.warn{color:#ffcb78}
</style></head><body><main><p><a href="/" style="color:#9edbff">← Panel Voltigo</a></p>
<h1>Produkty HomeScreen</h1><p class="muted">Pełen katalog hurtowni. Oferty Allegro nie są jeszcze publikowane.</p>
<div class="panel"><div class="stat" id="count">—</div><p class="muted">Produktów zapisanych w bazie</p>
<p id="info">Sprawdzam import...</p><p id="sync"></p><button onclick="start()">Pobierz cały katalog teraz</button></div>
<div class="panel"><h2>Wyszukiwanie produktów</h2><input placeholder="Nazwa, kod, EAN" id="q" oninput="delayed()"/>
<div style="overflow-x:auto"><table><thead><tr><th>SKU</th><th>Nazwa</th><th>EAN</th><th>Cena źródłowa</th><th>Stan</th></tr></thead><tbody id="rows"></tbody></table></div>
<p class="muted" id="pages"></p><button onclick="load(-1)">Poprzednia</button> <button onclick="load(1)">Następna</button></div>
</main><script>
let page=1,timeout=null;
const el=(id)=>document.getElementById(id);
async function get(url,opts){let r=await fetch(url,opts);let d=await r.json();if(!r.ok)throw Error(d.error||'Błąd serwera');return d}
async function status(){try{const d=await get('/api/catalog/status');el('count').textContent=Number(d.count||0).toLocaleString('pl-PL');el('info').textContent=d.last_success?'Ostatni pełny import: '+d.last_success:'Pełny import jeszcze nieukończony';
el('sync').textContent=d.running?'Pobieranie produktów: '+Number(d.processed||0).toLocaleString('pl-PL')+'...':d.error?'Ostatni błąd: '+d.error:'Automatyczna synchronizacja co '+d.interval_hours+' h';
}catch(e){el('sync').textContent=e.message}}
async function start(){try{const d=await get('/api/catalog/sync',{method:'POST',headers:{'X-Requested-With':'Voltigo'}});el('sync').textContent='Pobieranie uruchomione'}catch(e){el('sync').textContent=e.message}}
async function load(delta=0){page=Math.max(1,page+delta);const q=encodeURIComponent(el('q').value);try{const d=await get('/api/catalog/products?page='+page+'&limit=30&q='+q);el('rows').textContent='';for(const p of d.products){let tr=document.createElement('tr');for(const v of [p.sku,p.name,p.ean,p.price,p.quantity]){let td=document.createElement('td');td.textContent=v??'';tr.appendChild(td)}el('rows').appendChild(tr)}
el('pages').textContent='Strona '+page+' • znaleziono: '+d.total.toLocaleString('pl-PL')}catch(e){el('pages').textContent=e.message}}
function delayed(){page=1;clearTimeout(timeout);timeout=setTimeout(()=>load(0),450)}
status();load(0);setInterval(()=>{status();},5000);
</script></body></html>'''


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("""CREATE TABLE IF NOT EXISTS products (
      ordinal INTEGER PRIMARY KEY,
      sku TEXT, ean TEXT, name TEXT, price TEXT, quantity TEXT, payload BLOB
    )""")
    conn.commit()
    return conn


def meta(conn, key, default=""):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def setmeta(conn, key, value):
    conn.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


def normalized(k):
    return re.sub(r"[^a-z0-9ąćęłńóśźż]", "", str(k).casefold())


def pick(row, *names):
    mapping = {normalized(k): v for k, v in row.items() if isinstance(k, str)}
    for n in names:
        v = mapping.get(normalized(n))
        if v is not None and str(v).strip():
            return str(v).strip()[:255]
    return ""


def import_catalog():
    with STATE_LOCK:
        STATE.update(running=True, processed=0, started=now_iso(), error=None)
    conn = None
    print("VOLTIGO_CATALOG: START", flush=True)
    try:
        feed = urlparse(FEED_URL)
        if feed.scheme != "https" or feed.hostname != "b2b.homescreen.pl":
            raise ValueError("Niepoprawny adres pliku HomeScreen")
        conn = db()
        conn.execute("DROP TABLE IF EXISTS products_import")
        conn.execute("""CREATE TABLE products_import (
          ordinal INTEGER PRIMARY KEY,
          sku TEXT, ean TEXT, name TEXT, price TEXT, quantity TEXT, payload BLOB
        )""")
        conn.commit()
        count = 0
        columns = []
        with requests.get(FEED_URL, stream=True, timeout=(20, 180),
                          headers={"User-Agent": "VoltigoCatalog/2.0", "Accept-Encoding": "gzip"},
                          allow_redirects=False) as res:
            if res.status_code != 200:
                raise ValueError("HomeScreen HTTP " + str(res.status_code))
            fmt = FEED_FORMAT
            if fmt == "auto":
                fmt = "xml" if urlparse(FEED_URL).path.lower().endswith(".xml") else "csv"
            if fmt == "xml":
                res.raw.decode_content = True
                rows = xml_rows(res.raw)
                columns = ["xml_product_fields"]
            elif fmt == "csv":
                lines = res.iter_lines(chunk_size=65536, decode_unicode=False)
                try:
                    first_line = next(lines)
                except StopIteration:
                    raise ValueError("Plik HomeScreen jest pusty")
                header = first_line.decode("utf-8-sig", "replace") + "\n"
                sep = max((",", ";", "\t", "|"), key=lambda v: header.count(v))
                rows = csv.DictReader(__chain_first(header, lines), delimiter=sep)
                if not rows.fieldnames or len(rows.fieldnames) < 2:
                    raise ValueError("Nie rozpoznano kolumn pliku CSV")
                columns = list(rows.fieldnames)
                csv.field_size_limit(16_777_216)
            else:
                raise ValueError("HOMESCREEN_FEED_FORMAT must be xml, csv or auto")
            batch = []
            for row in rows:
                if not any(x for x in row.values() if x):
                    continue
                count += 1
                rec = {str(k): str(v) if v is not None else "" for k, v in row.items() if k is not None}
                sku = pick(rec, "sku", "symbol", "kod", "code", "kod produktu",
                           "kod_towaru", "indeks", "product_id", "id", "reference")
                ean = pick(rec, "ean", "ean13", "barcode", "kod_ean", "gtin")
                name = pick(rec, "nazwa", "nazwa produktu", "nazwa_towaru",
                            "name", "product_name", "title")
                price = pick(rec, "cena netto", "cena_netto", "cena", "price",
                             "price_net", "net_price", "price_pln", "wholesale_price",
                             "prices_wholesale_price", "pricing_wholesale_price",
                             "prices_net", "pricing_net")
                quantity = pick(rec, "stan", "stan magazynowy", "ilosc", "ilość",
                                "stock", "quantity", "qty", "available",
                                "stock_quantity", "stock_available")
                raw = zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), level=3)
                batch.append((count, sku, ean, name, price, quantity, raw))
                if len(batch) >= 500:
                    conn.executemany("INSERT INTO products_import VALUES (?,?,?,?,?,?,?)", batch)
                    conn.commit()
                    batch.clear()
                    with STATE_LOCK:
                        STATE["processed"] = count
                    if count % 5000 == 0:
                        print("VOLTIGO_CATALOG: IMPORTED", count, flush=True)
            if batch:
                conn.executemany("INSERT INTO products_import VALUES (?,?,?,?,?,?,?)", batch)
                conn.commit()
        if count < MIN_ROWS:
            raise ValueError(
                f"Katalog zawiera {count} wierszy, mniej niż wymagane {MIN_ROWS}. "
                "Sprawdź zakres marek i kategorii pliku FULL HomeScreen.")
        valid = conn.execute(
            "SELECT COUNT(DISTINCT sku) FROM products_import "
            "WHERE TRIM(sku) != '' AND TRIM(price) != ''"
        ).fetchone()[0]
        if valid < MIN_ROWS:
            raise ValueError(
                f"Poprawnych, unikatowych SKU z ceną: {valid}; wymagane {MIN_ROWS}. "
                "Sprawdź mapowanie XML i cennik B2B.")
        if count == 0:
            raise ValueError("Nie pobrano żadnych produktów")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS products")
        conn.execute("ALTER TABLE products_import RENAME TO products")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_prod_sku ON products(sku)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_prod_ean ON products(ean)")
        setmeta(conn, "count", count)
        setmeta(conn, "last_success", now_iso())
        setmeta(conn, "columns", json.dumps(columns, ensure_ascii=False))
        conn.commit()
        print("VOLTIGO_CATALOG: COMPLETE", count, flush=True)
        with STATE_LOCK:
            STATE["processed"] = count
            STATE["error"] = None
    except Exception as exc:
        # Keep previous completed catalogue if a refresh fails.
        with STATE_LOCK:
            STATE["error"] = (str(exc) or "Nieznany błąd importu")[:220]
        if conn:
            conn.rollback()
        app_log_error(exc)
    finally:
        if conn:
            conn.close()
        with STATE_LOCK:
            STATE["running"] = False


def __chain_first(first, stream):
    yield first
    for raw_line in stream:
        yield raw_line.decode("utf-8", "replace") + "\n"


def app_log_error(exc):
    import logging
    logging.exception("Voltigo katalog: import nieudany: %s", exc)


def sync_start():
    with STATE_LOCK:
        if STATE["running"]:
            return False
        STATE["running"] = True
        STATE["last_attempt_ts"] = time.time()
    thread = threading.Thread(target=import_catalog, name="homescreen-csv-full-sync", daemon=True)
    thread.start()
    return True


def scheduler():
    while True:
        try:
            with db() as c:
                last = meta(c, "last_success")
            overdue = True
            if last:
                timestamp = datetime.fromisoformat(last).timestamp()
                overdue = time.time() - timestamp >= SYNC_HOURS * 3600
            with STATE_LOCK:
                running = STATE["running"]
                retry_allowed = time.time() - STATE["last_attempt_ts"] >= 3600
            if overdue and not running and retry_allowed:
                sync_start()
        except Exception as exc:
            app_log_error(exc)
        time.sleep(120)


def repair_catalog_fields():
    """Backfill mappings from already downloaded raw supplier JSON rows.
    Changes only local SQLite columns. Safe to repeat on every restart.
    """
    repaired = 0
    with db() as c:
        cursor = c.execute(
            "SELECT ordinal,payload,sku,price FROM products WHERE sku='' OR price=''")
        while True:
            batch = cursor.fetchmany(500)
            if not batch:
                break
            updates = []
            for row in batch:
                try:
                    p = json.loads(zlib.decompress(row["payload"]).decode("utf-8"))
                    sku = row["sku"] or str(p.get("reference", "")).strip()
                    price = row["price"] or str(p.get("wholesale_price", "")).strip()
                    updates.append((sku[:255], price[:255], row["ordinal"]))
                except (ValueError, KeyError, TypeError, zlib.error):
                    continue
            if updates:
                c.executemany("UPDATE products SET sku=?,price=? WHERE ordinal=?", updates)
                repaired += len(updates)
        c.commit()
    print("VOLTIGO_CATALOG_REPAIRED", repaired, flush=True)


def register_catalog(app, protected):
    # This file is imported once in the Waitress process (single process).
    initial = db()
    initial.close()
    repair_catalog_fields()

    @app.get("/catalog")
    @protected
    def catalog_page():
        return render_template_string(HTML)

    @app.get("/api/catalog/status")
    @protected
    def catalog_status():
        with STATE_LOCK:
            progress = dict(STATE)
        with db() as c:
            count = int(meta(c, "count", "0"))
            last_success = meta(c, "last_success")
            columns_json = meta(c, "columns", "[]")
        return jsonify(count=count, last_success=last_success, columns=json.loads(columns_json),
                       running=progress["running"], processed=progress["processed"],
                       started=progress["started"], error=progress["error"],
                       interval_hours=SYNC_HOURS, auto_sync=True)

    @app.post("/api/catalog/sync")
    @protected
    def catalog_sync():
        if not sync_start():
            return jsonify(error="Import jest już uruchomiony"), 409
        return jsonify(ok=True, message="Rozpoczęto pobieranie pełnego katalogu"), 202

    @app.get("/api/catalog/products")
    @protected
    def catalog_products():
        page = min(100000, max(1, int(request.args.get("page", "1"))))
        limit = min(100, max(1, int(request.args.get("limit", "30"))))
        q = str(request.args.get("q", "")).strip()[:120]
        where = ""
        params = ()
        if q:
            where = "WHERE sku LIKE ? OR name LIKE ? OR ean LIKE ?"
            search = "%" + q.replace("%", "\\%").replace("_", "\\_") + "%"
            where = "WHERE sku LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' OR ean LIKE ? ESCAPE '\\'"
            params = (search, search, search)
        with db() as c:
            total = c.execute(f"SELECT COUNT(*) FROM products {where}", params).fetchone()[0]
            rs = c.execute(
                f"SELECT sku,ean,name,price,quantity FROM products {where} ORDER BY ordinal LIMIT ? OFFSET ?",
                (*params, limit, (page-1)*limit)
            ).fetchall()
        return jsonify(total=total, page=page, limit=limit,
                       products=[dict(x) for x in rs])

    thread = threading.Thread(target=scheduler, name="voltigo-catalog-scheduler", daemon=True)
    thread.start()

    @app.get("/api/catalog/field-samples")
    @protected
    def catalog_field_samples():
        with db() as c:
            rows = c.execute("SELECT payload FROM products ORDER BY ordinal LIMIT 3").fetchall()
        def subset(raw):
            p = json.loads(zlib.decompress(raw).decode("utf-8"))
            keys = ("reference","ean13","name","wholesale_price","srp","quantity","categories_names","manufacturer_name","mpn","weight","images","description_short")
            return {k: (str(p.get(k,""))[:280] if k != "images" else str(p.get(k,""))[:140]) for k in keys}
        return jsonify(samples=[subset(row["payload"]) for row in rows])
