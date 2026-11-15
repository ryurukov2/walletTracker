from decimal import Decimal

from django import template

register = template.Library()

_SUFFIXES = [(Decimal("1e12"), "T"), (Decimal("1e9"), "B"), (Decimal("1e6"), "M")]


def _dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(value)
    except Exception:
        return None


@register.filter
def usd(value, signed=False):
    """$1,234.56 — pass ``signed`` to prefix gains with '+'."""
    d = _dec(value)
    if d is None:
        return "—"
    sign = "-" if d < 0 else ("+" if signed and d > 0 else "")
    d = abs(d)
    if d and d < Decimal("0.01"):
        return f"{sign}<$0.01"
    return f"{sign}${d:,.2f}"


@register.filter
def price(value):
    """Token prices span many magnitudes, so keep ~4 significant digits for small ones."""
    d = _dec(value)
    if d is None or d == 0:
        return "—"
    if d >= 1:
        return f"${d:,.2f}"
    places = -d.adjusted() + 3  # four significant digits, without scientific notation
    return f"${d:.{places}f}"


@register.filter
def amount(value):
    """Compact token amount: 1.23M, 4,512.3, 0.00042."""
    d = _dec(value)
    if d is None:
        return "—"
    sign, d = ("-" if d < 0 else ""), abs(d)
    for threshold, suffix in _SUFFIXES:
        if d >= threshold:
            return f"{sign}{d / threshold:,.2f}{suffix}"
    if d >= 1:
        return f"{sign}{d:,.4f}".rstrip("0").rstrip(".")
    if d == 0:
        return "0"
    return f"{sign}{d:.4g}" if d >= Decimal("1e-6") else f"{sign}{d:.2e}"


@register.filter
def pnl_class(value):
    d = _dec(value)
    if not d:
        return "neutral"
    return "gain" if d > 0 else "loss"


@register.filter
def short_address(value, size=6):
    value = str(value)
    return f"{value[:size]}…{value[-4:]}" if len(value) > size + 4 else value


@register.simple_tag
def asset(path):
    """Static URL with a modification-time version, so browsers never use a stale copy."""
    from django.contrib.staticfiles import finders
    from django.templatetags.static import static

    url = static(path)
    found = finders.find(path)
    if found:
        import os

        url += f"?v={int(os.path.getmtime(found))}"
    return url
