"""Voltigo guarded auto-publication.

Only Allegro drafts that already passed validation, have fresh supplier stock,
correct shipping and after-sales settings, and meet an Allegro commission-based
profit floor are activated. Failures are recorded without forcing publication.
"""
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal
import requests

from catalog import db, meta, refresh_ready
from saleplan import API, ACCEPT, allegro_get, decimal_value, simulated_price, stock_value
from autolister import SHIPPING_ID, RETURN_ID, COMPLAINT_ID, supplier_details, non_blocking_product_search, supplier_description, _catalog_values, _mpn_key, _identity_conflict, valid_gtin, _DescriptionText
from draft_repair import producer_id
from pricing import profit_margin

ENABLED = os.getenv("VOLTIGO_AUTO_PUBLISH", "0") == "1"
WORKERS = max(1, min(24, int(os.getenv("VOLTIGO_PUBLISH_WORKERS", "16"))))
MAX_PUBLISH = max(1, min(60000, int(os.getenv("VOLTIGO_PUBLISH_MAX", "60000"))))
BATCH_SIZE = max(1, min(1000, int(os.getenv("VOLTIGO_PUBLICATION_BATCH", "1000"))))
# Keep review chunks small so validated offers are published without waiting for slow or blocked ones.
REVIEW_BATCH_SIZE = max(1, min(128, int(os.getenv("VOLTIGO_REVIEW_BATCH", "32"))))
HOURLY_LIMIT = max(0, min(60000, int(os.getenv("VOLTIGO_PUBLICATION_HOURLY_LIMIT", "0"))))
GUARD = threading.Lock()
PRODUCER_GUARD = threading.Lock()
PRODUCER_CACHE = {}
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


def repair_catalog_data(token, offer, item, pid, detail, sku, publication, known_product=None):
    """Refresh only verified catalog safety data; preserve current offer content."""
    errors = (offer.get("validation") or {}).get("errors") or []
    codes = {e.get("code") for e in errors if isinstance(e,dict)}
    relevant = {"RESPONSIBLE_PRODUCER_NOT_SPECIFIED","RESPONSIBLE_PERSON_NOT_SPECIFIED",
                "SAFETY_INFO_NOT_DEFINED","ConstraintViolationException.MissingRequiredParameters",
                "ConstraintViolationException.GallerySize"}
    if not codes.intersection(relevant):
        return offer
    if known_product is None:
        status, product = allegro_get(token, "/sale/products/" + str(pid))
        if status != 200 or str(product.get("id")) != str(pid):
            return offer
    else:
        product = known_product
    safety = product.get("productSafety") or {}
    producer_missing = "RESPONSIBLE_PRODUCER_NOT_SPECIFIED" in codes
    safety_missing = "SAFETY_INFO_NOT_DEFINED" in codes
    # Build writable product reference. Preserve quantity, existing safety and offer-level fields.
    ref = {"product":{"id":pid}}
    original_product = item.get("product") or {}
    for key in ("parameters",):
        if original_product.get(key):
            ref["product"][key] = original_product[key]
    for key in ("quantity","responsibleProducer","responsiblePerson","safetyInformation","marketedBeforeGPSRObligation"):
        if item.get(key) is not None:
            ref[key] = item[key]
    changed = False
    if producer_missing and str(detail.get("manufacturer_name") or "").strip().casefold()=="3mk":
        with PRODUCER_GUARD:
            producer = PRODUCER_CACHE.get("3mk")
            if not producer:
                producer = producer_id(token)
                if producer:
                    PRODUCER_CACHE["3mk"] = producer
        if producer:
            ref["responsibleProducer"]={"type":"ID","id":producer}
            changed=True
    if producer_missing and safety.get("responsibleProducer") and not ref.get("responsibleProducer"):
        # Allegro automatically fills suggested global data from the product ID.
        changed=True
    if safety_missing and safety.get("safetyInformation") and not ref.get("safetyInformation"):
        changed=True
    # Do not invent EU representative, required parameters, photos or safety text.
    if not changed:
        return offer
    payload={"productSet":[ref]}
    for key in ("name","description","images","parameters"):
        if offer.get(key) is not None:
            payload[key]=offer[key]
    oid=str(offer.get("id"))
    code=patch(token,oid,payload)
    if code not in (200,202):
        return offer
    time.sleep(3)
    code,saved=allegro_get(token,"/sale/product-offers/"+oid)
    if code!=200 or str(saved.get("id"))!=oid or (saved.get("external") or {}).get("id")!=str(sku)[:100]:
        raise requests.RequestException("Readback GPSR not confirmed")
    saved_set=saved.get("productSet") or []
    if (len(saved_set)!=1 or (saved_set[0].get("product") or {}).get("id")!=pid
            or (saved.get("publication") or {}).get("status")!=publication
            or not isinstance(saved.get("validation"),dict)):
        raise requests.RequestException("Readback GPSR inconsistent")
    print("VOLTIGO_RECOVERY: GPSR_CHECK " + json.dumps({"sku":sku,"before":len(errors),
        "after":len(saved["validation"].get("errors") or [])}),flush=True)
    return saved


def match_existing_product(token, pid, source, detail):
    """Reuse the actual linked catalog product only if explicit identifiers agree."""
    gtin = str(source["ean"] or "").strip()
    if not pid or not valid_gtin(gtin):
        return None, "Brak poprawnego EAN lub produktu", None
    status, product = allegro_get(token, "/sale/products/" + str(pid))
    if status in (408, 425, 429) or status >= 500:
        raise requests.RequestException("Katalog Allegro HTTP " + str(status))
    if status == 200 and str(product.get("id")) == str(pid):
        eans = _catalog_values(product, ("EAN","GTIN","EAN (GTIN)","Kod EAN"), ("225693",))
        if product.get("ean"):
            eans.append(str(product["ean"]))
        exact = gtin.lstrip("0") in {re.sub(r"\D","",x).lstrip("0") for x in eans}
        mpn = str(detail.get("mpn") or "")
        brand = str(detail.get("manufacturer_name") or "")
        codes = _catalog_values(product, ("Kod producenta","MPN","Numer katalogowy producenta","Manufacturer code","Kod produktu"))
        brands = _catalog_values(product, ("Marka","Producent","Brand","Manufacturer"))
        conflict = (_mpn_key(mpn) and codes and _mpn_key(mpn) not in {_mpn_key(x) for x in codes})
        conflict = conflict or (_mpn_key(brand) and brands and _mpn_key(brand) not in {_mpn_key(x) for x in brands})
        if exact and not conflict and not _identity_conflict(str(source["name"] or ""), str(product.get("name") or ""), mpn):
            return str(pid), "", product
        if eans and not exact:
            return None, "Sprzeczny EAN istniejącej oferty", None
        if conflict:
            return None, "Sprzeczny producent lub kod produktu", None
    # Fall back to the full identity search; never accept an ambiguous catalog result.
    matched, why = non_blocking_product_search(token, gtin, str(source["name"] or ""),
        str(detail.get("mpn") or ""), str(detail.get("manufacturer_name") or ""))
    return matched, why, product if status == 200 and str(product.get("id")) == str(pid) else None


def description_text(value):
    """Compare actual text, not harmless HTML formatting normalized by Allegro."""
    if not isinstance(value, dict):
        return ""
    texts = []
    for section in value.get("sections") or []:
        for item in section.get("items") or []:
            if item.get("type") == "TEXT":
                parser = _DescriptionText()
                parser.feed(str(item.get("content") or ""))
                texts.append(" ".join("".join(parser.parts).split()))
    return " ".join(t for t in texts if t)


def same_description(actual, expected):
    target = description_text(expected)
    return bool(target) and description_text(actual) == target


def review_one(token, row):
    sku, offer_id = row["sku"], row["offer_id"]
    result = "hold"
    comment = ""
    with db() as c:
        source = c.execute(
            "SELECT sku,name,ean,quantity,price,payload FROM products WHERE sku=? LIMIT 1", (sku,)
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
    if str(offer.get("id")) != str(offer_id) or (offer.get("external") or {}).get("id") != str(sku)[:100]:
        return "hold", "Niepotwierdzona tożsamość oferty", offer_id
    publication = (offer.get("publication") or {}).get("status")
    if publication == "ACTIVE":
        return "active", "Oferta już aktywna", offer_id
    if publication not in ("INACTIVE", "ENDED"):
        return "hold", "Nieprawidłowy status: " + str(publication), offer_id
    if publication == "ENDED":
        ended_by = (offer.get("publication") or {}).get("endedBy")
        if ended_by not in ("EMPTY_STOCK", "USER", "EXPIRATION"):
            return "hold", "Przyczyna zakończenia wymaga sprawdzenia: " + str(ended_by), offer_id
    detail = supplier_details(dict(source))
    product_set = offer.get("productSet") or []
    if len(product_set) != 1:
        return "hold", "Niepotwierdzony zestaw produktowy", offer_id
    item = product_set[0]
    pid = (item.get("product") or {}).get("id")
    matched, why, known_product = match_existing_product(token, pid, source, detail)
    if not pid or matched != pid:
        return "hold", "Niepotwierdzona zgodność produktu z HomeScreen: " + str(why or ""), offer_id
    # Prefer catalog-derived GPSR, not invented manufacturer or safety data.
    validation = offer.get("validation")
    if not isinstance(validation,dict):
        return "hold", "Brak raportu walidacji Allegro", offer_id
    problems = validation.get("errors") or []
    if problems:
        offer = repair_catalog_data(token, offer, item, pid, detail, sku, publication, known_product)
        problems = (offer.get("validation") or {}).get("errors") or []
        if not isinstance(offer.get("validation"),dict):
            return "hold", "Brak potwierdzonej walidacji po poprawce", offer_id
        if problems:
            return "draft", task_error({"errors": problems}), offer_id
    desired_description = supplier_description(detail)
    if not desired_description:
        return "hold", "Brak poprawnego opisu HomeScreen", offer_id
    delivery = (offer.get("delivery") or {}).get("shippingRates") or {}
    after = offer.get("afterSalesServices") or {}
    returned = (after.get("returnPolicy") or {}).get("id")
    implied = (after.get("impliedWarranty") or {}).get("id")
    if not all((SHIPPING_ID, RETURN_ID, COMPLAINT_ID)):
        return "hold", "Brak skonfigurowanych warunków sprzedaży", offer_id
    stock = int((offer.get("stock") or {}).get("available") or 0)
    wanted_stock = min(10, qty)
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

    # One edit, one verification instead of separate edits and repeated reads.
    changes = {}
    if not same_description(offer.get("description"), desired_description):
        changes["description"] = desired_description
    if stock < 1 or stock > qty:
        changes["stock"] = {"available": wanted_stock}
    if gross != desired:
        changes["sellingMode"] = {"price": {"amount": str(desired), "currency": "PLN"}}
    if delivery.get("id") != SHIPPING_ID:
        changes["delivery"] = {"shippingRates":{"id":SHIPPING_ID}}
    if returned != RETURN_ID or implied != COMPLAINT_ID:
        changes["afterSalesServices"] = {
            "returnPolicy":{"id":RETURN_ID},"impliedWarranty":{"id":COMPLAINT_ID}}
    if changes:
        status = patch(token, offer_id, changes)
        if status not in (200, 202):
            return "hold", "Korekta oferty odrzucona: HTTP " + str(status), offer_id
        for delay in (1, 2, 4):
            time.sleep(delay)
            code, saved = allegro_get(token, "/sale/product-offers/" + offer_id)
            if code in (408,425,429) or code >= 500:
                raise requests.RequestException("Odczyt po korekcie HTTP " + str(code))
            if code != 200:
                continue
            saved_set = saved.get("productSet") or []
            saved_price = ((saved.get("sellingMode") or {}).get("price") or {})
            saved_stock = (saved.get("stock") or {}).get("available")
            saved_after = saved.get("afterSalesServices") or {}
            if (str(saved.get("id")) == str(offer_id)
                and (saved.get("external") or {}).get("id") == str(sku)[:100]
                and (saved.get("publication") or {}).get("status") == publication
                and len(saved_set) == 1 and (saved_set[0].get("product") or {}).get("id") == pid
                and (saved.get("category") or {}).get("id") == category
                and saved_price.get("currency") == "PLN"
                and decimal_value(saved_price.get("amount")) == desired
                and isinstance(saved_stock,int) and 0 < saved_stock <= qty
                and ((saved.get("delivery") or {}).get("shippingRates") or {}).get("id") == SHIPPING_ID
                and (saved_after.get("returnPolicy") or {}).get("id") == RETURN_ID
                and (saved_after.get("impliedWarranty") or {}).get("id") == COMPLAINT_ID
                and same_description(saved.get("description"), desired_description)
                and isinstance(saved.get("validation"),dict)):
                errors = saved["validation"].get("errors") or []
                if errors:
                    return "draft", task_error({"errors":errors}), offer_id
                offer = saved
                break
        else:
            return "hold", "Korekta niepotwierdzona po odczycie", offer_id

    return "batch_ready", "Zweryfikowana; cena " + str(desired) + " PLN; wynik po kosztach " + str(
        real_profit.quantize(Decimal("0.01"))), offer_id


def review_worker(token, item):
    sku = item["sku"]
    try:
        state, message, offer_id = review_one(token, item)
    except requests.RequestException as exc:
        # Retry later: do not incorrectly mark an unknown state as accepted.
        state, message, offer_id = "ready", "Chwilowy błąd API: " + str(exc)[:70], item["offer_id"]
        time.sleep(3)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        state, message, offer_id = "hold", "Błąd weryfikacji: " + str(exc)[:70], item["offer_id"]
    with db() as c:
        c.execute(
            "UPDATE allegro_queue SET status=?,reason=?,updated_at=? WHERE sku=? AND status='checking'",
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
               WHERE (status='ready' OR (status IN ('draft','hold','ended','existing')
                       AND julianday('now')-julianday(updated_at)>=1))
               AND offer_id IS NOT NULL AND offer_id!=''
               AND NOT EXISTS (SELECT 1 FROM allegro_queue z WHERE z.offer_id=allegro_queue.offer_id AND z.sku!=allegro_queue.sku)
               ORDER BY CASE WHEN status='ready' AND COALESCE(reason,'')='' THEN 0 ELSE 1 END, updated_at ASC LIMIT ?""", (n,)
        ).fetchall()
        c.executemany("UPDATE allegro_queue SET status='checking' WHERE sku=?",
                      [(r["sku"],) for r in records])
        c.commit()
        return [dict(x) for x in records]


def task_error(task):
    errors = task.get("errors") or []
    parts = []
    for error in errors:
        if isinstance(error, dict):
            parts.append(str(error.get("userMessage") or error.get("message") or error.get("code") or "Błąd"))
    return ("; ".join(parts) or str(task.get("message") or "Niepotwierdzony wynik Allegro"))[:180]


def init_batches(c):
    c.execute("""CREATE TABLE IF NOT EXISTS voltigo_publication_batches (
                 id TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL,
                 created_at TEXT NOT NULL)""")
    c.commit()


def reserve_batch(limit=None):
    """Persist the exact command and its items before the external side effect."""
    with db() as c:
        init_batches(c)
        c.execute("BEGIN IMMEDIATE")
        if HOURLY_LIMIT:
            used = sum(len(json.loads(r[0])) for r in c.execute(
                "SELECT payload FROM voltigo_publication_batches WHERE julianday('now')-julianday(created_at) < 1.0/24"))
            remaining = max(0, HOURLY_LIMIT-used)
            if not remaining:
                c.commit()
                return None
            limit = min(limit, remaining) if limit is not None else remaining
        records = c.execute(
            "SELECT sku,offer_id FROM allegro_queue WHERE status='batch_ready' "
            "AND offer_id IS NOT NULL AND offer_id!='' ORDER BY updated_at LIMIT ?",
            (min(BATCH_SIZE, limit) if limit is not None else BATCH_SIZE,)).fetchall()
        if not records:
            return None
        items = [dict(r) for r in records]
        if len({r["offer_id"] for r in items}) != len(items):
            c.execute("UPDATE allegro_queue SET status='hold',reason='Powielony identyfikator oferty' "
                      "WHERE status='batch_ready' AND offer_id IN "
                      "(SELECT offer_id FROM allegro_queue GROUP BY offer_id HAVING COUNT(*)>1)")
            c.commit()
            return None
        command = str(uuid.uuid4())
        c.execute("INSERT INTO voltigo_publication_batches VALUES (?,?,?,?)",
                  (command, json.dumps(items), "pending", datetime.utcnow().isoformat()))
        c.executemany("UPDATE allegro_queue SET status='bulk_pending',reason=? "
                      "WHERE sku=? AND offer_id=? AND status='batch_ready'",
                      [("Polecenie Allegro " + command, r["sku"], r["offer_id"]) for r in items])
        c.commit()
        return command


def pending_batch():
    with db() as c:
        init_batches(c)
        r = c.execute("SELECT id,payload,state FROM voltigo_publication_batches "
                      "WHERE state IN ('pending','submitted') ORDER BY created_at LIMIT 1").fetchone()
        return dict(r) if r else None


def update_batch_state(command, state):
    with db() as c:
        c.execute("UPDATE voltigo_publication_batches SET state=? WHERE id=?", (state, command))
        c.commit()


def complete_batch(command, items, tasks):
    """Only explicit task success can advance an offer to activation verification."""
    by_id = {}
    for task in tasks:
        if isinstance(task, dict):
            oid = str((task.get("offer") or {}).get("id") or "")
            if oid and oid not in by_id:
                by_id[oid] = task
            elif oid:
                by_id[oid] = {"status": "UNKNOWN", "message": "Powtórzony raport pozycji"}
    results = []
    for item in items:
        task = by_id.get(str(item["offer_id"]), {})
        status = task.get("status")
        if status == "SUCCESS":
            results.append(("activating", "Allegro potwierdziło wykonanie polecenia", item["sku"], item["offer_id"]))
        elif status in ("FAIL", "FAILED", "ERROR", "FAILURE"):
            results.append(("draft", task_error(task), item["sku"], item["offer_id"]))
        else:
            return False
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.executemany("UPDATE allegro_queue SET status=?,reason=?,updated_at=datetime('now') "
                      "WHERE sku=? AND offer_id=? AND status='bulk_pending'", results)
        c.execute("UPDATE voltigo_publication_batches SET state='done' WHERE id=?", (command,))
        c.commit()
    print("VOLTIGO_BULK: RESULT " + json.dumps({"command": command, "total": len(results),
          "success": sum(r[0]=="activating" for r in results),
          "errors": sum(r[0]=="draft" for r in results)}), flush=True)
    return True


def process_batch(token, batch):
    command = batch["id"]
    items = json.loads(batch["payload"])
    endpoint = "/sale/offer-publication-commands/" + command
    code, summary = allegro_get(token, endpoint)
    if code == 404 and batch["state"] == "pending":
        payload = {"publication": {"action": "ACTIVATE"},
                   "offerCriteria": [{"type": "CONTAINS_OFFERS",
                                      "offers": [{"id": str(r["offer_id"])} for r in items]}]}
        response = requests.put(API + endpoint, json=payload,
                                headers={"Authorization": "Bearer " + token,
                                         "Accept": ACCEPT, "Content-Type": ACCEPT}, timeout=30)
        if response.status_code in (200, 201, 202, 409):
            update_batch_state(command, "submitted")
            print("VOLTIGO_BULK: SUBMITTED " + json.dumps({"command": command, "offers": len(items)}), flush=True)
        elif response.status_code in (400, 422):
            # Reject the command without treating any offer as successfully published.
            with db() as c:
                c.execute("BEGIN IMMEDIATE")
                c.executemany("UPDATE allegro_queue SET status='hold',reason=?,updated_at=datetime('now') "
                              "WHERE sku=? AND offer_id=? AND status='bulk_pending'",
                              [("Odrzucone polecenie publikacji HTTP " + str(response.status_code), r["sku"], r["offer_id"]) for r in items])
                c.execute("UPDATE voltigo_publication_batches SET state='rejected' WHERE id=?", (command,))
                c.commit()
            print("VOLTIGO_BULK: REJECTED HTTP " + str(response.status_code), flush=True)
        else:
            print("VOLTIGO_BULK: RETRY HTTP " + str(response.status_code), flush=True)
        return
    if code != 200:
        print("VOLTIGO_BULK: WAIT_REPORT HTTP " + str(code), flush=True)
        return
    update_batch_state(command, "submitted")
    if not summary.get("completedAt"):
        return
    code, report = allegro_get(token, endpoint + "/tasks", {"limit": 1000, "offset": 0})
    if code != 200:
        print("VOLTIGO_BULK: REPORT_RETRY HTTP " + str(code), flush=True)
        return
    complete_batch(command, items, report.get("tasks") or [])


def next_publication_work(capacity):
    """Always drain verified offers first; then review a bounded chunk."""
    if capacity <= 0:
        return None, []
    command = reserve_batch(capacity)
    if command:
        return command, []
    return None, claim_batch(min(REVIEW_BATCH_SIZE, BATCH_SIZE, capacity))


def review_capacity(c):
    active = c.execute("SELECT COUNT(*) FROM allegro_queue WHERE status IN ('active','activating','bulk_pending','batch_ready','checking')").fetchone()[0]
    queued = c.execute("SELECT COUNT(*) FROM allegro_queue WHERE status IN ('batch_ready','checking')").fetchone()[0]
    # Bound verified backlog; avoid reviewing offers hours before they can be activated.
    return max(0, min(MAX_PUBLISH-active, REVIEW_BATCH_SIZE*2-queued))


def batch_due():
    """Coalesce validated work briefly; don't submit a separate command for every item."""
    with db() as c:
        count, age = c.execute(
            "SELECT count(*),max((julianday('now')-julianday(updated_at))*86400) "
            "FROM allegro_queue WHERE status='batch_ready'").fetchone()
    return count >= min(64,BATCH_SIZE) or (count > 0 and age is not None and age >= 30)


def requeue_improved_checks(c):
    if meta(c,"voltigo_throughput_round","") == "v2":
        return 0
    count = c.execute("""UPDATE allegro_queue SET status='ready',updated_at=datetime('now','-2 minutes')
                       WHERE status='hold' AND coalesce(offer_id,'')!=''
                       AND (reason LIKE 'Brak poprawnego opisu%' OR reason LIKE 'Opis HomeScreen%'
                         OR reason LIKE 'Stan oferty wymaga korekty%' OR reason LIKE 'Korekta stanu%'
                         OR reason LIKE 'Niepotwierdzony cennik%' OR reason LIKE 'Cena lub stan oferty%')""").rowcount
    c.execute("INSERT INTO meta(key,value) VALUES ('voltigo_throughput_round','v2') "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    c.commit()
    return count


def run_publisher(valid_token):
    with GUARD:
        COUNTERS["active"] = True
    print("VOLTIGO_BULK: START workers=" + str(WORKERS) + " batch=" + str(BATCH_SIZE), flush=True)
    try:
        with db() as c:
            init_batches(c)
            c.execute("UPDATE allegro_queue SET status='ready' WHERE status IN ('checking','batch_ready')")
            c.commit()
            print("VOLTIGO_THROUGHPUT: REQUEUED", requeue_improved_checks(c), flush=True)
        with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="publish") as pool:
            in_flight = set()
            next_poll = 0.0
            next_claim = 0.0
            while True:
                try:
                    if not refresh_ready():
                        time.sleep(15)
                        continue
                    token = valid_token()
                    if not token:
                        time.sleep(60)
                        continue
                    for future in list(in_flight):
                        if future.done():
                            in_flight.remove(future)
                            try:
                                future.result()
                            except Exception as exc:
                                print("VOLTIGO_BULK: WORKER_ERROR", str(exc)[:120], flush=True)
                    now = time.monotonic()
                    if now >= next_poll:
                        pending = pending_batch()
                        if not pending:
                            with db() as c:
                                active = c.execute("SELECT COUNT(*) FROM allegro_queue WHERE status IN ('active','activating','bulk_pending')").fetchone()[0]
                            if active < MAX_PUBLISH and batch_due() and reserve_batch(MAX_PUBLISH-active):
                                pending = pending_batch()
                        if pending:
                            process_batch(token, pending)
                            next_poll = time.monotonic()+10
                        else:
                            next_poll = time.monotonic()+2
                    # Continue verifying other offers while Allegro processes the submitted batch.
                    slots = max(0, WORKERS-len(in_flight))
                    if slots and time.monotonic() >= next_claim:
                        with db() as c:
                            capacity = review_capacity(c)
                        candidates = claim_batch(min(slots,capacity)) if capacity else []
                        for item in candidates:
                            in_flight.add(pool.submit(review_worker,token,item))
                        next_claim = time.monotonic() + (0.2 if candidates else 3)
                    time.sleep(0.25 if in_flight else 1)
                except (requests.RequestException, ValueError, sqlite3.Error) as exc:
                    print("VOLTIGO_BULK: RETRY", str(exc)[:120], flush=True)
                    time.sleep(10)
    finally:
        with GUARD:
            COUNTERS["active"] = False
        print("VOLTIGO_BULK: STOP", flush=True)


def reconcile_publication_status(token):
    """Read actual Allegro statuses in pages, never infer from a missing row."""
    seen = 0
    for status in ("ACTIVE", "ENDED"):
        offset = 0
        while True:
            code, payload = allegro_get(token, "/sale/offers",
                                        {"publication.status": status, "limit": 1000, "offset": offset})
            if code != 200 or not isinstance(payload, dict) or not isinstance(payload.get("offers"), list):
                print("VOLTIGO_BULK: RECONCILE_RETRY", status, code, flush=True)
                return seen
            offers = payload["offers"]
            updates = []
            for offer in offers:
                oid = str(offer.get("id") or "")
                sku = str((offer.get("external") or {}).get("id") or "")
                if not oid or not sku or (offer.get("publication") or {}).get("status") != status:
                    continue
                updates.append((status.lower(), "Potwierdzony status Allegro: " + status, oid, sku))
            if updates:
                with db() as c:
                    c.executemany("UPDATE allegro_queue SET status=?,reason=?,updated_at=datetime('now') "
                                  "WHERE offer_id=? AND sku=? AND status IN ('active','activating') AND status!=?",
                                  [(state, reason, oid, sku, state) for state, reason, oid, sku in updates])
                    seen += c.total_changes
                    c.commit()
            if len(offers) < 1000:
                break
            offset += len(offers)
            if offset >= 200000:
                break
    return seen


def verify_activations(valid_token):
    time.sleep(25)
    while True:
        try:
            token = valid_token()
            if token:
                changed = reconcile_publication_status(token)
                print("VOLTIGO_BULK: RECONCILED", changed, flush=True)
            time.sleep(90)
        except Exception as exc:
            print("VOLTIGO_PUBLISH: CHECK_RETRY", str(exc)[:130], flush=True)
            time.sleep(60)


_PUBLISH_THREADS = {}
_PUBLISH_START_LOCK = threading.Lock()


def ensure_publish_workers(valid_token):
    if not ENABLED:
        return []
    started = []
    with _PUBLISH_START_LOCK:
        for name, target in (("voltigo-safe-publisher",run_publisher),
                             ("voltigo-publication-verifier",verify_activations)):
            old = _PUBLISH_THREADS.get(name)
            if old is not None and old.is_alive():
                continue
            thread = threading.Thread(target=target,args=(valid_token,),daemon=True,name=name)
            _PUBLISH_THREADS[name] = thread
            thread.start()
            started.append(name)
    return started


def start(valid_token):
    if ENABLED:
        from watchdog import register
        register("voltigo-safe-publisher", run_publisher, (valid_token,))
        register("voltigo-publication-verifier", verify_activations, (valid_token,))
