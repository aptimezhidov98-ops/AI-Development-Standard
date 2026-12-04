import math


def parse_records(text):
    records = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        fields = raw_line.split(",")
        if len(fields) != 3:
            raise ValueError(f"invalid record at line {line_number}")
        name, raw_quantity, raw_price = fields
        try:
            quantity = float(raw_quantity)
            unit_price = float(raw_price)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid numeric value at line {line_number}") from exc
        if not math.isfinite(quantity) or not math.isfinite(unit_price):
            raise ValueError(f"non-finite numeric value at line {line_number}")
        if quantity < 0 or unit_price < 0:
            raise ValueError(f"negative values are not allowed at line {line_number}")
        records.append({
            "name": name,
            "quantity": quantity,
            "unit_price": unit_price,
        })
    return records


def summarize(records):
    return {
        "count": len(records),
        "total": sum(item["quantity"] * item["unit_price"] for item in records),
    }
