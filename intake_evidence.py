"""Read corroborating identifiers and locations from supported customer files."""
import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib

from financial_spreadsheets import normalized
import graph_import as graph


FORM_FIELDS = {
    'B3': 'construction sro referral go 95 128',
    'D5': 'address',
    'L5': 'city state zip',
    'L6': 'prism id',
    'L10': 'job type',
}
PRISM = re.compile(r'\bPRISM(?:[ \t]+ID)?[ \t:#-]*(\d{7,12})(?!\d)', re.I)
CCR_PHASES = re.compile(r'\bCCR[ \t_-]*(?:PH(?:ASE)?[ \t_-]*)?(\d+)[ \t]*(?:&|AND|-)[ \t]*(\d+)\b', re.I)


def _worksheet_fields(raw):
    """Read the known Project Info sheet without loading images or executing Excel."""
    with zipfile.ZipFile(io.BytesIO(raw)) as book:
        names = set(book.namelist())
        required = {'docProps/core.xml', 'xl/workbook.xml', 'xl/worksheets/sheet1.xml'}
        if not required <= names:
            return {}
        required |= {'xl/sharedStrings.xml'} & names
        if sum(book.getinfo(name).file_size for name in required) > 2_000_000:
            return {}
        creator = ET.fromstring(book.read('docProps/core.xml')).findtext('{*}creator', '')
        if not re.fullmatch(r'[^@\s]+@(?:charter|spectrum)\.com', creator.strip(), re.I):
            return {}
        first_sheet = ET.fromstring(book.read('xl/workbook.xml')).find('.//{*}sheet')
        if first_sheet is None or first_sheet.get('name', '').casefold() != 'project info':
            return {}
        # Verify the sheet relationship before interpreting the fixed cells.
        relkey = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
        rels_path = 'xl/_rels/workbook.xml.rels'
        if rels_path not in names or book.getinfo(rels_path).file_size > 100_000:
            return {}
        links = ET.fromstring(book.read(rels_path))
        links = {link.get('Id'):link.get('Target', '') for link in links}
        path = links.get(first_sheet.get(relkey),'').lstrip('/')
        if path not in ('worksheets/sheet1.xml','xl/worksheets/sheet1.xml'):
            return {}
        strings = []
        if 'xl/sharedStrings.xml' in names:
            strings = [''.join(entry.itertext()) for entry in ET.fromstring(book.read('xl/sharedStrings.xml'))]
        wanted = set(FORM_FIELDS) | {'E5','M5','M6','M10'}
        cells = {}
        for cell in ET.fromstring(book.read('xl/worksheets/sheet1.xml')).findall('.//{*}c'):
            ref = cell.get('r')
            if ref not in wanted or cell.find('{*}f') is not None:
                continue
            value = cell.findtext('{*}v', '')
            if cell.get('t') == 's' and value:
                value = strings[int(value)]
            elif cell.get('t') == 'inlineStr':
                element = cell.find('{*}is')
                value = ''.join(element.itertext()) if element is not None else ''
            cells[ref] = value.strip()
        if any(normalized(cells.get(ref,'')) != label for ref,label in FORM_FIELDS.items()):
            return {}
        return cells


def charter_crq_site(attachments, documents, street, pid):
    """Require the same street on a Charter workbook and a marked map."""
    if not (street and pid):
        return ''
    street_key = normalized(street)
    sources = [(name, text) for name, text in documents
               if re.search(r'\bmagellan\b', name, re.I)
               and re.search(r'(?<![a-z0-9])'+re.escape(street_key)+r'(?![a-z0-9])', normalized(text))]
    if not sources:
        return ''
    cities = set()
    workbook_ids = set()
    for file in attachments:
        if file.get('isInline') or not str(file.get('name','')).lower().endswith('.xlsx'):
            continue
        decoded = graph.attachment_bytes(file)
        if not decoded or len(decoded[2]) > 10_000_000:
            continue
        try:
            info = _worksheet_fields(decoded[2])
        except (zipfile.BadZipFile, ET.ParseError, IndexError, TypeError, ValueError, OSError, RuntimeError, NotImplementedError, zlib.error):
            continue
        if not info.get('M10') or normalized(info.get('E5','')) != street_key:
            continue
        city = re.fullmatch(r"([A-Z][A-Z .'-]{1,34}),[ \t]*(SC|NC)[ \t]+\d{5}(?:-\d{4})?", info.get('M5',''), re.I)
        if not city:
            continue
        cities.add(city[1].strip().title())
        if re.fullmatch(r'\d{7,12}', info.get('M6','')):
            workbook_ids.add(info['M6'])
    if not cities:
        return ''
    ids = workbook_ids | {match for _, text in sources for match in PRISM.findall(text)}
    if ids - {pid}:
        raise ValueError(f'Email PID {pid} conflicts with work package PRISM {", ".join(sorted(ids - {pid}))}. Confirm the correct PID and marked map.')
    if len(cities) != 1:
        raise ValueError('Charter workbooks disagree on the city for this address. Confirm the correct work location.')
    return next(iter(cities)) if ids == {pid} else ''


def charter_project_site(subject, documents, cities):
    """Find one explicit city on a customer plan for the same project phases."""
    phases = CCR_PHASES.search(subject)
    if not phases:
        return ''
    names = '|'.join(re.escape(city) for city in sorted(cities, key=lambda city: (-len(city), city)))
    location = re.compile(
        r'(?im)^[^\r\n]*(?:\bCORRIDOR\b|\bPROJECT LOCATION\b)[ \t,:-]*(' + names +
        r')[ \t,]+(?:SC|NC)(?:[ \t]+\d{5})?[ \t]*$'
    )
    verified = set()
    for name, text in documents:
        cover = '\n'.join(text.splitlines()[:80])
        references = {m.groups() for m in CCR_PHASES.finditer(name+'\n'+cover)}
        if phases.groups() not in references:
            continue
        if not re.search(r'\b(?:Charter Communications|Spectrum)\b', cover, re.I):
            continue
        verified.update(m[1].strip().title() for m in location.finditer(cover))
    if len(verified) > 1:
        raise ValueError('Charter project plans disagree on the city. Confirm the correct project limits.')
    return next(iter(verified), '')
