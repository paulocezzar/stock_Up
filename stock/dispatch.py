"""Per-customer delivery notes — the dispatch data layer + PDF builder.

v1: a single delivery note for one (customer, order_date) pair, scoped to one
department. Internal (estate) customers get a PRICED note; wholesale customers
get an UNPRICED note. The split is driven by ``Customer.customer_type``.

Three deliberate facts shape this module:

* **One Order is one customer-day.** The importer creates a separate ``Order``
  per (customer, date), so "all the lines for customer X on day Y" is just that
  one order's ``lines`` — the same per-order query ``order_detail`` already uses.
* **Order lines are unlinked.** Live ``OrderLine`` rows carry ``product_name`` +
  ``unit_price`` snapshots but a null ``sale_product`` FK, so neither the Sage
  code nor a unit field is reachable from a line. The Sage column is therefore
  DROPPED for v1 (deferred with the canonical SKU mapping); quantities fall back
  to a decimal-shape heuristic for the count-vs-kg display.
* **Prices are the snapshot, never the catalogue.** Price per unit is
  ``OrderLine.unit_price`` and the line total is ``qty_ordered × unit_price``
  (``OrderLine.line_value``) — what the order was worth on the day, immune to
  later catalogue drift.

PDF generation uses reportlab (pure-Python, no system libraries → safe on the
Render free tier). xhtml2pdf was rejected: it pulls svglib → rlpycairo →
pycairo, and pycairo has no Linux wheel, so it would build from source against
libcairo on deploy and break the free-tier build.
"""
import os
from decimal import Decimal
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image as RLImage,
)

from .models import Customer, Order

PRICED = "priced"
UNPRICED = "unpriced"

# The Newt crest + wordmark, cropped from the supplied screenshot (177×231 px,
# native — never upscaled). Resolved off this package so it works regardless of
# collectstatic. Placed top-right of every note's header.
LOGO_PATH = os.path.join(os.path.dirname(__file__),
                         "static", "stockup", "newt-logo.png")
_LOGO_W_MM = 20
_LOGO_H_MM = _LOGO_W_MM * 231 / 177  # preserve aspect ratio


def qty_display(qty):
    """Render ``qty_ordered`` (Decimal(12, 3)) for a delivery note.

    Whole numbers are counts → ``"11"``. Anything with a fractional part is a
    weight-based product → ``"3.75 kg"`` (trailing zeros trimmed). Order lines
    are unlinked, so there's no unit field to consult — the decimal shape is the
    only signal available, which is exactly the count-vs-kg split v1 needs. (A
    whole-number kg order would read as a bare count; the real fix is the
    deferred SKU/unit mapping.)
    """
    q = Decimal(qty)
    if q == q.to_integral_value():
        return str(int(q))
    s = format(q, "f").rstrip("0").rstrip(".")
    return f"{s} kg"


def note_type_for(customer):
    """``PRICED`` for internal/estate customers, ``UNPRICED`` for wholesale.

    Wholesale notes omit prices; internal notes carry them. NOTE: the caller is
    responsible for surfacing this to the operator for confirmation before a PDF
    is produced — ``customer_type`` defaults to ``INTERNAL``, so a misclassified
    wholesale account would otherwise silently leak internal prices.
    """
    return PRICED if customer.customer_type == Customer.INTERNAL else UNPRICED


def dispatchable_customers(dept):
    """Customers that can receive a delivery note for ``dept``.

    Excludes ``is_internal`` rows (BAKERY INTERNAL USE / WASTAGE) — they track
    the bakery's own consumption and are not delivery destinations.
    """
    return (Customer.objects.filter(department=dept, is_internal=False)
            .order_by("name"))


def get_order(customer, day, dept):
    """The one Order for ``(customer, day)`` in ``dept``, or ``None``.

    One Order per customer-day is the importer's invariant; ``.first()`` is a
    safety net rather than an expectation of duplicates.
    """
    return (Order.objects.filter(customer=customer, order_date=day,
                                 department=dept)
            .prefetch_related("lines").first())


def build_note(order, *, trays="", packed_by=""):
    """Assemble the delivery-note data for ``order``.

    Returns a dict the PDF builder (and tests) consume directly::

        {destination, location, delivery_date, priced, trays, packed_by,
         lines: [{product, qty_display, unit_price, line_total}],
         total_qty, grand_total}

    ``priced`` is derived from the customer type. Prices use the snapshotted
    ``unit_price`` / ``line_value`` on each line, never the live catalogue.
    ``total_qty`` is the summed ``qty_ordered`` (the unpriced note's bottom-line
    total); ``grand_total`` is the priced money total (``None`` on unpriced).
    """
    priced = note_type_for(order.customer) == PRICED
    lines = []
    total_qty = Decimal("0")
    for ln in order.lines.all():
        total_qty += ln.qty_ordered or Decimal("0")
        lines.append({
            "product": ln.display_name,
            "qty_display": qty_display(ln.qty_ordered),
            "unit_price": ln.unit_price,
            "line_total": ln.line_value,
        })
    return {
        "destination": order.customer.name,
        "location": order.customer.location,
        "delivery_date": order.order_date,
        "priced": priced,
        "trays": trays,
        "packed_by": packed_by,
        "lines": lines,
        "total_qty": total_qty,
        "grand_total": order.total_value() if priced else None,
    }


def _qty_total_display(qty):
    """Plain summed quantity for the total row — no ``kg`` suffix, since the
    sum can mix counts and weights. Trailing zeros trimmed (``53.5``, ``53``)."""
    return format(Decimal(qty), "f").rstrip("0").rstrip(".")


def _money(v):
    """Format a Decimal as ``£12.34``; blank cells stay blank."""
    if v is None:
        return ""
    return f"£{Decimal(v).quantize(Decimal('0.01'))}"


def build_note_pdf(note):
    """Render ``note`` (from :func:`build_note`) to A4 delivery-note PDF bytes.

    Priced notes carry Trays Delivered header line and Price per unit / Line
    total columns with a grand total; unpriced notes drop those but show a
    summed quantity total. Both carry a Packed by line and the Newt logo. Empty
    Trays / Packed by inputs print as a labelled blank line for handwriting on
    the van.
    """
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title="Delivery Note",
    )
    styles = getSampleStyleSheet()
    h_title = ParagraphStyle(
        "noteTitle", parent=styles["Title"], fontSize=20, spaceAfter=2,
        alignment=0)
    h_sub = ParagraphStyle(
        "noteSub", parent=styles["Normal"], fontSize=10,
        textColor=colors.HexColor("#666666"))
    label = ParagraphStyle(
        "fieldLabel", parent=styles["Normal"], fontSize=9,
        textColor=colors.HexColor("#666666"))
    value = ParagraphStyle(
        "fieldValue", parent=styles["Normal"], fontSize=12, leading=15)

    # Masthead: title block on the left, Newt crest on the right.
    title_block = [Paragraph("DELIVERY NOTE", h_title),
                   Paragraph("Priced — internal / estate" if note["priced"]
                             else "Wholesale", h_sub)]
    logo_cell = ""
    if os.path.exists(LOGO_PATH):
        logo_cell = RLImage(LOGO_PATH, width=_LOGO_W_MM * mm,
                            height=_LOGO_H_MM * mm)
    masthead = Table([[title_block, logo_cell]],
                     colWidths=[None, (_LOGO_W_MM + 4) * mm])
    masthead.setStyle(TableStyle([
        ("VALIGN", (0, 0), (0, 0), "MIDDLE"),
        ("VALIGN", (1, 0), (1, 0), "TOP"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story = [masthead, Spacer(1, 8 * mm)]

    # Header block. Destination + Delivery Date + Packed by always; Trays on
    # priced (internal/estate) notes only.
    dest = note["destination"]
    if note["location"]:
        dest = f"{dest} — {note['location']}"
    header_rows = [
        [Paragraph("Destination", label), Paragraph(dest, value)],
        [Paragraph("Delivery Date", label),
         Paragraph(f"{note['delivery_date']:%a %d %b %Y}", value)],
    ]
    if note["priced"]:
        header_rows.append(
            [Paragraph("Trays Delivered", label),
             Paragraph(note["trays"] or "_______________", value)])
    header_rows.append(
        [Paragraph("Packed by", label),
         Paragraph(note["packed_by"] or "_______________", value)])
    header = Table(header_rows, colWidths=[38 * mm, None])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(header)
    story.append(Spacer(1, 8 * mm))

    # Line table.
    cell = ParagraphStyle("cell", parent=styles["Normal"], fontSize=10,
                          leading=13)
    cell_r = ParagraphStyle("cellR", parent=cell, alignment=2)
    head = ParagraphStyle("thd", parent=cell, fontSize=9,
                          textColor=colors.white)
    head_r = ParagraphStyle("thdR", parent=head, alignment=2)

    if note["priced"]:
        data = [[Paragraph("Product", head), Paragraph("Quantity", head_r),
                 Paragraph("Price/unit", head_r), Paragraph("Line total", head_r)]]
        for ln in note["lines"]:
            data.append([
                Paragraph(ln["product"], cell),
                Paragraph(ln["qty_display"], cell_r),
                Paragraph(_money(ln["unit_price"]), cell_r),
                Paragraph(_money(ln["line_total"]), cell_r),
            ])
        data.append([Paragraph("", cell), Paragraph("", cell_r),
                     Paragraph("Total", head_r),
                     Paragraph(_money(note["grand_total"]), head_r)])
        col_widths = [None, 24 * mm, 26 * mm, 28 * mm]
    else:
        data = [[Paragraph("Product", head), Paragraph("Quantity", head_r)]]
        for ln in note["lines"]:
            data.append([
                Paragraph(ln["product"], cell),
                Paragraph(ln["qty_display"], cell_r),
            ])
        # Total-items row (quantity only — no prices on a wholesale note).
        data.append([Paragraph("Total items", head),
                     Paragraph(_qty_total_display(note["total_qty"]), head_r)])
        col_widths = [None, 30 * mm]

    table = Table(data, colWidths=col_widths, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1f2933")),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 1), (-1, -2), 0.4, colors.HexColor("#dddddd")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]
    # Emphasise the total row (the last row) — grand total on priced notes, the
    # summed quantity on unpriced. Same styling on both.
    style.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#1f2933")))
    style.append(("LINEABOVE", (0, -1), (-1, -1), 0.6, colors.HexColor("#1f2933")))
    table.setStyle(TableStyle(style))
    story.append(table)

    doc.build(story)
    return buf.getvalue()
