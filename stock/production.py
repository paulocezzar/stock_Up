"""By-SKU production consolidation — order quantities summed across all
customers, for a Daily / Weekly / Monthly / Yearly window.

This is the production-planning counterpart to the revenue aggregations in
``financials.py``. It shares the SAME proven primitive — ``Sum(qty_ordered)``
grouped by ``OrderLine.product_name`` over an ``order_date`` range, scoped to
one department — but differs from every financials aggregation in exactly two
deliberate ways:

* **Internal is INCLUDED.** The financials helpers all filter
  ``order__customer__is_internal=False`` (BAKERY INTERNAL USE / WASTAGE are
  non-revenue). Production drops that filter — you still bake what you consume
  internally, so it belongs in the production total.
* **No top-N cap.** The dashboard matrices (``week_product_day_matrix``,
  ``range_product_bucket_matrix``) truncate to the biggest N products for a
  readable chart. A production sheet must list EVERY SKU — dropping SKU #13
  means not baking it — so this returns all rows.

Grouping is by ``product_name`` (the line snapshot), NOT the nullable
``sale_product`` FK: historical lines routinely have a null FK but always carry
the name, so the FK would collapse them into one bucket. Same reasoning as the
financials module.

v1 scope: clean by-SKU sums only. No family TOTAL rows, pack multipliers, fixed
buffers, or kg conversion — those are deferred to a later feature.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Sum

from .financials import _monday_of
from .models import OrderLine

# Window keys in display order. The view validates ``?window=`` against this
# and the template renders the toggle from it.
WINDOWS = ("daily", "weekly", "monthly", "yearly")
WINDOW_LABELS = {
    "daily": "Daily",
    "weekly": "Weekly",
    "monthly": "Monthly",
    "yearly": "Yearly",
}


def _month_end(d):
    """Last day of ``d``'s month (first of next month minus a day)."""
    first_next = (date(d.year + 1, 1, 1) if d.month == 12
                  else date(d.year, d.month + 1, 1))
    return first_next - timedelta(days=1)


def window_range(window, anchor):
    """Resolve a (window, anchor-date) pair to an inclusive ``(start, end,
    label)`` range.

    * daily   — the anchor day itself.
    * weekly  — the Mon–Sun week containing the anchor (Monday derived).
    * monthly — the calendar month containing the anchor.
    * yearly  — the calendar year containing the anchor.

    The anchor is a single date for every window — the window decides how it
    expands — so one ``<input type="date">`` drives all four. Unknown windows
    fall back to daily.
    """
    if window == "weekly":
        start = _monday_of(anchor)
        end = start + timedelta(days=6)
        return start, end, f"w/c {start:%d %b %Y}"
    if window == "monthly":
        start = date(anchor.year, anchor.month, 1)
        return start, _month_end(anchor), f"{anchor:%B %Y}"
    if window == "yearly":
        return date(anchor.year, 1, 1), date(anchor.year, 12, 31), f"{anchor:%Y}"
    return anchor, anchor, f"{anchor:%a %d %b %Y}"


def by_sku_totals(dept, start, end):
    """Ordered quantity per SKU over ``[start, end]`` (inclusive), summed
    across ALL customers — internal included — biggest-first.

    Returns ``[{product, qty}]`` ordered by descending quantity then name.
    Empty range → ``[]``. ``qty`` is a ``Decimal`` (``qty_ordered`` is
    ``Decimal(12, 3)``) so fractional, kg-based products sum exactly.
    """
    rows = (OrderLine.objects.filter(
        order__department=dept,
        order__order_date__range=(start, end),
    ).values("product_name").annotate(
        qty=Sum("qty_ordered"),
    ).order_by("-qty", "product_name"))
    return [
        {"product": r["product_name"], "qty": r["qty"] or Decimal("0")}
        for r in rows
    ]
