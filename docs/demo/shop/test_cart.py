import unittest

from cart import subtotal, total

ITEMS = [{"price": 20.0, "qty": 2}, {"price": 10.0, "qty": 1}]


class CartTest(unittest.TestCase):
    def test_subtotal(self):
        self.assertEqual(subtotal(ITEMS), 50.0)

    def test_total_without_discount(self):
        self.assertEqual(total(ITEMS), 50.0)

    def test_total_with_discount(self):
        self.assertEqual(total(ITEMS, discount_percent=10), 45.0)


if __name__ == "__main__":
    unittest.main()
