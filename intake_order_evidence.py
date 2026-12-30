"""Route issued Spectrum jobs using the job column and corroborated work packets."""
import re
from datetime import datetime

import graph_import as graph
import intake_assignment as assignments
import intake_evidence as evidence


# These are service markets, not geographical nearest-city suggestions. Do not
# add them to the free-text city search (a route or surname is not a town).
_SC_FLORENCE = {'bishopville', 'blenheim', 'clio', 'lamar', 'mccoll', 'nichols', 'sellers', 'society hill'}
_SC_COLUMBIA = {'allendale', 'bamberg', 'batesburg', 'branchville', 'cameron', 'denmark',
                'manning', 'neeses', 'pinewood', 'prosperity', 'ridgeway', 'saluda', 'sumter', 'trenton'}
_NC_FLORENCE = {'gibson', 'laurinburg', 'marston', 'maxton', 'rowland'}


def _market(city, state):
    name = city.casefold()
    if state == 'NC':
        return 'Florence' if name in _NC_FLORENCE else ''
    if state == 'SC':
        if name in _SC_FLORENCE:
            return 'Florence'
        if name in _SC_COLUMBIA:
            return 'Columbia'
        if name in assignments._TOWNS:
            return assignments.market(city)
    return ''


def _issued_sites(text):
    """Read the address, optional unit and city/zip from the same form column."""
    lines = text.expandtabs().splitlines()
    for i, line in enumerate(lines):
        heading = re.search(r'\bJob[ \t]+Address[ \t]+(?=Site[ \t]+Contact\b)', line, re.I)
        if not heading:
            continue
        start, end = heading.span()
        cells = [' '.join(row[start:end].split()) for row in lines[i+1:i+8]]
        cells = [cell for cell in cells if cell]
        if len(cells) < 2 or not re.match(r'^\d{1,6}\s+\S', cells[0]):
            continue
        street = re.sub(r'\b(?:Us|Sc|Nc)(?= \d)', lambda m: m[0].upper(), cells.pop(0).rstrip(',').title())
        if re.fullmatch(assignments._UNIT, cells[0], re.I):
            street += ' ' + cells.pop(0)
        place = re.match(r"([a-z .'-]{2,36}?)[ ,]+(NC|SC)[ ,]+(\d{5})(?:-\d{4})?\b",
                         ' '.join(cells[:2]), re.I)
        if place:
            yield street, place[1].title(), place[2].upper()


def _instructions(message):
    """Allow an internal handoff only of the first matching addressed forward."""
    import operations_intake as op
    direct, forwarded = assignments.current(message)
    if assignments.trusted(message):
        return direct, forwarded
    origin, sender = [str(((message.get(k) or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
                      for k in ('from', 'sender')]
    if sender and sender != origin:
        return None
    if re.fullmatch(r'[^@\s]+@(?:spectrum|charter)\.com', origin):
        return direct, ''
    subject = message['subject']
    if not (re.fullmatch(r'[^@\s]+@firstdigitalsc\.com', origin)
            and re.match(r'^\s*(?:\[EXTERNAL\]\s*)*(?:FW|FWD):', subject, re.I)):
        return None
    raw = str((message.get('body') or {}).get('content') or '')
    raw = re.sub(r'<([\w.+%-]+@[\w.-]+)>', r' \1 ', raw)
    raw = re.sub(r'</(?:div|li|tr)>|<hr\b[^>]*>', '\n', raw, flags=re.I)
    text = graph._plain_text(raw).replace('\xa0', ' ').replace('\r', '').replace('**', '')
    blocks = re.split(r'(?im)^[ \t]*From:[ \t]*', text, maxsplit=2)
    if len(blocks) < 2:
        return None
    source, _, rest = blocks[1].partition('\n')
    addresses = re.findall(r'[\w.+%-]+@[\w.-]+', source.lower())
    title = re.search(r'(?im)^[ \t]*Subject:[ \t]*([^\n]+)', rest)
    if (len(addresses) != 1 or not addresses[0].endswith(('@graycliffent.com', '@spectrum.com', '@charter.com'))
            or not title or op.subject_key(title[1]) != op.subject_key(subject)
            or op.is_reply_subject(title[1])
            or not re.search(r'(?im)^[ \t]*(?:To|Cc):[^\n]*@firstdigitalsc\.com(?![\w.-])', rest[:title.start()])):
        return None
    original, _ = assignments.current({'subject': title[1], 'body': {'content': rest[title.end():]}})
    return direct, original


_PERMIT = re.compile(r"^([A-Za-z .'-]+?) SCDOT Permit Approval\s*#\s*([A-Z0-9-]+) - (.+)\.pdf$", re.I)


def _permit_site(subject, forwarded, documents):
    """Require a Spectrum permit with the same address in its title and PID in its scope."""
    import operations_intake as op
    request = ' '.join(forwarded.split())
    if not re.search(r'\b(?:we need|please|need to)\b[^.!?]{0,100}\b(?:bore|splice|splicing|install|repair)\b',
                     request, re.I):
        return None
    # Work requested before a future hold is active. Never suppress an
    # instruction that the assignment is currently on hold.
    active, future_hold = re.subn(r'\bso (?:the job|it) can be (?:put|placed) on hold\b', '', request, flags=re.I)
    if future_hold:
        active = re.sub(r'\bneed to get (?:this|it) put[- ]on hold\b', '', active, flags=re.I)
    active = re.sub(r'\b(?:has|have) not been completed\b', 'is unfinished', active, flags=re.I)
    if not assignments.assignment_allowed(subject, active):
        return None
    pids = set(evidence.PRINT_FIELDS['pid'].findall(subject))
    sites = {op.normalized_address(m[0]): m[0] for m in re.finditer(r'\b'+assignments._STREET+r'\b', subject, re.I)}
    if len(sites) != 1 or len(pids) != 1:
        return None
    pid = pids.pop()
    key, street = sites.popitem()
    towns = set()
    for filename, text in documents:
        name = _PERMIT.fullmatch(filename)
        if not name or op.normalized_address(name[3]) != key:
            continue
        if not (re.search(r'(?im)^\s*Permit No:\s*'+re.escape(name[2])+r'\b', text)
                and re.search(r'(?im)^\s*Permittee:\s*(?:Spectrum|Charter)\b', text)
                and re.search(r'(?im)^\s*Location:[^\n]*\n\s*'+re.escape(name[1])+r'\s+SC\b', text)):
            continue
        if set(evidence.PRINT_FIELDS['pid'].findall(text)) != {pid}:
            raise ValueError('Subject PID conflicts with the attached site permit.')
        towns.add(name[1].title())
    if len(towns) > 1:
        raise ValueError('Site permits list different job locations.')
    if towns:
        return pid, street, towns.pop()


def _splice_site(subject, direct, forwarded):
    """Match a ready-to-splice handoff against the Spectrum line-extension location."""
    import operations_intake as op
    if not (re.search(r'\b(?:is|are|now)\s+ready\s+(?:for splicing|to splice)\b', direct, re.I)
            and re.search(r'\bfiber line extension\b', subject, re.I)
            and assignments.assignment_allowed(subject, forwarded)):
        return None
    site = re.compile(r'\b('+assignments._STREET+r')\b[,. ]+(?:in )?([A-Za-z .-]+?)[, ]+(SC|NC)\b', re.I)

    def matches(text):
        return {(op.normalized_address(m[1]), m[2].casefold(), m[3].upper()): m
                for m in site.finditer(' '.join(text.split())) if _market(m[2], m[3].upper())}

    typed, issued = matches(subject), matches(forwarded)
    if len(typed) != 1 or typed.keys() != issued.keys():
        return None
    pids = set(evidence.PRINT_FIELDS['pid'].findall(subject + '\n' + direct + '\n' + forwarded))
    if len(pids) > 1:
        raise ValueError('The line extension identifies multiple projects.')
    location = next(iter(typed.values()))
    return next(iter(pids), ''), location[1], location[2].title(), location[3].upper()


def issued_order(message, attachments, documents, category):
    """Collect one active assignment. Leave specialist categories and replies to their own handlers."""
    import operations_intake as op
    subject = str(message.get('subject') or '')
    raw = str((message.get('body') or {}).get('content') or '')
    if (category != 'Standard' or not subject or not assignments.job_mailbox(message)
            or len(raw) > 300000 or re.match(r'^\s*(?:(?:FW|FWD):\s*|\[EXTERNAL\]\s*)*RE:', subject, re.I)):
        return None
    instructions = _instructions(message)
    if not instructions:
        return None
    direct, forwarded = instructions
    request = ' '.join((subject + '\n' + direct + '\n' + forwarded).split())
    if (not assignments.assignment_allowed(subject, direct)
            or re.search(r"\b(?:not (?:yet )?approved|pending funding|awaiting (?:approval|funding)|"
                         r"(?:if|once|when|as soon as) (?:it is )?approved|(?:case|strand) audit)\b", request, re.I)):
        return None
    cutover = re.search(r'\b(?:scheduled CRQ|schedule (?:a |the )?CRQ|set (?:up )?(?:a|the) CRQ)\b', request, re.I)
    if cutover and re.search(r"\b(?:no|without|do not|don['’]t|not)\b[^.!?]{0,35}\bCRQ\b", request, re.I):
        return None
    forms = [(name, text) for name, text in documents if assignments.FORM_IDS.search(text)]
    ids = {m.groups() for _, text in forms for m in assignments.FORM_IDS.finditer(text)}
    wo = due = ''
    permit = None
    purchase_order = False
    if ids:
        if len(ids) > 1:
            raise ValueError('Multiple work orders are attached. Separate the job packets.')
        if not assignments.assignment_allowed(subject, forwarded):
            return None
        pid, wo = ids.pop()
        sites = set()
        for _, text in forms:
            purchase_form = bool(re.search(r'(?im)^[ \t]*PURCHASE ORDER[ \t]*$', text))
            if not all(re.search(field, text, re.I | re.M) for field in (
                    r'^[ \t]*(?:WORK|PURCHASE)[ \t]+ORDER[ \t]*\r?$', r'\bVendor\s+Name\s*:\s*Graycliff\s+Enterprises?\b',
                    r'\bIssued\s+By\s*:', r'\bWork\s+Order\s+Details\s*:', r'\bEst\.?\s*Completion\s*:')):
                return None
            if purchase_form:
                # A purchase order can be forwarded for reference. Require a
                # current Graycliff handoff and an affirmative carrier dispatch.
                if not (assignments.trusted(message) and re.search(r'\bdue\s+date\b|\b(?:due|complete)\s+by\b', direct, re.I)
                        and re.search(r'\b(?:here is the job|please (?:splice|proceed|complete)|splicing only)\b', forwarded, re.I)
                        and re.search(r'\bPO\s*#\s*:\s*\d+\b', text, re.I)):
                    return None
                purchase_order = True
                sites.update((street, city, 'SC') for street, city in assignments._form_sites(text))
            else:
                sites.update(_issued_sites(text))
        if len(sites) > 1:
            raise ValueError('The work order lists more than one site.')
        if not sites:
            return None
        address, city, state = sites.pop()
        # Existing SC assignments already support subject corrections and
        # units. Require full street and city corroboration for an owned
        # forward that would otherwise not qualify for this path.
        if state == 'SC' and city.casefold() in assignments._TOWNS and not cutover and not purchase_order:
            if (assignments.trusted(message) or evidence.PRINT_FIELDS['pid'].search(subject) or not re.search(
                    r'\b'+re.escape(address)+r'[ ,.]+'+re.escape(city)+r'[ ,]+SC\b', subject, re.I)):
                return None
        due = graph._extract_work_order_document(forms, wo).get('due_date', '')
        if purchase_order and not due:
            dates = {match[1] for _, text in forms if (match := re.search(
                r'\bEst\.?[ \t]+Completion[ \t]*:[ \t]*([A-Za-z]+[ \t]+\d{1,2},[ \t]+\d{4})', text, re.I))}
            if len(dates) == 1:
                for date_format in ('%b %d, %Y', '%B %d, %Y'):
                    try:
                        due = datetime.strptime(next(iter(dates)), date_format).date().isoformat()
                        break
                    except ValueError:
                        continue
            if not due:
                return None
    else:
        if not (assignments.trusted(message) and forwarded):
            return None
        if permit := _permit_site(subject, forwarded, documents):
            pid, address, city = permit
            state = 'SC'
        else:
            splice = _splice_site(subject, direct, forwarded)
            if not splice:
                return None
            pid, address, city, state = splice
    if not _market(city, state):
        return None
    printed = evidence.printed_identifiers(documents, address, {'pid': pid, 'wo': wo}, attachments)
    authority = {'pid': pid, 'wo': wo} if forms else ({'pid': pid} if permit else {})
    authority.update(printed)
    known = graph.parse_recognized_ntp(message)
    pids = set(evidence.PRINT_FIELDS['pid'].findall(subject))
    if lead := re.match(r'(\d{7,12})\b', op.subject_key(subject)):
        pids.add(lead[1])
    orders = set(evidence.PRINT_FIELDS['wo'].findall(subject))
    if known:
        pids.add(known.prism)
        orders.add(known.work_order)
    if pids - {pid, authority.get('pid')} or orders - {wo, authority.get('wo')}:
        raise ValueError('Email identifiers conflict with the attached work order.')
    if forms and not pids:
        subject_sites = {op.normalized_address(m[0]) for m in re.finditer(r'\b'+assignments._STREET+r'\b', subject, re.I)}
        if subject_sites - {op.normalized_address(address), op.normalized_address(printed.get('address', ''))}:
            raise ValueError('The work order and subject identify different sites.')
    address = printed.get('address') or address
    city = printed.get('city') or city
    market = _market(city, state)
    if not market:
        raise ValueError('The printed location does not match a supported work-order territory.')
    crq = printed.get('crq_id', '')
    if crq or cutover:
        category = 'CRQ'
    elif re.search(r'\bCRQ\b', request, re.I):
        return None
    return dict(pid=authority.get('pid', pid), wo=authority.get('wo', wo), address=address, city=city, market=market,
                type=category, subject=subject, body=graph._plain_text(raw), ntp_due=due,
                crq_id=crq, incident_id='', printed_identifiers=authority, verified_work_package=True,
                _verified_work_order=bool(forms), _ntp_confirmed=bool(forms), _purchase_order_handoff=purchase_order)
