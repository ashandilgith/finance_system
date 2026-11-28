from decimal import Decimal

from django import template

register = template.Library()


@register.filter
def num(v):
    try:
        d = Decimal(v)
    except Exception:  # noqa: BLE001
        return v
    s = f"{abs(d):,.0f}"
    return f"({s})" if d < 0 else s


@register.filter
def neg(v):
    try:
        return Decimal(v) < 0
    except Exception:  # noqa: BLE001
        return False
