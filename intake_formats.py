"""Evidence-based recognition of forwarded Spectrum dispatch formats."""
import base64, email, email.policy, hashlib, re, urllib.parse
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import graph_import as graph

PUSH = re.compile(r'\bpush[ -]+light\b',re.I)
NODE = re.compile(r'\b\d[A-Z]\d{1,3}E\b',re.I)
STREET = r"\d{1,6}\s+(?:US\s+\d+|[A-Za-z0-9 .#'\-]+?\s(?:RD|ROAD|ST|STREET|AVE|AVENUE|DR|DRIVE|CT|COURT|LN|LANE|HWY|HIGHWAY|BLVD|BOULEVARD|CIR|CIRCLE|WAY|PKWY|PARKWAY|TRACE|TRCE))(?:\s+(?:EXT|EXTENSION))?(?:\s+(?:N|S|E|W|NE|NW|SE|SW))?"
EXTRA_CITIES = {'ninety six':'Columbia','blackville':'Columbia','eastover':'Columbia','mcbee':'Florence','cheraw':'Florence','lynchburg':'Florence','aiken':'Columbia','jackson':'Columbia','barnwell':'Columbia','orangeburg':'Columbia','blair':'Columbia','summerton':'Columbia','edgefield':'Columbia','johnston':'Columbia',
                'society hill':'Florence','ballentine':'Columbia','cameron':'Columbia','branchville':'Columbia'}

def newer_source(incoming, previous):
    if not previous:return True
    try:
        def parse(value):
            stamp=datetime.fromisoformat(str(value).replace('Z','+00:00'))
            return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        return parse(incoming)>=parse(previous)
    except ValueError:return False

def crq_id(subject):
    m=re.search(r'\bCRQ\s*[-#:]?\s*(\d{6,15})\b',subject,re.I)
    return 'CRQ'+m.group(1) if m else ''

def incident_id(text):
    match = re.search(r'\bINC\s*(\d{9,15})\b', str(text), re.I)
    return 'INC'+match.group(1) if match else ''

def incident_text(body):
    """Keep each message's instructions ahead of its signature and quoted footer."""
    body = re.sub(r'(?m)^(?:[ \t]*>[ \t]*)+', '', body)
    blocks = re.split(r'(?im)(?=^[ \t]*(?:(?:From|Sent|Subject):|On [^\n]{1,360}(?:\n[ \t]*)?wrote:|Begin forwarded message:))',body)
    kept = []
    for block in blocks:
        # Strip contact sections separately inside each forwarded message.
        head = re.split(r'(?im)^[ \t*_]*(?:respectfully\b|(?:(?:kind|best) )?regards\b|'
                        r'thanks[!. ,]*$|thank you[!. ,]*$|get outlook for\b|'
                        r'(?:project|construction|operations) (?:manager|coordinator)\b|'
                        r'(?:e-?mail address|office(?: phone)?|mobile|fax)\s*:|'
                        r'graycliff enterprise(?:s)?(?: solutions)?\b|'
                        r'the contents of this e-mail\b|important:\s+neither\b)', block, maxsplit=1)[0]
        kept.append(head)
    return '\n'.join(kept)


def dispatch_site(body):
    """An explicit crew destination wins over quoted sites and signature offices.

    Read instructions in source order, stopping at the first destination line.
    Multiple destinations on that instruction remain a real ambiguity.
    """
    pattern = r'\b('+STREET+r')\s*[, ]+([A-Za-z .\'-]{2,35}?)\s*[, ]+SC\b'
    instruction = r'\b(?:respond\s+to\s+this\s+(?:event|incident)\s+at|move\s+(?:(?:your|the|our)\s+)?crews?\s+(?:over\s+)?to|(?:send|dispatch|roll)\s+(?:(?:your|the|our|a)\s+)?(?:crews?|splicers?|techs?)\s+(?:over\s+)?to|(?:job|work|repair|damage)\s+(?:location|address)\s*[:=-])\s*'
    for line in body.splitlines():
        command = re.search(instruction, line, re.I)
        if not command:
            continue
        sites = {(re.sub(r'\W','',m.group(1)).lower(),m.group(2).strip().lower()):(m.group(1).strip(),m.group(2).strip()) for m in re.finditer(pattern,line[command.end():],re.I)}
        if len(sites)>1:
            raise ValueError('Current dispatch instruction contains multiple possible sites. Office review is required.')
        if sites:
            return next(iter(sites.values()))
    return None

def current_crq(message, body):
    """Use an affirmative approval in the current message, before quoted history."""
    scheduled = cutover_appointment(message, body)
    if scheduled:
        return scheduled
    current = re.split(r'(?im)^\s*(?:From:|Sent:|-----Original Message|Thanks\b|Regards\b|Important:)', body, maxsplit=1)[0][:1200]
    if not re.search(r'\bCRQ\b', current, re.I) or not re.search(r'\b(?:approved|scheduled|set up)\b', current, re.I):
        return {}
    if re.search(r"\b(?:not|pending|awaiting|unapproved|cancelled|canceled)\b", current, re.I):
        return {}
    out = {'type': 'CRQ'}
    if re.search(r'\bday(?:time)?\b', current, re.I): out['work_shift'] = 'Day'
    elif re.search(r'\bnight(?:time)?\b', current, re.I): out['work_shift'] = 'Night'
    # An explicit relative day plus month/day is anchored to the received date,
    # never today's date or the dates of quoted September messages.
    found = re.search(r'\b(tomorrow|today)\s+(\d{1,2})/(\d{1,2})(?![/\d])', current, re.I)
    if found and message.get('receivedDateTime'):
        try:
            received = datetime.fromisoformat(message['receivedDateTime'].replace('Z', '+00:00')).astimezone(ZoneInfo('America/New_York')).date()
            planned = received + timedelta(days=found.group(1).lower() == 'tomorrow')
            if (planned.month, planned.day) == (int(found.group(2)), int(found.group(3))):
                out['planned_date'] = planned.isoformat()
        except (ValueError, TypeError): pass
    return out


def cutover_appointment(message, body):
    """Recognize an explicit forwarded cutover invitation, not quoted discussion."""
    subject = str(message.get('subject', ''))
    if not re.search(r'\bcutover\b', subject, re.I):
        return {}
    if re.search(r'\b(cancelled|canceled|declined|pending|tentative)\b', subject + '\n' + body, re.I):
        return {}
    blocks = re.split(r'(?im)^\s*-----Original Appointment-----\s*$', body)
    if len(blocks) != 2 or blocks[0].strip():
        return {}
    # The first From header belongs to the invitation. Bound it before older history.
    text = blocks[1].lstrip()
    text = re.split(r'(?im)\n\s*(?:From:|-----Original Message)', text, maxsplit=1)[0]
    if not re.search(r'(?im)^Subject:\s*[^\r\n]*\bcutover\b', text):
        return {}
    if not re.search(r'\bopen and close CRQ\b', text, re.I):
        return {}
    details = appointment(text)
    if not all(details.get(key) for key in ('address', 'city', 'planned_date')):
        return {}
    result = {'type': 'CRQ', 'planned_date': details['planned_date']}
    when = re.search(r'(?im)^\s*When:\s*([^\r\n]+)', text).group(1)
    times = re.findall(r'\b(\d{1,2}):(\d{2})\s*(AM|PM)\b', when, re.I)
    if len(times) == 2:
        hours = [int(h) % 12 + (12 if mer.upper() == 'PM' else 0) + int(m)/60 for h,m,mer in times]
        result['work_shift'] = 'Day' if 6 <= hours[0] < hours[1] <= 18 else 'Night'
    return result


def appointment(body):
    # Only the first appointment header is current. Quoted older windows cannot win.
    where=re.search(r'(?im)^\s*Where:\s*([^\r\n]+)',body)
    when=re.search(r'(?im)^\s*When:\s*([^\r\n]+)',body)
    out={}
    if where:
        site=re.search(r'\b('+STREET+r')\s*[, (]+(?:\1\s*,\s*)?([A-Za-z ]{2,35})\s*,\s*(?:SC|South Carolina)\b',where.group(1),re.I)
        # Outlook often repeats the street in parentheses before the city.
        if not site:
            site=re.search(r'\(('+STREET+r')\s*,\s*([A-Za-z ]{2,35})\s*,\s*(?:SC|South Carolina)\b',where.group(1),re.I)
        if site:out.update(address=site.group(1).strip(),city=site.group(2).strip().title())
    if when:
        value=when.group(1)
        numeric=re.search(r'\b\d{1,2}/\d{1,2}/\d{2,4}\b',value)
        words=re.search(r'\b[A-Za-z]+\s+\d{1,2},?\s+20\d{2}\b',value)
        for candidate in [numeric.group() if numeric else '',words.group() if words else '']:
            for fmt in ['%m/%d/%Y','%m/%d/%y','%B %d, %Y','%B %d %Y','%b %d, %Y','%b %d %Y']:
                try:out['planned_date']=datetime.strptime(candidate,fmt).date().isoformat();break
                except ValueError:pass
            if out.get('planned_date'):break
    return out

def trusted_no_light(message, body):
    subject=str(message.get('subject',''))
    if not re.search(r'\b(?:no|low)[ -]+light\b',subject,re.I) or not NODE.search(subject):return False
    if not re.search(r'\b'+STREET+r'[,\s]+[^\r\n]{0,40}\bSC\b',subject,re.I):return False
    sender=message.get('from',{}).get('emailAddress',{}).get('address','').lower()
    if sender.endswith('@graycliffent.com'):return True
    return sender.endswith('@firstdigitalsc.com') and bool(re.search(r'(?im)^\s*From:\s*[^\r\n]*@graycliffent\.com\b',body))

def without_future_conditions(text):
    # "Helping get this temp and address completed" describes planned work.
    text = re.sub(r'\b(?:helping|working to)\s+get\s+(?:this|the)\s+'
                  r'(?:temp(?:orary)?(?:\s+feed)?\s+and\s+)?(?:address|feed)\s+completed\b',
                  ' ', text, flags=re.I)
    # Only remove the condition itself. An actual resolution elsewhere in
    # the same message must still block a fresh dispatch.
    return re.sub(
        r'\b(?:once|when|after|until)\s+'
        r'(?:(?:the\s+)?(?:job|work|repair|service|outage|it|this)\s+(?:is|has\s+been)\s+|you\s+have\s+)?'
        r'(?:completed?|resolved|restored)\b', ' ', text, flags=re.I)


def resolved_incident(body, *, ignore_future_conditions=False):
    # A completed survey is not a restored outage. Neither is a prospective
    # completion condition ("send pictures once completed"). Remove only the
    # conditional marker, not any affirmative closure elsewhere in the thread.
    text=re.sub(r'\b(?:construction\s+)?survey\s+completed\s*[:?]?\s*(?:yes|no)?','',body,flags=re.I)
    if ignore_future_conditions:
        text=without_future_conditions(text)
    return bool(re.search(r'\b(?:resolved|restored|completed)\b',text,re.I))

def enrich_push_parent(token,message,attachments):
    """Recover a missing NTP only from the exact direct parent in the forwarding user's mailbox."""
    if not PUSH.search(str(message.get('subject',''))):return attachments
    if any(re.search(r'PRISM\s+ID\s*:',t,re.I) and re.search(r'Work\s+Order\s*#',t,re.I) for _,t in graph._candidate_document_texts(attachments)):return attachments
    sender=message.get('from',{}).get('emailAddress',{}).get('address','').lower()
    if not sender.endswith('@firstdigitalsc.com'):return attachments
    raw=graph.get_message_mime(token,message['id']);source=email.message_from_bytes(raw,policy=email.policy.default)
    mids=re.findall(r'<[^<>\r\n]+>',str(source.get('In-Reply-To','')))
    if len(mids)!=1:return attachments
    root=graph.GRAPH_ROOT+'/users/'+urllib.parse.quote(sender,safe='')
    query=urllib.parse.urlencode({'$filter':"internetMessageId eq '"+mids[0].replace("'","''")+"'",'$top':'2','$select':'id,subject,internetMessageId,body'})
    rows=graph._request('GET',root+'/messages?'+query,token=token).get('value',[])
    if len(rows)!=1:return attachments
    parent=rows[0]
    if parent.get('internetMessageId')!=mids[0] or not PUSH.search(parent.get('subject','')):return attachments
    street=lambda s: re.search(r'\b('+STREET+r')',s,re.I)
    a,b=street(message.get('subject','')),street(parent.get('subject',''))
    if not a or not b or re.sub(r'\W','',a.group(1)).lower()!=re.sub(r'\W','',b.group(1)).lower():raise ValueError('Push Light parent location conflicts with the intake reply.')
    subject_nodes=NODE.findall(message.get('subject',''));parent_nodes=NODE.findall(parent.get('subject',''))
    if subject_nodes and parent_nodes and {n.upper() for n in subject_nodes}!={n.upper() for n in parent_nodes}:raise ValueError('Push Light parent node conflicts with the intake reply.')
    url=root+'/messages/'+urllib.parse.quote(parent['id'],safe='');files=[];page=url+'/attachments?$top=100'
    while page:
        if not page.startswith(url+'/attachments'):raise ValueError('Unexpected parent attachment page.')
        response=graph._request('GET',page,token=token);files+=response.get('value',[]);page=response.get('@odata.nextLink','')
    docs=graph._candidate_document_texts(files)
    if not any(re.search(r'PRISM\s+ID\s*:',t,re.I) and re.search(r'Work\s+Order\s*#',t,re.I) for _,t in docs):return attachments
    parent_raw=graph._request('GET',url+'/$value',token=token)
    if not isinstance(parent_raw,bytes) or not parent_raw:raise ValueError('Original parent email could not be retained.')
    return attachments+files+[{'@odata.type':'#microsoft.graph.fileAttachment','name':'Source-assignment-'+hashlib.sha256(parent_raw).hexdigest()[:20]+'.eml','contentType':'message/rfc822','contentBytes':base64.b64encode(parent_raw).decode()}]
