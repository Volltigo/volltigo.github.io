"""Independent 4KOM catalog; normalized CSV input, no live publication."""
import csv, io, json, os, tempfile
import threading, time
from urllib.parse import urlparse
import requests
from pathlib import Path
from datetime import datetime, timezone
from flask import request, jsonify, render_template_string, Response
from fourkom_pricing import screen_catalog, canonical_gtin, valid_gtin
from catalog import db as hs_db, meta as hs_meta

DIR = Path(os.getenv("DATA_DIR", "/data")) / "fourkom"
FIELDS = {
    "supplier": ["sku","ean","name","purchase_gross","stock","fee_net_rate","shipping_gross","reserve_net","fee_fixed_net","shipping_waived","delivery_compatible","supplier_costs_confirmed"],
    "market": ["ean","market_total_gross","market_observed_at","market_source"],
}
def read(kind):
    try:
        return json.loads((DIR / (kind+".json")).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"rows": [], "updated": None}

def save(kind, rows):
    DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DIR)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as f:
            json.dump({"rows":rows,"updated":datetime.now(timezone.utc).isoformat()},f,ensure_ascii=False)
        os.replace(tmp, DIR / (kind+".json"))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def parse(raw, kind):
    s = raw.decode("utf-8-sig")
    if not s.strip():
        raise ValueError("Pusty plik")
    h = s.splitlines()[0]
    reader = csv.DictReader(io.StringIO(s), delimiter=";" if h.count(";")>h.count(",") else ",")
    required = FIELDS[kind][:5] if kind=="supplier" else FIELDS[kind]
    if not set(required).issubset(reader.fieldnames or []):
        raise ValueError("Wymagane kolumny: "+", ".join(required))
    rows=[]
    for row in reader:
        if len(rows)>=50000:
            raise ValueError("Limit 50000 wierszy")
        if not any(row.values()):
            continue
        clean={k:str(row.get(k) or "").strip() for k in FIELDS[kind]}
        rows.append(clean)
    if not rows:
        raise ValueError("Brak produktów")
    return rows

SYNC_LOCK = threading.Lock()
SYNC_STATUS = {}
MAX_FEED = 20 * 1024 * 1024

def sync_feed(kind):
    # Only deployment-admin configured endpoints, never URLs passed by a browser.
    prefix = "FOURKOM" if kind == "supplier" else "FOURKOM_MARKET"
    url = os.getenv(prefix + "_NORMALIZED_CSV_URL", "").strip()
    if not url:
        return
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Invalid HTTPS feed")
    allowed = {h.strip().lower() for h in os.getenv(prefix + "_ALLOWED_HOSTS","").split(",") if h.strip()}
    if parsed.hostname.lower() not in allowed:
        raise ValueError("Feed host not approved")
    token = os.getenv(prefix + "_BEARER_TOKEN","").strip()
    headers = {"Accept":"text/csv, application/octet-stream", "User-Agent":"Voltigo-4KOM/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = bytearray()
    with requests.get(url, headers=headers, stream=True, timeout=(15,90), allow_redirects=False) as res:
        if res.status_code != 200:
            raise ValueError("Feed returned non-200")
        for chunk in res.iter_content(65536):
            data.extend(chunk)
            if len(data) > MAX_FEED:
                raise ValueError("Feed exceeds limit")
    rows = parse(bytes(data),kind)
    save(kind,rows)

def sync_loop():
    while True:
        for kind in ("supplier", "market"):
            prefix = "FOURKOM" if kind == "supplier" else "FOURKOM_MARKET"
            if not os.getenv(prefix + "_NORMALIZED_CSV_URL","").strip():
                continue
            with SYNC_LOCK:
                try:
                    sync_feed(kind)
                    SYNC_STATUS[kind]="ok"
                except Exception:
                    # No credentials or token-bearing URLs in logs or response.
                    SYNC_STATUS[kind]="sync_failed_previous_snapshot_retained"
        time.sleep(3600)

def report():
    suppliers, market = read("supplier"), read("market")
    by_ean={}
    for row in market["rows"]:
        if valid_gtin(row["ean"]):
            ean=canonical_gtin(row["ean"])
            if ean in by_ean:
                # Reject ambiguous market matches instead of selecting arbitrary price.
                by_ean[ean]={}
            else:
                by_ean[ean]={k:v for k,v in row.items() if k!="ean"}
    rows=[]
    for row in suppliers["rows"]:
        prices=by_ean.get(canonical_gtin(row["ean"]),{}) if valid_gtin(row["ean"]) else {}
        rows.append(dict(row, **prices))
    with hs_db() as c:
        verified=bool(hs_meta(c,"last_success"))
        eans=[r[0] for r in c.execute("SELECT ean FROM products WHERE ean IS NOT NULL")]
    result=screen_catalog(rows,eans)
    for row, decision in zip(rows,result):
        if not verified and decision["status"]=="candidate":
            decision.update(status="blocked",reason="homescreen_catalog_unverified")
        decision.update({k:row.get(k) for k in ("name","stock","purchase_gross","market_total_gross")})
    return result,suppliers["updated"],market["updated"]

PAGE = """<!doctype html><html lang="pl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Voltigo — 4KOM</title><style>body{background:#0d1624;color:#edf6ff;font:15px system-ui;margin:16px}a{color:#9edbff}section{background:#19283b;border:1px solid #33506b;border-radius:12px;padding:14px;margin:12px 0}button{background:#f47a19;color:white;border:0;border-radius:8px;padding:10px}input,select{max-width:95%;padding:8px}td,th{padding:8px;border-bottom:1px solid #34506b;text-align:left}table{border-collapse:collapse;min-width:800px}</style>
<a href="/">← Voltigo</a><h1>4KOM – katalog niezależny</h1><p id="stats"></p><section>
<h2>Import produktów i cen konkurencji</h2><p>Źródło: <a href="https://dealavo.com/pl/dane/">Dealavo</a> lub inne autoryzowane dane. API nie jest połączone. Obsługiwany jest ujednolicony CSV.</p>
<input type="file" id="supplier" accept=".csv"><button onclick="upload('supplier')">Importuj 4KOM</button><br>
<input type="file" id="market" accept=".csv"><button onclick="upload('market')">Importuj ceny rynku</button>
<p><a href="/api/4kom/template/supplier">Wzór 4KOM</a> · <a href="/api/4kom/template/market">Wzór cen</a> · <a href="/api/4kom/eans">Eksport EAN do monitoringu</a></p><p id="msg"></p></section>
<section><input id="q" placeholder="Nazwa, EAN, SKU" onchange="page=1;load()"><select id="filter" onchange="page=1;load()"><option value="">Wszystkie</option><option value="candidate">Rentowne do kontroli</option><option value="blocked">Zablokowane</option></select>
<div style="overflow:auto"><table><thead><tr><th>Produkt</th><th>EAN</th><th>Stan</th><th>Zakup brutto</th><th>Rynek z dostawą</th><th>Cena minimalna</th><th>Proponowana</th><th>Zysk netto przed PIT</th><th>Decyzja</th></tr></thead><tbody id="rows"></tbody></table></div>
<p id="pages"></p><button onclick="page=Math.max(1,page-1);load()">Wstecz</button> <button onclick="page++;load()">Dalej</button></section>
<script>let page=1,seq=0;const e=id=>document.getElementById(id);
async function api(url,opts){let r=await fetch(url,opts),d=await r.json();if(!r.ok)throw Error(d.error||'Błąd');return d}
async function upload(kind){try{let f=e(kind).files[0];if(!f)throw Error('Wybierz plik');let d=await api('/api/4kom/import/'+kind,{method:'POST',headers:{'X-Requested-With':'Voltigo','Content-Type':'text/csv'},body:f});e('msg').textContent='Zapisano '+d.count;page=1;load()}catch(x){e('msg').textContent=x.message}}
async function load(){let id=++seq;try{let d=await api('/api/4kom/products?'+new URLSearchParams({q:e('q').value,filter:e('filter').value,page}));if(id!==seq)return;e('stats').textContent=d.count+' produktów | '+d.candidates+' kandydatów | '+(d.count-d.candidates)+' blokad | katalog: '+(d.supplier_updated||'brak')+' | rynek: '+(d.market_updated||'brak');e('rows').replaceChildren();for(let x of d.products){let tr=document.createElement('tr');for(let v of [x.name,x.ean,x.stock,x.purchase_gross,x.market_total_gross,x.minimum_total_gross,x.proposed_total_gross,x.profit_net,x.reason]){let td=document.createElement('td');td.textContent=v??'—';tr.append(td)}e('rows').append(tr)}e('pages').textContent='Strona '+page+' | '+d.total+' wyników'}catch(x){e('stats').textContent=x.message}}
load();</script></html>"""

def register_fourkom(app, protected):
    if os.getenv("FOURKOM_SYNC_ENABLED", "0") == "1":
        threading.Thread(target=sync_loop, daemon=True, name="fourkom-feed-sync").start()

    @app.get("/4kom")
    @protected
    def fourkom_page():
        return render_template_string(PAGE)

    @app.post("/api/4kom/import/<kind>")
    @protected
    def fourkom_import(kind):
        if kind not in FIELDS:
            return jsonify(error="Nieznany typ danych"),404
        try:
            request.max_content_length=20*1024*1024
            rows=parse(request.get_data(),kind)
            save(kind,rows)
            return jsonify(count=len(rows))
        except (ValueError,UnicodeError,csv.Error):
            return jsonify(error="Niepoprawny CSV. Sprawdź wzór kolumn."),400

    @app.get("/api/4kom/template/<kind>")
    @protected
    def fourkom_template(kind):
        if kind not in FIELDS:
            return jsonify(error="Nieznany typ"),404
        return Response(",".join(FIELDS[kind])+"\n",mimetype="text/csv",headers={"Content-Disposition":"attachment; filename="+kind+".csv"})

    @app.get("/api/4kom/eans")
    @protected
    def fourkom_eans():
        eans=sorted({canonical_gtin(r["ean"]) for r in read("supplier")["rows"] if valid_gtin(r["ean"])})
        return Response("ean\n"+"\n".join(eans)+"\n",mimetype="text/csv",headers={"Content-Disposition":"attachment; filename=4kom-eans.csv"})

    @app.get("/api/4kom/products")
    @protected
    def fourkom_products():
        rows,s,m=report()
        q=request.args.get("q","").casefold()
        state=request.args.get("filter","")
        filtered=[r for r in rows if (not state or r["status"]==state) and (not q or q in " ".join(str(r.get(k) or "") for k in ("ean","sku","name")).casefold())]
        page=max(1,request.args.get("page",1,type=int))
        return jsonify(count=len(rows),candidates=sum(r["status"]=="candidate" for r in rows),total=len(filtered),products=filtered[(page-1)*30:page*30],supplier_updated=s,market_updated=m,sync_status=dict(SYNC_STATUS))
