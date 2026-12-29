"""Narrow secondary evidence for a verified direct assignment."""
import re
from datetime import datetime, timedelta

import graph_import as graph
import intake_assignment as assignments
import intake_order_evidence as orders

_SITE = re.compile(r'\b('+assignments._STREET+r")\b[ ,.]+([A-Za-z .'-]{2,35}?)[ ,]+(SC|NC)\b", re.I)
_STOP = re.compile(r'\b(?:closed|done|fixed|restored|resolved|completed?|billed|invoice|billing|'
                   r'just checking|update|follow[- ]?up|for awareness|duplicate|resend|'
                   r'previously|already|no longer|withdrawn|cancel\w*|disregard|stand down|'
                   r'back online|back up|handled|assigned|FYI|ignore|CRQ|INC\d+)\b', re.I)


def _same_day(header, received):
    stamp = re.search(r'(?im)^Sent:[ \t]*(?:[a-z]+,\s*)?([^\n]+)', header)
    if stamp:
        for fmt in ('%B %d, %Y %I:%M %p', '%B %d, %Y %H:%M', '%d %B %Y %H:%M:%S',
                    '%B %d, %Y %I:%M:%S %p', '%d %B %Y %H:%M'):
            try:
                sent = datetime.strptime(stamp[1].strip(), fmt)
            except ValueError:
                continue
            # Outlook quotes use local time or UTC. Never revive an old thread.
            return timedelta(minutes=-5) <= received-sent <= timedelta(hours=18)
    return False


def _chain(text, subject, received):
    import operations_intake as op
    parts = re.split(r'(?im)^[ \t]*From:[ \t]*', text)
    if not 2 <= len(parts) <= 9:
        return []
    chain = []
    for part in parts[1:]:
        title = re.search(r'(?im)^[ \t]*Subject:[ \t]*([^\n]+)\n', part)
        if (not title or not re.search(r'@(?:spectrum|charter)\.com(?![.\w-])',part.split('\n')[0],re.I)
                or op.subject_key(title[1]) != op.subject_key(subject)
                or not _same_day(part[:title.start()], received)):
            return []
        header = part[:title.start()]
        if not chain and not re.search(r'(?ims)^(?:To|Cc):.{0,4096}@graycliffent\.com(?![.\w-])', header):
            return []
        chain.append((header,part[title.end():].strip()))
    return chain


def _construction(m, files, note, received):
    import operations_intake as op
    match = re.fullmatch(r'(\d{7,12})\s+('+assignments._STREET+r')',m['subject'].strip(),re.I)
    if not match or not re.fullmatch(
            r'please stay in touch with [a-z .-]{2,45} (?:he|she|they) will let you know '
            r'(?:when|once) construction is complete[d]?[.!]?',note,re.I):
        return None
    docs = graph._candidate_document_texts(files)
    forms = [t for _, t in docs if assignments.FORM_IDS.search(t)]
    if len(forms)!=1 or not re.search(r'\bWork Order Date:\s*'+received.strftime('%m/%d/%Y')+r'\b',forms[0],re.I):
        return None
    # Normalize this precise future condition only for the form verifier.
    check = dict(m,body={'content':re.sub(r'completed?[.!]?$', 'ready', note,flags=re.I)})
    result = orders.issued_order(check,files,docs,'Standard')
    if (not result or result.get('pid') != match[1] or not result.get('wo')
            or op.normalized_address(match[2]) != op.normalized_address(result['address'])):
        return None
    result.update(_pending_order=True,_pending_reason='Awaiting construction completion and release.',
                  ntp_due='',body=graph._plain_text(m['body']['content']))
    return result



def _enclosure(body,subject,received,item):
    """A fresh lid request may cite an older coordination thread or a nearby job.

    Only a current instruction naming the same site as the subject can start
    a record. An older quote can corroborate the city, never authorize a visit.
    """
    import operations_intake as op
    heading=re.fullmatch('('+assignments._STREET+r')\s+splice\s+encl[a-z]{4,6}',op.subject_key(subject),re.I)
    if not heading or item.get('pid') or item.get('wo') or item.get('crq_id'):
        return None
    pieces=re.split(r'(?im)^From:\s*',body,maxsplit=2)
    latest=_chain('\nFrom: '+pieces[1],subject,received) if len(pieces)==3 else []
    if len(latest)!=1:
        return None
    top=' '.join(latest[0][1].split())
    if (not re.search(r'\bplease (?:have (?:the |a )?splicer )?(?:put|replace|secure)\b.{0,50}\blid\b.{0,48}\b(?:enclosure|fosc)\b',top,re.I)
            or _STOP.search(top) or not assignments.assignment_allowed(subject,top)
            or assignments.withheld_instruction(top)):
        return None
    sites=re.findall(r'\baddress\s*(?:is|:)\s*('+assignments._STREET+r')\b',top,re.I)
    if len(sites)!=1 or op.normalized_address(sites[0])!=op.normalized_address(heading[1]):
        return None
    matches={(s[2].strip().title(),s[3].upper()) for s in _SITE.finditer(pieces[2])
             if op.normalized_address(s[1])==op.normalized_address(heading[1])}
    if len(matches)!=1:
        return None
    city,state=matches.pop()
    market=orders._market(city,state)
    if (not market or item.get('market') and item['market']!=market
            or item.get('address') and op.normalized_address(item['address'])!=op.normalized_address(heading[1])):
        return None
    return dict(pid='',wo='',crq_id='',incident_id='',address=heading[1].title(),market=market,
                city=city,subject=subject,body=body,type='Standard',ntp_due='',verified_work_package=True,
                _pending_order=True,_pending_reason='Enclosure lid repair. Verify the prior visit before assigning.',
                _waiting_for='Confirm the lid has not already been secured and approve the visit.')


def recover(m, files, item):
    import intake_direct as direct
    import operations_intake as op
    if not (direct.authorized(m) and assignments.trusted(m) and direct.candidate(m)):
        return None
    if item and any(item.get(k) for k in ('_packets','_format_fallback','_review_target','wo','incident_id','crq_id')):
        return None
    raw = str((m.get('body') or {}).get('content') or '')
    if len(raw)>100000 or re.search(r'(?i)<blockquote\b|gmail_quote',raw):
        return None
    raw=re.sub(r'(?is)<(?:head|style)\b[^>]*>.*?</(?:head|style)>|<!--.*?-->', '', raw)
    raw=re.sub(r'(?i)\[cid:[^\]]{1,256}\]', '', raw)
    raw=raw.replace('\u200b','').replace('\u200c','').replace('\ufeff','')
    m=dict(m,body={'content':raw})
    subject = m['subject'].strip()
    note = ' '.join(assignments.cover_note(m).split())
    received = direct._time(m['receivedDateTime']).replace(tzinfo=None)
    if not re.match(r'^(?:\[EXTERNAL\]\s*)*Fw[d]?:',subject,re.I):
        return _construction(m,files,note,received)
    # Only a bare forward belongs here. A new message over a previous
    # request can redirect the crew or update a dispatch already in flight.
    preface = re.split(r'(?im)^[ \t]*(?:\. *(?:\||$)|get (?:\[)?outlook for|sent from my\b)',
                       assignments.current(m)[0],maxsplit=1)[0].strip(' .|*\r\n\t')
    if preface:
        # Outlook collapses the signature table into a name and job title.
        # Only a name matching the sender may start that signature.
        display=' '.join(str(m['from']['emailAddress'].get('name','')).split())
        normalized=' '.join(re.sub(r'[\W_]+',' ',preface).split())
        signer=' '.join(re.sub(r'[\W_]+',' ',display).split())
        if (not signer or not re.match(re.escape(signer)+r'\s*(?:manager project|field supervisor|project manager)\b',
                                       normalized,re.I)
                or _STOP.search(preface) or not assignments.assignment_allowed(subject,preface)
                or assignments.withheld_instruction(preface)):
            return None
    raw = re.sub(r'<([\w.+%-]+@[\w.-]+)>',r' \1 ',raw)
    text = graph._plain_text(re.sub(r'</(?:div|li|tr)>|<hr\b[^>]*>', '\n', raw,flags=re.I))
    body = text.replace('\r','').replace('\xa0',' ').replace('**','')
    body='\n'.join(line.strip() for line in body.splitlines() if line.strip())
    body=re.sub(r'(?im)^(From|Sent|To|Cc|Subject)\s*:\s*',r'\1: ',body)
    if re.search(r'\bsplice\s+encl[a-z]+$',subject,re.I):
        return _enclosure(body,subject,received,item or {})
    chain = _chain(body,subject,received)
    if not chain:
        return None
    request = '\n'.join(x[1] for x in chain)
    # A request to get a fault resolved describes future work.
    check = re.sub(r'\bto get this resolved\b','to fix this', note+'\n'+request,flags=re.I)
    if (_STOP.search(subject+'\n'+check) or not assignments.assignment_allowed(subject,check)
            or assignments.withheld_instruction(check)):
        return None
    head = ' '.join(chain[0][1].split())
    if re.search(r'\bpush light\b',subject,re.I):
        return _push(m,files,item,chain,received,body)
    if item and (item.get('pid') or item.get('type')!='Outage'):
        return None
    maintenance = (op.subject_key(subject)=='maintenance' and
                   re.search(r'\bplease have this corrected\b',head,re.I) and
                   re.search(r'\bno light\b.{0,80}\bavailable to resolve\b',request,re.I))
    instructions = ' '.join(x[1] for x in chain[:2])
    added = (re.match(r'Adding\b',head,re.I) and re.search(r'\bAdding Graycliff\b',instructions,re.I)
             and re.search(r'\b(?:engage the contractor|deploy a splitter|Comments:.{0,100}no light)\b',request,re.I))
    dispatch = re.search(r'\bGraycliff please send (?:a )?splicer\b',head,re.I)
    if not maintenance and not (re.search(r'\bno light\b',subject,re.I) and (dispatch or added)):
        return None
    sites = set()
    for line in (subject+'\n'+request).splitlines():
        line = line.strip(' *_.')
        hit = _SITE.search(line)
        if not hit or '|' in line:
            continue
        if (line==subject or re.match(r'^(?:Address|OLT location)\b',line,re.I)
                or (maintenance and hit.start()==0 and re.fullmatch(r' +\d{5}',line[hit.end():]))):
            sites.add((hit[1].title(),hit[2].title(),hit[3].upper()))
    if len(sites)!=1:
        return None
    address,city,state = sites.pop()
    market = orders._market(city,state)
    if not market or (item and any(item.get(k) and item[k].casefold()!=v.casefold()
                                   for k,v in [('address',address),('city',city),('market',market)])):
        return None
    return dict(pid='',wo='',address=address,city=city,market=market,type='Outage',subject=subject,
                body=text,crq_id='',incident_id='',ntp_due='',_body_dispatch=True,_incident_check_body=check)


def _push(m,files,item,chain,received,body):
    import operations_intake as op
    if (not item or len(chain)!=1 or not item.get('pid') or not item.get('address')
            or item.get('type')!='Standard' or item.get('ntp_due') or item.get('planned_date')):
        return None
    header,note = chain[0]
    match = re.fullmatch(r'push light\s*-\s*('+assignments._STREET+r')\s*-\s*PID:\s*(\d{7,12})',
                         op.subject_key(m['subject']),re.I)
    markets = set(re.findall(r'\bntp-(columbia|florence)@graycliffent\.com\b',header.casefold()))
    due = re.match(r'This is a push light with a TSD date of (\d{1,2}/\d{1,2}/\d{2})\.\s+'
                   r'Will send you NTP\b',' '.join(note.split()),re.I)
    if (not match or len(markets)!=1 or not due or match[2]!=item['pid']
            or match[1].casefold()!=item['address'].casefold() or item.get('city')
            or not any(re.search(r'splice matrix\.pdf$',f.get('name',''),re.I) for f in files)):
        return None
    try:
        day = datetime.strptime(due[1],'%m/%d/%y')
    except ValueError:
        return None
    if not 0 <= (day.date()-received.date()).days <= 30:
        return None
    market = markets.pop().title()
    if item.get('market') and item['market']!=market:
        return None
    return dict(item,market=market,verified_work_package=True,_pending_order=True,
                _pending_reason='Awaiting promised NTP and service city. TSD '+day.date().isoformat()+'.',
                ntp_due='',body=body)
