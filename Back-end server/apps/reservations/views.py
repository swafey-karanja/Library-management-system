from rest_framework import generics, filters, status
from rest_framework.views import APIView
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404

from apps.libraries.models import LIBRARY_INACTIVE_MESSAGE
from apps.members.models import Status as MemberStatus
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

MEMBER_NOT_FOUND = 'Member not found.'
MEMBER_INACTIVE_MESSAGE = 'This member is not active and cannot reserve books.'


class ReservationConflict(APIException):
    """
    409 Conflict: the request is well formed, but the member or library is
    in a state that doesn't allow a reservation right now. Same status code
    checkout uses for the same situations (see borrow_transactions/views.py
    _member_checkout_error and _lock_member_and_check_limit), so the
    frontend can treat both screens the same way.
    """
    status_code = 409
    default_code = 'conflict'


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
        """
        Checks the member before the reservation is made.

        WHY: the serializer's `member` field accepts ANY member id in the
        database. Before this check a librarian could reserve a book for a
        member of another library (the reservation was then filed under the
        librarian's library, holding a copy for someone who isn't even a
        member there), and inactive members could reserve although they
        can't borrow.

        The rules (the same ones checkout applies):
          1. A librarian may only reserve for members of their own library.
             Another library's member gets the same answer as an id that
             doesn't exist (400 on `member`), so the id's existence isn't
             leaked, just like the 404s elsewhere in the project.
          2. The member must be active (409).
          3. The library must be active (409).

        `library` is still NEVER taken from the request body. It is the
        member's library: for a librarian that is their own library (rule 1
        guarantees it), and for an admin it files the reservation in the
        library the member actually belongs to, instead of the admin's own.
        """
        user = self.request.user
        member = serializer.validated_data['member']

        if not user.is_admin and member.library_id != user.library_id:
            raise ValidationError({'member': [MEMBER_NOT_FOUND]})
        if member.status != MemberStatus.ACTIVE:
            raise ReservationConflict(MEMBER_INACTIVE_MESSAGE)

        library = member.library
        if not library.is_open:
            raise ReservationConflict(LIBRARY_INACTIVE_MESSAGE)

        serializer.save(library=library)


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
