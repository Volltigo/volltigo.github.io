"""Streaming HomeScreen XML reader for the full supplier feed.

This parser accepts common product/item/offer record wrappers, preserves nested
data in flattened fields, and never loads the entire XML document into RAM.
A supplier-specific field-map must still be validated against a real feed.
"""
import xml.etree.ElementTree as ET

RECORD_TAGS = {"product", "item", "offer", "towar", "article"}


def local_name(tag):
    return str(tag).rsplit("}", 1)[-1].casefold()


def flatten(node, prefix, output):
    tag = local_name(node.tag)
    key = prefix + "_" + tag if prefix else tag
    for attr, value in node.attrib.items():
        output[key + "_" + local_name(attr)] = str(value).strip()
    children = list(node)
    if children:
        for child in children:
            flatten(child, key, output)
        if tag in {"images", "photos", "gallery"}:
            values = []
            for child in node.iter():
                if child is node:
                    continue
                value = (child.text or "").strip() or child.get("url", "").strip()
                if value.startswith(("https://", "http://")):
                    values.append(value)
            if values:
                output[tag] = "|".join(dict.fromkeys(values))
    else:
        value = (node.text or "").strip()
        if value:
            output[key] = value


def xml_rows(stream):
    """Yield flattened records and remove parsed elements to bound memory use."""
    stack = []
    count = 0
    try:
        for event, element in ET.iterparse(stream, events=("start", "end")):
            if event == "start":
                stack.append(element)
                continue
            if local_name(element.tag) in RECORD_TAGS and len(stack) >= 2:
                record = {local_name(k): str(v).strip() for k, v in element.attrib.items()}
                for child in element:
                    flatten(child, "", record)
                if record:
                    count += 1
                    yield record
                stack[-2].remove(element)
                element.clear()
            stack.pop()
    except ET.ParseError as exc:
        raise ValueError("Invalid HomeScreen XML: " + str(exc)) from exc
    if count == 0:
        raise ValueError(
            "No XML product records found: check supplier schema and feed choice"
        )
