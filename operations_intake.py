"""Dedicated mailbox intake into the existing operational area sheets.

Uses existing Render credentials; never exports them to WordPress or the browser.
Only the original graycliff Render service consumes the mailbox.
"""
from __future__ import annotations
import hashlib
import json
import os
import re
import threading
from weakref import WeakValueDictionary
import sqlite3
import urllib.request
import urllib.parse
import email
import email.policy
import mimetypes
import io
import zipfile
import base64
import itertools
import secrets
import tempfile
import subprocess
import sys
import traceback
from pathlib import Path, PurePosixPath
from smartsheet_api import BASE_URL, INTEGRATION_SOURCE
from pypdf import PdfReader
from datetime import date, datetime, timedelta, timezone
import graph_import as graph
import intake_formats as formats
import intake_evidence as evidence
import intake_assignment as assignments
from intake_guards import GuardReview, check_match
import email_deadlines
import intake_schedule

AREA = {'Florence': 2515846899388292, 'Columbia': 8067039099834244}
SEARCH_SHEETS = {**AREA, 'History':3889686678294404}
LEDGER = 'Graycliff Email Intake'
GUARD = threading.Lock()
JOB_WRITE_GUARD = threading.Lock()
MESSAGE_GUARDS = WeakValueDictionary()
MESSAGE_GUARDS_LOCK = threading.Lock()


def message_guard(key):
    # Callers retain a strong reference while holding or waiting for the lock.
    with MESSAGE_GUARDS_LOCK:
        guard = MESSAGE_GUARDS.get(key)
        if guard is None:
            guard = MESSAGE_GUARDS[key] = threading.Lock()
        return guard


def matching_filename_city(address, attachments, cities):
    """Accept one known city adjacent to the same full street address."""
    city_names = '|'.join(re.escape(city) for city in sorted(cities, key=lambda city: (-len(city), city)))
    street = re.compile(r'\b(' + formats.STREET + r')\b', re.I)
    before = re.compile(r'\b(' + city_names + r')[\s,.-]+$', re.I)
    after = re.compile(r'^[\s,.-]+(' + city_names + r')\b', re.I)
    expected = normalized_address(address)
    matched = set()
    for attachment in attachments:
        filename = PurePosixPath(str(attachment.get('name') or '').replace('\\', '/'))
        if filename.suffix.lower() not in {'.pdf', '.zip', '.xlsx', '.xls', '.xlsm', '.docx', '.dwg', '.kmz'}:
            continue
        name = filename.stem.replace('_', ' ')
        for site in street.finditer(name):
            if normalized_address(site[1]) != expected:
                continue
            for city in (before.search(name[:site.start()]), after.match(name[site.end():])):
                if city:
                    matched.add(city[1].casefold())
    return next(iter(matched)).title() if len(matched) == 1 else ''


EXTRA = ['Portal Project ID', 'Portal Work Order', 'Portal NTP Due Date',
         'Portal Intake Key', 'Portal Job Type', 'Portal Incident ID',
         'Portal Claimed By', 'Assigned Technician', 'Portal Assigned At',
         'Portal Email Threads', 'Portal Email Updated At','Portal Field Document Review','Portal CRQ ID',
         'Portal Email Due Date', 'Portal Email Due Updated At', 'Portal Email Due Source', 'Portal Email Due Instruction']

def now():
    return datetime.now(timezone.utc).isoformat()

def internal_due(original):
    return (date.fromisoformat(original) - timedelta(days=1)).isoformat() if original else ''

def vals(sheet, row):
    columns = {str(c['id']): c['title'] for c in sheet['columns']}
    values = {columns.get(str(c['columnId']), ''): c.get('value', c.get('displayValue', '')) for c in row.get('cells', [])}
    # TEXT_NUMBER cells may return an integral ID as 7021433.0.
    # Normalize only integral forms; genuinely different IDs still conflict.
    for name in ('Portal Project ID', 'Portal Work Order'):
        value = str(values.get(name) or '').strip()
        values[name] = re.sub(r'^(\d+)\.0+$', r'\1', value)
    return values

def write(store, sid, values, rid=None):
    # Mutation timeouts are ambiguous. Never blindly retry a row creation.
    sheet = store.get_sheet(sid, force=True)
    cols = {c['title']: c['id'] for c in sheet['columns']}
    cells = [{'columnId': cols[k], 'value': v, 'strict': False} for k,v in values.items() if k in cols]
    row = {'id': rid, 'cells': cells} if rid else {'toBottom': True, 'cells': cells}
    result = store._request('PUT' if rid else 'POST', f'/sheets/{sid}/rows', body=[row], retries=1)
    store.invalidate(f'sheet:{sid}')
    return result['result'][0]

def ensure_columns(store, sid, names):
    sheet = store.get_sheet(sid, force=True)
    existing = {c['title'] for c in sheet['columns']}
    add = [{'title': n, 'type': 'TEXT_NUMBER', 'index': len(existing)} for n in names if n not in existing]
    if add:
        store._request('POST', f'/sheets/{sid}/columns', body=add, retries=1)
        store.invalidate(f'sheet:{sid}')
    return store.get_sheet(sid, force=True)

def ledger_id(store):
    sheets = [s for s in store.list_sheets() if s['name'] == LEDGER]
    if len(sheets) > 1:
        raise RuntimeError('Duplicate intake sheets require office review.')
    if sheets:
        return sheets[0]['id']
    columns = [{'title': 'Message Key', 'type': 'TEXT_NUMBER', 'primary': True}]
    columns += [{'title': n, 'type': 'TEXT_NUMBER'} for n in ['Subject','Received At','State','Detail','Job Key','Last Checked']]
    return store._request('POST','/sheets', body={'name': LEDGER, 'columns': columns}, retries=1)['result']['id']

def audit(store, sid, key, **values):
    sheet = store.get_sheet(sid, force=True)
    found = [r for r in sheet.get('rows',[]) if str(vals(sheet,r).get('Message Key','')) == key]
    return write(store,sid,{'Message Key':key,'Last Checked':now(),**values},found[0]['id'] if found else None)

def category_for_subject(subject):
    # Planned CRQ/night maintenance stays distinct even when its purpose is
    # repairing low light. A night-time emergency alone is still an outage.
    if re.search(r'\bCRQ\s*[-#:]?\s*\d*\b|\b(?:night(?:time)?\s+(?:work|maintenance)|maintenance\s+window)\b',subject,re.I):
        return 'CRQ'
    if re.search(r'\b(?:no[ -]+light|low[ -]+light|down(?:ed)?[ -]+fiber|outage|request map location|emergency|fiber cut|fiber event|fiber engagement|node\s+(?:100%\s+)?down|ECO[ _-]+OUT)\b',subject,re.I):
        return 'Outage'
    return 'Standard'


SPECTRUM_SCOPE_HOLD = 'Spectrum work scope is not established. Office review required before creating a job.'


class IncompleteIntakeEvidence(Exception):
    """At least one attachment could not be inspected for operational evidence."""
# Known Spectrum logo image from the electronically generated Spectrum work-order
# template. This identifies artwork; it is not an authentication credential.
SPECTRUM_WORK_ORDER_LOGO = '9e39471d191fb62cae1444a49d8de42af400ea092587c2922683960760b6fc4c'
SPECTRUM_FORM_IDS = assignments.FORM_IDS


def spectrum_branded_order(message, attachments, documents, *, other_vendor=False):
    """Recognize a direct Graycliff work order with a verified image-only logo."""
    sender = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', sender):
        return False
    subject = str(message.get('subject') or '')
    pid = re.match(r'(?i)^\s*(?:\[EXTERNAL\]\s*)?(?:(?:PID|PRISM(?:[ \t]+ID)?)[ \t]*[:#-]?[ \t]*)?(\d{7,12})\b', subject)
    if not pid:
        return False
    # Do not approve an ambiguous package or borrow a logo from a separate map.
    ids = {m.groups() for _, content in documents for m in SPECTRUM_FORM_IDS.finditer(content)}
    if len(ids) != 1 or next(iter(ids))[0] != pid[1]:
        return False
    for attachment in attachments:
        name = str(attachment.get('name') or '')
        if attachment.get('isInline') or not name.lower().endswith('.pdf'):
            continue
        if not attachment.get('contentBytes') or len(attachment['contentBytes']) > 4_000_000:
            continue
        decoded = graph.attachment_bytes(attachment)
        if not decoded or not decoded[2].startswith(b'%PDF-'):
            continue
        try:
            pdf = PdfReader(io.BytesIO(decoded[2]))
            if len(pdf.pages) != 1:
                continue
            page = pdf.pages[0]
            form = page.extract_text(extraction_mode='layout') or ''
            if {m.groups() for m in SPECTRUM_FORM_IDS.finditer(form)} != ids:
                continue
            if not all(re.search(pattern, form, re.I | re.M) for pattern in (
                r'^[ \t]*WORK ORDER[ \t]*$',
                (r'^[ \t]*Vendor Name:[ \t]*(?![ \t]*Graycliff\b)\w[^\r\n]{1,70}?[ \t]+Issued By:[ \t]*\S'
                 if other_vendor else
                 r'^[ \t]*Vendor Name:[ \t]*Graycliff Enterprise(?: Solutions(?:,?[ \t]+LLC)?)?[ \t]+Issued By:[ \t]*\S'),
                r'\bJob Address[ \t]+Site Contact Name\b',
                r'^[ \t]*Work Order Details:',
            )):
                continue
            contents = page.get_contents()
            xobjects = page['/Resources']['/XObject']
            if contents is None:
                continue
            # Require the known logo to be drawn on the form itself. Only hash
            # the known-size, directly embedded JPEG stream; never OCR arbitrary PDFs.
            for operands, operator in contents.operations:
                if operator != b'Do' or len(operands) != 1 or operands[0] not in xobjects:
                    continue
                image = xobjects[operands[0]].get_object()
                if (image.get('/Subtype') == '/Image' and image.get('/Filter') == '/DCTDecode'
                    and image.get('/Width') == 360 and image.get('/Height') == 80
                    and image.get('/Length', 0) <= 32_768):
                    raw = image.get_data()
                    if len(raw) == 15_648 and hashlib.sha256(raw).hexdigest() == SPECTRUM_WORK_ORDER_LOGO:
                        return True
        except Exception:
            # A malformed/unsupported PDF must not turn the scope check into an import failure.
            continue
    return False


def spectrum_market_fillin(message, attachments, documents):
    """Confirm a legacy work package from a matching PO and TWSC fiber design."""
    sender = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
    subject = str(message.get('subject') or '')
    match = re.match(r'(?i)^\s*(?:\[EXTERNAL\]\s*)?(?:(?:PID|PRISM(?:[ \t]+ID)?)[ \t]*[:#-]?[ \t]*)?(\d{7,12})[ \t]+(\d{1,6})\b', subject)
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', sender) or not match:
        return None
    ids = {m.groups() for _, content in documents for m in SPECTRUM_FORM_IDS.finditer(content)}
    if len(ids) != 1 or next(iter(ids))[0] != match[1]:
        return None
    orders = []
    for name, form in documents:
        if not re.fullmatch(r'purchase[ _-]+order(?:[ _-]*\(\d+\))?\.pdf', name, re.I):
            continue
        if not all(re.search(pattern, form, re.I | re.M) for pattern in (
            r'^[ \t]*PURCHASE ORDER[ \t]*$',
            r'\bPO[ \t]*#:[ \t]*\d{7,12}\b',
            r'\bConst Type:[ \t]*Market Fill-In[ \t]+Const Coordinator:[ \t]*\S',
            r'\bVendor Name:[ \t]*Graycliff Enterprise Solutions?\b',
            r'^[ \t]*Work Order Details:',
        )):
            continue
        if {m.groups() for m in SPECTRUM_FORM_IDS.finditer(form)} != ids:
            continue
        dates = re.findall(r'(?im)\bEst\.[ \t]*Completion:[ \t]*([A-Z][a-z]{2,8}[ \t]+\d{1,2},[ \t]*\d{4}|\d{1,2}/\d{1,2}/\d{4})', form)
        if len(dates) != 1:
            continue
        due = ''
        for pattern in ('%b %d, %Y', '%B %d, %Y', '%m/%d/%Y'):
            try:
                due = datetime.strptime(dates[0], pattern).date().isoformat()
                break
            except ValueError:
                pass
        if not due:
            continue
        lines = form.splitlines()
        for i, line in enumerate(lines):
            if 'Job Address' not in line or 'Site Contact Name' not in line:
                continue
            left, right = line.index('Job Address'), line.index('Site Contact Name')
            row = next((s[left:right].strip() for s in lines[i+1:i+4] if s[left:right].strip()), '')
            market_fillin_street = r"(?:%s|\d{1,6} [A-Za-z0-9 .#'\-]+? Run)" % formats.STREET
            location = re.fullmatch(r'('+market_fillin_street+r')[ ,]+([A-Za-z][A-Za-z .\x27-]{1,35})[ ,]+SC(?:[ ,]+\d{5})?', row, re.I)
            if location and location[1].split()[0] == match[2]:
                addr, city = location[1], location[2].strip().title()
                market = graph._market_for(city, addr)
                if market:
                    orders.append(dict(pid=match[1], wo=next(iter(ids))[1], address=addr,
                                       city=city, market=market, ntp_due=due))
        if len(orders) > 1:
            return None
    if len(orders) != 1:
        return None
    order = orders[0]
    maps = [a for a in attachments if not a.get('isInline') and
            re.fullmatch(re.escape(match[1])+r'[_ -]AFTER[_ -]FIBER\.pdf', str(a.get('name') or ''), re.I)]
    if len(maps) != 1 or not maps[0].get('contentBytes') or len(maps[0]['contentBytes']) > 12_000_000:
        return None
    decoded = graph.attachment_bytes(maps[0])
    if not decoded or not decoded[2].startswith(b'%PDF-'):
        return None
    try:
        # PyMuPDF preserves the rotated printed ID, node and TWSC title block.
        import pymupdf
        with pymupdf.open(stream=decoded[2], filetype='pdf') as design:
            if not 2 <= design.page_count <= 40:
                return None
            cover, detail = (design[i].get_text() for i in (0, 1))
        title_block = re.compile(
            r'(?im)^[ \t]*'+re.escape(match[1])+r'[ \t]*\r?\n[ \t]*AFTER[ \t]*\r?\n[ \t]*(\d[A-Z]\d{1,3}E)[ \t]*\r?\n[ \t]*TWSC[ \t]*$')
        a, b = title_block.search(cover), title_block.search(detail)
        street = order['address'].split(maxsplit=1)[1]
        if a and b and a[1].upper() == b[1].upper() and re.search(
                r'(?im)^[ \t]*'+re.escape(street)+r'[ \t]*$', cover):
            if re.search(r'\b(?:Lumos|Kinetic|SEGRA|SEFH\s*\d+|Lewisville)\b', cover+'\n'+detail, re.I):
                raise ValueError('Outside or mixed Spectrum scope (Lumos/Kinetic/SEGRA). Office review required; no operational job changed.')
            return order
    except ValueError:
        raise
    except Exception:
        pass
    return None


OTHER_CUSTOMER = re.compile(r'\b(?:Lumos|Kinetic|SEGRA|SEFH\s*\d+|Lewisville)\b', re.I)
JOINT_UTILITY_LIST = re.compile(
    r'\bAT&T\s*,\s*(?:(?:Charter|Verizon)\s*(?:,\s*|\band\b\s*)){1,2}Segra\b', re.I
)


def spectrum_scope(message, attachments, fillin=None, documents=None):
    """A Graycliff sender alone does not establish the customer's work scope."""
    subject = str(message.get('subject', ''))
    body = graph._plain_text((message.get('body') or {}).get('content', ''))
    documents = graph._candidate_document_texts(attachments) if documents is None else documents
    current = subject+'\n'+body
    outside = 'Outside or mixed Spectrum scope (Lumos/Kinetic/SEGRA). Office review required; no operational job changed.'
    if OTHER_CUSTOMER.search(current):
        raise ValueError(outside)
    project = current_graycliff_assignment_type(message, subject) == 'Project'
    cities = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | set(formats.EXTRA_CITIES)
    for document in documents:
        text = document[1]
        if not OTHER_CUSTOMER.search(text):
            continue
        # A joint utility list in the specifically identified Charter design
        # describes existing plant. It does not change whose work was issued.
        if project and evidence.charter_project_site(subject, [document], cities):
            text = JOINT_UTILITY_LIST.sub('', text)
        if OTHER_CUSTOMER.search(text):
            raise ValueError(outside)
    text = current+'\n'+'\n'.join(content for _, content in documents)
    return (
        bool(re.search(r'\bSpectrum\b|@(?:[a-z0-9.-]+\.)?charter\.com\b', text, re.I))
        or formats.trusted_no_light(message, body)
        or spectrum_branded_order(message, attachments, documents)
        or bool(spectrum_market_fillin(message, attachments, documents) if fillin is None else fillin)
    )


def current_graycliff_assignment_type(message, subject):
    """Classify current coordinator instructions, excluding quoted or withdrawn work."""
    sender = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    delegated = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', sender) or (delegated and delegated != sender):
        return ''
    if not re.match(r'^\s*(?:(?:PID|PRISM)\s*[:#-]?\s*)?\d{7,12}\s+\S', subject, re.I):
        return ''
    raw = str((message.get('body') or {}).get('content') or '')
    raw = re.split(r'''(?is)<blockquote\b|<div\b[^>]*\bid=["'](?:divRplyFwdMsg|appendonsend)["']''', raw, maxsplit=1)[0]
    direct = re.split(
        r'(?im)^\s*(?:From:|On .+ wrote:|_{5,}|-{5,}|Get Outlook for|Respectfully\b)',
        graph._plain_text(raw), maxsplit=1,
    )[0]
    if BODY_DISPATCH_STOP.search(direct) or re.search(
            r"\b(?:no|without)\s+(?:an?\s+)?(?:CRQs?|(?:case|strand)\s+audit)\b"
            r"|\b(?:do not|don['’]t|no need to)\s+(?:schedule|perform|complete|do)\b",
            direct, re.I):
        return ''
    if re.search(
            r'\b(?:need(?:s|ed)?|please (?:do|perform|complete))\s+(?:an?\s+|the\s+)?'
            r'(?:strand\s+(?:and|&)\s+case|strand|case)\s+audit\b', direct, re.I):
        return 'Project'
    if re.search(
            r'\b(?:need(?:s)?\s+(?:an?\s+)?CRQ\s+to\s+be\s+scheduled'
            r'|(?:need\s+to|please)\s+schedule\s+(?:an?\s+)?CRQs?)\b',
            direct, re.I):
        return 'CRQ'
    return ''


def matched_document_city(address, documents, cities):
    """Use a city only when attached text ties it to the same street address."""
    if not address:
        return ''
    names = '|'.join(re.escape(city) for city in sorted(cities, key=lambda city: (-len(city), city)))
    street = formats.STREET.replace(r'\s', r'[ \t]')
    pattern = re.compile(
        r'\b(' + street + r')[ \t,.]*(?:\r?\n[ \t]*)?(' + names +
        r')[ \t,]+(?:SC|NC)\b', re.I,
    )
    confirmed = {
        match[2].casefold()
        for _, content in documents
        for match in pattern.finditer(content)
        if normalized_address(match[1]) == normalized_address(address)
    }
    if len(confirmed) > 1:
        raise ValueError('Attachments give different cities for the job location. Office review required.')
    return next(iter(confirmed), '').title()


def category_for_message(subject, body):
    category = category_for_subject(subject)
    if category != 'Standard':
        return category
    # A bare node is not itself authorization or an incident identifier. Only
    # promote it when the dispatch body establishes emergency restoration work.
    node = re.sub(r'^(?:(?:RE|FW|FWD):\s*|\[EXTERNAL\]\s*)+', '', subject.strip(), flags=re.I).strip()
    if not (re.fullmatch(r'(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{4,8}', node, re.I) or (re.match(r'^NODE\s*:',node,re.I) and formats.NODE.search(node))):
        return category
    if category_for_subject(body) == 'CRQ':
        return 'CRQ'
    if re.search(r'\b(?:no|not an?|without)\s+(?:outage|emergency)\b', body, re.I):
        return category
    incident = re.search(r'\b(?:outage|no[ -]+light|low[ -]+light|node\s+(?:100%\s+)?down|fiber\s+cut)\b', body, re.I)
    dispatch = re.search(r'\b(?:please\s+(?:run|roll|dispatch)|roll\s+(?:a\s+)?splicer|ASAP|en\s*route|sent\s+to\s+Graycliff\s+to\s+fix|engag(?:e|ed|ing))\b', body, re.I)
    return 'Outage' if incident and dispatch else category


def forwarded_work_order_site(body, attachments, work_order):
    """Use an explicit work-order handoff backed by the matching ZIP package."""
    if not work_order or not any(
        re.fullmatch(r'WO[_ -]'+re.escape(work_order)+r'\.zip', str(a.get('name','')), re.I)
        for a in attachments
    ):
        return None
    pattern = (r'\bAttached\s+is\s+(?:a|the)\s+(?:WO|work\s+order)\s+for\s+'
               r'('+formats.STREET+r')\.?\s*,?\s+([A-Za-z][A-Za-z .\'-]{1,34}?)\s*,\s*(SC|NC)\b')
    sites = {(normalized_address(m[1]), m[2].strip().lower(), m[3].upper()):
             (m[1].strip(), m[2].strip().title(), m[3].upper())
             for m in re.finditer(pattern, body, re.I)}
    if len(sites) > 1:
        raise ValueError('Forwarded work order lists multiple sites. Office review required.')
    return next(iter(sites.values()), None)


def forwarded_crq_appointment(subject, body):
    """Read the first calendar block explicitly tied to this CRQ."""
    crq = formats.crq_id(subject)
    if not crq:
        return {}
    blocks = re.finditer(
        r'(?im)^[ \t]*Subject:[ \t]*([^\r\n]+)\r?\n(?:[ \t]*\r?\n)*'
        r'[ \t]*When:[ \t]*([^\r\n]+)\r?\n(?:[ \t]*\r?\n)*'
        r'[ \t]*Where:[ \t]*([^\r\n]+)', body,
    )
    for block in blocks:
        if formats.crq_id(block[1]) != crq:
            continue
        if re.search(r'\b(?:cancelled|canceled|declined|tentative)\b', subject+' '+block[1], re.I):
            return {}
        location = re.fullmatch(
            r"([\w .#'/-]{2,80}\s+(?:Rd|Road|St|Street|Dr|Drive|Ave|Avenue|Ln|Lane|Hwy|Highway|Blvd|Boulevard|Ct|Court|Way|Pkwy|Parkway|Cir|Circle))"
            r"\s*,\s*([A-Za-z .'-]{2,35})\s*,\s*(SC|NC|South Carolina|North Carolina)"
            r"(?:\s+\d{5}(?:-\d{4})?)?(?:\s*,\s*United States)?[.]?", block[3].strip(), re.I,
        )
        details = formats.appointment('When: '+block[2])
        if location and details.get('planned_date'):
            state = 'NC' if location[3].lower() in ('nc', 'north carolina') else 'SC'
            return dict(details, address=location[1].strip(), city=location[2].strip().title(), state=state)
        return {}
    return {}


def ticketed_outage_site(subject, body):
    """Read a direct dispatch or the first forwarded request for this same incident."""
    incident = formats.incident_id(subject)
    if not incident:
        return None
    blocks = re.split(r'(?im)^[ \t]*From:[ \t]*', body, maxsplit=2)
    request = blocks[0]
    command = r'\b(?:send|dispatch|roll)\s+(?:a\s+|your\s+|the\s+)?(?:fiber\s+)?splicer\s+to\s+'
    stopped = r"\b(?:cancel(?:led|ed)?|disregard|stand\s+down|(?:do\s+not|don['’]t)\s+(?:send|dispatch|roll)|(?:no|not\s+an?)\s+outage|no\s+longer\s+(?:needed|down)|(?:is|was|now)\s+restored)\b"
    if re.search(stopped, subject + ' ' + request, re.I):
        return None
    if not re.search(command, request, re.I):
        if len(blocks) < 2 or not re.match(r'^(?:\[EXTERNAL\]\s*)?(?:FW|FWD):', subject.strip(), re.I):
            return None
        header = re.search(r'(?im)^[ \t]*Subject:[ \t]*([^\r\n]+)', blocks[1])
        if not header or formats.incident_id(header[1]) != incident:
            return None
        request = blocks[1][header.end():]
    if re.search(stopped, request, re.I) or not re.search(
        r'\b(?:outage|(?:business\s+|enterprise\s+)?circuit\s+(?:(?:is|still|remains)\s+)?down|no[ -]+light|fiber\s+cut)\b', request, re.I,
    ):
        return None
    cities = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | set(formats.EXTRA_CITIES)
    city_names = '|'.join(re.escape(city) for city in sorted(cities, key=lambda city: (-len(city), city)))
    location = re.compile(r'\b('+formats.STREET+r')(?:\s*,\s*|\s+(?:in\s+)?)('+city_names+r')\b(?=[ \t]*(?:,?[ \t]*(?:SC|NC)\b|[.?!\r\n]|$))', re.I)
    sites = {}
    for line in request.splitlines():
        dispatch = re.search(command, line, re.I)
        if not dispatch:
            continue
        destination = line[dispatch.end():].strip()
        match = location.match(destination)
        if not match or len(list(re.finditer(formats.STREET, destination, re.I))) != 1:
            raise ValueError('Current dispatch instruction has a missing or ambiguous site. Office review required.')
        address, city = match[1].strip(), match[2].strip().title()
        sites[(normalized_address(address), city)] = (address, city)
    if len(sites) > 1:
        raise ValueError('Current dispatch instruction contains multiple possible sites. Office review is required.')
    return next(iter(sites.values()), None)



BODY_DISPATCH_FORMAT_HOLD = 'Email format needs review: no reliable PID, NTP, CRQ or outage subject.'
BODY_DISPATCH_STOP = re.compile(
    r"\b(?:cancel(?:led|ed|ation)?|disregard|stand\s+down|hold\s+off|on\s+hold|"
    r"(?:do\s+not|don['’]t)\s+(?:send|dispatch|roll|replace|repair)|"
    r"no\s+longer\s+(?:needed|required|down)|already\s+(?:repaired|replaced|restored)|"
    r"(?:is|was|now)\s+restored|for\s+(?:reference|awareness)\s+only|"
    r"(?:was|has been)\s+(?:completed|resolved)|pending\s+approval)\b", re.I,
)
BODY_DISPATCH_REQUEST = re.compile(
    r"(?:^|[.!?]\s+|[,;]\s+)(?:please\s+)?(?:send|dispatch|roll)\s+(?:a\s+|the\s+|your\s+)?"
    r"(?:fiber\s+)?splicer\s+to\s+(?:replace|repair|fix)\s+"
    r"(?:(?:the|this|an?)\s+)?(?:(?:damaged|failed)\s+)?(?:OTE|MST|fiber\s+terminal)\s+"
    r"(?:(?:in|on)\s+(?:node\s+)?(?P<node>\d[A-Z]\d{1,3}E)\s*[,;:]?\s+)?"
    r"(?:at\s+)?(?P<address>"+formats.STREET+r")\.?[ \t]*,?[ \t]+"
    r"(?P<city>[A-Za-z][A-Za-z .'-]{0,34}?),[ \t]*SC\b(?:[ \t]+\d{5}(?:-\d{4})?)?"
    r"(?=[ \t]*(?:[.?!;\r\n]|$))", re.I,
)


NODE_DOWN_SUBJECT = re.compile(r'(?:NODE[ \t:#-]+)?(\d[A-Z]\d{1,3}E)[ \t]+(?:IS[ \t]+)?DOWN', re.I)
ROUTE_ADDRESS = r'\d{1,6}[ \t]+(?:(?:N|S|E|W)[ \t]+)?(?:US|SC|HWY|HIGHWAY)[ \t]+\d{1,4}[A-Z]?'
NODE_ADDRESS = re.compile(
    r'\b(?:close[ \t]+)?address(?:[ \t]+near[ \t]+the[ \t]+mux)?[ \t]*(?:is|:)[ .:\t]*'
    r'(?P<address>' + ROUTE_ADDRESS + '|' + formats.STREET + r')'
    r'[ \t]*,[ \t]*(?P<city>[A-Za-z][A-Za-z .\x27-]{0,34}?)[ \t]*,[ \t]*SC'
    r'(?:[ \t]+\d{5}(?:-\d{4})?)?(?=[ \t.,;?!]|$)', re.I,
)


DOWNED_CABLE_SUBJECT = re.compile(
    r'^(?:(?:down(?:ed)?|cut|damaged)\s+(?:(?:fiber|aerial)\s+)?cable|'
    r'(?:(?:fiber|aerial)\s+)?cable\s+(?:(?:is|was)\s+)?(?:down(?:ed)?|cut)|'
    r'fiber\s+cut)(?=$|[\s:–—-])', re.I,
)
DOWNED_CABLE_DESTINATION = re.compile(
    r'\b(?:please\s+)?(?:send|dispatch|roll)\s+(?:an?\s+|the\s+|your\s+)?'
    r'(?:aerial(?:\s+(?:construction|fiber))?\s+crew(?:\s+and\s+(?:an?\s+)?(?:fiber\s+)?splicer)?'
    r'|(?:fiber\s+)?splicer)\s+to\s+(?P<address>'+formats.STREET+r')'
    r'[ \t]*,?[ \t]+(?P<city>[A-Za-z][A-Za-z .\x27-]{0,34}?)[ \t]*,?[ \t]+SC'
    r'(?:[ \t]*(?:[–—-][ \t]*)?\d{5}(?:-\d{4})?)?(?=[ \t]*(?:[.!?;,\r\n]|$))', re.I,
)


def cable_dispatch_site(request):
    """Require one current crew instruction and one street address."""
    matches = list(DOWNED_CABLE_DESTINATION.finditer(request))
    addresses = {normalized_address(m[0]) for m in re.finditer(formats.STREET, request, re.I)}
    if len(matches) != 1 or addresses != {normalized_address(matches[0]['address'])}:
        return None
    return matches[0]['address'], matches[0]['city'].title()


def node_outage_site(request, node):
    """Recognize a direct investigation request and its explicitly labeled location."""
    command = (r'\b(?:send|dispatch|roll)\s+(?:a\s+|the\s+)?(?:fiber\s+)?splicer'
               r'\s+(?:out\s+)?to\s+[^.?!]{1,160}?\b'+re.escape(node)+r'\s+(?:is\s+)?down\b')
    if not re.search(command, request, re.I):
        return None
    locations = {(normalized_address(m['address']),m['city'].casefold()):
                 (m['address'],m['city'].title()) for m in NODE_ADDRESS.finditer(request)}
    return next(iter(locations.values())) if len(locations) == 1 else None


def body_dispatch(message, attachments=(), documents=()):
    """Recognize one explicit current Spectrum repair or outage handoff.

    A generic forward is not itself a dispatch. Never search older quoted
    requests for a match, borrow a location from a signature, or guess an area.
    """
    subject = str(message.get('subject') or '').strip()
    forward = bool(re.match(r'^(?:\[EXTERNAL\]\s*)?(?:FW|FWD):', subject, re.I))
    clean_subject = re.sub(r'^(?:(?:FW|FWD):\s*|\[EXTERNAL\]\s*)+', '', subject, flags=re.I).strip()
    node_outage = NODE_DOWN_SUBJECT.fullmatch(clean_subject)
    downed_cable = forward and bool(DOWNED_CABLE_SUBJECT.match(clean_subject))
    if not (node_outage or downed_cable) and not re.fullmatch(r'refer to construction|(?:fiber )?repair request|dispatch request|splicer request',
                                            clean_subject, re.I):
        return None
    address_of = lambda field: str(((message.get(field) or {}).get('emailAddress') or {}).get('address') or '').lower().strip()
    origin = address_of('from')
    if address_of('sender') and address_of('sender') != origin:
        return None
    payload = message.get('body') or {}
    source = str(payload.get('content') or '')
    if len(source) > 200_000 or BODY_DISPATCH_STOP.search(subject):
        return None
    if str(payload.get('contentType', '')).lower() == 'html':
        source = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>',
                                         '\n', source, flags=re.I))
    source = source.replace('\u00a0', ' ').replace('\r\n', '\n')
    # Outlook's first forwarded header. Later blocks can contain stale requests.
    segments = re.split(r'(?im)^[ \t]*(?:>[ \t]*)?From[ \t]*:[ \t]*', source)
    if forward:
        if not re.fullmatch(r'[^@\s]+@graycliffent\.com', origin) or len(segments) < 2:
            return None
        if BODY_DISPATCH_STOP.search(segments[0]):
            return None
        header = re.match(
            r'(?is)^(?P<author>[^\n]+)\n(?:[ \t]*\n|[ \t]*(?:Sent|Date):[^\n]*\n)*'
            r'[ \t]*To[ \t]*:[ \t]*(?P<to>.*?)\n[ \t]*Subject[ \t]*:[ \t]*(?P<subject>[^\n]*)\n',
            segments[1],
        )
        if not header or not re.search(r'\b[A-Z0-9._%+-]+@(?:spectrum|charter)\.com\b', header['author'], re.I):
            return None
        if not re.search(r'\b[A-Z0-9._%+-]+@graycliffent\.com\b', header['to'], re.I):
            return None
        if BODY_DISPATCH_STOP.search(header['subject']):
            return None
        if node_outage:
            forwarded_subject = re.sub(r'^(?:\[EXTERNAL\]\s*)+', '', header['subject'].strip(), flags=re.I)
            forwarded_node = NODE_DOWN_SUBJECT.fullmatch(forwarded_subject)
            if not forwarded_node or forwarded_node[1].upper() != node_outage[1].upper():
                return None
        if downed_cable and subject_key(header['subject']) != subject_key(subject):
            return None
        request = segments[1][header.end():]
    else:
        if not re.fullmatch(r'[^@\s]+@(?:spectrum|charter)\.com', origin):
            return None
        request = segments[0]
    # Stay in the current message, including when a client uses quoted lines
    # rather than another Outlook forwarded header.
    request = re.split(r'(?im)^[ \t]*(?:>|-{2,}\s*(?:Original|Forwarded) message|\* \* \*|On .+ wrote:)',
                       request, maxsplit=1)[0]
    if downed_cable:
        request = formats.without_future_conditions(request)
    if BODY_DISPATCH_STOP.search(request):
        return None
    normalized_request = re.sub(r'\s+', ' ', request).strip()
    printed = {}
    if downed_cable:
        site = cable_dispatch_site(request)
        if not site or not assignments.assignment_allowed('', segments[0] + '\n' + request):
            return None
        address, city = site
        node = ''
        printed = evidence.printed_identifiers(documents, address, {}, attachments)
        # Only use labeled map locations that resolve to a supported dispatch city.
        # A malformed OCR city or trailing city text cannot replace the dispatch address.
        map_city = printed.get('city', city)
        map_address = printed.get('address', address)
        if (re.fullmatch(formats.STREET, map_address, re.I)
                and (formats.EXTRA_CITIES.get(map_city.lower()) or graph._market_for(map_city, ''))):
            address, city = map_address, map_city
        else:
            printed.pop('address', None)
            printed.pop('city', None)
    elif node_outage:
        site = node_outage_site(normalized_request, node_outage[1])
        if not site:
            return None
        address, city = site
        node = node_outage[1]
    else:
        matches = list(BODY_DISPATCH_REQUEST.finditer(normalized_request))
        if len(matches) != 1:
            return None
        match = matches[0]
        # Do not take the first site when two sites appear in the same instruction.
        if len({normalized_address(m.group()) for m in re.finditer(formats.STREET+r'\b', normalized_request, re.I)}) != 1:
            return None
        address, city = match['address'].strip(), match['city'].strip().title()
        node = match['node'] or ''
    market = formats.EXTRA_CITIES.get(city.lower()) or graph._market_for(city, '')
    # Office-confirmed routing for these nodes only; other Bishopville work is not mapped.
    if not market and city.casefold() == 'bishopville' and node.upper() in {'2C17E', '2H17E'}:
        market = 'Florence'
    if not market:
        raise ValueError(f'Body dispatch identified at {address}, {city}, SC, but the portal area is not mapped. Office review required.')
    # A terminal repair is not necessarily an outage. Preserve the normal
    # on-call path only when the current instruction expressly describes one.
    kind = 'Outage' if node_outage or downed_cable else category_for_subject(normalized_request)
    if kind == 'Standard' and forward and not (node_outage or downed_cable):
        from intake_ote import confirmed_terminal_fault
        if confirmed_terminal_fault(message, segments, address, city, attachments, documents):
            kind = 'Outage'
    item = {'pid':printed.get('pid',''), 'wo':printed.get('wo',''), 'address':address, 'city':city, 'market':market,
            'ntp_due':'', 'type':'Outage' if kind == 'Outage' else 'Standard',
            'subject':subject, 'body':source, 'incident_id':'', '_body_dispatch':True}
    if downed_cable:
        item.update(crq_id=printed.get('crq_id',''), printed_identifiers=printed, _incident_check_body=request)
    return item


LIGHT_FORWARD_SUBJECT = re.compile(
    r'(?:(?P<account>8349\d{12})[ \t]+(?P<site>'+formats.STREET+r')\s*,\s*'
    r'(?P<city>[A-Za-z][A-Za-z .\x27-]{1,34})\s*,\s*SC\s+Node\s+(?P<site_node>\d[A-Z]\d{1,3}E)'
    r'|(?:(?:FTT[HP]|TC|FTTX|FIBER|SERVICE|TROUBLE|CALL|REPAIR|NODE)[ :/-]+)*(?:no[ /-]+light(?:[ /-]+low[ /-]+light)?|low[ /-]+light)\s+(?P<node>\d[A-Z]\d{1,3}E))',
    re.I,
)
LIGHT_FORWARD_PREFIX = re.compile(r'^(?:(?:RE|FW|FWD):\s*|\[EXTERNAL\]\s*)+', re.I)
LIGHT_MORNING_HANDOFF = re.compile(
    r'(?:another one for (?:in )?the morning|they are asking to (?:just )?get on it in the morning)[.!]?',
    re.I,
)
LIGHT_DISPATCH_SITE = re.compile(
    r'(?m)^[ \t]*(?P<site>'+formats.STREET.replace(r'\s', r'[ \t]')+r')'
    r'[ \t,]+(?P<city>[A-Za-z][A-Za-z .\x27-]{1,34}?)[ \t,]+SC'
    r'(?:[ \t]+\d{5}(?:-\d{4})?)?[ \t.]*$', re.I,
)
LIGHT_FORWARD_HEADER = re.compile(
    r'(?im)^[ \t]*From:[ \t]*([^\r\n]+(?:\n[ \t]*[<\[][^\r\n]+)?)',
)
LIGHT_FORWARD_SUBJECT_LINE = re.compile(
    r'(?im)^[ \t]*Subject:[ \t]*([^\r\n]+)(?:\n[ \t]*(\d[A-Z]\d{1,3}E)[ \t]*\n)?',
)
LIGHT_STATUS = re.compile(r'\b(?:no|low)[ /-]+light\b', re.I)
LOCATION_HOLD = 'Area or job location is missing. Office review required before releasing to techs.'
LIGHT_RESOLUTION_HOLD = 'Incident thread includes a resolution. Review before opening another active outage.'



PORT_SITE = re.compile(
    r'(?im)^[ \t]*(?:Address[ \t:#-]+)?(?P<address>\d{1,6}[ \t]+[A-Za-z0-9 .\x27-]+?'
    r'[ \t]+(?:RD|ROAD|ST|STREET|AVE|AVENUE|DR|DRIVE|CT|COURT|LN|LANE|HWY|HIGHWAY|BLVD|BOULEVARD|CIR|CIRCLE|WAY|PKWY|PARKWAY|LP|LOOP))'
    r'[ \t]*,[ \t]*(?P<city>[A-Za-z .\x27-]{2,35}?)[ \t]*,[ \t]*SC[ \t]+(?P<zip>\d{5})[ \t]*$', re.I)
PORT_NODE = re.compile(r'(?im)^[ \t]*Node[ \t:#-]+(\d[A-Z]\d{1,3}E)[ \t]*$')
PORT_NUMBER = re.compile(r'(?im)^[ \t]*Port[ \t:#-]+([1-9]\d?)[ \t]*$')
PORT_HANDOFF = re.compile(
    r"(?im)^[ \t]*(?:[A-Za-z]{2,25},[ \t]*)?please[ \t]+(?:send|dispatch|roll)[ \t]+"
    r"(?:a|the)[ \t]+splicer(?:[ \t]+over)?[ \t]+to[ \t]+(?:replace|repair|fix)[ \t]+"
    r"(?:the[ \t]+)?port[ \t]+(?:on|in)[ \t]+(?:the[ \t]+)?(?:OTE|MST|fiber terminal)"
    r"[ \t]+at[ \t]+this[ \t]+location[.!]?[ \t]*$")

def port_site_identity(match):
    street = re.sub(r'\bloop\b', 'lp', match['address'], flags=re.I)
    return normalized_address(street), match['city'].strip().casefold(), match['zip']


def incoming_request(message):
    """Return the current instruction, stopping before older quoted email."""
    payload = message.get('body') or {}
    source = str(payload.get('content') or '')
    if str(payload.get('contentType') or '').casefold() == 'html':
        source = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', source, flags=re.I))
    return re.split(r'(?im)^[ \t]*(?:From:|Sent:|On .+ wrote:|>{1,}|_{5,}|-{5,}|Get Outlook for)',
                    source.replace('\u00a0', ' ').replace('\r\n', '\n'), maxsplit=1)[0].strip()


def verified_regular_assignment(message, attachments, documents):
    """Use a verified work packet when the subject cannot identify the category."""
    subject = str(message.get('subject') or '')
    address_of = lambda field: str(((message.get(field) or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    origin, sender = address_of('from'), address_of('sender')
    if not re.fullmatch(r'[^@\s]+@(?:graycliffent|charter|spectrum)\.com', origin) or (sender and sender != origin):
        return None
    request = incoming_request(message)
    if (re.match(r'^(?:\[EXTERNAL\]\s*)*RE:', subject.strip(), re.I)
            or not assignments.assignment_allowed(subject, request)
            or BODY_DISPATCH_STOP.search(subject+'\n'+request)
            or formats.resolved_incident(request)
            or re.search(r'\b(?:invoice|billing|closeout|estimate|quote)\b', request, re.I)):
        return None
    order_ids = {match.groups() for _, content in documents for match in SPECTRUM_FORM_IDS.finditer(content)}
    if len(order_ids) > 1:
        raise ValueError('Multiple work orders are attached. Match each packet to its assignment before dispatching.')
    if order_ids:
        pid, wo = next(iter(order_ids))
        matching_docs = [(name, content) for name, content in documents
                         if {m.groups() for m in SPECTRUM_FORM_IDS.finditer(content)} == {(pid, wo)}]
        order = graph._extract_work_order_document(matching_docs, wo)
    else:
        pid, wo, order = '', '', {}
    # An incomplete column extraction must never substitute a contact's
    # signature for the work site. Only use current, pre-signature prose.
    prose = re.split(r'(?im)^[ \t]*(?:\. *\||-{3,}\||(?:\*{0,2})?(?:Graycliff Enterpris|'
                     r'office(?: address)?\s*:|respectfully\b|(?:best |kind )?regards\b|thanks\b|thank you\b))',
                     request, maxsplit=1)[0]
    sites = {normalized_address(m['address']): m for m in PORT_SITE.finditer(prose)
             if not re.match(r'\s*(?:office|tel|phone|mobile)\s*:',prose[m.end():],re.I)}
    if len(sites) > 1:
        raise ValueError('The current assignment names multiple sites. Check which site should be dispatched.')
    typed_site = next(iter(sites.values()), None)
    explicit_request = bool(re.search(r'\b(?:please|need(?:s)? to|assign(?:ed|ment)?|dispatch|work order|send a splicer)\b', request, re.I))
    printed = evidence.printed_identifiers(documents, order.get('address') or (typed_site['address'] if typed_site else ''),
                                           {'pid': pid, 'wo': wo}, attachments,
                                           allow_single_labeled_map=explicit_request and not order_ids)
    # An attached map alone can be an FYI. Without a formal work order,
    # require current work instructions as well as labeled job evidence.
    if not order_ids and not (printed.get('address') and explicit_request):
        return None
    address = printed.get('address') or order.get('address') or (typed_site['address'] if typed_site else '')
    city = printed.get('city') or order.get('city') or (typed_site['city'].title() if typed_site else '')
    routing = str((message.get('body') or {}).get('content') or '')+' '+json.dumps({k:message.get(k,[]) for k in ('toRecipients','ccRecipients')})
    market = formats.EXTRA_CITIES.get(city.casefold()) or graph._market_for(city, '')
    if not market and address and city:
        areas = set(re.findall(r'\bntp-(florence|columbia)@graycliffent\.com\b', routing, re.I))
        if len(areas) == 1:
            market = next(iter(areas)).title()
    if not address or not city or not market:
        return None
    return {'pid':printed.get('pid',pid), 'wo':printed.get('wo',wo), 'address':address, 'city':city,
            'market':market, 'ntp_due':order.get('due_date',''), 'type':'CRQ' if printed.get('crq_id') else 'Standard',
            'subject':subject, 'body':graph._plain_text((message.get('body') or {}).get('content','')),
            'crq_id':printed.get('crq_id',''), 'incident_id':'', 'printed_identifiers':printed,
            '_format_fallback':True, '_verified_work_order':bool(order_ids)}

MISSED_MST_FORWARD_JOB = re.compile(
    r'\bNODE[ \t]+(?P<node>\d[A-Z]\d{1,3}E)\s*:{3,}\s*'
    r'(?P<address>'+formats.STREET+r')[ \t]+(?P<city>[A-Za-z][A-Za-z .\x27-]{1,29}?)[ \t,]+SC\s*:{3,}\s*'
    r'JB[ \t]*#[ \t]*(?P<job>\d{5,10})(?!\d)',
    re.I,
)


def forwarded_missing_mst_emergency(message, attachments, documents):
    """Recognize a current urgent Spectrum NODE handoff for a physically missing terminal."""
    subject = str(message.get('subject') or '').strip()
    if not re.match(r'^(?:\[EXTERNAL\][ \t]*)?(?:FW|FWD):', subject, re.I):
        return None
    identity = MISSED_MST_FORWARD_JOB.fullmatch(LIGHT_FORWARD_PREFIX.sub('', subject).strip())
    if not identity:
        return None
    origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', origin) or (sender and sender != origin):
        return None
    payload = message.get('body') or {}
    raw = str(payload.get('content') or '')
    if len(raw) > 200_000:
        return None
    if str(payload.get('contentType') or '').casefold() == 'html':
        raw = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>', r' \1 ', raw, flags=re.I)
        raw = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', raw, flags=re.I))
    source = raw.replace('\r\n', '\n').replace('\r', '\n').replace('\xa0', ' ').replace('**', '')
    headers = list(LIGHT_FORWARD_HEADER.finditer(source))
    if not 2 <= len(headers) <= 8:
        return None
    outer = source[:headers[0].start()]
    if BODY_DISPATCH_STOP.search(outer) or re.search(r'(?im)^[ \t]*(?:FYI(?: only)?|for your information(?: only)?)[ .!]*$', outer):
        return None
    if not re.search(r'(?i)\b[A-Z0-9._%+-]+@(?:spectrum|charter)\.com\b',source[headers[0].start():]):
        return None
    identity_key = lambda m: (m['node'].upper(), normalized_address(m['address']), m['city'].strip().casefold(), m['job'])
    key = identity_key(identity)
    blocks = []
    for i, header in enumerate(headers):
        block = source[header.end():headers[i+1].start() if i+1<len(headers) else len(source)]
        start = re.search(r'(?im)^[ \t]*Subject:[ \t]*', block)
        if not start:
            return None
        match = MISSED_MST_FORWARD_JOB.match(LIGHT_FORWARD_PREFIX.sub('',block[start.end():].lstrip()))
        if not match or identity_key(match) != key:
            return None
        normalized_block = LIGHT_FORWARD_PREFIX.sub('',block[start.end():].lstrip())
        content = normalized_block[match.end():].strip()
        if BODY_DISPATCH_STOP.search(content) or formats.resolved_incident(content):
            return None
        blocks.append(content)
    # Urgency must be the current forward's instruction, not an old reply.
    urgent = r'\b(?:(?:we[ \t]+)?need[ \t]+to[ \t]+(?:address|repair|fix|replace)[ \t]+(?:this|it)|please[ \t]+(?:address|repair|fix|replace|dispatch|send)[^.\n]{1,80}?)\s+ASAP\b'
    if not re.search(urgent, outer+'\n'+blocks[0], re.I):
        return None
    core = blocks[-1]
    if not (re.search(r'\bcold[ -]+install(?:ing)?\b[^.\n]{0,105}\bmiss(?:ed|ing)\s+MST\b',core,re.I)
            and re.search(r'\bno\s+(?:tap|MST|terminal)\s+in\s+(?:the\s+)?(?:ped(?:estal)?|box)\b',core,re.I)):
        return None
    field_sites = {(normalized_address(m['address']),m['city'].strip().casefold())
                   for m in re.finditer(r'(?im)^[ \t]*Address[ \t]*:[ \t]*(?P<address>'+formats.STREET+
                       r')[ \t,]+(?P<city>[A-Za-z][A-Za-z .\x27-]{1,29}?)[ \t,]+SC(?:[ \t]+\d{5})?[ .\t]*$', core)}
    jobs = set(re.findall(r'(?im)^[ \t]*JB[ \t]*#[ \t]*(\d{5,10})[. \t]*$',core))
    work_orders = set(re.findall(r'(?im)^[ \t]*WO[ \t]*#[ \t]*(\d{8,20})[. \t]*$',core))
    nodes = {m.upper() for m in re.findall(r'(?im)^[ \t]*Node[ \t:#-]+(\d[A-Z]\d{1,3}E)[. \t]*$',core)}
    if field_sites != {(key[1],key[2])} or jobs != {key[3]} or len(work_orders) != 1 or nodes != {key[0]}:
        return None
    # Keep unmistakable printed evidence authoritative, without inferring a
    # terminal from a map carrying several FT labels or inventing a PRISM ID.
    address,city = identity['address'].strip(),identity['city'].strip().title()
    wo=next(iter(work_orders))
    printed=evidence.printed_identifiers(documents,address,{'wo':wo},attachments)
    if (printed.get('wo') and printed['wo']!=wo or printed.get('pid') or printed.get('crq_id')
            or printed.get('address') and normalized_address(printed['address'])!=key[1]
            or printed.get('city') and printed['city'].strip().casefold()!=key[2]):
        raise ValueError('Missed MST emergency conflicts with the attached work evidence. Office review required.')
    if not any(filename.lower().endswith('.pdf') and
               re.search(r'\b'+re.escape(key[0])+r'\b', text,re.I) and re.search(r'\bFT[ \t]*\d+\b',text,re.I)
               for filename,text in documents):
        return None
    market=formats.EXTRA_CITIES.get(key[2]) or graph._market_for(city,address)
    if not market:
        return None
    return {'pid':'','job_number':key[3],'wo':wo,'address':address,'city':city,'market':market,
            'ntp_due':'','type':'Outage','subject':subject,'body':source,'incident_id':'','crq_id':'',
            '_body_dispatch':True,'_incident_check_body':core}


def forwarded_cold_install(message, attachments, documents):
    """Recognize the current cold-install port activation assignment, not quoted FYI."""
    subject = str(message.get('subject') or '').strip()
    clean = lambda title: LIGHT_FORWARD_PREFIX.sub('', title.strip()).casefold()
    if not re.match(r'^(?:FW|FWD):', subject, re.I) or clean(subject) != 'cold install':
        return None
    address_of = lambda field: str(((message.get(field) or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    origin, sender = address_of('from'), address_of('sender')
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', origin) or (sender and sender != origin):
        return None
    payload = message.get('body') or {}
    raw = str(payload.get('content') or '')
    if len(raw) > 200_000:
        return None
    if str(payload.get('contentType') or '').casefold() == 'html':
        raw = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>', r' \1 ', raw, flags=re.I)
        raw = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', raw, flags=re.I))
    source = raw.replace('\r\n', '\n').replace('\r', '\n').replace('\xa0', ' ').replace('**', '')
    headers = list(LIGHT_FORWARD_HEADER.finditer(source))
    spectrum = re.compile(r'\b[A-Z0-9._%+-]+@(?:spectrum|charter)\.com\b', re.I)
    if len(headers) < 2 or not spectrum.search(headers[0][1]) or not spectrum.search(headers[1][1]):
        return None
    outer = source[:headers[0].start()]
    if BODY_DISPATCH_STOP.search(outer) or re.search(r'(?im)^[ \t]*(?:FYI|for your information)[ .!]*$', outer):
        return None
    first = source[headers[0].end():headers[1].start()]
    second = source[headers[1].end():headers[2].start() if len(headers)>2 else len(source)]
    titles = [LIGHT_FORWARD_SUBJECT_LINE.search(block) for block in (first, second)]
    if not all(title and clean(title[1]) == 'cold install' for title in titles):
        return None
    recipient = re.search(r'(?im)^[ \t]*To:[ \t]*(.*?)(?=^[ \t]*(?:Cc|Subject):)', first, re.S|re.M)
    if not recipient or not re.search(r'(?i)(?<![a-z0-9._%+-])'+re.escape(origin)+r'\b', recipient[1]):
        return None
    pid_request, field_request = (block[title.end():] for block,title in zip((first,second),titles))
    if BODY_DISPATCH_STOP.search(pid_request+'\n'+field_request) or formats.resolved_incident(pid_request+'\n'+field_request):
        return None
    if not re.search(r'\bplease\s+send\s+someone\s+out\s+to\s+the\s+location\s+below\b', pid_request, re.I):
        return None
    counts = re.findall(r'\bOTE\s+should\s+have\s+(\d{1,2})\s+active\s+but\s+only\s+has\s+(\d{1,2})\b', pid_request, re.I)
    activations = re.findall(r'\b(?:please\s+get|please\s+send)\s+(?:a\s+)?(?:fiber\s+)?splicer\s+out\s+to\s+activate\s+(?:the\s+other\s+)?(\d{1,2})\s+ports?\b', field_request, re.I)
    pids = set(re.findall(r'(?im)^[ \t]*PID[ \t]*[:#-][ \t]*(\d{7,12})[ \t]*[.!]?[ \t]*$', pid_request))
    nodes = {m[1].upper() for m in PORT_NODE.finditer(field_request)}
    if len(counts)!=1 or len(activations)!=1 or len(pids)!=1 or len(nodes)!=1:
        return None
    wanted, active = map(int, counts[0])
    if active >= wanted or int(activations[0]) != wanted-active:
        return None
    pid, node = next(iter(pids)), next(iter(nodes))
    pdfs = [f for f in attachments if not f.get('isInline') and
            (str(f.get('name') or '').lower().endswith('.pdf') or
             str(f.get('contentType') or '').lower() == 'application/pdf')]
    if len(pdfs)!=1 or getattr(documents, 'unavailable', 0):
        return None
    file = pdfs[0]
    name = str(file.get('name') or '')
    site = PORT_SITE.fullmatch(name[:-4]) if name.lower().endswith('.pdf') else None
    decoded = graph.attachment_bytes(file)
    if not site or not decoded or not decoded[2].startswith(b'%PDF-') or len(decoded[2])>8*1024*1024:
        return None
    selected = [content for filename,content in documents if filename==name]
    if len(selected)!=1:
        return None
    content = selected[0]
    # Technical rows corroborate the exact node, independently of filename.
    row_specs = (
        r'^\s*FE\d+[ \t]+(\d[A-Z]\d{1,3}E)_SE_\d+[ \t]+\S+[ \t]+FTTX_[A-Z0-9_]+\b',
        r'^\s*FT\d+[ \t]+(\d[A-Z]\d{1,3}E)_FT_\d+[ \t]+\S+[ \t]+FTTX_[A-Z0-9_]+\b',
        r'^\s*(?:FA|A)\d+[ \t]+(\d[A-Z]\d{1,3}E)[ \t]+(?:\S+[ \t]+)?FTTX_[A-Z0-9_]+\b',
    )
    technical_nodes = [{m.upper() for m in re.findall(pattern,content,re.I|re.M)} for pattern in row_specs]
    if any(found!={node} for found in technical_nodes):
        return None
    identity = port_site_identity(site)
    address, city = site['address'].strip(), site['city'].strip().title()
    # Corroborate filename against individual map labels, not a fictional
    # printed pairing of the house number and street.
    house, street = address.split(None,1)
    street_key = normalized_address(street)
    lines = content.splitlines()
    if not any(line.strip()==house for line in lines):
        return None
    if not any(normalized_address(line.strip())==street_key for line in lines):
        return None
    typed = list(PORT_SITE.finditer(pid_request+'\n'+field_request))
    if any(port_site_identity(m)!=identity for m in typed):
        return None
    for match in evidence.MAP_ADDRESS.finditer(content):
        if (normalized_address(match[1])!=normalized_address(address) or
                (match[2] and match[2].strip().casefold()!=city.casefold())):
            return None
    for match in PORT_SITE.finditer(content):
        if port_site_identity(match)!=identity:
            return None
    for i, header in enumerate(headers[2:],2):
        older = source[header.end():headers[i+1].start() if i+1<len(headers) else len(source)]
        if (node in {m.group().upper() for m in formats.NODE.finditer(older)}
                and (BODY_DISPATCH_STOP.search(older) or formats.resolved_incident(older))):
            return None
    printed = {}
    for kind,pattern in evidence.PRINT_FIELDS.items():
        found = set(pattern.findall(content))
        if len(found)>1 or (kind=='pid' and found and found!={pid}):
            raise ValueError('Cold install dispatch conflicts with the attached job evidence. Office review required.')
        if found:
            printed[kind] = ('CRQ' if kind=='crq_id' else '')+next(iter(found))
    paperwork = evidence.printed_identifiers(documents,address,{'pid':pid},attachments)
    if (paperwork.get('pid') and paperwork['pid']!=pid
            or paperwork.get('address') and normalized_address(paperwork['address'])!=normalized_address(address)
            or paperwork.get('city') and paperwork['city'].casefold()!=city.casefold()
            or any(kind in printed and printed[kind]!=value for kind,value in paperwork.items())):
        raise ValueError('Cold install dispatch conflicts with the attached job evidence. Office review required.')
    printed.update(paperwork)
    market = formats.EXTRA_CITIES.get(city.casefold()) or graph._market_for(city,'')
    if not market:
        return None
    # A current explicit dispatch classification is distinct from the cold-install
    # request itself. In particular, don't infer an outage from a port count.
    current_instructions = outer+'\n'+pid_request+'\n'+field_request
    explicit_outage = re.search(r'\b(?:run|treat|handle|classify|dispatch)\s+(?:this|it|the\s+job)\s+as\s+(?:an?\s+)?(?:no[ -]+light|low[ -]+light|outage|emergency)\b', current_instructions, re.I)
    if explicit_outage and re.search(r'\b(?:not|never|do not|don[’\']t)\s+(?:run|treat|handle|classify|dispatch)\b', current_instructions, re.I):
        return None
    kind = 'CRQ' if printed.get('crq_id') else 'Outage' if explicit_outage else 'Standard'
    return {'pid':pid,'wo':printed.get('wo',''),'address':address,'city':city,'market':market,
            'ntp_due':'','type':kind,
            'subject':subject,'body':source,'crq_id':printed.get('crq_id',''),'incident_id':'',
            'printed_identifiers':printed,'_body_dispatch':True,'_incident_check_body':pid_request+'\n'+field_request}


def forwarded_port_dispatch(message, attachments, documents):
    """Recognize a generic Job forward only with the current repair, mapped site and node."""
    subject = str(message.get('subject') or '').strip()
    if not re.match(r'^(?:FW|FWD):', subject, re.I) or LIGHT_FORWARD_PREFIX.sub('', subject).casefold() != 'job':
        return None
    origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', origin) or (sender and sender != origin):
        return None
    raw = str((message.get('body') or {}).get('content') or '')
    if len(raw) > 200_000:
        return None
    if str((message.get('body') or {}).get('contentType') or '').lower() == 'html':
        raw = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', raw, flags=re.I))
    source = raw.replace('\r\n', '\n').replace('\r','\n').replace('\xa0',' ').replace('**','')
    headers = list(LIGHT_FORWARD_HEADER.finditer(source))
    if not headers or BODY_DISPATCH_STOP.search(source[:headers[0].start()]):
        return None
    if not re.search(r'\b[A-Z0-9._%+-]+@(?:spectrum|charter)\.com\b', headers[0][1], re.I):
        return None
    end = headers[1].start() if len(headers)>1 else len(source)
    block = source[headers[0].end():end]
    title = LIGHT_FORWARD_SUBJECT_LINE.search(block)
    recipient = re.search(r'(?im)^[ \t]*To:[ \t]*(.*?)(?=^[ \t]*(?:Cc|Subject):)', block, re.S|re.M)
    if (not title or LIGHT_FORWARD_PREFIX.sub('', title[1].strip()).casefold() != 'job'
            or not recipient or not re.search(r'(?i)(?<![a-z0-9._%+-])'+re.escape(origin)+r'\b', recipient[1])):
        return None
    body = block[title.end():]
    request = re.split(r'(?im)^[ \t]*(?:thank[ \t]+you|thanks|regards)[.!,:]?[ \t]*$', body, maxsplit=1)[0]
    if BODY_DISPATCH_STOP.search(body) or not PORT_HANDOFF.search(request):
        return None
    sites = list(PORT_SITE.finditer(request))
    nodes = {m[1].upper() for m in PORT_NODE.finditer(request)}
    ports = {m[1] for m in PORT_NUMBER.finditer(request)}
    if (len(sites) != 1 or len(nodes) != 1 or len(ports) != 1
            or not re.search(r'\b(?:broken|damaged|failed)\s+(?:MST|OTE|fiber terminal)\s+port\b',request,re.I)):
        return None
    site=sites[0]; node=next(iter(nodes)); identity=port_site_identity(site)
    # A matching old address cannot establish a new dispatch. A related
    # cancellation or completed/restored incident is reviewed rather than reopened.
    # Require a real technical map with the exact node and an explicit address
    # label. FreeText annotations are extracted in the existing bounded PDF process.
    maps = {name for name,text in documents if name.lower().endswith('.pdf')
            and re.search(r'\b'+re.escape(node)+r'_(?:SE|A)(?:_|\b)',text,re.I)}
    if not maps or len(maps)>3:
        return None
    map_sites=set()
    selected={}
    for attachment in attachments:
        if attachment.get('isInline') or attachment.get('name') not in maps:
            continue
        decoded=graph.attachment_bytes(attachment)
        if not decoded or len(decoded[2])>8*1024*1024:
            continue
        try:
            result=subprocess.run([sys.executable,str(Path(__file__).with_name('intake_pdf_text.py')),'--map-site-labels'],
                                  input=decoded[2],capture_output=True,timeout=8,check=True)
            labels=result.stdout.decode('utf-8')
        except (OSError,subprocess.SubprocessError,UnicodeError):
            continue
        # Only paired site/node labels, not unstructured annotations.
        for label in labels.split('\n\n'):
            matches=list(PORT_SITE.finditer(label))
            labels_nodes={m[1].upper() for m in PORT_NODE.finditer(label)}
            if len(matches)==1 and len(labels_nodes)==1:
                m=matches[0]; pair=(port_site_identity(m),next(iter(labels_nodes)))
                map_sites.add(pair);selected[pair]=(m['address'].strip(),m['city'].strip().title())
    matching_map_sites = {pair for pair in map_sites if pair[1] == node}
    if len(matching_map_sites) != 1:
        return None
    map_site = next(iter(matching_map_sites))
    # Correct a typed street/city when the same house number and explicit node
    # identify one marked site. Different house numbers still need a decision.
    address,city=selected[map_site]
    if identity != map_site[0] and site['address'].split()[0] != address.split()[0]:
        return None
    for i,h in enumerate(headers[1:],1):
        older=source[h.end():headers[i+1].start() if i+1<len(headers) else len(source)]
        if any(port_site_identity(m) in {identity,map_site[0]} for m in PORT_SITE.finditer(older)) and (BODY_DISPATCH_STOP.search(older) or formats.resolved_incident(older)):
            raise ValueError(LIGHT_RESOLUTION_HOLD)
    market=formats.EXTRA_CITIES.get(city.casefold()) or graph._market_for(city,'')
    if not market:
        return None
    kind=category_for_subject(request)
    if kind=='CRQ':
        return None
    # A matching repair packet may carry the loss of service only in the
    # immediately forwarded dispatch, under a generic "Job" subject.
    if len(headers)>1 and re.search(r'@(?:spectrum|charter)\.com\b',headers[1][1],re.I):
        prior = source[headers[1].end():headers[2].start() if len(headers)>2 else len(source)]
        title = LIGHT_FORWARD_SUBJECT_LINE.search(prior)
        if (title and LIGHT_FORWARD_PREFIX.sub('',title[1].strip()).casefold() == 'job'
                and re.search(r'\bthis port fixed on the OTE in order to restore services?\b',prior,re.I)
                and assignments.assignment_allowed('',prior)
                and not any(port_site_identity(m) not in {identity,map_site[0]} for m in PORT_SITE.finditer(prior))
                and all(m[1].upper()==node for m in PORT_NODE.finditer(prior))):
            kind = 'Outage'
    return {'pid':'','wo':'','address':address,'city':city,'market':market,
            'ntp_due':'','type':kind,
            'subject':subject,'body':source,'incident_id':'','_body_dispatch':True,
            '_incident_check_body':request, '_port_dispatch':True}

def light_forward_subject(subject):
    clean = LIGHT_FORWARD_PREFIX.sub('', subject.strip())
    return LIGHT_FORWARD_SUBJECT.fullmatch(clean)


def forwarded_pid_light_dispatch(message, attachments, documents):
    """Recognize the newest unambiguous, immediate Spectrum splicer dispatch.

    A forwarded subject can contain Re: without being an ordinary reply. For
    this format require a trusted Graycliff forward, the first quoted Spectrum
    dispatch for the same node, an explicit destination and billing PID, and
    corroboration of the full SC site. No PID/location may come from an old
    unrelated reply or a signature.
    """
    subject = str(message.get('subject') or '')
    match = light_forward_subject(subject)
    if not match or not re.match(r'^(?:FW|FWD):', subject.strip(), re.I):
        return None
    origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').casefold()
    sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').casefold()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', origin) or (sender and sender != origin):
        return None
    payload = message.get('body') or {}
    raw = str(payload.get('content') or '')
    if len(raw) > 200_000:
        return None
    if str(payload.get('contentType') or '').casefold() == 'html':
        # Preserve literal angle-bracket mailbox addresses in connector-normalized
        # plain/Markdown bodies as well as ordinary Graph HTML.
        raw = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>',r' \1 ',raw,flags=re.I)
        raw = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', raw, flags=re.I))
    source = raw.replace('\r\n', '\n').replace('\xa0', ' ').replace('**', '')
    headers = list(LIGHT_FORWARD_HEADER.finditer(source))
    spectrum = re.compile(r'\b[A-Z0-9._%+-]+@(?:spectrum|charter)\.com\b', re.I)
    if not headers or not spectrum.search(headers[0][1]):
        return None
    node = (match['site_node'] or match['node']).upper()
    top = source[:headers[0].start()]
    first = source[headers[0].end():headers[1].start() if len(headers)>1 else len(source)]
    title = LIGHT_FORWARD_SUBJECT_LINE.search(first)
    parts = light_forward_subject(' '.join(value for value in title.groups() if value)) if title else None
    if not parts or (parts['site_node'] or parts['node']).upper() != node:
        return None
    request = first[title.end():]
    # A future request for closeout pictures isn't a completion report. Retain
    # the actual completion/cancellation hold for the source thread.
    # A service suffix may follow the road type. Retain it in the job
    # identity and check the same suffix on the field report if present.
    service_street = formats.STREET + r'(?:[ \t]+(?:[A-Z](?=[ \t]*,)|(?:UNIT|APT|STE|SUITE|BLDG|LOT|#)[ \t]*[\w-]{1,10}))?'
    dispatch = re.compile(
        r'\b(?:please\s+)?(?:send|dispatch|roll|engage)\s+(?:out\s+)?(?:(?:a|the|your)\s+)?'
        r'(?:fiber\s+)?splicer\s+(?:out\s+|over\s+)?(?:to|at)\s+'
        r'(?P<address>'+service_street+r')[ \t]*,?[ \t]+'
        r'(?P<city>[A-Za-z][A-Za-z .\x27-]{1,34}?)[ \t]*,?[ \t]*(?P<state>SC[ \t]+)?'
        r'(?P<zip>\d{5})(?:-\d{4})?(?=[ \t]*(?:[.!;]|\n|$))', re.I)
    hits = list(dispatch.finditer(request))
    pids = set(re.findall(r'(?im)^[ \t]*PID(?:[ \t]+for[ \t]+billing)?[ \t]*[:#-][ \t]*(\d{6,12})[ \t]*[.!]?[ \t]*$', request))
    if len(hits) != 1 or len(pids) != 1:
        return None
    hit = hits[0]
    if (re.search(r'\b(?:if|whether|should we|can I|may need to|do not|never|no need to)\b[^.!?\n]{0,80}$', request[:hit.start()], re.I)
            or len({normalized_address(m.group()) for m in re.finditer(service_street, request, re.I)}) > 1):
        raise ValueError('Forwarded light dispatch needs one unconditional crew destination.')
    address, city = hit['address'].strip(), hit['city'].strip().title()
    street, town = normalized_address(address), city.casefold()
    pid = next(iter(pids))
    if match['site'] and (normalized_address(match['site']),match['city'].casefold()) != (street,town):
        raise ValueError('Forwarded light dispatch has conflicting service locations. Office review required.')
    full_site = re.compile(r'(?im)^[ \t]*(?:(?:Address|Adress)[ \t]*:[ \t]*)?(?P<site>'+service_street+r')'
                           r'[ \t]*,?[ \t]+(?P<city>[A-Za-z][A-Za-z .\x27-]{1,34}?)[ \t]*,?[ \t]+SC[ \t]+'
                           r'(?P<zip>\d{5})(?:-\d{4})?[ \t]*[.!]?[ \t]*$')
    related = []
    field_sites = set()
    for i, header in enumerate(headers[1:],1):
        if not spectrum.search(header[1]):
            continue
        block = source[header.end():headers[i+1].start() if i+1<len(headers) else len(source)]
        if node not in {m.group().upper() for m in formats.NODE.finditer(block)}:
            continue
        block_sites = {(normalized_address(m['site']),m['city'].strip().casefold(),m['zip']) for m in full_site.finditer(block)}
        field_sites.update(block_sites)
        if (street,town,hit['zip']) in block_sites:
            related.append(block)
    if field_sites and field_sites != {(street,town,hit['zip'])}:
        raise ValueError('Forwarded light dispatch has conflicting service locations. Office review required.')
    if not hit['state'] and not related:
        return None
    if not assignments.assignment_allowed('',top+'\n'+request+'\n'+'\n'.join(related)) or formats.resolved_incident(source, ignore_future_conditions=True):
        raise ValueError(LIGHT_RESOLUTION_HOLD)
    printed = evidence.printed_identifiers(documents, address, {'pid':pid}, attachments)
    if ((printed.get('address') and normalized_address(printed['address']) != street)
            or (printed.get('city') and printed['city'].casefold() != town)):
        raise ValueError('Forwarded light dispatch conflicts with the attached job location. Office review required.')
    market = formats.EXTRA_CITIES.get(town) or graph._market_for(city, '')
    if not market:
        return None
    return {'pid':printed.get('pid',pid), 'wo':printed.get('wo',''), 'address':printed.get('address',address),
            'city':city,'market':market,'ntp_due':'','type':'CRQ' if printed.get('crq_id') else 'Outage',
            'subject':subject,'body':source,'crq_id':printed.get('crq_id',''),'incident_id':'',
            'printed_identifiers':printed,'_body_dispatch':True,'_incident_check_body':source,
            '_verified_pid_light_dispatch':True}


def forwarded_morning_light_dispatch(message, attachments, documents):
    """Use a current Graycliff handoff and the Spectrum thread for the same mapped node."""
    subject = str(message.get('subject') or '')
    match = light_forward_subject(subject)
    if not match or not re.match(r'^(?:FW|FWD):', subject.strip(), re.I):
        return None
    origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').casefold()
    sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').casefold()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', origin) or (sender and sender != origin):
        return None
    node = (match['site_node'] or match['node']).upper()
    map_node = re.compile(r'(?m)^[ \t]*'+re.escape(node)+r'_A[ \t]*$', re.I)
    if not any(name.lower().endswith('.pdf') and map_node.search(text) for name, text in documents):
        return None

    payload = message.get('body') or {}
    raw = str(payload.get('content') or '')
    if len(raw) > 200_000:
        return None
    if str(payload.get('contentType') or '').lower() == 'html':
        raw = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', raw, flags=re.I))
    source = raw.replace('\r\n', '\n').replace('\xa0', ' ').replace('**', '')
    headers = list(LIGHT_FORWARD_HEADER.finditer(source))
    if not headers:
        return None
    top = source[:headers[0].start()]
    opening = re.split(r'\n[ \t]*\n|\n[ \t]*Get Outlook', top.strip(), maxsplit=1)[0].strip()
    if not LIGHT_MORNING_HANDOFF.fullmatch(opening) or BODY_DISPATCH_STOP.search(top):
        return None

    matching = []
    other = []
    for i, header in enumerate(headers):
        if not re.search(r'\b[A-Z0-9._%+-]+@(?:spectrum|charter)\.com\b', header[1], re.I):
            if i == 0:
                return None
            continue
        end = headers[i+1].start() if i+1 < len(headers) else len(source)
        block = source[header.end():end]
        title = LIGHT_FORWARD_SUBJECT_LINE.search(block)
        if not title:
            if i == 0:
                return None
            continue
        parts = light_forward_subject(' '.join(value for value in title.groups() if value))
        matches = parts and tuple((value or '').casefold() for value in parts.groups()) == tuple(
            (value or '').casefold() for value in match.groups())
        request = block[title.end():]
        if i == 0 and (not matches or not re.search(r'\badding\s+graycliff\b', request, re.I)):
            return None
        (matching if matches else other).append(request)
    dispatch = '\n'.join(matching)
    # A node label alone never establishes authorization, the diagnosis or the job site.
    if (not LIGHT_STATUS.search(dispatch)
            or not re.search(r'\b(?:get\s+(?:someone\s+there|the\s+contractors?\s+(?:engaged|to\s+work))|'
                             r'(?:over|send)\s+to\s+the\s+contractors?\s+to\s+work)\b', dispatch, re.I)):
        return None
    sites = {(normalized_address(site['site']),site['city'].casefold()):
             (site['site'],site['city'].title()) for site in LIGHT_DISPATCH_SITE.finditer(dispatch)}
    if match['site']:
        subject_site = (normalized_address(match['site']),match['city'].casefold())
        if sites and set(sites) != {subject_site}:
            raise ValueError('Forwarded light dispatch has conflicting service locations. Office review required.')
        sites[subject_site] = (match['site'],match['city'].title())
    if len(sites) != 1:
        return None
    (street, town), (address, city) = next(iter(sites.items()))
    printed = evidence.printed_identifiers(documents, address, {}, attachments)
    if ((printed.get('address') and normalized_address(printed['address']) != street)
            or (printed.get('city') and printed['city'].casefold() != town)):
        raise ValueError('Forwarded light dispatch conflicts with the attached job location. Office review required.')
    related = [block for block in other if any(
        normalized_address(site.group()) == street for site in re.finditer(r'\b'+formats.STREET+r'(?![A-Za-z0-9])', block, re.I))]
    incident_text = '\n'.join((opening, dispatch, *related))
    if BODY_DISPATCH_STOP.search(incident_text) or formats.resolved_incident(incident_text):
        raise ValueError(LIGHT_RESOLUTION_HOLD)
    market = 'Florence' if town == 'nichols' else (
        formats.EXTRA_CITIES.get(town) or graph._market_for(city, ''))
    if not market:
        return None
    return {'pid':printed.get('pid',''), 'wo':printed.get('wo',''),
            'address':printed.get('address', address), 'city':city, 'market':market,
            'ntp_due':'', 'type':'CRQ' if printed.get('crq_id') else 'Outage',
            'crq_id':printed.get('crq_id',''), 'subject':subject, 'body':source,
            'incident_id':'', 'printed_identifiers':printed, '_body_dispatch':True,
            '_incident_check_body':incident_text, '_defer_on_call':True}


def morning_light_retry(fields, checked_at):
    if (fields.get('State') != 'Needs review' or fields.get('Job Key')
            or str(fields.get('Detail') or '').split(' Office alert:',1)[0] not in {BODY_DISPATCH_FORMAT_HOLD, LIGHT_RESOLUTION_HOLD, LOCATION_HOLD}):
        return False
    subject = str(fields.get('Subject') or '')
    if not re.match(r'^(?:FW|FWD):', subject.strip(), re.I):
        return False
    if not light_forward_subject(subject):
        return (str(fields.get('Detail','')).startswith(LIGHT_RESOLUTION_HOLD)
                and bool(re.search(r'\bno[ -]light\b.*\btower\b',subject,re.I))
                and recent_source(fields.get('Received At'),checked_at,minutes=60))
    try:
        received = datetime.fromisoformat(str(fields.get('Received At')).replace('Z', '+00:00'))
        return checked_at - timedelta(hours=24) <= received <= checked_at
    except (ValueError, TypeError):
        return False


GREENFIELD_SUBJECT = re.compile(r'(?P<pid>\d{7,12})[ \t]+[A-Za-z][\w .&\x27-]*?,?[ \t]+SC[ \t]+Greenfield', re.I)
GREENFIELD_TEMP = re.compile(
    r'(?:^|[.!?;,]\s+)(?:please\s+|(?:all\s+)?(?:we|you)\s+(?:only\s+)?need\s+to\s+(?:do\s+is\s+)?)?'
    r'(?:lay|place|install|run)\s+(?:a\s+)?temp(?:orary)?(?:\s+(?:fiber|line|feed|drop|cable))?'
    r'\s+(?:out\s+)?(?:to\s+feed|to|at|for)\s+(?P<site>'+formats.STREET+r')(?![A-Za-z0-9])',
    re.I,
)


def greenfield_subject(subject):
    return GREENFIELD_SUBJECT.fullmatch(re.sub(r'^(?:\[EXTERNAL\]\s*)+', '', subject.strip(), flags=re.I))


def greenfield_temporary_assignment(message, attachments, documents, subject, body):
    """Release just the confirmed temporary feed within a Spectrum design packet."""
    match = greenfield_subject(subject)
    if not match:
        return None
    sender = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    delegated = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    if not re.fullmatch(r'[^@\s]+@graycliffent\.com', sender) or (delegated and delegated != sender):
        return None
    raw = str((message.get('body') or {}).get('content') or '')
    raw = re.split(r'''(?is)<blockquote\b|<div\b[^>]*\bid=["'](?:divRplyFwdMsg|appendonsend)["']''', raw, maxsplit=1)[0]
    raw = re.sub(r'</(?:div|li|tr)>', '\n', raw, flags=re.I)
    direct = re.split(
        r'(?im)^[ \t]*(?:>|From:|On .+ wrote:|_{5,}|-{5,}|Get Outlook for|Respectfully\b)',
        graph._plain_text(raw), maxsplit=1,
    )[0]
    if BODY_DISPATCH_STOP.search(direct) or re.search(
            r"\b(?:do not|don['’]t|no need to|if approved|if needed|could we)\b", direct, re.I):
        return None
    request = re.sub(r'\s+', ' ', direct)
    assignments = list(GREENFIELD_TEMP.finditer(request))
    if len(assignments) != 1 or len({normalized_address(m[0]) for m in re.finditer(formats.STREET, request, re.I)}) != 1:
        return None
    address = assignments[0]['site']
    project_id = match['pid']
    printed = evidence.printed_identifiers(documents, address, {'pid': project_id}, attachments)
    packet_city = evidence.greenfield_packet_city(printed.get('pid', project_id), attachments)
    city = printed.get('city', packet_city)
    market = formats.EXTRA_CITIES.get(city.casefold()) or graph._market_for(city, '')
    if not packet_city or not market:
        return None
    return {'pid':printed.get('pid', project_id), 'wo':printed.get('wo',''),
            'address':printed.get('address', address),
            'city':city, 'market':market, 'ntp_due':'', 'type':'CRQ' if printed.get('crq_id') else 'Standard',
            'subject':subject, 'body':body, 'crq_id':printed.get('crq_id',''), 'incident_id':'',
            'printed_identifiers':printed, 'verified_work_package':True}


def parse(message, attachments, *, allow_body_dispatch=True, allow_verified_regular=True, morning_light_retry_detail='', documents=None):
    subject = str(message.get('subject',''))
    body = graph._plain_text((message.get('body') or {}).get('content',''))
    ntp = graph.parse_recognized_ntp(message)
    pid = re.search(r'\b(?:PID|PRISM(?:\s+ID)?|PNG|P(?=\s*#))\s*[:#-]?\s*(\d{6,12})(?!\d)', subject,re.I)
    if not pid:
        pid = re.search(r'^(?:(?:RE|FW|FWD):\s*|\[EXTERNAL\]\s*)*["\s]*(\d{7,12})n?\s+\d+\s',subject,re.I)
    documents = graph._candidate_document_texts(attachments) if documents is None else documents
    if not ntp and not pid:
        if temporary := greenfield_temporary_assignment(message, attachments, documents, subject, body):
            return temporary
    email_crq = formats.crq_id(subject)
    email_site = re.search(r'\b('+formats.STREET+r')(?![A-Za-z])', subject, re.I)
    printed = evidence.printed_identifiers(documents, email_site[1] if email_site else '', {
        'pid': pid[1] if pid else (ntp.prism if ntp else ''), 'crq_id': email_crq,
        'wo': ntp.work_order if ntp else '',
    }, attachments)
    if not (ntp or pid or email_crq or formats.PUSH.search(subject)) and (allow_body_dispatch or morning_light_retry_detail):
        if allow_body_dispatch and (dispatch := forwarded_missing_mst_emergency(message, attachments, documents)):
            return dispatch
        if allow_body_dispatch and (dispatch := forwarded_cold_install(message, attachments, documents)):
            return dispatch
        if allow_body_dispatch and (dispatch := forwarded_port_dispatch(message, attachments, documents)):
            return dispatch
        if (allow_body_dispatch or morning_light_retry_detail in {LIGHT_RESOLUTION_HOLD, LOCATION_HOLD}) and (dispatch := forwarded_pid_light_dispatch(message, attachments, documents)):
            return dispatch
        if dispatch := forwarded_morning_light_dispatch(message, attachments, documents):
            return dispatch
        if morning_light_retry_detail and not allow_body_dispatch:
            raise ValueError(morning_light_retry_detail)
    approval = formats.current_crq(message, body)
    category = approval.get('type') or category_for_message(subject, body)
    if category == 'Standard':
        category = current_graycliff_assignment_type(message, subject) or category
    if category == 'CRQ':
        scheduled = assignments.scheduled_cutover(message, documents)
        if scheduled:
            return scheduled
        prior_packet = assignments.prior_cutover(message, documents)
        if prior_packet:
            return prior_packet
    if allow_verified_regular and not printed.get('crq_id'):
        if category == 'Standard' and not printed and not ntp:
            if subdivision := evidence.subdivision_order(message, attachments, documents):
                return subdivision
        from intake_order_evidence import issued_order
        order = issued_order(message, attachments, documents, category)
        if order:
            return order
    if not ntp and allow_verified_regular and not printed.get('crq_id'):
        order = assignments.work_order(message, attachments, documents, pid[1] if pid else '',
                                      email_site[1] if email_site else '', category)
        if order:
            return order
        if category == 'Standard' and not is_reply_subject(subject):
            designs = assignments.paired_design(message, attachments, documents, email_site[1] if email_site else '')
            if designs:
                return designs
    if category == 'Standard' and printed.get('crq_id'):
        category = 'CRQ'
    if not pid and category == 'Project':
        pid = re.match(r'^\s*(\d{7,12})\s+\S', subject)
    subject_site = re.search(
        r'\b('+formats.STREET+r'(?:[ \t]+(?:unit|apt|suite)[ \t]+[\w -]{1,20})?)[ \t]*,[ \t]*([A-Za-z][A-Za-z .\x27-]{1,32}?)[ \t]*,?[ \t]+(SC|NC)[ \t]*,?[ \t]+\d{5}\b',
        subject, re.I,
    )
    if category == 'Standard' and subject_site and (
        re.search(r'\b(?:no|low)[ -]+light\b', body, re.I)
        and re.search(r'\b(?:engage|dispatch|roll)\s+(?:a\s+)?splicer\b|\b(?:information|details)\s+for\s+a\s+no[ -]+light\b', body, re.I)
    ):
        category = 'Outage'
    ticket_site = ticketed_outage_site(subject, body) if category == 'Standard' and not (ntp or pid or formats.PUSH.search(subject)) else None
    if ticket_site:
        category = 'Outage'
    crq = category == 'CRQ'
    outage = category == 'Outage'
    untyped_crq = crq and not (email_crq or approval.get('type')) and printed.get('crq_id')
    if allow_body_dispatch and not (ntp or pid or formats.PUSH.search(subject)) and (not crq or untyped_crq):
        dispatch = body_dispatch(message, attachments, documents)
        if dispatch and (not crq or dispatch.get('crq_id')):
            return dispatch
    if not ntp and not pid and not printed.get('pid') and not crq and not outage and not formats.PUSH.search(subject):
        if allow_verified_regular and (regular := verified_regular_assignment(message, attachments, documents)):
            return regular
        raise ValueError(BODY_DISPATCH_FORMAT_HOLD)
    parsed = ntp or graph.ParsedNtp('',pid.group(1) if pid else '',subject)
    # A coordinator's signature address is never a job location.
    if ntp:
        parsed.address = ''
        parsed.city = ''
    document_ids={m.group(1) for _,text in documents if re.search(r'Work\s+Order\s*#',text,re.I) and (m:=re.search(r'PRISM\s+ID\s*:\s*(\d+)',text,re.I))}
    if len(document_ids)>1 and not pid:raise ValueError('Multiple NTP jobs are attached. Office review required before importing.')
    parsed = graph.enrich_ntp_from_attachments(parsed,attachments,documents=documents)
    for filename,text in documents:
        document_pid = re.search(r'PRISM\s+ID\s*:\s*(\d+)',text,re.I)
        if not document_pid or (pid and document_pid.group(1)!=pid.group(1)):
            continue
        work_order = re.search(r'Work\s+Order\s*(?:#|No\.?|Number)?\s*:\s*(\d+)',text,re.I)
        city = re.search(r'\b([A-Za-z]+(?:[ \t]+[A-Za-z]+)?),[ \t]*SC[ \t]+\d{5}\b',text,re.I)
        if work_order:
            parsed.work_order = work_order.group(1)
        if city:
            parsed.city = city.group(1).strip().title()
        lines=text.splitlines()
        for index,line in enumerate(lines):
            if 'Job Address' in line and 'Site Contact' in line:
                left,right=line.index('Job Address'),line.index('Site Contact')
                candidate=next((v for v in lines[index+1:] if v.strip()),'')[left:right].strip()
                if re.match(r'^\d+\s+',candidate):
                    parsed.address=candidate
    if not printed.get('pid') and pid and parsed.prism and pid.group(1) != parsed.prism:
        raise ValueError('Subject PID conflicts with the attached NTP. Review the documents.')
    if printed.get('pid'):
        parsed.prism = printed['pid']
    elif not parsed.prism and pid:
        parsed.prism = pid.group(1)
    if printed.get('wo'):
        parsed.work_order = printed['wo']
    # Address in the subject is safer than a coordinator's address in a signature.
    ntp_location=bool(parsed.address and parsed.city and parsed.prism and parsed.work_order)
    forwarded_site = forwarded_work_order_site(body, attachments, parsed.work_order) if ntp and not ntp_location else None
    if forwarded_site and (not parsed.address or normalized_address(parsed.address) == normalized_address(forwarded_site[0])):
        parsed.address, parsed.city, _ = forwarded_site
    address = re.search(r'\b('+formats.STREET+r')(?![A-Za-z])',subject,re.I)
    if address and not parsed.address:
        parsed.address = address.group(1).strip()
    if pid and not ntp_location and not printed.get('address') and not printed.get('pid') and not outage:
        tower = assignments.tower_site(message, documents)
        if tower:
            parsed.address, parsed.city = tower
            ntp_location = True
    appointment = formats.appointment(body) if crq else {}
    calendar_site = forwarded_crq_appointment(subject, body) if crq and not parsed.address and not appointment.get('address') else {}
    if calendar_site:
        appointment = calendar_site
        parsed.state_zip = calendar_site['state']
    elif approval.get('planned_date'):
        appointment['planned_date'] = approval['planned_date']
    if appointment.get('address') and not parsed.address:
        parsed.address=appointment['address'];parsed.city=appointment['city']
    if ticket_site:
        parsed.address, parsed.city = ticket_site
    elif outage and subject_site:
        parsed.address, parsed.city = subject_site[1].strip(), subject_site[2].strip().title()
    if outage and not subject_site and not ticket_site:
        # Incident emails frequently have no PID and put the site only in the body.
        # Require a full location with city/state; exclude known signature offices.
        pattern=r'\b(\d{1,6}\s+[A-Za-z0-9 .#\'-]{2,65}?\s(?:RD|ROAD|ST|STREET|AVE|AVENUE|DR|DRIVE|CT|COURT|LN|LANE|HWY|HIGHWAY))\.?\s*(?:NE|NW|SE|SW)?[, ]+([A-Za-z ]{2,30})[, ]+SC\b'
        locations = formats.incident_text(body)
        # A single explicitly identified MST service site outranks affected homes.
        mst_sites={}
        for mst in re.finditer(r'\bMST\s+(?:feeding|(?:service\s+)?address\s*[:=-]|(?:located\s+)?at)\s*'+pattern,locations,re.I):
            street,city=mst.group(1).strip(),mst.group(2).strip()
            mst_sites[normalized_address(street)]=(street,city)
        destination=formats.dispatch_site(locations)
        if destination:
            parsed.address,parsed.city=destination
        elif len(mst_sites)==1:
            parsed.address,parsed.city=next(iter(mst_sites.values()))
        elif len(mst_sites)>1:
            raise ValueError('Multiple explicit MST service sites. Office review is required.')
        offices = {'170pontiaccenterdr','3998claussenroad','3235scashuadr'}
        explicit_sites = {normalized_address(m[1]):(m[1].strip(),m[2].strip())
                          for m in re.finditer(r'\bAddress\s*:\s*'+pattern,locations,re.I)
                          if re.sub(r'[^a-z0-9]','',m[1].lower()) not in offices}
        if not destination and not mst_sites:
            if len(explicit_sites)==1:
                parsed.address,parsed.city=next(iter(explicit_sites.values()))
            elif len(explicit_sites)>1:
                raise ValueError('Incident email contains multiple possible sites. Office review is required.')
        sites={}
        for found in re.finditer(pattern,locations,re.I):
            street,city=found.group(1).strip(),found.group(2).strip()
            compact=re.sub(r'[^a-z0-9]','',street.lower())
            if compact in offices:
                continue
            if parsed.address and re.sub(r'[^a-z0-9]','',parsed.address.lower())!=compact:
                continue
            sites[compact]=(street,city)
        if len(sites)==1:
            parsed.address,parsed.city=next(iter(sites.values()))
        elif len(sites)>1:
            raise ValueError('Incident email contains multiple possible sites. Office review is required.')
        if parsed.city.lower()=='orangeburge':
            parsed.city='Orangeburg'
    parsed.city=re.sub(r'^(?:Road|Rd|Lane|Ln|Blvd|Boulevard|Dr|Drive|St|Street|Ct|Court|Ave|Avenue)\s+', '', parsed.city, flags=re.I)
    location_text = subject + ' ' + parsed.city + ' ' + parsed.address
    # A city in the job subject outranks column-layout artifacts in a PDF.
    subject_cities = [c for c in graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | ({'cheraw','sumter','lynchburg'} | set(formats.EXTRA_CITIES)) if re.search(r'\b'+re.escape(c)+r'\b',subject,re.I)]
    if len(subject_cities)==1 and not ntp_location and not (outage and subject_site) and not calendar_site and not ticket_site:
        parsed.city=subject_cities[0].title()
    if not parsed.city:
        cities = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | ({'cheraw','sumter','orangeburg','barnwell','blair','lynchburg'} | set(formats.EXTRA_CITIES))
        matches = [c for c in cities if re.search(r'\b'+re.escape(c)+r'\b',location_text,re.I)]
        if matches:
            parsed.city = max(matches,key=len).title()
        elif pid and address and normalized_address(address[1]) == normalized_address(parsed.address):
            parsed.city = (matched_document_city(parsed.address, documents, cities)
                           or matching_filename_city(parsed.address, attachments, cities))
    parsed.address = printed.get('address') or parsed.address
    parsed.city = printed.get('city') or parsed.city
    parsed.market = graph._market_for(parsed.city,parsed.address)
    if parsed.city.lower() == 'maxton' and (
        (forwarded_site and forwarded_site[1:] == ('Maxton', 'NC'))
        or re.search(r'\bMaxton\s*,?\s+NC\b', subject, re.I)
        or re.match(r'^NC\b', parsed.state_zip, re.I)
    ):
        parsed.market = 'Florence'
    if outage and subject_site and subject_site[3].upper() == 'NC' and parsed.city.lower() == 'gibson':
        parsed.market = 'Florence' if parsed.city.lower() == 'gibson' and re.search(r'\bDL-FLORENCE-CONSTRUCTION@charter\.com\b', body, re.I) else ''
    if (outage and parsed.city.lower()=='nichols' and formats.incident_id(subject)
            and re.search(r'\bNichols\s*,?\s*SC\b',subject,re.I)
            and not re.search(r'\bNichols\s*,?\s*NC\b',subject+' '+body,re.I)):
        parsed.market='Florence'
    if parsed.city.lower() in {'cheraw','lynchburg'}:
        parsed.market = 'Florence'
    if parsed.city.lower() in {'orangeburg','barnwell','blair','summerton','edgefield'}:
        parsed.market = 'Columbia'
    if parsed.city.lower() in formats.EXTRA_CITIES:parsed.market=formats.EXTRA_CITIES[parsed.city.lower()]
    if ntp_location and parsed.city.casefold() in ('wedgefield','olanta'):
        parsed.market = 'Florence'
    # For unmapped towns, an explicit Graycliff dispatch list is area evidence.
    # Keep known-city routing authoritative; ambiguous lists never select an area.
    if not parsed.market and parsed.address and parsed.city:
        routing = str((message.get('body') or {}).get('content',''))+' '+json.dumps({k:message.get(k,[]) for k in ('toRecipients','ccRecipients')})
        areas={a.title() for a in re.findall(r'(?<![a-z0-9_.+-])ntp-(columbia|florence)@graycliffent\.com(?![a-z0-9_.-])',routing,re.I)}
        if len(areas)==1:
            parsed.market=areas.pop()
    confirmed_site = ''
    assignment_type = current_graycliff_assignment_type(message, subject)
    if assignment_type == category == 'CRQ':
        confirmed_site = evidence.charter_crq_site(attachments, documents, parsed.address, parsed.prism)
    elif assignment_type == category == 'Project' and parsed.prism:
        cities = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | set(formats.EXTRA_CITIES)
        confirmed_site = evidence.charter_project_site(subject, documents, cities)
        if confirmed_site and not parsed.address:
            parsed.address = (evidence.charter_project_title(subject, documents, confirmed_site)
                              or re.sub(r'^\s*'+re.escape(parsed.prism)+r'\s+', '', subject).strip())
        elif not confirmed_site and not parsed.address and not printed and not parsed.city and allow_verified_regular:
            route = assignments.route_audit(message, attachments, documents, cities)
            if route:
                parsed.address, parsed.market = route
                return dict(pid=parsed.prism, wo='', address=parsed.address, city='', market=parsed.market,
                            ntp_due='', type=category, verified_work_package=True, crq_id='', incident_id='',
                            subject=subject, body=body)
    if confirmed_site:
        parsed.city = printed.get('city') or confirmed_site
        parsed.market = formats.EXTRA_CITIES.get(parsed.city.casefold()) or graph._market_for(parsed.city, '')
    if email_crq and printed.get('crq_id') and email_crq != printed['crq_id']:
        appointment = {}
        approval = {}
    # Do not use dates in a quoted chain as a current NTP deadline.
    return {'pid':parsed.prism,'wo':parsed.work_order,'address':parsed.address,
            'city':parsed.city,'market':parsed.market,'ntp_due':parsed.due_date,
            'type':category,'verified_work_package':bool(confirmed_site),'printed_identifiers':printed,
            'calendar_road_only':bool(calendar_site and not re.match(r'^\d+\s', parsed.address)),
            'subject':subject,'body':body,'crq_id':printed.get('crq_id') or email_crq,'incident_id':formats.incident_id(subject),'planned_date':appointment.get('planned_date',''),'work_shift':approval.get('work_shift','')}

def normalized_address(text):
    text = str(text).lower()
    for long,short in [('road','rd'),('street','st'),('avenue','ave'),('drive','dr'),('court','ct'),('lane','ln'),('highway','hwy')]:
        text = re.sub(r'\b'+long+r'\b',short,text)
    return re.sub(r'[^a-z0-9]','',text)

def may_correct_typed_id(row, item, kind):
    """A matching map can correct an earlier typed value on its active email chain."""
    if not (item.get('printed_identifiers') or {}).get(kind):
        return False
    if re.search(r'\b(?:completed?|billed|cancel\w*)\b', str(row.get('Status','')), re.I) or row.get('Portal Billing Status') == 'Submitted':
        return False
    if kind == 'crq_id' and row.get('Portal Planned Date'):
        return False
    stored = retained_printed_identifiers(row, {})
    if stored.get(kind):
        return False
    return any(normalized_address(m.group()) == normalized_address(item.get('address',''))
               for m in re.finditer(formats.STREET, str(row.get('Task Name') or ''), re.I))


def closed_job(market, fields):
    return (market == 'History' or fields.get('Portal Billing Status') == 'Submitted'
            or bool(re.search(r'\b(?:completed?|billed|cancel\w*)\b', str(fields.get('Status','')), re.I)))


def prepare_incident(message,item):
    """Unlinked, explicit ticketed dispatches are independent of old site work."""
    from intake_guards import prepare_site
    prepare_site(message,item)
    ticket=formats.incident_id(item.get('incident_id') or '')
    if (not ticket or item.get('type')!='Outage' or '_review_target' in item
            or message.get('isDraft') or not assignments.trusted(message) or not assignments.job_mailbox(message)
            or is_reply_subject(message.get('subject') or '') or item.get('_outage_reply')):
        return
    subject=str(message.get('subject') or '')
    if formats.incident_id(subject)!=ticket:
        return
    top=' '.join(assignments.cover_note(message).split())
    if re.search(r"\b(?:stand down|disregard|cancel\w*|hold|do not|don't|don't roll|restored|resolved|already|unless|if|waiting|confirmed completion)\b",top,re.I):
        return
    command=re.search(r'\b(?:send|dispatch|roll|engage)\s+(?:an? |the |your |our |fiber |on[- ]call ){0,4}(?:splicers?|crew|tech(?:nician)?s?)\b',top,re.I)
    if not command and not item.get('_body_dispatch'):
        return
    tickets=set(re.findall(r'\bINC\s*(\d{9,15})\b',subject+' '+top,re.I))
    source=message.get('internetMessageId') or message.get('id')
    if (len(tickets)==1 and source and item.get('address') and item.get('city')
            and not item.get('crq_id') and not item.get('calendar_road_only')):
        item['_new_incident_source']=hashlib.sha256(str(source).encode()).hexdigest()


def has_job_identity(sheet,v):
    # A row with only old attachments or visibility settings is not a job.
    return bool(str(v.get('Task Name') or '').strip()) or not any(
        col.get('title')=='Task Name' for col in sheet.get('columns',[]))


def locate(store, item, linked=None):
    from intake_guards import same_unit_site, city_key
    found = []
    ambiguous_site=False
    for market,sid in SEARCH_SHEETS.items():
        sheet = store.get_sheet(sid,force=True)
        for row in sheet.get('rows',[]):
            v = vals(sheet,row)
            title = str(v.get('Task Name',''))
            incoming_incident=item.get('incident_id','')
            existing_incident=formats.incident_id(v.get('Portal Incident ID','')) or formats.incident_id(title) or formats.incident_id(str(v.get('Notes','')).split('\n')[0])
            # A hub/address can have many outages. Different tickets are different work.
            if incoming_incident and existing_incident and incoming_incident!=existing_incident:
                continue
            match_incident=bool(incoming_incident and incoming_incident==existing_incident)
            match_pid = item['pid'] and (str(v.get('Portal Project ID','')) == item['pid'] or re.search(r'(?<!\d)'+re.escape(item['pid'])+r'(?!\d)',title))
            match_wo = item['wo'] and str(v.get('Portal Work Order','')) == item['wo']
            crqid=item.get('crq_id','');match_crq=bool(crqid and crqid in {str(v.get('Portal CRQ ID','')),formats.crq_id(title),formats.crq_id(str(v.get('Notes','')))})
            same_thread=bool(linked and linked[1]==sid and linked[2]['id']==row['id'])
            if match_crq and item.get('pid') and v.get('Portal Project ID') and item['pid']!=str(v['Portal Project ID']) and not (same_thread and may_correct_typed_id(v,item,'pid')):
                raise GuardReview('CRQ identifier conflicts with the supplied PID.')
            address = normalized_address(re.sub(r'\bloop\b','lp',item['address'],flags=re.I) if item.get('_port_dispatch') else item['address'])
            # Legacy rows often have a CRQ in the title but no PID column.
            # Accept only the full extracted address on one unique row; never fuzzy-match.
            canonical_title = title.lower()
            if item.get('_port_dispatch'):
                canonical_title = re.sub(r'\bloop\b','lp',canonical_title)
            for long,short in [('road','rd'),('street','st'),('avenue','ave'),('drive','dr'),('court','ct'),('lane','ln'),('highway','hwy')]:
                canonical_title=re.sub(r'\b'+long+r'\b',short,canonical_title)
            address_pattern=r'(?<![a-z0-9])'+r'[\W_]*'.join(map(re.escape,address))+r'(?![a-z0-9])'
            address_exists = not item.get('calendar_road_only') and len(address)>7 and re.search(address_pattern,canonical_title)
            if not address_exists and not item.get('calendar_road_only'):
                address_exists=same_unit_site(title,item)
            city_matches = not item['city'] or not v.get('City') or city_key(v['City'])==city_key(item['city'])
            # A newly issued, independent order at a formerly serviced site
            # must not overwrite the old work. Both identifiers must be new.
            if (address_exists and not same_thread and item.get('_ntp_confirmed')
                    and item.get('pid') and item.get('wo') and v.get('Portal Project ID')
                    and v.get('Portal Work Order') and not (match_pid or match_wo or match_crq or match_incident)
                    and closed_job(market, v)):
                continue
            if (item.get('_repeat_source') and address_exists and not same_thread and city_matches
                    and not (match_pid or match_wo or match_crq or match_incident)
                    and closed_job(market, v) and v.get('Portal Intake Key')!=item['_repeat_source']):
                # An independently requested repeat fault is a new event.
                # Preserve completed work and match a retry by its own source.
                continue
            if address_exists and not city_matches and not match_pid and not match_wo:
                raise GuardReview('This street address already exists with a different city. Review before creating a job.')
            match_address = address_exists and city_matches
            existing_crq=str(v.get('Portal CRQ ID') or formats.crq_id(title) or formats.crq_id(str(v.get('Notes',''))))
            if match_address and crqid and existing_crq and crqid!=existing_crq and not (same_thread and may_correct_typed_id(v,item,'crq_id')):
                raise GuardReview('This location already has a different CRQ. Review the maintenance event before linking.')
            existing_type = str(v.get('Portal Job Type') or ('CRQ' if re.search(r'\bCRQ',title+' '+str(v.get('Notes','')),re.I) else 'Standard'))
            if item.get('_return_visit') and (match_address or match_pid or match_wo):
                # Keep an exact open order together. History stays immutable.
                # A retry on an existing outage follows its own original thread.
                if not (match_pid and match_address and v.get('City') and item.get('city')
                        and market in ('History',item['market']) and existing_type in ('Standard','Outage')):
                    raise GuardReview('The return visit conflicts with an existing project or site.')
                if existing_type=='Standard':
                    if linked and not same_thread:
                        continue
                    from intake_return_visit import active_order
                    if not active_order(market,v,item):
                        if same_thread:
                            raise GuardReview('The completed order is still on this thread. Check the return request.')
                        continue
                    found.append((market,sid,row,v))
                    continue
                if not same_thread and closed_job(market,v):
                    raise GuardReview('A prior outage already exists for this return visit. Verify the new event.')
            if (incoming_incident and not existing_incident and not same_thread
                    and item.get('type')=='Outage' and (match_address or match_pid or match_wo)
                    and '_review_target' not in item):
                # A generated/local incident ID is never proof of a particular carrier ticket.
                # Keep exact source retries and real same-thread enrichments idempotent.
                new_source=item.get('_new_incident_source')
                if not new_source or new_source!=v.get('Portal Intake Key'):
                    if not (new_source and existing_type=='Outage' and match_address
                            and closed_job(market,v) and item.get('market') in AREA):
                        ambiguous_site=True
                    continue
            if not same_thread and match_address and (item.get('type')=='Project')!=(existing_type=='Project') and not match_pid and not match_wo:
                raise ValueError('A project at this location is separate from an existing non-project job. Office review required.')
            if not same_thread and match_address and item.get('type')=='Outage' and existing_type!='Outage' and not match_pid and not match_wo:
                raise ValueError('An outage at this address may be a separate event from the existing regular/CRQ job. Office review required before attaching or creating.')
            if match_address and item['pid'] and v.get('Portal Project ID') and item['pid']!=str(v['Portal Project ID']) and not (same_thread and may_correct_typed_id(v,item,'pid')):
                raise GuardReview('This address already has a different project ID. Office review required.')
            if match_pid or match_wo or match_address or match_crq or match_incident:
                if not has_job_identity(sheet,v):
                    raise GuardReview('The matching record has no job title. Verify the original before linking.')
                found.append((market,sid,row,v))
    if len(found)>1 and linked and any(row[1:3]==linked[1:3] for row in found):
        # Follow-ups for an existing construction / service-return pair use
        # their exact thread and matching PID, never just a shared address.
        matches=[r for r in found if r[1:3]==linked[1:3]]
        if (len(matches)==1 and len(found)==2 and len({r[0] for r in found})==1
                and {r[3].get('Portal Job Type') for r in found}=={'Standard','Outage'}
                and len({str(r[3].get('Portal Project ID') or '') for r in found})==1
                and all(r[3].get('Portal Project ID') for r in found)
                and any(str(r[3].get('Notes') or '').startswith('Service return.\n') for r in found)
                and not (item.get('crq_id') or item.get('incident_id'))
                and not (item.get('wo') and str(matches[0][3].get('Portal Work Order') or '')!=item['wo'])):
            found=matches
    if ambiguous_site and not found:
        raise GuardReview('A different thread at this site has no confirmed incident number. Verify dispatch before linking.')
    if len(found)>1:
        from intake_guards import phase_matches
        found = phase_matches(found, item, linked)
    if len(found)>1:
        raise GuardReview('Multiple existing jobs match this identifier. Review before changing a job.')
    match=found[0] if found else None
    check_match(match or linked,item,linked)
    return match

def thread_match(store, message):
    thread = str(message.get('conversationId') or '')
    if not thread:
        return None
    matches = []
    for market,sid in SEARCH_SHEETS.items():
        sheet = store.get_sheet(sid,force=True)
        for row in sheet.get('rows',[]):
            old = vals(sheet,row)
            try:
                threads = json.loads(str(old.get('Portal Email Threads') or '[]'))
            except (ValueError,TypeError):
                threads = []
            if isinstance(threads,list) and thread in threads:
                if not has_job_identity(sheet,old):
                    raise GuardReview('A reply would attach to an empty job record. Verify the original work order.')
                matches.append((market,sid,row,old))
    if len(matches)>1:
        raise GuardReview('This email chain is linked to multiple jobs. Office review required.')
    return matches[0] if matches else None

def subject_key(value):
    value = re.sub(r'^(?:(?:RE|FW|FWD):\s*|\[EXTERNAL\]\s*)+', '', str(value).strip(), flags=re.I)
    return ' '.join(value.casefold().split())


def reviewed_cutover_match(store, message):
    """Reuse an office-confirmed, specific cutover subject when Outlook starts a new chain.

    This can only select one existing CRQ job; it cannot create a job or learn
    associations from unreviewed mail. Conflicting sites still require review.
    """
    subject = subject_key(message.get('subject', ''))
    if not re.fullmatch(r'cutover\s+[\w\'-]+(?:\s+[\w\'-]+)+', subject):
        return None
    sender = str(message.get('from', {}).get('emailAddress', {}).get('address', '')).lower()
    if sender.rsplit('@', 1)[-1] not in {'spectrum.com', 'charter.com', 'graycliffent.com', 'firstdigitalsc.com'}:
        return None
    ledger = store.get_sheet(ledger_id(store), force=True)
    keys = {str(v.get('Job Key', '')) for row in ledger.get('rows', [])
            if (v := vals(ledger, row)).get('State') == 'Imported'
            and str(v.get('Detail', '')).startswith('Reviewed in portal by ')
            and subject_key(v.get('Subject', '')) == subject}
    keys.discard('')
    if len(keys) > 1:
        raise ValueError('This reviewed cutover subject is linked to multiple jobs. Office review required.')
    if not keys:
        return None
    area, rid = next(iter(keys)).split(':', 1)
    market = area.title()
    if market not in AREA:
        return None
    sheet = store.get_sheet(AREA[market], force=True)
    rows = [r for r in sheet.get('rows', []) if str(r['id']) == rid]
    if len(rows) != 1:
        return None
    row = rows[0]
    old = vals(sheet, row)
    if old.get('Portal Job Type') != 'CRQ':
        return None
    body = graph._plain_text((message.get('body') or {}).get('content', ''))
    appointment = formats.appointment(body)
    if appointment.get('address'):
        # A title may omit Drive after a street name ending in Trace.
        address = normalized_address(appointment['address'])
        titles = {normalized_address(m.group()) for m in re.finditer(formats.STREET, str(old.get('Task Name', '')), re.I)}
        if address.endswith('tracedr'):
            address = address[:-2]
        if address not in titles or (appointment.get('city') and
                normalized_address(appointment['city']) != normalized_address(old.get('City', ''))):
            raise ValueError('Appointment location conflicts with the reviewed cutover job. Office review required.')
    incoming_crq = formats.crq_id(body)
    existing_crq = str(old.get('Portal CRQ ID') or formats.crq_id(str(old.get('Task Name', ''))+' '+str(old.get('Notes', ''))))
    if incoming_crq and existing_crq and incoming_crq != existing_crq:
        raise ValueError('Appointment CRQ conflicts with the reviewed cutover job. Office review required.')
    return market, AREA[market], row, old


def message_item(store, message, attachments, *, allow_body_dispatch=True, allow_verified_regular=True, morning_light_retry_detail=''):
    from intake_instructions import require_office_review
    require_office_review(store, message)
    documents = graph._candidate_document_texts(attachments)
    from intake_packets import plan_packets
    packets = plan_packets(store, message, attachments, documents, allow_new=allow_body_dispatch)
    if packets:
        return {'_packets':packets}
    fillin = spectrum_market_fillin(message, attachments, documents)
    confirmed_scope = spectrum_scope(message, attachments, fillin=fillin or False, documents=documents)
    # A scheduling follow-up can contain an order for a different project.
    # Do not create or link the other site while processing an audit request.
    audit = re.match(r'^\s*(\d{7,12})\s+',str(message.get('subject') or ''))
    if audit and assignments.trusted(message) and re.search(
            r'\bschedule\s+(?:a\s+)?CRQ\s+to\s+start\s+(?:the\s+)?(?:strand|case)\s+audits?\b',
            ' '.join(assignments.current(message)[0].split()),re.I):
        ids = {m[1] for _,text in documents for m in assignments.FORM_IDS.finditer(text)}
        if ids - {audit[1]}:
            raise ValueError('The attached order and requested audit identify different projects.')
    # Office-only records remain safe during delayed retries. Their creation
    # cannot schedule a crew, release documents or generate an acknowledgment.
    if allow_verified_regular and not fillin:
        from intake_tracking import held_packet
        tracking = held_packet(message, attachments, documents)
        if tracking:
            return tracking
    linked = thread_match(store,message)
    if linked and linked[0]=='History':
        from intake_duplicate_return import followup
        if correspondence:=followup(store,message,linked,attachments,documents):
            return correspondence
    if not fillin and (allow_body_dispatch or morning_light_retry_detail==LIGHT_RESOLUTION_HOLD):
        from intake_return_visit import recognize
        if dispatch:=recognize(message,attachments,documents):
            dispatch['email_deadline']={}
            return dispatch
    if not linked and allow_body_dispatch and not fillin:
        from intake_outage_evidence import forwarded_outage
        from intake_site_recovery import recover_outage
        if dispatch := (forwarded_outage(message, attachments, documents)
                        or recover_outage(message, attachments, documents)):
            dispatch['email_deadline'] = email_deadlines.completion_deadline(message, dispatch['body'])
            return dispatch
    incident_target = None
    greenfield_target = None
    try:
        item = parse(message, attachments, allow_body_dispatch=allow_body_dispatch, allow_verified_regular=allow_verified_regular,
                     morning_light_retry_detail=morning_light_retry_detail, documents=documents)
        if fillin:
            item.update(fillin)
    except ValueError as exc:
        # A manually approved, scheduled Standard job can already carry this exact
        # source key and conversation. Retain the original email and files on it
        # even when quoted history triggers the outage resolution guard. Never
        # use this path to create a job, assign an on-call tech, or reopen a job.
        original_key = hashlib.sha256(str(message.get('internetMessageId') or message.get('id','')).encode()).hexdigest()
        if (str(exc) == LIGHT_RESOLUTION_HOLD and morning_light_retry_detail == LIGHT_RESOLUTION_HOLD
                and linked and light_forward_subject(str(message.get('subject','')))):
            old = linked[3]
            origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').casefold()
            if (re.fullmatch(r'[^@\s]+@graycliffent\.com', origin)
                    and old.get('Portal Intake Key') == original_key
                    and old.get('Portal Job Type') == 'Standard'
                    and old.get('Portal Planned Date')
                    and str(old.get('Status','')).strip().casefold() == 'not started'
                    and linked[0] == 'Florence'):
                item = {'pid':str(old.get('Portal Project ID','')), 'wo':str(old.get('Portal Work Order','')),
                        'address':str(old.get('Task Name','')), 'city':str(old.get('City','')),
                        'market':linked[0], 'ntp_due':'', 'type':'Standard', 'subject':str(message.get('subject','')),
                        'body':graph._plain_text((message.get('body') or {}).get('content','')), 'incident_id':''}
                item['email_deadline'] = email_deadlines.completion_deadline(message, item['body'])
                return item
        if str(exc).startswith(('Incident email contains multiple possible sites.', 'Multiple explicit MST service sites.')):
            subject=str(message.get('subject',''))
            incident=formats.incident_id(subject)
            exact=locate(store,{'pid':'','wo':'','address':'','city':'','incident_id':incident}) if incident else None
            if exact:
                old=exact[3]
                return {'pid':str(old.get('Portal Project ID','')),'wo':str(old.get('Portal Work Order','')),
                        'address':str(old.get('Task Name','')),'city':str(old.get('City','')),
                        'market':exact[0],'ntp_due':'','type':str(old.get('Portal Job Type') or 'Outage'),
                        'subject':subject,'body':graph._plain_text((message.get('body') or {}).get('content','')),
                        'incident_id':incident}
        if not str(exc).startswith('Email format needs review:'):
            raise
        if not linked and allow_body_dispatch:
            fallback = assignments.direct_dispatch(message, attachments, documents, confirmed_scope)
            if fallback:
                fallback['email_deadline'] = email_deadlines.completion_deadline(message, fallback['body'])
                return fallback
        subject = str(message.get('subject',''))
        incident = formats.incident_id(subject)
        sender = str(message.get('from', {}).get('emailAddress', {}).get('address', '')).lower()
        if not linked and incident and sender.rsplit('@', 1)[-1] in {'spectrum.com', 'charter.com', 'graycliffent.com', 'firstdigitalsc.com'}:
            exact = locate(store, {'pid':'', 'wo':'', 'address':'', 'city':'', 'incident_id':incident})
            if exact and exact[3].get('Portal Job Type') == 'Outage':
                linked = incident_target = exact
        reply_prefix = re.match(r'^(?:(?:Re):\s*|\[EXTERNAL\]\s*)+', subject.strip(), re.I)
        reply_project = greenfield_subject(subject.strip()[reply_prefix.end():]) if reply_prefix and re.search(r'\bRe:', reply_prefix[0], re.I) else None
        if reply_project:
            if sender.rsplit('@', 1)[-1] not in {'spectrum.com', 'charter.com', 'graycliffent.com', 'firstdigitalsc.com'}:
                raise
            exact = locate(store, {'pid':reply_project['pid'], 'wo':'', 'address':'', 'city':''})
            if exact and linked and (linked[1], linked[2]['id']) != (exact[1], exact[2]['id']):
                raise ValueError('The greenfield reply names a different job from the linked conversation.')
            if exact and str(exact[3].get('Portal Project ID','')) == reply_project['pid']:
                linked = greenfield_target = exact
            elif linked and retained_printed_identifiers(linked[3], {}).get('pid'):
                greenfield_target = linked
            else:
                raise
        if not linked:
            linked = reviewed_cutover_match(store, message)
        if not linked:
            subject=str(message.get('subject',''))
            address=re.search(r'\b(\d{1,6}\s+(?:US\s+\d+|[A-Za-z0-9 .#\'-]+?\s(?:RD|ROAD|ST|STREET|AVE|AVENUE|DR|DRIVE|CT|COURT|LN|LANE|HWY|HIGHWAY)))(?![A-Za-z])',subject,re.I)
            if address:
                linked=locate(store,{'pid':'','wo':'','address':address.group(1),'city':''})
            if not linked:
                if getattr(documents, 'unavailable', 0):
                    raise IncompleteIntakeEvidence('An attachment could not be read for job evidence.') from exc
                raise
        # Only an established chain may supply context for an otherwise unrecognized reply.
        subject = str(message.get('subject',''))
        if re.search(r'\b(?:PID|PRISM|CRQ)\s*[:#]?\s*\d+',subject,re.I):
            raise ValueError('Reply identifiers could not be verified. Office review required.')
        old=linked[3]
        item={'pid':str(old.get('Portal Project ID','')),'wo':str(old.get('Portal Work Order','')),
              'address':str(old.get('Task Name','')),'city':str(old.get('City','')),
              'market':linked[0],'ntp_due':'','type':str(old.get('Portal Job Type') or 'Standard'),
              'subject':subject,'body':graph._plain_text((message.get('body') or {}).get('content','')),
              'incident_id':incident}
        if incident_target:
            item['_incident_reply_target'] = (incident_target[1], incident_target[2]['id'])
        if greenfield_target:
            item['_greenfield_reply_target'] = (greenfield_target[1], greenfield_target[2]['id'])
    if (not linked and allow_body_dispatch and not item.get('_cutover_source') and
            (not (item.get('address') and item.get('market')) or
             not (confirmed_scope or item.get('verified_work_package') or item.get('_body_dispatch') or item.get('_verified_work_order')))):
        item = assignments.direct_dispatch(message, attachments, documents, confirmed_scope) or item
    if linked:
        from intake_coverage import funding_evidence
        if not item.get('_ntp_confirmed') and funding_evidence(message, linked, documents, attachments):
            item['_funding_evidence'] = True
        retained=retained_printed_identifiers(linked[3], item)
        if retained.get('crq_id') and item.get('crq_id') and item['crq_id']!=retained['crq_id']:
            raise GuardReview('Current CRQ differs from the verified plan. Check the maintenance event before linking.')
        item.update(retained)
        if allow_body_dispatch and allow_verified_regular and not fillin:
            import intake_escalation
            if intake_escalation.instruction(message, attachments) and intake_escalation.eligible(message, linked):
                item['_outage_reply'] = (linked[1],linked[2]['id'],linked[3]['Portal Intake Key'])
    elif allow_verified_regular and not (item.get('_cutover_source') or item.get('_verified_work_order')) and (not (item.get('address') and item.get('market'))
                                    or not (confirmed_scope or item.get('verified_work_package') or item.get('_body_dispatch'))):
        regular = verified_regular_assignment(message, attachments, documents)
        if regular and (confirmed_scope or regular.get('_verified_work_order')):
            if item['type'] in {'CRQ','Project'}:
                regular['type'] = item['type']
            item = regular
    intake_schedule.recognize(store,message,item,linked,documents)
    # Replies may inherit the scope of one exact existing operational job.
    prepare_incident(message,item)
    # New jobs require affirmative Spectrum evidence, not just a PID or city.
    if not (confirmed_scope or item.get('_carrier_work') or item.get('verified_work_package') or item.get('_body_dispatch') or item.get('_verified_work_order') or item.get('_cutover_source')) and not linked and not locate(store,item):
        if getattr(documents, 'unavailable', 0):
            raise IncompleteIntakeEvidence('An attachment could not be read for job evidence.')
        raise ValueError(SPECTRUM_SCOPE_HOLD)
    if not linked and not item.get('_cutover_source') and not (item.get('address') and item.get('market')) and getattr(documents, 'unavailable', 0):
        raise IncompleteIntakeEvidence('An attachment could not be read for the job location.')
    item['email_deadline'] = email_deadlines.completion_deadline(message, item['body'])
    return item

def original_before_write(token, message):
    """Keep a Graph outage on the retryable side of the first job mutation."""
    try:
        raw = graph.get_message_mime(token, message['id'])
    except Exception as exc:
        raise IncompleteIntakeEvidence('Original email could not be retrieved.') from exc
    if not isinstance(raw, bytes) or not raw:
        raise IncompleteIntakeEvidence('Original email could not be retrieved.')
    return raw


def merge_document_review(prior,*notices):
    """Keep manual lines intact. A retried source must not append the same follow-up twice."""
    lines=str(prior or '').splitlines()
    for notice in notices:
        for line in str(notice or '').splitlines():
            if line.strip() and line not in lines:
                lines.append(line)
    combined='\n'.join(lines)
    if len(combined)>3900:
        raise ValueError('Field review notes are full. Preserve the office instructions.')
    return combined


def save_message(store, token, message, item, attachments, key, state, db=None, retry_db=None):
    from intake_direct import authorized
    if (db is not None or retry_db is not None) and '_review_target' not in item and not message.get('_separate_packet') and not authorized(message):
        message = dict(message, _original_mime=original_before_write(token, message))
    with JOB_WRITE_GUARD:
        market, sid, row, jobtype, closed = save_job_row(store, message, item, key, state, db, retry_db)
    jobkey = market.lower()+':'+str(row['id'])
    state['_saved_job_key'] = jobkey
    if '_review_target' in item:
        state['attachment_followup'] = capture_review_files(
            store, token, message, sid, row['id'], attachments, key, stream=item.get('_review_stream', False))
    else:
        # A damaged ZIP or cloud reference does not undo a confirmed job.
        # Only a verified retained original permits document follow-up.
        try:
            capture_email_files(store, token, message, sid, row['id'], attachments, key)
        except SourceAttachmentIssue:
            if message.get('_separate_packet') or not retained_import(store, key, jobkey):
                raise
            item['_source_followup'] = 'Original email retained. Check work files for a linked, missing or unreadable attachment.'
            item['_document_followup'] = ' '.join(filter(None, [item.get('_document_followup'), item['_source_followup']]))
    import intake_readback as readback
    readback.verify(store,sid,row['id'],item,db=db or retry_db,key=key)
    if jobtype=='Project' and market!='History' and not closed and not item.get('_suppress_dispatch'):
        try:
            from mail_automation import bridge
            bridge(store,'POST','/fdgc/v1/project-provision',{'jobKey':market.lower()+':'+str(row['id'])})
        except Exception:
            ensure_columns(store,sid,['Portal Project Setup Review'])
            write(store,sid,{'Portal Project Setup Review':'Project sheet/form setup needs office review; open Office project setup to retry.'},row['id'])
    if market!='History' and not item.get('_pending_order') and not item.get('_suppress_dispatch'):
        # Nonfinancial details and safe field documents are separate from the
        # retained original NTP/email. A document problem must not suppress dispatch.
        try:
            from field_documents import sync_row
            result=sync_row(store,sid,row['id'])
            review=result.get('review','') if isinstance(result,dict) else ''
            followup=merge_document_review(review,item.get('_document_followup'))
            write(store,sid,{'Portal Field Document Review':followup},row['id'])
        except Exception:
            try:
                sheet=store.get_sheet(sid,force=True)
                current=vals(sheet,next(r for r in sheet['rows'] if r['id']==row['id']))
                review=merge_document_review(current.get('Portal Field Document Review'),item.get('_document_followup'),
                        'Field-document extraction needs office review. Original source files remain office-only.')
                write(store,sid,{'Portal Field Document Review':review},row['id'])
            except Exception:
                item['_source_followup'] = 'Original email saved. Field document status could not be confirmed. Check attachments.'
    # The operational sheets intentionally use comments to mark work complete.
    # Preserve that existing workflow: an incoming email is source material,
    # not a field completion comment. Its full body and images are in the .eml
    # and extracted attachments above, with its receipt in the intake ledger.
    if db is not None and not item.get('_pending_order') and not item.get('_suppress_dispatch'):
        import intake_receipt
        options = {'separate':True} if message.get('_separate_packet') else {}
        readback.verify(store,sid,row['id'],item,db=db or retry_db,key=key)
        state['acknowledgment']=intake_receipt.finish(store,db,token,jobkey,key,**options)
    return jobkey

def retained_printed_identifiers(row, item):
    try:
        saved = json.loads(str(row.get('Portal Printed Identifiers') or '{}'))
    except (ValueError, TypeError):
        return {}
    if not isinstance(saved, dict):
        return {}
    printed = item.get('printed_identifiers') or {}
    address = normalized_address(item.get('address') or '')
    if address and not printed and not any(
            normalized_address(m.group()) == address
            for m in re.finditer(formats.STREET, str(row.get('Task Name') or ''), re.I)):
        return {}
    updates = {kind: saved[kind] for kind in ('pid','wo','crq_id') if saved.get(kind) and not printed.get(kind)}
    if updates.get('crq_id') and item.get('crq_id') and item['crq_id'] != updates['crq_id']:
        updates.update(planned_date='', work_shift='')
    return updates


def create_job_once(store, sid, values, key, db):
    """Claim first delivery before POST. A lost response permits only a read."""
    if db is not None:
        with db() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS operations_mail (message_key TEXT PRIMARY KEY, job_key TEXT, state TEXT)')
            inserted = connection.execute("INSERT OR IGNORE INTO operations_mail VALUES (?, '', 'Saving job')", (key,)).rowcount
            if inserted != 1:
                raise RuntimeError('A previous job creation attempt is already recorded.')
    try:
        return write(store, sid, values)
    except Exception:
        # This source was absent immediately before POST. Require a unique
        # exact key and unchanged identity, never the street or a PID alone.
        sheet = store.get_sheet(sid, force=True)
        matches = [(row, fields) for row in sheet.get('rows', [])
                   if (fields := vals(sheet, row)).get('Portal Intake Key') == key]
        if len(matches) != 1 or any(str(matches[0][1].get(field) or '') != str(values.get(field) or '')
                                    for field in ('Task Name', 'Portal Project ID', 'Portal Work Order', 'Portal Job Type')):
            raise
        return matches[0][0]


def assign_on_call(store, market, values):
    from intake_coverage import assign_on_call as assign
    return assign(store, market, values)


def _assign_and_remember(store,market,values,item,db,source):
    item['_office_action']=assign_on_call(store,market,values)
    if not values.get('Portal Claimed By'):
        return
    expected={k:values.get(k) for k in ('Portal Claimed By','Assigned Technician','Portal Assigned At')}
    item['_auto_assignment']=expected
    if db is not None:
        # A retry after a partial save must validate the original shift as well.
        with db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS operations_meta (key TEXT PRIMARY KEY, value TEXT)')
            c.execute('INSERT OR REPLACE INTO operations_meta VALUES (?,?)',
                      ('auto_shift:'+source,json.dumps(expected)))


def save_job_row(store, message, item, key, state, db, retry_db=None):
    import intake_readback as readback
    state.pop("acknowledgment",None)
    if db is not None or retry_db is not None:
        message=dict(message,_intake_at=now())
    linked = thread_match(store,message)
    if '_return_handoff' in item:
        from intake_duplicate_return import save_followup
        return save_followup(store,message,item,key,state,linked)
    prepare_incident(message,item)
    found = locate(store,item,linked)
    if item.get('_purchase_order_handoff') and found and str(found[3].get('Portal Intake Key','')) != key:
        raise GuardReview('The attached purchase order is already on an existing job. Confirm the work order for this separate dispatch before saving.')
    pending = bool(item.get('_pending_order'))
    escalation = item.get('_outage_reply')
    item.pop('_auto_assignment',None)
    item.pop('_alert_source',None)
    item.pop('_office_action',None)
    if escalation:
        import intake_escalation
        if (not linked or escalation != (linked[1], linked[2]['id'], linked[3].get('Portal Intake Key'))
                or not intake_escalation.instruction(message,[]) or pending or '_review_target' in item):
            raise ValueError('The original job changed during outage confirmation.')
        if not intake_escalation.eligible(message,linked):
            escalation = None
    if pending:
        if (item.get('type')!='Standard' or item.get('market') not in AREA or not item.get('address')
                or item.get('ntp_due') or item.get('planned_date') or item.get('crq_id') or item.get('incident_id')
                or not item.get('_pending_reason') or not item.get('verified_work_package')
                or not assignments.trusted(message) or not assignments.job_mailbox(message)):
            raise ValueError('The held packet does not establish a verified office site.')
        if linked and (not found or (linked[1],linked[2]['id'])!=(found[1],found[2]['id'])):
            raise ValueError('The held packet does not match its existing email thread.')
        if found:
            existing = found[3]
            if (found[0] not in (item['market'],'History')
                    or any(item.get(k) and existing.get(c) and str(existing[c])!=item[k]
                           for k,c in [('pid','Portal Project ID'),('wo','Portal Work Order')])
                    or (existing.get('Portal Job Type') or 'Standard')!='Standard'
                    or (item['city'] and existing.get('City') and
                        item['city'].casefold()!=str(existing['City']).strip().casefold())
                    or normalized_address(item['address']) != normalized_address(str(existing.get('Task Name','')).split('·')[-1])):
                raise ValueError('A held packet conflicts with an existing job. Confirm before linking.')
    if '_packet_target' in item and item['_packet_target'] != ((found[1],found[2]['id']) if found else None):
        raise ValueError('A work packet changed during intake. Check the matching job before retrying.')
    if item.get('_cutover_source'):
        if not found:
            raise ValueError(LOCATION_HOLD)
        if (found[3].get('Portal Job Type') != 'CRQ' or str(found[3].get('Portal Project ID')) != item['pid']
                or not re.search(r'\b'+re.escape(item['address'].rsplit(' ',1)[0])+r'\b',str(found[3].get('Task Name','')),re.I)):
            raise ValueError('Earlier cutover packet differs from the scheduled job.')
    if linked:
        if item.get('_body_dispatch'):
            old = linked[3]
            street_pattern = formats.STREET.replace('TRACE|TRCE','TRACE|TRCE|LP|LOOP') if item.get('_port_dispatch') else formats.STREET
            if item.get('_verified_pid_light_dispatch'):
                street_pattern += r'(?:[ \t]+(?:[A-Z](?=[ \t]*(?:,|$))|(?:UNIT|APT|STE|SUITE|BLDG|LOT|#)[ \t]*[\w-]{1,10}))?'
            canonical = lambda value: normalized_address(re.sub(r'\bloop\b','lp',value,flags=re.I)) if item.get('_port_dispatch') else normalized_address(value)
            sites = {canonical(m.group()) for m in re.finditer(
                street_pattern+r'\b', str(old.get('Task Name') or ''), re.I)}
            if (canonical(item['address']) not in sites
                    or str(old.get('City') or '').strip().casefold() != item['city'].casefold()):
                raise ValueError('Body dispatch site conflicts with the job on this email chain. Office review required.')
        if found and (found[1],found[2]['id'])!=(linked[1],linked[2]['id']):
            raise GuardReview('Reply identifiers conflict with the job linked to this chain. Office review required.')
        old=linked[3]
        old_incident=formats.incident_id(old.get('Portal Incident ID','')) or formats.incident_id(old.get('Task Name','')) or formats.incident_id(str(old.get('Notes','')).split('\n')[0])
        if item.get('incident_id') and old_incident and item['incident_id']!=old_incident:
            raise GuardReview('This email chain contains a different incident ticket. Office review required before linking separate outages.')
        if item['pid'] and old.get('Portal Project ID') and item['pid']!=str(old['Portal Project ID']) and not may_correct_typed_id(old,item,'pid'):
            raise GuardReview('Reply PID differs from this chain’s job. Office review required.')
        if item['wo'] and old.get('Portal Work Order') and item['wo']!=str(old['Portal Work Order']) and not may_correct_typed_id(old,item,'wo'):
            raise GuardReview('Reply work order differs from this chain’s job. Office review required.')
        found=linked
    if '_greenfield_reply_target' in item and (not found or (found[1], found[2]['id']) != item['_greenfield_reply_target']):
        raise ValueError('The job for this greenfield reply changed before saving. Office review required.')
    if '_incident_reply_target' in item and (not found or (found[1], found[2]['id']) != item['_incident_reply_target']):
        raise ValueError('The job for this incident changed before saving. Office review required.')
    if '_review_target' in item:
        actual = found[0].lower()+':'+str(found[2]['id']) if found else ''
        if actual != item['_review_target']:
            raise ValueError('A matching job changed while you were reviewing. Refresh and select the matching job before saving.')
    from intake_guards import check_withdrawal
    check_withdrawal(message, item, key, creating=not found)
    intake_schedule.revalidate(message,item,found)
    if found:
        market,sid,row,old = found
        if (old.get('Portal Job Type')=='CRQ' and item.get('planned_date') and not closed_job(market,old)
                and not is_reply_subject(item.get('subject',''))
                and formats.newer_source(message.get('receivedDateTime') or now(),old.get('Portal Email Updated At'))):
            from intake_changes import check_window
            check_window(message,item)
        from intake_coverage import release_notice
        issue = release_notice(message, old, item, same_thread=bool(linked))
        if issue:
            item['_office_action'] = issue
        if item.get('_ntp_confirmed') and old.get('Portal Work Order') and str(old['Portal Work Order']) != item.get('wo'):
            raise GuardReview('The issued order conflicts with an existing job identifier.')
        if not linked:
            # Even an exact WO match must not replace another PID, or vice versa.
            old_pid = str(old.get('Portal Project ID') or '')
            old_wo = str(old.get('Portal Work Order') or '')
            if ((old_pid and item.get('pid') and old_pid != item['pid'])
                    or (old_wo and item.get('wo') and old_wo != item['wo'])):
                raise GuardReview('The issued order conflicts with an existing job identifier.')
    else:
        from intake_changes import validate_new
        validate_new(message, item)
        from intake_changes import check_window, needs_window
        waiting_for_window=needs_window(message,item)
        if not waiting_for_window:
            check_window(message, item)
        assignments.validate_new_light_forward(message, item)
        if not pending and assignments.trusted(message) and '_review_target' not in item:
            instruction = assignments.cover_note(message)
            _, handoff = assignments.current(message)
            if (assignments.withheld_instruction(item['subject']+' '+instruction)
                    or (not instruction and assignments.withheld_instruction(handoff))):
                raise ValueError('A duplicate or withheld request cannot start a new job.')
        if assignments.trusted(message) and (item.get('wo') or re.search(r'\bNTP\b',item['subject'],re.I)):
            instruction, handoff = assignments.current(message)
            if re.search(r'\b(?:you (?:have )?(?:already )?(?:done|completed)|'
                         r'already (?:been )?(?:completed|spliced)|(?:work|job) was (?:done|completed))\b',
                         ' '.join((instruction+' '+handoff).split()),re.I):
                raise ValueError('Late paperwork for completed work requires an existing job.')
        if (not pending and assignments.trusted(message) and '_review_target' not in item
                and not assignments.assignment_allowed(item['subject'], assignments.current(message)[0])):
            raise ValueError('Current message is not an active assignment. Check before opening a job.')
        market = item['market']
        if market not in AREA or not item['address']:
            raise ValueError(LOCATION_HOLD)
        if item['type']=='Outage' and formats.resolved_incident(item.get('_incident_check_body', item['body']),
                ignore_future_conditions=bool(item.get('_verified_pid_light_dispatch'))):
            raise ValueError(LIGHT_RESOLUTION_HOLD)
        sid = AREA[market]
        row,old = None,{}
        if waiting_for_window:
            pending=True
            item.update(_pending_order=True,_suppress_dispatch=True,
                        _pending_reason='A maintenance window has been requested but is not confirmed.',
                        _waiting_for='Obtain the approved CRQ and work window before dispatch.',
                        _office_action='CRQ job saved on hold. Confirm the work window before scheduling a crew.')
    authority = {kind:value for kind,value in (item.get('printed_identifiers') or {}).items() if kind in ('pid','wo','crq_id')}
    if pending and not row:
        required = {'Status','Portal Hold Reason','Portal Hold Waiting'}
        available = {c['title'] for c in store.get_sheet(sid,force=True)['columns']}
        if not required <= available:
            raise ValueError('Missing office hold columns. No job created.')
    if not (pending and row):
        ensure_columns(store,sid,EXTRA+(['Portal Printed Identifiers'] if authority else []))
    if retry_db is not None:
        # Only claim after job, routing, and sheet schema validation. A rejected email can
        # be retried after the parser or supported locations are updated.
        with retry_db() as connection:
            connection.execute('INSERT INTO portal_intake_review VALUES (?,?,?,?)', (
                key, 'Automatic intake reconciliation', datetime.now(timezone.utc).timestamp(), '',
            ))
    if pending and row:
        # Only retain correspondence on a previous job. A later hold notice
        # cannot change its status, IDs, assignments, due dates or field access.
        readback.expect(item,old,{})
        state['updated'] += 1
        return market,sid,row,str(old.get('Portal Job Type') or 'Standard'),closed_job(market,old)
    values = {'Portal Project ID':item['pid'] or old.get('Portal Project ID',''),
              'Portal Work Order':item['wo'] or old.get('Portal Work Order','')}
    # Existing CRQ classification and scheduled windows always take precedence.
    jobtype = str(old.get('Portal Job Type','')) or ('CRQ' if re.search('CRQ',str(old.get('Task Name',''))+' '+str(old.get('Notes',''))+' '+str(old.get('Status','')),re.I) else ('Standard' if row else item['type']))
    if escalation:
        jobtype = 'Outage'
        values['Portal Incident ID'] = 'EV-'+hashlib.sha256(key.encode()).hexdigest()[:12].upper()
        if (not any(old.get(k) for k in ('Portal Claimed By','Assigned Technician','Portal Assigned At'))
                and str(old.get('Status') or '').strip().lower() not in ('assigned','in progress')):
            _assign_and_remember(store,market,values,item,retry_db or db,escalation[2] if escalation else key)
            if values.get('Portal Claimed By'):
                item['_alert_source'] = escalation[2]
    if escalation or not row or not old.get('Portal Job Type'):
        values['Portal Job Type'] = jobtype
    if jobtype=='Outage' and item.get('incident_id'):
        values['Portal Incident ID']=item['incident_id']
    if item.get('crq_id'):values['Portal CRQ ID']=item['crq_id']
    if authority:
        values['Portal Printed Identifiers'] = json.dumps({**retained_printed_identifiers(old,{}), **authority}, sort_keys=True)
        if row and linked and authority.get('pid') and may_correct_typed_id(old,item,'pid'):
            title = str(old.get('Task Name') or '')
            values['Task Name'] = re.sub(r'^\d{7,12}(?=\s*·)', authority['pid'], title, count=1)
    closed = closed_job(market, old)
    map_site = (item.get('printed_identifiers') or {}).get('address')
    if linked and not closed and map_site and (authority.get('pid') == str(old.get('Portal Project ID') or '')
                               or authority.get('crq_id') == str(old.get('Portal CRQ ID') or '')):
        if item.get('market') and item['market'] != market:
            raise ValueError('The map places this linked job on a different area board. Check the routing before updating it.')
        values['Task Name'] = (item['pid']+' · ' if item['pid'] else '')+map_site
        if (item.get('printed_identifiers') or {}).get('city'):
            values['City'] = item['city']
    incoming=message.get('receivedDateTime') or now()
    newer=formats.newer_source(incoming,old.get('Portal Email Updated At'))
    if not pending and item['ntp_due'] and not closed and newer:
        values['Portal NTP Due Date'] = item['ntp_due']
        if jobtype in {'Standard','Project'} and not old.get('Portal Email Due Date'):
            values['Due Date'] = internal_due(item['ntp_due'])
    if not pending:
        values.update(email_deadlines.deadline_values(item, old, message, key, not closed, jobtype))
    if jobtype=='CRQ' and item.get('planned_date') and not closed and newer and not old.get('Portal Planning Audit') and not old.get('Portal Office Due Date'):
        values.update({'Portal Planned Date':item['planned_date'],'Due Date':item['planned_date'],'Portal Work Shift':item.get('work_shift') or old.get('Portal Work Shift') or 'Night'})
        ensure_columns(store,sid,['Portal Planned Date','Portal Work Shift'])
    if row and item.get('_return_visit') and jobtype=='Standard':
        from intake_return_visit import record_return
        values = record_return(store,sid,row,old,item,message,key)
    elif row and not pending:
        from intake_changes import apply_followup
        if item.get('_calendar_window'):
            intake_schedule.apply(message,item,old,values,newer=newer,closed=closed)
            if 'Portal Field Audit' in values:
                ensure_columns(store,sid,['Portal Field Audit','Portal Hold Reason','Portal Hold Waiting'])
        else:
            apply_followup(message,old,item,values,same_thread=bool(linked),closed=closed)
        if values.get('Status')=='On hold':
            ensure_columns(store,sid,['Portal Hold Reason','Portal Hold Waiting'])
        if 'Portal Planned Date' in values:
            ensure_columns(store,sid,['Portal Planned Date','Portal Work Shift'])
    thread=str(message.get('conversationId') or '')
    try:
        threads=json.loads(str(old.get('Portal Email Threads') or '[]'))
    except (ValueError,TypeError):
        threads=[]
    if thread and thread not in threads:
        threads.append(thread)
    values['Portal Email Threads']=json.dumps(threads)
    values['Portal Email Updated At']=incoming if newer else old['Portal Email Updated At']
    if not row:
        # Include the stable intake key in the creation itself for ambiguous failures.
        sheet = store.get_sheet(sid,force=True)
        prior = [r for r in sheet.get('rows',[]) if str(vals(sheet,r).get('Portal Intake Key','')) == key]
        if len(prior)>1:
            raise ValueError('Multiple jobs carry this exact email key. Check the existing jobs before linking.')
        if prior:
            if pending:
                raise ValueError('An existing source key could not be matched to the held job.')
            row = prior[0]
            readback.expect(item,vals(sheet,row),values,prior_key=key)
        else:
            incident = (item.get('incident_id') or 'EV-'+hashlib.sha256(key.encode()).hexdigest()[:12].upper()) if jobtype=='Outage' else ''
            planning_note='\nNTP completion date not supplied. Confirm scheduling date before planning work.' if jobtype=='Standard' and not item['ntp_due'] else ''
            values.update({'Task Name':(item['pid']+' · ' if item['pid'] else '')+item['address'],
                           'City':item['city'],'Portal Intake Key':key,'Portal Incident ID':incident,
                           'Notes':'Email intake: '+item['subject']+planning_note+'\n'+item['body'][:3000]})
            if item.get('_return_visit'):
                values['Notes']='Service return.\n'+values['Notes']
                values['Task Name']+=' · No light return visit'
            if pending:
                if item.get('_survey_corrected'):
                    item['_office_action'] = ('Office hold saved. The survey corrected the typed site to '
                                              +str(item['address'])+'. Verify the drawing and release before dispatch.')
                if item['_pending_reason']=='Awaiting funding approval and the NTP.' and not item.get('pid'):
                    # A road label can corroborate a held request but cannot
                    # verify a house number printed inside a raster title block.
                    item['_office_action'] = ('Office hold saved. Verify the street number and PRISM ID against the '
                                              'map title block before release. The typed address is provisional.')
                    item['_waiting_for'] = ('Verify the street number and PRISM ID on the map. '
                                            'Await written funding approval and the NTP before dispatch.')
                values.update({'Status':'On hold', 'Portal Hold Reason':item['_pending_reason'],
                               'Portal Hold Waiting':item.get('_waiting_for') or
                                   'Awaiting written release from Graycliff before scheduling or dispatch.',
                               'Notes':'On hold. '+item['_pending_reason']+'\n'+values['Notes']})
            if jobtype=='Outage' and not item.get('_defer_on_call'):
                _assign_and_remember(store,market,values,item,retry_db or db,escalation[2] if escalation else key)
            if item.get('_calendar_window'):
                intake_schedule.apply(message,item,old,values,newer=newer,closed=closed)
            readback.expect(item,{},values)
            row = create_job_once(store, sid, values, key, db if (
                db is not None and retry_db is None and '_review_target' not in item and not message.get('_separate_packet')) else None)
            state['_saved_job_key'] = market.lower()+':'+str(row['id'])
            if pending:
                saved = vals(sheet,row)
                if 'Portal Intake Key' not in saved:
                    refreshed = store.get_sheet(sid,force=True)
                    saved = vals(refreshed,next((r for r in refreshed['rows'] if r['id']==row['id']),{}))
                if (any(str(saved.get(field) or '')!=str(values.get(field) or '') for field in
                        ('Status','Portal Hold Reason','Portal Hold Waiting','Task Name','City',
                         'Portal Intake Key','Portal Project ID','Portal Work Order','Portal Job Type'))
                        or any(saved.get(field) for field in ('Portal Claimed By','Portal Assigned At',
                                 'Assigned Technician','Due Date','Portal Planned Date','Portal NTP Due Date'))):
                    raise RuntimeError('The new job could not be confirmed on hold. Check the existing row.')
            state['created'] += 1
            if db is not None and not pending:
                import intake_receipt
                readback.remember(db,market.lower()+':'+str(row['id']),key,item)
                intake_receipt.reserve(db,market.lower()+':'+str(row['id']),key)
    else:
        readback.expect(item,old,values)
        write(store,sid,values,row['id'])
        state['updated'] += 1
    return market, sid, row, jobtype, closed

# Verified signature logos, company banners and social icons. Do not infer from
# generic imageNNN names, inline/CID disposition, dimensions or image file size.
# The untouched original email remains attached as the source record.
SIGNATURE_IMAGE_HASHES = {'0990d3f2302c522ed27042d372c114b73ce1f020c47cb4ac8a666e62f96d01d8', '165b6b300b32d80821729c32d3e14d831299ab1f573e61bde6ae6c7a8565acdf', '5ed189834a6c314bfd535d0a4549c2be4b0af40f5fa68203398434b3ddaa2630', '9976e00c16c669dc59a30d2687d6c0349c47e251150d13372583276b172cfcbe', '07191215e8e21acfa604ca800c479bff88ba2a53c5e8c5b3f8bb22b11e975490', 'd71b446a7542d7ee4134ef1296fc119ab9bccf021f9f777d9e4a7f6ca424f707', '9e577e39b49b66457ecbdc2bbec1479b3d6267fd55bda21337aa7027251fab60'}
SIGNATURE_IMAGE_HASHES.update({'cb0628092ddea96bb040221b5c793dbbb792a67d0621bdfba170c07374d85801', '104b981f00ae0305dcb847fa096033e175fe5e71bb9e4175d68a4f414164db42', '104b91fbfbc89b3c41c3246a653763164bdbdf01be58a40155ad994ece4c33e6'})
SIGNATURE_IMAGE_HASHES.update({'9de6407e9e1a46d414c47ecfcd30dc080f128afd44b8e1536ff63da9f381e695', '07191215e8e21acfa604ca800c479bff88ba2a53c5e8c5b3f8bb22b11e975490', '165b6b300b32d80821729c32d3e14d831299ab1f573e61bde6ae6c7a8565acdf', '09e120d0e3ef5cb87380de508ee94057c84dab603b12f2ea9ce0113c850b2535', '93d0457996d09d1dfd97a58f2d3b83606d588f603a6bccf7340288db0c560082', '104b981f00ae0305dcb847fa096033e175fe5e71bb9e4175d68a4f414164db42', '7e1dafd77b4781e9b8a24b0f179fda2ecb2fe3d0f04d9f90dc69b30727afc304', 'bc1143b8e99c4ab60418a2b056e8173bf180b9c5c0bd78ca502782ec5843b165', 'b4dd8313537e9ede03b2437e194bd604e406bbc3e5675c19530a87ad3325b55d', '6504968627c2a31ed1dc4515fb152918ed7c1634c633d485030c95f775ba83c5', '05cb96bf592a3767733489cb628887132f09e66ec67864566adc49c1794ede64', '1c4726a167eaa4e674abaa77c70f94d98221ce9da40ef975593030fb3ab63987', '4654c4a586b709add3be98118f87f213a63fe4830174c954f615669855e7954e', '91806d7e612bb2919b284c13b46b8e46163143af73661b45bf64df977d3c5749', '5ed189834a6c314bfd535d0a4549c2be4b0af40f5fa68203398434b3ddaa2630', '4007fbf56f3c5dd7bd6a086689f7aa60121a9dfc7dee06657d1d12516838c4d2', 'a39168612c1e962a26a145818f5bd87f1e950ac6f2bb768bd1ced6cdbaa93e14', '7e601c52e4f3e99d6d0bfae42f514b903f62b0bb4c6dfcfd55173e0ef1c6bb80', '3299571f903d5869410c038198971c4759cb3054b1abb501b785f16ce940ffb6', '8fe6f6fda9007a6b14a09de2ddfab6e884d1477251c779d00396f59301b9970a', 'e645c3cc4ca42a02d1eaf01e70978a75f654a219ae120b3d3bf298ab3c9a464a', 'd5449e6687366b8e7e7ba3c8c486569e85fc17f2b3fa3c7ae569826209d51437', '9976e00c16c669dc59a30d2687d6c0349c47e251150d13372583276b172cfcbe', 'c23845d3abe592c86d27f5e584656d3f9afb019f4b0cfd83cb4aa7d7165afbf2', '0990d3f2302c522ed27042d372c114b73ce1f020c47cb4ac8a666e62f96d01d8', '9e577e39b49b66457ecbdc2bbec1479b3d6267fd55bda21337aa7027251fab60', 'a35d4871381ef83a109c2904f035fddd0b1a4b99cf42d4b145ed191e562b4354', '85a7330c9cf1b16a02bcdf9c77b95a9535b312d968d198fd8824f48b3c7668ea', 'd71b446a7542d7ee4134ef1296fc119ab9bccf021f9f777d9e4a7f6ca424f707', 'cb0628092ddea96bb040221b5c793dbbb792a67d0621bdfba170c07374d85801', '69aab014b436ca57e34b9df90db5817d97faed5819e36b1dcb81cf13b3281fd6', '104b91fbfbc89b3c41c3246a653763164bdbdf01be58a40155ad994ece4c33e6', '563e6ba1b13e4eee04719b926578da433809f9e3eed21ad7f8b4d0c111295a94'})
SIGNATURE_ASSET_NAME = re.compile(r'^(?:newgcelogotransparent|058_sm_(?:fb|in)|(?:\d{2}-\d{2})?unitekemailbanner|goldbanner|emailsig\d+(?:-\d+)?(?:updated)?|graycliff-logo-esign\d+|unitek-graphic-esign\d+)_[0-9a-f-]{36}(?:-[0-9a-f]{10})?\.(?:png|jpe?g|gif|webp)$', re.I)

def signature_graphic(name, mime, data):
    if not str(mime).lower().startswith('image/'):
        return False
    return (hashlib.sha256(data).hexdigest() in SIGNATURE_IMAGE_HASHES
            or bool(SIGNATURE_ASSET_NAME.fullmatch(os.path.basename(name))))


def iter_zip_member_files(files, errors, max_files=100, max_bytes=100 * 1024 * 1024):
    """Read ZIP members in memory, preserving the archive separately.

    Office documents such as XLSX are ZIP containers too; only expand actual
    ZIP attachments. Shared limits apply to nested archives and duplicate copies.
    """
    seen = set()
    used = count = 0

    def visit(name, mime, data, depth):
        nonlocal used, count
        if not (name.lower().endswith('.zip') or mime.lower() in {'application/zip', 'application/x-zip-compressed'}):
            return
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            return
        seen.add(digest)
        try:
            if depth >= 3:
                raise ValueError('nested ZIP limit reached')
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for info in archive.infolist():
                    path = info.filename.replace('\\', '/')
                    if info.is_dir() or path.startswith('__MACOSX/') or path.rsplit('/', 1)[-1] == '.DS_Store':
                        continue
                    if path.startswith('/') or '..' in path.split('/') or re.match(r'^[A-Za-z]:', path) or (info.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError('unsafe ZIP member path')
                    if count >= max_files or info.file_size > 20 * 1024 * 1024 or used + info.file_size > max_bytes:
                        raise ValueError('ZIP attachment size or file-count limit reached')
                    if info.flag_bits & 1:
                        raise ValueError('password-protected ZIP')
                    content = archive.read(info)
                    used += len(content)
                    filename = path.rsplit('/', 1)[-1]
                    member_mime = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
                    count += 1
                    yield filename, member_mime, content
                    yield from visit(filename, member_mime, content, depth + 1)
                    del content
        except (zipfile.BadZipFile, RuntimeError, ValueError, NotImplementedError) as exc:
            errors.append(name + ': ' + str(exc)[:180])

    for name, mime, data in files:
        yield from visit(name, mime, data, 0)


def zip_member_files(files, max_files=100, max_bytes=100 * 1024 * 1024):
    errors = []
    return list(iter_zip_member_files(files, errors, max_files, max_bytes)), errors


class SourceAttachmentIssue(ValueError):
    """An attachment cannot be extracted after retaining the original email."""


REVIEW_STREAM_THRESHOLD = 8 * 1024 * 1024
ATTACHMENT_LIMIT = 30_000_000
TRANSFER_LIMIT = 150 * 1024 * 1024


def review_attachment_inputs(token, message_id):
    metadata = graph.list_attachment_metadata(token, message_id)
    if sum(int(file.get('size') or 0) for file in metadata) >= REVIEW_STREAM_THRESHOLD:
        return metadata, True
    return graph.list_attachments(token, message_id, inline_content=False), False


def review_source_names(key):
    name = 'Email-' + key[:20] + '.eml'
    return {name, name + '.zip'}


def download_source(url, token, path):
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token})
    with urllib.request.urlopen(request, timeout=90) as response, path.open('wb') as output:
        remaining = TRANSFER_LIMIT
        while chunk := response.read(256 * 1024):
            remaining -= len(chunk)
            if remaining < 0:
                break
            output.write(chunk)
    if remaining < 0 or path.stat().st_size == 0:
        raise ValueError('A source file is empty or exceeds the review transfer limit. The original remains in Outlook.')


def upload_source(store, sid, rid, path, name, mime_type):
    size = path.stat().st_size
    if size >= ATTACHMENT_LIMIT:
        raise ValueError(f'{name} exceeds the Smartsheet upload limit. The original remains in Outlook.')
    boundary = secrets.token_hex(16)
    prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
              f'Content-Type: {mime_type}\r\n\r\n').encode()
    suffix = f'\r\n--{boundary}--\r\n'.encode()
    headers = {'Authorization': 'Bearer ' + store.token, 'Accept': 'application/json',
               'Content-Type': 'multipart/form-data; boundary=' + boundary,
               'Content-Length': str(len(prefix) + size + len(suffix)),
               'smartsheet-integration-source': INTEGRATION_SOURCE}
    url = f'{BASE_URL}/sheets/{sid}/rows/{rid}/attachments'
    with path.open('rb') as source:
        body = itertools.chain([prefix], iter(lambda: source.read(256 * 1024), b''), [suffix])
        request = urllib.request.Request(url, data=body, headers=headers, method='POST')
        with urllib.request.urlopen(request, timeout=90) as response:
            response.read()
    store.invalidate(f'sheet:{sid}')


def capture_large_review(store, token, message, sid, rid, metadata, key):
    root = (graph.GRAPH_ROOT + '/users/' + urllib.parse.quote(graph.mailbox(), safe='') +
            '/messages/' + urllib.parse.quote(message['id'], safe=''))
    original = 'Email-' + key[:20] + '.eml'
    archive = original + '.zip'
    saved = {file['name'] for file in store.list_row_attachments(sid, rid)}
    followup = []
    with tempfile.TemporaryDirectory(prefix='graycliff-review-') as directory:
        path = Path(directory) / 'source'
        compressed = Path(directory) / 'source.zip'
        if not {original, archive} & saved:
            download_source(root + '/$value', token, path)
            with zipfile.ZipFile(compressed, 'w', zipfile.ZIP_DEFLATED) as bundle:
                bundle.write(path, original)
            upload_source(store, sid, rid, compressed, archive, 'application/zip')
            compressed.unlink()
        for attachment in metadata:
            kind = attachment.get('@odata.type')
            if kind != '#microsoft.graph.fileAttachment':
                followup.append('A linked or embedded attachment is retained in the original email.')
                continue
            name = PurePosixPath(str(attachment.get('name') or 'attachment').replace('\\', '/')).name
            name = re.sub(r'[\x00-\x1f\x7f"]', '_', name)
            mime = str(attachment.get('contentType') or 'application/octet-stream')
            if not re.fullmatch(r'[\w.+-]+/[\w.+-]+', mime):
                mime = 'application/octet-stream'
            aid = urllib.parse.quote(attachment['id'], safe='')
            download_source(root + '/attachments/' + aid + '/$value', token, path)
            with path.open('rb') as source:
                digest = hashlib.file_digest(source, 'sha256').hexdigest()
            if mime.lower().startswith('image/') and (digest in SIGNATURE_IMAGE_HASHES or SIGNATURE_ASSET_NAME.fullmatch(name)):
                continue
            stem, extension = os.path.splitext(name)
            label = stem[:110] + '-' + digest[:10] + extension
            if path.stat().st_size >= ATTACHMENT_LIMIT:
                followup.append(f'{name} exceeds the individual Smartsheet file limit and is retained in the original email.')
                continue
            if label not in saved:
                upload_source(store, sid, rid, path, label, mime)
                saved.add(label)
    return ' '.join(dict.fromkeys(followup))[:700]


def capture_review_files(store, token, message, sid, row_id, attachments, key, stream=False):
    if stream:
        return capture_large_review(store, token, message, sid, row_id, attachments, key)
    try:
        capture_email_files(store, token, message, sid, row_id, attachments, key)
    except SourceAttachmentIssue as exc:
        if not any(a.get('name') in review_source_names(key) for a in store.list_row_attachments(sid, row_id)):
            raise
        return str(exc)
    return ''


def capture_email_files(store,token,message,sid,row_id,attachments,key):
    names = {a['name'] for a in store.list_row_attachments(sid,row_id)}
    raw = message.get('_original_mime') or graph.get_message_mime(token,message['id'])
    if not raw:
        raise RuntimeError('Original email copy unavailable; intake requires review.')
    eml_name = 'Email-'+key[:20]+'.eml'
    if eml_name not in names:
        store.attach_file_to_row(sid,row_id,filename=eml_name,mime_type='message/rfc822',data=raw)
    parts = [] if message.get('_separate_packet') else source_attachments(raw)
    decoded_files = [d for a in attachments if (d:=graph.attachment_bytes(a))] + parts
    zip_errors = []
    expanded = iter_zip_member_files(decoded_files, zip_errors)
    # Match content before saving either Graph or MIME copies. Outlook often
    # renames a signature image to image001.png in one of those copies.
    signature_hashes={hashlib.sha256(data).hexdigest() for name,mime,data in decoded_files if signature_graphic(name,mime,data)}
    saved_hashes={m.group(1) for n in names if (m:=re.search(r'-([a-f0-9]{10})(?:\.[^.]+)?$',n))}
    for name,mime,data in itertools.chain(decoded_files, expanded):
        if signature_graphic(name,mime,data) or hashlib.sha256(data).hexdigest() in signature_hashes:
            continue
        # Hash content, so revised files with the same filename are retained.
        digest=hashlib.sha256(data).hexdigest()[:10]
        if digest in saved_hashes:
            continue
        stem,ext = os.path.splitext(name)
        name = stem[:110]+'-'+digest+ext
        if name not in names:
            zipped_name=name+'.zip'
            if zipped_name not in names:
                try:
                    store.attach_file_to_row(sid,row_id,filename=name,mime_type=mime,data=data)
                except Exception as exc:
                    # Only the explicit unsupported-file response permits ZIP fallback.
                    if not re.search(r'"errorCode"\s*:\s*5021\b',str(exc)):
                        raise
                    archive=io.BytesIO()
                    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
                        z.writestr(os.path.basename(name.replace('\\','/')),data)
                    store.attach_file_to_row(sid,row_id,filename=zipped_name,mime_type='application/zip',data=archive.getvalue())
                    names.add(zipped_name)
            names.add(name)
        saved_hashes.add(digest)
    if zip_errors:
        raise SourceAttachmentIssue('ZIP extraction needs office review; original email and ZIP retained. ' + '; '.join(zip_errors)[:700])
    for attachment in attachments:
        kind=attachment.get('@odata.type','')
        if kind=='#microsoft.graph.referenceAttachment':
            raise SourceAttachmentIssue('Cloud-linked attachment requires office review; original email retained. Download and attach the referenced file.')
        if kind=='#microsoft.graph.fileAttachment' and not graph.attachment_bytes(attachment) and not any(n==attachment.get('name') for n,_,_ in parts):
            raise SourceAttachmentIssue('An attachment could not be extracted; original email retained. Office review required.')

def source_attachments(raw):
    """Keep regular files, inline/CID images, attached emails and data-URI pictures."""
    source=email.message_from_bytes(raw,policy=email.policy.default)
    files=[]
    for part in source.walk():
        mime=part.get_content_type();name=part.get_filename()
        if mime=='message/rfc822':
            payload=part.get_payload()
            if isinstance(payload,list) and payload:
                files.append((name or 'attached-message.eml',mime,payload[0].as_bytes(policy=email.policy.default)))
            continue
        if part.is_multipart():
            continue
        data=part.get_payload(decode=True)
        if not data:
            continue
        if name or part.get_content_disposition() in {'attachment','inline'} or part.get('Content-ID'):
            files.append((name or 'inline-picture'+(mimetypes.guess_extension(mime) or '.bin'),mime,data))
        if mime=='text/html':
            html=data.decode(part.get_content_charset() or 'utf-8',errors='replace')
            for image_mime,encoded in re.findall(r'data:(image/[a-zA-Z0-9.+-]+);base64,([A-Za-z0-9+/=\s]+)',html):
                try:
                    picture=base64.b64decode(re.sub(r'\s','',encoded),validate=True)
                except ValueError:
                    continue
                if picture:
                    files.append(('embedded-picture'+(mimetypes.guess_extension(image_mime) or '.bin'),image_mime,picture))
    return files

def seed_imported_threads(store, token, folder, db):
    # Link previously imported messages once, using the existing recorded job key.
    # Never infer a new job from historical mail during this migration.
    with db() as connection:
        connection.execute('CREATE TABLE IF NOT EXISTS operations_mail (message_key TEXT PRIMARY KEY, job_key TEXT, state TEXT)')
        connection.execute('CREATE TABLE IF NOT EXISTS operations_meta (key TEXT PRIMARY KEY, value TEXT)')
        if connection.execute("SELECT value FROM operations_meta WHERE key='thread_seed_v2'").fetchone():
            return
        recorded={r['message_key']:r['job_key'] for r in connection.execute("SELECT * FROM operations_mail WHERE state='Imported'").fetchall()}
    if recorded:
        import urllib.parse
        user=urllib.parse.quote(graph.mailbox(),safe='')
        fid=urllib.parse.quote(folder,safe='')
        result=graph._request('GET',f'{graph.GRAPH_ROOT}/users/{user}/mailFolders/{fid}/messages?$top=100&$orderby=receivedDateTime%20desc&$select=id,internetMessageId,conversationId',token=token)
        for message in result.get('value',[]):
            key=hashlib.sha256(str(message.get('internetMessageId') or message['id']).encode()).hexdigest()
            jobkey=recorded.get(key,'');thread=message.get('conversationId')
            if not jobkey or not thread:
                continue
            area,rid=jobkey.split(':',1);market=area.title();sid=SEARCH_SHEETS.get(market)
            if not sid:
                continue
            sheet=ensure_columns(store,sid,EXTRA)
            rows=[r for r in sheet.get('rows',[]) if str(r['id'])==rid]
            if len(rows)!=1:
                continue
            old=vals(sheet,rows[0]);threads=json.loads(str(old.get('Portal Email Threads') or '[]'))
            if thread not in threads:
                write(store,sid,{'Portal Email Threads':json.dumps(threads+[thread])},rows[0]['id'])
            try:
                capture_email_files(store,token,message,sid,rows[0]['id'],[],key)
            except Exception as exc:
                audit(store,ledger_id(store),key,State='Needs review',Detail='Attachment backfill needs office review ('+type(exc).__name__+'). Original email remains in Outlook.',**{'Job Key':jobkey})
    with db() as connection:
        connection.execute("INSERT OR REPLACE INTO operations_meta VALUES ('thread_seed_v2','done')")

def notify_import_assignment(store,jobkey,message_key,db=None,*,expected=None):
    # Only the original email creating this job may notify its automatic assignee.
    # The signed portal endpoint records a durable per-assignment receipt before
    # sending, so retries cannot repeat a phone alert after an uncertain response.
    area,rid=jobkey.split(':',1)
    market={'florence':'Florence','columbia':'Columbia'}.get(area)
    if not market:return None
    sheet=store.get_sheet(AREA[market],force=True)
    rows=[r for r in sheet.get('rows',[]) if str(r['id'])==rid]
    if expected is None and db is not None:
        with db() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations_meta'").fetchone():
                saved=c.execute('SELECT value FROM operations_meta WHERE key=?',('auto_shift:'+message_key,)).fetchone()
                if saved:
                    expected=json.loads(saved[0])
    v=vals(sheet,rows[0]) if len(rows)==1 else {}
    if str(v.get('Portal Intake Key',''))!=message_key or not v.get('Portal Claimed By'):
        if expected is not None:
            return {'state':'NEEDS_ATTENTION','detail':'Job or assignment changed before notification. Confirm the current technician.', 'checkShift':True}
        return None
    from intake_receipt import _active
    if (not _active(area,v) or v.get('Date Completed') or not has_job_identity(sheet,v)
            or str(v.get('Archived') or '').strip().casefold() in ('true','yes','1')
            or re.search(r'\b(?:hold|archived|deleted)\b',str(v.get('Status') or ''),re.I)):
        return {'state':'NEEDS_ATTENTION','detail':'Job changed before phone notification. Verify its current status.'}
    if expected is not None:
        from intake_coverage import automatic_dispatch_issue
        problem=automatic_dispatch_issue(store,market,expected,v)
        if problem:
            return {'state':'NEEDS_ATTENTION','detail':problem,'checkShift':True}
    try:
        from mail_automation import bridge
        result=bridge(store,'POST','/fdgc/v1/assignment-alert',{'jobKey':jobkey})
        if db is not None:
            from intake_monitor import record_dispatch
            issue=record_dispatch(db,jobkey,message_key,v,result)
            if issue:
                return {'state':'NEEDS_ATTENTION','detail':issue}
        return result
    except Exception:
        return {'state':'NEEDS_ATTENTION','detail':'Assignment saved; phone notification could not be confirmed. Check phone delivery in System checks and contact the technician.'}

def retained_import(store,key,jobkey):
    """A durable receipt only clears a hold when its exact source is still saved."""
    if not jobkey or ':' not in jobkey:return False
    market,rid=jobkey.split(':',1)
    sid=SEARCH_SHEETS.get(market.title())
    if not sid:return False
    sheet=store.get_sheet(sid,force=True)
    matches=[row for row in sheet.get('rows',[]) if str(row['id'])==rid]
    if len(matches)!=1 or not has_job_identity(sheet,vals(sheet,matches[0])):return False
    return any(a.get('name') in review_source_names(key) for a in store.list_row_attachments(sid,matches[0]['id']))


def confirm_reply_target(store,sid,row_id):
    sheet=store.get_sheet(sid,force=True)
    matches=[r for r in sheet.get('rows',[]) if str(r['id'])==str(row_id)]
    if len(matches)!=1 or not has_job_identity(sheet,vals(sheet,matches[0])):
        raise GuardReview('The reply target changed or has no job title. Verify the original before linking.')


def internal_reply_job(store, token, message, imported_sources):
    """Resolve a split Outlook conversation using a retained source's Message-ID."""
    sender = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '')
    subject = str(message.get('subject') or '')
    if not (re.fullmatch(r'[^@\s]+@firstdigitalsc\.com', sender, re.I) and is_reply_subject(subject)):
        return ''
    if 'internetMessageHeaders' not in message:
        message = graph.get_message_details(token, message['id'])
    from mail_automation import from_graph
    route = from_graph(message)
    if len(route['parents']) != 1 or route['autoSubmitted'] not in ('', 'no'):
        return ''
    references = {hashlib.sha256(mid.encode()).hexdigest()
                  for mid in route['parents'] + route['references']}
    targets = {imported_sources[key][1] for key in references if key in imported_sources}
    if len(targets) != 1:
        return ''
    jobkey = targets.pop()
    linked = thread_match(store, message)
    if linked and jobkey != f'{linked[0].lower()}:{linked[2]["id"]}':
        return ''
    if any(imported_sources[key][0] == subject_key(subject) and retained_import(store, key, jobkey)
           for key in references if key in imported_sources):
        return jobkey
    return ''


def is_reply_subject(subject):
    return bool(re.match(r'^\s*(?:\[EXTERNAL\]\s*)*RE:', subject, re.I))


def reconcile_confirmed_import(store, ledger_id, values):
    """Clear a failed confirmation only if the job still holds this exact email."""
    key = str(values.get('Message Key',''))
    jobkey = str(values.get('Job Key',''))
    if not jobkey or not key or values.get('State') != 'Import failed' or not str(values.get('Detail','')).startswith('Failed while confirming import.'):
        return False
    if not retained_import(store, key, jobkey):
        # Completed-sheet transfers assign a new row ID. Find the same job by
        # its subject identifier and require the original attachment there too.
        pid = re.search(r'\b(?:PID|PRISM(?:\s+ID)?)\s*[:#-]?\s*(\d{6,12})\b', str(values.get('Subject','')), re.I)
        if not pid:
            return False
        found = locate(store, {'pid':pid[1], 'wo':'', 'address':'', 'city':''})
        if not found or str(found[3].get('Portal Project ID','')) != pid[1]:
            return False
        jobkey = found[0].lower()+':'+str(found[2]['id'])
        if not retained_import(store, key, jobkey):
            return False
    audit(store, ledger_id, key, State='Imported', Detail='Existing job and exact original email verified after import confirmation failed.', **{'Job Key':jobkey})
    return True

def terminal_receipt(db, key):
    """Trust an exact durable receipt, never a recap subject or a missing email."""
    with db() as connection:
        tables={r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        review=connection.execute('SELECT actor,job_key FROM portal_intake_review WHERE message_key=?',(key,)).fetchone() if 'portal_intake_review' in tables else None
        # Never conceal an uncertain operational save behind financial evidence.
        if review and review['job_key']!='DISMISSED':
            return None
        if 'private_commercial_messages' in tables:
            saved=connection.execute('SELECT mime,mime_hash FROM private_commercial_messages WHERE message_key=?',(key,)).fetchone()
            if saved and saved['mime'] and hashlib.sha256(saved['mime']).hexdigest()==saved['mime_hash']:
                complete=False
                if 'private_commercial_jobs' in tables:
                    job=connection.execute('SELECT state FROM private_commercial_jobs WHERE message_key=?',(key,)).fetchone()
                    complete=bool(job and job['state']=='Complete')
                return {'State':'Financial complete' if complete else 'Financial processing',
                        'Detail':'Original email and attachments verified in the private financial archive. '+('Financial processing completed.' if complete else 'Continue processing in the financial dashboard.')}
        if review:
            return {'State':'Dismissed','Detail':'No job needed. Durable review by '+review['actor']+' confirmed; original email and files retained.'}
    return None


def reconcile_terminal_receipts(store, db, sid, ledger):
    reconciled=set()
    for row in ledger.get('rows',[]):
        values=vals(ledger,row)
        key=str(values.get('Message Key',''))
        if values.get('State') not in ('Needs review','Import failed','Received') or values.get('Job Key'):
            continue
        receipt=terminal_receipt(db,key)
        if receipt:
            audit(store,sid,key,**receipt)
            reconciled.add(key)
    return reconciled


def retry_candidates(token, folder_id, holds, claimed, limit=20):
    """Find eligible held email across mailbox pages; attempt the oldest checks first."""
    user = urllib.parse.quote(graph.mailbox(), safe='')
    folder = urllib.parse.quote(folder_id, safe='')
    path = f'{graph.GRAPH_ROOT}/users/{user}/mailFolders/{folder}/messages'
    url = path+'?$top=100&$select=id,internetMessageId'
    candidates = {}
    for page in graph.message_pages(token, url):
        for held in page:
            key = hashlib.sha256(str(held.get('internetMessageId') or held['id']).encode()).hexdigest()
            if key in holds and key not in claimed:
                candidates[key] = held['id']
    keys = sorted(candidates, key=lambda key: (str(holds[key].get('Last Checked') or ''), key))
    return [(key, candidates[key]) for key in keys[:limit]]


def move_intake_message(token, message_id, destination, stats):
    """A folder move cannot invalidate an intake receipt or stop the batch."""
    try:
        graph.move_message(token, message_id, destination)
        return True
    except Exception:
        stats['mailMoveDeferred'] = stats.get('mailMoveDeferred', 0) + 1
        return False


def clean_legacy_mail_folders(store, db, token, review, failed, imported, ledger, stats):
    """Move previously identified billing exceptions and confirmed import copies once."""
    from financial_workflow import initialize
    initialize(db)
    current = datetime.now(timezone.utc).timestamp()
    with db() as connection:
        connection.execute('CREATE TABLE IF NOT EXISTS operations_meta (key TEXT PRIMARY KEY, value TEXT)')
        prior = connection.execute("SELECT value FROM operations_meta WHERE key='legacy_folder_cleanup_v1'").fetchone()
        if prior and (prior[0]=='done' or float(prior[0]) > current-1800):
            return
        connection.execute("INSERT OR REPLACE INTO operations_meta VALUES ('legacy_folder_cleanup_v1',?)", (str(current),))
        billing = {r[0] for r in connection.execute("SELECT message_key FROM financial_processing WHERE kind='Issued billing' AND state='Needs attention'")}
    confirmed = {str(v.get('Message Key')):str(v['Job Key']) for row in ledger.get('rows',[])
                 if (v:=vals(ledger,row)).get('State')=='Imported' and v.get('Job Key')}
    clean = True
    billing_folder = None
    user = urllib.parse.quote(graph.mailbox(), safe='')
    for folder in (review,failed):
        if not confirmed and (folder != review or not billing):
            continue
        url = f'{graph.GRAPH_ROOT}/users/{user}/mailFolders/{urllib.parse.quote(folder,safe="")}/messages?$top=100&$select=id,internetMessageId'
        for page in graph.message_pages(token,url):
            for message in page:
                key = hashlib.sha256(str(message.get('internetMessageId') or message['id']).encode()).hexdigest()
                if key in confirmed and retained_import(store,key,confirmed[key]):
                    clean = move_intake_message(token,message['id'],imported,stats) and clean
                elif folder == review and key in billing:
                    if billing_folder is None:
                        billing_folder = graph.ensure_mail_folder(token,'Billing Review')
                    clean = move_intake_message(token,message['id'],billing_folder,stats) and clean
    if clean:
        with db() as connection:
            connection.execute("UPDATE operations_meta SET value='done' WHERE key='legacy_folder_cleanup_v1'")


def record_intake_state(store, sid, key, stats, **fields):
    """Keep the source in Outlook when its new ledger state cannot be saved."""
    try:
        audit(store, sid, key, **fields)
    except Exception:
        stats['ledgerWriteDeferred'] = stats.get('ledgerWriteDeferred', 0) + 1
        return False
    return True


def spectrum_scope_recovery_keys(ledger):
    """Only manual Inbox requeues of this particular old recognition hold qualify."""
    return {
        str(v.get('Message Key'))
        for row in ledger.get('rows', [])
        if (v := vals(ledger, row)).get('State') == 'Needs review'
        and str(v.get('Detail') or '').split(' Office alert:',1)[0] == SPECTRUM_SCOPE_HOLD
    }


def save_intake_delivery(store, db, token, message, item, attachments, key, stats, recovered_replay):
    # A recent, verified first delivery delayed by a provider read failure
    # still needs its receipt. Never release a historical backlog of mail.
    if recovered_replay:
        if item.get('_fresh_read_retry') or item.get('_verified_pid_light_dispatch') or item.get('_scheduled_cutover'):
            return save_message(store, token, message, item, attachments, key, stats, db=db, retry_db=db)
        return save_message(store, token, message, item, attachments, key, stats, retry_db=db)
    return save_message(store, token, message, item, attachments, key, stats, db=db)


def prewrite_retry_due(fields, checked_at):
    if fields.get('State') != 'Import failed' or fields.get('Job Key'):
        return False
    detail = str(fields.get('Detail') or '')
    if not detail.startswith(('Failed while reading documents.', 'Failed while recognizing job and area.')):
        return False
    # Only the read-only stages above can safely be replayed. Give a new
    # request a fast retry, then back off while an attachment remains unreadable.
    fresh = recent_source(fields.get('Received At'), checked_at, minutes=15)
    return recognition_retry_due(fields, checked_at, delay_minutes=2 if fresh else 10)


def recent_source(stamp, checked_at, *, minutes=120):
    try:
        received = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
        return checked_at - timedelta(minutes=minutes) <= received <= checked_at
    except (ValueError, TypeError):
        return False


def recognition_retry_due(fields, checked_at, *, delay_minutes=30):
    try:
        received = datetime.fromisoformat(str(fields.get('Received At')).replace('Z', '+00:00'))
        checked = datetime.fromisoformat(str(fields.get('Last Checked')).replace('Z', '+00:00'))
        return checked_at - timedelta(hours=72) <= received <= checked_at and checked <= checked_at - timedelta(minutes=delay_minutes)
    except (ValueError, TypeError):
        return False


def intake_alert_detail(db, token, key, message, detail, *, regular=False, job_key='', review=False):
    origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').casefold()
    if not re.fullmatch(r'[^@\s]+@(?:graycliffent|charter|spectrum)\.com', origin):
        return detail
    subject = str(message.get('subject') or '')
    if re.match(r'^\s*(?:\[EXTERNAL\]\s*)*(?:Automatic reply:|Out of office:)', subject, re.I):
        return detail
    if re.match(r'^\s*(?:\[EXTERNAL\]\s*)*RE:', subject, re.I):
        from intake_instructions import is_instruction
        from intake_changes import is_change
        if not (review or is_instruction(message) or is_change(message) or detail.startswith('Failed while') or job_key):
            return detail
    try:
        from intake_alerts import notify
        alert = notify(db, token, key, subject, detail, regular=regular, job_key=job_key)
    except Exception:
        alert = 'Delivery could not be confirmed'
    return detail + (' Office alert: '+alert+'.' if alert else '')


def incomplete_poll(stats):
    return any(stats.get(k) for k in (
        'unavailableBoards','watchErrors','alertCheckErrors','sourceCheckErrors','directoryUnavailable',
        'historyUnavailable','directCheckErrors','unreadableHeaders','officeAlertBounces','officeDeliveryIssues',
        'receiptCheckDeferred','intakeCheckErrors','sourceScanDeferred','failed'))


def _record_inbox_health(db,ok,stats):
    """A reporting write must neither reverse a completed poll nor hide its failure."""
    import time
    from financial_workflow import monitor
    for attempt in range(2):
        try:
            if ok:
                monitor(db,True)
            else:
                monitor(db,False,'Automatic inbox check failed. Retained originals and pending emails are preserved.')
            return
        except Exception as exc:
            # Retry only this idempotent local receipt. Never repeat Graph or board calls.
            code=getattr(exc,'sqlite_errorcode',0) or 0
            if (not attempt and isinstance(exc,sqlite3.OperationalError)
                    and (code & 255) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)):
                stats['healthDBRetry']=1
                time.sleep(0.5)
                continue
            stats['financialMonitorDeferred']=1
            print('Inbox reporting snapshot deferred:',type(exc).__name__,flush=True)
            return


def run(store, db, *, monitor_intake=False):
    # Three historical services use this repository. Only one may consume Inbox.
    if os.getenv('RENDER_SERVICE_ID','') != 'srv-d9p0jflbedkc73ds5tn0':
        return {'ok':True,'configured':False,'message':'Mailbox processing is owned by the original graycliff service.'}
    if not GUARD.acquire(blocking=False):
        return {'ok':True,'message':'Intake already running.'}
    sid = token = None
    stats = {'created':0,'updated':0,'failed':0,'ignored':0,'replies':0}
    try:
        sid = ledger_id(store)
        token = graph.access_token()
        imported = graph.ensure_mail_folder(token,'Imported')
        review = graph.ensure_mail_folder(token,'Manual Review')
        failed = graph.ensure_mail_folder(token,'Import Failed')
        billing_review = None
        ledger=store.get_sheet(sid,force=True)
        if os.getenv('GRAYCLIFF_RECEIPT_RECOVERY','').strip():
            from intake_receipt import run_configured_recovery
            run_configured_recovery(store,db,token,ledger)
        for row in ledger.get('rows', []):
            try:
                reconcile_confirmed_import(store, sid, vals(ledger, row))
            except Exception:
                stats['receiptCheckDeferred'] = stats.get('receiptCheckDeferred', 0) + 1
        try:
            seed_imported_threads(store,token,imported,db)
        except Exception:
            stats['threadBackfillDeferred'] = 1
        incoming = graph.list_recent_messages(token, top=40, all_pages=True)
        messages = [m for m in incoming if isinstance(m,dict) and isinstance(m.get('id'),str) and m['id'].strip()]
        if len(messages) != len(incoming):
            stats['malformedMessages'] = len(incoming) - len(messages)
            stats['failed'] += stats['malformedMessages']
        # Retry recognition holds after parser improvements. Never discard the
        # held source, and never replay an uncertain portal save automatically.
        ledger=store.get_sheet(sid,force=True)
        reconciled=reconcile_terminal_receipts(store,db,sid,ledger)
        imported_sources = {str(v['Message Key']): (subject_key(v.get('Subject', '')), str(v['Job Key']))
                            for row in ledger.get('rows', []) if (v := vals(ledger, row)).get('State') == 'Imported'
                            and v.get('Message Key') and v.get('Job Key')}
        imported_subjects = {subject for subject, _ in imported_sources.values()}
        holds={str(v.get('Message Key')):v for row in ledger.get('rows',[]) if (v:=vals(ledger,row)).get('State')=='Needs review' and str(v.get('Message Key')) not in reconciled and str(v.get('Detail','')).startswith(('Incident email contains multiple possible sites.', 'NTP completion date is missing.', 'Email format needs review: no reliable PID, NTP, CRQ or outage subject.', 'Area or job location is missing.'))}
        scope_recovery_keys = spectrum_scope_recovery_keys(ledger)
        holds.update({str(v['Message Key']):v for row in ledger.get('rows',[])
                      if (v:=vals(ledger,row)).get('Message Key') in scope_recovery_keys and not v.get('Job Key')})
        retry_keys = set()
        checked_at = datetime.now(timezone.utc)
        held_states = {str(v.get('Message Key')):v for row in ledger.get('rows',[])
                       if (v:=vals(ledger,row)).get('State') in {'Needs review','Import failed'}}
        prewrite = {str(v['Message Key']):v for row in ledger.get('rows', []) if (v:=vals(ledger,row)).get('Message Key') not in reconciled and prewrite_retry_due(v, checked_at)}
        light_retries = {str(v['Message Key']):v for row in ledger.get('rows', [])
                         if (v := vals(ledger, row)).get('Message Key') not in reconciled
                         and morning_light_retry(v, checked_at)}
        holds.update(light_retries)
        # Recheck current address holds promptly. A later assignment can supply
        # the area and CRQ for an older packet with the same project ID.
        current_location = {key for key,fields in holds.items() if not fields.get('Job Key')
                            and str(fields.get('Detail','')).startswith(LOCATION_HOLD)}
        holds = {key: fields for key, fields in holds.items() if not fields.get('Job Key') and recognition_retry_due(
            fields, checked_at, delay_minutes=5 if key in current_location or key in light_retries or key in scope_recovery_keys
            and is_reply_subject(str(fields.get('Subject') or ''))
            and subject_key(fields['Subject']) in imported_subjects else 30)}
        if holds or prewrite or messages:
            with db() as connection:
                connection.execute('CREATE TABLE IF NOT EXISTS portal_intake_review (message_key TEXT PRIMARY KEY, actor TEXT, started REAL, job_key TEXT)')
                claimed = {row[0] for row in connection.execute('SELECT message_key FROM portal_intake_review')} if holds or prewrite else set()
        if holds or prewrite:
            candidates = []
            for folder, eligible, limit in ((review, holds, 20), (failed, prewrite, 4)):
                if eligible:
                    try:
                        candidates.extend(retry_candidates(token, folder, eligible, claimed, limit=limit))
                    except Exception:
                        stats['reviewRetryDeferred'] = stats.get('reviewRetryDeferred', 0) + 1
            retry_messages = []
            for held_key, message_id in candidates:
                try:
                    candidate = graph.get_message_details(token, message_id)
                    source_key = hashlib.sha256(str(candidate.get('internetMessageId') or candidate['id']).encode()).hexdigest()
                    if source_key != held_key:
                        stats['reviewRetryDeferred'] = stats.get('reviewRetryDeferred', 0) + 1
                        continue
                    retry_messages.append(candidate)
                except Exception:
                    record_intake_state(store, sid, held_key, stats)
                    continue
                retry_keys.add(held_key)
            # A scheduled CRQ may identify a previously unlocated job packet.
            retry_messages.sort(key=lambda message: (
                not bool(formats.crq_id(str(message.get('subject') or ''))),
                str(message.get('receivedDateTime') or '')))
            messages = list(reversed(retry_messages)) + messages
            if prewrite and all(message.get('receivedDateTime') for message in messages):
                messages.sort(key=lambda message: message['receivedDateTime'], reverse=True)
        from intake_guards import withdrawals, Withdrawn
        from intake_changes import PassiveReply
        from intake_monitor import is_delivery_notice
        withdrawn = withdrawals([vals(ledger,r) for r in ledger.get('rows',[])])
        from intake_direct import screen_run, conflict, check_direct
        direct_run = screen_run(store,db,token,sid,stats,incoming,at=checked_at) if monitor_intake else None
        if monitor_intake:
            from intake_source_resume import resume
            try:
                resume(store,db,token,sid,failed,imported,held_states,checked_at,stats,direct_run)
            except Exception:
                stats['sourceScanDeferred'] = 1
        attempted = set()
        for message in reversed(messages):
            key = hashlib.sha256(str(message.get('internetMessageId') or message['id']).encode()).hexdigest()
            # The same source may appear in Inbox and the retry scan, or on
            # overlapping Graph pages. Never retry a write within this pass.
            if key in attempted:
                continue
            attempted.add(key)
            held_attachments = None
            if key in retry_keys:
                # This is read-only and can be slow for large work packages.
                # Office review can finish while we fetch the source. Recheck the
                # durable receipt and claim inside the guard before any writes.
                try:
                    held_attachments = graph.list_attachments(token, message['id'], inline_content=False)
                    held_attachments = formats.enrich_push_parent(token, message, held_attachments)
                    from intake_site_recovery import hydrate
                    held_attachments = hydrate(token, message, held_attachments)
                except Exception:
                    stats['reviewRetryDeferred'] = stats.get('reviewRetryDeferred', 0) + 1
                    if key in prewrite:
                        record_intake_state(store, sid, key, stats)
                    continue
            guard = message_guard(key)
            if not guard.acquire(blocking=False):
                continue
            try:
                if key in reconciled:
                    continue
                receipt=terminal_receipt(db,key)
                if receipt:
                    audit(store,sid,key,**receipt)
                    continue
                with db() as connection:
                    connection.execute('CREATE TABLE IF NOT EXISTS operations_mail (message_key TEXT PRIMARY KEY, job_key TEXT, state TEXT)')
                    prior = connection.execute('SELECT * FROM operations_mail WHERE message_key=?',(key,)).fetchone()
                    claimed_for_review = connection.execute('SELECT 1 FROM portal_intake_review WHERE message_key=?', (key,)).fetchone()
                phase='recording receipt'
                if is_delivery_notice(message):
                    if record_intake_state(store,sid,key,stats,State='Delivery report',
                                           Subject='Mail delivery report',Detail='Retained for office delivery checks.',
                                           **{'Received At':message.get('receivedDateTime','')}):
                        move_intake_message(token,message['id'],imported,stats)
                    continue
                if withdrawn:
                    message=dict(message,_withdrawn=withdrawn)
                private_commercial=False
                stats.pop('_saved_job_key', None)
                try:
                    saved_job = prior['job_key'] if prior and prior['state']=='Imported' else ''
                    ledger_job = imported_sources.get(key, ('',''))[1]
                    if saved_job or ledger_job:
                        # A failed folder move must not erase the original receipt
                        # or turn an already imported message into a new job.
                        job = saved_job or ledger_job
                        if (ledger_job and ledger_job != job) or not retained_import(store, key, job):
                            stats['receiptCheckDeferred'] = stats.get('receiptCheckDeferred', 0) + 1
                            continue
                        if ledger_job or record_intake_state(store,sid,key,stats,State='Imported',Detail='Existing job and retained original email verified; duplicate review entry reconciled.',**{'Job Key':job}):
                            move_intake_message(token, message['id'], imported, stats)
                        continue
                    if prior and prior['state']=='Saving job':
                        # A process restart can leave a claim even when the failed
                        # ledger write never landed. Never start a second POST.
                        stats['interruptedSaves'] = stats.get('interruptedSaves',0) + 1
                        stats['failed'] += 1
                        if key in held_states or record_intake_state(store, sid, key, stats, State='Import failed',
                                Subject=message.get('subject',''), **{'Received At':message.get('receivedDateTime','')},
                                Detail='A previous creation was interrupted. Check the existing job and original email before retrying.'):
                            move_intake_message(token, message['id'], failed, stats)
                        continue
                    # An interrupted office save can still be in Inbox if a mailbox move failed.
                    if claimed_for_review:
                        stats['reviewClaims'] = stats.get('reviewClaims',0) + 1
                        continue
                    held = held_states.get(key)
                    if held and key not in retry_keys and (held.get('Job Key') or
                            (held['State']=='Import failed' and key not in prewrite) or
                            (held['State']=='Needs review' and not recognition_retry_due(held, checked_at))):
                        # A Graph folder move can fail after the hold was saved.
                        # Retry moving the original without re-parsing it every poll.
                        move_intake_message(token, message['id'], review if held['State']=='Needs review' else failed, stats)
                        continue
                    phase='reading documents'
                    # Graph's hasAttachments flag is false for messages containing only inline pictures.
                    attachments = held_attachments
                    if attachments is None:
                        attachments = graph.list_attachments(token,message['id'],inline_content=False)
                        attachments = formats.enrich_push_parent(token,message,attachments)
                        from intake_site_recovery import hydrate
                        attachments = hydrate(token, message, attachments)
                    from billing_closeout import candidate as is_issued_bill, ingest as close_issued_bill
                    from financial_workflow import record as workflow_record
                    if is_issued_bill(message,attachments):
                        private_commercial=True
                        try:
                            if billing_review is None:
                                billing_review=graph.ensure_mail_folder(token,'Billing Review')
                            message=graph.get_message_details(token,message['id'])
                            issued=close_issued_bill(store,db,message,attachments,key,token)
                            move_intake_message(token, message['id'], imported if issued['state']=='Completed' else billing_review, stats)
                            stats['billingCloseouts']=stats.get('billingCloseouts',0)+1
                        except Exception as exc:
                            workflow_record(db,key,'Issued billing','Needs attention',str(exc)[:350] if isinstance(exc,ValueError) else 'Billing closeout could not be confirmed. Original retained; check the job before retrying.',message.get('subject',''),message.get('receivedDateTime',''))
                            stats['failed']+=1
                            if billing_review:
                                move_intake_message(token, message['id'], billing_review, stats)
                        continue
                    from kinetic_finance import candidate as is_commercial, ingest as ingest_commercial
                    if is_commercial(message,attachments):
                        private_commercial=True
                        phase='saving private commercial evidence'
                        result=ingest_commercial(db,message,attachments,key,token)
                        receipt=terminal_receipt(db,key)
                        if receipt:
                            audit(store,sid,key,Subject=message.get('subject',''),**{'Received At':message.get('receivedDateTime',''),**receipt})
                        stats['commercial']=stats.get('commercial',0)+1
                        # Commercial sources never become operational job files or
                        # shared intake attachments. Failed/review copies stay put.
                        continue
                    if key not in retry_keys and key not in prewrite:
                        if not record_intake_state(store,sid,key,stats,Subject=message.get('subject',''),**{'Received At':message.get('receivedDateTime',''),'State':'Received','Detail':'Processing email and documents.'}):
                            continue
                    from billing_recaps import candidate as is_recap, ingest as ingest_recap
                    if is_recap(message,attachments):
                        workflow_record(db,key,'Billing recap','Processing','Comparing billing recap.',message.get('subject',''),message.get('receivedDateTime',''))
                        phase='reconciling billing recap'
                        recap=ingest_recap(store,db,message,attachments,key,token,sid)
                        workflow_record(db,key,'Billing recap','Needs attention' if recap['state']=='Needs review' else 'Completed',recap['detail'])
                        if recap['state']=='Needs review' and billing_review is None:
                            billing_review=graph.ensure_mail_folder(token,'Billing Review')
                        audit(store,sid,key,State='Billing review' if recap['state']=='Needs review' else recap['state'],Detail=recap['detail'])
                        move_intake_message(token, message['id'], billing_review if recap['state']=='Needs review' else imported, stats)
                        stats['recaps']=stats.get('recaps',0)+1
                        continue
                    # New body-only dispatch support must not release historical holds or send late replies.
                    phase='recognizing job and area'
                    fresh_read = (key in prewrite and not prior and assignments.trusted(message)
                                  and recent_source(prewrite[key].get('Received At'), checked_at)
                                  and recent_source(message.get('receivedDateTime'), checked_at))
                    parse_options = {'allow_body_dispatch': fresh_read or (key not in retry_keys and key not in held_states)}
                    if key in light_retries and key in retry_keys:
                        parse_options['morning_light_retry_detail'] = light_retries[key]['Detail'].split(' Office alert:',1)[0]
                    reply_job = ''
                    try:
                        item = message_item(store, message, attachments, **parse_options)
                        if item.get('_outage_reply') and not recent_source(message.get('receivedDateTime'),checked_at):
                            item.pop('_outage_reply')
                    except ValueError as exc:
                        if str(exc) not in (SPECTRUM_SCOPE_HOLD, BODY_DISPATCH_FORMAT_HOLD):
                            raise
                        phase = 'reading documents'
                        reply_job = internal_reply_job(store, token, message, imported_sources)
                        phase = 'recognizing job and area'
                        if not reply_job:
                            raise
                    if not reply_job and direct_run is not None and conflict(direct_run,message,item):
                        raise GuardReview('An office instruction conflicts with this assignment. Confirm the latest request and crew status before dispatch.')
                    if not reply_job and item.get('_packets'):
                        # Freeze one source before any child claims a row and
                        # reuse the same bytes for all the office originals.
                        raw = original_before_write(token, message)
                        for child, _, _ in item['_packets']:
                            child['_original_mime'] = raw
                        del raw, child
                        phase='saving job packets'
                        from intake_packets import save_packets
                        save_packets(store, db, token, sid, message, key, item['_packets'], stats, imported)
                        continue
                    phase='saving job and source files'
                    # Do not send late acknowledgments for recovered holds.
                    recovered_replay = key in retry_keys or key in prewrite or key in scope_recovery_keys or key in light_retries
                    if fresh_read and not reply_job:
                        item['_fresh_read_retry'] = True
                    if reply_job:
                        # A confirmed reply only adds correspondence to the existing row.
                        market, row_id = reply_job.split(':', 1)
                        target_sid=SEARCH_SHEETS[market.title()]
                        confirm_reply_target(store,target_sid,row_id)
                        stats['_saved_job_key'] = jobkey = reply_job
                        capture_email_files(store, token, message, target_sid, int(row_id), attachments, key)
                        confirm_reply_target(store,target_sid,row_id)
                        stats['replies'] += 1
                    else:
                        jobkey = save_intake_delivery(store, db, token, message, item, attachments, key, stats, recovered_replay)
                    phase='confirming import'
                    stats['_saved_job_key'] = jobkey
                    with db() as connection:
                        connection.execute('INSERT OR REPLACE INTO operations_mail VALUES (?,?,?)',(key,jobkey,'Imported'))
                        if recovered_replay:
                            connection.execute('UPDATE portal_intake_review SET job_key=? WHERE message_key=?',(jobkey,key))
                    imported_sources[key] = (subject_key(message.get('subject', '')), jobkey)
                    detail = ('Reply saved to the existing job using its original email chain.' if reply_job
                              else 'Job and original email saved; existing field status preserved.')
                    if not reply_job and item.get('_calendar_applied'):
                        detail = 'Work window verified on the saved job. '+intake_schedule.marker(item['_calendar_window'])+'.'
                        if item.get('_schedule_released'):
                            detail += ' Scheduling hold cleared. No crew assigned.'
                    if not reply_job and item.get('_return_handoff'):
                        detail = 'Follow-up saved on the confirmed active order. The duplicate remains canceled.'
                    if not reply_job and item.get('_format_fallback') and item['type']=='Standard':
                        detail = intake_alert_detail(db, token, key, message,
                                                     detail+' Job type defaulted to Regular. Change it on the job if needed.', regular=True, job_key=jobkey)
                    if key in light_retries:
                        detail = 'Recovered after intake review. ' + detail
                    if not reply_job and item.get('_source_followup'):
                        detail = intake_alert_detail(db, token, key, message, detail+' '+item['_source_followup'], job_key=jobkey)
                    if not reply_job and stats.get('acknowledgment'):detail+=' Receipt acknowledgment: '+stats['acknowledgment']+'.'
                    if not reply_job and item.get('_pending_order'):
                        detail += ' Office tracking only. No acceptance or dispatch. '+item['_pending_reason']
                    if not reply_job and not item.get('_pending_order') and not item.get('_suppress_dispatch') and key not in scope_recovery_keys:
                        try:
                            source=item.get('_alert_source') or key
                            options={'expected':item['_auto_assignment']} if '_auto_assignment' in item else {}
                            phone = (notify_import_assignment(store,jobkey,source,db,**options) if monitor_intake else
                                     notify_import_assignment(store,jobkey,source,**options))
                            if phone:
                                detail+=' Phone alert: '+phone.get('detail','Delivery needs attention.')
                                if str(phone.get('state','')).upper() not in ('ACCEPTED','SUPERSEDED','SENT','VERIFIED_SENT'):
                                    item['_office_action'] = ' '.join(filter(None,[item.get('_office_action'),
                                        phone['detail'] if phone.get('checkShift') else
                                        'Phone delivery needs confirmation. Contact the technician.']))
                        except Exception:
                            item['_office_action'] = ' '.join(filter(None,[item.get('_office_action'),
                                'Phone alert could not be confirmed. Confirm dispatch.']))
                    if not reply_job and item.get('_office_action'):
                        detail += ' Office action: ' + item['_office_action']
                        if monitor_intake:
                            from intake_monitor import report
                            report(db,token,stats,'action:'+key,message.get('subject'),item['_office_action'],jobkey)
                    if record_intake_state(store,sid,key,stats,State='Imported',Detail=detail,**{'Job Key':jobkey}):
                        move_intake_message(token, message['id'], imported, stats)
                except Withdrawn as exc:
                    if monitor_intake:
                        from intake_monitor import report
                        report(db,token,stats,'withdrawn:'+key,message.get('subject'),str(exc))
                    if record_intake_state(store,sid,key,stats,State='Excluded',Detail=str(exc),
                            Subject=message.get('subject',''),**{'Received At':message.get('receivedDateTime','')}):
                        move_intake_message(token,message['id'],imported,stats)
                    stats['ignored']+=1
                except PassiveReply:
                    if record_intake_state(store,sid,key,stats,State='Excluded',
                            Subject=message.get('subject',''),**{'Received At':message.get('receivedDateTime','')},
                            Detail='Informational reply only. Original retained. No matching job changed or dispatched.'):
                        move_intake_message(token,message['id'],imported,stats)
                    stats['ignored']+=1
                except ValueError as exc:
                    if phase=='reconciling billing recap':workflow_record(db,key,'Billing recap','Needs attention',str(exc)[:350])
                    if private_commercial:
                        workflow_record(db,key,'Financial document','Needs attention','Private document intake needs attention; check retained source and mailbox.',message.get('subject',''),message.get('receivedDateTime',''))
                        stats['failed']+=1
                        continue
                    partial_job = stats.get('_saved_job_key')
                    fields = {'State':'Import failed' if partial_job else 'Needs review','Detail':str(exc),
                              'Subject':message.get('subject',''), 'Received At':message.get('receivedDateTime','')}
                    if partial_job:
                        fields.update({'Job Key':partial_job, 'Detail':f'Failed while {phase}. {exc}'})
                    fields['Detail'] = intake_alert_detail(db, token, key, message, fields['Detail'],
                                                           review=isinstance(exc,GuardReview))
                    if record_intake_state(store,sid,key,stats,**fields):
                        move_intake_message(token, message['id'], failed if partial_job else review, stats)
                    stats['failed' if partial_job else 'ignored'] += 1
                except Exception as exc:
                    if phase=='reconciling billing recap':workflow_record(db,key,'Billing recap','Needs attention','Recap comparison did not finish. Check its retained intake receipt.')
                    if private_commercial:
                        workflow_record(db,key,'Financial document','Needs attention','Private document intake could not finish; check retained source and mailbox.',message.get('subject',''),message.get('receivedDateTime',''))
                        stats['failed']+=1
                        continue
                    # Do not record provider payloads, credentials or private HTTP data.
                    diagnostic=type(exc).__name__
                    if isinstance(exc, IncompleteIntakeEvidence):
                        phase, diagnostic = 'reading documents', str(exc).rstrip('.')
                    if phase in {'reading documents', 'recognizing job and area'}:
                        frame = traceback.extract_tb(exc.__traceback__)[-1]
                        print(f'Graycliff intake: {phase}: {diagnostic} at {Path(frame.filename).name}:{frame.lineno} ({frame.name})', flush=True)
                    if diagnostic=='SmartsheetError':
                        diagnostic+=': '+str(exc)[:700]
                    fields = {'Received At':message.get('receivedDateTime','')}
                    partial_job = stats.get('_saved_job_key')
                    if partial_job:
                        fields['Job Key'] = partial_job
                    detail = f'Failed while {phase}. {diagnostic}. Check any partially saved job before retrying.'
                    detail = intake_alert_detail(db, token, key, message, detail)
                    if record_intake_state(store,sid,key,stats,Subject=message.get('subject',''),State='Import failed',Detail=detail,**fields):
                        move_intake_message(token, message['id'], failed, stats)
                    stats['failed'] += 1
            except Exception:
                # An unreadable receipt or interrupted office claim must not
                # prevent the next independent message from being processed.
                stats['failed'] += 1
                stats['intakeCheckErrors'] = stats.get('intakeCheckErrors',0) + 1
            finally:
                stats.pop('_saved_job_key', None)
                stats.pop('acknowledgment', None)
                guard.release()
        # Refresh comparisons after new sends, even on an otherwise empty inbox.
        try:
            clean_legacy_mail_folders(store, db, token, review, failed, imported, ledger, stats)
        except Exception:
            stats['legacyFolderCleanupDeferred'] = 1
        if monitor_intake:
            check_direct(store,db,token,sid,stats,withdrawn,screened=direct_run)
            from intake_monitor import reconcile
            reconcile(store,db,token,sid,stats)
        # Recap publication is reconciled by stable record key on the next poll.
        # It is not a prerequisite for checking either mailbox.
        try:
            from billing_recaps import sync_sheet as sync_recap_sheet
            sync_recap_sheet(store,db)
        except Exception as exc:
            stats['recapSyncDeferred']=1
            print('Recap synchronization deferred:',type(exc).__name__,flush=True)
        degraded = incomplete_poll(stats)
        _record_inbox_health(db,not degraded,stats)
        boards_missing = bool(stats.get('unavailableBoards'))
        audit(store,sid,'SYSTEM',Subject='Graycliff mailbox connection',
              State='Needs attention' if degraded else 'Connected',
              Detail='Inbox checked. '+json.dumps({'regularFallback':True,**stats}))
        return {'ok':not degraded,'configured':True,**stats,
                'message':('Mailbox checked. A job sheet is unavailable.' if boards_missing else
                           'Mailbox checked. Intake or verification requires attention.' if degraded else
                           'Mailbox intake checked the operational area sheets.')}
    except Exception:
        if monitor_intake:
            from intake_monitor import interrupted
            interrupted(db,token,stats)
        _record_inbox_health(db,False,stats)
        if sid:
            try:
                audit(store,sid,'SYSTEM',Subject='Graycliff mailbox connection',State='Connection error',Detail='Automatic intake requires attention. Emails remain in the mailbox for review.')
            except Exception:
                pass
        raise
    finally:
        # Outage reminders must keep running even when mailbox intake fails.
        try:
            request=urllib.request.Request('https://firstdigitalsc.com/wp-cron.php',headers={'User-Agent':'Mozilla/5.0 FirstDigitalGraycliff/0.2'})
            urllib.request.urlopen(request,timeout=15).close()
        except Exception:
            pass
        GUARD.release()
