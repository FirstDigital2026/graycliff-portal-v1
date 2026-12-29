"""Read-only rotation checks and office decisions for existing holds."""
from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

import intake_assignment as assignments
from intake_order_evidence import _issued_sites, _market
import intake_evidence as evidence
import graph_import as graph

_AREAS = ('Florence','Columbia')
_NAME = 'Graycliff On Call Rotation'
_OFF = 'explicitly marked Not On Call'
_GAP = 'no on-call shift'
_OVERLAP = 'overlapping on-call shifts'
_BAD = 'incomplete technician or invalid on-call email'
_INVALID = 'invalid rotation dates'
_FAILURE = 'on-call schedule unavailable'


def _eastern(at):
    local = ZoneInfo('America/New_York')
    if at is None:
        return datetime.now(local)
    return at.astimezone(local) if at.tzinfo else at.replace(tzinfo=local)


def _roster(store):
    import operations_intake as op
    sheets = [s for s in store.list_sheets() if s.get('name')==_NAME]
    if len(sheets)!=1:
        return [],'multiple on-call schedules' if sheets else 'missing on-call schedule'
    sheet = store.get_sheet(sheets[0]['id'],force=True)
    return [op.vals(sheet,r) for r in sheet['rows']],''


def _local_date(row,key):
    try:
        value=datetime.fromisoformat(str(row.get(key) or '').strip())
        return value if value.tzinfo is None else None
    except (TypeError,ValueError):
        return None


def _unrelated(start,end,instant):
    """Only disregard malformed dates when they cannot affect this assignment."""
    if instant is None:
        return False
    if start is not None and end is not None:
        # For reversed dates, consider both possible orders.
        return instant<min(start,end) or instant>max(start,end)
    return bool((start and instant<start) or (end and instant>=end))


def _intervals(rows,market,*,instant=None):
    windows = []
    error = ''
    for row in rows:
        if str(row.get('Area') or '').strip().casefold()!=market.casefold():
            continue
        start,end = _local_date(row,'Start Date'),_local_date(row,'End Date')
        if start is None or end is None or end<=start:
            if not _unrelated(start,end,instant):
                error = _INVALID
            continue
        name = str(row.get('Technician') or '').strip()
        email = str(row.get('Email') or '').strip()
        off = str(row.get('Not On Call') or '').strip().casefold()
        issue = ''
        if off in ('yes','true','1'):
            issue = _OFF
        elif (off not in ('','no','false','0') or not name or name.casefold()=='not on call'
              or not re.fullmatch(r"[\w.+%-]+@(?:[\w-]+\.)+[a-z]{2,63}",email,re.I)):
            issue = _BAD
        windows.append((start,end,issue,name,email))
    return windows,error


def _current(windows,instant):
    active = [w for w in windows if w[0]<=instant<w[1]]
    if len(active)!=1:
        return (_OVERLAP if active else _GAP),None
    return active[0][2],active[0]


def assign_on_call(store, market, values, *, at=None):
    """An outage must still save when the rotation itself is unavailable."""
    try:
        rows,issue = _roster(store)
        if not issue:
            now = _eastern(at)
            windows,issue = _intervals(rows,market,instant=now.replace(tzinfo=None))
        if not issue:
            issue,shift = _current(windows,now.replace(tzinfo=None))
        if not issue:
            values.update({'Portal Claimed By':shift[4],'Assigned Technician':shift[3],
                           'Portal Assigned At':now.astimezone(timezone.utc).isoformat(),'Status':'Assigned'})
            return ''
    except Exception:
        issue = _FAILURE
    return f'{market} outage saved unassigned ({issue}). Confirm coverage and contact a technician now.'


def _assignment(values):
    name=' '.join(str(values.get('Assigned Technician') or '').split()).casefold()
    email=str(values.get('Portal Claimed By') or '').strip().casefold()
    stamp=datetime.fromisoformat(str(values.get('Portal Assigned At') or '').replace('Z','+00:00'))
    if not name or not email or stamp.tzinfo is None:
        raise ValueError('Incomplete automatic assignment.')
    return name,email,stamp.astimezone(timezone.utc)


def automatic_dispatch_issue(store,market,expected,current,*,at=None):
    """Recheck an automatic assignment before its first push. Never change a claim."""
    try:
        name,email,assigned=_assignment(expected)
        if _assignment(current)!=(name,email,assigned):
            return 'The outage assignment changed before phone notification. Confirm the technician was reached.'
        rows,issue=_roster(store)
        if not issue:
            now=_eastern(at)
            instant=now.replace(tzinfo=None)
            windows,issue=_intervals(rows,market,instant=instant)
        if not issue:
            issue,shift=_current(windows,instant)
        if not issue:
            original=_eastern(assigned).replace(tzinfo=None)
            if (assigned<=now.astimezone(timezone.utc) and shift[0]<=original<shift[1]
                    and name==' '.join(shift[3].split()).casefold() and email==shift[4].casefold()):
                return ''
            issue='on-call shift changed'
    except Exception:
        issue='assignment or current shift could not be verified'
    return f'Outage phone notification paused ({issue}). Verify the assignment and contact the technician now.'


def _unknown_area(row):
    area=str(row.get('Area') or '').strip().casefold()
    if area in {m.casefold() for m in _AREAS}:
        return False
    # Ignore empty rows and default checkbox values.
    return bool(area or any(str(row.get(k) or '').strip() for k in ('Start Date','End Date','Technician','Email'))
                or str(row.get('Not On Call') or '').strip().casefold() in ('yes','true','1'))


def coverage_alerts(store, *, at=None, lookahead_hours=24):
    """Check scheduled shifts for errors. Neither market requires continuous coverage."""
    try:
        now = _eastern(at)
        upper = (now.astimezone(timezone.utc)+timedelta(hours=lookahead_hours)).astimezone(now.tzinfo)
        now,upper = now.replace(tzinfo=None),upper.replace(tzinfo=None)
        rows,issue = _roster(store)
    except Exception:
        return [('rotation-unavailable','The on-call schedule could not be checked. Verify both service areas.')]
    if issue:
        return [('rotation-'+issue, f'Check both service areas ({issue}).')]
    alerts = []
    if any(_unknown_area(row) for row in rows):
        alerts.append(('rotation-unknown-area','Check the rotation for a missing or unrecognized service area.'))
    for market in _AREAS:
        windows,error = _intervals(rows,market)
        if error:
            alerts.append((f'rotation-{market}-dates',f'Check {market} for {error}.'))
        # Check every boundary for overlapping or invalid shifts. An empty
        # interval is normal. An actual unassigned outage has its own alert.
        bounds = {t for w in windows for t in w[:2]}
        prior = max((t for t in bounds if t<=now),default=None)
        previous = ''
        for boundary in [now]+sorted(t for t in bounds if now<t<=upper):
            problem,_ = _current(windows,boundary)
            if problem!=previous and problem not in ('',_OFF,_GAP):
                start = prior if boundary==now else boundary
                stamp = start.isoformat(timespec='minutes') if start else 'open'
                when = 'now' if boundary==now else boundary.strftime('from %b %d at %H:%M Eastern')
                alerts.append((f'rotation-{market}-{problem}-{stamp}',
                               f'Check {market} coverage {when} ({problem}).'))
            previous = problem
    return alerts


_RELEASE = re.compile(
    r"\b(?:please (?:proceed|start work)|(?:you|your team) (?:can|may) (?:proceed|start|go ahead)|"
    r"(?:job|work|order|this|it) (?:is|has been) (?:now )?(?:released|off hold|cleared to proceed)|"
    r"(?:go ahead|green light) (?:and |to )?(?:start|proceed|splice)|hold (?:has been |is )?lifted)\b",re.I)
_STOP = re.compile(
    r"\?|\b(?:if|until|once|not|never|can't|don't|cannot|pending|when|tentative|awaiting|"
    r"cancel\w*|stop|wait|withdrawn|incorrect|rejected|previously|ignore|disregard|still on hold)\b",re.I)


_FUNDING = 'Awaiting funding approval and the NTP.'


def _site(title):
    return str(title or '').split('·')[-1].strip()


def funding_evidence(message, linked, documents, attachments):
    """Recognize a new matching printed NTP even if a reply only says 'attached'."""
    import operations_intake as op
    if (not linked or not assignments.trusted(message) or not assignments.job_mailbox(message)
            or not message.get('conversationId')):
        return False
    market,_,_,old = linked
    if (str(old.get('Status') or '').strip().lower()!='on hold' or old.get('Portal Hold Reason')!=_FUNDING
            or old.get('Portal Work Order') or not old.get('City')):
        return False
    forms = [(name,text) for name,text in documents if assignments.FORM_IDS.search(text)]
    if len(forms)!=1 or forms[0][0] not in {a.get('name') for a in attachments if not a.get('isInline')}:
        return False
    text = forms[0][1]
    ids = {m.groups() for m in assignments.FORM_IDS.finditer(text)}
    sites = set(_issued_sites(text))
    if len(ids)!=1 or len(sites)!=1 or not all(re.search(field,text,re.I|re.M) for field in (
            r'^[ \t]*WORK[ \t]+ORDER[ \t]*\r?$',r'\bVendor\s+Name\s*:\s*Graycliff\s+Enterprises?\b',
            r'\bIssued\s+By\s*:',r'\bWork\s+Order\s+Details\s*:',r'\bEst\.?\s*Completion\s*:')):
        return False
    pid,wo = ids.pop()
    street,city,state = sites.pop()
    if (old.get('Portal Project ID') and str(old['Portal Project ID'])!=pid
            or _market(city,state)!=market or city.casefold()!=str(old['City']).strip().casefold()
            or op.normalized_address(street)!=op.normalized_address(_site(old.get('Task Name')))
            or not graph._extract_work_order_document(forms,wo).get('due_date')):
        return False
    try:
        printed = evidence.printed_identifiers(documents,street,{'pid':pid,'wo':wo},attachments)
    except ValueError:
        return False
    return (not printed.get('crq_id') and printed.get('pid',pid)==pid and printed.get('wo',wo)==wo
            and op.normalized_address(printed.get('address') or street)==op.normalized_address(street)
            and (printed.get('city') or city).casefold()==city.casefold())


def release_notice(message, old, item, *, same_thread):
    """Surface new evidence to the office. Do not authorize, release or dispatch."""
    import operations_intake as op
    if (str(old.get('Status') or '').strip().casefold()!='on hold'
            or not assignments.trusted(message) or not assignments.job_mailbox(message)
            or item.get('_pending_order') or '_review_target' in item or old.get('Done')
            or old.get('Portal Billing Status') or old.get('Date Completed')):
        return ''
    reason = str(old.get('Portal Hold Reason') or '')
    try:
        def stamp(t):
            return datetime.fromisoformat(str(t).replace('Z','+00:00'))
        received = stamp(message['receivedDateTime'])
        if old.get('Portal Email Updated At') and received<=stamp(old['Portal Email Updated At']):
            return ''
    except (KeyError,TypeError,ValueError):
        return ''
    note = ' '.join(assignments.cover_note(message).split()).replace('\u2019',"'")
    if (_STOP.search(note) or not assignments.assignment_allowed(message.get('subject',''),note)
            or op.OTHER_CUSTOMER.search(note)):
        return ''
    title = str(old.get('Task Name') or '')
    site = op.normalized_address(_site(title))
    incoming = op.normalized_address(item.get('address') or '')
    matching_id = any(old.get(c) and item.get(k) and str(old[c])==str(item[k]) for k,c in
                      (('pid','Portal Project ID'),('wo','Portal Work Order'),('crq_id','Portal CRQ ID')))
    if (not site or (incoming and incoming not in {site,op.normalized_address(title)})
            or (not incoming and not matching_id)
            or (item.get('city') and old.get('City')
                and item['city'].casefold()!=str(old['City']).casefold())
            or any(old.get(field) and item.get(k) and str(old[field])!=str(item[k])
                   for k,field in (('pid','Portal Project ID'),('wo','Portal Work Order'),('crq_id','Portal CRQ ID')))):
        return ''
    if ((same_thread and message.get('conversationId') or (matching_id and incoming))
            and _RELEASE.search(note)):
        return 'New release instructions received. Verify and clear the hold in the office before dispatch.'
    if (reason==_FUNDING and not old.get('Portal Work Order') and (
            (same_thread and item.get('_funding_evidence')) or (item.get('_ntp_confirmed')
            and item.get('pid') and item.get('wo') and item.get('city') and old.get('City')
            and item.get('ntp_due') and incoming))):
        return 'Matching NTP received. Verify funding and clear the hold in the office before dispatch.'
    return ''
