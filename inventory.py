"""Audited pricing and inventory of Voltigo-owned Allegro offers.

Old offers must not keep selling at unknown or outdated prices. Pause
their stock first, then restore it only after a fresh supplier feed and
an actual Allegro fee preview show no loss at the fixed listing price.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone
import requests

from catalog import db, meta, setmeta
from saleplan import API, ACCEPT, decimal_value, stock_value, allegro_get
from pricing import initial_price, pricing_ready, profit_margin

RUN = os.getenv("VOLTIGO_INVENTORY_SYNC", "1") == "1"
INTERVAL_SEC = max(300, int(os.getenv("VOLTIGO_INVENTORY_SYNC_SECONDS", "1200")))


def patch_offer(token, offer_id, changes):
    r = requests.patch(
        API + "/sale/product-offers/" + str(offer_id),
        json=changes,
        headers={"Authorization": f"Bearer {token}", "Accept": ACCEPT,
                 "Content-Type": ACCEPT}, timeout=30
    )
    if r.status_code == 429 or r.status_code >= 500:
        raise requests.RequestException("Allegro PATCH temporary HTTP " + str(r.status_code))
    return r.status_code in (200, 202)


def validated_offer(token, offer_id, original, net_cost):
    """Set the fixed price in either direction; never raise it to recover fees."""
    from autopublish import request_fee
    desired = initial_price(net_cost)
    before = ((original.get("sellingMode") or {}).get("price") or {})
    category = (original.get("category") or {}).get("id")
    if decimal_value(before.get("amount")) is None or not category or before.get("currency") != "PLN":
        return False, "price/category/currency missing or invalid"
    fees, error = request_fee(token, category, str(desired), original)
    if error or fees is None:
        return False, "fee preview unavailable: " + str(error)
    _, profit = profit_margin(desired, net_cost, fees)
    if profit < 0:
        return False, "loss at the configured fixed price"
    if decimal_value(before.get("amount")) == desired:
        return True, "fixed price PLN " + str(desired)
    if not patch_offer(token, offer_id, {
        "sellingMode": {"price": {"amount": str(desired), "currency": "PLN"}}
    }):
        return False, "Allegro rejected repricing"
    time.sleep(2)
    code, offer = allegro_get(token, "/sale/product-offers/" + str(offer_id))
    confirmed = ((offer.get("sellingMode") or {}).get("price") or {})
    if (code != 200 or decimal_value(confirmed.get("amount")) != desired
            or confirmed.get("currency") != "PLN"
            or (offer.get("category") or {}).get("id") != category
            or (offer.get("publication") or {}).get("status") != "ACTIVE"):
        return False, "new price not confirmed"
    return True, "fixed price PLN " + str(desired)


def sync_once(valid_token):
    token = valid_token()
    if not token:
        print("VOLTIGO_INVENTORY: NO_TOKEN", flush=True)
        return
    with db() as c:
        last_success = meta(c, "last_success", "")
        rows = c.execute(
            """SELECT q.sku,q.offer_id,p.quantity,p.price AS cost_net
               FROM allegro_queue q LEFT JOIN products p ON p.sku=q.sku
               WHERE q.status IN ('active','activating') AND q.offer_id IS NOT NULL
                 AND q.offer_id!=''"""
        ).fetchall()

    fresh = False
    if last_success:
        try:
            age = time.time() - datetime.fromisoformat(last_success).timestamp()
            fresh = -300 <= age <= 8 * 3600
        except ValueError:
            pass
    configured, reason = pricing_ready()
    if not configured:
        print("VOLTIGO_INVENTORY: PRICE_NOT_READY " + reason, flush=True)
    if not fresh:
        print("VOLTIGO_INVENTORY: STALE_OR_MISSING_CATALOG", flush=True)

    paused = 0
    restored = 0
    repriced = 0
    failures = 0
    for row in rows:
        try:
            offer_id = row["offer_id"]
            code, offer = allegro_get(token, "/sale/product-offers/" + str(offer_id))
            if code == 429:
                break
            if code != 200:
                failures += 1
                continue
            publication = (offer.get("publication") or {}).get("status")
            if publication == "ENDED":
                with db() as c:
                    c.execute("UPDATE allegro_queue SET status='ended',reason='Allegro potwierdziło zakończenie' "
                              "WHERE sku=? AND offer_id=? AND status IN ('active','activating')",
                              (row["sku"], offer_id))
                    c.commit()
                continue
            if publication != "ACTIVE":
                continue

            # Do not set valid offers to zero as an intermediate step:
            # Allegro can end an offer when its available stock becomes zero.
            old_stock = int((offer.get("stock") or {}).get("available") or 0)
            cost = decimal_value(row["cost_net"])
            quantity = stock_value(row["quantity"])
            if not (configured and fresh and cost and quantity > 0):
                if old_stock > 0:
                    if patch_offer(token, offer_id, {"stock": {"available": 0}}):
                        paused += 1
                    else:
                        failures += 1
                continue
            old_price = decimal_value(((offer.get("sellingMode") or {}).get("price") or {}).get("amount"))
            ok, detail = validated_offer(token, offer_id, offer, cost)
            if not ok:
                if old_stock > 0:
                    if patch_offer(token, offer_id, {"stock": {"available": 0}}):
                        paused += 1
                    else:
                        failures += 1
                print("VOLTIGO_INVENTORY: HOLD",
                      json.dumps({"sku": row["sku"], "reason": detail}, ensure_ascii=False),
                      flush=True)
                failures += 1
                continue
            new_code, verified_offer = allegro_get(token, "/sale/product-offers/" + str(offer_id))
            if new_code != 200:
                failures += 1
                continue
            new_price = decimal_value(((verified_offer.get("sellingMode") or {}).get("price") or {}).get("amount"))
            latest = ((verified_offer.get("sellingMode") or {}).get("price") or {})
            if latest.get("currency") != "PLN" or new_price != initial_price(cost):
                failures += 1
                continue
            if old_price is not None and new_price != old_price:
                repriced += 1
            verified_stock = int((verified_offer.get("stock") or {}).get("available") or 0)
            if verified_stock == min(10, quantity):
                continue
            if patch_offer(token, offer_id, {"stock": {"available": min(10, quantity)}}):
                restored += 1
                print("VOLTIGO_INVENTORY: AUDITED",
                      json.dumps({"sku": row["sku"], "offer": offer_id,
                                  "stock": min(10, quantity), "price": str(new_price),
                                  "status": detail}, ensure_ascii=False), flush=True)
            else:
                failures += 1
        except (requests.RequestException, ValueError, TypeError, ArithmeticError) as exc:
            failures += 1
            print("VOLTIGO_INVENTORY: SAFE_HOLD",
                  json.dumps({"sku": row["sku"], "reason": str(exc)[:120]},
                             ensure_ascii=False), flush=True)
        time.sleep(1)

    with db() as c:
        setmeta(c, "inventory_last_check", datetime.now(timezone.utc).isoformat())
        setmeta(c, "inventory_last_updates", str(paused + restored + repriced))
        c.commit()
    print("VOLTIGO_INVENTORY: SUMMARY",
          json.dumps({"known_offers": len(rows), "paused": paused,
                      "repriced": repriced, "restored": restored,
                      "unresolved": failures, "pricing_ready": configured,
                      "feed_fresh": fresh}), flush=True)


def schedule(valid_token):
    time.sleep(15)
    while True:
        try:
            sync_once(valid_token)
        except Exception as exc:
            print("VOLTIGO_INVENTORY: RETRY", str(exc)[:150], flush=True)
        time.sleep(INTERVAL_SEC)


def register_inventory(valid_token):
    if RUN:
        threading.Thread(target=schedule, args=(valid_token,),
                         daemon=True, name="voltigo-inventory-synchronizer").start()
