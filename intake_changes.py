"""Apply fresh instructions only to a verified job. Never dispatch from quoted history."""
from datetime import datetime, timedelta, timezone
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
    r"\b(?:hold (?:off )?(?:on |doing )?(?:this|that|the) (?:one|job|project|work|order|dispatch)"
    r"|^(?:please )?(?:hold(?: this)?|put on hold|on hold)(?=[.!?,]|$)"
    r"|hold off(?: for now| on dispatch(?:ing)?| on (?:sending|rolling) (?:a |the )?(?:crew|truck|splicer))?(?=[.!?,]|$)"
    r"|(?:put|place|keep) (?:this|that|the|it)(?: (?:one|job|project|work|order|dispatch|request))? on hold"
    r"|(?:please )?(?:hold|pause|stop) (?:work on )?(?:this|the) (?:one|job|project|work|order|dispatch)"
    r"|(?:this (?:job|one)|the job|this|it) (?:is|has been(?: put| placed)?) (?:now )?on hold"
    r"|(?:do not|don't) (?:send|roll|schedule) (?:out )?(?:(?:a|an|your|the|any) )?(?:fiber )?(?:crews?|trucks?|splicers?|technicians?|techs?|anyone|anybody)"
    r"|(?:do not|don't) (?:dispatch|start|proceed|work on this))\b",re.I)
_RELEASE = re.compile(r"\b(?:hold (?:is |has been )?(?:lifted|released)|(?:take|remove) (?:this|it|the job) (?:off|from) hold)\b",re.I)
_READY = re.compile(
    r"\b(?:ready (?:for splicing|to (?:splice|be spliced))|(?:the )?permit (?:is |has been )?(?:now )?approved"
    r"|(?:the )?(?:fiber|cable) (?:is|has been) (?:now )?(?:in place|installed|pulled)|hold (?:is |has been )?lifted"
    r"|(?:the )?hold (?:is |has been )?released|(?:job|work|funding|order) (?:is |has been )?(?:now )?(?:approved|released)"
    r"|(?:you|your team) (?:may|can) (?:now )?(?:proceed|start|go ahead)|please (?:proceed|start work))\b",re.I)
_UNCERTAIN = re.compile(
    r"\?|\b(?:if|until|unless|once|when|possibly|may need|tentative|proposed|pending|waiting|awaiting|"
    r"supposed to|not yet|unconfirmed|could|would|might|incorrect|cancel\w*|disregard|ignore)\b",re.I)
_DATE = r'\d{1,2}[./]\d{1,2}[./](?:20\d{2}|\d{2})\b'
_SCHEDULE = re.compile(
    r"\b(?:(?P<move>(?:rescheduled|moved|changed|postponed) from)|"
    r"CRQ\s*[-#:]?\s*\d{6,15}\s+(?:for|on)|(?:re)?scheduled (?:for|on|from)|"
    r"(?:cutover|cut over|window|CRQ) (?:is |has been )?(?:now )?(?:confirmed |approved )?(?:for|on)|"
    r"(?:rescheduled|moved|changed) to|confirmed for)\s*:?\s*"
    r"(?P<date>"+_DATE+r")",re.I)
_CLOCK = re.compile(
    r'[\s,]*(?:(?:at|from) )?(?P<hour>\d{1,2}):(?P<minute>[0-5]\d)(?::[0-5]\d)?'
    r'(?:\s*(?P<meridian>[ap])\.?\s*m\.?)?(?![a-y0-9:])'
    r'(?:\s*(?P<zone>(?:UTC|GMT)(?:\s*[+-]\d{1,2}(?::?\d{2})?)?|Z|[ECPM][DS]?T|'
    r'EST|EDT|[+-]\d{4}|\+\d{2}:\d{2}|(?<=\s)-\d{2}:\d{2})(?![\w:]))?',re.I)
_RANGE = re.compile(r'\s*(?:to\b|until\b|through\b|[-–—])\s*(?P<end>'+_DATE+r')?',re.I)
_TICKET = re.compile(r'\bCRQ\s*[-#:]?\s*(\d{6,15})\b',re.I)
_RESCHEDULE = re.compile(
    r'\b(?:reschedul\w*|postpon\w*|(?:move|change|delay|push back) (?:this |the )?(?:crq|window|cut ?over)'
    r'|(?:window|cut ?over|crq) (?:is |was |has been )?(?:moved|changed|delayed|pushed back|tentative|pending))\b',re.I)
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
          'Portal Planning Audit','Portal Planned Date','Portal Work Shift','Notes',
          'Portal Printed Identifiers','Portal Incident ID','Portal Email Threads')
    sender=message['from']['emailAddress']['address'].strip().lower()
    context=[sender,message.get('conversationId'),stamp]+[str(fields.get(k) or '') for k in keys]
    # Include manual office and field changes even when no due date was edited.
    # Empty optional columns must not invalidate earlier hold references.
    for name in ('Manager notes','Portal Project Note','Portal Field Instructions',
                 'Portal Field Audit','Portal Last Field Update','Portal Reassignment Audit',
                 'Portal Email Due Instruction','Portal Market','OLT or Job Address','Physical Address'):
        if fields.get(name):
            context.append([name,str(fields[name])])
    return _HOLD_WAITING+' Hold reference '+hashlib.sha256(json.dumps(context).encode()).hexdigest()[:20]+'.'


def _effective_time(message):
    """Use actual processing time for delayed deliveries, receipt time for historical replay."""
    stamps=[message['receivedDateTime']]
    if message.get('_intake_at'):
        stamps.append(message['_intake_at'])
    dates=[datetime.fromisoformat(str(t).replace('Z','+00:00')) for t in stamps]
    if any(not d.tzinfo for d in dates):
        raise ValueError('Missing time zone.')
    return max(dates).astimezone(ZoneInfo('America/New_York'))


def needs_window(message,item):
    """A request to arrange a cutover is work, but it is not a booked window."""
    if (item.get('type')!='CRQ' or item.get('planned_date') or item.get('incident_id')
            or item.get('_pending_order') or '_review_target' in item or not _trusted(message)
            or not item.get('pid') or not item.get('address') or not item.get('city')
            or not item.get('market') or _REPLY.match(str(message.get('subject') or ''))):
        return False
    note=_direct(message)
    if (not re.search(r'\b(?:when (?:do|would|can|should) (?:you|we) (?:want to |like to )?'
                      r'(?:schedule|set(?: up)?|book) (?:up )?(?:the |this |a )?(?:CRQ|cut ?over)'
                      r'|(?:need(?:s)?|require[sd]?) (?:a |the )?(?:CRQ|cut ?over) to be scheduled'
                      r'|(?:please |need to )schedule (?:the |a )?(?:CRQ|cut ?over))\b',note,re.I)
            or re.search(r"\b(?:not|never|don't|if|unless|cancel\w*|ignore|disregard|already|instead|"
                         r"incorrect|mistake|confirmed|on hold|reschedul\w*)\b",note,re.I)):
        return False
    # Ordinary intake validates the packet, location and phase before calling this.
    # Require an issued order, plan-backed site or the same PID and site in the subject.
    import operations_intake as op
    subject=str(message.get('subject') or '')
    in_subject=(re.search(r'(?<!\d)'+re.escape(str(item['pid']))+r'(?!\d)',subject)
                and any(op.normalized_address(match[0])==op.normalized_address(item['address'])
                        for match in re.finditer(r'\b'+assignments._STREET+r'\b',subject,re.I)))
    return bool(item.get('verified_work_package') or item.get('_ntp_confirmed')
                or item.get('_verified_work_order') or item.get('wo') or in_subject)


def check_window(message,item):
    """A stale or tentative appointment cannot create or replace a live work window."""
    from intake_guards import GuardReview
    if item.get('type')!='CRQ' or '_review_target' in item:
        return
    planned=item.get('planned_date')
    note=_direct(message)
    if planned and message.get('_intake_at'):
        try:
            if datetime.fromisoformat(str(planned)).date()<_effective_time(message).date():
                raise ValueError('Expired appointment')
        except (ValueError,TypeError,KeyError):
            raise GuardReview('The cutover date is missing or past. Verify a current window before dispatch.') from None
    if (_trusted(message) and ((_RESCHEDULE.search(note) and not planned)
            or (_UNCERTAIN.search(note) and re.search(r'\b(?:crq|cut ?over|window|reschedul\w*)\b',note,re.I)))):
        raise GuardReview('Schedule change without a confirmed window. Verify the cutover before dispatch.')


def _explicit_clearance(message,old,item,values,note):
    if (old.get('Portal Hold Reason')!=_HOLD_REASON or not old.get('Portal Email Updated At')
            or old.get('Portal Hold Waiting')!=_hold_reference(old,message,old['Portal Email Updated At'])
            or message.get('_direct_request') or _untrimmed(message)!=note
            or not re.fullmatch(r'(?:the |this )?hold (?:is |has been )?(?:lifted|released)[.,! ]+'
                                r'(?:please |you (?:can|may) )?(?:now )?(?:proceed|start work)'
                                r'(?: (?:with|on) this job)?[.!]?',note,re.I)
            or item.get('_outage_reply') or item.get('email_deadline') or message.get('hasAttachments')
            or old.get('Portal Job Type')!='Standard' or not old.get('Portal Intake Key')
            or any(old.get(k) for k in ('Portal Assigned At','Portal Claimed By','Assigned Technician',
                        'Portal Planned Date','Portal Field Document Review','Portal Job Type Audit',
                        'Portal Field Audit','Portal Last Field Update','Portal Reassignment Audit',
                        'Portal NOC Closed By','Date Started','Work Performed'))):
        return False
    try:
        received=_effective_time(message).date()
        if not old.get('Due Date') or datetime.fromisoformat(str(old['Due Date'])).date()<received:
            return False
    except (ValueError,TypeError,KeyError):
        return False
    return _hold_reference({**old,**values},message,old['Portal Email Updated At'])==old['Portal Hold Waiting']


def _top(message):
    raw = str((message.get('body') or {}).get('content') or '')
    return re.split(r'(?i)<div\b[^>]*\bid=["\x27]?(?:x_)?divRplyFwdMsg\b|<blockquote\b|'
                    r'<div\b[^>]*\bclass=["\x27](?:gmail_quote|yahoo_quoted|moz-cite-prefix)\b',raw,maxsplit=1)[0]


def _untrimmed(message):
    """The clearance must stand alone, even after a possible signature line."""
    raw=re.sub(r'</(?:div|li|tr)>|<hr\b[^>]*>', '\n', _top(message),flags=re.I)
    text=assignments.graph._plain_text(raw).replace('\r','').replace('**','')
    top=re.split(r'(?im)^[ \t]*(?:from[ \t]*:|on .+ wrote:|>|begin forwarded message:)',text,maxsplit=1)[0]
    return ' '.join(top.split()).replace('\u2019',"'")


def _direct(message):
    current = assignments.cover_note(dict(message,body={'content':_top(message)}))
    return ' '.join(current.split()).replace('\u2019',"'").strip()


def _trusted(message):
    return (assignments.trusted(message) and assignments.job_mailbox(message)
            and not message.get('isDraft') and not re.search(
                r'^(?:(?:re|fw|fwd):\s*|\[external\]\s*)*(?:automatic reply|out of office|undeliverable|delivery status notification)\b',
                str(message.get('subject') or '').strip(),re.I))


def is_change(message):
    """Allow actionable updates through the alert filter without treating them as assignments."""
    if not _trusted(message):
        return False
    note=_direct(message)
    return bool(_HOLD.search(note) or _RELEASE.search(note) or _READY.search(note)
                or _SCHEDULE.search(note) or _RESCHEDULE.search(note))


def validate_new(message,item):
    if not _trusted(message) or '_review_target' in item or item.get('_pending_order'):
        return
    note=_direct(message)
    if _HOLD.search(note):
        raise ValueError('Hold requested without a verified job. Confirm the affected site before dispatch.')
    if _RELEASE.search(note):
        raise ValueError('Hold release without a verified job. Confirm the existing record before dispatch.')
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
    item['_suppress_dispatch']=True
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
    import intake_guards as guards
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
    sites=guards.sites(subject)|guards.sites(note)
    # A cover note can add a unit omitted by the subject, or vice versa.
    # Never combine different streets or two distinct units.
    if len(sites)==2 and len({s[0] for s in sites})==1:
        sites={s for s in sites if s[1]}
    if (guards.site_conflict(old,item) or guards.city_conflict(old,subject,note)
            or (sites and (len(sites)!=1 or sites!=guards.sites(title)))):
        return False
    return bool((same_thread and message.get('conversationId') and old.get('Portal Intake Key'))
                or (sites and (pids or orders)) or (crq and crq in tickets))


def _clear(values,keys):
    for key in keys:
        values.pop(key,None)


def _day(text):
    month,day,year=map(int,re.split('[./]',text))
    return datetime(year if year>=100 else year+2000,month,day)


def _local_start(day,clock,zone):
    """Resolve the given clock first, then derive both date and shift in the service area."""
    hour=int(clock['hour'])
    if clock['meridian']:
        if not 1<=hour<=12:
            raise ValueError('Invalid hour')
        hour=hour%12+(12 if clock['meridian'].lower()=='p' else 0)
    wall=day.replace(hour=hour,minute=int(clock['minute']))
    eastern=ZoneInfo('America/New_York')
    zone=(zone or 'ET').upper().replace(' ','')
    if zone in ('ET','EDT','EST'):
        local=wall.replace(tzinfo=eastern)
        if local.utcoffset()!=local.replace(fold=1).utcoffset() or (zone!='ET' and zone!=local.tzname()):
            raise ValueError('Ambiguous local time')
        return local
    if zone in ('UTC','GMT','Z'):
        source=timezone.utc
    else:
        offset=re.fullmatch(r'(?:GMT|UTC)?([+-])(\d{1,2})(?::?(\d{2}))?',zone)
        if not offset or int(offset[3] or 0)>59:
            raise ValueError('Unsupported timezone')
        delta=timedelta(hours=int(offset[2]),minutes=int(offset[3] or 0))
        if delta>timedelta(hours=14):
            raise ValueError('Invalid offset')
        source=timezone(delta if offset[1]=='+' else -delta)
    return wall.replace(tzinfo=source).astimezone(eastern)


def _confirmed_start(note,match):
    """Distinguish a replacement appointment from a range spanning midnight."""
    if re.search(r'\b(?:or|either|alternatively|options?|maybe|instead|tbd)\b',note,re.I):
        raise ValueError('Unresolved choice')
    day=_day(match['date'])
    tail=note[match.end():]
    if match['move']:
        # "Rescheduled from A to B" names the superseded appointment first.
        previous=_CLOCK.match(tail)
        if previous:
            tail=tail[previous.end():]
        updated=re.match(r'\s+to\s+('+_DATE+r')',tail,re.I)
        if not updated:
            raise ValueError('No confirmed replacement date')
        day=_day(updated[1])
        tail=tail[updated.end():]
    start=_CLOCK.match(tail)
    if not start:
        raise ValueError('No start time')
    tail=tail[start.end():]
    zone=start['zone']
    span=_RANGE.match(tail)
    if span:
        finish=_CLOCK.match(tail,span.end())
        if not finish or bool(start['meridian'])!=bool(finish['meridian']):
            raise ValueError('Unclear start or end of window')
        tail=tail[finish.end():]
        zone=zone or finish['zone']
        end_day=_day(span['end']) if span['end'] else day
        if end_day<day or end_day>day+timedelta(days=1):
            raise ValueError('Conflicting window dates')
        _local_start(end_day,finish,finish['zone'] or zone)
    if (re.search(r'\b(?:'+_DATE+r'|\d{1,2}:\d{2}|\d{1,2}\s*[ap]\.?m\b)',tail,re.I)
            or re.match(r'^\s*[(]?(?:[+-]\d|[ap]\.?m\b|[A-Z]{2,5}\b|(?:central|pacific|mountain)\b)',tail)
            or re.search(r'\b(?:central|pacific|mountain|universal)\s+time\b',tail,re.I)):
        raise ValueError('Additional time, date or unrecognized timezone')
    return _local_start(day,start,zone)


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
        if _RESCHEDULE.search(note) or (uncertain and re.search(r'\b(?:crq|cut ?over|window)\b',note,re.I)):
            _clear(values,_PLAN)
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
        start=_confirmed_start(note,match)
        effective=_effective_time(message)
        if start.astimezone(timezone.utc)<effective.replace(second=0,microsecond=0).astimezone(timezone.utc):
            raise ValueError('Stale window')
    except (TypeError,ValueError,KeyError):
        _action(item,'Check the revised CRQ date, time and time zone. Existing schedule preserved.')
        return
    when=start.date()
    hour=start.hour
    values.update({'Portal Planned Date':when.isoformat(),'Due Date':when.isoformat(),
                   'Portal Work Shift':'Night' if hour<6 or hour>=18 else 'Day'})


def apply_followup(message,old,item,values,*,same_thread,closed):
    """Update only eligible operational fields before the existing atomic row write."""
    if '_review_target' in item or item.get('_pending_order'):
        return
    state=str(old.get('Status') or '').strip().casefold()
    held=state in ('on hold','held')
    if held:
        item['_suppress_dispatch']=True
    if (closed or old.get('Done') or old.get('Date Completed') or old.get('Portal Billing Status')
            or re.search(r'\b(?:closed|removed|resolved|withdrawn|declined)\b',str(old.get('Status') or ''),re.I)):
        item['_suppress_dispatch']=True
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
    pause=bool(_HOLD.search(note))
    release=bool(_RELEASE.search(note))
    if pause or release:
        item['_suppress_dispatch']=True
        # A change of status cannot also retitle the job, transfer identifiers
        # or authorize a schedule inherited from quoted mail.
        changed=any(str(v or '')!=str(old.get(k) or '') for k,v in values.items())
        values.clear()
        if changed:
            _action(item,'The hold instruction also changes job details. Verify the original job before dispatch.')
            return
    if not new or not verified:
        if 'Portal Email Due Date' in values:
            _clear(values,_DEADLINE)
        if old.get('Portal Job Type')=='CRQ':
            _clear(values,_PLAN)
        if new and (pause or release or _READY.search(note) or item.get('email_deadline')
                    or _SCHEDULE.search(note) or _RESCHEDULE.search(note)):
            _action(item,'Job change could not be matched to the confirmed site. Check the current message before dispatch.')
        return
    if pause:
        if (same_thread and old.get('Portal Intake Key') and state in ('','available','new','unassigned','not started')
                and old.get('Portal Job Type') in ('Standard','Project')
                and not any(old.get(k) for k in ('Portal Assigned At','Portal Claimed By','Assigned Technician',
                                                 'Portal Hold Reason','Portal Hold Waiting','Portal Planned Date',
                                                 'Portal Field Audit','Portal Last Field Update','Portal NOC Closed By',
                                                 'Date Started','Work Performed'))
                and not locked and not item.get('_outage_reply') and not release and not _READY.search(note)
                and not (_UNCERTAIN.search(note) or re.search(
                    r"\b(?:don't|do not|never) (?:hold|pause|stop|put|place|keep)\b",note,re.I))):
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
    if release:
        _action(item,'Verify the requested hold release against the current job and office instructions before dispatch.')
        return
    if held and (_READY.search(note) or item.get('_funding_evidence') or item.get('_ntp_confirmed')):
        if not (_UNCERTAIN.search(note) or re.search(r"\b(?:not|never|don't|cannot|can't|still on hold)\b",note,re.I)):
            _action(item,'A hold may be ready for release. Check the current instructions and clear the hold in the office before dispatch.')
    if old.get('Portal Job Type')=='CRQ':
        _schedule(message,old,item,values,note,verified,locked or held)
