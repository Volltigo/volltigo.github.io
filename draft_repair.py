"""Repair verified missing manufacturer data on inactive Voltigo drafts only."""
import json
import re
import time
from uuid import NAMESPACE_URL, uuid5

import requests

from catalog import db
from saleplan import API, ACCEPT, allegro_get, valid_gtin, decimal_value, simulated_price

PRODUCER = {
    "name": "3mk Protection sp. z o.o.",
    "producerData": {
        "tradeName": "3mk Protection sp. z o.o.",
        "address": {"countryCode": "PL", "street": "Krotoszyńska 35, bud. B-02, lok. 4a",
                    "postalCode": "63-400", "city": "Ostrów Wielkopolski"},
        "contact": {"email": "sklep@3mk.pl"},
    },
}
# Manufacturer https://3mk.pl/wlasciciel-marki and official warranty sheet.
MISSING = "RESPONSIBLE_PRODUCER_NOT_SPECIFIED"
PRODUCERS = "/sale/responsible-producers"
TABLE = "voltigo_3mk_repairs_v2"


def log(event, **details):
    print("VOLTIGO_REPAIR " + event + " " + json.dumps(details, ensure_ascii=False), flush=True)


def norm(value):
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def errors(offer):
    return (offer.get("validation") or {}).get("errors") or []


def item_for(offer, sku, offer_id):
    product_set = offer.get("productSet") or []
    if (str(offer.get("id")) != offer_id
        or (offer.get("external") or {}).get("id") != sku
        or (offer.get("publication") or {}).get("status") != "INACTIVE"
        or len(product_set) != 1):
        return None
    item = product_set[0]
    return item if (item.get("product") or {}).get("id") else None


def verified_candidate(offer, mapped, sku, offer_id):
    item = item_for(offer, sku, offer_id)
    if not item or (item.get("responsibleProducer") or {}).get("id"):
        return False
    product_id = (item.get("product") or {}).get("id")
    if not mapped or mapped != product_id:
        return False
    return any(e.get("code") == MISSING and e.get("path") in
               (None, "productSet[0].responsibleProducer") for e in errors(offer))


def request(token, method, path, body):
    response = requests.request(method, API + path, json=body,
        headers={"Authorization": "Bearer " + token, "Accept": ACCEPT,
                 "Content-Type": ACCEPT, "User-Agent": "VoltigoDraftRepair/1.0"}, timeout=25)
    if response.status_code not in (200, 201, 202, 204):
        log("HTTP", method=method, status=response.status_code)
    return response


def producer_id(token):
    # Reuse an accurate record, never overwrite a possibly shared one.
    existing = []
    for offset in range(0, 50001, 1000):
        status, body = allegro_get(token, PRODUCERS, {"limit": 1000, "offset": offset})
        if status != 200:
            return None
        page = body.get("responsibleProducers") or []
        existing.extend(page)
        if len(page) < 1000 or len(existing) >= int(body.get("totalCount") or 100000):
            break
    expected = PRODUCER["producerData"]
    for row in existing:
        data = row.get("producerData") or {}
        a, b = data.get("address") or {}, expected["address"]
        if (row.get("id") and norm(data.get("tradeName")) == norm(expected["tradeName"])
            and all(a.get(k) and norm(a.get(k)) == norm(b[k]) for k in b)
            and norm((data.get("contact") or {}).get("email")) == norm(expected["contact"]["email"])):
            return str(row["id"])
    if any(norm(row.get("name")) == norm(PRODUCER["name"]) for row in existing):
        log("PRODUCER_NAME_CONFLICT")
        return None
    response = request(token, "POST", PRODUCERS, PRODUCER)
    if response.status_code in (200, 201):
        return response.json().get("id")
    return None


def command_for(ids, producer):
    # Deterministic command ID: an uncertain network answer never creates a new batch for these IDs.
    command_id = uuid5(NAMESPACE_URL, "voltigo-3mk-v1:" + str(producer) + ":" + ",".join(sorted(ids)))
    return ("/sale/offer-modification-commands/" + str(command_id), {
        "modification": {"responsibleProducer": {"id": producer}},
        "offerCriteria": [{"type": "CONTAINS_OFFERS", "offers": [{"id": x} for x in ids]}],
    })


def record(conn, offer_id, state, expected=None):
    conn.execute("INSERT OR REPLACE INTO " + TABLE +
                 " (offer_id,state,producer_id) VALUES (?,?,?)", (offer_id, state, expected))


def verify_saved(token, conn, row, expected_producer):
    offer_id, sku = row["offer_id"], row["sku"]
    code, offer = allegro_get(token, "/sale/product-offers/" + offer_id)
    if code != 200:
        return False
    item = item_for(offer, sku, offer_id)
    if (not item or (item.get("responsibleProducer") or {}).get("id") != expected_producer
        or any(e.get("code") == MISSING for e in errors(offer))):
        return False
    if ((item.get("product") or {}).get("id") != row["product_id"]
        or offer_price(offer) != row["before_price"] or offer_stock(offer) != row["before_stock"]):
        finish(conn, offer_id, "offer_changed")
        log("OFFER_CHANGED", offer_id=offer_id)
        return True
    remaining = errors(offer)
    actual = decimal_value(((offer.get("sellingMode") or {}).get("price") or {}).get("amount"))
    cost = decimal_value(row["price"])
    wanted = decimal_value(simulated_price(cost)) if cost is not None and cost > 0 else None
    verified_stock = int(((offer.get("stock") or {}).get("available")) or 0)
    supplier_stock = decimal_value(row["quantity"])
    ready = (not remaining and isinstance(offer.get("validation"), dict) and actual is not None
             and actual == wanted and supplier_stock is not None and 0 < verified_stock <= supplier_stock)
    state = "ready" if ready else "draft"
    reason = "" if ready else ((remaining[0].get("userMessage") or remaining[0].get("code") or "Błąd walidacji")
                                if remaining else "Sprawdź cenę, stan lub walidację po naprawie")
    conn.execute("UPDATE allegro_queue SET status=?,reason=?,updated_at=datetime('now') "
                 "WHERE offer_id=? AND sku=? AND status='draft'", (state, reason, offer_id, sku))
    finish(conn, offer_id, "verified")
    log("VERIFIED", sku=sku, offer_id=offer_id, status=state)
    return True


def offer_price(offer):
    p = decimal_value(((offer.get("sellingMode") or {}).get("price") or {}).get("amount"))
    return None if p is None else format(p, ".2f")


def offer_stock(offer):
    q = (offer.get("stock") or {}).get("available")
    return q if isinstance(q, int) else None


def finish(c, oid, state):
    c.execute("UPDATE " + TABLE + " SET state=? WHERE offer_id=?", (state, oid))
    c.commit()


def attempt(token, c, oid, path, body):
    c.execute("UPDATE " + TABLE + " SET attempts=attempts+1,tried_at=? WHERE offer_id=?",
              (int(time.time()), oid))
    c.commit()
    try:
        res = request(token, "PUT", path, body)
    except requests.RequestException:
        log("UNCERTAIN_SEND", offer_id=oid)
        return
    if res.status_code in (200, 201, 202, 204, 409):
        c.execute("UPDATE " + TABLE + " SET accepted=1 WHERE offer_id=?", (oid,))
        c.commit()
        log("SUBMITTED", offer_id=oid)
    elif 400 <= res.status_code < 500 and res.status_code not in (408, 425, 429):
        finish(c, oid, "api_rejected")
        log("API_REJECTED", offer_id=oid, http=res.status_code)


def submit_new(token, c, row, producer):
    oid = row["offer_id"]
    path, body = command_for([oid], producer)
    c.execute("INSERT INTO " + TABLE + " (offer_id,state,producer_id,command_path,"
              "product_id,before_price,before_stock) VALUES (?,'submitted',?,?,?,?,?)",
              (oid,producer,path,row["product_id"],row["before_price"],row["before_stock"]))
    c.commit()
    attempt(token, c, oid, path, body)


def reconcile(token, c, row):
    oid, path = row["offer_id"], row["command_path"]
    code, info = allegro_get(token, path)
    if code == 200 and info.get("completedAt"):
        code_tasks, data = allegro_get(token, path + "/tasks")
        if code_tasks != 200:
            return
        task = next((t for t in (data.get("tasks") or []) if str((t.get("offer") or {}).get("id")) == oid), {})
        status = task.get("status")
        if status == "SUCCESS":
            if not verify_saved(token, c, row, row["producer_id"]) and time.time() - row["tried_at"] >= 1200:
                finish(c, oid, "readback_unconfirmed")
                log("READBACK_UNCONFIRMED", offer_id=oid)
        elif status in ("ERROR", "FAIL", "FAILED", "FAILURE"):
            finish(c, oid, "task_failed")
            log("TASK_FAILED", offer_id=oid)
        elif time.time() - row["tried_at"] >= 1200:
            finish(c, oid, "task_status_unconfirmed")
            log("TASK_STATUS_UNCONFIRMED", offer_id=oid)
        return
    if code == 200 and time.time() - row["tried_at"] >= 3600:
        finish(c, oid, "task_still_running")
        log("TASK_STILL_RUNNING", offer_id=oid)
        return
    if code != 404 or time.time() - row["tried_at"] < 180:
        return
    if row["accepted"]:
        if time.time() - row["tried_at"] >= 1200:
            finish(c, oid, "accepted_command_missing")
            log("ACCEPTED_COMMAND_MISSING", offer_id=oid)
        return
    path_check, body = command_for([oid], row["producer_id"])
    code, offer = allegro_get(token, "/sale/product-offers/" + oid)
    if code != 200:
        return
    if (path_check != path or offer_price(offer) != row["before_price"]
        or offer_stock(offer) != row["before_stock"]
        or not verified_candidate(offer, row["product_id"], row["sku"], oid)):
        finish(c, oid, "offer_changed")
        return
    if row["attempts"] >= 3:
        finish(c, oid, "submission_unconfirmed")
        log("SUBMISSION_UNCONFIRMED", offer_id=oid)
        return
    attempt(token, c, oid, path, body)


def _run_repair_writes(valid_token, lookup, decode):
    time.sleep(20)
    log("START", scope="3mk inactive drafts with missing producer")
    producer = None
    while True:
        try:
            token = valid_token()
            if token:
                with db() as c:
                    c.execute("CREATE TABLE IF NOT EXISTS " + TABLE +
                              " (offer_id TEXT PRIMARY KEY, state TEXT NOT NULL, producer_id TEXT, "
                              "command_path TEXT, attempts INTEGER DEFAULT 0, tried_at INTEGER DEFAULT 0, "
                              "accepted INTEGER DEFAULT 0, product_id TEXT, before_price TEXT, before_stock INTEGER)")
                    c.commit()
                    rows = c.execute(
                        "SELECT q.offer_id,q.sku,p.ean,p.name,p.price,p.quantity,p.payload "
                        "FROM allegro_queue q JOIN products p ON p.sku=q.sku "
                        "WHERE q.status='draft' AND length(q.offer_id)>0 "
                        "AND q.reason LIKE 'Producent odpowiedzialny jest obowi%' "
                        "AND instr(lower(p.name), '3mk') > 0 "
                        "AND CAST(REPLACE(p.quantity,',','.') AS REAL)>=1 "
                        "AND NOT EXISTS (SELECT 1 FROM " + TABLE + " j WHERE j.offer_id=q.offer_id) "
                        "GROUP BY q.offer_id HAVING COUNT(*)=1 ORDER BY p.ordinal LIMIT 24").fetchall()
                    log("SCAN", candidates=len(rows))
                    batch = []
                    for raw in rows:
                        row = dict(raw)
                        oid, sku = row["offer_id"], row["sku"]
                        details = decode(row)
                        if (str(details.get("manufacturer_name") or "").strip().casefold() != "3mk"
                            or not valid_gtin(row["ean"])):
                            record(c, oid, "unverified_source")
                            c.commit()
                            continue
                        status, offer = allegro_get(token, "/sale/product-offers/" + oid)
                        if status == 404:
                            record(c, oid, "missing")
                            c.commit()
                            continue
                        if status != 200:
                            break
                        item = item_for(offer, sku, oid)
                        if not item or not any(e.get("code") == MISSING for e in errors(offer)):
                            record(c, oid, "different_offer_or_error")
                            c.commit()
                            continue
                        matched, _ = lookup(token, row["ean"], row["name"],
                                            str(details.get("mpn") or "").strip(), "3mk")
                        if (verified_candidate(offer, matched, sku, oid)
                            and offer_price(offer) is not None and offer_stock(offer) is not None):
                            row.update(product_id=matched, before_price=offer_price(offer), before_stock=offer_stock(offer))
                            batch.append(row)
                        else:
                            record(c, oid, "identity_or_producer_not_verified")
                            c.commit()
                        time.sleep(1)
                        if len(batch) >= 8:
                            break
                    if batch:
                        producer = producer or producer_id(token)
                        if producer:
                            for row in batch:
                                submit_new(token, c, row, producer)
                                time.sleep(1)
                    pending = c.execute(
                        "SELECT q.offer_id,q.sku,p.price,p.quantity,j.producer_id,j.command_path,"
                        "j.attempts,j.tried_at,j.accepted,j.product_id,j.before_price,j.before_stock FROM " + TABLE +
                        " j JOIN allegro_queue q ON q.offer_id=j.offer_id "
                        "JOIN products p ON p.sku=q.sku WHERE j.state='submitted' "
                        "GROUP BY q.offer_id ORDER BY j.tried_at LIMIT 24").fetchall()
                    for row in pending:
                        reconcile(token, c, row)
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            log("RETRY_READ", error=type(exc).__name__)
        except Exception as exc:
            log("STOPPED", error=type(exc).__name__)
            return
        time.sleep(180)


def probe_repair_readback(token, c):
    """Read a small sample of previously submitted commands without changing offers or SQLite."""
    rows = c.execute(
        "SELECT j.offer_id,j.command_path,j.producer_id,j.product_id,"
        "j.before_price,j.before_stock,q.sku "
        "FROM " + TABLE + " j JOIN allegro_queue q ON q.offer_id=j.offer_id "
        "WHERE j.state='readback_unconfirmed' AND j.accepted=1 "
        "GROUP BY j.offer_id HAVING COUNT(*)=1 ORDER BY j.tried_at LIMIT 8").fetchall()
    log("PROBE_START", samples=len(rows), writes_paused=True)
    for row in rows:
        try:
            oid, path, producer = row["offer_id"], row["command_path"], row["producer_id"]
            ac, command = allegro_get(token, path)
            tc, td = allegro_get(token, path + "/tasks") if ac == 200 and command.get("completedAt") else (0, {})
            task = next((t for t in (td.get("tasks") or []) if str((t.get("offer") or {}).get("id")) == oid), {})
            oc, offer = allegro_get(token, "/sale/product-offers/" + oid)
            if oc == 200:
                productset = offer.get("productSet") or []
                first = productset[0] if len(productset) == 1 else {}
                actual = (first.get("responsibleProducer") or {}).get("id")
                validation = [str(x.get("code") or "") for x in errors(offer) if isinstance(x, dict)]
                details = {"inactive": (offer.get("publication") or {}).get("status") == "INACTIVE",
                           "same_offer": str(offer.get("id")) == oid and (offer.get("external") or {}).get("id") == row["sku"],
                           "same_product": (first.get("product") or {}).get("id") == row["product_id"],
                           "single_item": len(productset) == 1, "producer_present": bool(actual),
                           "producer_matches": bool(actual and actual == producer),
                           "missing_producer_error": MISSING in validation,
                           "other_validation_errors": sum(x != MISSING for x in validation),
                           "same_price": offer_price(offer) == row["before_price"],
                           "same_stock": offer_stock(offer) == row["before_stock"]}
            else:
                details = {}
            task_state = task.get("status")
            log("PROBE_RESULT", offer_id=oid, command_http=ac, command_complete=bool(command.get("completedAt")),
                tasks_http=tc, task_state=task_state if task_state in ("SUCCESS","ERROR","FAILED","FAIL","FAILURE") else "other",
                task_field_matches=task.get("field") in ("responsibleProducer","productSet[0].responsibleProducer"),
                offer_http=oc, **details)
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            log("PROBE_READ_ERROR", error=type(exc).__name__)
        time.sleep(0.5)
    log("PROBE_DONE", samples=len(rows))


def run_repair(valid_token, lookup, decode):
    # Pause new writes while diagnosing the confirmed readback mismatch.
    time.sleep(15)
    try:
        token = valid_token()
        if not token:
            log("PROBE_NO_TOKEN")
            return
        with db() as c:
            c.execute("PRAGMA query_only=ON")
            probe_repair_readback(token, c)
    except Exception as exc:
        log("PROBE_STOPPED", error=type(exc).__name__)
