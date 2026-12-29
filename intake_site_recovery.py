"""Recover only a missing city for a current repeat outage from its attached field report."""
import re
import hashlib
from datetime import datetime, timedelta
from urllib.parse import quote

import graph_import as graph
import intake_assignment as assignments
import intake_evidence as evidence
import intake_formats as formats
import intake_outage_evidence as outage


_ITEM = '#microsoft.graph.itemAttachment'
_REPEAT = re.compile(r'\b(?:same (?:service )?(?:address|location|site) (?:as|from)|'
                     r'repeat (?:no[ -]light|trouble|outage) at (?:this|the same) address)\b', re.I)
_LIMIT = 512 * 1024


def _dispatch(message):
    """The current request supplies the house, street and node. Never borrow these."""
    import operations_intake as op
    subject = str(message.get('subject') or '').strip()
    if (not assignments.trusted(message) or not assignments.job_mailbox(message)
            or not re.match(r'^(?:\[EXTERNAL\]\s*)*(?:FW|FWD):',subject,re.I)):
        return None
    match = re.fullmatch(r'(?:no|low)[ -]light[ :-]+('+outage._STREET+r')[ ,:-]+(?:node[ :#-]*)?'
                         r'(\d[A-Z]\d{1,3}E)',op.subject_key(subject),re.I)
    if not match:
        return None
    parts = outage._parts(message,subject,False)
    if not parts:
        return None
    body, envelope, _, requests, untrimmed, _ = parts
    instructions = ' '.join(requests[0].split())
    if not (outage._ACTION.search(instructions) and _REPEAT.search(instructions)):
        return None
    checked, _ = outage._current_request(' '.join(untrimmed[0].split()),[])
    current = assignments.cover_note(message)+' '+instructions
    if (op.OTHER_CUSTOMER.search(body) or not assignments.assignment_allowed(subject,envelope+' '+checked)
            or outage._HOLD.search(current) or re.search(r'\bif\b',current,re.I)
            or outage._PID.search(current) or formats.crq_id(current)
            or any(not assignments.assignment_allowed('',re.sub(r'\bget the customer back online\b','',r,flags=re.I))
                   for r in untrimmed[1:])):
        return None
    # A location already supplied (or corrected) by the latest dispatch
    # belongs to the normal address/conflict checks, not this recovery.
    if re.search(r'(?<![\w/])'+outage._STREET+r'\b',current,re.I):
        return None
    node = match[2].upper()
    if {n.upper() for n in formats.NODE.findall(current)} - {node}:
        return None
    address = re.search(re.escape(match[1]),' '.join(subject.split()),re.I)[0]
    street = op.normalized_address(address)
    if street.startswith(('170pontiac','3914wesley','3998claussen','3235scashua','3347plattsprings')):
        return None
    for report in requests[1:]:
        for site in re.finditer(r'\b(?:service |job )?address\s*[:=-]\s*('+outage._STREET+r')\b',report,re.I):
            if op.normalized_address(site[1])!=street:
                return None
    return address,node,body,checked


def _attachment(attachments):
    items = [a for a in attachments if a.get('@odata.type')==_ITEM and not a.get('isInline')]
    if len(items)!=1:
        return None
    file = items[0]
    size = file.get('size')
    if (isinstance(size,int) and 0<size<=_LIMIT and file.get('id')
            and str(file.get('contentType') or '').split(';',1)[0].strip().lower() in ('','message/rfc822')):
        return file
    return None


def hydrate(token, message, attachments):
    """Read a single bounded item in the configured jobs mailbox. Do not follow links."""
    file = _attachment(attachments)
    if (not file or file.get('item') or not message.get('id') or not _dispatch(message)):
        return attachments
    mailbox, mid, aid = (quote(str(v),safe='') for v in (graph.mailbox(),message['id'],file['id']))
    url = f'{graph.GRAPH_ROOT}/users/{mailbox}/messages/{mid}/attachments/{aid}'
    data = graph._request('GET',url+'?$expand=microsoft.graph.itemattachment/item',token=token)
    if (not isinstance(data,dict) or data.get('id')!=file['id'] or data.get('@odata.type')!=_ITEM
            or data.get('isInline') or data.get('size',file['size'])!=file['size']
            or not isinstance(data.get('item'),dict)):
        raise graph.GraphImportError('The attached outage email could not be confirmed.')
    return [dict(a,item=data['item']) if a is file else a for a in attachments]


def _history(item, message, address, node):
    """Match a Spectrum account and full service address. Ignore historical identifiers."""
    import operations_intake as op
    if not isinstance(item,dict) or item.get('@odata.type')!='#microsoft.graph.message' or item.get('isDraft'):
        return None
    def sender(field):
        return str(((item.get(field) or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
    if (not re.fullmatch(r'[^@\s]+@(?:spectrum|charter|graycliffent|firstdigitalsc)\.com',sender('from'))
            or sender('sender') not in ('',sender('from'))):
        return None
    try:
        def stamp(value):
            return datetime.fromisoformat(str(value).replace('Z','+00:00'))
        elapsed = stamp(message['receivedDateTime']) - stamp(item.get('sentDateTime') or item.get('receivedDateTime'))
    except (KeyError,ValueError,TypeError):
        return None
    if not timedelta(0)<elapsed<=timedelta(days=365):
        return None
    text = str((item.get('body') or {}).get('content') or '')
    if len(text)>_LIMIT or op.OTHER_CUSTOMER.search(text):
        return None
    text = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>',r' \1 ',text,flags=re.I)
    text = graph._plain_text(re.sub(r'</(?:div|li|td|tr)>','\n',text,flags=re.I)).replace('\xa0',' ')
    text = formats.incident_text(text.replace('\r','').replace('**',''))
    if {n.upper() for n in formats.NODE.findall(text)} - {node}:
        return None
    if not re.search(r'\b(?:no|low)[ -]light\b',text,re.I):
        return None
    sites, locations, reporters = set(), set(), set()
    blocks = re.split(r'(?im)^[ \t]*From:[ \t]*',text)
    for index,block in enumerate(blocks):
        source = re.split(r'(?im)^[ \t]*(?:Sent|Date|To|Cc|Subject):',block,maxsplit=1)[0] if index else sender('from')
        addresses = set(re.findall(r'[\w.+-]+@[\w.-]+\w',source.lower()))
        spectrum = len(addresses)==1 and next(iter(addresses)).endswith(('@charter.com','@spectrum.com'))
        for labeled in re.finditer(r'\b(?:address|location)\s*[:=-]\s*('+outage._STREET+r')\b',block,re.I):
            if op.normalized_address(labeled[1])!=op.normalized_address(address):
                return None
        for site in outage._SITE.finditer(block):
            if (op.normalized_address(site['address'])!=op.normalized_address(address)
                    or str(site['state'] or '').upper()!='SC' or not site['zip']):
                return None
            locations.add((site['city'].title(),site['zip']))
            account = re.search(r'(?<!\d)(\d{12,20})\s+(?:address\s*:\s*)?$',block[max(0,site.start()-130):site.start()],re.I)
            if spectrum and account:
                sites.add((account[1],site['city'].title(),site['zip']))
                reporters.update(addresses)
    if sender('from').endswith('@firstdigitalsc.com') and len(reporters)<2:
        return None
    if len(sites)==1 and len(locations)==1:
        return next(iter(sites))[1]
    return None


def recover_outage(message, attachments, documents):
    """Keep the new outage on its own thread, independent of the prior repair."""
    import operations_intake as op
    file = _attachment(attachments)
    if not file or not file.get('item'):
        return None
    request = _dispatch(message)
    if not request or any(assignments.FORM_IDS.search(text) for _,text in documents):
        return None
    address,node,body,checked = request
    city = _history(file['item'],message,address,node)
    if not city or not assignments.market(city):
        return None
    printed = evidence.printed_identifiers(documents,address,{},attachments,allow_single_labeled_map=True)
    if (op.normalized_address(printed.get('address',address))!=op.normalized_address(address)
            or printed.get('city',city).casefold()!=city.casefold() or printed.get('crq_id')):
        raise ValueError('The repeat dispatch conflicts with the current job map.')
    source = message.get('internetMessageId') or message.get('id')
    return dict(subject=message['subject'],body=body,address=address,city=city,market=assignments.market(city),
                _repeat_source=hashlib.sha256(str(source).encode()).hexdigest() if source else '',
                pid=printed.get('pid',''),wo=printed.get('wo',''),printed_identifiers=printed,
                type='Outage',ntp_due='',crq_id='',incident_id='',_body_dispatch=True,
                _incident_check_body=formats.without_future_conditions(checked))
