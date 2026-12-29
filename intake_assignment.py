"""Independent job evidence for the intake mailbox, even under unfamiliar subjects."""
import re
from datetime import datetime
import graph_import as graph
import intake_formats as formats
import intake_evidence as evidence


def trusted(message):
    def address(key):
        return str(((message.get(key) or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
    return bool(re.fullmatch(r'[^@\s]+@graycliffent\.com', address('from'))
                and address('sender') in ('', address('from')))


def job_mailbox(message):
    return any(str((r.get('emailAddress') or {}).get('address', '')).casefold() == 'graycliffjobs@firstdigitalsc.com'
               for field in ('toRecipients', 'ccRecipients') for r in (message.get(field) or []))


def current(message):
    text = str((message.get('body') or {}).get('content') or '')
    if len(text) > 300000:
        return '', ''
    text = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>', r' \1 ', text, flags=re.I)
    text = re.sub(r'</(?:div|li|tr)>|<(?:hr|blockquote)\b[^>]*>', '\n', text, flags=re.I)
    text = graph._plain_text(text).replace('\xa0', ' ').replace('\r','').replace('**','')
    blocks = re.split(r'(?im)^[ \t]*From[ \t]*:[ \t]*', text, maxsplit=2)
    def trim(value):
        return re.split(r'(?im)^[ \t]*(?:regards\b|respectfully\b|thanks\b|thank you\b|important:|'
                        r'get outlook for|on .+ wrote:|>|-{3,}|_{5,}|(?:office|mobile|phone)\s*:)', value, maxsplit=1)[0].strip()
    direct = trim(blocks[0])
    if not re.match(r'^(?:\[EXTERNAL\]\s*)*(?:FW|FWD):', message['subject'].strip(), re.I) or len(blocks)<2:
        return direct, ''
    header, _, content = blocks[1].partition('\n')
    if not re.search(r'@(?:spectrum|charter)\.com(?![.\w-])', header, re.I):
        return direct, ''
    title = re.search(r'(?im)^[ \t]*Subject:\s*([^\n]+)\n', content)
    if not title or not re.search(r'@graycliffent\.com(?![.\w-])',content[:title.start()],re.I):
        return direct,''
    return direct, trim(content[title.end():].lstrip())


def market(city):
    # Directional town names only count when extracted from a city field.
    if city.casefold() == 'north':
        return 'Columbia'
    return formats.EXTRA_CITIES.get(city.casefold()) or graph._market_for(city, '')


def assignment_allowed(subject, text):
    import operations_intake as op
    sample = subject+'\n'+text
    return not (op.BODY_DISPATCH_STOP.search(sample)
                or formats.resolved_incident(text, ignore_future_conditions=True)
                or re.search(r"\b(?:fyi|for (?:your )?(?:information|reference)|cancel\w*|declined|"
                             r"closeout|already done|do not (?:run|start|work)|no action|automatic reply|"
                             r"invoice|billing recap|estimate request|quote request|hold this|on hold)\b", sample,re.I))


def work_order(message, attachments, documents, supplied, supplied_site, kind):
    """Verify the actual form columns, not a street or a city elsewhere on a plan."""
    import operations_intake as op
    if not trusted(message) or kind != 'Standard' or not documents:
        return None
    subject = message['subject']
    instructions, _ = current(message)
    if not assignment_allowed(subject, instructions):
        return None
    ids = {m.groups() for _,text in documents for m in op.SPECTRUM_FORM_IDS.finditer(text)}
    if len(ids) != 1:
        return None
    pid, wo = next(iter(ids))
    forms = [(name,text) for name,text in documents if op.SPECTRUM_FORM_IDS.search(text)]
    found = set()
    for _, text in forms:
        if not all(re.search(pattern,text,re.I|re.M) for pattern in (
                r'^[ \t]*WORK ORDER[ \t]*$',r'\bVendor Name:\s*Graycliff Enterprise\b',
                r'\bIssued By:',r'\bWork Order Details\s*:',r'\bEst\.?\s*Completion\s*:')):
            continue
        lines = text.splitlines()
        for i,line in enumerate(lines):
            header = re.search(r'Job Address[ \t]+(?=Site Contact)',line,re.I)
            if not header:
                continue
            rows = [row[header.start():header.end()].strip() for row in lines[i+1:i+8]]
            location = ' '.join(row for row in rows if row)
            hit = re.match(r"(\d{1,6}\s+[^,\n]{2,75}?)[ ,]+([A-Za-z .'-]{2,36}),\s*SC\s+(\d{5})\b",location,re.I)
            # The city is a separate line on the standard NTP. Prefer that
            # boundary over inferring where a multi-word street stops.
            cells = [r for r in rows if r]
            if len(cells) >= 2 and re.match(r'^\d{1,6}\s', cells[0]):
                city = re.fullmatch(r"([A-Za-z .'-]{2,36}),\s*SC\s+\d{5}(?:-\d{4})?",cells[1],re.I)
                if city:
                    found.add((cells[0].strip().title(), city[1].strip().title()))
                    continue
            if hit:
                full = re.match('('+formats.STREET+r")[ ,]+([A-Za-z .'-]{2,36}),\s*SC\s+\d{5}\b",location,re.I)
                if full:
                    found.add((full[1].strip().title(), full[2].strip().title()))
    if len(found)>1:
        raise ValueError('The work order lists more than one site.')
    if not found:
        return None
    address, city = found.pop()
    matched = bool(supplied_site and op.normalized_address(supplied_site) == op.normalized_address(address))
    if supplied and supplied != pid:
        if not matched or not job_mailbox(message) or not re.search(r'\b'+re.escape(city)+r'\b',subject,re.I):
            raise ValueError('Subject PID conflicts with the attached NTP. Review the documents.')
    if supplied_site and not matched and supplied != pid:
        raise ValueError('The work order and email identify different sites.')
    if op.is_reply_subject(subject) and not (matched and (supplied == pid or job_mailbox(message))
                                             and re.search(r'\b(?:due|assigned|please|dispatch|proceed)\b',instructions,re.I)):
        return None
    if not (supplied == pid or matched or job_mailbox(message)):
        return None
    printed = evidence.printed_identifiers(documents,address,{'pid':pid,'wo':wo},attachments)
    site = printed.get('address') or address
    city = printed.get('city') or city
    area = market(city)
    if not area:
        return None
    order = graph._extract_work_order_document(forms,wo)
    authority = {'pid':pid,'wo':wo,**printed}
    return dict(pid=authority['pid'],wo=authority['wo'],address=site,city=city,market=area,
                ntp_due=order.get('due_date',''),type='CRQ' if printed.get('crq_id') else kind,
                subject=subject,body=graph._plain_text((message.get('body') or {}).get('content','')),
                printed_identifiers=authority,crq_id=printed.get('crq_id',''),incident_id='',
                _verified_work_order=True,_ntp_confirmed=True)


def direct_dispatch(message, attachments, documents, confirmed_scope):
    """Look for an affirmative current work request and a unique destination."""
    import operations_intake as op
    subject = message['subject']
    if not trusted(message) or not job_mailbox(message) or op.is_reply_subject(subject):
        return None
    direct, forwarded = current(message)
    text = direct+'\n'+forwarded
    if not assignment_allowed(subject, text):
        return None
    action = re.compile(
        r"\b(?:please|can (?:we|you)|could you|need (?:you )?to|we need|we have to|kindly)\s+"
        r"(?:(?:get|have|send|dispatch|roll|engage)\s+(?:out\s+)?(?:a |the |your |some )?"
        r"(?:fiber )?(?:splicers?|techs?|crews?|someone|somebody)|"
        r"(?:splice|repair|replace|restore|fix|schedule|assign|install|activate|audit|push light)\b)"
        r"|(?:^|\n)\s*(?:send|dispatch|roll)\s+(?:out\s+)?(?:a |the |your )?(?:fiber )?(?:splicer|crew|tech)\b",re.I)
    request = forwarded if action.search(forwarded) else direct
    if not action.search(request) or re.search(r"\b(?:if approved|if needed|no need|previously|would have|asked us to|do not|don['’]t)\b",request,re.I):
        return None
    text = subject+'\n'+request
    pids = set(re.findall(r'\b(?:PID|PRISM)(?:\s+ID|\s+for billing)?\s*[:#-]?\s*(\d{7,12})\b',text,re.I))
    lead = re.match(r'(\d{7,12})\s+',op.subject_key(subject))
    if lead:
        pids.add(lead[1])
    if len(pids)>1:
        raise ValueError('The current dispatch contains multiple PIDs.')
    pid = next(iter(pids),'')
    if not (confirmed_scope or forwarded or (pid and re.search(r'\b(?:MST|OTE|splic\w*|FTTP|fiber|push light|CRQ)\b',text,re.I))):
        return None
    site = re.compile(r'\b('+formats.STREET.replace('TRACE|TRCE','TRACE|TRCE|LOOP|LP|RUN|PL|PLACE|TRL|TRAIL|TER|TERRACE')+
                      r"(?:[ \t]+(?:[A-Z](?=\s*,)|(?:APT|UNIT|STE|LOT|#)\s*[\w-]+))?)\.?[ ,\t]+([A-Za-z .'-]{2,35}?)[ ,\t]+SC\b",re.I)
    sites = {(op.normalized_address(m[1]),m[2].strip().lower()):(m[1].strip(),m[2].strip().title())
             for m in site.finditer(text) if not re.search(r'\b(?:office|signature|fax|mobile)\b',m[0],re.I)}
    if len(sites)>1:
        raise ValueError('The current dispatch has more than one site.')
    if not sites:
        return None
    address, city = next(iter(sites.values()))
    if any(prefix in op.normalized_address(address) for prefix in ('170pontiac','3914wesley','3998claussen','3235scashua','3347plattsprings')):
        return None
    if len({op.normalized_address(m.group()) for m in re.finditer(r'\b'+formats.STREET,text,re.I)})>1:
        raise ValueError('The current dispatch names more than one street address.')
    printed = evidence.printed_identifiers(documents,address,{'pid':pid},attachments)
    kind = op.category_for_subject(text)
    if kind == 'Standard' and re.search(r'\b(?:offline|without service|cable down|downed cable|both ports (?:are )?bad)\b',text,re.I):
        kind = 'Outage'
    if re.search(r'\b(?:strand|case)\s+audit\b',text,re.I):
        kind = 'Project'
    if printed.get('crq_id'):
        kind = 'CRQ'
    city = printed.get('city',city)
    if not market(city):
        return None
    return dict(pid=printed.get('pid',pid),wo=printed.get('wo',''),address=printed.get('address',address),
                city=city,market=market(city),ntp_due='',type=kind,subject=subject,
                body=graph._plain_text(message['body']['content']),printed_identifiers=printed,
                crq_id=printed.get('crq_id') or formats.crq_id(subject),incident_id=formats.incident_id(subject),
                _body_dispatch=True,_format_fallback=True,_incident_check_body=request)


def scheduled_cutover(message, documents):
    """A Spectrum survey block can identify an intersection with no house number."""
    subject = message['subject']
    crq = formats.crq_id(subject)
    if not (trusted(message) and crq and job_mailbox(message)):
        return None
    direct, request = current(message)
    if not request or not assignment_allowed(subject,direct+'\n'+request):
        return None
    data = re.sub(r'\s+', ' ', request.replace('|',' ').replace('[',' ').replace(']',' '))
    tickets = {formats.crq_id(x) for x in re.findall(r'\bCRQ\s*[-#:]?\s*\d{6,15}\b',data,re.I)}
    pids = set(re.findall(r'\bPRISM\s+ID\s*:\s*(\d{7,12})\b',data,re.I))
    if tickets != {crq} or len(pids)!=1 or not re.search(r'\b(?:your CRQ|scheduled|approved)\b',data,re.I):
        return None
    pid = pids.pop()
    window = re.search(r'\bscheduled\s*:?\s*from\s+(\d{1,2}/\d{1,2}/20\d\d)\s+(\d{1,2}:\d\d(?::\d\d)?\s*[AP]M)',data,re.I)
    if not window:
        return None
    try:
        planned = datetime.strptime(window[1],'%m/%d/%Y')
        start = datetime.strptime(re.sub(r'\s+','',window[2]),'%I:%M:%S%p' if window[2].count(':')==2 else '%I:%M%p')
    except ValueError:
        return None
    if re.search(r'\b(?:tentative|proposed|pending|reschedul\w*)\b',data,re.I):
        return None
    title = re.search(r'\bBusiness\s*/\s*Company Name\s*:\s*(?:[A-Z]{1,5}\s*-\s*)?(.{4,165})',data,re.I)
    if not title:
        return None
    road = r"[A-Za-z0-9.'-]+(?: [A-Za-z0-9.'-]+){0,5} (?:DRIVE|DR|STREET|ST|ROAD|RD|AVE|AVENUE|HWY|HIGHWAY|BLVD|LN|LANE|WAY|CT)"
    crossing = re.match('('+road+r')\s+(?:at|&|and|/)\s+('+road+r')\b',title[1],re.I)
    if not crossing:
        return None
    first, second = crossing.groups()
    if not all(re.search(r'\b'+re.escape(name.rsplit(' ',1)[0])+r'\b',subject,re.I) for name in (first,second)):
        return None
    verified = [text for _, text in documents if crq in re.sub(r'[\s:#-]+','',text.upper())
                or re.search(r'\b'+pid+r'\b',text) or re.search(r'\b'+re.escape(first.split()[0])+r'\b',text,re.I)]
    towns = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | set(formats.EXTRA_CITIES)
    city_pattern = r'(?<![\w-])('+'|'.join(re.escape(city) for city in sorted(towns,key=len,reverse=True))+r')[ ,\t]+SC[ ,\t]+\d{5}\b'
    cities = {m[1].title() for text in verified for m in re.finditer(city_pattern,text,re.I)}
    if len(cities)==1:
        city = next(iter(cities))
    else:
        # County routing is used only for a labeled survey intersection.
        # Never use the sender's signature address as a site.
        county = re.search(r'\b(Calhoun|Lexington|Richland|Florence|Darlington|Aiken)\s+County\b',title[1],re.I)
        if not county or cities:
            return None
        city = county[1].title()+' County'
    area = market(city) if not city.endswith(' County') else (
        'Florence' if city in ('Florence County','Darlington County') else 'Columbia')
    if not area:
        return None
    return dict(pid=pid,wo='',address=first+' & '+second,city=city,market=area,ntp_due='',type='CRQ',
                subject=subject,body=graph._plain_text(message['body']['content']),crq_id=crq,
                planned_date=planned.date().isoformat(),work_shift='Day' if 6<=start.hour<18 else 'Night',
                incident_id='',verified_work_package=True,calendar_road_only=True,_scheduled_cutover=True)


def prior_cutover(message, documents):
    """Join an earlier unnumbered cutover packet to its *existing* exact PID."""
    subject = str(message.get('subject') or '')
    match = re.fullmatch(r"(\d{7,12})\s+([A-Za-z0-9 .'-]{2,80})\s+CRQ\s+cut[ -]?over",subject,re.I)
    if not match or not trusted(message) or not job_mailbox(message):
        return None
    road = match[2].strip()
    return dict(pid=match[1],wo='',address=road,city='',market='',ntp_due='',type='CRQ',
                subject=subject,body=graph._plain_text(message['body']['content']),crq_id='',incident_id='',
                calendar_road_only=True,_cutover_source=True)


def paired_design(message, attachments, documents, supplied_site):
    """Paired before/after plans corroborate a PID without relying on a subject typo."""
    import operations_intake as op
    subject = message.get('subject','')
    if not (trusted(message) and job_mailbox(message) and supplied_site and formats.PUSH.search(subject)):
        return None
    if not assignment_allowed(subject,current(message)[0]):
        return None
    files = {str(a.get('name','')).casefold() for a in attachments if not a.get('isInline')}
    plans = {(m[1],m[2]) for filename,text in documents
             if filename.casefold() in files and text.strip()
             and (m:=re.fullmatch(r'(\d{7,12})[ _-](before|after)[ _-]fiber\.pdf',filename.casefold()))}
    if len({pid for pid,_ in plans})>1:
        raise ValueError('The design attachments refer to different projects.')
    if len(plans)!=2:
        return None
    pid = next(iter(plans))[0]
    cities = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | set(formats.EXTRA_CITIES) | {'north'}
    following = subject.lower().split(supplied_site.lower(),1)[-1].strip(' ,.-')
    towns = [c for c in cities if re.match(re.escape(c)+r'\b',following)]
    if len(towns)!=1:
        return None
    city = towns[0].title()
    printed=evidence.printed_identifiers(documents,supplied_site,{'pid':pid},attachments)
    if printed.get('pid',pid)!=pid:
        raise ValueError('Design title and printed PID disagree.')
    if printed.get('city'):
        city=printed['city']
    if not market(city):
        return None
    printed['pid']=pid
    return dict(pid=pid,wo=printed.get('wo',''),address=printed.get('address',supplied_site),
                city=city,market=market(city),ntp_due='',type='CRQ' if printed.get('crq_id') else 'Standard',
                subject=subject,body=graph._plain_text((message.get('body') or {}).get('content','')),
                printed_identifiers=printed,crq_id=printed.get('crq_id',''),incident_id='',verified_work_package=True)
