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


if __name__ == '__main__':
    if sys.platform == 'linux':
        import resource
        maximum = 320 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (maximum, maximum))
    sys.stdout.buffer.write(read_text(sys.stdin.buffer.read()).encode('utf-8'))
