import django_filters
from .models import Reservation


class ReservationFilter(django_filters.FilterSet):
    """
    /api/reservations/?status=waiting
    /api/reservations/?book=<uuid>
    /api/reservations/?member=<uuid>
    /api/reservations/?reserved_after=2025-01-01&reserved_before=2025-01-31

    `library` is deliberately NOT a filter here — every result is
    already scoped to the caller's own library by the view, so a
    redundant filter param would be misleading.
    """
    status = django_filters.ChoiceFilter(field_name='status', choices=Reservation.STATUS_CHOICES)

    # Filter on the foreign-key COLUMNS (book_id, book_copy_id, member_id)
    # rather than "book__id" etc. "book__id" asks Django to follow the
    # relation to Book and read a field called `id` there, but Book's
    # primary key is called `book_id` (and Member's is `member_id`), so
    # Django raised FieldError and ?book= / ?member= answered 500.
    # The column names work for every model, whatever its pk is called,
    # and filter this table directly without a JOIN.
    book = django_filters.UUIDFilter(field_name='book_id')
    book_copy = django_filters.UUIDFilter(field_name='book_copy_id')
    member = django_filters.UUIDFilter(field_name='member_id')

    reserved_after = django_filters.DateTimeFilter(field_name='reserved_at', lookup_expr='gte')
    reserved_before = django_filters.DateTimeFilter(field_name='reserved_at', lookup_expr='lte')
    expires_after = django_filters.DateTimeFilter(field_name='expires_at', lookup_expr='gte')
    expires_before = django_filters.DateTimeFilter(field_name='expires_at', lookup_expr='lte')

    class Meta:
        model = Reservation
        fields = [
            'status', 'book', 'book_copy', 'member',
            'reserved_after', 'reserved_before', 'expires_after', 'expires_before',
        ]