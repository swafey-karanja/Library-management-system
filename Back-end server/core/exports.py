"""
core/exports.py — shared machinery for the CSV / JSON export endpoints.

Used by BorrowTransactionExportView (borrow_transactions) and
BookCopyExportView (book_copies). Before this file, the book-copy export
had its own streaming code and the borrow export had none, so the two
behaved differently. Putting it here gives every export the same four
properties:

1. STREAMED, NOT BUILT IN MEMORY
   The old borrow export did `serializer.data` on the whole queryset: every
   loan became a Python dict in a list before the first byte was sent, so a
   big library could exhaust the server's memory. Now rows are read from
   the database in chunks (.iterator(chunk_size=...)), turned into one line
   of output each, and sent straight away (StreamingHttpResponse). Peak
   memory is one chunk, however big the export.

2. SAFE TO OPEN IN EXCEL / GOOGLE SHEETS ("CSV formula injection")
   A spreadsheet treats a cell that starts with = + - @ (or a tab / carriage
   return) as a FORMULA. A member who registers with the name
   =HYPERLINK("http://evil","Click") would get a live link (or worse) in
   the librarian's spreadsheet. Such cells are prefixed with a single quote
   ('), which makes the spreadsheet show them as plain text.

3. A UTF-8 BOM at the start of the CSV, so Excel on Windows reads accented
   names correctly instead of guessing the wrong encoding.

4. A ROW CAP (MAX_EXPORT_ROWS). An unfiltered export of everything could
   run for a very long time and tie up a server worker. Above the cap the
   request is refused with a 400 BEFORE anything is streamed (once
   streaming starts, an error can no longer be turned into a clean
   response), asking the caller to filter.

And one fix every export view needs: see ExportViewMixin.perform_content_negotiation
for why `?format=csv` used to give a 404.
"""
import csv
import io

from django.http import StreamingHttpResponse
from rest_framework import status
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

# Most rows one export may contain. Read through the module (exports.MAX_EXPORT_ROWS)
# so tests can lower it.
MAX_EXPORT_ROWS = 10_000

# Rows fetched from the database per round trip while streaming. Bigger =
# fewer round trips but more memory per chunk; 500 is a good balance.
ITERATOR_CHUNK_SIZE = 500

# First characters that make a spreadsheet treat a cell as a formula.
CSV_INJECTION_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def csv_safe(value):
    """Prefix a formula-looking text cell with ' so spreadsheets show it as text."""
    if isinstance(value, str) and value and value[0] in CSV_INJECTION_PREFIXES:
        return "'" + value
    return value


def csv_line(values):
    """
    One CSV row as a string, using csv.writer's quoting rules (commas,
    quotes and newlines inside a value are escaped correctly). A small
    StringIO per row keeps memory at one row.
    """
    buffer = io.StringIO()
    csv.writer(buffer).writerow(values)
    return buffer.getvalue()


class ExportViewMixin:
    """
    Mix into a GenericAPIView that sets queryset / serializer_class /
    filter_backends and an EXPORT_FIELDS list (columns, in order), plus
    EXPORT_FILENAME (without extension). Then:

        def get(self, request, *args, **kwargs):
            return self.export(request)
    """

    EXPORT_FIELDS = []
    EXPORT_FILENAME = 'export'

    def perform_content_negotiation(self, request, force=False):
        """
        Bypass DRF's Accept-header / `?format=` negotiation.

        WHY: DRF's own APIView.initial() reads the query parameter named
        `format` and uses it to pick a RENDERER (JSON or the browsable API).
        "csv" matches neither, so DRF raised a 404 before our get() ever
        ran: `?format=csv` could never work. These views decide the format
        themselves from the same parameter and only use a DRF Response for
        the 400 error cases, so a fixed renderer is all they need.
        """
        return (self.renderer_classes[0](), self.renderer_classes[0].media_type)

    def export(self, request):
        """Validate the format and the size, then stream the file."""
        queryset = self.filter_queryset(self.get_queryset())

        export_format = request.query_params.get('format', 'csv').lower()
        if export_format not in ('csv', 'json'):
            return Response(
                {'detail': f"Unsupported format '{export_format}'. Use 'csv' or 'json'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The cap is checked with one cheap COUNT before streaming starts.
        # Imported via the module name so tests can patch MAX_EXPORT_ROWS.
        from core import exports
        row_count = queryset.count()
        if row_count > exports.MAX_EXPORT_ROWS:
            return Response(
                {
                    'detail': (
                        f'This export would contain {row_count} rows; the limit is '
                        f'{exports.MAX_EXPORT_ROWS}. Add a filter (status, dates, member...) '
                        'to narrow it down.'
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if export_format == 'csv':
            response = StreamingHttpResponse(self._stream_csv(queryset), content_type='text/csv; charset=utf-8')
        else:
            response = StreamingHttpResponse(self._stream_json(queryset), content_type='application/json; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{self.EXPORT_FILENAME}.{export_format}"'
        return response

    def _rows(self, queryset):
        """
        One serialized dict per object, read from the database in chunks.
        .iterator() keeps select_related, so the related rows (member,
        book...) come in the same query: no extra query per row, as long as
        the view's queryset select_related()s what its serializer reads.
        """
        # ONE serializer for the whole export, reused for every row.
        #
        # WHY: a ModelSerializer is expensive to SET UP and cheap to USE.
        # The first time it is used it works out its fields by inspecting
        # the model (types, choices, max lengths...), which costs far more
        # than turning one row into a dict. The old code wrote
        # `serializer_class(obj).data` per row, so that setup ran once PER
        # ROW: 5,000 book copies took 1.6 s although the database needed
        # only 20 ms. to_representation(obj) is exactly what `.data` calls
        # inside, so the output is identical; the setup now happens once
        # (about 15x faster). See ExportSerializerReuseTests.
        serializer = self.get_serializer_class()(context=self.get_serializer_context())
        for obj in queryset.iterator(chunk_size=ITERATOR_CHUNK_SIZE):
            yield serializer.to_representation(obj)

    def _stream_csv(self, queryset):
        yield '﻿'                              # BOM: see module docstring, point 3
        yield csv_line(self.EXPORT_FIELDS)
        for row in self._rows(queryset):
            yield csv_line([csv_safe(row.get(field, '')) for field in self.EXPORT_FIELDS])

    def _stream_json(self, queryset):
        # A JSON array written by hand, one object at a time, so it can be
        # streamed. JSONRenderer handles the UUID / datetime / Decimal values.
        # Each object is the full serializer output (as before); EXPORT_FIELDS
        # only fixes the CSV columns.
        renderer = JSONRenderer()
        yield '['
        for index, row in enumerate(self._rows(queryset)):
            if index:
                yield ','
            yield renderer.render(row)
        yield ']'
