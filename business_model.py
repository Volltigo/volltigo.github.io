"""Business model v1: read-only price and unit economics audit.

Never attaches a repricing rule or writes an Allegro offer. Configured costs
may be provisional; a candidate is not an approved pricing floor.
"""
import json
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from flask import jsonify, render_template_string
from catalog import db, meta, setmeta
from saleplan import allegro_get, decimal_value
from pricing import (purchase_cost, fulfillment_cost, supplier_fee_rate,
                     PURCHASE_VAT_FACTOR, SALE_VAT_FACTOR, PROVISIONAL_MODE, pricing_ready)
from autopublish import request_fee

RESERVE = Decimal("0.03")
POLICY = {"version":"1.0", "mode":"audit_only", "target_active_offers":40000,
          "target_max_offers":50000,"first_monthly_orders_goal":25,
          "next_daily_orders_goal":5,"monthly_profit_goal_pln":10000,
          "return_reserve_rate":"0.03", "minimum_contribution_pln":"5",
          "pricing_strategy":"Match comparable Allegro offers within verified profitable range",
          "target_segments":["popularne GSM","markowe premium","elektronika i akcesoria gamingowe"],
          "price_writes":False}

def money(value):
    return str(value.quantize(Decimal("0.01")))

def target_profit(cost):
    if cost < 60: return Decimal("5")
    if cost < 150: return Decimal("10")
    if cost < 300: return Decimal("15")
    return Decimal("30")

def contribution(price,cost,fee):
    revenue = price / SALE_VAT_FACTOR
    return revenue * (1-RESERVE) - purchase_cost(cost) - fee

def candidate_price(current,cost,fee):
    """Estimate a candidate from observed fee ratio; verify actual fee at candidate."""
    if current <= 0 or fee < 0:
        return None
    denominator = (1-RESERVE)/SALE_VAT_FACTOR - fee/current
    if denominator <= 0:
        return None
    result = ((purchase_cost(cost)+target_profit(cost))/denominator).quantize(
        Decimal("0.01"), rounding=ROUND_CEILING)
    return result if result > 0 else None

def assess(token,offer,source):
    oid = str(offer.get("id") or "")
    sku = str((offer.get("external") or {}).get("id") or "")
    price = (offer.get("sellingMode") or {}).get("price") or {}
    current = decimal_value(price.get("amount"))
    cost = decimal_value(source["price"])
    base = {"sku":sku,"id":oid,"name":str(source["name"]),"ean":str(source["ean"] or ""),
            "checked_at":datetime.now(timezone.utc).isoformat()}
    if not current or not cost or price.get("currency")!="PLN":
        return {**base,"status":"missing_price"}
    category = (offer.get("category") or {}).get("id")
    if not category:
        return {**base,"status":"missing_category"}
    fee,error = request_fee(token,category,str(current),offer)
    if error or fee is None:
        return {**base,"status":"fee_unavailable"}
    result = {**base,"status":"current_checked","price":money(current),"purchase_net":money(cost),
              "configured_total_cost":money(purchase_cost(cost)),"fee_at_current":money(fee),
              "contribution_current":money(contribution(current,cost,fee)),
              "target_contribution":money(target_profit(cost)),
              "costs_provisional":PROVISIONAL_MODE,"market_price":None}
    candidate = candidate_price(current,cost,fee)
    if candidate is None or candidate>current:
        return {**result,"status":"no_discount_candidate"}
    if candidate==current:
        new_fee=fee
    else:
        new_fee,error=request_fee(token,category,str(candidate),offer)
    if new_fee is None or contribution(candidate,cost,new_fee)<target_profit(cost):
        return {**result,"status":"candidate_not_verified"}
    return {**result,"status":"candidate_checked","candidate":money(candidate),
            "candidate_fee":money(new_fee),"candidate_contribution":money(contribution(candidate,cost,new_fee))}

def costs():
    ok,note=pricing_ready()
    data={"ready":ok,"note":note,"provisional":PROVISIONAL_MODE,
          "purchase_factor":str(PURCHASE_VAT_FACTOR),"sale_factor":str(SALE_VAT_FACTOR)}
    if ok:
        data.update(fulfillment_reserve_pln=money(fulfillment_cost()),supplier_fee_rate=str(supplier_fee_rate()))
    return data

def init(c):
    c.execute("CREATE TABLE IF NOT EXISTS voltigo_business_audit (offer_id TEXT PRIMARY KEY, payload TEXT NOT NULL, checked_at TEXT NOT NULL)")
    c.commit()

def audit(token):
    config=costs()
    if not config["ready"]:
        return
    with db() as c:
        init(c)
        last=meta(c,"business_audit_offset","0")
    offset=max(0,int(last or 0))
    code,page=allegro_get(token,"/sale/offers",{"publication.status":"ACTIVE","limit":10,"offset":offset})
    if code!=200:
        return
    offers=page.get("offers") or []
    results=[]
    for listed in offers:
        oid=str(listed.get("id") or "")
        sku=str((listed.get("external") or {}).get("id") or "")
        if not oid or not sku:
            continue
        with db() as c:
            row=c.execute("SELECT sku,name,ean,price FROM products WHERE sku=? LIMIT 1",(sku,)).fetchone()
            fresh=meta(c,"last_success","")
        if not row or not fresh or not -300 <= time.time()-datetime.fromisoformat(fresh).timestamp() <= 28800:
            continue
        code,offer=allegro_get(token,"/sale/product-offers/"+oid)
        if code!=200 or str(offer.get("id"))!=oid or (offer.get("external") or {}).get("id")!=sku or (offer.get("publication") or {}).get("status")!="ACTIVE":
            continue
        try:
            result=assess(token,offer,row)
        except (ValueError,TypeError,ArithmeticError):
            continue
        results.append(result)
        time.sleep(0.5)
    rule_code,rules=allegro_get(token,"/sale/price-automation/rules")
    with db() as c:
        init(c)
        c.executemany("INSERT INTO voltigo_business_audit VALUES (?,?,?) ON CONFLICT(offer_id) DO UPDATE SET payload=excluded.payload,checked_at=excluded.checked_at",
                      [(r["id"],json.dumps(r,ensure_ascii=False),r["checked_at"]) for r in results])
        setmeta(c,"business_audit_offset",str(offset+len(offers) if len(offers)==10 else 0))
        setmeta(c,"business_rules_http",str(rule_code))
        setmeta(c,"business_audit_last",datetime.now(timezone.utc).isoformat())
        c.commit()
    print("VOLTIGO_BUSINESS: AUDIT "+json.dumps({"sample":len(results),"candidates":sum(r["status"]=="candidate_checked" for r in results),"costs":config,"rules_http":rule_code,"price_writes":False}),flush=True)

def report():
    with db() as c:
        init(c)
        rows=c.execute("SELECT payload FROM voltigo_business_audit ORDER BY checked_at DESC LIMIT 100").fetchall()
        total=c.execute("SELECT count(*) FROM voltigo_business_audit").fetchone()[0]
        last=meta(c,"business_audit_last","")
        rules=meta(c,"business_rules_http","")
    return {"policy":POLICY,"costs":costs(),"audited":total,"last_audit":last,
            "rules_http":rules,"offers":[json.loads(r[0]) for r in rows]}

PAGE="""<!doctype html><html lang="pl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Voltigo — Model biznesowy</title>
<style>body{background:#0d1624;color:#edf6ff;font:16px system-ui;margin:16px}a{color:#a6e2ff}section{background:#19283b;padding:16px;border-radius:12px;margin:12px 0}table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:9px;border-bottom:1px solid #456}small{color:#b4cadf}.scroll{overflow:auto}strong{color:#ffc185}</style>
<a href="/">Voltigo</a><h1>Model biznesowy</h1><section><strong>Tryb analizy — bez zmian cen</strong><p>Cel: 40–50 tys. ofert, pierwsze 25 zamówień miesięcznie, następnie 5 dziennie. Docelowy wynik 10 000 zł/mies. po kosztach operacyjnych, przed podatkiem.</p><p id="costs">Ładowanie...</p><p id="summary"></p></section><section><h2>Rentowność ofert</h2><small>Propozycje wynikają z kosztów i kalkulatora prowizji. Nie są jeszcze cenami konkurencji ani zatwierdzonymi minimami. Kwoty przed kosztami stałymi i PIT.</small><div class="scroll"><table><thead><tr><th>SKU</th><th>Cena</th><th>Zakup netto</th><th>Wynik</th><th>Kandydat</th><th>Wynik kandydata</th></tr></thead><tbody id="offers"></tbody></table></div></section>
<script>async function load(){try{const r=await fetch('/api/business/status');if(!r.ok)throw Error('HTTP '+r.status);const d=await r.json();document.getElementById('costs').textContent=d.costs.provisional?'Koszty hurtowni: rezerwa tymczasowa, wymagane potwierdzenie.':'Koszty z konfiguracji; wymagane potwierdzenie zgodności z fakturami.';document.getElementById('summary').textContent='Przeanalizowane oferty: '+d.audited+' | Reguły cenowe API: '+(d.rules_http||'brak odczytu');const t=document.getElementById('offers');t.replaceChildren();for(const x of d.offers){const tr=document.createElement('tr');for(const k of ['sku','price','purchase_net','contribution_current','candidate','candidate_contribution']){const td=document.createElement('td');td.textContent=x[k]??'—';tr.append(td)}t.append(tr)}}catch(e){document.getElementById('summary').textContent=e.message}}load();setInterval(load,30000)</script></html>"""

def register_business(app,protected,valid_token):
    @app.get("/business")
    @protected
    def business_page():
        return render_template_string(PAGE)
    @app.get("/api/business/status")
    @protected
    def business_status():
        return jsonify(report())
    def worker():
        time.sleep(20)
        while True:
            try:
                token=valid_token()
                if token:
                    audit(token)
            except Exception as exc:
                print("VOLTIGO_BUSINESS: RETRY "+type(exc).__name__,flush=True)
            time.sleep(300)
    from watchdog import register
    register("voltigo-business-audit",worker)
