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


def _first_sheet_cells(book):
    names = set(book.namelist())
    inputs = {'xl/worksheets/sheet1.xml'} | ({'xl/sharedStrings.xml'} & names)
    if not inputs <= names or sum(book.getinfo(name).file_size for name in inputs) > 2_000_000:
        return {}
    strings = []
    if 'xl/sharedStrings.xml' in names:
        strings = [''.join(entry.itertext()) for entry in ET.fromstring(book.read('xl/sharedStrings.xml'))]
    cells = {}
    for cell in ET.fromstring(book.read('xl/worksheets/sheet1.xml')).findall('.//{*}c'):
        ref = cell.get('r')
        if not ref or cell.find('{*}f') is not None:
            continue
        value = cell.findtext('{*}v', '')
        if cell.get('t') == 's' and value:
            value = strings[int(value)]
        elif cell.get('t') == 'inlineStr':
            element = cell.find('{*}is')
            value = ''.join(element.itertext()) if element is not None else ''
        cells[ref] = value.strip()
    return cells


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
        cells = _first_sheet_cells(book)
        if any(normalized(cells.get(ref,'')) != label for ref,label in FORM_FIELDS.items()):
            return {}
        return cells


def _charter_workbooks(attachments, street):
    if not street:
        return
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
        if info.get('M10') and normalized(info.get('E5','')) == normalized(street):
            yield info


def _workbook_crqs(attachments, street):
    found = set()
    for info in _charter_workbooks(attachments, street):
        for ref, label in info.items():
            if match := PRINT_FIELDS['crq_id'].fullmatch(label):
                found.add(match[1])
            elif re.fullmatch(r'CRQ(?: ID| number| no\.?)?[ #:]*', label, re.I):
                if cell := re.fullmatch(r'([A-Y])(\d+)', ref):
                    value = info.get(chr(ord(cell[1])+1)+cell[2], '')
                    if re.fullmatch(r'\d{6,15}', value):
                        found.add(value)
    return found


PRINT_FIELDS = {
    'pid': re.compile(r'\b(?:PRISM|PID)(?:[ \t]+ID)?[ \t:#-]*(\d{7,12})\b', re.I),
    'crq_id': re.compile(r'\bCRQ(?:[ \t]+(?:ID|number|no\.?))?[ \t:#-]*(\d{6,15})\b', re.I),
    'wo': re.compile(r'\b(?:Work[ \t]+Order|WO)(?:[ \t]+(?:ID|number|no\.?))?[ \t:#-]*(\d{6,12})\b', re.I),
}
MAP_FILE = re.compile(r'\b(?:magellan|map|redline|marked|design|print|before fiber|after fiber)\b', re.I)
CRQ_FILE = re.compile(r'\b(?:CRQ|change request|MOP|maintenance window)\b', re.I)
MAP_ADDRESS = re.compile(r"(?im)^[ \t]*(?:job|work|service|site|project)[ \t]+address[ \t]*:[ \t]*(\d{1,6}[^\r\n,]{3,90})(?:,[ \t]*([A-Za-z .'-]+?)[ \t,]+(?:SC|NC)\b)?")


def printed_identifiers(documents, street, supplied, attachments=(), *, allow_single_labeled_map=False):
    """Use labeled values from the map for this job, then its CRQ paperwork."""
    maps = {kind: set() for kind in PRINT_FIELDS}
    paperwork = set()
    locations = {}
    for filename, text in documents:
        name = re.sub(r'[_-]', ' ', filename)
        is_map = bool(MAP_FILE.search(name))
        if not (is_map or CRQ_FILE.search(name)):
            continue
        matches = {kind: set(reco.findall(text)) for kind, reco in PRINT_FIELDS.items()}
        same_street = bool(street and re.search(r'\b'+re.escape(normalized(street))+r'\b', normalized(text)))
        same_id = any(supplied.get(kind, '').removeprefix('CRQ') in values for kind, values in matches.items())
        sites = {normalized(m[1]): (m[1].strip(), (m[2] or '').strip().title())
                 for m in MAP_ADDRESS.finditer(text)}
        if not same_street and not (is_map and (same_id or (allow_single_labeled_map and sites))):
            continue
        if is_map:
            for kind, values in matches.items():
                maps[kind].update(values)
            locations.update(sites)
        else:
            paperwork.update(matches['crq_id'])
    result = {}
    for kind, values in maps.items():
        candidates = values or ((paperwork | _workbook_crqs(attachments, street)) if kind == 'crq_id' else set())
        if len(candidates) > 1:
            raise ValueError(f'Matching attachments disagree on {kind}: {", ".join(sorted(candidates))}. Confirm the correct map or CRQ paperwork.')
        if candidates:
            result[kind] = ('CRQ' if kind == 'crq_id' else '') + next(iter(candidates))
    if len(locations) > 1:
        raise ValueError('Matching maps show different labeled job addresses.')
    if locations:
        address, city = next(iter(locations.values()))
        result['address'] = address
        if city:
            result['city'] = city
    return result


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
    for info in _charter_workbooks(attachments, street):
        city = re.fullmatch(r"([A-Z][A-Z .'-]{1,34}),[ \t]*(SC|NC)[ \t]+\d{5}(?:-\d{4})?", info.get('M5',''), re.I)
        if not city:
            continue
        cities.add(city[1].strip().title())
        if re.fullmatch(r'\d{7,12}', info.get('M6','')):
            workbook_ids.add(info['M6'])
    if not cities:
        return ''
    map_ids = {match for _, text in sources for match in PRISM.findall(text)}
    ids = map_ids or workbook_ids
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


def charter_project_title(subject, documents, city):
    """Expand a phase-only project label using a matching plan's relocation heading."""
    phases = CCR_PHASES.fullmatch(re.sub(r'^\s*\d{7,12}\s+', '', subject).strip())
    if not phases or not city:
        return ''
    # A project can cross many streets. Never select a street from a list of
    # map labels, a filename alone or a different project's corridor.
    suffix = r'(?:RD|ROAD|ST|STREET|AVE|AVENUE|DR|DRIVE|BLVD|BOULEVARD|HWY|HIGHWAY)'
    heading = re.compile(CCR_PHASES.pattern + r"[ \t]+([A-Z][A-Z .'-]{0,60}?)[ \t]+"
                         + suffix + r'\.?[ \t]+RELOCATION(?=[ \t]*(?:$|[-–—]))', re.I)
    titles = set()
    for name, text in documents:
        lines = [' '.join(line.split()) for line in text.splitlines()[:80]]
        cover = '\n'.join(lines)
        refs = {m.groups() for m in CCR_PHASES.finditer(name+'\n'+cover)}
        if not refs:
            continue
        if refs != {phases.groups()}:
            return ''
        if not re.search(r'\b(?:Charter Communications|Spectrum)\b', cover, re.I):
            continue
        for line in lines:
            match = heading.match(line)
            if not match:
                continue
            street = match[3].strip()
            label = re.escape(street)
            prefix = CCR_PHASES.match(name)
            if (not prefix or not name.lower().endswith('.pdf')
                    or not re.match(r'[ _-]+'+label+r'(?: +'+suffix+r'\.?)? +RELOCATION\b',
                                    name[prefix.end():], re.I)
                    or not re.search(r'^'+label+r' +'+suffix+r'\.? +[-–—] +[^\n]*\bCORRIDOR[ ,:-]+'
                                     +re.escape(city)+r'[ ,]+(?:SC|NC)(?: +\d{5})?$', cover, re.M | re.I)):
                return ''
            titles.add(f'CCR Phase {phases[1]} & {phases[2]} – {street.title()} Relocation')
    return next(iter(titles)) if len(titles)==1 else ''


def greenfield_packet_city(project_id, attachments):
    """Verify a numbered TWSC packet using the BOM and service-address roster."""
    files = [(str(a.get('name') or '').strip().upper(), a) for a in attachments
             if isinstance(a, dict) and not a.get('isInline')]
    maps = (a for name,a in files if re.fullmatch(re.escape(project_id)+r'[_ -](?:BEFORE|AFTER)[_ -]FIBER(?:[ _-]\d+)?\.PDF', name))
    if not any(decoded[2].startswith(b'%PDF-') for a in maps if (decoded := graph.attachment_bytes(a))):
        return ''
    sheets = []
    for role in ('BOM', 'HAF'):
        matches = [a for name,a in files if name == f'{project_id}_{role}_FIBER.XLSX']
        if len(matches) != 1:
            return ''
        decoded = graph.attachment_bytes(matches[0])
        if not decoded or len(decoded[2]) > 5_000_000:
            return ''
        try:
            with zipfile.ZipFile(io.BytesIO(decoded[2])) as book:
                sheets.append(_first_sheet_cells(book))
        except (zipfile.BadZipFile, ET.ParseError, IndexError, TypeError, ValueError, OSError, RuntimeError, NotImplementedError, zlib.error):
            return ''
    bom, homes = sheets
    if bom.get('A1','').upper() != 'POLYGON' or bom.get('B1','').upper() != 'SPECFILE':
        return ''
    specfiles = {value.casefold() for ref,value in bom.items()
                 if ref.startswith('B') and ref != 'B1' and value and ref[1:].isdigit()}
    if specfiles != {'twsc'}:
        return ''
    if homes.get('L1','').upper() != 'CITY NAME' or homes.get('M1','').upper() != 'STATE CODE':
        return ''
    sites = {(value.casefold(), homes.get('M'+ref[1:],'').upper())
             for ref,value in homes.items()
             if ref.startswith('L') and ref != 'L1' and value and ref[1:].isdigit()}
    if len(sites) != 1:
        return ''
    city, state = sites.pop()
    return city.title() if state == 'SC' else ''


def subdivision_order(message, attachments, documents):
    """Identify a site-wide splice using its named development, hub and node."""
    import intake_assignment as assignments
    subject = str(message.get('subject') or '')
    header = re.fullmatch(r'\s*(?:FW|FWD):\s*(?:\[EXTERNAL\]\s*)?(?:Fiber Verification For\s*:\s*)?'
                          r'Work Order for ([A-Za-z][\w .-]{2,50}?) Sub(?:division)?\s+PID\s*#?\s*(\d{7,12})\s*',
                          subject, re.I)
    if not header or not assignments.trusted(message) or not assignments.job_mailbox(message):
        return None
    name, pid = header.groups()
    direct, forwarded = assignments.current(message)
    if (not forwarded or not assignments.assignment_allowed(subject, direct+' '+forwarded)
            or not re.search(r'\bsplic(?:e|ed|ing)\b', direct, re.I) or not re.search(r'\bnode\b', direct, re.I)
            or re.search(r'\b(?:pending|wait|once|if|not ready|CRQ|hold|stand by)\b', direct, re.I)
            or any(assignments.FORM_IDS.search(text) for _,text in documents)):
        return None
    files = {a.get('name') or '':a for a in attachments if not a.get('isInline')}
    packages = {m[1] for f in files if (m:=re.search(
        r'(?:^|_)(\d{7,12})_FINAL[_ ](?:RE)?DESIGN[_ ]FIBER(?: \(\d+\))?\.zip$', f, re.I))}
    books = [a for f,a in files.items() if f.casefold().endswith('.xlsx')]
    if packages != {pid} or len(books) != 1:
        return None
    decoded = graph.attachment_bytes(books[0])
    if not decoded or len(decoded[2]) > 5000000:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(decoded[2])) as book:
            info = _first_sheet_cells(book)
    except (zipfile.BadZipFile, ET.ParseError, IndexError, TypeError, ValueError, OSError, RuntimeError, NotImplementedError, zlib.error):
        return None
    if (info.get('A1') != 'FIBER REQUEST FORM' or info.get('A8') != 'Business Name:'
            or normalized(info.get('B8','')) != normalized(name) or info.get('A17') != 'Hub'
            or info.get('B6','') not in ('',pid)):
        return None
    hub = re.fullmatch(r'([A-Za-z ]+?)\s+[A-Z]{4}SC[A-Z0-9]{2,5}', info.get('B17',''))
    if not hub or not assignments.market(hub[1]):
        return None
    nodes = set()
    for filename, text in documents:
        if filename not in files or not re.search(r'\bmatrix\.pdf$', filename, re.I):
            continue
        match = re.match(r'(\d[A-Z]\d{2,3}E)\b', filename, re.I)
        if not match or not re.search(r'\b'+re.escape(match[1])+r'(?![A-Z0-9])', text, re.I):
            return None
        nodes.add(match[1].upper())
    if len(nodes) != 1:
        return None
    address = name+' Subdivision '+nodes.pop()[:-1]
    return dict(pid=pid, wo='', market=assignments.market(hub[1]), address=address, city='', type='Standard',
                subject=subject, body=graph._plain_text(message['body']['content']), ntp_due='', incident_id='',
                verified_work_package=True, crq_id='')
