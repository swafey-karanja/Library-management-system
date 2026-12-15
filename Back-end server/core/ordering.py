"""
core/ordering.py — an OrderingFilter that always gives rows a FIXED order.

WHY THIS EXISTS
---------------
DRF's OrderingFilter sorts by what the client asks for (?ordering=...)
or by the view's default `ordering`. Those are usually dates. When two
rows share the same date (common: a CSV import or a 500-copy create
gives many rows the same acquired_at/created_at), SQL does NOT promise
any particular order between them, and Postgres can return them in a
different order for "page 1" and "page 2" of the same list. The user
then sees one row twice and never sees another.

The fix is a TIEBREAKER: after the requested sort, also sort by the
primary key, which is unique, so no two rows can ever tie. The
tiebreaker follows the direction of the first sort field (newest-first
lists get "-pk"), so a single index such as (library_id, created_at, id)
can serve the whole ORDER BY in either direction.

Use it instead of OrderingFilter in any list or export view.
"""

from rest_framework.filters import OrderingFilter


class StableOrderingFilter(OrderingFilter):
    TIEBREAKER = 'pk'

    def get_ordering(self, request, queryset, view):
        ordering = super().get_ordering(request, queryset, view)
        if not ordering:
            return ordering
        ordering = list(ordering)
        # Already unique if the caller sorts by the key itself.
        if {field.lstrip('-') for field in ordering} & {'pk', 'id'}:
            return ordering
        direction = '-' if ordering[0].startswith('-') else ''
        return ordering + [direction + self.TIEBREAKER]
