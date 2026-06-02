"""READ-ONLY audit of OrderLine -> SaleProduct link coverage.

Prints, per department, the real picture we can't get from the local dev fixture
(which has 0 SaleProducts): the current link rate, how distinct order-line names
resolve to the catalogue (exact / strengthened-normalised / fuzzy>=0.85 / none),
the cheap-win count (currently-NULL lines a strengthened normalisation would
newly resolve), the sage-code gap, and the biggest near-duplicate name clusters
so fragmentation is concrete.

READ-ONLY by construction: every database access here is a read
(`.filter().count()`, `.values_list(...)`, `list(...)`). There is NO `.save()`,
`.create()`, `.update()`, `.delete()`, bulk write, or writing transaction
anywhere in this file. It only queries and prints.

Wired into build.sh for ONE deploy to capture the prod numbers in the Render
deploy log, then removed.
"""
from difflib import SequenceMatcher

from django.core.management.base import BaseCommand

from stock.models import Department, OrderLine, SaleProduct
# Single source of truth: the audit and the importer share the exact same
# strengthened key, so the audit's "cheap win" count matches what the importer
# will actually link.
from stock.order_import import normalise_name_key as _norm_key

FUZZY = 0.85
CLUSTER = 0.9


def _exact_key(s):
    """The importer's exact-name key: outer-trim + casefold only."""
    return (s or "").strip().lower()


class Command(BaseCommand):
    help = ("READ-ONLY audit of OrderLine->SaleProduct link coverage "
            "(prints only, no writes).")

    def handle(self, *args, **opts):
        w = self.stdout.write
        w("=== SKU link audit (READ-ONLY — no writes) ===")
        for dept in Department.objects.order_by("name"):
            lines = OrderLine.objects.filter(order__department=dept)
            total = lines.count()
            if total == 0:
                continue

            linked = lines.filter(sale_product__isnull=False).count()
            pct = (100 * linked // total) if total else 0
            sps = list(SaleProduct.objects.filter(department=dept))
            exact = {}
            norm = {}
            for sp in sps:
                exact.setdefault(_exact_key(sp.name), sp)
                norm.setdefault(_norm_key(sp.name), sp)
            norm_keys = list(norm.keys())

            names = sorted(set(
                lines.exclude(product_name="")
                     .values_list("product_name", flat=True)))

            n_exact = n_norm = n_fuzzy = n_none = 0
            cheap_win_lines = 0
            unmatched = []  # names that resolve to NO SKU (not exact, not norm)
            for nm in names:
                if _exact_key(nm) in exact:
                    n_exact += 1
                    continue
                if _norm_key(nm) in norm:
                    n_norm += 1
                    # NULL lines under this name become resolvable for free.
                    cheap_win_lines += lines.filter(
                        product_name=nm, sale_product__isnull=True).count()
                    continue
                # Unmatched: best fuzzy candidate is context-only (the importer
                # never fuzzy-links), to see if it should map to an existing SKU
                # or is genuinely absent from the catalogue.
                nk = _norm_key(nm)
                best = 0.0
                best_sp = None
                for ck in norm_keys:
                    r = SequenceMatcher(None, nk, ck).ratio()
                    if r > best:
                        best, best_sp = r, norm[ck]
                if best >= FUZZY:
                    n_fuzzy += 1
                else:
                    n_none += 1
                unmatched.append({
                    "name": nm,
                    "lines": lines.filter(
                        product_name=nm, sale_product__isnull=True).count(),
                    "cand": best_sp,
                    "pct": int(round(best * 100)),
                })

            sage_blank = sum(1 for sp in sps
                             if not (sp.sage_number or "").strip())

            w("")
            w(f"## {dept.name}")
            w(f"  OrderLines: {total} | linked: {linked} ({pct}%) | "
              f"NULL: {total - linked}")
            w(f"  SaleProducts in dept: {len(sps)} | "
              f"blank sage_number: {sage_blank}")
            w(f"  distinct order-line names: {len(names)} -> exact: {n_exact} | "
              f"normalised-only: {n_norm} | fuzzy>={FUZZY}: {n_fuzzy} | "
              f"no-match: {n_none}")
            w(f"  CHEAP WIN — NULL lines resolved by strengthened "
              f"normalisation: {cheap_win_lines}")

            clusters = self._clusters(names)
            if clusters:
                w(f"  top {min(len(clusters), 20)} near-duplicate clusters "
                  f"(>= {CLUSTER}):")
                for grp in clusters[:20]:
                    w(f"    {grp}")

            if unmatched:
                unmatched.sort(key=lambda u: (-u["lines"], u["name"]))
                covered = sum(u["lines"] for u in unmatched)
                w(f"  Unmatched names: {len(unmatched)} "
                  f"(cover {covered} NULL line(s)) — name | NULL lines | "
                  f"best fuzzy candidate:")
                for u in unmatched:
                    cand = (f"{u['cand'].name!r} ({u['pct']}%)"
                            if u["cand"] is not None else "(no candidate)")
                    w(f"    {u['name']!r} | {u['lines']} | -> {cand}")

        w("")
        w("=== end audit (no writes performed) ===")

    @staticmethod
    def _clusters(names):
        """Group near-duplicate names by pairwise SequenceMatcher ratio on the
        strengthened key. O(n^2) over the distinct-name count — fine for a
        one-off audit."""
        keyed = [(_norm_key(n), n) for n in names]
        seen = set()
        out = []
        for i in range(len(keyed)):
            if i in seen:
                continue
            grp = [keyed[i][1]]
            for j in range(i + 1, len(keyed)):
                if j in seen:
                    continue
                if SequenceMatcher(None, keyed[i][0], keyed[j][0]).ratio() >= CLUSTER:
                    grp.append(keyed[j][1])
                    seen.add(j)
            if len(grp) > 1:
                seen.add(i)
                out.append(grp)
        out.sort(key=len, reverse=True)
        return out
