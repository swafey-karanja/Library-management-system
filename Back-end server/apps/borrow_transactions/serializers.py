"""
serializers.py — BorrowTransaction serializers

Converts BorrowTransaction <-> JSON and validates input before saving.
"""

from rest_framework import serializers

from .models import BorrowTransaction
from decimal import Decimal


class BorrowTransactionSerializer(serializers.ModelSerializer):
    """
    Full read/write serializer — used for listing and viewing loans.

    fine_amount is read-only here: it's set by return logic (views.py),
    not edited directly by a client.
    """

    # Convenience read-only fields, reaching through FKs so clients
    # don't need extra requests just to show a name/title.
    member_name = serializers.CharField(source='member.name', read_only=True)
    book_title = serializers.CharField(source='book_copy.book.title', read_only=True)
    barcode = serializers.CharField(source='book_copy.barcode', read_only=True)

    # ReadOnlyField pulls these from the model's @property methods —
    # they're computed, not real DB columns.
    is_overdue = serializers.ReadOnlyField()
    days_overdue = serializers.ReadOnlyField()

    class Meta:
        model = BorrowTransaction

        # Explicit whitelist so the API surface is obvious at a glance.
        fields = [
            'id',
            'book_copy',
            'barcode',
            'book_title',
            'member',
            'member_name',
            'borrowed_at',
            'due_date',
            'returned_at',
            'status',
            'fine_amount',
            'fine_waived',
            'is_overdue',
            'days_overdue',
            'created_at',
        ]

        read_only_fields = ['id', 'fine_amount', 'fine_waived', 'created_at']


class BorrowTransactionUpdateSerializer(serializers.ModelSerializer):
    """
    Librarian correction endpoint — e.g. fixing a wrong due_date, a
    mis-set status, or waiving a fine.

    FINES CANNOT BE EDITED, ONLY WAIVED. `fine_amount` is read-only here:
    the only way to change it is `fine_waived`.
      - {"fine_waived": true}  -> the fine becomes 0.00 and stays 0.00
      - {"fine_waived": false} -> the fine is recalculated from the loan's
                                  dates (what it would be without a waiver)
    Both admins and librarians may do either. To fix a wrongly calculated
    fine, correct the loan's due_date / returned_at instead; the fine
    follows from them.

    `book_copy` and `member` are READ-ONLY too: they are shown in the
    response, but any value sent for them is ignored. Moving a loan to a
    different copy or member is a structural change, not a correction
    (return it and check the other copy out), and with the old writable
    version a librarian could move a loan onto ANOTHER library's copy or
    member and leave the original copy checked out forever.
    """

    class Meta:
        model = BorrowTransaction
        fields = [
            'id',
            'book_copy',
            'member',
            'borrowed_at',
            'due_date',
            'returned_at',
            'status',
            'fine_amount',
            'fine_waived',
            'created_at',
        ]
        read_only_fields = ['id', 'book_copy', 'member', 'fine_amount', 'created_at']


# Fields a bulk-update request may touch. book_copy/member reassignment
# is deliberately excluded — that's a structural change, not a
# correction, so it stays single-item-only via BorrowTransactionUpdateView.
BULK_UPDATABLE_FIELDS = ('status', 'due_date', 'returned_at', 'fine_waived')


class BorrowTransactionBulkUpdateItemSerializer(serializers.Serializer):
    """One item of a bulk-update request body: {"id": ..., ...fields}."""

    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=BorrowTransaction.STATUS_CHOICES, required=False)
    due_date = serializers.DateTimeField(required=False)
    returned_at = serializers.DateTimeField(required=False, allow_null=True)
    # Waive (true) or un-waive (false) the fine. The amount itself is not
    # editable; see BorrowTransactionUpdateSerializer.
    fine_waived = serializers.BooleanField(required=False)


class BorrowCheckoutSerializer(serializers.Serializer):
    """
    Validates a "borrow this copy" request.

    Plain Serializer (not ModelSerializer) — the actual create also
    flips the BookCopy's status, which belongs in the view, not here.
    """

    book_copy = serializers.PrimaryKeyRelatedField(
        queryset=BorrowTransaction._meta.get_field('book_copy').related_model.objects.all()
    )
    member = serializers.PrimaryKeyRelatedField(
        queryset=BorrowTransaction._meta.get_field('member').related_model.objects.all()
    )

    # Optional overrides — if omitted, the model's save() fills these
    # in (now / +14 days).
    borrowed_at = serializers.DateTimeField(required=False)
    due_date = serializers.DateTimeField(required=False)

    def validate_book_copy(self, book_copy):
        """
        Quick early rejection of copies that can never be borrowed.
        A 'reserved' copy passes: it may be the member's own hold being
        picked up. Whether it really IS that member's hold is checked in
        the view, under a lock (_check_checkout_holds).
        """
        if book_copy.status not in (book_copy.STATUS_AVAILABLE, book_copy.STATUS_RESERVED):
            raise serializers.ValidationError(
                f'This copy is not available to borrow (current status: {book_copy.status}).'
            )
        return book_copy


class BorrowReturnSerializer(serializers.Serializer):
    """
    Validates a "return this copy" request. Which transaction is being
    returned comes from the URL (<pk>), not the body.
    """

    # Defaults to now in the view if omitted.
    returned_at = serializers.DateTimeField(required=False)

    # Optional — lets a librarian record wear/damage found on return.
    # Sourced from BookCopy's own choices so the two stay in sync.
    condition = serializers.ChoiceField(
        choices=BorrowTransaction._meta.get_field('book_copy').related_model.CONDITION_CHOICES,
        required=False,
    )


class BorrowBatchCheckoutSerializer(serializers.Serializer):
    """
    Validates "check out several copies to one member" — e.g. a
    librarian scanning a stack of books for one person at the desk.
    """

    member = serializers.PrimaryKeyRelatedField(
        queryset=BorrowTransaction._meta.get_field('member').related_model.objects.all()
    )
    book_copies = serializers.PrimaryKeyRelatedField(
        queryset=BorrowTransaction._meta.get_field('book_copy').related_model.objects.all(),
        many=True,
    )

    # Shared across the whole batch — if omitted, the model's save()
    # fills these in per-transaction (now / +14 days).
    borrowed_at = serializers.DateTimeField(required=False)
    due_date = serializers.DateTimeField(required=False)

    def validate_book_copies(self, book_copies):
        if not book_copies:
            raise serializers.ValidationError('At least one book copy is required.')
        copy_ids = [copy.pk for copy in book_copies]
        if len(copy_ids) != len(set(copy_ids)):
            raise serializers.ValidationError('The same book copy was listed more than once.')
        return book_copies


class BorrowBatchReturnItemSerializer(serializers.Serializer):
    """One item of a batch-return request: which transaction, and its condition."""

    id = serializers.UUIDField()
    condition = serializers.ChoiceField(
        choices=BorrowTransaction._meta.get_field('book_copy').related_model.CONDITION_CHOICES,
        required=False,
    )


class BorrowBatchReturnSerializer(serializers.Serializer):
    """
    Validates "return several copies at once" — e.g. a librarian
    scanning a stack of books being handed back by one member.
    """

    # Shared across the whole batch — defaults to now in the view if omitted.
    returned_at = serializers.DateTimeField(required=False)
    transactions = BorrowBatchReturnItemSerializer(many=True)

    def validate_transactions(self, transactions):
        if not transactions:
            raise serializers.ValidationError('At least one transaction is required.')
        ids = [item['id'] for item in transactions]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError('The same transaction was listed more than once.')
        return transactions