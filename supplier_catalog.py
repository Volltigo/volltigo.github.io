"""Read-only supplier CSV ingestion, separate from legacy HS/Allegro tables."""
import csv
import io
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse
import requests
from flask import jsonify, request, render_template_string
from supplier_routing import SUPPLIERS
from fourkom import positive_integer

DATA = Path(os.getenv("DATA_DIR", "/data"))
LIMIT = 48 * 1024 * 1024
LOCK = threading.Lock()
HOSTS = {"4kom": ("4kom.pl", "idosell.com"), "tfo": ("telforceone.pl",)}
ERRORS = {}
ALIASES = {
    "sku": ("sku", "symbol", "kod", "kod produktu", "kod towaru", "indeks", "reference", "product_id"),
    "ean": ("ean", "ean13", "gtin", "barcode", "kod ean"),
    "name": ("name", "nazwa", "nazwa produktu", "product_name", "title"),
    "stock": ("stock", "quantity", "qty", "stan", "stan magazynowy", "ilość", "ilosc"),
    "gross": ("price_gross", "gross_price", "cena brutto", "cena_brutto"),
    "net": ("price_net", "net_price", "cena netto", "cena_netto"),
    "vat": ("vat", "vat_rate", "stawka vat", "podatek vat"),
}

def normalized(value):
    return re.sub(r"[^a-z0-9ąćęłńóśźż]", "", str(value).strip().lower())

def decimal(value):
    v = Decimal(str(value).strip().replace("\u00a0","").replace(" ","").replace(",",".").removesuffix("%"))
    if not v.is_finite() or v < 0:
        raise ValueError("Invalid amount")
    return v

def parse_csv(raw):
    try:
        body = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        body = raw.decode("cp1250")
    dialect = csv.Sniffer().sniff(body[:8192], delimiters=";,\t|")
    reader = csv.DictReader(io.StringIO(body), dialect=dialect)
    cols = {normalized(x): x for x in reader.fieldnames or []}
    fields = {k: next((cols[normalized(a)] for a in names if normalized(a) in cols), None)
              for k,names in ALIASES.items()}
    if not all(fields[k] for k in ("sku", "ean", "name", "stock")) or not (
        fields["gross"] or (fields["net"] and fields["vat"])
    ):
        raise ValueError("CSV requires SKU, EAN, name, stock and explicit gross price or net price plus VAT")
    products = {}
    rejected = 0
    for row in reader:
        try:
            sku = row[fields["sku"]].strip()
            ean = row[fields["ean"]].strip()
            name = row[fields["name"]].strip()
            stock = positive_integer(row[fields["stock"]], allow_zero=True)
            if fields["gross"]:
                gross = decimal(row[fields["gross"]])
            else:
                rate = decimal(row[fields["vat"]])
                if rate not in (0, 5, 8, 23):
                    raise ValueError("Unrecognized VAT rate")
                gross = decimal(row[fields["net"]]) * (1 + rate / 100)
            if not sku or not name or gross <= 0 or not (ean.isascii() and ean.isdigit() and len(ean) in (8,12,13,14)
                and sum(int(c)*(3 if i%2 else 1) for i,c in enumerate(reversed(ean)))%10 == 0):
                raise ValueError("Invalid product")
            if sku in products:
                raise RuntimeError("Duplicate supplier SKU: snapshot refused")
            products[sku] = (sku, ean, name, str(gross), stock)
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            rejected += 1
    if not products or rejected > len(products):
        raise ValueError("Empty or mostly invalid supplier snapshot")
    return list(products.values()), rejected

def db():
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA / "supplier_catalog_v1.sqlite3", timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS supplier_products (supplier TEXT, sku TEXT, ean TEXT, name TEXT, purchase_gross TEXT, stock INTEGER, PRIMARY KEY(supplier,sku))")
    conn.execute("CREATE TABLE IF NOT EXISTS supplier_snapshots (supplier TEXT PRIMARY KEY, refreshed_at TEXT, rejected INTEGER)")
    return conn

def save_snapshot(supplier, raw):
    if supplier not in HOSTS or len(raw)>LIMIT:
        raise ValueError("Unsupported supplier or file too large")
    products, rejected = parse_csv(raw)
    with LOCK:
        with db() as c:
            c.execute("DELETE FROM supplier_products WHERE supplier=?", (supplier,))
            c.executemany("INSERT INTO supplier_products VALUES (?,?,?,?,?,?)",
                          [(supplier,*row) for row in products])
            c.execute("INSERT OR REPLACE INTO supplier_snapshots VALUES (?,?,?)",
                      (supplier,datetime.now(timezone.utc).isoformat(),rejected))
        ERRORS.pop(supplier,None)
    print("VOLTIGO_SUPPLIER_IMPORT",supplier,len(products),rejected,flush=True)
    return {"count":len(products),"available":sum(p[-1]>0 for p in products),"rejected":rejected}

def refresh(supplier):
    url = os.getenv(SUPPLIERS[supplier]["feed_var"], "").strip()
    if not url:
        return
    p = urlparse(url)
    host = p.hostname or ""
    if p.scheme != "https" or p.username or p.password or p.port not in (None,443) or not any(host==d or host.endswith("."+d) for d in HOSTS[supplier]):
        raise ValueError("Feed host not approved")
    with requests.get(url,timeout=(15,90),stream=True,allow_redirects=False) as res:
        if res.status_code != 200:
            raise ValueError("Feed HTTP "+str(res.status_code))
        buffer = bytearray()
        for block in res.iter_content(65536):
            buffer.extend(block)
            if len(buffer)>LIMIT:
                raise ValueError("Feed too large")
    save_snapshot(supplier,bytes(buffer))

def schedule():
    while True:
        for s in HOSTS:
            try:
                refresh(s)
            except Exception as e:
                # Exceptions from requests may contain private feed URLs.
                ERRORS[s] = type(e).__name__
                print("VOLTIGO_SUPPLIER_REFRESH_FAILED",s,type(e).__name__,flush=True)
        time.sleep(3600)

def statuses():
    with db() as c:
        result=[]
        for s in HOSTS:
            r=c.execute("SELECT COUNT(*) AS total,COALESCE(SUM(stock>0),0) AS available FROM supplier_products WHERE supplier=?",(s,)).fetchone()
            snap=c.execute("SELECT refreshed_at,rejected FROM supplier_snapshots WHERE supplier=?",(s,)).fetchone()
            result.append(dict(supplier=s,**dict(r),snapshot=dict(snap) if snap else None,
                               feed_configured=bool(os.getenv(SUPPLIERS[s]["feed_var"])),error=ERRORS.get(s)))
        return result

PAGE = "<!doctype html><html lang=\"pl\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>Voltigo — Hurtownie</title><style>body{background:#0d1624;color:#eef6ff;font:16px system-ui;margin:20px}main{max-width:760px;margin:auto}section{border:1px solid #34506b;border-radius:12px;padding:16px;margin:12px 0;background:#19283b}a{color:#9edbff}button{padding:10px;color:#fff;background:#a84e09;border:0;border-radius:8px}pre{white-space:pre-wrap;overflow-wrap:anywhere}input{max-width:100%}</style><main><a href=\"/\">Wróć do panelu</a><h1>Hurtownie Voltigo</h1><p>Import katalogu nie uruchamia sprzedaży. Dane i ceny każdej hurtowni są przechowywane oddzielnie.</p><section><h2>HomeScreen</h2><a href=\"/catalog\">Katalog HomeScreen</a> · <a href=\"/homescreen\">Realizacja zamówień</a><p id=\"hs\">Sprawdzam konfigurację...</p></section><section><h2>4KOM</h2><p id=\"4kom\">Sprawdzam...</p><input type=\"file\" id=\"file-4kom\" accept=\".csv,text/csv\"><button onclick=\"upload('4kom')\">Wczytaj CSV</button><p><a href=\"/api/supplier-catalog/4kom/products\">Podgląd produktów</a></p></section><section><h2>TelForceOne</h2><p id=\"tfo\">Sprawdzam...</p><input type=\"file\" id=\"file-tfo\" accept=\".csv,text/csv\"><button onclick=\"upload('tfo')\">Wczytaj CSV</button><p><a href=\"/api/supplier-catalog/tfo/products\">Podgląd produktów</a></p></section><pre id=\"result\"></pre></main><script>async function refresh(){try{const a=await fetch('/api/supplier-catalog/status');const d=await a.json();for(const s of d.suppliers){document.getElementById(s.supplier).textContent='Pozycji: '+s.total+' | Stan >0: '+s.available+' | Automatyczne źródło: '+(s.feed_configured?'skonfigurowane':'brak')+' | Ostatni import: '+(s.snapshot?.refreshed_at||'brak')+(s.error?' | Błąd: '+s.error:'')}const b=await fetch('/api/suppliers/status');const v=await b.json();document.getElementById('hs').textContent='Kalkulacja cen: '+(v.homescreen_pricing_ready?'gotowa':'zablokowana')+' — '+v.homescreen_pricing_reason}catch(e){document.getElementById('result').textContent='Błąd odczytu statusu'}}async function upload(s){const file=document.getElementById('file-'+s).files[0];if(!file)return;const p=document.getElementById('result');p.textContent='Import...';try{const r=await fetch('/api/supplier-catalog/'+s+'/import-csv',{method:'POST',headers:{'X-Requested-With':'Voltigo','Content-Type':'text/csv'},body:file});p.textContent=JSON.stringify(await r.json(),null,2);await refresh()}catch(e){p.textContent='Nie udało się wczytać pliku'}}refresh();</script></html>"


def register_supplier_catalog(app, protected):
    @app.get("/suppliers")
    @protected
    def supplier_page():
        return render_template_string(PAGE)

    @app.get("/api/supplier-catalog/status")
    @protected
    def supplier_catalog_status():
        return jsonify(suppliers=statuses(), mode="catalog_only")

    @app.get("/api/supplier-catalog/<supplier>/products")
    @protected
    def supplier_products(supplier):
        if supplier not in HOSTS:
            return jsonify(error="Unknown supplier"),404
        offset=max(0,request.args.get("offset",0,type=int))
        limit=max(1,min(250,request.args.get("limit",50,type=int)))
        with db() as c:
            rows=c.execute("SELECT * FROM supplier_products WHERE supplier=? ORDER BY sku LIMIT ? OFFSET ?",(supplier,limit,offset)).fetchall()
        return jsonify(products=[dict(r) for r in rows], mode="catalog_only")

    @app.post("/api/supplier-catalog/<supplier>/import-csv")
    @protected
    def import_csv(supplier):
        request.max_content_length=LIMIT
        try:
            return jsonify(save_snapshot(supplier,request.get_data(cache=False)))
        except (ValueError, RuntimeError, csv.Error, UnicodeError):
            return jsonify(error="Invalid or ambiguous CSV; previous snapshot retained"),400

    threading.Thread(target=schedule,name="voltigo-supplier-catalog",daemon=True).start()
