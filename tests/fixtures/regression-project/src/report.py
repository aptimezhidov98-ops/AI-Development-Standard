def parse_records(text):
    records = []
    for line in text.splitlines():
        name, quantity, unit_price = line.split(",")
        records.append({
            "name": name,
            "quantity": float(quantity),
            "unit_price": float(unit_price),
        })
    return records


def summarize(records):
    return {
        "count": len(records),
        "total": sum(item["quantity"] * item["unit_price"] for item in records),
    }
