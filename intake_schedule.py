"""Apply carrier appointments to one verified job, preserving office decisions."""
import json
import re

import intake_assignment as assignments
import intake_calendar_window as calendar
from intake_guards import GuardReview, city_key

_HOLDS = {
    ('The CRQ work window has not been scheduled.',
     'Graycliff to provide the assigned CRQ number and confirm the work window.'),
    ('A maintenance window has been requested but is not confirmed.',
     'Obtain the approved CRQ and work window before dispatch.'),
}
_CONFLICT = 'Appointment differs from the job, work site or printed plan. Verify the CRQ before scheduling.'
_REVIEW = 'Confirmed CRQ received. Check the existing plan, status and hold before scheduling. No schedule or crew changed.'


def _valid(condition):
    if not condition:
        raise GuardReview(_CONFLICT)


def _check_map(evidence, window):
    import operations_intake as op
    _valid(isinstance(evidence,dict))
    for key in ('pid','crq_id'):
        _valid(not evidence.get(key) or str(evidence[key])==window[key])
    if evidence.get('address'):
        _valid(op.normalized_address(evidence['address'])==op.normalized_address(window['address']))
    if evidence.get('city'):
        _valid(city_key(evidence['city'])==city_key(window['city']))


def recognize(store,message,item,linked,documents):
    """Use the standard job matcher. A forwarded invitation cannot pick a different row on retry."""
    import operations_intake as op
    try:
        window=calendar.extract(message)
    except ValueError as exc:
        raise GuardReview(str(exc)) from None
    if not window:
        return
    if getattr(documents,'unavailable',0):
        raise op.IncompleteIntakeEvidence('Check the unreadable attachment before applying a CRQ schedule.')
    _check_map(item.get('printed_identifiers') or {},window)
    _check_map(item,window)
    _valid(message.get('receivedDateTime') and not item.get('incident_id') and not item.get('_outage_reply'))
    market=assignments.market(window['city'])
    _valid(market in op.AREA and window['state']=='SC' and item.get('market') in (None,'',market))
    item.update(crq_id=window['crq_id'],pid=window['pid'],address=window['address'],market=market)
    # The generic parser may already have populated the municipality. A project can list
    # only the market as its city. Check the full location separately on the chosen row.
    match=op.locate(store,dict(item,city=''),linked) or linked
    if match:
        _valid(not linked or (match[1],match[2]['id'])==(linked[1],linked[2]['id']))
        _check_target(match,window)
        item['_calendar_target']=(match[1],match[2]['id'])
        item['city']=str(match[3].get('City') or '')
    else:
        # Existing scope, dispatch and withdrawal guards still govern new work.
        _valid(item.get('type')=='CRQ' and not item.get('calendar_road_only'))
        item.update(city=window['city'],planned_date=window['dates'][0],work_shift=window['shift'])
        item['_calendar_target']=None
        # Some HTML readers strip angle-bracket email addresses from plain text.
        # Accept a carrier invitation forwarded by the contractor to the jobs
        # mailbox only when it explicitly assigns field work to that contractor.
        sender=str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '')
        carrier=calendar._plain(str((message.get('body') or {}).get('content') or ''))
        instruction=' '.join(re.split(r'(?im)^where\s*:',carrier)[-1].split())
        if (re.fullmatch(r'[^@\s]+@graycliffent\.com',sender,re.I)
                and re.search(r'\bGraycliff will (?:audit|replace|splice|repair|install|perform|cut over)\b',instruction,re.I)):
            item['_carrier_work']=True
    item['_calendar_window']=window


def _check_target(match,window):
    import operations_intake as op
    market,_,_,old=match
    kind=old.get('Portal Job Type')
    _valid(kind in ('Project','CRQ') and assignments.market(window['city'])==market
           and str(old.get('Portal Project ID') or '')==window['pid']
           and old.get('Portal CRQ ID') in (None,'',window['crq_id']))
    try:
        _check_map(json.loads(str(old.get('Portal Printed Identifiers') or '{}')),window)
    except (TypeError,json.JSONDecodeError):
        raise GuardReview(_CONFLICT) from None
    street=re.sub(r'^\d{7,12}\s*·\s*','',str(old.get('Task Name') or '').strip(),count=1)
    road=re.sub(r'^\d+\s+block\s+of\s+','',window['address'],flags=re.I)
    block=(kind=='Project' and road!=window['address']
           and op.normalized_address(street)==op.normalized_address(road))
    _valid(block or op.normalized_address(street)==op.normalized_address(window['address']))
    city=city_key(old.get('City'))
    _valid(not city or city==city_key(window['city']) or (block and city==city_key(market)))


def revalidate(message,item,found):
    window=item.get('_calendar_window')
    if not window:
        return
    _valid(item['_calendar_target']==((found[1],found[2]['id']) if found else None))
    try:
        _valid(calendar.extract(message)==window)
    except ValueError:
        raise GuardReview('The CRQ appointment is stale or changed. Confirm a current work window.') from None
    if found:
        _check_target(found,window)


def _office_lock(old,window):
    # An edit to the title or notes alone is not a scheduling decision.
    if old.get('Portal Office Due Date') or old.get('Portal Planned Date'):
        return True
    audit=str(old.get('Portal Planning Audit') or '').strip()
    if not audit:
        return False
    records=[line for line in audit.splitlines() if line.strip().startswith('{')]
    if not records or len(records)!=audit.count('Office planning edit |'):
        return True
    for line in records:
        try:
            event=json.loads(line)
            before,after=event['before'],event['after']
            if (before['planned'] or after['Portal Planned Date'] or after.get('Portal Office Due Date')
                    or (before.get('shift')!=after.get('Portal Work Shift')
                        and after.get('Portal Work Shift')!=window['shift'])):
                return True
        except (KeyError,TypeError,ValueError):
            return True
    return False


def marker(window):
    return '{} | {} | {}-{} ET'.format(window['crq_id'],', '.join(window['dates']),window['start'],window['end'])


def apply(message,item,old,values,*,newer,closed):
    """One atomic row mutation. No crew dispatch, project expansion or new receipt on a follow-up."""
    w=item['_calendar_window']
    first,last=w['dates'][0],w['dates'][-1]
    heading=marker(w)
    notes=str(old.get('Notes') or values.get('Notes') or '')
    existing=bool(old)
    if existing:
        item['_suppress_dispatch']=True
        # Never inherit an inferred date, identifier or address change on blocked mail.
        values.clear()
        if (notes.splitlines()[:1]==[heading] and old.get('Portal Planned Date')==first
                and old.get('Portal Work Shift')==w['shift'] and old.get('Portal CRQ ID')==w['crq_id']):
            return
        state=str(old.get('Status') or '').strip().casefold()
        held=state in ('held','on hold')
        reason=(old.get('Portal Hold Reason') or '',old.get('Portal Hold Waiting') or '')
        import intake_formats
        if (not newer or closed or item.get('_office_action') or _office_lock(old,w)
                or not intake_formats.newer_source(message['receivedDateTime'],old.get('Portal Last Field Update'))
                or state not in ('','available','new','unassigned','not started','held','on hold')
                or any(old.get(key) for key in ('Done','Date Completed','Date Started','Portal Billing Status',
                        'Portal Claimed By','Assigned Technician','Portal Assigned At','Work Performed','Portal NOC Closed By'))
                or (held and (reason not in _HOLDS or old.get('Portal Job Type')!='CRQ'))
                or (not held and any(reason)) or re.match(r'^CRQ\d+ \| ',notes,re.I)):
            item['_office_action']=item.get('_office_action') or _REVIEW
            return
        if held:
            audit=str(old.get('Portal Field Audit') or '')
            event='Work window received | Portal intake | '+message['receivedDateTime']+'\n'+heading+'. Scheduling hold cleared. No crew assigned.'
            audit=(audit+'\n'+event).strip()
            if len(audit)>3900:
                item['_office_action']=_REVIEW
                return
            values.update({'Status':'Available','Portal Hold Reason':'','Portal Hold Waiting':'','Portal Field Audit':audit})
    site=', '.join([w['address'],w['city'],w['state']])
    scope=' '.join(str(message['subject']).split())
    text=(heading+'\n'+site+'\n'+('Window applies only to: '+scope+'\n' if existing else '')+'\n'+notes)
    if len(text)>3900:
        raise GuardReview('The office notes are full. Preserve the original notes when adding the CRQ window.')
    values.update({'Portal CRQ ID':w['crq_id'],'Portal Planned Date':first,'Portal Work Shift':w['shift'],
                   'City':w['city'],'Notes':text})
    if (str(old.get('Due Date') or '').strip().casefold() in ('','crq')
            and not any(old.get(k) or values.get(k) for k in ('Portal Email Due Date','Portal NTP Due Date'))):
        values['Due Date']=last
    item['_calendar_applied']=True
    item['_schedule_released']=values.get('Status')=='Available'
