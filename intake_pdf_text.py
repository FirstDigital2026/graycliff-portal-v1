"""Isolated text reader used for incoming map and work-order evidence."""
import io
import re
import sys

import pypdfium2
from pypdf import PdfReader


LAYOUT_FORM = re.compile(
    r'\b(?:work\s+order\s*#|work\s+order\s+details|notice\s+to\s+proceed|'
    r'purchase\s+order|job\s+address\s+site\s+contact)\b', re.I
)
MAX_PAGES = 150
MAX_CHARACTERS = 2_000_000


def read_text(raw):
    pieces = []
    document = pypdfium2.PdfDocument(raw)
    try:
        if len(document) > MAX_PAGES:
            return ''
        size = 0
        for i in range(len(document)):
            page = document[i]
            try:
                text_page = page.get_textpage()
                try:
                    text = text_page.get_text_bounded()
                finally:
                    text_page.close()
            finally:
                page.close()
            size += len(text)
            if size > MAX_CHARACTERS:
                return ''
            pieces.append(text)
    finally:
        document.close()
    plain = '\n'.join(pieces).replace('\r\n', '\n')
    # Existing work-order readers use the positions of the address/contact
    # columns. Technical prints only need their text and line boundaries.
    if not LAYOUT_FORM.search(plain):
        return plain
    layout = []
    size = 0
    for page in PdfReader(io.BytesIO(raw)).pages:
        text = page.extract_text(extraction_mode='layout') or ''
        size += len(text)
        if size > MAX_CHARACTERS:
            return ''
        layout.append(text)
    return '\n'.join(layout)


def map_site_annotations(raw, *, design=False):
    """Read only bounded FreeText map site/node labels, not PDF actions."""
    reader = PdfReader(io.BytesIO(raw))
    if len(reader.pages) > MAX_PAGES:
        return ''
    labels = []
    seen = 0
    for page in reader.pages:
        for ref in page.get('/Annots', []):
            seen += 1
            if seen > 500:
                return ''
            ann = ref.get_object()
            if str(ann.get('/Subtype')) != '/FreeText':
                continue
            text = str(ann.get('/Contents', '')).replace('\r\n', '\n').replace('\r', '\n').strip()
            if design:
                compact = ' '.join(text.split())
                if len(compact) <= 160 and re.fullmatch(
                        r'\d{7,12} (?:BEFORE|AFTER) (?:NODE *: *|NODE )?\d[A-Z]\d{1,3}E '
                        r'(?:INSTANCE *: *|INSTANCE )?[A-Z]{3,8} PAGE \d+ *(?:OF|/) *\d+', compact, re.I):
                    labels.append(compact.upper())
                continue
            if len(text) <= 250 and re.fullmatch(r'\d{1,6}[^\n]{3,150},[ \t]*SC[ \t]+\d{5}[ \t]*\n[ \t]*Node[ \t:#-]+\d[A-Z]\d{1,3}E', text, re.I):
                labels.append(text)
    return '\n\n'.join(labels)


def apply_reader_limit(resource):
    # Respect tighter process/container limits. Trying to raise an inherited
    # hard limit raises ValueError and makes every input appear unreadable.
    maximum = 320 * 1024 * 1024
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    bound = min(n for n in (maximum, hard, soft) if n != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_AS, (bound, bound))


if __name__ == '__main__':
    if sys.platform == 'linux':
        import resource
        apply_reader_limit(resource)
    raw = sys.stdin.buffer.read()
    if '--design-labels' in sys.argv:
        result = map_site_annotations(raw, design=True)
    else:
        result = map_site_annotations(raw) if '--map-site-labels' in sys.argv else read_text(raw)
    sys.stdout.buffer.write(result.encode('utf-8'))

