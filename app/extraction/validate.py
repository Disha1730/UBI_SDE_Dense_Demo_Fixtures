"""Number parsing and arithmetic checks. Reports mismatches; never corrects a value."""
import re
from decimal import Decimal, InvalidOperation

TOLERANCE = Decimal("1.00")


def parse_number(raw) -> Decimal | None:
    """None means missing or unreadable, which is distinct from zero."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    negative = text.startswith("(") and text.endswith(")")
    text = re.sub(r"(?i)\b(inr|usd|eur|gbp|rs\.?)|[₹$€£,\s()%]", "", text)
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return -value if negative else value


def _off(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) > TOLERANCE


def _warning(code, message, **extra):
    return {"code": code, "message": message, **extra}


def check_invoice(data: dict) -> list[dict]:
    warnings = []
    items = data.get("line_items") or []
    amounts = []
    for index, item in enumerate(items, 1):
        qty, price, amount = (parse_number(item.get(k)) for k in ("quantity", "unit_price", "amount"))
        if amount is not None:
            amounts.append(amount)
        if None not in (qty, price, amount) and _off(abs(qty * price), abs(amount)):
            warnings.append(_warning(
                "row_mismatch", f"Row {index}: quantity x unit price is {qty * price:.2f} but amount shows {amount:.2f}",
                source=item.get("source")))

    fields = data.get("fields") or {}
    value = {k: parse_number((fields.get(k) or {}).get("value"))
             for k in ("subtotal", "tax_total", "other_charges", "total")}
    complete = items and len(amounts) == len(items)
    if items and not complete:
        warnings.append(_warning("missing_amounts",
                                 f"{len(items) - len(amounts)} row(s) have no readable amount; row sum not checked"))
    rows_sum = sum(amounts, Decimal(0)) if complete else None
    source = (fields.get("total") or {}).get("source")

    if rows_sum is not None and value["subtotal"] is not None and _off(rows_sum, value["subtotal"]):
        warnings.append(_warning(
            "subtotal_mismatch", f"Extracted rows sum to {rows_sum:.2f} but the displayed subtotal is {value['subtotal']:.2f}",
            source=(fields.get("subtotal") or {}).get("source")))
    base = value["subtotal"] if value["subtotal"] is not None else rows_sum
    if base is not None and value["total"] is not None:
        expected = base + (value["tax_total"] or 0) + (value["other_charges"] or 0)
        if _off(expected, value["total"]):
            warnings.append(_warning(
                "total_mismatch",
                f"Subtotal {base:.2f} + tax {value['tax_total'] or 0:.2f} + other charges "
                f"{value['other_charges'] or 0:.2f} = {expected:.2f}, but the displayed total is {value['total']:.2f}",
                source=source))
    if rows_sum is not None and value["subtotal"] is not None and value["total"] is not None \
            and not _off(value["total"], value["subtotal"]) and value["tax_total"]:
        warnings.append(_warning("total_excludes_tax", "Displayed total equals the subtotal although tax is shown", source=source))
    return warnings


def check_page_subtotals(pages: dict[int, list[dict]], items: list[dict]) -> list[dict]:
    """A 'page subtotal' covers only that page's rows; compare them page by page."""
    warnings = []
    for page_no, lines in pages.items():
        for line in lines:
            match = re.search(r"(?i)page sub-?total[^0-9-]*(-?[\d,]+(?:\.\d+)?)", line["text"])
            if not match:
                continue
            shown = parse_number(match.group(1))
            amounts = [parse_number(i.get("amount")) for i in items if i["source"]["page"] == page_no]
            if shown is not None and amounts and None not in amounts and _off(sum(amounts), shown):
                warnings.append(_warning(
                    "page_subtotal_mismatch",
                    f"Page {page_no}: rows sum to {sum(amounts):.2f} but the page subtotal shows {shown:.2f}",
                    source={"page": page_no, "bbox": line["bbox"], "anchor": line["text"][:120]}))
    return warnings


def check_register(rows: list[dict]) -> list[dict]:
    warnings = []
    for row in rows:
        taxable, tax, gross = (parse_number(row["values"].get(k)) for k in ("taxable", "tax", "gross"))
        if None not in (taxable, tax, gross) and _off(taxable + tax, gross):
            warnings.append(_warning(
                "register_row_mismatch", f"Register row: taxable {taxable} + tax {tax} != gross {gross}",
                source=row["source"]))
    return warnings
