"""Voltigo label payload helpers (no I/O or live order submission)."""
import base64
import re
import uuid
from copy import deepcopy

MAX_PDF_BYTES = 4 * 1024 * 1024
NAMESPACE = uuid.UUID("826fc77f-0657-4aeb-a4f5-c06ae7d106b5")


def command_id(seller_id, order_id):
    if not isinstance(seller_id, str) or not re.fullmatch(r"[1-9][0-9]*", seller_id):
        raise ValueError("Invalid Allegro seller ID")
    return str(uuid.uuid5(NAMESPACE, seller_id + ":" + str(uuid.UUID(order_id))))


def allegro_label_payload(shipment_id, *, page_size="A6"):
    if page_size not in {"A4", "A6"}:
        raise ValueError("Unsupported label page")
    return {"shipmentIds": [str(uuid.UUID(shipment_id))], "pageSize": page_size}


def supplier_label(pdf, *, filename="label.pdf"):
    if (type(pdf) is not bytes or not 16 <= len(pdf) <= MAX_PDF_BYTES
            or not re.match(rb"%PDF-[12]\.\d(?:\r|\n)", pdf)
            or not pdf.rstrip().endswith(b"%%EOF")):
        raise ValueError("A PDF label under 4 MiB is required")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,194}\.pdf", filename):
        raise ValueError("Invalid PDF filename")
    return {"filename": filename, "content_base64": base64.b64encode(pdf).decode("ascii")}


def dry_run_order(base, pdf, *, filename="label.pdf"):
    if set(base) - {"products", "shipping_address", "invoice_address", "validate_only"}:
        raise ValueError("Unexpected HomeScreen order field")
    if not isinstance(base.get("products"), list) or not 1 <= len(base["products"]) <= 100:
        raise ValueError("One to 100 products required")
    address = base.get("shipping_address")
    if not isinstance(address, dict) or not all(
        isinstance(address.get(k), str) and address[k].strip()
        for k in ("firstname", "lastname", "address1", "postcode", "city", "country")
    ):
        raise ValueError("Incomplete shipping address")
    result = deepcopy(base)
    result["validate_only"] = True
    result["shipping_label"] = supplier_label(pdf, filename=filename)
    return result


def supplier_label_attach_payload(order_reference, pdf, *, filename="label.pdf"):
    if not isinstance(order_reference, str) or not re.fullmatch(r"[A-Z0-9]{9}", order_reference):
        raise ValueError("Invalid HomeScreen order reference")
    return {"order_reference": order_reference, **supplier_label(pdf, filename=filename)}


def require_method(delivery_method_id, account_methods):
    details = account_methods.get(str(uuid.UUID(delivery_method_id)))
    if not isinstance(details, dict) or details.get("supplier_accepts_allegro_pdf") is not True:
        raise ValueError("Delivery method not verified with supplier")
    return deepcopy(details)
