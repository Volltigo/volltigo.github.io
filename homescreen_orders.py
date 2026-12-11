"""HomeScreen B2B Orders API bridge for paid Allegro Voltigo orders.

API contract: https://b2b.homescreen.pl/openapi.json (v1.2.0)
Production: https://presta-b2b.homescreen.pl/api_order_create.php

No order submission before B2B API key, invoice identity, completed data
processing agreement and express supplier-label delivery configuration.
Never blindly retry order creation after ambiguous network failures.
"""
import json
import base64
import math
import uuid
import os
import re
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import jsonify, render_template_string, request
from catalog import db
from saleplan import allegro_get, decimal_value

DATA = Path(os.getenv("DATA_DIR", "/data"))
SETTINGS_FILE = DATA / "homescreen_settings.json"
ENDPOINT = "https://presta-b2b.homescreen.pl/api_order_create.php"
POLL = max(90, int(os.getenv("HS_ORDER_SYNC_SECONDS", "120")))
THREAD = threading.Lock()
STATE = {"running": False, "latest": "uruchamiam", "last_checked": None}

PAGE = r'''<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voltigo — automatyzacja HomeScreen</title>
<style>body{background:#0d1624;color:#eef6ff;font:16px system-ui;margin:0;padding:16px}
main{max-width:780px;margin:auto}h1{font-size:29px}h2{font-size:20px}
section{padding:18px;margin:12px 0;background:#19283b;border:1px solid #33506b;border-radius:14px}
label{display:block;color:#abc2d7;margin:12px 0 5px}input{width:100%;padding:12px;border-radius:8px;font-size:16px;box-sizing:border-box}
input[type=checkbox]{width:auto;margin:8px 8px 0 0}.muted{color:#abc2d7}button{border:0;background:#f47a19;border-radius:10px;padding:12px 16px;color:white;font-size:16px;font-weight:bold}
pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:300px;overflow:auto;background:#0e1929;padding:12px;border-radius:10px}
a{color:#9edbff}.ok{color:#77f2ae}.warn{color:#fbd190}.two{display:grid;grid-template-columns:1fr 1fr;gap:12px}@media(max-width:550px){.two{grid-template-columns:1fr}}
</style></head><body><main><p><a href="/">← Panel Voltigo</a></p><h1>HomeScreen — automatyczne zamówienia</h1>
<p class="muted">Allegro → kontrola opłaconego zamówienia → walidacja ceny i stanu w HomeScreen → zlecenie dostawy klientowi</p>
<section><h2>Stan połączenia</h2><p id="status">Sprawdzam...</p><pre id="stats"></pre></section>
<section><h2>Klucz API hurtowni</h2>
<p class="muted">Wygeneruj klucz w panelu B2B HomeScreen. Trafia bezpośrednio do Twojego prywatnego serwera Railway, nie do GitHub.</p>
<label>Klucz HomeScreen Orders API</label><input id="key" type="password" placeholder="Wklej klucz API; zostaw puste, jeśli już zapisany" autocomplete="off">
<h2>Dane Twojej firmy do faktury hurtowni</h2>
<div class="two"><div><label>Imię</label><input id="firstname" autocomplete="given-name"></div>
<div><label>Nazwisko</label><input id="lastname" autocomplete="family-name"></div></div>
<label>Firma</label><input id="company">
<label>NIP (z kodem PL lub bez)</label><input id="vat_number">
<label>Ulica i numer</label><input id="address1">
<div class="two"><div><label>Kod pocztowy</label><input id="postcode"></div>
<div><label>Miasto</label><input id="city"></div></div>
<label>Telefon (opcjonalnie)</label><input id="phone" type="tel">
<p><label><input id="gdpr" type="checkbox">Potwierdzam podpisaną umowę powierzenia danych z HomeScreen (RODO).</label></p>
<p><label><input id="own_labels" type="checkbox">Potwierdzam, że HomeScreen uzgodnił nadawanie na naszych etykietach i dane nadawcy w Wysyłam z Allegro są poprawne dla magazynu.</label></p><label>Zweryfikowane wymiary zapakowanych produktów (SKU: długość cm, szerokość cm, wysokość cm, waga kg). Jedna pozycja w paczce. Bez danych system nie kupi etykiety.</label><textarea id="parcel_profiles" rows="6" style="width:100%" placeholder='{"SKU123":[20,15,8,0.5]}'></textarea><p><button type="button" onclick="probe()">Sprawdź API przesyłek Allegro (bez kosztów)</button></p><p id="probe_result"></p>
<p><label><input id="auto_send" type="checkbox">Włącz automatyczne składanie opłaconych zamówień po walidacji ceny, dostawy i stanów.</label></p>
<button onclick="save()">Zapisz i połącz HomeScreen</button><p id="message" class="warn"></p>
</section>
<section><h2>Zamówienia</h2><p class="muted">System nie wysyła danych klientów do HomeScreen bez poprawnej konfiguracji. Nie ponawia automatycznie niepewnych zakupów.</p><pre id="orders"></pre>
</section></main>
<script>
const el=(x)=>document.getElementById(x);
async function req(path,method='GET',body){const r=await fetch(path,{method,headers:{"X-Requested-With":"Voltigo","Content-Type":"application/json","Accept":"application/json"},body:body?JSON.stringify(body):undefined});const d=await r.json();if(!r.ok)throw Error(d.error||"HTTP "+r.status);return d}
async function status(){try{const d=await req('/api/homescreen/status');el('status').textContent=d.ready?'Gotowy do obsługi zweryfikowanych paczek':d.configured?'Klucz API zapisany — automatyka oczekuje na ustawienia etykiet i paczek':'Klucz API jeszcze niepołączony';
el('stats').textContent=JSON.stringify(d.stats,null,2);el('orders').textContent=JSON.stringify(d.orders,null,2);
if(!window.filled){for(const [k,v] of Object.entries(d.settings||{})){const item=el(k);if(item){if(item.type==='checkbox')item.checked=!!v;else item.value=k==='parcel_profiles'?JSON.stringify(v||{},null,2):v||''}}window.filled=true}
}catch(e){el('status').textContent=e.message}}
async function save(){try{const vals={};for(const k of ['key','company','firstname','lastname','vat_number','address1','postcode','city','phone'])vals[k]=el(k).value.trim();
for(const k of ['gdpr','own_labels','auto_send'])vals[k]=el(k).checked;vals.parcel_profiles=JSON.parse(el('parcel_profiles').value||'{}');
const out=await req('/api/homescreen/settings','POST',vals);
el('key').value='';el('message').textContent=out.message;await status();
}catch(e){el('message').textContent=e.message}}
async function probe(){try{const d=await req('/api/homescreen/shipment-check');el('probe_result').textContent=JSON.stringify(d)}catch(e){el('probe_result').textContent=e.message}}
status();setInterval(status,20000)
</script></body></html>'''


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_cfg():
    try:
        if SETTINGS_FILE.exists():
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {}


def save_cfg(data):
    DATA.mkdir(parents=True, exist_ok=True)
    file_tmp = SETTINGS_FILE.with_suffix(".tmp")
    descriptor = os.open(file_tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False)
    os.replace(file_tmp, SETTINGS_FILE)
    os.chmod(SETTINGS_FILE, 0o600)


def api_key(cfg):
    return os.getenv("HOMESCREEN_API_KEY", "") or cfg.get("key")


def readiness(cfg):
    address = cfg.get("invoice") or {}
    fields = ("firstname", "lastname", "address1", "postcode", "city", "vat_number")
    checks = {
        "api_key": bool(api_key(cfg)),
        "invoice_complete": all(address.get(k) for k in fields),
        "gdpr_confirmed": cfg.get("gdpr") is True,
        "own_labels_confirmed": cfg.get("own_labels") is True,
        "auto_send_enabled": cfg.get("auto_send") is True,
        "parcel_profiles_present": bool(cfg.get("parcel_profiles")),
    }
    return {"ready": all(checks.values()), "checks":checks,
            "profile_count":len(cfg.get("parcel_profiles") or {}),
            "missing":[k for k,v in checks.items() if not v]}


def ready(cfg):
    return readiness(cfg)["ready"]


def init(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hs_order_bridge (
        allegro_id TEXT PRIMARY KEY, status TEXT NOT NULL,
        supplier_reference TEXT, supplier_order_id TEXT, reason TEXT,
        checked_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute('''CREATE TABLE IF NOT EXISTS hs_label_jobs (allegro_id TEXT PRIMARY KEY, command_id TEXT NOT NULL, shipment_id TEXT, waybill TEXT, state TEXT NOT NULL)''')
    conn.execute("CREATE TABLE IF NOT EXISTS hs_supplier_claims (allegro_id TEXT PRIMARY KEY, claimed_at TEXT NOT NULL)")
    conn.execute("""CREATE TABLE IF NOT EXISTS hs_tracking (allegro_id TEXT PRIMARY KEY, carrier TEXT, tracking_status TEXT, event_at TEXT, checked_at TEXT, registered INTEGER DEFAULT 0, note TEXT)""")
    conn.commit()


def setjob(conn, order_id, status, reason="", supplier_ref="", supplier_id=""):
    conn.execute(
        """INSERT INTO hs_order_bridge(allegro_id,status,supplier_reference,supplier_order_id,reason,checked_at,attempts)
           VALUES(?,?,?,?,?,?,1) ON CONFLICT(allegro_id) DO UPDATE SET
           status=excluded.status, supplier_reference=CASE WHEN excluded.supplier_reference!=''
               THEN excluded.supplier_reference ELSE hs_order_bridge.supplier_reference END,
           supplier_order_id=CASE WHEN excluded.supplier_order_id!=''
               THEN excluded.supplier_order_id ELSE hs_order_bridge.supplier_order_id END,
           reason=excluded.reason,checked_at=excluded.checked_at,
           attempts=hs_order_bridge.attempts+1""",
        (order_id, status, supplier_ref, supplier_id, reason[:180], now()))
    conn.commit()


def to_address(raw):
    if not isinstance(raw, dict):
        return None
    firstname = str(raw.get("firstName") or raw.get("firstname") or "").strip()
    lastname = str(raw.get("lastName") or raw.get("lastname") or "").strip()
    street = str(raw.get("street") or raw.get("address1") or "").strip()
    code = str(raw.get("zipCode") or raw.get("postcode") or "").strip()
    city = str(raw.get("city") or "").strip()
    country = str(raw.get("countryCode") or raw.get("country") or "PL").upper().strip()
    if not all((firstname, lastname, street, code, city)) or country != "PL":
        return None
    address = {"firstname": firstname[:64], "lastname": lastname[:64],
               "address1": street[:128], "postcode": code[:12],
               "city": city[:64], "country": country}
    phone = str(raw.get("phoneNumber") or raw.get("phone") or "").strip()
    if phone:
        address["phone"] = phone[:32]
    return address


def supplier_request(key, payload):
    if not key:
        raise RuntimeError("Brak klucza API HomeScreen")
    r = requests.post(
        ENDPOINT, json=payload,
        headers={"X-API-Key": key, "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": "Voltigo/1.0"},
        timeout=(12, 45)
    )
    try:
        response = r.json()
    except ValueError:
        response = {}
    return r.status_code, response


def prepare_order(token, order_id, cfg):
    code, order = allegro_get(token, "/order/checkout-forms/" + order_id)
    if code != 200:
        return None, "Allegro HTTP " + str(code)
    if order.get("status") != "READY_FOR_PROCESSING":
        return None, "Zamówienie nie jest opłacone lub anulowane"
    if (order.get("fulfillment") or {}).get("status") in ("CANCELLED", "RETURNED", "SENT"):
        return None, "Zamówienie anulowane lub już wysłane"
    delivery = order.get("delivery") or {}
    if (order.get("payment") or {}).get("type") == "CASH_ON_DELIVERY":
        return None, "Pobranie wymaga obsługi ręcznej"
    address = to_address(delivery.get("address"))
    if not address and delivery.get("pickupPoint"):
        point = delivery.get("pickupPoint") or {}
        buyer = order.get("buyer") or {}
        raw = dict(point.get("address") or {})
        raw.update({"firstName": buyer.get("firstName"), "lastName": buyer.get("lastName"), "phoneNumber": buyer.get("phoneNumber")})
        address = to_address(raw)
    if not address:
        return None, "Brak kompletnego adresu dostawy"
    items = order.get("lineItems") or []
    if not items or len(items) > 100:
        return None, "Niepoprawna liczba pozycji w zamówieniu"
    ids = [str((x.get("offer") or {}).get("id") or "") for x in items]
    if not all(ids):
        return None, "Brak identyfikatora oferty"
    with db() as c:
        sql = "SELECT sku,offer_id FROM allegro_queue WHERE offer_id IN (" + ",".join("?" for _ in ids) + ")"
        matched = c.execute(sql, tuple(ids)).fetchall()
    id_to_sku = {x["offer_id"]: x["sku"] for x in matched}
    if any(v not in id_to_sku for v in ids):
        return None, "Zamówienie zawiera ofertę spoza Voltigo — wymaga obsługi ręcznej"
    products = []
    for item in items:
        offer_id = str((item.get("offer") or {}).get("id") or "")
        qty = int(item.get("quantity") or 0)
        if qty < 1:
            return None, "Niepoprawna ilość produktu"
        products.append({"sku": id_to_sku[offer_id], "quantity": qty})
    invoice = cfg.get("invoice") or {}
    invoice_address = {"firstname": invoice["firstname"],
                       "lastname": invoice["lastname"], "address1": invoice["address1"],
                       "postcode": invoice["postcode"], "city": invoice["city"],
                       "country": "PL", "vat_number": invoice["vat_number"]}
    if invoice.get("company"):
        invoice_address["company"] = invoice["company"]
    if invoice.get("phone"):
        invoice_address["phone"] = invoice["phone"]
    payload = {"validate_only": True, "products": products,
               "shipping_address": address, "invoice_address": invoice_address}
    gross = decimal_value(((order.get("summary") or {}).get("totalToPay") or {}).get("amount"))
    return {"body": payload, "revenue_gross": gross, "pickup_point": (delivery.get("pickupPoint") or {}).get("id")}, ""


def validate_profit(order_data, response):
    if not response.get("valid", False):
        return False, "HomeScreen: brak towaru lub błędna walidacja"
    summary = response.get("summary") or {}
    if str(summary.get("currency", "PLN")).upper() != "PLN":
        return False, "Nieobsługiwana waluta HomeScreen"
    wholesale_net = decimal_value(summary.get("total_tax_excl"))
    gross = order_data["revenue_gross"]
    if wholesale_net is None or gross is None:
        return False, "Brak pełnych kwot do kontroli zysku"
    profit = gross / Decimal("1.23") - wholesale_net - gross * Decimal("0.25") - Decimal("8.00")
    threshold = max(Decimal("10.00"), wholesale_net * Decimal("0.20"))
    if profit < threshold:
        return False, "Niewystarczająca marża po cenie HomeScreen i kosztach Allegro"
    return True, ""



MEDIA = "application/vnd.allegro.public.v1+json"
ALLEGRO = "https://api.allegro.pl"

def parcel_profiles(raw):
    if not isinstance(raw, dict) or len(raw) > 20000:
        raise ValueError("Niepoprawne profile paczek")
    out = {}
    for sku, values in raw.items():
        if not isinstance(sku, str) or not sku or len(sku) > 120 or not isinstance(values, list) or len(values) != 4:
            raise ValueError("Profil musi mieć SKU i cztery wartości")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0 for v in values):
            raise ValueError("Niepoprawne wymiary lub waga")
        if any(v > 200 for v in values[:3]) or values[3] > 50:
            raise ValueError("Wymiary paczki poza zakresem")
        out[sku] = values
    return out

def shipment_headers(token, accept=MEDIA):
    return {"Authorization": "Bearer " + token, "Accept": accept, "Content-Type": MEDIA}

def shipment_input(token, order_id, order_data, cfg):
    products = order_data["body"]["products"]
    if len(products) != 1 or products[0]["quantity"] != 1:
        return None, "Wiele sztuk — potrzebny zweryfikowany profil całej paczki"
    values = (cfg.get("parcel_profiles") or {}).get(products[0]["sku"])
    if not values:
        return None, "Brak zweryfikowanego profilu paczki SKU"
    values = parcel_profiles({products[0]["sku"]: values})[products[0]["sku"]]
    code, proposal = allegro_get(token, "/shipment-management/delivery-proposals/" + order_id)
    if code != 200:
        return None, "Wysyłam z Allegro HTTP " + str(code)
    data = proposal.get("suggestedInput") or {}
    if not data.get("sender") or not data.get("receiver") or data.get("cashOnDelivery"):
        return None, "Brak poprawnych danych nadawcy/odbiorcy lub pobranie"
    if order_data.get("pickup_point") and str(data["receiver"].get("point") or "") != str(order_data["pickup_point"]):
        return None, "Niezgodny punkt odbioru"
    if data["sender"].get("countryCode") != "PL" or data["receiver"].get("countryCode") != "PL":
        return None, "Dostawa międzynarodowa wymaga weryfikacji"
    dims = {"type":"PACKAGE"}
    for k, v in zip(("length","width","height","weight"), values):
        dims[k] = {"value":v, "unit":"KILOGRAMS" if k == "weight" else "CENTIMETER"}
    def fits(option):
        if option.get("packageType") != "PACKAGE" or option.get("paymentType") != "PREPAID":
            return False
        limits = option.get("limits") or {}
        dl = limits.get("dimensions") or {}
        for k in ("length","width","height","weight"):
            limit = limits.get("weight") if k == "weight" else dl.get(k)
            if not isinstance(limit, dict) or limit.get("unit") != dims[k]["unit"]:
                return False
            if float(limit.get("value") or 0) < dims[k]["value"]:
                return False
        return True
    if not any(fits(opt) for opt in (proposal.get("deliveryOptions") or [])):
        return None, "Brak zgodnej opcji dostawy dla zweryfikowanej paczki"
    data = {k:v for k,v in data.items() if k in {"deliveryMethodId","credentialsId","sender","receiver","insurance","additionalServices","additionalProperties"} and v is not None}
    data.update({"packages":[dims], "labelFormat":"PDF", "referenceNumber":order_id[:20]})
    return data, ""

def label_job(token, order_id, order_data, cfg):
    with db() as c:
        init(c)
        job = c.execute("SELECT command_id,shipment_id,state FROM hs_label_jobs WHERE allegro_id=?", (order_id,)).fetchone()
    if not job:
        data, reason = shipment_input(token, order_id, order_data, cfg)
        if reason:
            return None, "awaiting_profile" if reason.startswith("Brak zweryfikowanego") else "manual", reason
        command_id = str(uuid.uuid4())
        # Claim before POST; no second charge after an ambiguous response.
        with db() as c:
            cur = c.execute("INSERT OR IGNORE INTO hs_label_jobs(allegro_id,command_id,state) VALUES(?,?,?)",(order_id,command_id,"creating"))
            c.commit()
            if cur.rowcount != 1:
                return None, "label_pending", "Komenda etykiety już istnieje"
            setjob(c, order_id, "label_pending", "Utworzono identyfikator komendy Allegro")
        try:
            res = requests.post(ALLEGRO+"/shipment-management/shipments/create-commands",headers=shipment_headers(token),json={"commandId":command_id,"input":data},timeout=(12,35))
        except requests.RequestException:
            return None, "label_pending", "Niepewne utworzenie etykiety; sprawdzę istniejącą komendę"
        if res.status_code not in (200,201,202):
            return None, "manual", "Allegro odrzuciło etykietę HTTP "+str(res.status_code)
    else:
        command_id = job["command_id"]
    # Poll the existing command, never POST it again.
    code, status = allegro_get(token, "/shipment-management/shipments/create-commands/" + command_id)
    if code != 200:
        return None, "manual" if code in (401,403,404) else "label_pending", "Status komendy Allegro HTTP "+str(code)
    if status.get("status") == "ERROR":
        return None, "manual", "Allegro zgłosiło błąd tworzenia etykiety"
    sid = status.get("shipmentId")
    if status.get("status") != "SUCCESS" or not sid:
        return None, "label_pending", "Allegro przygotowuje etykietę"
    code, details = allegro_get(token, "/shipment-management/shipments/" + sid)
    if code != 200:
        return None, "label_pending", "Oczekiwanie na dane przesyłki"
    packs = details.get("packages") or []
    if len(packs) != 1 or not packs[0].get("waybill"):
        return None, "label_pending", "Oczekiwanie na numer przesyłki"
    with db() as c:
        c.execute("UPDATE hs_label_jobs SET shipment_id=?,waybill=?,state='created' WHERE allegro_id=?",(sid,str(packs[0]["waybill"]),order_id))
        c.commit()
    res = requests.post(ALLEGRO+"/shipment-management/label",headers=shipment_headers(token,"application/octet-stream"),json={"shipmentIds":[sid],"pageSize":"A6"},timeout=(12,45))
    if res.status_code != 200:
        return None, "label_pending", "Nie pobrano PDF Allegro HTTP "+str(res.status_code)
    pdf = res.content
    if not pdf.startswith(b"%PDF-") or len(pdf)>4*1024*1024:
        return None, "manual", "Etykieta nie jest poprawnym PDF do 4 MB"
    return {"filename":"label.pdf","content_base64":base64.b64encode(pdf).decode("ascii")}, "", ""


def bridge_one(token, order_id, cfg):
    if not ready(cfg):
        return "not_configured"
    order_data, error = prepare_order(token, order_id, cfg)
    if error:
        with db() as c:
            setjob(c, order_id, "manual", error)
        return "manual"

    key = api_key(cfg)
    try:
        code, validation = supplier_request(key, order_data["body"])
    except requests.RequestException:
        with db() as c:
            setjob(c, order_id, "retry_validation", "Błąd połączenia w walidacji")
        return "retry_validation"

    if code != 200:
        with db() as c:
            setjob(c, order_id, "manual", "Błąd walidacji HomeScreen HTTP " + str(code))
        return "manual"
    valid, reason = validate_profit(order_data, validation)
    if not valid:
        with db() as c:
            setjob(c, order_id, "manual", reason)
        return "manual"

    try:
        label, state, reason = label_job(token, order_id, order_data, cfg)
    except (requests.RequestException, ValueError, TypeError, KeyError):
        label, state, reason = None, "label_pending", "Błąd odczytu etykiety; bez ponownego tworzenia"
    if not label:
        with db() as c:
            setjob(c, order_id, state, reason)
        return state
    order_data["body"]["shipping_label"] = label
    try:
        code, checked = supplier_request(key, order_data["body"])
    except requests.RequestException:
        with db() as c:
            setjob(c, order_id, "label_pending", "Nie udało się potwierdzić PDF w HomeScreen")
        return "label_pending"
    ok, reason = validate_profit(order_data, checked)
    if code != 200 or not ok:
        with db() as c:
            setjob(c, order_id, "manual", "HomeScreen odrzucił walidację etykiety lub ceny")
        return "manual"

    # No retry after this commit — server crash or timeout may mean supplier
    # already created the order. Reconciliation must precede retry.
    with db() as c:
        claim = c.execute("INSERT OR IGNORE INTO hs_supplier_claims(allegro_id,claimed_at) VALUES(?,?)",(order_id,now()))
        c.commit()
        if claim.rowcount != 1:
            return "submitting"
        setjob(c, order_id, "submitting", "Wysłano zapytanie do HomeScreen")
    order_data["body"]["validate_only"] = False
    try:
        code, result = supplier_request(key, order_data["body"])
    except requests.RequestException:
        with db() as c:
            setjob(c, order_id, "uncertain", "Niepewne potwierdzenie — sprawdź w HomeScreen")
        return "uncertain"
    if code not in (200, 201) or not result.get("success"):
        with db() as c:
            setjob(c, order_id, "manual", "HomeScreen odrzucił zamówienie HTTP " + str(code))
        return "manual"
    placed = result.get("order") or {}
    supplier_ref = str(placed.get("reference") or "")
    supplier_id = str(placed.get("id") or "")
    if not supplier_ref and not supplier_id:
        with db() as c:
            setjob(c, order_id, "uncertain", "Brak numeru zamówienia HomeScreen")
        return "uncertain"
    with db() as c:
        setjob(c, order_id, "submitted", "Przekazano do HomeScreen", supplier_ref, supplier_id)
    print("VOLTIGO_HS_BRIDGE SUBMITTED", json.dumps({
        "allegro_id": order_id, "hs_reference": supplier_ref
    }), flush=True)
    return "submitted"


def loop(valid_token):
    with THREAD:
        STATE["running"] = True
    print("VOLTIGO_HS_BRIDGE START", flush=True)
    time.sleep(8)
    previous = None
    while True:
        try:
            cfg = load_cfg()
            status = readiness(cfg)
            signature = json.dumps(status, sort_keys=True)
            if signature != previous:
                print("VOLTIGO_FULFILLMENT: READINESS " + signature, flush=True)
                previous = signature
            if not status["ready"]:
                with THREAD:
                    STATE["latest"] = "Brak gotowości: " + ", ".join(status["missing"])
                    STATE["last_checked"] = now()
                time.sleep(POLL)
                continue
            token = valid_token()
            if not token:
                with THREAD:
                    STATE["latest"] = "Allegro: brak autoryzacji"
                time.sleep(POLL)
                continue
            with db() as c:
                init(c)
                entries = c.execute(
                    """SELECT o.id FROM voltigo_orders o
                       LEFT JOIN hs_order_bridge h ON h.allegro_id=o.id
                       WHERE h.allegro_id IS NULL OR h.status IN ('retry_validation','label_pending')
                       ORDER BY o.updated_at ASC LIMIT 20"""
                ).fetchall()
            count = 0
            for row in entries:
                oid = row["id"]
                try:
                    state = bridge_one(token, oid, cfg)
                except (ValueError, KeyError, TypeError, requests.RequestException) as exc:
                    with db() as c:
                        setjob(c, oid, "manual", "Błąd dopasowania zamówienia; sprawdź w panelu")
                    print("VOLTIGO_HS_BRIDGE ERROR", type(exc).__name__, flush=True)
                    state = "manual"
                count += 1
                time.sleep(2)
            with THREAD:
                STATE["last_checked"] = now()
                STATE["latest"] = "Weryfikacja zamówień: " + str(count) + " pozycji"
            time.sleep(POLL)
        except Exception as exc:
            with THREAD:
                STATE["latest"] = "Błąd połączenia; ponawiam odczyt"
            print("VOLTIGO_HS_BRIDGE RETRY", type(exc).__name__, flush=True)
            time.sleep(POLL)



TRACKING_POLL = 900
TRACKING_FINAL = {"DELIVERED", "RETURNED"}
TRACKING_ACCEPTED = {"IN_TRANSIT","RELEASED_FOR_DELIVERY","AVAILABLE_FOR_PICKUP","NOTICE_LEFT","DELIVERED","RETURNED"}

def save_tracking(oid, carrier, status, event_at, registered, note):
    with db() as c:
        c.execute("""INSERT INTO hs_tracking(allegro_id,carrier,tracking_status,event_at,checked_at,registered,note)
           VALUES(?,?,?,?,?,?,?) ON CONFLICT(allegro_id) DO UPDATE SET
           carrier=excluded.carrier,tracking_status=excluded.tracking_status,event_at=excluded.event_at,
           checked_at=excluded.checked_at,registered=excluded.registered,note=excluded.note""",
           (oid,carrier,status,event_at,now(),int(registered),note[:150]))
        c.commit()

def reconcile_shipment(token, row):
    oid, sid, waybill = row["allegro_id"], row["shipment_id"], row["waybill"]
    if not sid or not waybill:
        return
    code, detail = allegro_get(token, "/shipment-management/shipments/" + sid)
    if code != 200:
        return
    carrier = detail.get("carrier")
    packs = detail.get("packages") or []
    if not isinstance(carrier,str) or not re.fullmatch(r"[A-Z0-9_-]{1,60}",carrier) or carrier=="OTHER" or not any(str(p.get("waybill") or "")==waybill for p in packs):
        return
    code, info = allegro_get(token, "/order/carriers/"+carrier+"/tracking", {"waybill":waybill})
    if code != 200:
        return
    items = [x for x in (info.get("waybills") or []) if str(x.get("waybill"))==waybill]
    statuses = ((items[0].get("trackingDetails") or {}).get("statuses") or []) if len(items)==1 else []
    latest = max(statuses,key=lambda x:str(x.get("occurredAt") or ""),default={})
    state = str(latest.get("code") or "UNKNOWN")
    event_at = str(latest.get("occurredAt") or "")
    confirmed = bool(row["registered"])
    note = "Oczekiwanie na zdarzenie przewoźnika"
    # Check before any POST: Allegro may already have registered this label.
    code, existing = allegro_get(token, "/order/checkout-forms/"+oid+"/shipments")
    if code==200:
        shipments=existing.get("shipments") or []
        confirmed=any(str(s.get("waybill"))==waybill and s.get("carrierId")==carrier for s in shipments)
        if confirmed:
            note="Numer przesyłki potwierdzony w Allegro"
        elif shipments:
            note="Istnieje inny numer przesyłki; wymagana weryfikacja"
        elif state in TRACKING_ACCEPTED:
            oc, order = allegro_get(token, "/order/checkout-forms/"+oid)
            if oc==200 and order.get("status")=="READY_FOR_PROCESSING" and (order.get("fulfillment") or {}).get("status") not in {"CANCELLED","RETURNED"}:
                # A carrier has recorded the parcel, and supplier order was accepted.
                # If response is lost, the next pass reads the shipment list before retry.
                result=requests.post(ALLEGRO+"/order/checkout-forms/"+oid+"/shipments",
                    headers=shipment_headers(token),json={"carrierId":carrier,"waybill":waybill},timeout=(12,35))
                vc, verified=allegro_get(token,"/order/checkout-forms/"+oid+"/shipments")
                confirmed=vc==200 and any(str(s.get("waybill"))==waybill and s.get("carrierId")==carrier for s in (verified.get("shipments") or []))
                note="Numer przesyłki potwierdzony" if confirmed else "Numer niepotwierdzony HTTP "+str(result.status_code)
    else:
        note="Nie udało się odczytać listy przesyłek Allegro"
    save_tracking(oid,carrier,state,event_at,confirmed,note)

def track_loop(valid_token):
    print("VOLTIGO_TRACKING START",flush=True)
    time.sleep(15)
    while True:
        try:
            token=valid_token()
            if token:
                with db() as c:
                    rows=c.execute("""SELECT h.allegro_id,l.shipment_id,l.waybill,COALESCE(t.registered,0) AS registered
                       FROM hs_order_bridge h JOIN hs_label_jobs l ON l.allegro_id=h.allegro_id
                       LEFT JOIN hs_tracking t ON t.allegro_id=h.allegro_id
                       WHERE h.status='submitted' AND l.shipment_id IS NOT NULL AND l.waybill IS NOT NULL
                       AND (t.tracking_status IS NULL OR t.tracking_status NOT IN ('DELIVERED','RETURNED') OR t.registered=0)
                       ORDER BY COALESCE(t.checked_at,'') LIMIT 100""").fetchall()
                for row in rows:
                    try:
                        reconcile_shipment(token,row)
                    except (requests.RequestException,ValueError,TypeError,KeyError) as exc:
                        print("VOLTIGO_TRACKING RETRY",type(exc).__name__,flush=True)
                    time.sleep(.5)
        except Exception as exc:
            print("VOLTIGO_TRACKING ERROR",type(exc).__name__,flush=True)
        time.sleep(TRACKING_POLL)


def register_homescreen(app, protected, valid_token):
    with db() as conn:
        init(conn)

    @app.get("/homescreen")
    @protected
    def hs_page():
        return render_template_string(PAGE)

    @app.get("/api/homescreen/status")
    @protected
    def hs_status():
        cfg = load_cfg()
        invoice = cfg.get("invoice") or {}
        with db() as conn:
            init(conn)
            rows = conn.execute(
                """SELECT h.allegro_id,h.status,h.supplier_reference,h.reason,h.checked_at,l.waybill,
                          t.carrier,t.tracking_status,t.event_at,t.registered,t.note AS tracking_note
                   FROM hs_order_bridge h LEFT JOIN hs_label_jobs l ON l.allegro_id=h.allegro_id
                   LEFT JOIN hs_tracking t ON t.allegro_id=h.allegro_id ORDER BY h.checked_at DESC LIMIT 20"""
            ).fetchall()
            stats = conn.execute(
                "SELECT status,COUNT(*) AS n FROM hs_order_bridge GROUP BY status"
            ).fetchall()
            detected = conn.execute(
                "SELECT COUNT(*) FROM voltigo_orders"
            ).fetchone()[0]
        with THREAD:
            state = STATE.copy()
        return jsonify(configured=bool(api_key(cfg)), ready=bool(ready(cfg)),
                       readiness=readiness(cfg),
                       settings={**{k: invoice.get(k, "") for k in
                                    ("firstname", "lastname", "company", "vat_number",
                                     "address1", "postcode", "city", "phone")},
                                 "gdpr": cfg.get("gdpr", False),
                                 "own_labels": cfg.get("own_labels", False),
                                 "parcel_profiles": cfg.get("parcel_profiles", {}),
                                 "auto_send": cfg.get("auto_send", False)},
                       stats={"paid_orders_detected": detected,
                              "jobs": {x["status"]: x["n"] for x in stats},
                              "worker": state},
                       orders=[dict(x) for x in rows])

    @app.get("/api/homescreen/shipment-check")
    @protected
    def hs_shipment_check():
        token = valid_token()
        if not token:
            return jsonify(ok=False, message="Brak autoryzacji Allegro")
        scope = None
        try:
            part = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            scopes = claims.get("scope") or claims.get("scp")
            if isinstance(scopes, str):
                scopes = scopes.split()
            if isinstance(scopes, list):
                scope = {"read":"allegro:api:shipments:read" in scopes, "write":"allegro:api:shipments:write" in scopes}
        except (ValueError, KeyError, IndexError, TypeError):
            pass
        try:
            code, data = allegro_get(token, "/shipment-management/delivery-services")
        except requests.RequestException:
            return jsonify(ok=False, message="Błąd połączenia z Allegro", scopes=scope)
        return jsonify(ok=code==200, http=code, scopes=scope, services=len(data.get("deliveryServices") or []) if isinstance(data,dict) else 0)

    @app.post("/api/homescreen/settings")
    @protected
    def hs_settings():
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            return jsonify(error="Niepoprawny formularz"), 400
        cfg = load_cfg()
        if body.get("key"):
            incoming = str(body["key"]).strip()
            if len(incoming) < 12 or len(incoming) > 255:
                return jsonify(error="Niepoprawna długość klucza API HomeScreen"), 400
            cfg["key"] = incoming
        invoice = {}
        for k in ("firstname", "lastname", "company", "vat_number",
                  "address1", "postcode", "city", "phone"):
            value = str(body.get(k, "")).strip()
            invoice[k] = value[:120]
        cfg["invoice"] = invoice
        try:
            cfg["parcel_profiles"] = parcel_profiles(body.get("parcel_profiles", cfg.get("parcel_profiles", {})))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        for field in ("gdpr", "own_labels", "auto_send"):
            cfg[field] = body.get(field) is True
        save_cfg(cfg)
        # Re-evaluate only previously blocked configuration, never
        # uncertain or already submitted supplier orders.
        with db() as conn:
            conn.execute(
                "DELETE FROM hs_order_bridge WHERE status IN ('not_configured','awaiting_profile')"
            )
            conn.commit()
        return jsonify(ok=True, configured=bool(api_key(cfg)), ready=ready(cfg),
                       message=("Połączenie skonfigurowane. Sprawdzanie płatnych zamówień włączone."
                                if ready(cfg) else
                                "Ustawienia zapisane. Uzupełnij brakujące warunki, aby uruchomić zamówienia."))

    threading.Thread(target=loop, args=(valid_token,),
                     daemon=True, name="homescreen-supplier-orders").start()
    threading.Thread(target=track_loop,args=(valid_token,),daemon=True,name="voltigo-shipment-tracking").start()
