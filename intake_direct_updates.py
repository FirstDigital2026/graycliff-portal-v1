"""Classify current office instructions without copying inbox content to the portal."""
import hashlib
import json
import re
from email import policy
from email.parser import BytesHeaderParser

import intake_assignment as assignments
import intake_changes as changes
import intake_instructions as instructions

# Values are public-safe, fixed text. Never interpolate the source subject, body,
# attachment names, sender, recipients, arbitrary error text or MIME headers.
ACTIONS = {
    'hold': 'Confirm the requested hold and contact any assigned crew before work continues.',
    'held': 'The verified unassigned job is now on hold. Confirm clearance before any release.',
    'stop': 'Check a cancellation or stop request immediately. Confirm crew instructions.',
    'correction': 'Check the requested correction against the original assignment before dispatch.',
    'redirect': 'Check a possible crew redirect immediately. Confirm the destination with dispatch.',
    'schedule': 'Confirm a work window or schedule change before sending a crew.',
    'release': 'Verify readiness and written clearance. No automatic release was made.',
    'request': 'Check a work request or dispatch instruction and confirm coverage.',
    'documents': 'Review changed or missing work documents against the existing job.',
    'tracking': 'Confirm the request to track work pending approval or construction.',
    'identifier': 'Check a project identifier supplied in a follow-up before linking it.',
    'conditional': 'Check conditional or conflicting instructions with the owner. No status change was applied.',
    'check': 'Confirm the original request and any existing job with the owner before dispatch.',
}
BLOCK = {'hold','stop','correction','redirect','schedule','tracking'}
_AUTO = re.compile(r'^(?:(?:re|fw|fwd):\s*|\[external\]\s*)*(?:automatic reply|out of office|undeliverable)\b',re.I)
_REPLY = re.compile(r'^(?:\[external\]\s*)*re:',re.I)
_STOP = re.compile(r'\b(?:disregard(?: (?:this|that)(?: one)?)?(?=\s*(?:[.!?,]|$))|'
                   r'stand down|cancel(?:led|ed)? (?:this|the job)|'
                   r'no longer (?:needed|required)|done already|already (?:done|handled|completed)|'
                   r"(?:do not|don't) (?:roll|dispatch|go|send (?:out )?(?:a |the |your )?(?:crew|tech|splicer|truck|anyone))|"
                   r'(?:job|work) (?:is|was) cancel(?:led|ed))\b',re.I)
_CONDITION = re.compile(r"\?|\b(?:if|unless|might|possibly|tentative|pending|not yet|waiting on|"
                        r"(?:don't|do not|never) (?:cancel|disregard|remove|hold|stop))\b",re.I)
_REDIRECT = re.compile(r"\b(?:(?:move|redirect|reroute|send) (?:the |your |our )?(?:crews?|splicers?|techs?) "
                       r"(?:over |instead )?to|(?:go ahead and )?head to this address|new destination|"
                       r"instead (?:head|go|roll) to)\b",re.I)
_DOCUMENTS = re.compile(r'\b(?:(?:updat(?:e|ed|ing)|revis(?:e|ed|ing)|correct(?:ed)?|replace|wrong|missing)'
                        r' (?:some |the |these |your |our )?(?:splicing |job |work )?'
                        r'(?:attachments?|documents?|plans?|drawings?|maps?|prints?)|no attachments? on this|'
                        r'(?:maps?|attachments?|prints?) (?:only|updated|revised|corrected))\b',re.I)
_SCHEDULE = re.compile(r'\b(?:can be handled (?:in the morning|tomorrow|later)|reschedul\w*|'
                       r'(?:they are |we are )?scheduling .{1,55}\d{1,2}[./-]\d{1,2}|'
                       r'(?:(?:can|could) (?:you|we)|you can) get this one today|(?:do|handle|roll|wait|hold) (?:this )?'
                       r'(?:until |in the )?(?:morning|tomorrow)|(?:moved|changed|scheduled|confirmed) '
                       r'(?:for|to|on) (?:tomorrow|tonight|\d{1,2}[./-]\d{1,2}))\b',re.I)
_REQUEST = re.compile(r'\b(?:(?:please|need (?:you|someone) to|can you|could you) (?:roll|dispatch|send|engage)'
                      r' (?:an? |the |your |experienced |OTDR ){0,4}(?:crew|tech|splicer|contractor)|'
                      r'need (?:a |the )?(?:crew|splicer|tech) to (?:roll|go|respond)|'
                      r'please dispatch\b|please (?:roll|respond) on this)\b',re.I)
_HOLD = re.compile(r"(?:please )?(?:(?:this|this (?:one|job)|the job) (?:is|has been put) (?:now )?on hold"
                   r"|(?:hold|pause|stop) (?:work on )?(?:this|the) (?:one|job|work|project|dispatch))"
                   r"(?: for now)?[.!]?",re.I)
_PRIVATE_STOP = re.compile(
    r"\b(?:do not|don't) (?:dispatch|roll|send (?:out )?(?:a |the |your )?(?:crew|splicer|truck|tech))\b"
    r"|\b(?:hold|pause|stop|cancel|disregard|withdraw) (?:work on )?(?:this |the |that )?"
    r"(?:job|work order|dispatch|field work|crew|truck roll|installation|cutover|outage)\b"
    r"|\b(?:stop work|stand down|(?:this|the) (?:job|dispatch) is on hold)\b",re.I)


def _note(m):
    text=changes._direct(m)
    return re.split(r'\s+\.\s*\||\s+(?:get \[?outlook for|sent from my)\b',text,maxsplit=1,flags=re.I)[0].strip()


def classify(m):
    """Return the reason for human attention, never an authorization to dispatch."""
    import intake_direct as direct
    if not assignments.trusted(m) or m.get('isDraft'):
        return ''
    subject=str(m.get('subject') or '').strip()
    if _AUTO.match(subject):
        return ''
    checked=dict(m,_direct_request=direct._VERIFIED)
    note=_note(checked)
    reply=bool(_REPLY.match(subject))
    if direct._PRIVATE.search(subject) or direct._PRIVATE.search(note):
        # A financial term vetoes copying this message, never an explicit
        # direction to stop field work. The only output is a fixed warning.
        if stop:=_PRIVATE_STOP.search(note):
            # "Do not dispatch. Waiting on ..." is an immediate instruction.
            # Keep questions and hypothetical directives review-only.
            clause=re.split(r'[.!?]\s+',note[:stop.start()])[-1]
            tail=re.split(r'[.!](?:\s|$)',note[stop.end():],maxsplit=1)[0]
            return 'conditional' if (_CONDITION.search(clause) or '?' in tail
                                     or re.search(r'\b(?:if|unless)\b',tail,re.I)) else 'stop'
        return 'request' if _REQUEST.search(note) and not direct._PRIVATE.search(subject) else ''
    # Current words above any quote are controls. A forwarded attachment
    # revision may also be described by the first addressed carrier handoff.
    if _HOLD.fullmatch(note):
        return 'hold'
    if re.search(r'\b(?:please )?keep (?:this|it) on (?:your|the) job board\b',note,re.I):
        return 'tracking'
    if (_CONDITION.search(note) and (_STOP.search(note) or changes.is_change(checked)
            or instructions.is_instruction(checked) or re.search(r'\b(?:cancel|disregard|remove|hold|stop)\b',note,re.I))):
        return 'conditional'
    if _REDIRECT.search(note):
        return 'redirect'
    if (_STOP.search(note)
            or re.match(r'^(?:re:\s*)?(?:cancelled|canceled|disregard|stand down)\b',subject,re.I)):
        return 'stop'
    if instructions.is_instruction(checked):
        return 'correction'
    if changes._HOLD.search(note):
        return 'hold'
    if _SCHEDULE.search(note):
        return 'schedule'
    if _DOCUMENTS.search(note) or _DOCUMENTS.search(subject) or _DOCUMENTS.search(assignments.current(m)[1][:1300]):
        return 'documents'
    if changes.is_change(checked) or re.fullmatch(r'(?:the )?fiber is in[.!]?',note,re.I):
        return 'release' if not changes._SCHEDULE.search(note) else 'schedule'
    if reply:
        if re.fullmatch(r'(?:PID|PRISM|WO|work order)[: #=-]+\d{6,12}[.!]?',note,re.I):
            return 'identifier'
        if m.get('hasAttachments') and direct._WORK.search(subject) and not note:
            return 'documents'
    if (reply or not direct.candidate(m)) and _REQUEST.search(note):
        return 'request'
    if (re.search(r'\b(?:give me a call|call me) on this one\b',note,re.I)
            and re.search(r'\bsent to graycliff to fix\b',assignments.current(m)[1],re.I)):
        return 'request'
    return ''


def _current_identifiers(m,item):
    # Only current instructions and verified parser output can block a dispatch.
    # Never use quoted tickets, signatures or an unrelated phase as a match.
    subject=str(m.get('subject') or '')
    body=_note(m)
    current=subject+'\n'+body
    ticket_pattern=r'\b(INC|CRQ)[\s:#=-]*(\d{6,15})\b'
    tickets=set(re.findall(ticket_pattern,current,re.I))
    for field in ('incident_id','crq_id'):
        tickets.update(re.findall(ticket_pattern,str(item.get(field) or ''),re.I))
    if tickets:
        for kind,number in tickets:
            yield kind.lower()+':'+number
        # A stop naming a ticket must never block other tickets sharing a PID.
        if not item:
            return
    if item.get('type')=='CRQ' or re.search(r'\b(?:CRQ\d*|cut[- ]?over)\b',current,re.I):
        phase='cutover'
    elif item.get('type')=='Outage' or re.search(r'\b(?:INC\d{6,}|outages?|no light|low light|emergency|fiber cut)\b',current,re.I):
        phase='outage'
    else:
        phase='standard'
    for kind,field,label in (('pid','pid',r'(?:PID|PRISM)(?: ID)?'),
                             ('wo','wo',r'(?:NTP|WO|work order)(?: number)?')):
        value=str(item.get(field) or '').strip()
        numbers=set(re.findall(r'\b'+label+r'[\s:#=-]*(\d{6,12})\b',current,re.I))
        if value:
            numbers.add(value)
        if kind=='pid':
            lead=re.match(r'^\s*(?:(?:RE|FW|FWD):\s*|\[EXTERNAL\]\s*)*(\d{7,12})(?:\s*[-:/–—]\s*|\s+)\d{1,6}\s+',subject,re.I)
            if lead:
                numbers.add(lead[1])
        for number in numbers:
            if re.fullmatch(r'\d{7,12}' if kind=='pid' else r'\d{6,12}',number):
                yield kind+':'+phase+':'+number


def identifiers(m,*,item=None):
    """Opaque, owner-bound suppression keys. These never select a job to edit."""
    thread=str(m.get('conversationId') or '').strip()
    if thread:
        yield 'thread:'+thread
    if m.get('internetMessageId'):
        yield 'original:'+str(m['internetMessageId']).strip()
    yield from _current_identifiers(m,item or {})
    for child,part,_ in (item or {}).get('_packets') or ():
        yield from _current_identifiers(child,part)


def scopes(owner,m,*,control=False,item=None):
    keys=set(identifiers(m,item=item))
    if control:
        # Outlook conversation IDs may differ across recipient mailboxes.
        # Match only the exact reply parent, not unrelated older ancestors.
        for header in m.get('internetMessageHeaders') or ():
            if str(header.get('name') or '').casefold()=='in-reply-to':
                parent=str(header.get('value') or '').strip()
                if re.fullmatch(r'<[^<>\s]+>',parent):
                    keys.add('original:'+parent)
    return {hashlib.sha256((owner+'\n'+identity).encode()).hexdigest() for identity in keys}


def hold(store,token,root,m):
    """Only an exact, current hold on a uniquely linked unassigned order may write."""
    import operations_intake as op
    import intake_direct as direct
    if (not assignments.trusted(m) or m.get('isDraft') or not m.get('conversationId')
            or m.get('hasAttachments') or not direct.safe_content(m)
            or not _REPLY.match(m['subject'].strip()) or not _HOLD.fullmatch(_note(m))):
        return ''
    match=op.thread_match(store,m)
    if not match or match[0] not in op.AREA:
        return ''
    market,sid,row,old=match
    if any(old.get(k) for k in ('Date Started','Date Field Completed','Field File Complete',
                                 'Work Performed','Portal Assigned At','Assigned Technician',
                                 'Portal Claimed By','Portal Planned Date')):
        return ''
    threads=json.loads(str(old.get('Portal Email Threads') or '[]'))
    if not isinstance(threads,list) or m['conversationId'] not in threads:
        return ''
    pid=str(old.get('Portal Project ID') or '')
    wo=str(old.get('Portal Work Order') or '')
    key=str(old.get('Portal Intake Key') or '')
    subject=m['subject']
    # Neither a possibly reused thread nor a typed identifier alone suffices.
    pids=set(re.findall(r'\b(?:PRISM|PID)(?: ID)?[: #=-]*(\d{7,12})\b',subject,re.I))
    orders=set(re.findall(r'\b(?:NTP|WO|work order)(?: number)?[: #=-]*(\d{6,12})\b',subject,re.I))
    if (not key or not old.get('Portal Email Updated At') or not (pids or orders)
            or pids-{pid} or orders-{wo} or re.search(r'\b(?:INC|CRQ)\d+',subject,re.I)
            or direct._time(m['receivedDateTime'])<=direct._time(old['Portal Email Updated At'])):
        return ''
    if m.get('sentDateTime') and direct._time(m['sentDateTime'])<=direct._time(old['Portal Email Updated At']):
        return ''
    checked,files=direct._packet(token,root,m)
    if any(not f.get('isInline') for f in files):
        return ''
    headers=BytesHeaderParser(policy=policy.default).parsebytes(checked['_original_mime'])
    if len(headers.get_all('Subject',[]))!=1 or str(headers['Subject']).strip()!=subject.strip():
        return ''
    refs=' '.join(str(x) for k in ('References','In-Reply-To') for x in headers.get_all(k,[]))
    if not any(hashlib.sha256(x.encode()).hexdigest()==key for x in re.findall(r'<[^<>\s]+>',refs)):
        return ''
    values={}
    item=dict(pid=pid,wo=wo,type=old.get('Portal Job Type'),crq_id='',city=old.get('City',''),
              address=old.get('Task Name',''))
    changes.apply_followup(checked,old,item,values,same_thread=True,closed=op.closed_job(market,old))
    required={'Status','Portal Hold Reason','Portal Hold Waiting'}
    if (values.get('Status')!='On hold' or item.get('_suppress_dispatch') is not True
            or not required<=values.keys()):
        return ''
    patch={k:values[k] for k in required}
    patch['Portal Email Updated At']=m['receivedDateTime']
    with op.JOB_WRITE_GUARD:
        confirmed=op.thread_match(store,m)
        if not confirmed or confirmed[:2]!=(market,sid) or confirmed[2]['id']!=row['id'] or confirmed[3]!=old:
            return ''
        sheet=store.get_sheet(sid,force=True)
        rows=[r for r in sheet['rows'] if r['id']==row['id']]
        if (len(rows)!=1 or op.vals(sheet,rows[0])!=old
                or not patch.keys()<={c['title'] for c in sheet['columns']}):
            return ''
        op.write(store,sid,patch,row['id'])
        latest=op.thread_match(store,m)
        if (latest and latest[:2]==(market,sid) and latest[2]['id']==row['id']
                and all(latest[3].get(k)==v for k,v in patch.items())):
            return market.lower()+':'+str(row['id'])
    return ''
