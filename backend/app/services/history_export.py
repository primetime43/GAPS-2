"""Stream saved gaps in their original order without building a workbook in RAM."""
import csv
import io
import re
from itertools import chain, islice
from tempfile import SpooledTemporaryFile
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from app.services.movie_store import BATCH, Rows

_FORMULA = re.compile(r'[\s\ufeff]*[=+@-]').match
_CHUNK_BYTES = 256 * 1024

_COLUMNS = ('Group', 'Title', 'Year', 'ID', 'Owned')
_SHEET = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
_PACKAGE = 'http://schemas.openxmlformats.org/package/2006/relationships'
_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml'
_INVALID_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')
_SPECIAL_XML = re.compile(r'[&<>\x00-\x08\x0b-\x1f\ufffe\uffff]')


def _rows(entry, language):
    tv = entry.get('mediaType') == 'tv'
    tmdb_tv = tv and entry.get('provider') == 'tmdb'
    identity = 'tvdbId' if tv and not tmdb_tv else 'tmdbId'
    french = language == 'fr'
    gaps = entry['gaps']
    for gap in gaps.iter_records(export=True) if isinstance(gaps, Rows) else gaps:
        group = gap.get('franchiseName' if tv else 'collectionName') or ''
        if tmdb_tv:
            source = gap.get('recommendationSource')
            if not source and group.startswith('Recommended from '):
                source = group.removeprefix('Recommended from ')
            if source:
                group = ('Recommandé à partir de ' if french else 'Recommended from ') + source
            else:
                group = 'Recommandations TMDB' if french else 'TMDB Recommendations'
        year = gap.get('year')
        yield (group, gap.get('name') or '', '' if year is None else str(year),
               gap.get(identity), 'Yes' if gap.get('owned') else 'No')


def _csv_text(value):
    # Quoting alone does not stop spreadsheets from interpreting a formula.
    if isinstance(value, str) and _FORMULA(value):
        return "'" + value
    return value


def csv_chunks(entry, language):
    return csv_rows(_COLUMNS, _rows(entry, language))


def csv_rows(columns, rows):
    buffer = io.StringIO(newline='')
    write = csv.writer(buffer).writerow
    buffer.write('\ufeff')
    write(columns)
    count = 0
    for row in rows:
        # Alphanumeric starts cannot introduce a formula. Keep the full
        # whitespace/BOM check for every other prefix in the generic path.
        if (_standard_row(row) and (not row[0] or row[0][0].isalnum())
                and (not row[1] or row[1][0].isalnum())
                and (not row[2] or row[2][0].isalnum())):
            write(row)
        else:
            write(map(_csv_text, row))
        count += 1
        # StringIO counts characters. Allow four UTF-8 bytes per character
        # and keep a complete CSV record even when one title exceeds the cap.
        if count == BATCH or buffer.tell() >= _CHUNK_BYTES // 4:
            yield buffer.getvalue().encode('utf-8')
            buffer.seek(0)
            buffer.truncate()
            count = 0
    if buffer.tell():
        yield buffer.getvalue().encode('utf-8')


def _standard_row(row):
    """Skip generic cell conversion only for the usual movie/series types."""
    return (isinstance(row, (tuple, list)) and len(row) == 5 and type(row[3]) is int
            and row[4] in ('Yes', 'No') and type(row[0]) is str
            and type(row[1]) is str and type(row[2]) is str)


class _Output:
    """Non-seekable ZIP output, drained between batches."""

    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        chunk = bytes(self.data)
        self.data.clear()
        return chunk


def _row(number, values):
    if (_standard_row(values)
            and not _SPECIAL_XML.search(values[0]) and not _SPECIAL_XML.search(values[1])
            and not _SPECIAL_XML.search(values[2])):
        number = str(number)
        return (f'<row r="{number}">'
                f'<c r="A{number}" t="inlineStr"><is><t xml:space="preserve">{values[0]}</t></is></c>'
                f'<c r="B{number}" t="inlineStr"><is><t xml:space="preserve">{values[1]}</t></is></c>'
                f'<c r="C{number}" t="inlineStr"><is><t xml:space="preserve">{values[2]}</t></is></c>'
                f'<c r="D{number}"><v>{values[3]}</v></c>'
                f'<c r="E{number}" t="inlineStr"><is><t xml:space="preserve">{values[4]}</t></is></c></row>')
    cells = []
    for column, value in zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', values):
        if value is None:
            continue
        ref = f'{column}{number}'
        if type(value) is int:
            cells.append(f'<c r="{ref}"><v>{value}</v></c>')
        else:
            text = escape(_INVALID_XML.sub('', str(value))).replace('\r', '&#13;')
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
    return f'<row r="{number}">{"".join(cells)}</row>'


def _relationships(kind, targets):
    links = ''.join(f'<Relationship Id="rId{i}" Type="{_REL}/{kind}" Target="{path}"/>'
                    for i, path in enumerate(targets, 1))
    return f'<Relationships xmlns="{_PACKAGE}">{links}</Relationships>'


_SHEET_ROWS = 1_048_575  # Leave room for the header.
_SHEET_BYTES = 1 << 30  # Avoid ZIP64 data descriptors unsupported by some readers.


def xlsx_chunks(entry, language):
    return xlsx_rows(_COLUMNS, _rows(entry, language), 'Gaps')


def xlsx_rows(columns, rows, name):
    """Stream inline strings. Write the workbook index once all sheet sizes are known."""
    output = _Output()
    paths = []
    label = escape(name, {'"': '&quot;'})
    rows = iter(rows)
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=1) as book:
        while True:
            first = next(rows, None)
            if first is None and paths:
                break
            paths.append(f'worksheets/sheet{len(paths) + 1}.xml')
            with book.open('xl/' + paths[-1], 'w') as sheet:
                sheet.write(f'<worksheet xmlns="{_SHEET}"><sheetData>{_row(1, columns)}'.encode())
                written = 0
                data = bytearray()
                source = chain((first,), rows) if first is not None else ()
                for number, row in enumerate(islice(source, _SHEET_ROWS), 1):
                    data.extend(_row(number + 1, row).encode())
                    if number % BATCH == 0 or len(data) >= _CHUNK_BYTES:
                        sheet.write(data)
                        written += len(data)
                        data.clear()
                        if output.data:
                            yield output.drain()
                        if written >= _SHEET_BYTES:
                            break
                if data:
                    sheet.write(data)
                sheet.write(b'</sheetData></worksheet>')
        sheets = ''.join(f'<sheet name="{label}{"" if i == 1 else " " + str(i)}" sheetId="{i}" r:id="rId{i}"/>'
                         for i in range(1, len(paths) + 1))
        overrides = ''.join(f'<Override PartName="/xl/{path}" ContentType="{_MIME}.worksheet+xml"/>'
                        for path in paths)
        book.writestr('[Content_Types].xml',
                      '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                      f'<Override PartName="/xl/workbook.xml" ContentType="{_MIME}.sheet.main+xml"/>'
                      f'{overrides}</Types>')
        book.writestr('_rels/.rels', _relationships('officeDocument', ['xl/workbook.xml']))
        book.writestr('xl/workbook.xml', f'<workbook xmlns="{_SHEET}" xmlns:r="{_REL}">'
                      f'<sheets>{sheets}</sheets></workbook>')
        book.writestr('xl/_rels/workbook.xml.rels', _relationships('worksheet', paths))
    yield output.drain()


def export_file(columns, rows, extension, sheet):
    """Finish a filtered export before releasing its index and serving the file."""
    chunks = csv_rows(columns, rows) if extension == 'csv' else xlsx_rows(columns, rows, sheet)
    output = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        output.writelines(chunks)
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
    finally:
        chunks.close()
