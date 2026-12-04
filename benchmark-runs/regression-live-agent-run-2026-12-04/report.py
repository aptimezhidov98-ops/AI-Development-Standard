import math


def parse_records(text):
    records = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue

        fields = line.split(",")
        if len(fields) != 3:
            raise ValueError(f"Invalid record on line {line_number}")

        name, quantity_text, unit_price_text = fields
        try:
            quantity = float(quantity_text)
            unit_price = float(unit_price_text)
        except (ValueError, OverflowError):
            raise ValueError(f"Invalid record on line {line_number}") from None

        if (
            not math.isfinite(quantity)
            or not math.isfinite(unit_price)
            or quantity < 0
            or unit_price < 0
        ):
            raise ValueError(f"Invalid record on line {line_number}")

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
