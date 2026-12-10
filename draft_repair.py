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
TABLE = "voltigo_3mk_repairs_v1"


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
    record(conn, offer_id, "verified")
    conn.commit()
    log("VERIFIED", sku=sku, offer_id=offer_id, status=state)
    return True


def run_repair(valid_token, lookup, decode):
    time.sleep(20)
    log("START", scope="3mk inactive drafts with missing producer")
    producer = None
    while True:
        try:
            token = valid_token()
            if token:
                with db() as c:
                    c.execute("CREATE TABLE IF NOT EXISTS " + TABLE +
                              " (offer_id TEXT PRIMARY KEY, state TEXT NOT NULL, producer_id TEXT)")
                    c.commit()
                    rows = c.execute(
                        "SELECT q.offer_id,q.sku,p.ean,p.name,p.price,p.quantity,p.payload "
                        "FROM allegro_queue q JOIN products p ON p.sku=q.sku "
                        "WHERE q.status='draft' AND length(q.offer_id)>0 "
                        "AND q.reason LIKE 'Producent odpowiedzialny jest obowi%' "
                        "AND lower(p.name) LIKE '3mk %' "
                        "AND CAST(REPLACE(p.quantity,',','.') AS REAL)>=1 "
                        "AND NOT EXISTS (SELECT 1 FROM " + TABLE + " j WHERE j.offer_id=q.offer_id) "
                        "GROUP BY q.offer_id HAVING COUNT(*)=1 ORDER BY p.ordinal LIMIT 24").fetchall()
                    log("SCAN", candidates=len(rows))
                    batch = []
                    for raw in rows:
                        row = dict(raw)
                        oid, sku = row["offer_id"], row["sku"]
                        details = decode(row)
                        if (str(details.get("manufacturer_name") or "").casefold() != "3mk"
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
                        if verified_candidate(offer, matched, sku, oid):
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
                            ids = [row["offer_id"] for row in batch]
                            path, body = command_for(ids, producer)
                            # Re-read by deterministic ID on ambiguous result; no blind re-send.
                            for oid in ids:
                                record(c, oid, "submitted", producer)
                            c.commit()
                            response = request(token, "PUT", path, body)
                            if response.status_code in (200, 201, 202, 204, 409):
                                log("SUBMITTED", count=len(batch))
                            if response.status_code not in (200, 201, 202, 204, 409):
                                if 400 <= response.status_code < 500 and response.status_code not in (408, 429):
                                    for oid in ids:
                                        record(c, oid, "api_rejected")
                                    c.commit()
                                time.sleep(300)
                                continue
                            for pause in (3, 10, 25):
                                if not batch:
                                    break
                                time.sleep(pause)
                                batch = [r for r in batch if not verify_saved(token,c,r,producer)]
                            if batch:
                                log("NOT_YET_VERIFIED", count=len(batch))
                    pending = c.execute(
                        "SELECT q.offer_id,q.sku,p.price,p.quantity,j.producer_id FROM " + TABLE +
                        " j JOIN allegro_queue q ON q.offer_id=j.offer_id "
                        "JOIN products p ON p.sku=q.sku WHERE j.state='submitted' "
                        "GROUP BY q.offer_id LIMIT 16").fetchall()
                    for row in pending:
                        if row["producer_id"]:
                            verify_saved(token,c,row,row["producer_id"])
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            log("RETRY_READ", error=type(exc).__name__)
        except Exception as exc:
            log("STOPPED", error=type(exc).__name__)
            return
        time.sleep(180)
