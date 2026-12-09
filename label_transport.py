"""Opt-in label transport for Voltigo. Importing this module has no side effects."""
import os
from uuid import UUID

from shipping_labels import MAX_PDF_BYTES, allegro_label_payload, dry_run_order

ALLEGRO = "https://api.allegro.pl"
JSON_MEDIA = "application/vnd.allegro.public.v1+json"
HOMESCREEN_ORDER = "https://presta-b2b.homescreen.pl/api_order_create.php"


class LabelError(RuntimeError):
    """Do not include the order payload, credentials, or remote response in errors."""


def _response_json(response):
    try:
        value = response.json()
    except ValueError as exc:
        raise LabelError("Odpowiedź API nie jest poprawnym JSON-em") from exc
    if not isinstance(value, dict):
        raise LabelError("Niepoprawna odpowiedź API")
    return value


def fetch_allegro_label(session, token, shipment_id):
    """Fetch one PDF for an existing, already verified shipment; never create one."""
    if not token:
        raise LabelError("Brak autoryzacji Allegro")
    data = allegro_label_payload(str(UUID(str(shipment_id))), page_size="A6")
    with session.post(ALLEGRO + "/shipment-management/label", json=data,
                      headers={"Authorization": "Bearer " + token,
                               "Accept": "application/octet-stream",
                               "Content-Type": JSON_MEDIA},
                      allow_redirects=False, stream=True, timeout=(10, 25)) as answer:
        if answer.status_code != 200:
            raise LabelError("Etykieta Allegro: HTTP " + str(answer.status_code))
        if answer.headers.get("Content-Type", "").split(";")[0] not in (
            "application/pdf", "application/octet-stream",
        ):
            raise LabelError("Allegro nie zwróciło PDF")
        data = bytearray()
        for chunk in answer.iter_content(chunk_size=65536):
            if len(data) + len(chunk) > MAX_PDF_BYTES:
                raise LabelError("Etykieta jest za duża")
            data.extend(chunk)
    pdf = bytes(data)
    if not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
        raise LabelError("Allegro nie zwróciło kompletnego PDF")
    return pdf


def validate_supplier_label(session, key, order, pdf):
    """HomeScreen validate_only is unconditional; no supplier order is created."""
    if not key:
        raise LabelError("Brak klucza HomeScreen")
    body = dry_run_order(order, pdf, filename="etykieta-voltigo.pdf")
    with session.post(HOMESCREEN_ORDER, json=body,
                      headers={"X-API-Key": key, "Content-Type": "application/json",
                               "Accept": "application/json"},
                      allow_redirects=False, timeout=(10, 25)) as answer:
        if answer.status_code != 200:
            raise LabelError("Walidacja HomeScreen: HTTP " + str(answer.status_code))
        report = _response_json(answer)
    label = report.get("shipping_label")
    if (report.get("valid") is not True or not isinstance(label, dict)
            or label.get("valid") is not True or label.get("attached") is not False):
        raise LabelError("HomeScreen nie potwierdził testu PDF i zamówienia")
    return report


def preview_linked_shipment(session, token, key, checkout_id, shipment_id, order):
    """Only operator-supplied verified IDs; no creation, payment, pickup or publish."""
    if os.getenv("VOLTIGO_LABEL_PREVIEW", "0") != "1":
        raise LabelError("Podgląd etykiet nie został włączony")
    checkout = str(UUID(str(checkout_id)))
    shipment = str(UUID(str(shipment_id)))
    with session.get(ALLEGRO + "/order/checkout-forms/" + checkout + "/shipments",
                     headers={"Authorization": "Bearer " + token, "Accept": JSON_MEDIA},
                     allow_redirects=False, timeout=(10, 20)) as answer:
        if answer.status_code != 200:
            raise LabelError("Powiązanie Allegro: HTTP " + str(answer.status_code))
        entries = _response_json(answer).get("shipments")
    if not isinstance(entries, list):
        raise LabelError("Nie zweryfikowano listy przewozowej zamówienia")
    with session.get(ALLEGRO + "/shipment-management/shipments/" + shipment,
                     headers={"Authorization": "Bearer " + token, "Accept": JSON_MEDIA},
                     allow_redirects=False, timeout=(10, 20)) as answer:
        if answer.status_code != 200:
            raise LabelError("Szczegóły przesyłki Allegro: HTTP " + str(answer.status_code))
        detail = _response_json(answer)
    packages = detail.get("packages")
    expected = {p["waybill"] for p in (packages or []) if isinstance(p, dict) and p.get("waybill")}
    linked = {p["waybill"] for p in entries if isinstance(p, dict) and p.get("waybill")}
    if detail.get("id") != shipment or len(packages or []) != 1 or len(expected) != 1 or not expected <= linked:
        raise LabelError("Nie potwierdzono przypisania pojedynczej paczki do zamówienia")
    return validate_supplier_label(session, key, order, fetch_allegro_label(session, token, shipment))
