"""Classify a repair only after the current Spectrum dispatch established the site."""
from datetime import datetime
import re

import intake_assignment as assignments
import intake_evidence as evidence
import intake_formats as formats


_DAMAGE = re.compile(r'\b(?:damaged|broken|destroyed) (?:MST|OTE|fiber terminal)\b', re.I)
_PORT = re.compile(r'\b(?:port on (?:the )?tap|tap port|(?:MST|OTE) port) '
                   r'(?:(?:being|is|was|has been) )?(?:damaged|broken|destroyed)\b|'
                   r'\b(?:damaged|broken|destroyed) (?:tap|MST|OTE) port\b', re.I)
_REPAIR = re.compile(r'\b(?:(?:send|dispatch|deploy|get) (?:a |the )?(?:fiber )?(?:tech(?:nician)?|splicer)'
                     r'|(?:tech(?:nician)?|splicer) deployed)\b', re.I)
_STOP = re.compile(r"\b(?:if|previous(?:ly)?|prior (?:issue|repair|job)|old (?:report|job)|"
                   r"scheduled?|tomorrow|planned|regular|routine|non[- ]?urgent|upgrade|maintenance|"
                   r"CRQ|cutover|duplicate|repaired|replaced|service is up|working (?:fine|now)|"
                   r"no damage|no longer|hold|never|not damaged|not (?:an? )?(?:emergency|outage)|"
                   r"no (?:outage|emergency)|test only|example only|false alarm)\b", re.I)


def _block(block, title):
    """Keep the actual notice separate from all other messages in the chain."""
    import operations_intake as op
    head = re.search(r'(?im)^[ \t]*Subject:[ \t]*([^\n]+)',block)
    if not head or op.subject_key(head[1]) != title:
        return None
    sender = re.split(r'(?im)^[ \t]*(?:Sent|Date|To|Cc):',block[:head.start()],maxsplit=1)[0]
    sources = set(re.findall(r'[\w.+-]+@[\w.-]+\w',sender.lower()))
    if len(sources)!=1 or not next(iter(sources)).endswith(('@spectrum.com','@charter.com')):
        return None
    # A generic subject and an old report at the same address are insufficient.
    sent = re.search(r'(?im)^[ \t]*(?:Sent|Date):[ \t]*(?:[A-Za-z]+,\s*)?'
                     r'([A-Za-z]+ \d{1,2}, \d{4}|\d{1,2} [A-Za-z]+ \d{4})\b',block[:head.start()])
    if not sent:
        return None
    try:
        day = datetime.strptime(sent[1],'%d %B %Y' if sent[1][0].isdigit() else '%B %d, %Y').date()
    except ValueError:
        return None
    text = re.split(r'(?im)^[ \t]*(?:the contents of this e-mail|caution:|important:|'
                    r'office\b|\|office\b|(?:thank you|thanks|regards)\b|[>*]|-{2,})',
                    block[head.end():],maxsplit=1)[0]
    compact = ' '.join(text.split())
    if (_STOP.search(compact) or op.BODY_DISPATCH_STOP.search(compact)
            or not assignments.assignment_allowed('',compact) or assignments.withheld_instruction(compact)):
        return None
    return day, sources.pop(), text


def confirmed_terminal_fault(message, segments, address, city, attachments, documents):
    """Never create a dispatch from history or infer IDs from a multi-site matrix."""
    import operations_intake as op
    if not (assignments.trusted(message) and assignments.job_mailbox(message) and 4<=len(segments)<=9):
        return False
    title = op.subject_key(message.get('subject') or '')
    if title not in ('refer to construction','repair request','fiber repair request','dispatch request','splicer request'):
        return False
    cover = assignments.cover_note(message)
    if (not assignments.assignment_allowed('',cover) or assignments.withheld_instruction(cover)
            or _STOP.search(cover) or op.OTHER_CUSTOMER.search(cover)):
        return False
    current = ' '.join(assignments.current(message)[1].split())
    match = op.BODY_DISPATCH_REQUEST.search(current)
    site = op.normalized_address(address)
    if (not match or op.normalized_address(match['address'])!=site or match['city'].casefold()!=city.casefold()
            or not assignments.assignment_allowed('',current) or _STOP.search(current)):
        return False
    try:
        received = datetime.fromisoformat(message['receivedDateTime'].replace('Z','+00:00')).date()
    except (KeyError,AttributeError,ValueError,TypeError):
        return False
    chain = []
    for segment in segments[1:]:
        parts = _block(segment,title)
        if not parts:
            return False
        day, sender, text = parts
        if not 0<=(received-day).days<=2 or (chain and day>chain[-1][0]):
            return False
        sites = {op.normalized_address(m[0]) for line in text.splitlines()
                 for m in re.finditer(r'\b'+formats.STREET+r'\b',line,re.I)}
        if sites-{site} or op.OTHER_CUSTOMER.search(text):
            return False
        chain.append((day,sender,' '.join(text.split()),sites))
    # Two independent connected reports: the hardware failure requiring a
    # field visit and a matching service address with a damaged port.
    _, lead, fault, _ = chain[-2]
    _, tech, report, sites = chain[-1]
    if (lead==tech or sites!={site} or not _DAMAGE.search(fault) or not _REPAIR.search(fault)
            or not _PORT.search(report)):
        return False
    names = {a.get('name') for a in attachments if not a.get('isInline')}
    if any(assignments.FORM_IDS.search(text) for _,text in documents):
        return False
    if not any(name in names and name.lower().endswith('.pdf') and
               re.search(r'\bFT\d+\b[^\n]{0,120}FTTX_\w*OTE',text,re.I) for name,text in documents):
        return False
    printed = evidence.printed_identifiers(documents,address,{},attachments,allow_single_labeled_map=True)
    return (not any(printed.get(k) for k in ('pid','wo','crq_id'))
            and op.normalized_address(printed.get('address') or address)==site
            and (printed.get('city') or city).casefold()==city.casefold())
