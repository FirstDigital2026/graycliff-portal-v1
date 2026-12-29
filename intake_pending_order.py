"""Recognize new, explicitly withheld assignments for office tracking only."""
import re

import graph_import as graph
import intake_assignment as assignments
import intake_evidence as evidence
from intake_order_evidence import _issued_sites, _market


_HELD = re.compile(r'\b(?:is|are|placed|put) (?:currently |temporarily )?on hold\b', re.I)
_FUNDING = re.compile(r'\b(?:not (?:yet )?approved|pending (?:approval|funding)|awaiting (?:approval|funding)|'
                      r'(?:when|once|as soon as) (?:it )?(?:gets? |is )?approved)\b', re.I)
_OFFER = re.compile(r"\b(?:here(?: is|'s) (?:a |another |the |your )?(?:new )?(?:job|assignment|light push|work order|one)"
                    r"|this is (?:a|the) job (?:that )?(?:we discussed|you requested|that needs|needs to be expedited)"
                    r"|your team has been assigned (?:the )?(?:work|job|permitting))\b", re.I)
_NOT_NEW = re.compile(r"\b(?:already|previously) (?:assigned|open|submitted|sent|entered|completed|created)\b"
                      r"|\b(?:status|update only|duplicate|reopen\w*|resent|resend\w*|resending|still on hold|"
                      r"previous assignment|follow[- ]?up|just checking|following up|billing|invoice|withdrawn|denied|"
                      r"ignore|disregard|closed|already done|second site|other site|multiple sites|"
                      r"no longer|now released|has been released|released to the field|now approved|funding approved|"
                      r"authorization granted|go ahead and proceed|"
                      r"cancel\w*|rejected|FYI|CRQ|cutover|outage|no light|emergency)\b", re.I)
_REPLY = re.compile(r'^\s*(?:(?:FW|FWD):\s*|\[EXTERNAL\]\s*)*RE:', re.I)
_SITE = re.compile(r'\b('+assignments._STREET+r")\b[ ,.]+([A-Za-z .'-]{2,35}?)[ ,]+(SC|NC)\b"
                   r'(?:[ ,]+\d{5}(?:-\d{4})?)?\.?\s*$', re.I)
_REVIEW = 'Pending assignment needs verification. Do not release or dispatch.'


def _site_key(address):
    import operations_intake as op
    address = re.sub(r'\b(?:north|south|east|west)\b', lambda m: m[0][0], address, flags=re.I)
    return op.normalized_address(address)


def _matching_forward(raw, subject):
    """The first Spectrum handoff must name this exact site in its own subject."""
    import operations_intake as op
    raw = re.sub(r'<([\w.+%-]+@[\w.-]+)>', r' \1 ', raw)
    raw = re.sub(r'</(?:div|li|tr)>|<hr\b[^>]*>', '\n', raw, flags=re.I)
    text = graph._plain_text(raw).replace('\xa0', ' ').replace('\r', '').replace('**', '')
    blocks = re.split(r'(?im)^[ \t]*From[ \t]*:[ \t]*', text, maxsplit=2)
    if len(blocks) < 2:
        return False
    sender, _, rest = blocks[1].partition('\n')
    origins = re.findall(r'[\w.+%-]+@[\w.-]+', sender.casefold())
    title = re.search(r'(?im)^[ \t]*Subject:[ \t]*([^\n]+)', rest)
    return (len(origins) == 1 and origins[0].endswith(('@spectrum.com', '@charter.com'))
            and title and not _REPLY.match(title[1]) and op.subject_key(title[1]) == op.subject_key(subject))


def _confirmed_form(subject, forms, site):
    ids = {m.groups() for _, text in forms for m in assignments.FORM_IDS.finditer(text)}
    locations = set()
    for _, text in forms:
        if not all(re.search(field, text, re.M | re.I) for field in (
                r'^[ \t]*WORK[ \t]+ORDER[ \t]*\r?$', r'\bVendor\s+Name\s*:\s*Graycliff\s+Enterprises?\b',
                r'\bIssued\s+By\s*:', r'\bWork\s+Order\s+Details\s*:', r'\bEst\.?\s*Completion\s*:')):
            raise ValueError(_REVIEW)
        locations.update(_issued_sites(text))
    if len(ids) != 1 or len(locations) != 1:
        raise ValueError(_REVIEW)
    pid, wo = ids.pop()
    address, city, state = locations.pop()
    if (set(evidence.PRINT_FIELDS['pid'].findall(subject)) != {pid}
            or _site_key(address) != _site_key(site[1]) or city.casefold() != site[2].casefold() or state != site[3].upper()):
        raise ValueError(_REVIEW)
    return address, {'pid': pid, 'wo': wo}


def _fiber_plan(attachments, documents, address):
    """A drawing can corroborate the named road. Its filename is never an order number."""
    names = {str(a.get('name', '')).casefold() for a in attachments if not a.get('isInline')}
    roads = {_site_key(address), _site_key(address.split(' ', 1)[1])}
    for name, text in documents:
        if name.casefold() not in names or not re.search(r'(?:^|[_ -])(?:FWM|AFTER[_ -]FIBER)\.pdf$', name, re.I):
            continue
        if (re.search(r'\bFIBER\s+EQUIPMENT\b', text, re.I) and re.search(r'\bFTTX[_ -]', text, re.I)
                and any(_site_key(line) in roads for line in text.splitlines() if 3 <= len(line.strip()) <= 100)):
            return True
    return False


def pending_order(message, attachments, documents, category):
    """Return a tracking-only candidate. The caller must never reopen, assign or accept it."""
    subject = str(message.get('subject') or '').strip()
    if (category != 'Standard' or not assignments.trusted(message) or not assignments.job_mailbox(message)
            or _REPLY.match(subject) or not re.match(r'^(?:\[EXTERNAL\]\s*)*(?:FW|FWD):', subject, re.I)):
        return None
    _, handoff = assignments.current(message)
    if not handoff:
        return None
    direct = assignments.cover_note(message)
    direct, handoff = (' '.join(s.split()).replace('\u2019', "'") for s in (direct, handoff))
    held = _HELD.search(direct) and _OFFER.search(direct) and _OFFER.search(handoff)
    funding = (_OFFER.search(handoff) and _FUNDING.search(handoff)
               and re.search(r'\bfunding\b', handoff, re.I)
               and re.search(r'\b(?:NTP will follow|(?:send|issue) (?:the |an )?NTP)\b', handoff, re.I))
    if not (held or funding):
        return None
    text = ' '.join((subject, direct, handoff))
    # Remove only the expected hold itself before running the stop checks.
    instruction = re.sub(r'\b(?:on hold|pending approval)\b', '', direct+' '+handoff, flags=re.I)
    if (_NOT_NEW.search(text) or not assignments.assignment_allowed(subject, instruction)
            or (funding and direct.strip(' .|*-') and not _OFFER.search(direct))):
        raise ValueError(_REVIEW)
    raw = str(message['body']['content'])
    site = _SITE.search(subject)
    if (not site or not _matching_forward(raw, subject)
            or len(re.findall(r'\b'+assignments._STREET+r'\b', subject, re.I)) != 1):
        raise ValueError(_REVIEW)
    address, city, state = site[1], site[2].title(), site[3].upper()
    market = _market(city, state)
    if not market:
        raise ValueError(_REVIEW)
    forms = [(name, content) for name, content in documents if assignments.FORM_IDS.search(content)]
    if held:
        address, authority = _confirmed_form(subject, forms, site)
        reason = 'Graycliff has placed the job on hold pending release.'
    else:
        if forms or not _fiber_plan(attachments, documents, address):
            raise ValueError(_REVIEW)
        authority = {}
        reason = 'Awaiting funding approval and the NTP.'
    corrected = False
    if funding and not held:
        from intake_map_image import held_survey
        survey = held_survey(attachments, documents, address, city, state, _site_key)
        if survey:
            corrected = address != survey['address']
            address = survey['address']
            authority = survey
    # Include FWM drawings in the same conflict checks as named design maps.
    plans = [('map '+name if re.search(r'\bFWM\b', name.replace('_', ' '), re.I) else name, content)
             for name, content in documents]
    printed = evidence.printed_identifiers(plans, address, authority, attachments, allow_single_labeled_map=True)
    if (printed.get('crq_id') or _site_key(printed.get('address', address)) != _site_key(address)
            or printed.get('city', city).casefold() != city.casefold()):
        raise ValueError(_REVIEW)
    for kind in ('pid', 'wo'):
        ids = set(evidence.PRINT_FIELDS[kind].findall(text))
        if printed.get(kind):
            ids.add(printed[kind])
        if ids - {authority.get(kind)}:
            raise ValueError(_REVIEW)
    return dict(pid=authority.get('pid', ''), wo=authority.get('wo', ''), address=address,
                city=city, market=market, type='Standard', subject=subject, body=graph._plain_text(raw),
                crq_id='', incident_id='', ntp_due='', printed_identifiers=authority,
                verified_work_package=True, _pending_order=True, _pending_reason=reason,
                _survey_corrected=corrected)
