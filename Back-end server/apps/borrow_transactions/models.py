"""
models.py — BorrowTransaction model

Maps to the existing `borrow_transactions` table. One row = one loan
of one physical BookCopy to one Member, from checkout to return.

SCHEMA BUG TO FIX: your SQL has
    FOREIGN KEY (member_id) REFERENCES members(id)
but `members`' primary key is `member_id`, not `id`. That constraint
would fail to run as written — change it to
`REFERENCES members(member_id)` (same issue exists on `reservations`
and `fines`).
"""

import uuid
from decimal import Decimal

from django.db import models
from django.utils import timezone

from apps.libraries import policy


class BorrowTransaction(models.Model):
    """One loan record: who borrowed what, when it's due, and its state."""

    # gen_random_uuid() equivalent on the Python side.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # String references avoid circular imports between apps.
    # related_name lets you go backwards: some_copy.borrow_transactions.all()
    book_copy = models.ForeignKey(
        'book_copies.BookCopy',
        on_delete=models.CASCADE,
        db_column='book_copy_id',
        related_name='borrow_transactions',
    )
    member = models.ForeignKey(
        'members.Member',
        on_delete=models.CASCADE,
        db_column='member_id',
        related_name='borrow_transactions',
    )

    # FALLBACK loan length, used only when the library hasn't set its own
    # "loan_period_days" (see apps/libraries/policy.py). Kept here because
    # other code and old tests refer to it by this name.
    DEFAULT_LOAN_PERIOD_DAYS = policy.DEFAULT_LOAN_PERIOD_DAYS

    # NOT NULL in SQL, no DB default — save() fills these in if blank.
    borrowed_at = models.DateTimeField()
    due_date = models.DateTimeField()

    # NULL = still out. Non-null = returned.
    returned_at = models.DateTimeField(blank=True, null=True)

    # Plain VARCHAR in SQL (no Postgres ENUM here, unlike book_copies.status) —
    # so `choices` is enforced by Django only, not the database.
    STATUS_ACTIVE = 'active'
    STATUS_RETURNED = 'returned'
    STATUS_OVERDUE = 'overdue'
    STATUS_LOST = 'lost'

    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_RETURNED, 'Returned'),
        (STATUS_OVERDUE, 'Overdue'),
        (STATUS_LOST, 'Lost'),
    ]

    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_ACTIVE)

    # DecimalField, not FloatField — avoids binary rounding errors on money.
    # FALLBACK fine rate, used only when the library hasn't set its own
    # "fine_per_day" (see apps/libraries/policy.py).
    FINE_PER_DAY_LATE = policy.DEFAULT_FINE_PER_DAY
    fine_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))

    # True once a librarian or admin has waived this loan's fine. A fine
    # amount is never edited by hand: it is either waived (0.00) or
    # recalculated from the loan's dates (see corrections.py).
    #
    # WHY A SEPARATE FLAG instead of just writing fine_amount = 0.00:
    # 0.00 alone can't tell "waived" apart from "not late (yet)". The
    # nightly job (fines.py) would see an unreturned, overdue loan with
    # 0.00 and put the fine straight back. With the flag, the job's WHERE
    # clause skips waived loans, and calculate_fine() below returns 0.00
    # for them, so every path agrees.
    #
    # DATABASE: this table is managed = False, so Django does NOT create
    # this column. Run sql/fine_waived.sql on your database first.
    fine_waived = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        managed = False
        db_table = 'borrow_transactions'

        # Documentation only — these indexes already exist in Postgres.
        indexes = [
            models.Index(fields=['book_copy']),   # idx_borrow_book_copy_id
            models.Index(fields=['member']),      # idx_borrow_member_id
            models.Index(fields=['status']),      # idx_borrow_status
            models.Index(fields=['borrowed_at', 'due_date'], name='idx_borrow_dates'),
            # Open loans by due date: the due-soon / overdue reminders and
            # the nightly fine refresh. Partial (only unreturned loans), so
            # it stays small however much history the table holds. Created
            # by sql/borrow_indexes.sql, which also records the measurements.
            models.Index(
                fields=['due_date'],
                condition=models.Q(returned_at__isnull=True),
                name='idx_borrow_open_due',
            ),
        ]

        # At most ONE open loan per copy. Documentation only, like the
        # indexes above (managed = False: Django never creates it). The
        # real index comes from sql/one_open_loan_per_copy.sql.
        #
        # WHY: the views lock the copy before lending it, so the normal
        # flows can't create a second open loan. But nothing in the
        # DATABASE stopped it: an import, a direct SQL fix, or a copy
        # whose status was edited to 'available' by hand while it was
        # out could all add a second open loan, and then "which loan do
        # I return?" has two answers. A unique index makes that
        # impossible from every path, present and future.
        #
        # "Open" = not returned AND active/overdue. A LOST loan is left
        # out on purpose: a lost copy can be found and lent again while
        # the lost loan stays on record (with its fine).
        constraints = [
            models.UniqueConstraint(
                fields=['book_copy'],
                condition=models.Q(returned_at__isnull=True, status__in=['active', 'overdue']),
                name='uq_one_open_loan_per_copy',
            ),
        ]

        ordering = ['-borrowed_at']
        verbose_name = 'Borrow Transaction'
        verbose_name_plural = 'Borrow Transactions'

    def __str__(self):
        return f'{self.member_id} borrowed {self.book_copy_id} ({self.status})'

    def library(self):
        """
        The library this loan belongs to: its COPY's library (the tenant
        rule used everywhere: book_copy__library_id). Callers that handle
        many loans should select_related('book_copy__library'), so this
        costs no query.
        """
        return self.book_copy.library

    def save(self, *args, **kwargs):
        """
        Auto-fills borrowed_at (now) and due_date if not set. The default
        loan length is the LIBRARY's own "loan_period_days" (14 days if it
        hasn't set one). The checkout views normally fill due_date in
        themselves (from the member's already-loaded library, to avoid an
        extra query); this is the safety net for every other path.
        """
        if not self.borrowed_at:
            self.borrowed_at = timezone.now()
        if not self.due_date:
            days = policy.loan_period_days(self.library())
            self.due_date = self.borrowed_at + timezone.timedelta(days=days)
        super().save(*args, **kwargs)

    @property
    def is_overdue(self):
        """True if still out and past due_date. Read-only — doesn't change status."""
        if self.returned_at is not None:
            return False
        return timezone.now() > self.due_date

    @property
    def days_overdue(self):
        """Whole days late, using returned_at if returned else now. Never negative."""
        reference_point = self.returned_at or timezone.now()
        if reference_point <= self.due_date:
            return 0
        return (reference_point - self.due_date).days

    def calculate_fine(self):
        """
        Returns what the fine SHOULD be — doesn't save anything.

        A waived loan's fine is always 0.00. corrections.py relies on this:
        un-waiving sets fine_waived back to False and calls this method,
        which then recalculates the fine from the loan's dates (there is
        no stored "previous amount" to restore).
        """
        if self.fine_waived:
            return Decimal('0.00')
        # The library's own rate ("fine_per_day"), 0.50 if it set none.
        # fines.py does the same arithmetic in SQL for the nightly job;
        # the two must stay in step (a test compares them).
        return self.days_overdue * policy.fine_per_day(self.library())