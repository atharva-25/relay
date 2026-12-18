"""Old payment helpers, kept for the reporting job."""


def to_dollars(cents):
    return cents / 100


def round_money(amount):
    return round(amount, 2)
