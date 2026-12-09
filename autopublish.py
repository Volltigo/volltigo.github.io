"""Voltigo guarded auto-publication.

Only Allegro drafts that already passed validation, have fresh supplier stock,
correct shipping and after-sales settings, and meet an Allegro commission-based
profit floor are activated. Failures are recorded without forcing publication.
"""
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal
import requests

from catalog import db, meta
from saleplan import API, ACCEPT, allegro_get, decimal_value, simulated_price, stock_value
from autolister import SHIPPING_ID, RETURN_ID, COMPLAINT_ID
from pricing import profit_margin

ENABLED = os.getenv("VOLTIGO_AUTO_PUBLISH", "0") == "1"
WORKERS = max(1, min(5, int(os.getenv("VOLTIGO_PUBLISH_WORKERS", "3"))))
MAX_PUBLISH = max(1, min(60000, int(os.getenv("VOLTIGO_PUBLISH_MAX", "60000"))))
GUARD = threading.Lock()
COUNTERS = {"active": False, "latest": ""}


def request_fee(token, category, gross, offer):
    payload = {
        "offer": {
            "category": {"id": category},
            "parameters": offer.get("parameters") or [],
            "sellingMode": {"format": "BUY_NOW", "price": {"amount": gross, "currency": "PLN"}},
            "publication": {"status": "ACTIVE"},
            "promotion": {"emphasized": False, "bold": False, "highlight": False,
                          "departmentPage": False}
        }
    }
    res = requests.post(API + "/pricing/offer-fee-preview", json=payload,
                        headers={"Authorization": f"Bearer {token}",
                                 "Accept": ACCEPT, "Content-Type": ACCEPT}, timeout=25)
    if res.status_code == 429 or res.status_code >= 500:
        raise requests.RequestException("Fee preview temporary HTTP " + str(res.status_code))
    if res.status_code != 200:
        return None, "Kalkulator prowizji: HTTP " + str(res.status_code)
    info = res.json()
    commissions = info.get("commissions") or []
    if not commissions:
        return None, "Brak wyliczonej prowizji Allegro"
    vals = [decimal_value((c.get("fee") or {}).get("amount")) for c in commissions]
    if any(v is None for v in vals):
        return None, "Brak pełnej kwoty prowizji"
    sum_commission = sum(vals, Decimal(0))
    listing_fees = info.get("quotes") or []
    for fee in listing_fees:
        if fee.get("type") == "listingFee":
            amount = decimal_value((fee.get("fee") or {}).get("amount"))
            if amount is None:
                return None, "Brak opłaty wystawienia"
            sum_commission += amount
    return sum_commission, None


def patch(token, offer_id, values):
    res = requests.patch(
        API + "/sale/product-offers/" + str(offer_id),
        json=values,
        headers={"Authorization": f"Bearer {token}",
                 "Accept": ACCEPT, "Content-Type": ACCEPT}, timeout=30
    )
    if res.status_code == 429 or res.status_code >= 500:
        raise requests.RequestException("Allegro PATCH temporary HTTP " + str(res.status_code))
    return res.status_code


def review_one(token, row):
    sku, offer_id = row["sku"], row["offer_id"]
    result = "hold"
    comment = ""
    with db() as c:
        source = c.execute(
            "SELECT sku,name,ean,quantity,price FROM products WHERE sku=? LIMIT 1", (sku,)
        ).fetchone()
        last = meta(c, "last_success", "")
    if not source or not last:
        return "hold", "Brak danych HomeScreen", offer_id
    try:
        feed_age = time.time() - datetime.fromisoformat(last).timestamp()
    except ValueError:
        return "hold", "Niepoprawna data aktualizacji HomeScreen", offer_id
    if feed_age > 8 * 3600 or feed_age < -300:
        return "hold", "Brak aktualnych stanów HomeScreen", offer_id
    cost = decimal_value(source["price"])
    qty = stock_value(source["quantity"])
    if cost is None or qty < 1:
        return "hold", "Niepewna cena lub stan magazynowy dostawcy", offer_id

    code, offer = allegro_get(token, "/sale/product-offers/" + offer_id)
    if code == 429 or code >= 500:
        raise requests.RequestException("GET Allegro HTTP " + str(code))
    if code != 200:
        return "hold", "Oferta Allegro HTTP " + str(code), offer_id
    publication = (offer.get("publication") or {}).get("status")
    if publication == "ACTIVE":
        return "active", "Oferta już aktywna", offer_id
    if publication != "INACTIVE":
        return "hold", "Nieprawidłowy status: " + str(publication), offer_id
    if (offer.get("validation") or {}).get("errors"):
        return "hold", "Allegro wskazuje błędy walidacji", offer_id
    delivery = (offer.get("delivery") or {}).get("shippingRates") or {}
    after = offer.get("afterSalesServices") or {}
    returned = (after.get("returnPolicy") or {}).get("id")
    implied = (after.get("impliedWarranty") or {}).get("id")
    if (delivery.get("id") != SHIPPING_ID or returned != RETURN_ID
            or implied != COMPLAINT_ID):
        return "hold", "Niepotwierdzony cennik lub warunki sprzedaży", offer_id
    stock = int((offer.get("stock") or {}).get("available") or 0)
    if stock < 1:
        return "hold", "Nie ma stanu w ofercie", offer_id
    selling_price = ((offer.get("sellingMode") or {}).get("price") or {})
    if selling_price.get("currency") != "PLN":
        return "hold", "Waluta oferty nie jest PLN", offer_id
    gross = decimal_value(selling_price.get("amount"))
    desired = decimal_value(simulated_price(cost))
    if gross is None or desired is None:
        return "hold", "Brak ceny sprzedaży", offer_id
    category = (offer.get("category") or {}).get("id")
    if not category:
        return "hold", "Brak kategorii w ofercie", offer_id
    fees, error = request_fee(token, category, str(desired), offer)
    if error or fees is None:
        return "hold", error or "Brak prowizji Allegro", offer_id
    _, real_profit = profit_margin(desired, cost, fees)
    if real_profit < 0:
        return "hold", "Strata przy cenie z reguły; cena nie została podniesiona", offer_id
    if gross != desired:
        code = patch(token, offer_id, {
            "sellingMode": {"price": {"amount": str(desired), "currency": "PLN"}}
        })
        if code not in (200, 202):
            return "hold", "Zmiana ceny nie powiodła się: HTTP " + str(code), offer_id
        time.sleep(2)
        code, offer = allegro_get(token, "/sale/product-offers/" + offer_id)
        selling_price = ((offer.get("sellingMode") or {}).get("price") or {})
        if (code != 200 or decimal_value(selling_price.get("amount")) != desired
                or selling_price.get("currency") != "PLN"
                or (offer.get("publication") or {}).get("status") != "INACTIVE"
                or (offer.get("category") or {}).get("id") != category
                or (offer.get("validation") or {}).get("errors")):
            return "hold", "Cena lub stan oferty niepotwierdzone po zmianie", offer_id

    status = patch(token, offer_id, {"publication": {"status": "ACTIVE"}})
    if status not in (200, 202):
        return "hold", "Nie udało się uruchomić: HTTP " + str(status), offer_id
    return "activating", "Zlecono aktywację; cena " + str(desired) + " PLN, wynik po kosztach " + str(
        real_profit.quantize(Decimal("0.01"))), offer_id


def review_worker(token, item):
    sku = item["sku"]
    try:
        state, message, offer_id = review_one(token, item)
    except requests.RequestException as exc:
        # Retry later: do not incorrectly mark an unknown state as accepted.
        state, message, offer_id = "ready", "Chwilowy błąd API: " + str(exc)[:70], item["offer_id"]
        time.sleep(3)
    except (ValueError, KeyError, TypeError) as exc:
        state, message, offer_id = "hold", "Błąd weryfikacji: " + str(exc)[:70], item["offer_id"]
    with db() as c:
        c.execute(
            "UPDATE allegro_queue SET status=?,reason=?,updated_at=? WHERE sku=?",
            (state, message[:180], datetime.utcnow().isoformat(), sku)
        )
        c.commit()
    with GUARD:
        COUNTERS["latest"] = sku + ": " + state
    if state in ("activating", "active"):
        print("VOLTIGO_PUBLISH: SUBMITTED",
              json.dumps({"sku": sku, "offer": offer_id, "status": state}, ensure_ascii=False),
              flush=True)
    return state


def claim_batch(n):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        records = c.execute(
            """SELECT sku,offer_id FROM allegro_queue
               WHERE status='ready' AND offer_id IS NOT NULL AND offer_id!=''
               ORDER BY updated_at ASC LIMIT ?""", (n,)
        ).fetchall()
        c.executemany("UPDATE allegro_queue SET status='checking' WHERE sku=?",
                      [(r["sku"],) for r in records])
        c.commit()
        return [dict(x) for x in records]


def run_publisher(valid_token):
    with GUARD:
        COUNTERS["active"] = True
    print("VOLTIGO_PUBLISH: START workers=" + str(WORKERS), flush=True)
    try:
        with db() as c:
            c.execute("UPDATE allegro_queue SET status='ready' WHERE status='checking'")
            c.commit()
        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="publish") as pool:
            while True:
                token = valid_token()
                if not token:
                    print("VOLTIGO_PUBLISH: NO_TOKEN", flush=True)
                    time.sleep(60)
                    continue
                with db() as c:
                    active = c.execute(
                        "SELECT COUNT(*) FROM allegro_queue WHERE status IN ('active','activating')"
                    ).fetchone()[0]
                if active >= MAX_PUBLISH:
                    print("VOLTIGO_PUBLISH: LIMIT", active, flush=True)
                    break
                candidates = claim_batch(WORKERS * 5)
                if candidates:
                    futures = [pool.submit(review_worker, token, item) for item in candidates]
                    for future in as_completed(futures):
                        try:
                            future.result()
                        except Exception as exc:
                            print("VOLTIGO_PUBLISH: WORKER_ERROR", str(exc)[:120], flush=True)
                    time.sleep(1)
                else:
                    # Listing drafts are generated by a separate ongoing queue.
                    time.sleep(12)
    except Exception as exc:
        print("VOLTIGO_PUBLISH: ERROR " + str(exc)[:180], flush=True)
    finally:
        with GUARD:
            COUNTERS["active"] = False
        print("VOLTIGO_PUBLISH: STOP", flush=True)


def verify_activations(valid_token):
    time.sleep(25)
    while True:
        try:
            token = valid_token()
            if token:
                with db() as c:
                    rows = c.execute(
                        "SELECT sku,offer_id FROM allegro_queue WHERE status='activating' LIMIT 100"
                    ).fetchall()
                for r in rows:
                    code, offer = allegro_get(token, "/sale/product-offers/" + r["offer_id"])
                    if code == 200 and (offer.get("publication") or {}).get("status") == "ACTIVE":
                        with db() as c:
                            c.execute("UPDATE allegro_queue SET status='active',reason=? WHERE sku=?",
                                      ("Potwierdzone ACTIVE", r["sku"]))
                            c.commit()
            time.sleep(60)
        except Exception as exc:
            print("VOLTIGO_PUBLISH: CHECK_RETRY", str(exc)[:130], flush=True)
            time.sleep(60)


def start(valid_token):
    if ENABLED:
        threading.Thread(target=run_publisher, args=(valid_token,),
                         daemon=True, name="voltigo-safe-publisher").start()
        threading.Thread(target=verify_activations, args=(valid_token,),
                         daemon=True, name="voltigo-publication-verifier").start()
