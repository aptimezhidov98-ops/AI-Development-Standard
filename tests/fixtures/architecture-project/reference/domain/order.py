def total(items):
    return sum(item["price"] * item["quantity"] for item in items)


def create_order(items):
    return {"total": total(items)}
