"""Voltigo automated HomeScreen-to-Allegro listing queue.

Prepare real Allegro drafts from in-stock HomeScreen products; avoid duplicate
external IDs and respect API throttling. Publication to ACTIVE must pass a
separate verified profitability and fulfilment gate.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
import sqlite3
import threading
import time
from datetime import datetime, timezone
from difflib import SequenceMatcher
from decimal import Decimal
import re
import zlib
from html import escape
from html.parser import HTMLParser
import requests
from flask import jsonify, render_template_string

from catalog import db, meta, setmeta, refresh_ready
from draft_repair import run_repair
from saleplan import API, ACCEPT, valid_gtin, decimal_value, stock_value, simulated_price, allegro_get

RUN = os.getenv("VOLTIGO_AUTO_DRAFTS", "0") == "1"
MAX_DRAFTS = max(1, min(20000, int(os.getenv("VOLTIGO_AUTO_DRAFT_LIMIT", "20000"))))
DELAY_SECONDS = max(0.1, min(30.0, float(os.getenv("VOLTIGO_AUTO_DRAFT_DELAY_SECONDS", "0.5"))))
WORKERS = max(1, min(24, int(os.getenv("VOLTIGO_DRAFT_WORKERS", "16"))))
DRAFT_BATCH = 1000
SHIPPING_ID = os.getenv("ALLEGRO_SHIPPING_RATE_ID", "").strip()
RETURN_ID = os.getenv("ALLEGRO_RETURN_POLICY_ID", "").strip()
COMPLAINT_ID = os.getenv("ALLEGRO_COMPLAINT_POLICY_ID", "").strip()
WORKER_LOCK = threading.Lock()
COUNTERS = {"active": False, "latest": "", "total_requests": 0}
_DRAFT_THREAD = None
_DRAFT_START_LOCK = threading.Lock()
TEMPLATE = '''<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Voltigo — automatyzacja Allegro</title>
<style>body{background:#0d1624;color:#edf6ff;font:16px system-ui;margin:0;padding:16px}main{max-width:760px;margin:auto}h1{font-size:29px}
section{padding:18px;margin:12px 0;background:#19283b;border:1px solid #33506b;border-radius:14px}.muted{color:#abc2d7}.big{font-size:28px;font-weight:800}
button{border:0;background:#f47a19;border-radius:10px;padding:12px 16px;color:white;font-size:16px;font-weight:bold}
pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:400px;overflow:auto;background:#0b1524;border-radius:12px;padding:14px}
a{color:#9edbff}</style></head><body><main><p><a href="/">← Panel Voltigo</a></p><h1>Automatyczne oferty Allegro</h1>
<section><div class="big" id="done">—</div><p>Produkty przetworzone przez kolejkę</p><p id="stat"></p></section>
<section><p class="muted">Tryb bezpieczny: szkice INACTIVE. Przygotowuje oferty z istniejącymi cennikami i regulaminami, bez dublowania SKU.</p>
<pre id="details">Sprawdzam...</pre></section></main>
<script>async function refresh(){try{const r=await fetch('/api/auto/status');const d=await r.json();document.getElementById('done').textContent=(d.stats?.total||0).toLocaleString('pl-PL');document.getElementById('stat').textContent='Przygotowane: '+(d.stats?.draft||0)+' | Poprawne: '+(d.stats?.ready||0)+' | Problemy: '+(d.stats?.blocked||0)+' | Aktywna kolejka: '+(d.worker_active?'tak':'nie');document.getElementById('details').textContent=JSON.stringify(d,null,2)}catch(e){document.getElementById('details').textContent=e.message}}
refresh();setInterval(refresh,5000);</script></body></html>'''


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_queue(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS allegro_queue (
       sku TEXT PRIMARY KEY NOT NULL, offer_id TEXT, status TEXT NOT NULL,
       price_gross TEXT, reason TEXT, updated_at TEXT, attempted_count INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_allegro_queue_state ON allegro_queue(status)")
    conn.commit()


def set_status(conn, sku, status, offer_id="", price="", reason=""):
    conn.execute("""INSERT INTO allegro_queue(sku,offer_id,status,price_gross,reason,updated_at,attempted_count)
        VALUES(?,?,?,?,?,?,1) ON CONFLICT(sku) DO UPDATE SET offer_id=excluded.offer_id,
        status=excluded.status, price_gross=excluded.price_gross,reason=excluded.reason,
        updated_at=excluded.updated_at,attempted_count=allegro_queue.attempted_count+1""",
        (sku, offer_id, status, price, str(reason)[:180], now_iso()))
    conn.commit()


def _title_match_score(source_title, catalog_title):
    """Compare order-independent tokens and guard against mismatched model numbers."""
    source = re.sub(r"\W+", "", str(source_title).casefold())[:120]
    catalog = re.sub(r"\W+", "", str(catalog_title).casefold())[:120]
    source_tokens = set(re.findall(r"[^\W_]{2,}", str(source_title).casefold()))
    catalog_tokens = set(re.findall(r"[^\W_]{2,}", str(catalog_title).casefold()))
    if not source_tokens or not catalog_tokens:
        return 0.0
    source_models = {x for x in source_tokens if any(ch.isdigit() for ch in x)}
    catalog_models = {x for x in catalog_tokens if any(ch.isdigit() for ch in x)}
    # Reject products whose model, generation, size or other numeric identifier differs.
    if source_models and catalog_models and source_models != catalog_models:
        return 0.0
    ordered_score = SequenceMatcher(None, source, catalog).ratio()
    shared = len(source_tokens.intersection(catalog_tokens))
    token_score = (2 * shared) / (len(source_tokens) + len(catalog_tokens))
    return max(ordered_score, token_score) if shared >= 2 else ordered_score


def _mpn_key(raw):
    return re.sub(r"[^a-z0-9]", "", str(raw or "").casefold())


def supplier_details(product):
    raw = product.get("payload")
    if not raw:
        return {}
    try:
        data = json.loads(zlib.decompress(raw))
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError, zlib.error):
        return {}


class _DescriptionText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template"):
            self.hidden += 1
        elif tag in ("br", "p", "li", "div", "h1", "h2", "h3") and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template"):
            self.hidden = max(0, self.hidden - 1)
        elif tag in ("p", "li", "div", "h1", "h2", "h3") and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def supplier_description(data):
    # Prefer the supplier short text, but keep the full description as fallback.
    for raw in (data.get("description_short"), data.get("description")):
        parser = _DescriptionText()
        parser.feed(str(raw or "")[:80000])
        lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
        chunks = [line[:1500] for line in lines if line and not re.search(
            r"https?://|www\.|[\w.+-]+@[\w.-]+\.[a-z]{2,}",line,flags=re.I)][:12]
        if chunks:
            content = "".join("<p>" + escape(x, quote=False) + "</p>" for x in chunks)
            return {"sections":[{"items":[{"type":"TEXT","content":content}]}]}
    return None


def _lookup_product_candidates(token, value, mode):
    code, body = allegro_get(token, "/sale/products",
                             {"phrase": value, "mode": mode, "language": "pl-PL"})
    if code in (408, 425, 429) or code >= 500:
        raise requests.HTTPError("Przejściowy błąd wyszukiwania Allegro HTTP " + str(code))
    return code, [x for x in (body.get("products") or []) if x.get("id") and x.get("name")]


def _cross_check_mpn(token, exact, mpn, product_name, brand):
    # Never choose an MPN-only hit: both Allegro searches must agree on ID.
    key = _mpn_key(mpn)
    brand_key = _mpn_key(brand)
    if not exact or len(key) < 5 or not any(c.isdigit() for c in key) or len(brand_key) < 3:
        return None
    code, mpn_hits = _lookup_product_candidates(token, mpn, "MPN")
    if code != 200:
        return None
    ids = {x["id"] for x in mpn_hits}
    matches = [x for x in exact if x["id"] in ids]
    if len(matches) != 1:
        return None
    name = str(matches[0]["name"])
    if brand_key not in _mpn_key(name) or brand_key not in _mpn_key(product_name):
        return None
    # Compare AFTER removing an MPN that one title might omit; still reject
    # different dimensions/generations via the same number guard.
    without_mpn = lambda t: re.sub(re.escape(str(mpn)), "", t, flags=re.I)
    if _title_match_score(without_mpn(product_name), without_mpn(name)) < 0.45:
        return None
    return matches[0]["id"]



def _catalog_values(data, names, ids=()):
    wanted = {_mpn_key(x) for x in names}
    values = []
    for p in (data.get("parameters") or []):
        if not isinstance(p, dict):
            continue
        if str(p.get("id")) not in ids and _mpn_key(p.get("name")) not in wanted:
            continue
        vals = p.get("values") or []
        if isinstance(vals, list):
            values.extend(str(v) for v in vals if isinstance(v, (str, int)))
    return values


def _identity_conflict(source_title, catalog_title, mpn):
    # Reject conflicting explicit colours, model numbers, capacities and sizes.
    # Additional tokens in only one title do not by themselves prove a mismatch.
    def tokens(title):
        text = re.sub(re.escape(str(mpn)), " ", str(title), flags=re.I) if mpn else str(title)
        return set(re.findall(r"[^\W_]+", text.casefold()))
    a, b = tokens(source_title), tokens(catalog_title)
    colors = (
        {"czarny","czarna","czarne","black"}, {"biały","biała","białe","white"},
        {"czerwony","czerwona","czerwone","red"}, {"niebieski","niebieska","blue"},
        {"zielony","zielona","green"}, {"różowy","różowa","pink"},
        {"szary","szara","grey","gray"}, {"fioletowy","fioletowa","purple"},
        {"żółty","żółta","yellow"}, {"złoty","złota","gold"},
        {"srebrny","srebrna","silver"}, {"przezroczysty","przezroczysta","transparent","clear"}
    )
    ca = {i for i,v in enumerate(colors) if a & v}
    cb = {i for i,v in enumerate(colors) if b & v}
    if ca and cb and ca.isdisjoint(cb):
        return True
    nums = lambda ts: {t for t in ts if any(ch.isdigit() for ch in t)}
    na, nb = nums(a), nums(b)
    if na and nb and not (na <= nb or nb <= na):
        return True
    variants = {"pro","max","plus","mini","ultra","lite","fe","se"}
    # If both list modifiers, neither may contradict the other.
    va, vb = a & variants, b & variants
    return bool(va and vb and va != vb)


def _supplier_identity_match(token, exact, gtin, mpn, brand, source_title):
    # A title mismatch can be overridden only by independently confirmed
    # supplier identifiers. Never create a new catalogue product here.
    mk, bk = _mpn_key(mpn), _mpn_key(brand)
    if not exact or len(mk) < 3 or len(bk) < 2:
        return None
    code, by_mpn = _lookup_product_candidates(token, mpn, "MPN")
    if code != 200:
        return None
    common = [x for x in exact if x["id"] in {m["id"] for m in by_mpn}]
    if len(common) != 1:
        return None
    chosen = common[0]
    code, detail = allegro_get(token, "/sale/products/" + str(chosen["id"]))
    if code in (408, 425, 429) or code >= 500:
        raise requests.HTTPError("Przejściowy błąd danych katalogowych HTTP " + str(code))
    if code != 200 or str(detail.get("id")) != str(chosen["id"]):
        return None
    eans = _catalog_values(detail, ("EAN","GTIN","EAN (GTIN)","Kod EAN"), ("225693",))
    if str(detail.get("ean") or ""):
        eans.append(str(detail["ean"]))
    if eans and str(gtin) not in {re.sub(r"\D","",v) for v in eans}:
        return None
    codes = _catalog_values(detail, ("Kod producenta","MPN","Numer katalogowy producenta","Manufacturer code","Kod produktu"))
    if codes and mk not in {_mpn_key(x) for x in codes}:
        return None
    brands = _catalog_values(detail, ("Marka","Producent","Brand","Manufacturer"))
    if brands and bk not in {_mpn_key(x) for x in brands}:
        return None
    catalog_name = str(detail.get("name") or chosen.get("name") or "")
    if not brands and bk not in _mpn_key(catalog_name):
        return None
    if _identity_conflict(source_title, catalog_name, mpn):
        return None
    # Both independent searches returned the same product and manufacturer
    # and variant evidence did not contradict the supplier's data.
    return str(chosen["id"])


# Cache only verified identities for one hour, across draft and publishing workers.
_IDENTITY_CACHE = {}
_IDENTITY_LOCK = threading.Lock()


def non_blocking_product_search(token, gtin, product_name, mpn="", brand=""):
    gtin = str(gtin or "").strip()
    if not valid_gtin(gtin):
        return None, "Brak poprawnego EAN"
    key = (gtin, _mpn_key(mpn), _mpn_key(brand), str(product_name))
    with _IDENTITY_LOCK:
        cached = _IDENTITY_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < 3600:
            return cached[1], ""
    code, exact = _lookup_product_candidates(token, gtin, "GTIN")
    if code != 200:
        return None, "wyszukiwanie produktu HTTP " + str(code)
    if not exact:
        return None, "Brak produktu w katalogu Allegro"
    exact = list({str(x["id"]): x for x in exact}.values())
    mk, bk = _mpn_key(mpn), _mpn_key(brand)
    # EAN is the primary key. MPN resolves multiple hits where available.
    if len(exact) > 1 and len(mk) >= 3:
        status, by_mpn = _lookup_product_candidates(token, mpn, "MPN")
        if status == 200:
            common = [x for x in exact if x["id"] in {m["id"] for m in by_mpn}]
            if common:
                exact = common
    if len(exact) != 1:
        return None, "EAN wskazuje kilka podobnych produktów"
    chosen = exact[0]
    pid = str(chosen["id"])
    status, detail = allegro_get(token, "/sale/products/" + pid)
    if status in (408, 425, 429) or status >= 500:
        raise requests.HTTPError("Przejściowy błąd danych katalogowych HTTP " + str(status))
    if status != 200 or str(detail.get("id")) != pid:
        return None, "Brak potwierdzenia produktu Allegro"
    eans = _catalog_values(detail, ("EAN","GTIN","EAN (GTIN)","Kod EAN"), ("225693",))
    if detail.get("ean"):
        eans.append(str(detail["ean"]))
    if eans and gtin.lstrip("0") not in {re.sub(r"\D","",v).lstrip("0") for v in eans}:
        return None, "Sprzeczny EAN w katalogu Allegro"
    codes = _catalog_values(detail, ("Kod producenta","MPN","Numer katalogowy producenta","Manufacturer code","Kod produktu"))
    if mk and codes and mk not in {_mpn_key(x) for x in codes}:
        return None, "Sprzeczny kod producenta"
    brands = _catalog_values(detail, ("Marka","Producent","Brand","Manufacturer"))
    if bk and brands and bk not in {_mpn_key(x) for x in brands}:
        return None, "Sprzeczna marka producenta"
    # No similarity threshold on titles; retain a guard on explicit variant conflicts.
    if _identity_conflict(product_name, str(detail.get("name") or chosen.get("name") or ""), mpn):
        return None, "Sprzeczny wariant produktu"
    with _IDENTITY_LOCK:
        if len(_IDENTITY_CACHE) >= 25000:
            _IDENTITY_CACHE.clear()
        _IDENTITY_CACHE[key] = (time.monotonic(), pid)
    return pid, ""


def get_existing_offer(token, sku):
    code, body = allegro_get(token, "/sale/offers", {"external.id": sku, "limit": 1})
    if code in (408, 425, 429) or code >= 500:
        raise requests.HTTPError("Przejściowy błąd wyszukiwania ofert HTTP " + str(code))
    if code != 200:
        raise requests.HTTPError("Błąd wyszukiwania duplikatów " + str(code))
    offers = body.get("offers") or []
    for offer in offers:
        if ((offer.get("external") or {}).get("id")) == sku:
            return str(offer.get("id")), str((offer.get("publication") or {}).get("status") or "EXISTS")
    return None, None


def try_draft(token, product):
    sku = str(product["sku"] or "").strip()
    if not sku:
        return "blocked", "", "", "Brak kodu SKU"
    if not valid_gtin(product["ean"]):
        return "blocked", "", "", "Brak poprawnego EAN"
    cost = decimal_value(product["price"])
    if cost is None:
        return "blocked", "", "", "Nieprawidłowa cena hurtowa"
    qty = stock_value(product["quantity"])
    if qty < 1:
        return "blocked", "", "", "Brak stanu magazynowego"
    title = str(product["name"] or "").strip()
    if not title:
        return "blocked", "", "", "Brak nazwy"
    price = simulated_price(cost)
    if not price:
        return "blocked", "", "", "Cena sprzedaży niemożliwa do obliczenia"

    existing, current = get_existing_offer(token, sku)
    if existing:
        if current == "ACTIVE":
            return "active", existing, price, current
        if current in ("INACTIVE", "ENDED"):
            return "ready", existing, price, "Ponowna kontrola istniejącej oferty: " + current
        return "existing", existing, price, current

    details = supplier_details(product)
    product_id, error = non_blocking_product_search(
        token, str(product["ean"]).strip(), title,
        str(details.get("mpn") or "").strip(), str(details.get("manufacturer_name") or "").strip())
    if not product_id:
        return "blocked", "", price, error

    body = {
        "productSet": [{"product": {"id": product_id}}],
        "name": title[:75],
        "sellingMode": {"price": {"amount": price, "currency": "PLN"}},
        "stock": {"available": min(10, qty)},
        "publication": {"status": "INACTIVE"},
        "external": {"id": sku[:100]},
        "delivery": {"shippingRates": {"id": SHIPPING_ID}},
        "afterSalesServices": {
            "returnPolicy": {"id": RETURN_ID},
            "impliedWarranty": {"id": COMPLAINT_ID}
        }
    }
    desc = supplier_description(details)
    if not desc:
        return "blocked", "", price, "Brak poprawnego opisu HomeScreen"
    body["description"] = desc
    res = requests.post(API + "/sale/product-offers", json=body,
                        headers={"Authorization": f"Bearer {token}",
                                 "Accept": ACCEPT, "Content-Type": ACCEPT,
                                 "User-Agent": "VoltigoAutomatic/1.0"}, timeout=30)
    if res.status_code == 429 or res.status_code >= 500:
        raise requests.HTTPError("Allegro chwilowo niedostępne " + str(res.status_code))
    try:
        answer = res.json()
    except ValueError:
        answer = {}
    if res.status_code not in (200, 201, 202) or not answer.get("id"):
        return "blocked", "", price, "Oferta odrzucona: " + str(res.status_code) + " " + str((answer.get("errors") or [])[:1])[:100]
    offer_id = str(answer["id"])
    try:
        verify_code, saved = allegro_get(token, "/sale/product-offers/" + offer_id)
    except requests.RequestException:
        return "draft", offer_id, price, "Zapis wysłany; odczyt oferty chwilowo niedostępny"
    actual_set = saved.get("productSet") or [] if verify_code == 200 else []
    actual_product = ((actual_set[0].get("product") or {}).get("id")) if len(actual_set) == 1 else None
    if (verify_code != 200 or str(saved.get("id")) != offer_id
        or (saved.get("publication") or {}).get("status") != "INACTIVE"
        or (saved.get("external") or {}).get("id") != sku[:100]
        or actual_product != product_id
        or decimal_value(((saved.get("sellingMode") or {}).get("price") or {}).get("amount")) != decimal_value(price)):
        return "draft", offer_id, price, "Szkic zapisany, ale ponowny odczyt nie potwierdził wszystkich pól"
    val = (saved.get("validation") or {}).get("errors") or (answer.get("validation") or {}).get("errors") or []
    return ("draft" if val else "ready"), offer_id, price, ((val[0].get("userMessage") or val[0].get("code") or "Błąd walidacji") if val else "")


def current_stats(conn):
    rows = conn.execute("SELECT status,COUNT(*) AS n FROM allegro_queue GROUP BY status").fetchall()
    counts = {x["status"]: x["n"] for x in rows}
    return {**counts, "total": sum(counts.values()), "draft_count": counts.get("ready", 0) + counts.get("draft", 0),
            "blocked": counts.get("blocked", 0)}


def process_product(token, row):
    """One unit of work. All concurrency-safe bookkeeping is in SQLite."""
    sku = str(row["sku"])
    try:
        state, offer_id, gross, message = try_draft(token, row)
        with db() as c:
            set_status(c, sku, state, offer_id, gross, message)
        with WORKER_LOCK:
            COUNTERS["latest"] = sku + ": " + state
            COUNTERS["total_requests"] += 1
        if state in ("ready", "draft", "existing"):
            print("VOLTIGO_BATCH: CREATED",
                  json.dumps({"sku": sku, "status": state, "offer_id": offer_id},
                             ensure_ascii=False), flush=True)
        return state
    except requests.RequestException as exc:
        # Keep retryable failures out of permanent "blocked" state.
        with db() as c:
            set_status(c, sku, "retry", "", "", str(exc)[:160])
        print("VOLTIGO_BATCH: TRANSIENT " + sku + " " + str(exc)[:100], flush=True)
        return "retry"
    except (ValueError, sqlite3.Error) as exc:
        with db() as c:
            set_status(c, sku, "retry", "", "", str(exc)[:160])
        print("VOLTIGO_BATCH: RETRY " + sku + " " + str(exc)[:100], flush=True)
        return "retry"


def claim_products(max_batch):
    """Atomic reservation prevents duplicate offers in concurrent workers."""
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        records = c.execute(
            """SELECT p.sku,p.ean,p.name,p.price,p.quantity,p.payload
               FROM products p
               LEFT JOIN allegro_queue q ON q.sku=p.sku
               WHERE p.sku IS NOT NULL AND p.sku!=''
                 AND CAST(REPLACE(COALESCE(p.quantity,''), ',', '.') AS REAL) >= 1
                 AND (q.offer_id IS NULL OR q.offer_id='')
                 AND (q.sku IS NULL
                      OR (q.status='blocked' AND q.reason='Stan poniżej 2 sztuk')
                      OR (q.status='blocked' AND q.reason IN
                          ('Brak produktu w katalogu Allegro', 'Nazwa niezgodna z katalogiem Allegro',
                           'EAN wskazuje kilka podobnych produktów')
                          AND COALESCE(q.attempted_count,0) < 4
                          AND (julianday('now') - julianday(q.updated_at))*86400 >= 43200)
                      OR (q.status='retry' AND COALESCE(q.attempted_count,0) < 6
                          AND (julianday('now') - julianday(q.updated_at))*86400 >= 120))
               GROUP BY p.sku ORDER BY CASE WHEN q.sku IS NULL THEN 0 ELSE 1 END, MIN(p.ordinal) LIMIT ?""",
            (max_batch,)).fetchall()
        when = now_iso()
        c.executemany(
            """INSERT OR IGNORE INTO allegro_queue
               (sku,offer_id,status,price_gross,reason,updated_at,attempted_count)
               VALUES (?, '', 'processing', '', '', ?, 0)""",
            [(r["sku"], when) for r in records])
        c.executemany(
            """UPDATE allegro_queue SET status='processing',updated_at=?
               WHERE sku=? AND ((status='blocked' AND reason='Stan poniżej 2 sztuk')
                                OR (status='blocked' AND reason IN
                                    ('Brak produktu w katalogu Allegro', 'Nazwa niezgodna z katalogiem Allegro',
                                     'EAN wskazuje kilka podobnych produktów')
                                    AND COALESCE(attempted_count,0) < 4
                                    AND (julianday('now') - julianday(updated_at))*86400 >= 43200)
                                OR status='retry')""",
            [(when, r["sku"]) for r in records])
        c.commit()
        return [dict(r) for r in records]


def run_worker(valid_token):
    with WORKER_LOCK:
        COUNTERS["active"] = True
    print("VOLTIGO_BATCH: START limit=" + str(MAX_DRAFTS) +
          " workers=" + str(WORKERS), flush=True)
    try:
        if not all((SHIPPING_ID, RETURN_ID, COMPLAINT_ID)):
            print("VOLTIGO_BATCH: MISSING_SELLER_POLICIES", flush=True)
            return
        with db() as c:
            init_queue(c)
            # All "processing" work belonged to the previous stopped container.
            c.execute("UPDATE allegro_queue SET status='retry',updated_at=datetime('now','-5 minutes') "
                      "WHERE status='processing' AND (offer_id IS NULL OR offer_id='')")
            c.commit()
        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="offer") as pool:
            batches = 0
            while True:
                if not refresh_ready():
                    time.sleep(15)
                    continue
                with db() as c:
                    stats = current_stats(c)
                    if stats["draft_count"] >= MAX_DRAFTS:
                        print("VOLTIGO_BATCH: DRAFT_LIMIT", stats["draft_count"], flush=True)
                        break
                token = valid_token()
                if not token:
                    print("VOLTIGO_BATCH: NEEDS_ALLEGRO_AUTH", flush=True)
                    break
                code, count_info = allegro_get(token, "/sale/offers", {"publication.status":"INACTIVE","limit":1})
                total = count_info.get("totalCount") if code == 200 and isinstance(count_info,dict) else None
                if isinstance(total,bool) or not isinstance(total,int) or total < 0:
                    print("VOLTIGO_BATCH: DRAFT_COUNT_RETRY", code, flush=True)
                    time.sleep(60)
                    continue
                capacity = min(DRAFT_BATCH, max(0, MAX_DRAFTS - total - 50))
                if capacity == 0:
                    print("VOLTIGO_BATCH: WAIT_DRAFT_CAPACITY", total, flush=True)
                    time.sleep(60)
                    continue
                products = claim_products(capacity)
                if not products:
                    # Keep scanning for refreshed HomeScreen stock and retry rows.
                    # Never create duplicates: each SKU is reserved in SQLite first.
                    print("VOLTIGO_BATCH: IDLE_RECHECK_IN_180S", flush=True)
                    time.sleep(180)
                    continue
                futures = [pool.submit(process_product, token, p) for p in products]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception as exc:
                        print("VOLTIGO_BATCH: WORKER_EXCEPTION " + str(exc)[:180], flush=True)
                batches += 1
                if batches % 5 == 0:
                    with db() as c:
                        stats = current_stats(c)
                    print("VOLTIGO_BATCH: PROGRESS",
                          json.dumps({"processed": stats["total"], "ready": stats.get("ready", 0),
                                      "draft": stats.get("draft", 0), "blocked": stats["blocked"]}),
                          flush=True)
                # Back off briefly rather than hitting burst request limits.
                time.sleep(DELAY_SECONDS)
    except Exception as exc:
        print("VOLTIGO_BATCH: UNEXPECTED " + str(exc)[:200], flush=True)
    finally:
        with WORKER_LOCK:
            COUNTERS["active"] = False
        print("VOLTIGO_BATCH: STOP", flush=True)


def pilot_fee_check(valid_token):
    """Check one draft via the same guard as the automatic publisher."""
    time.sleep(20)
    try:
        token = valid_token()
        if not token:
            print("VOLTIGO_PILOT: NO_ALLEGRO_TOKEN", flush=True)
            return
        with db() as c:
            prior = c.execute(
                """SELECT sku,offer_id,status FROM allegro_queue
                   WHERE status IN ('activating','active')
                   ORDER BY updated_at DESC LIMIT 1""").fetchone()
        if prior:
            code, existing = allegro_get(token, "/sale/product-offers/" + str(prior["offer_id"]))
            pub = (existing.get("publication") or {}).get("status") if code == 200 else "UNKNOWN"
            print("VOLTIGO_PILOT: PUBLISHED_STATUS",
                  json.dumps({"http": code, "offer": prior["offer_id"], "publication": pub},
                             ensure_ascii=False), flush=True)
            if pub == "ACTIVE":
                with db() as c:
                    set_status(c, prior["sku"], "active", prior["offer_id"], "", "VERIFIED_ACTIVE")
                    setmeta(c, "pilot_active_offer", prior["offer_id"])
                    c.commit()
            return
        with db() as c:
            item = c.execute(
                """SELECT q.sku,q.offer_id,q.price_gross,p.price AS cost_net,p.quantity
                   FROM allegro_queue q JOIN products p ON p.sku=q.sku
                   WHERE q.status='ready' AND q.offer_id IS NOT NULL
                   ORDER BY q.updated_at LIMIT 1""").fetchone()
        if not item:
            print("VOLTIGO_PILOT: NO_VALIDATED_DRAFT_YET", flush=True)
            return
        code, offer = allegro_get(token, "/sale/product-offers/" + item["offer_id"])
        if code != 200:
            print("VOLTIGO_PILOT: OFFER_HTTP", code, flush=True)
            return
        errors = ((offer.get("validation") or {}).get("errors") or [])
        if errors:
            print("VOLTIGO_PILOT: OFFER_VALIDATION",
                  json.dumps([str(x.get("code")) for x in errors[:8]]), flush=True)
            return
        category = (offer.get("category") or {}).get("id")
        gross = str(((offer.get("sellingMode") or {}).get("price") or {}).get("amount") or "")
        cost_net = decimal_value(item["cost_net"])
        recommended_gross = simulated_price(cost_net) if cost_net else None
        if not category or decimal_value(gross) is None or not recommended_gross:
            print("VOLTIGO_PILOT: MISSING_CATEGORY_OR_PRICE", flush=True)
            return
        from autopublish import request_fee, review_worker
        from pricing import profit_margin
        fees, error = request_fee(token, category, recommended_gross, offer)
        if error or fees is None:
            print("VOLTIGO_PILOT: FEE_PREVIEW_FAILED", str(error)[:150], flush=True)
            return
        _, profit = profit_margin(recommended_gross, cost_net, fees)
        print("VOLTIGO_PILOT: FEE_CHECK",
              json.dumps({"sku": item["sku"], "offer": item["offer_id"],
                          "price_gross": recommended_gross, "cost_net": str(cost_net),
                          "fees": str(fees), "profit_after_costs": str(profit.quantize(Decimal("0.01"))),
                          "target_met": profit >= 0}, ensure_ascii=False), flush=True)
        with db() as c:
            setmeta(c, "pilot_fee_checked_offer", item["offer_id"])
            setmeta(c, "pilot_fee_profit", str(profit.quantize(Decimal("0.01"))))
            c.commit()
        # Prevent two publishers racing for the same ready row.
        if (os.getenv("VOLTIGO_PILOT_PUBLISH", "0") == "1"
                and os.getenv("VOLTIGO_AUTO_PUBLISH", "0") != "1" and profit >= 0):
            review_worker(token, item)
    except Exception as exc:
        print("VOLTIGO_PILOT: ERROR", str(exc)[:180], flush=True)



def startup_draft_audit(valid_token):
    """Bounded read-only diagnostics: no changes to offers or the queue."""
    time.sleep(3)
    try:
        with db() as c:
            reasons = c.execute(
                """SELECT COALESCE(NULLIF(reason,''),'(bez powodu)') AS reason,
                          COUNT(*) AS count
                   FROM allegro_queue WHERE status='draft'
                   GROUP BY reason ORDER BY count DESC LIMIT 8"""
            ).fetchall()
            sample = c.execute(
                """SELECT MIN(offer_id) AS offer_id
                   FROM allegro_queue
                   WHERE status='draft' AND offer_id IS NOT NULL AND offer_id!=''
                   GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 6"""
            ).fetchall()
        def redact(reason):
            return re.sub(r'(https?://\S+|\S+@\S+)', '[redacted]', str(reason))[:120]
        print("VOLTIGO_DRAFT_AUDIT REASONS " + json.dumps(
              [{"reason": redact(r["reason"]), "count": r["count"]} for r in reasons],
              ensure_ascii=False), flush=True)
        token = valid_token()
        if not token:
            print("VOLTIGO_DRAFT_AUDIT NO_TOKEN", flush=True)
            return
        rows = []
        for row in sample:
            code, offer = allegro_get(token, "/sale/product-offers/" + str(row["offer_id"]))
            info = {"http": code}
            if code == 200 and isinstance(offer, dict):
                info["status"] = (offer.get("publication") or {}).get("status")
                errors = (offer.get("validation") or {}).get("errors") or []
                info["errors"] = [{"code":str(e.get("code") or "")[:64],
                                  "path":str(e.get("path") or "")[:96]}
                                  for e in errors[:6] if isinstance(e, dict)]
            rows.append(info)
        print("VOLTIGO_DRAFT_AUDIT ALLEGRO " + json.dumps(rows), flush=True)
        with db() as c:
            coverage_sample = c.execute(
                """SELECT q.offer_id AS offer_id, q.sku AS sku
                   FROM allegro_queue q JOIN products p ON p.sku=q.sku
                   WHERE q.status='draft' AND q.reason LIKE 'Producent odpowiedzialny%'
                   AND q.offer_id IS NOT NULL AND q.offer_id!=''
                   AND CAST(REPLACE(COALESCE(p.quantity,''), ',', '.') AS REAL)>=1
                   ORDER BY q.offer_id LIMIT 24"""
            ).fetchall()
        counts = {"checked": 0, "producer": 0, "safety": 0, "both": 0,
                  "non_eu": 0, "unverified": 0}
        for row in coverage_sample:
            code, offer = allegro_get(token, "/sale/product-offers/" + str(row["offer_id"]))
            if code == 429:
                break
            if code != 200 or not isinstance(offer, dict):
                counts["unverified"] += 1
                continue
            productset = offer.get("productSet") or []
            if ((offer.get("publication") or {}).get("status") != "INACTIVE"
                or ((offer.get("external") or {}).get("id")) != row["sku"]
                or len(productset) != 1):
                counts["unverified"] += 1
                continue
            pid = str((productset[0].get("product") or {}).get("id") or "")
            if not re.fullmatch(r"[a-fA-F0-9-]{36}", pid):
                counts["unverified"] += 1
                continue
            code, product = allegro_get(token, "/sale/products/" + pid)
            if code == 429:
                break
            if code != 200 or not isinstance(product, dict) or product.get("id") != pid:
                counts["unverified"] += 1
                continue
            gs = product.get("productSafety") or {}
            producers = gs.get("responsibleProducers") or []
            safety = gs.get("safetyInformation") or {}
            producer = (len(producers) == 1 and bool(producers[0].get("id")))
            info = bool(safety.get("description") or safety.get("attachments"))
            counts["checked"] += 1
            counts["producer"] += int(producer)
            counts["safety"] += int(info)
            counts["both"] += int(producer and info)
            if producer:
                country = (((producers[0].get("producerData") or {}).get("address") or {})
                           .get("countryCode") or "")
                if country and country not in set("AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE".split()):
                    counts["non_eu"] += 1
            time.sleep(0.35)
        print("VOLTIGO_DRAFT_AUDIT GPSR " + json.dumps(counts), flush=True)
    except Exception as exc:
        print("VOLTIGO_DRAFT_AUDIT ERROR " + type(exc).__name__, flush=True)


def ensure_draft_worker(valid_token):
    global _DRAFT_THREAD
    if not RUN:
        return False
    with _DRAFT_START_LOCK:
        if _DRAFT_THREAD is not None and _DRAFT_THREAD.is_alive():
            return False
        _DRAFT_THREAD = threading.Thread(target=run_worker, args=(valid_token,),
                                         daemon=True, name="voltigo-automatic-drafts")
        _DRAFT_THREAD.start()
        return True


def register_autolister(app, protected, valid_token):
    with db() as c:
        init_queue(c)
        # Re-evaluate once after upgrading matching; keep records and existing offer IDs intact.
        # Only offers with no Allegro ID and a prior title-mismatch block are requeued.
        if meta(c, "allegro_name_rematch_version", "") != "supplier_identity_v4":
            requeued = c.execute(
                """UPDATE allegro_queue SET status='retry',attempted_count=0,
                   updated_at=datetime('now','-5 minutes')
                   WHERE sku IN (
                     SELECT q.sku FROM allegro_queue q JOIN products p ON p.sku=q.sku
                     WHERE q.status='blocked' AND q.reason IN ('Nazwa niezgodna z katalogiem Allegro',
                         'EAN wskazuje kilka podobnych produktów') AND (q.offer_id='' OR q.offer_id IS NULL)
                     AND CAST(REPLACE(COALESCE(p.quantity,''), ',', '.') AS REAL) >= 1
                     ORDER BY CASE WHEN q.reason='EAN wskazuje kilka podobnych produktów' THEN 0 ELSE 1 END,
                       p.ordinal)"""
            ).rowcount
            setmeta(c, "allegro_name_rematch_version", "supplier_identity_v4")
            print("VOLTIGO_BLOCKERS: REQUEUED_NAME_MISMATCH", requeued, flush=True)
            c.execute("""UPDATE allegro_queue SET status='ready',updated_at=datetime('now','-2 days')
                         WHERE offer_id IS NOT NULL AND offer_id!='' AND status='hold'
                         AND (reason LIKE 'Niepotwierdzona zgodność produktu z HomeScreen:%'
                              OR reason='Nazwa niezgodna z katalogiem Allegro'
                              OR reason='EAN wskazuje kilka podobnych produktów')""")
            c.commit()
        if meta(c, "voltigo_recovery_round", "") != "all_20261210_v1":
            c.execute("""CREATE TABLE IF NOT EXISTS voltigo_recovery_history AS
                         SELECT sku,offer_id,status,reason,updated_at,attempted_count
                         FROM allegro_queue WHERE 0""")
            c.execute("""INSERT INTO voltigo_recovery_history
                         SELECT sku,offer_id,status,reason,updated_at,attempted_count
                         FROM allegro_queue
                         WHERE status IN ('blocked','retry','draft','hold','ended','existing')""")
            old = c.execute("""UPDATE allegro_queue SET status='retry', attempted_count=0,
                              updated_at=datetime('now','-10 minutes')
                              WHERE status IN ('blocked','retry','draft','hold','ended','existing')
                              AND (offer_id IS NULL OR offer_id='')""").rowcount
            existing = c.execute("""UPDATE allegro_queue SET status='ready',
                              updated_at=datetime('now','-10 minutes')
                              WHERE status IN ('blocked','retry','draft','hold','ended','existing')
                              AND offer_id IS NOT NULL AND offer_id!=''""").rowcount
            setmeta(c, "voltigo_recovery_round", "all_20261210_v1")
            print("VOLTIGO_RECOVERY: REQUEUED " + json.dumps({"new_lookup":old,"existing_offer":existing}),flush=True)
        c.commit()
        blocked_summary = c.execute(
            """SELECT COALESCE(NULLIF(reason,''),'(bez powodu)') AS reason,COUNT(*) AS count
               FROM allegro_queue WHERE status='blocked'
               GROUP BY reason ORDER BY count DESC LIMIT 20"""
        ).fetchall()
        print("VOLTIGO_BLOCKERS: SUMMARY " +
              json.dumps([dict(x) for x in blocked_summary], ensure_ascii=False), flush=True)

    @app.get("/auto")
    @protected
    def auto_page():
        return render_template_string(TEMPLATE)

    @app.get("/api/auto/status")
    @protected
    def auto_status():
        with db() as c:
            stats = current_stats(c)
            blocked_reasons = c.execute(
                """SELECT COALESCE(NULLIF(reason,''),'(bez powodu)') AS reason,COUNT(*) AS count
                   FROM allegro_queue WHERE status='blocked'
                   GROUP BY reason ORDER BY count DESC LIMIT 20"""
            ).fetchall()
            latest = c.execute("""SELECT sku,status,offer_id,reason,updated_at
                                     FROM allegro_queue ORDER BY updated_at DESC LIMIT 10""").fetchall()
        with WORKER_LOCK:
            worker_state = COUNTERS.copy()
        return jsonify(stats=stats, blocked_reasons=[dict(x) for x in blocked_reasons],
                       latest=[dict(x) for x in latest], worker_active=worker_state["active"],
                       limit=MAX_DRAFTS, safe_mode="INACTIVE", delay_seconds=DELAY_SECONDS,
                       concurrent_workers=WORKERS, batch_size=DRAFT_BATCH)

    threading.Thread(target=startup_draft_audit, args=(valid_token,),
                     daemon=True, name="voltigo-draft-audit").start()

    if RUN:
        # Recovery publisher now owns repairs; avoid overlapping writes to productSet.
        # Prior repair journal remains intact for audit.
        threading.Thread(target=pilot_fee_check, args=(valid_token,),
                         daemon=True, name="voltigo-pilot-fee-preview").start()
        from watchdog import register
        register("voltigo-automatic-drafts", run_worker, (valid_token,))
