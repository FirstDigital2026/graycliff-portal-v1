"""Apply fresh instructions only to a verified job. Never dispatch from quoted history."""
from datetime import datetime, timezone
import hashlib
import json
import re
from zoneinfo import ZoneInfo

import intake_assignment as assignments
import intake_formats as formats


class PassiveReply(ValueError):
    """A status-only reply with no independent assignment or matching row."""


_REPLY = re.compile(r'^\s*(?:\[EXTERNAL\]\s*)*RE:', re.I)
_HOLD = re.compile(
    r"\b(?:hold off (?:on |doing )?(?:this|that|the) (?:one|job|project|work|order|dispatch)"
    r"|(?:please )?(?:hold|pause|stop) (?:work on )?(?:this|the) (?:one|job|project|work|order|dispatch)"
    r"|(?:this (?:job|one)|the job|this) (?:is|has been put) (?:now )?on hold"
    r"|(?:do not|don't) (?:dispatch|start|proceed|work on this))\b",re.I)
_READY = re.compile(
    r"\b(?:ready (?:for splicing|to (?:splice|be spliced))|(?:the )?permit (?:is |has been )?(?:now )?approved"
    r"|(?:the )?(?:fiber|cable) (?:is|has been) (?:now )?(?:in place|installed|pulled)|hold (?:is |has been )?lifted"
    r"|(?:the )?hold (?:is |has been )?released|(?:job|work|funding|order) (?:is |has been )?(?:now )?(?:approved|released)"
    r"|(?:you|your team) (?:may|can) (?:now )?(?:proceed|start|go ahead)|please (?:proceed|start work))\b",re.I)
_UNCERTAIN = re.compile(
    r"\?|\b(?:if|until|unless|once|when|possibly|may need|tentative|proposed|pending|waiting|awaiting|"
    r"supposed to|not yet|unconfirmed|could|would|might|incorrect|cancel\w*|disregard|ignore)\b",re.I)
_SCHEDULE = re.compile(
    r"\b(?:CRQ\s*[-#:]?\s*\d{6,15}\s+(?:for|on)|(?:re)?scheduled (?:for|on|from)|"
    r"(?:cutover|cut over|window|CRQ) (?:is |has been )?(?:now )?(?:confirmed |approved )?(?:for|on)|"
    r"(?:rescheduled|moved|changed) to|confirmed for)\s*:?\s*"
    r"(?P<date>\d{1,2}[./]\d{1,2}[./](?:20\d{2}|\d{2}))\b",re.I)
_TICKET = re.compile(r'\bCRQ\s*[-#:]?\s*(\d{6,15})\b',re.I)
_PASSIVE = re.compile(
    r"^(?:good job(?: guys| team)?|great job(?: guys| team)?|awesome(?: thank you)?|waiting for one|"
    r"i requested one earlier[., ]+i(?: will|'ll) ask again|received|copy that|acknowledged|"
    r"thanks?(?: you)?(?:[,.! ]+no problem at all[,.! ]+just wanted to make sure you weren't shorting yourself on billing)?"
    r"|thank you|ok(?:ay)?(?: sounds good)?)\s*[.!]*$",re.I)
_HOLD_REASON = 'Graycliff requested a pause on this job by email.'
_HOLD_WAITING = 'Confirm written clearance from Graycliff before assigning a crew.'
_PLAN = ('Portal Planned Date','Portal Work Shift','Due Date')
_DEADLINE = ('Portal Email Due Date','Portal Email Due Updated At','Portal Email Due Source',
             'Portal Email Due Instruction','Due Date')


def _hold_reference(fields,message,stamp):
    # Bind this notice to the issuing coordinator, thread and scheduled work.
    # Any later mail or change to those details invalidates automatic release.
    keys=('Portal Intake Key','Task Name','City','Portal Project ID','Portal Work Order',
          'Portal Job Type','Portal CRQ ID','Due Date','Portal NTP Due Date',
          'Portal Email Due Date','Portal Office Due Date','Portal Job Type Audit',
          'Portal Planning Audit','Portal Planned Date','Portal Work Shift')
    sender=message['from']['emailAddress']['address'].strip().lower()
    context=[sender,message.get('conversationId'),stamp]+[str(fields.get(k) or '') for k in keys]
    return _HOLD_WAITING+' Hold reference '+hashlib.sha256(json.dumps(context).encode()).hexdigest()[:20]+'.'


def _explicit_clearance(message,old,item,values,note):
    if (old.get('Portal Hold Reason')!=_HOLD_REASON or not old.get('Portal Email Updated At')
            or old.get('Portal Hold Waiting')!=_hold_reference(old,message,old['Portal Email Updated At'])
            or not re.fullmatch(r'(?:the |this )?hold (?:is |has been )?(?:lifted|released)[.,! ]+'
                                r'(?:please |you (?:can|may) )?(?:now )?(?:proceed|start work)'
                                r'(?: (?:with|on) this job)?[.!]?',note,re.I)
            or item.get('_outage_reply') or item.get('email_deadline') or message.get('hasAttachments')
            or old.get('Portal Job Type')!='Standard' or not old.get('Portal Intake Key')
            or any(old.get(k) for k in ('Portal Assigned At','Portal Claimed By','Assigned Technician',
                        'Portal Planned Date','Portal Field Document Review','Portal Job Type Audit'))):
        return False
    try:
        received=datetime.fromisoformat(message['receivedDateTime'].replace('Z','+00:00')).astimezone(
            ZoneInfo('America/New_York')).date()
        if not old.get('Due Date') or datetime.fromisoformat(str(old['Due Date'])).date()<received:
            return False
    except (ValueError,TypeError,KeyError):
        return False
    return _hold_reference({**old,**values},message,old['Portal Email Updated At'])==old['Portal Hold Waiting']


def _direct(message):
    raw = str((message.get('body') or {}).get('content') or '')
    top = re.split(r'(?i)<div\b[^>]*\bid=["\x27]?(?:x_)?divRplyFwdMsg\b|'
                   r'<div\b[^>]*\bclass=["\x27](?:yahoo_quoted|moz-cite-prefix)\b',raw,maxsplit=1)[0]
    current = assignments.cover_note(dict(message,body={'content':top}))
    return ' '.join(current.split()).replace('\u2019',"'").strip()


def _trusted(message):
    return (assignments.trusted(message) and assignments.job_mailbox(message)
            and not message.get('isDraft') and not re.search(
                r'^(?:(?:re|fw|fwd):\s*|\[external\]\s*)*(?:automatic reply|out of office|undeliverable)\b',
                str(message.get('subject') or '').strip(),re.I))


def validate_new(message,item):
    if not _trusted(message) or '_review_target' in item or item.get('_pending_order'):
        return
    note=_direct(message)
    if _HOLD.search(note):
        raise ValueError('Hold requested without a verified job. Confirm the affected site before dispatch.')
    if not _REPLY.match(str(message.get('subject') or '')):
        return
    if (item.get('verified_work_package') or item.get('_verified_work_order') or item.get('_ntp_confirmed')
            or item.get('_body_dispatch') or item.get('_scheduled_cutover') or item.get('printed_identifiers')
            or item.get('email_deadline')):
        return
    # cover_note intentionally removes a whole line beginning with "Thanks".
    # Inspect the first paragraph before assuming a blank note is passive.
    raw=assignments.graph._plain_text(str((message.get('body') or {}).get('content') or ''))
    first=' '.join(re.split(r'\n\s*\n|(?im:^\s*(?:From:|On .+ wrote:|>))',raw,maxsplit=1)[0].split())
    sample=re.split(r'\s+\.\|\s*|\s+\|\s+\|',note or first,maxsplit=1)[0].strip().replace('\u2019',"'")
    if _PASSIVE.fullmatch(sample):
        if message.get('hasAttachments'):
            raise ValueError('This status reply contains files but no verified job. Confirm the original before dispatch.')
        raise PassiveReply('Informational reply without a new assignment.')


def _action(item,text):
    if not item.get('_office_action'):
        item['_office_action']=text


def _newer(message,old):
    try:
        def stamp(value):
            parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
            if not parsed.tzinfo:
                raise ValueError('Missing time zone')
            return parsed.astimezone(timezone.utc)
        incoming=stamp(message['receivedDateTime'])
        prior=old.get('Portal Email Updated At')
        return not prior or incoming>stamp(prior)
    except (KeyError,ValueError,TypeError):
        return False


def _identity(message,old,item,note,same_thread):
    import operations_intake as op
    title=str(old.get('Task Name') or '')
    subject=str(message.get('subject') or '')
    current=subject+' '+note
    pid=str(old.get('Portal Project ID') or '')
    wo=str(old.get('Portal Work Order') or '')
    crq=formats.crq_id(str(old.get('Portal CRQ ID') or ''))
    pids=set(re.findall(r'\b(?:PRISM|PID)(?: ID)?\s*[:#-]?\s*(\d{7,12})\b',current,re.I))
    named=re.match(r'^(?:(?:RE|FW|FWD):\s*|\[EXTERNAL\]\s*)*(\d{7,12})\s+',subject,re.I)
    if named:
        pids.add(named[1])
    orders=set(re.findall(r'\b(?:WO|work order)\s*[:#-]?\s*(\d{6,12})\b',current,re.I))
    tickets={'CRQ'+x for x in _TICKET.findall(current)}
    if (pids-{pid} or orders-{wo} or len(tickets)>1 or (crq and tickets-{crq})
            or any(item.get(k) and val and str(item[k])!=val for k,val in
                   (('pid',pid),('wo',wo),('crq_id',crq)))):
        return False
    streets=lambda s:{op.normalized_address(x[0]) for x in re.finditer(
        r'\b'+assignments._STREET+r'\b',s,re.I)}
    sites=streets(current)
    if sites and (len(sites)!=1 or sites!=streets(title)):
        return False
    return bool((same_thread and message.get('conversationId') and old.get('Portal Intake Key'))
                or (sites and (pids or orders)) or (crq and crq in tickets))


def _clear(values,keys):
    for key in keys:
        values.pop(key,None)


def _schedule(message,old,item,values,note,verified,locked):
    # An inherited ticket/date in a quoted reply cannot change an appointment.
    reply=bool(_REPLY.match(str(message.get('subject') or '')))
    if item.get('_scheduled_cutover') and not reply:
        return
    matches=list(_SCHEDULE.finditer(note))
    uncertain=bool(_UNCERTAIN.search(note) or re.search(r"\b(?:not|don't|cannot|can't)\b",note,re.I))
    if reply or matches or uncertain:
        _clear(values,_PLAN)
    if not matches:
        if uncertain and re.search(r'\b(?:crq|cut ?over|reschedul\w*|window)\b',note,re.I):
            _action(item,'Tentative or changed CRQ instructions. Verify the confirmed window before dispatch.')
        return
    tickets={'CRQ'+x for x in _TICKET.findall(str(message.get('subject') or '')+' '+note)}
    prior=formats.crq_id(str(old.get('Portal CRQ ID') or ''))
    if (not verified or locked or uncertain or len(matches)!=1 or not prior
            or tickets!={prior} or item.get('crq_id') not in (None,'',prior)):
        _action(item,'Check the CRQ and revised work window with the office. Existing schedule preserved.')
        return
    match=matches[0]
    try:
        month,day,year=map(int,re.split('[./]',match['date']))
        when=datetime(year if year>=100 else year+2000,month,day).date()
        received=datetime.fromisoformat(message['receivedDateTime'].replace('Z','+00:00')).astimezone(
            ZoneInfo('America/New_York')).date()
        if when<received:
            raise ValueError('Stale window')
    except (TypeError,ValueError,KeyError):
        _action(item,'Check the date of the updated CRQ before scheduling.')
        return
    tail=note[match.end():]
    window=re.match(r'[\s,]*(?:at |from )?(\d{1,2}):([0-5]\d)(?::[0-5]\d)?\s*([ap]m)?\b',tail,re.I)
    if not window:
        _action(item,'Updated CRQ date received without a confirmed start time. Verify the work window.')
        return
    hour=int(window[1])
    if hour>23 or (window[3] and not 1<=hour<=12):
        _action(item,'Verify the start time for the updated CRQ.')
        return
    if window[3]:
        hour=hour%12+(12 if window[3].lower()=='pm' else 0)
    values.update({'Portal Planned Date':when.isoformat(),'Due Date':when.isoformat(),
                   'Portal Work Shift':'Night' if hour<6 or hour>=18 else 'Day'})


def apply_followup(message,old,item,values,*,same_thread,closed):
    """Update only eligible operational fields before the existing atomic row write."""
    if '_review_target' in item or item.get('_pending_order'):
        return
    if (closed or old.get('Done') or old.get('Date Completed') or old.get('Portal Billing Status')
            or re.search(r'\b(?:closed|removed|resolved|withdrawn|declined)\b',str(old.get('Status') or ''),re.I)):
        _clear(values,_PLAN+_DEADLINE+('Portal NTP Due Date',))
        return
    locked=bool(old.get('Portal Office Due Date') or old.get('Portal Planning Audit'))
    # The ordinary internal date follows the NTP independently of an office
    # override. Only block newly proposed windows or email-driven changes.
    if locked and (old.get('Portal Job Type')=='CRQ' or 'Portal Email Due Date' in values):
        _clear(values,_PLAN)
    if not _trusted(message):
        return
    note=_direct(message)
    new=_newer(message,old)
    verified=_identity(message,old,item,note,same_thread)
    state=str(old.get('Status') or '').strip().casefold()
    held=state in ('on hold','held')
    if held:
        item['_suppress_dispatch']=True
    if not new or not verified:
        if 'Portal Email Due Date' in values:
            _clear(values,_DEADLINE)
        if old.get('Portal Job Type')=='CRQ':
            _clear(values,_PLAN)
        if new and (_HOLD.search(note) or _READY.search(note) or item.get('email_deadline')):
            _action(item,'Job change could not be matched to the confirmed site. Check the current message before dispatch.')
        return
    if _HOLD.search(note):
        item['_suppress_dispatch']=True
        _clear(values,_PLAN+_DEADLINE+('Portal NTP Due Date',))
        if (same_thread and old.get('Portal Intake Key') and state in ('','available','new','unassigned','not started')
                and old.get('Portal Job Type') in ('Standard','Project')
                and not any(old.get(k) for k in ('Portal Assigned At','Portal Claimed By','Assigned Technician',
                                                 'Portal Hold Reason','Portal Hold Waiting','Portal Planned Date'))
                and not locked and not item.get('_outage_reply')
                and not (_UNCERTAIN.search(note) or re.search(r"\b(?:don't hold|do not hold|never hold)\b",note,re.I))):
            values.update({'Status':'On hold','Portal Hold Reason':_HOLD_REASON,
                           'Portal Hold Waiting':_hold_reference({**old,**values},message,message['receivedDateTime'])})
            _action(item,'Graycliff requested a pause. The unassigned job is on hold pending written clearance.')
        else:
            _action(item,'Check the hold request immediately. Confirm crew instructions and existing job status before dispatch.')
        return
    if (held and same_thread and not locked and _explicit_clearance(message,old,item,values,note)):
        values.update({'Status':'Available','Portal Hold Reason':'','Portal Hold Waiting':''})
        item['_office_action']='Graycliff explicitly cleared its earlier hold. Job available for office scheduling. No crew dispatched.'
        return
    if held and (_READY.search(note) or item.get('_funding_evidence') or item.get('_ntp_confirmed')):
        if not (_UNCERTAIN.search(note) or re.search(r"\b(?:not|never|don't|cannot|can't|still on hold)\b",note,re.I)):
            _action(item,'A hold may be ready for release. Check the current instructions and clear the hold in the office before dispatch.')
    if old.get('Portal Job Type')=='CRQ':
        _schedule(message,old,item,values,note,verified,locked or held)
