"""Register independently corroborated work that still needs an office release."""
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
import re
import subprocess
import sys

import graph_import as graph
import intake_assignment as assignments
import intake_evidence as evidence
import intake_formats as formats
from intake_order_evidence import _issued_sites, _market
from intake_pending_order import pending_order


def office_hold(values):
    """Check the persisted hold again before any separate automation releases it."""
    return (str(values.get('Status') or '').strip().casefold()=='on hold'
            and bool(values.get('Portal Intake Key'))
            and bool(values.get('Portal Hold Reason') or values.get('Portal Hold Waiting')))


def _project_notice(attachments, pid, address):
    """A utility project completion is corroboration only, never a work release."""
    import operations_intake as op
    notices = [a for a in attachments if not a.get('isInline') and
               str(a.get('name','')).lower().endswith('.eml')]
    if len(notices) != 1:
        return False
    decoded = graph.attachment_bytes(notices[0])
    if not decoded or len(decoded[2]) > 512000:
        return False
    try:
        mail = BytesParser(policy=policy.default).parsebytes(decoded[2])
        recipients = getaddresses(mail.get_all('to',[]) + mail.get_all('cc',[]))
        if not any(re.fullmatch(r'[^@\s]+@(?:charter|spectrum)\.com', a, re.I) for _,a in recipients):
            return False
        body = mail.get_body(preferencelist=('plain','html'))
        if body is None:
            return False
        text = ' '.join(graph._plain_text(body.get_content()).split())
        subject = ' '.join(str(mail.get('subject','')).split())
    except (ValueError, TypeError, LookupError, UnicodeError, RecursionError):
        return False
    if not re.search(r'\bCompany Name:\s*Spectrum Cable\b',text,re.I) or op.OTHER_CUSTOMER.search(text):
        return False
    pattern = r'\bCustomer Project Number:\s*('+formats.STREET+r')\s*-\s*(\d{7,12})\b'
    for source in (subject,text):
        pairs = {(op.normalized_address(m[1]),m[2]) for m in re.finditer(pattern,source,re.I)}
        if pairs != {(op.normalized_address(address),pid)}:
            return False
    return True


def _design_titles(attachment):
    decoded = graph.attachment_bytes(attachment)
    if not decoded or len(decoded[2]) > 8*1024*1024 or not decoded[2].startswith(b'%PDF-'):
        return []
    try:
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('intake_pdf_text.py')),
                                 '--design-labels'], input=decoded[2], capture_output=True, timeout=8, check=True)
        return result.stdout.decode('utf-8').splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return []


def _design_market(attachments, documents, pid, address, pending_pull):
    """Require title, design instance, serving node, house and street on the same plan."""
    import operations_intake as op
    plans = []
    before = False
    for a in attachments:
        if a.get('isInline'):
            continue
        name = a.get('name') or ''
        m = re.fullmatch(r'(\d{7,12})[ _-](AFTER|BEFORE)[ _-]FIBER(?:[ _-]\d+)?\.pdf',name,re.I)
        if not m:
            continue
        if m[1]!=pid:
            raise ValueError('The design files name different projects.')
        if m[2].lower()=='before':
            before = True
        else:
            plans.append(a)
    if not 1<=len(plans)<=3 or not (pending_pull or before):
        return ''
    number, street = address.split(' ',1)
    nodes = set()
    for plan in plans:
        texts = [t for name,t in documents if name==plan['name']]
        if len(texts)!=1:
            return ''
        text = texts[0]
        titles = {line for line in _design_titles(plan) if line.strip()}
        # Some generators flatten annotations into the page's text layer.
        titles.update(re.findall(r'(?<!\d)\d{7,12} (?:BEFORE|AFTER) (?:NODE *: *|NODE )?'
                                 r'\d[A-Z]\d{1,3}E (?:INSTANCE *: *|INSTANCE )?[A-Z]{3,8} '
                                 r'PAGE \d+ *(?:OF|/) *\d+\b', ' '.join(text.split()), re.I))
        if not titles:
            return ''
        for title in titles:
            spec = re.fullmatch(r'(\d{7,12}) AFTER (?:NODE *: *|NODE )?(\d[A-Z]\d{1,3}E) '
                                r'(?:INSTANCE *: *|INSTANCE )?TWSC PAGE \d+ *(?:OF|/) *\d+',title,re.I)
            if not spec or spec[1] != pid:
                raise ValueError('The design title and requested fiber project disagree.')
            node = spec[2].upper()
            nodes.add(node)
            if not re.search(r'\b'+re.escape(node)+r'_(?:SE|FT)_\d+\b', text, re.I):
                return ''
        lines = [s.strip() for s in text.splitlines() if s.strip()]
        def match_road(j, line):
            labels = lines[max(0,j-24):j]
            prefix = re.match(r'^(?:(?:\d{1,6})\s+)+',line)
            if prefix:
                labels = labels+[prefix[0].strip()]
                line = line[prefix.end():]
            return (op.normalized_address(line)==op.normalized_address(street) and
                    any(re.fullmatch(r'\d{1,6}(?:\s+\d{1,6})*',n) and number in n.split() for n in labels))
        if not any(match_road(j,line) for j,line in enumerate(lines)):
            return ''
    # This verified serving area spans multiple towns. It determines an office
    # board only. Never manufacture the city or release a crew from a node code.
    if len(nodes)==1 and re.fullmatch(r'1O\d{2}E',next(iter(nodes))):
        return 'Columbia'
    return ''


def held_packet(message, attachments, documents):
    import operations_intake as op
    subject = str(message.get('subject') or '').strip()
    if not assignments.trusted(message) or not assignments.job_mailbox(message):
        return None
    body = graph._plain_text((message.get('body') or {}).get('content',''))
    category = op.category_for_message(subject,body)
    if category != 'Standard' or op.current_graycliff_assignment_type(message,subject):
        return None
    candidate = pending_order(message, attachments, documents, category)
    if candidate:
        return candidate
    title = re.fullmatch(r'(\d{7,12})\s+('+formats.STREET+r')\.?',subject,re.I)
    if not title:
        return None
    pid, address = title.groups()
    note = ' '.join(assignments.cover_note(message).split())
    pending_pull = bool(re.fullmatch(r'(?:First Digital[, ]+)?I (?:sent an email )?request(?:ed|ing) '
                                    r'(?:information|details) on where to pull the fibers? from[.]?',note,re.I))
    if note and not pending_pull:
        return None
    if not assignments.assignment_allowed(subject,note):
        return None
    forms = [(name,text) for name,text in documents if assignments.FORM_IDS.search(text)]
    city = wo = ''
    if forms:
        if len(forms)!=1 or not re.search(r'(?im)^Vendor Name:\s*(?!\s*Graycliff\b)\w',forms[0][1]):
            return None
        if not op.spectrum_branded_order(message,attachments,documents,other_vendor=True):
            return None
        sites = set(_issued_sites(forms[0][1]))
        if len(sites)!=1:
            return None
        street, city, state = sites.pop()
        if (op.normalized_address(street)!=op.normalized_address(address)
                or not _project_notice(attachments,pid,street)):
            raise ValueError('Confirm the named vendor and the matching utility project before starting work.')
        address = street
        wo = assignments.FORM_IDS.search(forms[0][1])[2]
        market = _market(city,state)
        reason = 'The issued order names a different vendor.'
        waiting = 'Confirm that Graycliff has assigned this work to First Digital before release.'
    else:
        market = _design_market(attachments,documents,pid,address,pending_pull)
        reason = 'The fiber design does not confirm the service city.'
        waiting = ('Confirm the service city and fiber pull location before release.' if pending_pull
                   else 'Confirm the service city and work release with the coordinator.')
    if not market:
        return None
    authority = {'pid':pid}
    if wo:
        authority['wo']=wo
    printed = evidence.printed_identifiers(documents,address,authority,attachments)
    if (any(printed.get(k) and printed[k]!=authority.get(k) for k in ('pid','wo','crq_id'))
            or op.normalized_address(printed.get('address') or address)!=op.normalized_address(address)
            or (printed.get('city') and printed['city'].casefold()!=city.casefold())):
        raise ValueError('The pending assignment disagrees with the printed evidence.')
    return dict(pid=pid,wo=wo,address=address,city=city,market=market,type='Standard',ntp_due='',
                subject=subject,body=body,crq_id='',incident_id='',printed_identifiers=authority,
                verified_work_package=True,_pending_order=True,_pending_reason=reason,_waiting_for=waiting)
