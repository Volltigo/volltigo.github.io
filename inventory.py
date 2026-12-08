"""Synchronize stock and minimum safe price of Voltigo-owned ACTIVE offers."""
import os
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
import requests

from catalog import db, meta, setmeta
from saleplan import API, ACCEPT, decimal_value, stock_value, simulated_price, allegro_get

RUN = os.getenv("VOLTIGO_INVENTORY_SYNC", "1") == "1"
INTERVAL_SEC = max(300, int(os.getenv("VOLTIGO_INVENTORY_SYNC_SECONDS", "1200")))


def sync_once(valid_token):
    token = valid_token()
    if not token:
        print("VOLTIGO_INVENTORY: NO_TOKEN", flush=True)
        return
    with db() as c:
        last_success = meta(c, "last_success", "")
        rows = c.execute(
            """SELECT q.sku,q.offer_id,p.quantity,p.price AS cost_net
            FROM allegro_queue q JOIN products p ON p.sku=q.sku
            WHERE q.status='active' AND q.offer_id IS NOT NULL""").fetchall()
    if not last_success:
        print("VOLTIGO_INVENTORY: NO_CATALOG", flush=True)
        return
    try:
        feed_age = time.time() - datetime.fromisoformat(last_success).timestamp()
    except ValueError:
        return
    if feed_age > 8 * 3600:
        print("VOLTIGO_INVENTORY: STALE_CATALOG", flush=True)
        return
    updates = 0
    for row in rows:
        try:
            code, offer = allegro_get(token, "/sale/product-offers/" + row["offer_id"])
            if code != 200:
                continue
            if (offer.get("publication") or {}).get("status") != "ACTIVE":
                continue
            target_stock = min(10, max(0, stock_value(row["quantity"]) - 1))
            old_stock = int((offer.get("stock") or {}).get("available") or 0)
            target_price = simulated_price(decimal_value(row["cost_net"]))
            old_price = str(((offer.get("sellingMode") or {}).get("price") or {}).get("amount") or "")
            patch = {}
            if target_stock != old_stock:
                patch["stock"] = {"available": target_stock}
            if target_stock and target_price and decimal_value(old_price) and Decimal(target_price) > Decimal(old_price):
                patch["sellingMode"] = {"price": {"amount": target_price, "currency": "PLN"}}
            if not patch:
                continue
            res = requests.patch(API + "/sale/product-offers/" + row["offer_id"],
                json=patch, headers={"Authorization": f"Bearer {token}",
                                    "Accept": ACCEPT, "Content-Type": ACCEPT}, timeout=25)
            if res.status_code in (200, 202):
                updates += 1
                print("VOLTIGO_INVENTORY: UPDATED",
                      {"sku": row["sku"], "offer": row["offer_id"], "stock": target_stock,
                       "price_changed": "sellingMode" in patch}, flush=True)
            elif res.status_code == 429:
                break
        except (requests.RequestException, ValueError, TypeError):
            continue
        time.sleep(2)
    with db() as c:
        setmeta(c, "inventory_last_check", datetime.now(timezone.utc).isoformat())
        setmeta(c, "inventory_last_updates", str(updates))
        c.commit()


def schedule(valid_token):
    time.sleep(30)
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
