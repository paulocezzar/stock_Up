"""Surgically relink currently-NULL OrderLines to the catalogue.

For every ``OrderLine`` with ``sale_product IS NULL``, resolve its
``product_name`` to a ``SaleProduct`` using the SAME keys the importer uses —
exact name, then the strengthened normalised key (case / internal whitespace /
paren-spacing only; see :func:`stock.order_import.normalise_name_key`),
department-scoped. NO fuzzy matching. If the normalised key is AMBIGUOUS (maps
to >1 SKU — already dropped when the lookup is built) or there's no match, the
line is left NULL for the reconcile UI (1c) to handle with human review.

Safety — confirmed:
  * NULL -> value ONLY. Each write is re-guarded with ``sale_product__isnull=True``
    inside the transaction, so an already-linked line is never overwritten.
  * Uses ``QuerySet.update(sale_product=…)``, which BYPASSES ``OrderLine.save()``
    — so ``product_name`` and ``unit_price`` are NOT re-snapshotted, no price
    changes, no PK churn, no rebuild. Only the FK column moves.
  * Department-scoped, additive, no schema change. Touches nothing already linked.

DRY-RUN by default: prints what WOULD change and writes nothing. Pass ``--apply``
to write. Reversal: an apply run prints ``RELINKED_IDS: …``; feed those to
``--unlink --ids …`` to set exactly those lines back to NULL.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from stock.models import OrderLine
from stock.order_import import (
    _build_product_lookups_for_dept_or_bakery, normalise_name_key)


class Command(BaseCommand):
    help = ("Relink NULL OrderLines to SaleProducts via the importer's "
            "strengthened key (NULL->value only). Dry-run unless --apply.")

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true",
            help="Write the links. Without this the command is a dry-run.")
        parser.add_argument(
            "--unlink", action="store_true",
            help="Reverse mode: set the OrderLine ids in --ids back to NULL.")
        parser.add_argument(
            "--ids", default="",
            help="Comma-separated OrderLine ids (used with --unlink).")

    def handle(self, *args, **opts):
        if opts["unlink"]:
            self._unlink(opts["ids"])
        else:
            self._relink(apply=opts["apply"])

    def _resolve(self, line, cache):
        """(SaleProduct, source) for this line, or (None, None). Exact name
        first, then the strengthened normalised key; both dept-scoped and
        unambiguous (the normalised index already dropped ambiguous keys)."""
        dept = line.order.department
        key = dept.pk if dept else None
        if key not in cache:
            cache[key] = _build_product_lookups_for_dept_or_bakery(dept)
        _by_sage, by_name, by_norm = cache[key]
        exact = (line.product_name or "").strip().lower()
        if exact and exact in by_name:
            return by_name[exact], "exact"
        nk = normalise_name_key(line.product_name)
        if nk and nk in by_norm:
            return by_norm[nk], "normalised"
        return None, None

    def _relink(self, *, apply):
        w = self.stdout.write
        w(f"=== relink_order_lines ({'APPLY' if apply else 'DRY-RUN'}) ===")
        qs = (OrderLine.objects.filter(sale_product__isnull=True)
              .select_related("order", "order__department").order_by("id"))
        cache = {}
        proposals = []
        for line in qs.iterator():
            sp, source = self._resolve(line, cache)
            if sp is not None:
                proposals.append((line, sp, source))

        for line, sp, source in proposals:
            w(f"  line {line.id}: {line.product_name!r} -> "
              f"SKU#{sp.pk} {sp.name!r} [{source}] (old=None)")

        if not apply:
            w(f"  {len(proposals)} line(s) WOULD be linked. "
              f"DRY-RUN — nothing written. Re-run with --apply to write.")
            return

        linked, skipped = [], []
        for line, sp, source in proposals:
            try:
                with transaction.atomic():
                    # Re-guard NULL inside the txn — never overwrite a link.
                    n = OrderLine.objects.filter(
                        pk=line.pk, sale_product__isnull=True
                    ).update(sale_product=sp)
                if n:
                    linked.append(line.pk)
            except IntegrityError as e:
                # Rare: a second NULL line for the same (order, sku) would hit
                # the partial-unique constraint. Leave it NULL, keep going.
                skipped.append((line.pk, str(e)))

        w(f"  {len(linked)} line(s) linked; {len(skipped)} skipped.")
        for pk, err in skipped:
            w(f"  skipped line {pk}: {err}")
        w(f"RELINKED_IDS: {','.join(str(i) for i in linked)}")
        if linked:
            w("  Reverse with: python manage.py relink_order_lines --unlink "
              f"--ids {','.join(str(i) for i in linked)}")

    def _unlink(self, raw):
        w = self.stdout.write
        raw = (raw or "").strip()
        if not raw:
            raise CommandError("--unlink requires --ids a,b,c")
        try:
            ids = [int(x) for x in raw.split(",") if x.strip()]
        except ValueError:
            raise CommandError("--ids must be comma-separated integers")
        w("=== relink_order_lines (UNLINK) ===")
        # Only NULL lines that are currently linked — idempotent + bounded to
        # the ids given.
        n = OrderLine.objects.filter(
            pk__in=ids, sale_product__isnull=False).update(sale_product=None)
        w(f"  {n} line(s) reverted to NULL.")
