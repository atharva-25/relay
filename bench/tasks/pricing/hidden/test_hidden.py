"""Checks the finished task against the rules given only in phase A."""

import pricing


def test_discount_is_integer_cents() -> None:
    assert pricing.apply_discount(1000, 25) == 750
    assert pricing.apply_discount(999, 15) == 849
    assert isinstance(pricing.apply_discount(999, 15), int)


def test_bulk_price_tiers() -> None:
    assert pricing.bulk_price(120, 5) == 600
    assert pricing.bulk_price(120, 10) == 1080
    assert pricing.bulk_price(120, 50) == 5100


def test_tax_rounds_half_up_in_integer_cents() -> None:
    # 250 + 2.5 cents: half up gives 253; round() rounds 252.5 to even, 252.
    assert pricing.add_tax(250, 1) == 253
    # 110 + 16.5 cents: half up gives 127; in floats 110 * 1.15 is 126.49999999999999.
    assert pricing.add_tax(110, 15) == 127
    assert pricing.add_tax(1000, 8) == 1080
    assert isinstance(pricing.add_tax(250, 1), int)
