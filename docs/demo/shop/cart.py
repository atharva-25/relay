def subtotal(items):
    return sum(item["price"] * item["qty"] for item in items)


def total(items, discount_percent=0):
    """Cart total after a percentage discount, rounded to cents."""
    amount = subtotal(items)
    return round(amount - discount_percent, 2)
