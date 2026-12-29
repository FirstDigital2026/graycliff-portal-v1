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
    if message.get('_direct_request'):
        from intake_direct import authorized
        if authorized(message):
            return True
    return any(str((r.get('emailAddress') or {}).get('address', '')).casefold() == 'graycliffjobs@firstdigitalsc.com'
               for field in ('toRecipients', 'ccRecipients') for r in (message.get(field) or []))


def current(message):
    text = str((message.get('body') or {}).get('content') or '')
    if len(text) > 300000:
        return '', ''
    text = re.sub(r'<([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})>', r' \1 ', text, flags=re.I)
    # Quoted HTML is history, even if it doesn't have Outlook's From header.
    text = re.split(r'(?i)<blockquote\b|<div\b[^>]*\bclass=["\x27]gmail_quote\b', text, maxsplit=1)[0]
    text = re.sub(r'</(?:div|li|tr)>|<hr\b[^>]*>', '\n', text, flags=re.I)
    text = graph._plain_text(text).replace('\xa0', ' ').replace('\r','').replace('**','')
    blocks = re.split(r'(?im)^[ \t]*From[ \t]*:[ \t]*', text, maxsplit=2)
    def trim(value):
        return re.split(r'(?im)^[ \t]*(?:(?:(?:best|kind|warm)\s+)?regards\b|respectfully\b|thanks\b|thank you\b|important:|'
                        r'get outlook for|sent from my\b|begin forwarded message:|on .+ wrote:|>|-{2,}|_{5,}|'
                        r'(?:office|mobile|phone|fax|signature)(?: address)?\s*:)', value, maxsplit=1)[0].strip()
    direct = trim(blocks[0])
    if not re.match(r'^(?:\[EXTERNAL\]\s*)*(?:FW|FWD):', str(message.get('subject') or '').strip(), re.I) or len(blocks)<2:
        return direct, ''
    header, _, content = blocks[1].partition('\n')
    if not re.search(r'@(?:spectrum|charter)\.com(?![.\w-])', header, re.I):
        return direct, ''
    title = re.search(r'(?im)^[ \t]*Subject:\s*([^\n]+)\n', content)
    if not title or not re.search(r'(?im)^[ \t]*(?:To|Cc)[ \t]*:[^\n]*@graycliffent\.com(?![.\w-])',content[:title.start()]):
        return direct,''
    if not assignment_allowed(title[1], ''):
        return direct, ''
    return direct, trim(content[title.end():].lstrip())


def cover_note(message):
    """Keep the sender's own instructions above the Outlook signature table."""
    direct = current(message)[0]
    boundary = re.search(
        r'\bGraycliff\s+Enterprises?\s+Solutions\b|\bCommunications\s*&\s*Broadband\s+Services\b',
        direct, re.I)
    prefix = direct[:boundary.start()] if boundary else direct
    if boundary:
        prefix = re.sub(
            r"(?:^|\n)[ |*_]*[A-Za-z.'-]+(?:[ \t]+[A-Za-z.'-]+){1,3}\s+"
            r"(?:Field Supervisor|Project Manager|Director of Operations|Construction Coordinator)"
            r"(?:\s+[IV]+)?[ \t|_*\r\n]*$", "", prefix,flags=re.I)
    return prefix.strip(' \n\t\r|*_')


def market(city):
    # Directional town names only count when extracted from a city field.
    if city.casefold() == 'north':
        return 'Columbia'
    return formats.EXTRA_CITIES.get(city.casefold()) or graph._market_for(city, '')


def validate_new_light_forward(message, item):
    """Keep legacy outage parsing from using a signature or superseded request."""
    import operations_intake as op
    subject = str(message.get('subject') or '').strip()
    if ('_review_target' in item or item.get('type') != 'Outage'
            or not re.match(r'^(?:\[EXTERNAL\]\s*)*(?:FW|FWD):',subject,re.I)
            or not op.light_forward_subject(subject)):
        return
    if not trusted(message):
        # Direct Spectrum and authorized internal routes have their own checks.
        origin = str(((message.get('from') or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
        sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').strip().lower()
        if sender in ('',origin) and re.fullmatch(r'[^@\s]+@(?:spectrum|charter|firstdigitalsc)\.com', origin):
            return
        raise ValueError('Unexpected sender on a forwarded light dispatch.')
    # Specialist dispatch, map and issued work-order parsers have already
    # corroborated their site. Some require a second, matching field report.
    if (item.get('_body_dispatch') or item.get('_verified_work_order') or item.get('verified_work_package')
            or (item.get('printed_identifiers') or {}).get('address')):
        return
    direct, forwarded = current(message)
    request = '\n'.join((subject,direct,forwarded))
    if not assignment_allowed(subject,direct+'\n'+forwarded):
        raise ValueError('Forwarded light dispatch is no longer active.')
    pids = set(re.findall(r'\b(?:PID|PRISM)(?:\s+(?:ID|Number|No\.?|for billing))?[\s:#=-]*(\d{6,12})\b',
                          request,re.I))
    if len(pids)>1:
        raise ValueError('Forwarded light dispatch contains conflicting project IDs.')
    site = op.normalized_address(item.get('address') or '')
    if not site or not any(op.normalized_address(part[m.start():m.start()+180]).startswith(site)
                           for part in (subject,direct,forwarded) for m in re.finditer(r'\b\d{1,6}\s',part)):
        raise ValueError('The current light dispatch does not confirm the service address.')


def withheld_instruction(text):
    """An explicit duplicate or withheld release cannot start new work."""
    text = ' '.join(text.split()).replace('\u2019', "'")
    text = re.sub(r"\b(?:do not|don't|never) (?:ignore|disregard)\b", 'keep', text, flags=re.I)
    return bool(re.search(
        r"\b(?:please\s+)?(?:disregard|ignore)\s+(?:this|that|the)(?:\s+(?:one|job|request|assignment|email|order|message))?(?=\s*(?:[.!?,;]|$))"
        r"|\bduplicate[ ,.-]+(?:please\s+)?(?:ignore|disregard|do not (?:open|dispatch))\b"
        r"|\b(?:(?:is|are|remains?|still|currently) (?:currently |temporarily )?on hold|"
        r"hold off|please hold (?:this|the) (?:job|order|request)|(?:do not|don't) (?:proceed|start|dispatch)|"
        r"not (?:yet )?approved(?: yet)?|pending (?:funding|authorization)|(?:awaiting|waiting (?:for|on)) (?:funding|(?:final )?approval|authorization)|"
        r"(?:funding|authorization|approval) (?:is |has been )?(?:still )?(?:pending|denied|withheld)|"
        r"(?:job|work|funding|request|order) (?:is |has )?not (?:yet |been )?approved)\b", text, re.I))


def assignment_allowed(subject, text):
    import operations_intake as op
    sample = re.sub(r'\s+', ' ', subject+'\n'+text).replace('\u2019', "'")
    sample = formats.without_future_conditions(sample)
    return not (op.BODY_DISPATCH_STOP.search(sample)
                or formats.resolved_incident(sample, ignore_future_conditions=True)
                or re.search(r"\b(?:fyi|for (?:your )?(?:information|reference)|cancel\w*|declined|"
                             r"closeout|already (?:done|fixed|handled|taken care of)|no need|"
                             r"(?:do not|don't|never) (?:run|start|work|proceed|go|perform|schedule|send|roll|dispatch)|"
                             r"no (?:action|work|dispatch|repair|splicer) (?:needed|required|necessary)|no action|"
                             r"(?:customer|service|site|node) (?:is |was )?(?:back up|back online)|"
                             r"(?:has|was|is) (?:this|that|it) (?:been )?(?:handled|fixed|taken care of|done)|"
                             r"(?:work|job|repair|dispatch) (?:is |was )?(?:complete|done|closed)|"
                             r"automatic reply|invoice|(?<!for )billing|estimate|quote|hold this|on hold)\b", sample,re.I))


# Only match a whole known city. For example, never swallow a suite number
# or a dispatch instruction into the city just because it ends in Florence.
_TOWNS = graph.FLORENCE_CITIES | graph.COLUMBIA_CITIES | set(formats.EXTRA_CITIES) | {'north'}
_CITY = '(?:'+'|'.join(map(re.escape,sorted(_TOWNS,key=lambda x:(-len(x),x))))+')'
_ROUTE = r'\d{1,6}[ \t]+(?:(?:SC|US)[ \t-]+(?:(?:HWY|HIGHWAY)[ \t]+)?|(?:HWY|HIGHWAY)[ \t]+)\d{1,4}[A-Z]?(?:[ \t]+[NSEW])?'
_STREET = '(?:'+_ROUTE+'|'+formats.STREET.replace('TRACE|TRCE','TRACE|TRCE|LOOP|LP|RUN|PL|PLACE|TRL|TRAIL|TER|TERRACE')+')'
_UNIT = r'(?:(?:APT|APARTMENT|UNIT|SUITE|STE|LOT|BLDG)\.?\s*#?\s*|#\s*)[A-Z0-9-]{1,12}\b'
_SEP = r'[ \t,]*(?:\n[ \t]*){1,2}|[ ,\t]+'
_SITE = re.compile(
    r'\b(?P<street>'+_STREET+r')\b\.?'
    r'(?:(?:'+_SEP+r')(?P<unit>'+_UNIT+r'|[A-Z]\b))?'
    r'(?:'+_SEP+r')(?:(?:City(?:\s*/\s*State(?:\s*/\s*Zip)?)?|Town)\s*[:=-]\s*)?'
    r'(?P<city>'+_CITY+r')(?:'+_SEP+r')(?:State\s*[:=-]\s*)?(?:SC|South Carolina)\b', re.I)
FORM_IDS = re.compile(
    r'(?im)^[ \t]*PRISM[ \t]+ID[ \t]*:[ \t]*(\d{7,12})\b\s+Work[ \t]+Order'
    r'[ \t]*(?:#|No\.?|Number)?[ \t]*:[ \t]*(\d{6,12})\b')


def _form_sites(text):
    """Read a fixed-width address column. Never combine it with a contact column."""
    lines = text.expandtabs().splitlines()
    for i,line in enumerate(lines):
        header = re.search(r'\bJob[ \t]+Address[ \t]+(?=Site[ \t]+Contact\b)',line,re.I)
        if not header:
            continue
        rows = [row[header.start():header.end()].strip() for row in lines[i+1:i+8]]
        cells = [re.sub(' +',' ',row) for row in rows if row]
        # Separate rows preserve uncommon road names and route numbers.
        if len(cells) >= 2 and re.match(r'^\d{1,6}\s', cells[0]):
            unit = cells[1] if re.fullmatch(_UNIT, cells[1], re.I) else ''
            remainder = cells[2:] if unit else cells[1:]
            city = re.match('('+_CITY+r')[ ,]+SC[ ,]+\d{5}(?:-\d{4})?\b',' '.join(remainder[:2]),re.I)
            if city:
                yield (cells[0].rstrip(',').title() + (' '+unit if unit else ''), city[1].title())
                continue
        # A single line requires an explicit street suffix to locate the boundary.
        location = ' '.join(cells)
        hit = _SITE.match(location)
        if hit and re.match(r'[ ,]+\d{5}(?:-\d{4})?\b',location[hit.end():]):
            yield (hit['street'].title() + (' '+hit['unit'] if hit['unit'] else ''), hit['city'].title())


def work_order(message, attachments, documents, supplied, supplied_site, kind):
    """Verify the actual form columns, not a street or a city elsewhere on a plan."""
    import operations_intake as op
    if not trusted(message) or kind != 'Standard' or not documents:
        return None
    subject = message['subject']
    instructions, _ = current(message)
    if not assignment_allowed(subject, instructions):
        return None
    ids = {m.groups() for _,text in documents for m in FORM_IDS.finditer(text)}
    if len(ids)>1:
        raise ValueError('Multiple work orders are attached. Separate the job packets.')
    if not ids:
        return None
    pid, wo = next(iter(ids))
    forms = [(name,text) for name,text in documents if FORM_IDS.search(text)]
    found = set()
    for _, text in forms:
        if not all(re.search(pattern,text,re.I|re.M) for pattern in (
                r'^[ \t]*WORK[ \t]+ORDER[ \t]*\r?$',r'\bVendor\s+Name\s*:\s*Graycliff\s+Enterprises?\b',
                r'\bIssued\s+By\s*:',r'\bWork\s+Order\s+Details\s*:',r'\bEst\.?\s*Completion\s*:')):
            continue
        found.update(_form_sites(text))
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
    request = text if forwarded and action.search(forwarded) else direct
    if not action.search(request) or re.search(r"\b(?:if approved|if needed|no need|previously|would have|asked us to|do not|don['\u2019]t)\b",request,re.I):
        return None
    text = subject+'\n'+request
    pids = set(re.findall(r'\b(?:PID|PRISM)(?:\s+(?:ID|Number|No\.?|for billing))?[\s:#=-]*(\d{7,12})\b',text,re.I))
    lead = re.match(r'(\d{7,12})\s+',op.subject_key(subject))
    if lead:
        pids.add(lead[1])
    if len(pids)>1:
        raise ValueError('The current dispatch contains multiple PIDs.')
    pid = next(iter(pids),'')
    if confirmed_scope and not pid and not forwarded:
        # A quoted Spectrum signature alone cannot qualify unrelated new work.
        current_only = dict(message,body={'content':direct,'contentType':'text'})
        confirmed_scope = op.spectrum_scope(current_only,attachments,documents=documents)
    if not (confirmed_scope or forwarded or (pid and re.search(r'\b(?:MST|OTE|splic\w*|FTTP|fiber|push light|CRQ)\b',text,re.I))):
        return None
    sites = {}
    for match in _SITE.finditer(text):
        address = ' '.join(match['street'].split())
        if match['unit']:
            address += ' '+' '.join(match['unit'].split())
        city = match['city'].title()
        if re.search(r'\b(?:office|signature|fax|mobile)\b',match[0],re.I):
            continue
        sites[op.normalized_address(address),city] = (address,city)
    if len(sites)>1:
        raise ValueError('The current dispatch has more than one site.')
    if not sites:
        return None
    address, city = next(iter(sites.values()))
    if any(prefix in op.normalized_address(address) for prefix in ('170pontiac','3914wesley','3998claussen','3235scashua','3347plattsprings')):
        return None
    if len({op.normalized_address(m.group()) for m in re.finditer(r'\b'+_STREET+r'\b',text,re.I)})>1:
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
                _body_dispatch=True,_format_fallback=True,_incident_check_body=formats.without_future_conditions(request))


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


def route_audit(message, attachments, documents, cities):
    """Resolve a named route using the survey plans, not a house from the route."""
    import operations_intake as op
    if not trusted(message) or not job_mailbox(message) or getattr(documents, 'unavailable', 0):
        return None
    subject = str(message.get('subject') or '').strip()
    route = r"([A-Za-z][A-Za-z .'-]{3,45}?)\s+(Road|Rd|Street|St|Lane|Ln|Drive|Dr|Highway|Hwy)"
    title = re.fullmatch(r'(?:PID\s*[:#]?\s*)?(\d{7,12})\s+'+route, subject, re.I)
    if not title or not assignment_allowed(subject, current(message)[0]):
        return None
    def compact(s):
        return re.sub('[^a-z]', '', s.casefold())
    def agrees(name):
        a, b = compact(title[2]), compact(name)
        # Only an exact match or one adjacent transposition, independently
        # repeated on both plans and in their file names.
        return a == b or (len(a) >= 6 and len(a) == len(b) and any(
            a[:i]+a[i:i+2][::-1]+a[i+2:] == b for i in range(len(a)-1)))
    files = {a.get('name') for a in attachments if not a.get('isInline')}
    roles, streets, offices = set(), set(), set()
    for filename, text in documents:
        label = re.fullmatch(r"([A-Za-z .'-]+?)\s+(before fiber|(?:strand|stand|case) audit)(?: \(exported\))?\.pdf",
                             filename, re.I)
        if filename not in files or not label or not agrees(label[1]):
            return None
        if not re.search(r'(?im)^FIBER TERMINATION POINTS\b', text):
            return None
        found = {m.group().strip() for m in re.finditer('^'+route+r'[ \t]*$', text, re.I|re.M)
                 if compact(m[1]) == compact(label[1]) and agrees(m[1])
                 and op.normalized_address(m[2]) == op.normalized_address(title[3])}
        if len(found) != 1:
            return None
        streets.update(found)
        roles.add('fiber' if label[2].lower() == 'before fiber' else 'audit')
        # A service office selects only a market. It is not a mailing city.
        tags = re.findall(r'(?im)^FE\d+\s+\d[A-Z]SC-([A-Z]+)\s', text)
        areas = {market(tag) for tag in tags if tag.casefold() in cities and market(tag)}
        if len(areas) != 1:
            return None
        offices.update(areas)
    if len(roles) != 2 or len(streets) != 1 or len(offices) != 1:
        return None
    return next(iter(streets)), next(iter(offices))


def tower_site(message, documents):
    """A tower NTP names the actual site. The plan can include other houses."""
    if not trusted(message):
        return None
    subject = message.get('subject') or ''
    if not re.search(r'\bNTP\s*&\s*COP\b',subject,re.I):
        return None
    sites = set()
    for filename, text in documents:
        if not re.search(r'\bCHARTER[ _]+COP[ _]+NTP\b',filename,re.I):
            continue
        site = re.search(r'(?im)^\s*Site Name:\s*([A-Z0-9-]+)\b',text)
        street = re.search(r'(?im)^[ \t]*Street:[ \t]+([^\n]+?)\.?[ \t]{2,}Latitude:',text)
        city = re.search(r'(?im)^[ \t]*City:[ \t]+([A-Z .-]+?)[ \t]{2,}Longitude:',text)
        if not site or not street or not city or not re.search(r'(?im)^\s*State:\s*SC\b',text):
            return None
        if not re.search(r'\b'+re.escape(site[1])+r'\b',subject,re.I):
            return None
        if not re.fullmatch(formats.STREET,street[1],re.I):
            return None
        sites.add((street[1],city[1].strip().title()))
    if len(sites)>1:
        raise ValueError('Tower notices name different work sites.')
    return next(iter(sites),None)
