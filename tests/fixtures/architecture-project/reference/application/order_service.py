from domain.order import total
from infrastructure.database import save_order


def create_order(items):
    result = {"total": total(items)}
    save_order(result)
    return result
