from rest_framework import generics, filters, status
from rest_framework.views import APIView
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404

from core.permissions import IsAdminOrLibrarian, LibraryScopedQuerysetMixin, scope_queryset_to_library

from .models import Reservation
from .serializers import ReservationListSerializer, ReservationCreateSerializer
from .filters import ReservationFilter
from .pagination import ReservationPagination
from .services import close_reservation

# Reservation has a DIRECT `library` FK (unlike BorrowTransaction, which
# has to reach through book_copy__library_id) — scoping uses the field
# directly, same pattern used for BookCopy elsewhere in the project.
RESERVATION_LIBRARY_LOOKUP = 'library_id'


class ReservationListCreateView(LibraryScopedQuerysetMixin, generics.ListCreateAPIView):
    """
    GET  /api/reservations/  -> list reservations (filterable, searchable, paginated)
    POST /api/reservations/  -> place a new reservation

    Staff-only (IsAdminOrLibrarian) and library-scoped, matching every
    borrow_transactions endpoint — a librarian only sees/creates
    reservations against their own library's stock.
    """
    permission_classes = [IsAdminOrLibrarian]
    library_lookup = RESERVATION_LIBRARY_LOOKUP

    queryset = Reservation.objects.select_related('book', 'library', 'book_copy', 'member').all()

    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_class = ReservationFilter
    search_fields = ['member__name', 'member__email']
    pagination_class = ReservationPagination

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return ReservationCreateSerializer
        return ReservationListSerializer

    def perform_create(self, serializer):
        # `library` is NEVER taken from the request body — always the
        # requesting staff member's own library. See the flagged note
        # below on request.user.library.
        reservation = serializer.save(library=self.request.user.library)


class ReservationCancelView(APIView):
    """
    POST /api/reservations/<uuid:pk>/cancel/

    If a copy had already been claimed for this reservation
    (status='reserved'), cancelling it now hands that copy straight to
    the NEXT oldest waiting reservation for the same book, if one
    exists — reusing the same assign_or_release_book_copy() function
    the return flow uses, instead of just dropping it back to plain
    'available' and waiting for an unrelated future return to notice.

    All the locking and re-checking is done by close_reservation() in
    services.py (see its docstring). The OLD version of this view read
    the reservation without a lock and then wrote 'cancelled': a pickup
    that committed in between was overwritten and the copy, by then out
    on loan, was put back on the shelf.
    """
    permission_classes = [IsAdminOrLibrarian]

    def post(self, request, pk):
        # Scoped lookup FIRST, without a lock: a reservation of another
        # library gives the same 404 as one that doesn't exist. Nothing
        # is decided from this read except "may this user touch it".
        reservation = get_object_or_404(
            scope_queryset_to_library(
                Reservation.objects.all(),
                request.user,
                library_lookup=RESERVATION_LIBRARY_LOOKUP,
            ),
            pk=pk,
        )

        closed = close_reservation(reservation.pk, Reservation.STATUS_CANCELLED)
        if closed is None:
            # Not open any more (picked up, cancelled or expired, perhaps a
            # moment ago). Re-read so the message names the CURRENT status.
            reservation.refresh_from_db(fields=['status'])
            return Response(
                {'detail': f"Cannot cancel a reservation with status '{reservation.status}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response({'detail': 'Reservation cancelled successfully.'}, status=status.HTTP_200_OK)
