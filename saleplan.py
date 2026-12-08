"""Allegro listing readiness, profit simulations, and one safe inactive test draft."""
import json
import math
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from difflib import SequenceMatcher

import requests
from flask import jsonify, render_template_string

from catalog import db, meta, setmeta

API = "https://api.allegro.pl"
ACCEPT = "application/vnd.allegro.public.v1+json"
TEST_LOCK = threading.Lock()
# The source says wholesale_price: treat as supplier NET price for estimates only.
VAT = Decimal("1.23")
COMMISSION_RATE = Decimal("0.25")  # illustrative, actual Allegro commissions vary by category
TARGET_PROFIT_ON_COST = Decimal("0.25")
OTHER_COST_NET = Decimal("8.00")
DEFAULT_LIMIT = 70

PAGE = '''
<!doctype html><html lang="pl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voltigo — Allegro</title><style>
body{background:#0d1624;color:#eef6ff;font:16px system-ui;margin:0;padding:16px}main{max-width:900px;margin:auto}
h1{font-size:30px}.muted{color:#abc2d7}.panel{background:#19283b;border:1px solid #33506b;border-radius:15px;padding:20px;margin:14px 0}
.stat{font-weight:850;font-size:30px}.ok{color:#71e7b5}.warn{color:#ffcb78}
table{width:100%;border-collapse:collapse;display:block;overflow-x:auto}td,th{border-bottom:1px solid #344d66;padding:10px;font-size:13px;text-align:left;white-space:nowrap}
button,a.action{display:inline-block;background:#ff791e;color:#fff;padding:12px 16px;border:0;border-radius:10px;font-weight:700;font-size:15px;text-decoration:none}
pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:420px;overflow:auto;background:#102137;border-radius:12px;padding:12px;font-size:13px}
</style></head><body><main>
<a href="/" style="color:#a7dbff">← Voltigo</a>
<h1>Allegro — przygotowanie sprzedaży</h1>
<p class="muted">Produkty z HomeScreen. Walidacja przed publikacją. Nic nie jest tu automatycznie aktywowane.</p>
<div class="panel"><div class="stat" id="total">—</div><p>Produkty z hurtowni</p><p id="stat"></p></div>
<div class="panel"><h2>Symulacja ceny sprzedaży</h2><p class="muted">
Założenia robocze: hurt netto, VAT 23%, prowizja Allegro 15%, inne koszty netto 4 zł, zysk 25% kosztu netto.
Prowizje i koszty trzeba sprawdzić w poszczególnych kategoriach przed sprzedażą.</p>
<div style="overflow-x:auto"><table><thead><tr><th>SKU</th><th>Nazwa</th><th>Hurt netto</th><th>Stan</th><th>Cena brutto (sym.)</th></tr></thead><tbody id="rows"></tbody></table></div></div>
<div class="panel"><h2>Allegro — weryfikacja ustawień</h2>
<button onclick="check()">Sprawdź konto i dostawy</button><pre id="settings">Nie sprawdzono</pre></div>
<div class="panel"><h2>Jedna testowa oferta — szkic</h2>
<p class="warn">Szkic ma status INACTIVE. Nie jest widoczny dla kupujących. Allegro może zwrócić brakujące dane niezbędne do publikacji.</p>
<p id="draft"></p>
<button onclick="draft()">Utwórz jeden szkic do testów</button><pre id="detail"></pre></div>
</main><script>
async function api(url, method='GET'){const res=await fetch(url,{method,headers:{"X-Requested-With":"Voltigo","Accept":"application/json"}});const data=await res.json();if(!res.ok)throw Error(data.error||"Błąd "+res.status);return data}
async function load(){try{const d=await api('/api/allegro/readiness');document.getElementById('total').textContent=d.total.toLocaleString('pl-PL');
document.getElementById('stat').textContent='Na stanie z ceną i EAN: '+d.candidates.toLocaleString('pl-PL')+
' | Bez ceny: '+d.missing_price+' | Bez EAN: '+d.missing_ean+' | Bez stanu: '+d.no_stock;
document.getElementById('rows').textContent='';
for(let p of d.examples){const tr=document.createElement('tr');for(let v of [p.sku,p.name,p.net_cost,p.stock,p.simulated_gross]){
const td=document.createElement('td');td.textContent=v??'';tr.appendChild(td)}document.getElementById('rows').appendChild(tr)}
document.getElementById('draft').textContent=d.test_draft_id?'Szkic Allegro: '+d.test_draft_id:'Nie utworzono szkicu';
}catch(e){document.getElementById('stat').textContent=e.message}}
async function check(){const o=document.getElementById('settings');o.textContent='Sprawdzam...';try{o.textContent=JSON.stringify(await api('/api/allegro/account-check'),null,2)}catch(e){o.textContent=e.message}}
async function draft(){const out=document.getElementById('detail');out.textContent='Weryfikuję produkt i zapisuję szkic INACTIVE...';try{out.textContent=JSON.stringify(await api('/api/allegro/draft-one','POST'),null,2);load()}catch(e){out.textContent=e.message}}
async function draftStatus(){try{const d=await api('/api/allegro/draft-status');document.getElementById('detail').textContent=JSON.stringify(d,null,2)}catch(e){document.getElementById('detail').textContent=e.message}}
load();draftStatus();
</script></body></html>
'''


def decimal_value(text):
    s = str(text or "").strip().replace("\u00a0", "").replace(" ", "").replace("PLN", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None
    try:
        v = Decimal(s)
        if Decimal("0") < v < Decimal("100000"):
            return v
    except InvalidOperation:
        return None
    return None


def stock_value(text):
    v = decimal_value(text)
    if v is None:
        return 0
    return max(0, min(9999, int(v)))


def valid_gtin(ean):
    digits = re.sub(r"\s+", "", str(ean or ""))
    if not digits.isdigit() or len(digits) not in (8, 12, 13, 14):
        return False
    s = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return (10 - s % 10) % 10 == int(digits[-1])


def simulated_price(cost):
    # Approximation only — VAT treatment, actual commission, shipping, returns,
    # and supplier prices must be checked before activation.
    denominator = Decimal("1") / VAT - COMMISSION_RATE
    if denominator <= 0:
        return None
    gross = (cost + max(Decimal("10.00"), cost * TARGET_PROFIT_ON_COST) + OTHER_COST_NET) / denominator
    return str(gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def allegro_get(token, path, params=None):
    r = requests.get(API + path,
                     params=params,
                     headers={"Authorization": f"Bearer {token}",
                              "Accept": ACCEPT,
                              "User-Agent": "Voltigo/1.0"},
                     timeout=20)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def register_sales(app, protected, valid_token):
    @app.get("/allegro")
    @protected
    def allegro_page():
        return render_template_string(PAGE)

    @app.get("/api/allegro/readiness")
    @protected
    def allegro_readiness():
        with db() as c:
            records = c.execute(
                "SELECT sku,ean,name,price,quantity FROM products ORDER BY ordinal").fetchall()
            previous = meta(c, "allegro_test_draft_id")
        counts = dict(total=len(records), candidates=0, missing_price=0, missing_ean=0,
                      no_stock=0, invalid_gtin=0, test_draft_id=previous, examples=[])
        for rec in records:
            price = decimal_value(rec["price"])
            if not price:
                counts["missing_price"] += 1
            if not rec["ean"]:
                counts["missing_ean"] += 1
            elif not valid_gtin(rec["ean"]):
                counts["invalid_gtin"] += 1
            qty = stock_value(rec["quantity"])
            if qty == 0:
                counts["no_stock"] += 1
            if price and qty > 0 and valid_gtin(rec["ean"]) and rec["sku"]:
                counts["candidates"] += 1
                if len(counts["examples"]) < 8:
                    counts["examples"].append({
                        "sku": rec["sku"],
                        "name": rec["name"][:110],
                        "net_cost": str(price),
                        "stock": qty,
                        "simulated_gross": simulated_price(price)})
        return jsonify(counts)

    @app.get("/api/allegro/account-check")
    @protected
    def allegro_account_check():
        token = valid_token()
        if not token:
            return jsonify(error="Niepołączone konto Allegro"), 409
        endpoints = {
            "me": ("/me", None),
            "shipping_rates": ("/sale/shipping-rates", {"limit": 1}),
            "return_policies": ("/after-sales-service-conditions/return-policies", {"limit": 1}),
            "implied_warranties": ("/after-sales-service-conditions/implied-warranties", {"limit": 1}),
            "offers": ("/sale/offers", {"limit": 1}),
        }
        output = {}
        for label, (path, params) in endpoints.items():
            try:
                code, payload = allegro_get(token, path, params)
                info = {"http": code, "available": code == 200}
                if label == "me" and code == 200:
                    info["login"] = payload.get("login")
                elif code == 200:
                    # For small lists only, do not expose account/personal details.
                    for k in ("shippingRates", "returnPolicies", "impliedWarranties", "offers"):
                        if k in payload:
                            info["sample_items"] = len(payload[k])
                            break
                    if "totalCount" in payload:
                        info["total_count"] = payload["totalCount"]
                else:
                    info["message"] = str(payload.get("message", payload.get("errors", "")))[:150]
                output[label] = info
            except requests.RequestException:
                output[label] = {"available": False, "message": "Błąd sieci"}
        return jsonify(output)

    def _draft_one_impl():
        # One inactive draft only, never ACTIVE. Manual button triggers the test.
        with TEST_LOCK:
            with db() as c:
                draft_id = meta(c, "allegro_test_draft_id")
                if draft_id:
                    return jsonify(existing=True, id=draft_id,
                                   message="Szkic już utworzono; nie powielam go")
            token = valid_token()
            if not token:
                return jsonify(error="Brak aktywnego połączenia z Allegro"), 409
            with db() as c:
                rows = c.execute(
                    "SELECT sku,ean,name,price,quantity FROM products ORDER BY ordinal LIMIT 80").fetchall()
            errors = []
            for product in rows:
                if not valid_gtin(product["ean"]):
                    continue
                price = decimal_value(product["price"])
                stock = stock_value(product["quantity"])
                if not price or stock <= 0 or not product["name"]:
                    continue
                ean = product["ean"].strip()
                try:
                    code, response = allegro_get(token, "/sale/products",
                         {"phrase": ean, "mode": "GTIN", "language": "pl-PL"})
                except requests.RequestException:
                    return jsonify(error="Allegro nie odpowiada na wyszukiwanie produktu"), 502
                if code == 429:
                    return jsonify(error="Limit zapytań Allegro. Spróbuj później"), 429
                if code != 200:
                    errors.append("Wyszukiwanie Allegro: HTTP " + str(code))
                    if len(errors) >= 3:
                        break
                    continue
                matches = response.get("products", [])
                if len(matches) != 1:
                    continue
                match = matches[0]
                title_similarity = SequenceMatcher(
                    None,
                    re.sub(r"\W+", "", product["name"].lower())[:100],
                    re.sub(r"\W+", "", str(match.get("name", "")).lower())[:100]
                ).ratio()
                if title_similarity < 0.58:
                    continue
                payload = {
                    "productSet": [{"product": {"id": match["id"]}}],
                    "name": product["name"][:75],
                    "sellingMode": {"price": {"amount": simulated_price(price), "currency": "PLN"}},
                    "stock": {"available": min(stock, 10)},
                    "publication": {"status": "INACTIVE"},
                    "external": {"id": product["sku"][:100]}
                }
                try:
                    res = requests.post(
                        API + "/sale/product-offers",
                        json=payload,
                        headers={"Authorization": f"Bearer {token}",
                                 "Accept": ACCEPT,
                                 "Content-Type": ACCEPT,
                                 "User-Agent": "Voltigo/1.0"},
                        timeout=25
                    )
                    answer = res.json()
                except (requests.RequestException, ValueError):
                    return jsonify(error="Nie można utworzyć testowego szkicu"), 502
                if res.status_code in (200, 201, 202) and answer.get("id"):
                    test_id = str(answer["id"])
                    with db() as c:
                        setmeta(c, "allegro_test_draft_id", test_id)
                        setmeta(c, "allegro_test_draft_sku", product["sku"])
                        c.commit()
                    problems = (answer.get("validation") or {}).get("errors", [])
                    return jsonify(created=True, id=test_id, name=product["name"],
                                   publication_status="INACTIVE",
                                   price_gross=simulated_price(price),
                                   price_is_simulation=True,
                                   validation_errors=problems[:12])
                return jsonify(error="Allegro odrzuciło szkic",
                               http=res.status_code,
                               details=(answer.get("errors") or [])[:6]), 422
            return jsonify(error="Nie znalazłem produktu do bezpiecznego szkicu. Sprawdź EAN, dostępność i ceny",
                           examples=errors), 409


    @app.get("/api/allegro/draft-status")
    @protected
    def allegro_draft_status():
        with db() as c:
            offer_id = meta(c, "allegro_test_draft_id")
        if not offer_id:
            return jsonify(error="Nie ma jeszcze szkicu"), 404
        token = valid_token()
        if not token:
            return jsonify(error="Allegro nie jest połączone"), 409
        try:
            code, record = allegro_get(token, "/sale/product-offers/" + offer_id)
        except requests.RequestException:
            return jsonify(error="Allegro nie odpowiada"), 502
        validation = record.get("validation") or {}
        errors = validation.get("errors", [])
        warnings = validation.get("warnings", [])
        return jsonify(id=offer_id, http=code,
                       publication_status=(record.get("publication") or {}).get("status"),
                       validation_errors=[{"code": x.get("code"), "message": x.get("userMessage") or x.get("message"),
                                            "path": x.get("path")} for x in errors][:30],
                       validation_warnings=[{"code": x.get("code"), "message": x.get("userMessage") or x.get("message")} for x in warnings][:20])

    @app.post("/api/allegro/draft-one")
    @protected
    def allegro_draft_one():
        return _draft_one_impl()

    def auto_one_draft():
        # One inactive test, only when explicitly enabled in Railway variables.
        time.sleep(12)
        with app.app_context():
            try:
                with db() as check_db:
                    check_rows = check_db.execute("SELECT sku,ean,price,quantity FROM products ORDER BY ordinal LIMIT 3").fetchall()
                    print("VOLTIGO_PRICE_SAMPLES",
                          json.dumps([dict(x) for x in check_rows], ensure_ascii=False), flush=True)
                result = _draft_one_impl()
                response = result[0] if isinstance(result, tuple) else result
                info = response.get_json(silent=True) or {}
                offer_id = info.get("id")
                if offer_id:
                    token = valid_token()
                    if token:
                        try:
                            code, offer_data = allegro_get(token, "/sale/product-offers/" + str(offer_id))
                            errors = (offer_data.get("validation") or {}).get("errors", [])
                            print("VOLTIGO_DRAFT_VALIDATION",
                                  json.dumps([{"code": e.get("code"),
                                               "message": (e.get("userMessage") or e.get("message") or "")[:130]}
                                              for e in errors[:20]], ensure_ascii=False), flush=True)
                        except requests.RequestException:
                            pass
                token = valid_token()
                if token:
                    try:
                        import base64
                        claims = json.loads(base64.urlsafe_b64decode(
                            token.split(".")[1] + "===" ).decode("utf-8"))
                        granted = claims.get("scope", [])
                        if isinstance(granted, str):
                            granted = granted.split(" ")
                        print("VOLTIGO_TOKEN_SETTINGS_SCOPES",
                              [x for x in granted if "settings" in x], flush=True)
                    except (ValueError, IndexError, UnicodeError):
                        print("VOLTIGO_TOKEN_SCOPE_UNAVAILABLE", flush=True)
                    for label, path, key in [
                        ("shipping", "/sale/shipping-rates", "shippingRates"),
                        ("returns", "/after-sales-service-conditions/return-policies", "returnPolicies"),
                        ("complaints", "/after-sales-service-conditions/implied-warranties", "impliedWarranties")]:
                        try:
                            code, data = allegro_get(token, path, {"limit": 50})
                            items = data.get(key, [])
                            print("VOLTIGO_POLICY", json.dumps({
                                "type": label, "http": code, "count": len(items),
                                "names": [str(p.get("name", ""))[:100] for p in items[:3]],
                                "ids": [p.get("id") for p in items[:3]],
                                "error_details": str(data.get("errors", data.get("message", "")))[:350] if code != 200 else ""
                            }, ensure_ascii=False), flush=True)
                        except requests.RequestException:
                            print("VOLTIGO_POLICY", label, "NETWORK_ERROR", flush=True)
                # Audit seller shipping schedules before reusing one for dropshipping.
                if token:
                    try:
                        ship_code, ship_data = allegro_get(token, "/sale/shipping-rates", {"limit": 50})
                        if ship_code == 200:
                            names = []
                            for rate_item in ship_data.get("shippingRates", []):
                                rid = rate_item.get("id")
                                s_code, details = allegro_get(token, "/sale/shipping-rates/" + str(rid))
                                names.append({"name": rate_item.get("name"), "id": rid,
                                             "http": s_code,
                                             "type": details.get("type"),
                                             "dispatch_country": details.get("dispatchCountry"),
                                             "method_count": len(details.get("rates") or []),
                                             "managed": (details.get("features") or {}).get("managedByAllegro")})
                            print("VOLTIGO_SHIPPING_AUDIT",
                                  json.dumps(names, ensure_ascii=False), flush=True)
                    except (requests.RequestException, ValueError):
                        print("VOLTIGO_SHIPPING_AUDIT ERROR", flush=True)

                # Attach user's EXISTING seller conditions to the one inactive test
                # draft. Do not start sales until delivery prices are verified.
                draft_id = info.get("id")
                if token and draft_id:
                    with db() as c:
                        already = meta(c, "allegro_test_draft_policies_attached")
                    if already != str(draft_id):
                        changes = {
                            "delivery": {"shippingRates": {"name": "Nasz cennik"}},
                            "afterSalesServices": {
                                "returnPolicy": {"name": "nasze zwroty"},
                                "impliedWarranty": {"name": "nasze reklamacje"}
                            }
                        }
                        try:
                            resp = requests.patch(
                                API + "/sale/product-offers/" + str(draft_id),
                                json=changes,
                                headers={"Authorization": f"Bearer {token}",
                                         "Accept": ACCEPT, "Content-Type": ACCEPT},
                                timeout=25)
                            ans = resp.json() if resp.content else {}
                            print("VOLTIGO_DRAFT_POLICY_PATCH",
                                  json.dumps({"http": resp.status_code,
                                              "errors": (ans.get("errors") or [])[:3],
                                              "validation": ((ans.get("validation") or {}).get("errors") or [])[:5]},
                                             ensure_ascii=False), flush=True)
                            if resp.status_code in (200, 202):
                                with db() as c:
                                    setmeta(c, "allegro_test_draft_policies_attached", draft_id)
                                    c.commit()
                        except (requests.RequestException, ValueError):
                            print("VOLTIGO_DRAFT_POLICY_PATCH NETWORK_ERROR", flush=True)
                print("VOLTIGO_DRAFT_AUTO",
                      json.dumps({"created": bool(info.get("created")),
                                  "id": info.get("id"),
                                  "error": str(info.get("error", ""))[:180],
                                  "validation_count": len(info.get("validation_errors", [])),
                                  "details": str(info.get("examples", ""))[:250]},
                                 ensure_ascii=False), flush=True)
            except Exception:
                app.logger.exception("Voltigo test draft failed")

    if os.getenv("ALLEGRO_AUTO_TEST_DRAFT", "0") == "1":
        threading.Thread(target=auto_one_draft, name="voltigo-one-test-draft", daemon=True).start()
