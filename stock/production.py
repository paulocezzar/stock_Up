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

from django.db.models import Min, Sum

from .financials import _monday_of
from .models import OrderLine

# Bucket label and sort sentinel for lines with no resolvable category —
# unlinked (retired-name) lines and linked-but-uncategorised products both
# land here so nothing silently disappears. Sentinel sorts last.
UNCATEGORISED = "Uncategorised"
_UNCATEGORISED_SORT = 10 ** 9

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
        # Category resolved through the linked SaleProduct's FK, NOT a re-match
        # of product_name against SaleProduct.name: the snapshot name can drift
        # from the catalogue name after a rename, but the FK still points at the
        # right product, so the FK is the durable join. All linked lines sharing
        # a product_name share one SaleProduct (name is unique) and thus one
        # category, so Min() just picks that value; unlinked lines contribute
        # NULL, which Min() ignores. If EVERY line for a name is unlinked, or the
        # product is uncategorised, both come back NULL → Uncategorised bucket.
        cat_name=Min("sale_product__category__name"),
        cat_sort=Min("sale_product__category__sort_order"),
    ).order_by("-qty", "product_name"))
    return [
        {
            "product": r["product_name"],
            "qty": r["qty"] or Decimal("0"),
            "cat_name": r["cat_name"],
            "cat_sort": r["cat_sort"],
        }
        for r in rows
    ]


def bucket_by_category(rows):
    """Group flat ``by_sku_totals`` rows under their category heading.

    Takes the list returned by :func:`by_sku_totals` and returns
    ``[{category, cat_sort, rows, subtotal}]`` ordered by ``cat_sort`` then
    category name, with the Uncategorised bucket sorted last. Within each
    bucket the rows keep their incoming order (biggest-first), so the
    consolidation maths and per-SKU quantities are byte-for-byte identical to
    the flat view — this only adds headings and per-category subtotals.

    A row's category is its resolved ``cat_name`` (via the FK); rows with a
    NULL ``cat_name`` (unlinked or uncategorised) fall into ``Uncategorised``.
    """
    buckets = {}
    for r in rows:
        name = r["cat_name"] or UNCATEGORISED
        sort = r["cat_sort"] if r["cat_sort"] is not None else _UNCATEGORISED_SORT
        b = buckets.get(name)
        if b is None:
            b = buckets[name] = {
                "category": name,
                "cat_sort": sort,
                "rows": [],
                "subtotal": Decimal("0"),
            }
        b["rows"].append(r)
        b["subtotal"] += r["qty"]
    return sorted(buckets.values(), key=lambda b: (b["cat_sort"], b["category"]))
