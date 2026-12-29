"""Current Spectrum outage requests relayed to the Graycliff job mailbox."""
import re
import graph_import as graph
import intake_assignment as assignments
import intake_evidence as evidence
import intake_formats as formats

_ISSUE = re.compile(r'\b(?:(?:no|low)[ -]+light|no MSTs?|missing (?:the )?MST|'
                    r'no fiber or FTP installed|main line cut|cut fiber|fiber (?:and coax )?cut|'
                    r'maintenance issues|refer to maintenance and construction|'
                    r'business ticket(?= \[EGT-\d{6,12}\])|request map location \d{12,20})\b', re.I)
_ACTION = re.compile(r'\b(?:please|can (?:we|you)|could you)\s+'
                     r'(?:(?:get|engage|dispatch|roll|send|have)\s+(?:out\s+)?'
                     r'(?:(?:a|the|your)\s+)?(?:fiber\s+)?(?:crews?|splicers?)\b|'
                     r'investigate this no light\b)', re.I)
_HOLD = re.compile(r"\b(?:if (?:approved|needed|necessary)|should we|whether|may need to|do not|"
                   r"don['\u2019]t(?! often get email)|never|pending (?:authorization|approval)|"
                   r"(?:waiting (?:on|for)|awaiting) (?:the )?(?:approval|go[ -]?ahead)|"
                   r"not (?:yet )?approved|hold(?: off)?|stand ?by|duplicate|closed|"
                   r"(?:job|work|repair) (?:has been |is |was )?(?:finished|done|fixed)|"
                   r"has fixed (?:it|this)|dispatched and done|all good here|"
                   r"(?:service|customer|node) (?:is |was )?(?:already |now )?(?:up|online)"
                   r"(?! (?:via|using) (?:a )?(?:splitter|temp(?:orary)?)))\b",re.I)
_PID = re.compile(r'\b(?:PID|PRISM|P(?=\s*#))(?:\s+(?:ID|for billing))?[\s|:#=-]*(\d{7,12})\b', re.I)
_SIG = re.compile(r'(?im)^[ \t]*(?:(?:best |kind )?regards\b|thanks\b|thank you\b|'
                  r'[A-Z][A-Z .\x27-]{1,55},\s*Construction Coordinator(?:[ \t]+(?:II?I?|IV))?[ \t]*(?:$|[+(]?\d{3})|'
                  r'respectfully\b|get outlook for|sent from my|important:|(?:office|mobile|fax|phone|signature)'
                  r'(?: address)?\s*:|(?:[^\n|]{1,75})\|\s*(?:construction|manager|supervisor|field|'
                  r'engineer|maintenance|coordinator)\b|the contents of this e-mail|(?:\*\s*){3}|on .+ wrote:|>)')
# A street alone cannot supply a city from a neighboring signature. Keep the
# zip when present so inconsistent field reports stay in office review.
_STREET = r'(?:\d{1,6} State Highway \d{1,4}[A-Z]?(?: [NSEW])?|'+assignments._STREET.replace(
    r'\d{1,6}', r'\d{1,6}(?: 1/2)?').replace(']+?', ']{1,85}?')+')'
_CITY = '(?:'+assignments._CITY+'|Gibson|Bamberg|Ridgeway)'
_SITE = re.compile(r'(?<![\w/])(?P<address>'+_STREET+r'\b'
                   r'(?:[ ,]+(?:'+assignments._UNIT+r'(?: (?:SB|NB|EB|WB))?|[A-Z]\b))?)'
                   r'\.?[ ,]+(?:in )?(?P<city>'+_CITY+r')\b'
                   r'(?:[ ,]+(?P<state>SC|NC)\b)?(?:[ ,]+(?P<zip>\d{5})\b)?', re.I)
_CROSSING = re.compile(r'\b(?:rolling|roll|send (?:a )?splicer)\s+(?:towards?|to)\s+'
                       r'(?P<address>[A-Za-z .-]{2,45} (?:Dr|Rd|St|Way|Ln|Drive|Road|Street) '
                       r'(?:and|&) [A-Za-z .-]{2,45} (?:Dr|Rd|St|Way|Ln|Drive|Road|Street))'
                       r' in (?P<city>'+assignments._CITY+r')\b', re.I)


def _parts(message, subject, internal):
    """Read only sequential Spectrum forwards with the same (possibly wrapped) subject."""
    import operations_intake as op
    raw = str((message.get('body') or {}).get('content') or '')
    if len(raw) > 200000 or re.search(r'(?i)<blockquote\b|<div\b[^>]*\bclass="gmail_quote\b',raw):
        return
    # Some connector copies wrap even plain mailbox names and PRISM labels in links.
    raw = re.sub(r'\[([^\]]{1,140})\]\((?:mailto:|https://prism\.charter\.com/)[^)]{1,500}\)',r'\1',raw,flags=re.I)
    raw = re.sub(r'(?<=-)\s*\n\s*(?=[A-Z]+@charter\.com>)', '', raw,flags=re.I)
    raw = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>', r' \1 ', raw, flags=re.I)
    raw = re.sub(r'</(?:td|th)>',' ',raw,flags=re.I)
    raw = re.sub(r'</(?:div|li|tr)>|<hr\b[^>]*>', '\n', raw, flags=re.I)
    text = graph._plain_text(raw).replace('\r','').replace('\xa0',' ').replace('**','')
    blocks = re.split(r'(?im)^[ \t]*From:[ \t]*', text)
    if len(blocks)<2 or len(blocks)>40:
        return
    key = op.subject_key(subject)
    origin = message['from']['emailAddress']['address'].strip()
    envelope, handoff = blocks[0], ''
    # Only a transparent internal relay may interpose a single Graycliff
    # assignment. Each forward must be addressed to its actual forwarder.
    if internal and re.search(r'\w',envelope):
        return
    requests, untrimmed = [], []
    for index, block in enumerate(blocks[1:]):
        parts = re.split(r'(?im)^[ \t]*Subject:[ \t]*',block,maxsplit=1)
        if len(parts)!=2:
            break
        header, content = parts
        sender = re.split(r'(?im)^[ \t]*(?:Sent|Date|To|Cc):',header, maxsplit=1)[0]
        sources = set(re.findall(r'[\w.+-]+@[\w.-]+\w',sender.lower()))
        relay = internal and index==0
        domains = ('@graycliffent.com',) if relay else ('@spectrum.com','@charter.com')
        if len(sources)!=1 or not next(iter(sources)).endswith(domains):
            break
        if not requests:
            recipients = re.split(r'(?im)^[ \t]*(?:To|Cc):',header,maxsplit=1)
            if len(recipients)!=2 or not re.search(r'(?<![\w.+-])'+re.escape(origin)+r'(?![.\w-])',recipients[1],re.I):
                return
            routing = re.sub(r'(?<=-)\s+', '',recipients[1])
        title = ''
        for _ in range(6):
            line, _, content = content.partition('\n')
            title += ' '+line
            if op.subject_key(title)==key:
                break
        else:
            break
        if relay:
            origin = next(iter(sources))
            handoff = _SIG.split(content,1)[0].strip()
            envelope += '\n'+content
            continue
        requests.append(_SIG.split(content,1)[0].strip())
        untrimmed.append(content)
    if requests:
        return text, envelope, routing, requests, untrimmed, handoff


def _site_key(match):
    import operations_intake as op
    return op.normalized_address(match['address']),match['city'].casefold()


def _current_request(value, attachments):
    """Do not attach a previous build's PID to a fresh fault at that site."""
    value = re.sub(r'\bneed to get this resolved\b','need to fix this',value,flags=re.I)
    # Flattened Outlook tables can turn a zero-dollar amount and the next
    # column heading into a fictional street. Preserve the actual field value.
    if re.search(r'\bSurvey Info\b',value,re.I):
        value = re.sub(r'\bTotal Project Cost:\s*\$?0(?:\.00)?\s+Cross Street:',
                       '| Cross Street:',value,flags=re.I)
    prior = re.search(r'\bhad a project,\s*PID (\d{7,12}),\s*for (.+?) that was completed on '
                      r'\d{1,2}/\d{1,2}/\d{2,4}\b', value, re.I)
    if (prior and _SITE.fullmatch(prior[2]) and re.search(r'\bplease investigate this no light\b',value,re.I)
            and re.search(r'\bresolve this\b',value[prior.end():],re.I)
            and any(re.search(r'(?<!\d)'+prior[1]+r'(?!\d)',str(f.get('name',''))) and
                    re.search(r'as[ _-]?built',str(f.get('name','')),re.I) for f in attachments)):
        return value[:prior.start()]+prior[2]+value[prior.end():], True
    return value, False


def _map_street(site, subject, node, documents):
    """A suffix correction requires the current request and its actual node map."""
    import operations_intake as op
    house, street = site['address'].split(' ',1)
    stem = re.sub(r'\s+(?:dr|rd|drive|road)$','',street,flags=re.I)
    if not node or not re.fullmatch(re.escape(house+' '+stem)+r' (?:dr|rd|drive|road)',subject,re.I):
        return False
    for name, text in documents:
        if not re.search(r'\b(?:FWM|Map)\b',name,re.I) or not re.search(r'\b'+node+r'(?:_A)?\b',text,re.I):
            continue
        lines = {op.normalized_address(line) for line in text.splitlines()}
        if house in lines and op.normalized_address(street) in lines:
            return True
    return False


def forwarded_outage(message, attachments, documents):
    """Verify a new crew request before legacy parsing can select an office address."""
    import operations_intake as op
    subject = str(message.get('subject') or '').strip()
    origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
    sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
    internal = bool(sender==origin and re.fullmatch(r'[^@\s]+@firstdigitalsc\.com',origin))
    if (not (assignments.trusted(message) or internal) or not assignments.job_mailbox(message)
            or not re.match(r'^(?:\[EXTERNAL\]\s*)*(?:FW|FWD):',subject,re.I)
            or not _ISSUE.search(subject) or formats.crq_id(subject) or formats.PUSH.search(subject)
            or graph.parse_recognized_ntp(message) or any(assignments.FORM_IDS.search(t) for _,t in documents)):
        return None
    parts = _parts(message,subject,internal)
    if not parts:
        return None
    body, envelope, routing, requests, untrimmed, handoff = parts
    direct = ' '.join((handoff if internal else assignments.current(message)[0]).split())
    # Outlook's HTML version of the coordinator signature can omit the
    # separator that appears in a text copy. Its office is never a second site.
    direct = re.split(r'\bGraycliff\s+Enterprises?\s+Solutions\b|\bCommunications\s*&\s*Broadband\s+Services\b',
                      direct, maxsplit=1, flags=re.I)[0].strip()
    if internal and not re.search(r'\b(?:please roll|need a splicer|another no light)\b',direct,re.I):
        return None
    first, prior = _current_request(' '.join(requests[0].split()),attachments)
    later = [' '.join(r.split()) for r in requests[1:]]
    current = ' '.join((direct,first))
    nodes = {n.upper() for n in formats.NODE.findall(subject)}
    nodes.update(re.findall(r'\b\d[A-Z]\d{1,3}(?=\s+HFC NODE\b)',subject.upper()))
    node = next(iter(nodes),'')
    maintenance = re.search(r'\b(?:no|low)[ -]+light\b',subject+' '+current,re.I)
    # The coordinator may add the contractor to the immediately preceding
    # crew request. Require its matching ticket, typed destination and city.
    survey = (len(later)>0 and re.search(r'\bmain line cut\b',subject,re.I)
              and re.fullmatch(r'\\?\+\s*[\w .-]{2,70}',first)
              and re.search(r'\bcan we get crews headed this way\b',later[0],re.I)
              and re.search(r'\bPlant Maintenance\b',later[0],re.I))
    if survey:
        current += ' '+later[0].split('Construction Type:')[0]
    cut = (re.search(r'\bcut fiber\b',subject,re.I) and re.search(r'\bpoint of contact\b',direct,re.I)
           and re.search(r'\bfiber and coax cut\b',first,re.I) and later and re.search(r'\bcut fiber\b',later[0],re.I))
    mst = (re.search(r'\bno MSTs?\b',subject,re.I) and re.search(r'\bsending this one over to you\b',first,re.I)
           and re.search(r'\bmissing the MST\b',first,re.I) and re.search(r'\bupdate once complete',first,re.I))
    ticket = (re.search(r'\bbusiness ticket \[EGT-\d{6,12}\]',subject,re.I)
              and re.search(r'\bneed a splicer\b',direct,re.I)
              and re.search(r'\bplease send splice and underground crew to repair\b',first,re.I))
    damaged_mst = (_ACTION.search(direct) and re.search(r'\bMST cut at\b',first,re.I))
    requested = (_ACTION.search(first) or survey or cut or mst or ticket or damaged_mst or
                 (maintenance and node and re.search(r'\bplease see the attached and below\b',first,re.I)
                  and re.search(r'\bprovide updates\b',first,re.I) and later
                  and re.search(r'\bengage a splicer now\b',later[0],re.I)) or
                 (maintenance and node and _PID.search(first) and
                  re.search(r'\b(?:please give eta and pictures|here is the print and splice matrix)\b',first,re.I)))
    if not requested:
        return None
    all_first, _ = _current_request(' '.join(untrimmed[0].split()),attachments)
    action = _ACTION.search(first)
    if (not assignments.assignment_allowed(subject, envelope+'\n'+all_first)
            or any(not assignments.assignment_allowed('',re.sub(r'\bget the customer back online\b','',r,flags=re.I))
                   for r in untrimmed[1:])
            or _HOLD.search(subject+' '+current)
            or action and re.search(r'\bif\b[^.!\n]{0,100}$', first[:action.start()],re.I)):
        raise ValueError(op.LIGHT_RESOLUTION_HOLD)
    if len(nodes | {n.upper() for n in formats.NODE.findall(current)})>1:
        raise ValueError('The outage dispatch has multiple nodes.')
    # Older field reports only supply an address when they independently name
    # the same node, an account, and an explicit address field.
    fields = []
    pids = set(_PID.findall(subject+' '+current))
    accounts = set()
    for report in later:
        matches = list(re.finditer(r'\b(?:address|adress)\s*:\s*',report,re.I))
        report_nodes = {n.upper() for n in formats.NODE.findall(report)}
        if not matches or not node:
            continue
        if report_nodes and report_nodes!={node}:
            raise ValueError('The outage report has a conflicting node.')
        if not report_nodes:
            continue
        numbers = re.findall(r'\b(?:acct|account)(?: number)?[ #:=]+(\d{8,22})\b',report,re.I)
        if not numbers:
            continue
        for label in matches:
            site = _SITE.match(report,label.end())
            if not site or not site['state'] or not site['zip']:
                continue
            accounts.update(numbers)
            fields.append(site)
            pids.update(re.findall(r'\bper PID (\d{7,12}),? address is immediately serviceable\b',report,re.I))
    subject_sites = list(_SITE.finditer(subject))
    current_sites = list(_SITE.finditer(current))
    sites = subject_sites+current_sites
    if cut:
        sites.extend(_SITE.finditer(later[0]))
    if (len(pids)>1 or len(accounts)>1 or len({_site_key(s) for s in sites+fields})>1
            or len({s['zip'] for s in sites+fields if s['zip']})>1):
        raise ValueError('The outage dispatch has conflicting service locations or project IDs.')
    if not sites and not fields:
        crossings = list(_CROSSING.finditer(current))
        if len(crossings)!=1 or not re.search(r'\bHFC Node\b',subject,re.I) or not node:
            return None
        if any(re.search(r'(?<![\w/])'+_STREET+r'\b',text,re.I) for text in (subject,current)):
            raise ValueError('The node dispatch has a competing service location.')
        address, city = crossings[0]['address'],crossings[0]['city'].title()
        if not internal and not direct:
            from intake_node_site import reported_crossing
            address = reported_crossing(message, attachments, documents, node, current, later, address, city)
    else:
        site = (sites or fields)[0]
        address, city = site['address'],site['city'].title()
        if any(s['state'] and s['state'].upper()!=('NC' if city=='Gibson' else 'SC') for s in sites+fields):
            raise ValueError('The outage dispatch has conflicting service states.')
        if city=='Gibson' and not (site['state'] and site['zip'] and re.search(r'\bDL-FLORENCE-CONSTRUCTION@charter\.com\b',routing,re.I)):
            return None
        if survey and not (re.search(r'\bAddress:\s*\|?\s*'+re.escape(address)+r'\b',later[0],re.I)
                           and re.search(r'\bCity/State/Zip:\s*\|?\s*'+re.escape(city)+r',? SC\b',later[0],re.I) and pids):
            return None
        if not (subject_sites or fields or prior or mst or damaged_mst or any(
                re.search(r'\b(?:to|at|address[ :=-]*)\s*$',current[:s.start()],re.I) for s in current_sites)):
            return None
        if not any(s['state'] for s in sites+fields) and not (subject_sites and current_sites or prior):
            return None
        for text in (subject,current):
            for road in re.finditer(r'(?<![\w/])'+_STREET+r'\b',text,re.I):
                if op.normalized_address(address).startswith(op.normalized_address(road[0])):
                    continue
                if text==subject and mst and _map_street(site,road[0],node,documents):
                    continue
                raise ValueError('The outage dispatch names more than one destination.')
    if not (maintenance or survey or cut or mst or ticket or damaged_mst or re.search(r'\bFTP has been removed\b',first,re.I)
            or (pids and any(re.search(r'\b(?:low|no) light\b',r,re.I) for r in later))):
        return None
    pid = next(iter(pids),'')
    if op.normalized_address(address).startswith(('170pontiac','3914wesley','3998claussen','3235scashua','3347plattsprings')):
        raise ValueError('The outage location may be a signature address. Check the service destination.')
    printed = evidence.printed_identifiers(documents,address,{'pid':pid},attachments)
    if ((printed.get('address') and op.normalized_address(printed['address'])!=op.normalized_address(address))
            or (printed.get('city') and printed['city'].casefold()!=city.casefold())):
        raise ValueError('The outage dispatch conflicts with the attached job location.')
    area = {'Gibson':'Florence','Ridgeway':'Columbia','Bamberg':'Columbia'}.get(city) or assignments.market(city)
    if not area:
        return None
    if not internal and op.light_forward_subject(subject) and pid and first == ' '.join(untrimmed[0].split()):
        verified = op.forwarded_pid_light_dispatch(message, attachments, documents)
        if verified:
            return verified
    return dict(address=printed.get('address',address),city=city,market=area,
                subject=subject,body=body,pid=printed.get('pid',pid),wo=printed.get('wo',''),
                printed_identifiers=printed,crq_id=printed.get('crq_id',''),incident_id=formats.incident_id(subject),
                type='CRQ' if printed.get('crq_id') else 'Outage',ntp_due='',_body_dispatch=True,
                _defer_on_call=internal,
                _incident_check_body=formats.without_future_conditions(first))
