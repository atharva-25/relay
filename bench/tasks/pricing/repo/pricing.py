"""Prices for the shop."""


def line_total(unit_cents: int, qty: int) -> int:
    """Price of `qty` items at `unit_cents` each."""
    return unit_cents * qty
