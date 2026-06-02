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
        # One more hop up the FK to the category's PARENT (two-level hierarchy).
        # Same Min() reasoning: all linked lines for a product_name share one
        # SaleProduct → one category → one parent, so Min() picks that single
        # value; NULL (unlinked, uncategorised, or a top-level category that has
        # no parent) is ignored. parent_name NULL means "not a subcategory".
        parent_name=Min("sale_product__category__parent__name"),
        parent_sort=Min("sale_product__category__parent__sort_order"),
    ).order_by("-qty", "product_name"))
    return [
        {
            "product": r["product_name"],
            "qty": r["qty"] or Decimal("0"),
            "cat_name": r["cat_name"],
            "cat_sort": r["cat_sort"],
            "parent_name": r["parent_name"],
            "parent_sort": r["parent_sort"],
        }
        for r in rows
    ]


def nest_by_category(rows):
    """Nest flat ``by_sku_totals`` rows into two-level headings with parent
    roll-up totals.

    Returns::

        [
          {"category": <top>, "sort": <top sort>,
           "subtotal": <roll-up: direct + every sub>,
           "direct_rows": [<rows on the top-level category itself>],
           "direct_subtotal": <Decimal>,
           "subcategories": [
               {"name": <sub>, "sort": <sub sort>,
                "rows": [...], "subtotal": <Decimal>}, ...]},
          ...
        ]

    Tops are ordered by ``(sort, name)``; subcategories within a parent by
    ``(sort, name)``; the Uncategorised bucket sorts last. Row order within any
    list is preserved (biggest-first, inherited from ``by_sku_totals``).

    Every subtotal and the parent roll-up is a sum of rows already present —
    each row increments exactly one top's ``subtotal`` (via a sub OR directly),
    never both — so there is no double-counting and the grand total
    (Σ top subtotals) equals the flat total exactly. Grouping only adds
    headings; the per-SKU quantities are untouched.

    Placement: ``cat_name`` NULL → Uncategorised (direct). ``parent_name`` set
    → under that parent's ``subcategories[cat_name]``. ``parent_name`` NULL but
    ``cat_name`` set → a direct row on that top-level category.
    """
    tops = {}

    def _top(name, sort):
        t = tops.get(name)
        if t is None:
            t = tops[name] = {
                "category": name,
                "sort": sort,
                "subtotal": Decimal("0"),
                "direct_rows": [],
                "direct_subtotal": Decimal("0"),
                "subcategories": {},  # name -> sub dict; sorted to a list at end
            }
        return t

    for r in rows:
        if r["cat_name"] is None:                       # unlinked / uncategorised
            t = _top(UNCATEGORISED, _UNCATEGORISED_SORT)
            t["direct_rows"].append(r)
            t["direct_subtotal"] += r["qty"]
            t["subtotal"] += r["qty"]
        elif r["parent_name"]:                          # product on a subcategory
            t = _top(r["parent_name"], r["parent_sort"])
            sub = t["subcategories"].get(r["cat_name"])
            if sub is None:
                sub = t["subcategories"][r["cat_name"]] = {
                    "name": r["cat_name"],
                    "sort": (r["cat_sort"] if r["cat_sort"] is not None
                             else _UNCATEGORISED_SORT),
                    "rows": [],
                    "subtotal": Decimal("0"),
                }
            sub["rows"].append(r)
            sub["subtotal"] += r["qty"]
            t["subtotal"] += r["qty"]
        else:                                           # product on a top-level category
            t = _top(r["cat_name"], r["cat_sort"])
            t["direct_rows"].append(r)
            t["direct_subtotal"] += r["qty"]
            t["subtotal"] += r["qty"]

    result = []
    for t in sorted(tops.values(), key=lambda t: (t["sort"], t["category"])):
        t["subcategories"] = sorted(
            t["subcategories"].values(), key=lambda s: (s["sort"], s["name"]))
        result.append(t)
    return result
