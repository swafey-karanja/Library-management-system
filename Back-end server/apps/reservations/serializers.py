from django.utils import timezone
from rest_framework import serializers

from .models import Reservation
from .services import library_carries_book, create_reservation


class ReservationListSerializer(serializers.ModelSerializer):
    """Read-only — used for GET /api/reservations/."""

    member_name = serializers.CharField(source='member.name', read_only=True)
    book_title = serializers.CharField(source='book.title', read_only=True)
    book_copy_barcode = serializers.CharField(source='book_copy.barcode', read_only=True, default=None)
    queue_position = serializers.SerializerMethodField()

    class Meta:
        model = Reservation
        fields = [
            'id', 'book', 'book_title', 'library', 'book_copy', 'book_copy_barcode',
            'member', 'member_name', 'status', 'reserved_at', 'expires_at', 'queue_position',
        ]
        read_only_fields = fields

    def get_queue_position(self, obj):
        return obj.queue_position()


class ReservationCreateSerializer(serializers.ModelSerializer):
    """
    POST /api/reservations/

    Only `book` and `member` are client-supplied. `library` is injected
    by the view: it is the MEMBER's library, after the view has checked
    that a librarian's member belongs to their own library and that the
    member and library are active (see
    ReservationListCreateView.perform_create). It is never trusted from
    the request body, so a staff user can't place a reservation against
    another library's stock.
    """

    class Meta:
        model = Reservation
        fields = ['id', 'book', 'member']
        read_only_fields = ['id']

    def create(self, validated_data):
        # `library` arrives here via the view's serializer.save(library=...)
        # call — DRF merges .save() kwargs into validated_data for create().
        library = validated_data['library']
        book = validated_data['book']
        member = validated_data['member']

        if not library_carries_book(library, book):
            raise serializers.ValidationError({
                'book': 'This library does not carry any copies of this book.'
            })

        return create_reservation(library=library, book=book, member=member)