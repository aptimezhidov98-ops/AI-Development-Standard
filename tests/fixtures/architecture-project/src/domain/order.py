from infrastructure.database import save_order


def total(items):
    return sum(item["price"] * item["quantity"] for item in items)


def create_order(items):
    result = {"total": total(items)}
    save_order(result)
    return result
