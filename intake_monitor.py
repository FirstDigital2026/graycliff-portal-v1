"""Independent mailbox, source retention, dispatch and acknowledgment checks.

Only the live intake owner schedules this pass. It may notify the office.
It cannot create jobs, release holds, move mail or send customer receipts.
"""

import hashlib
import json
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, urlencode

import graph_import as graph
import intake_alerts as alerts
import intake_coverage as coverage
import intake_receipt as receipts


def _setup(db):
    alerts.initialize(db)
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS intake_warnings
            (key TEXT PRIMARY KEY, subject TEXT, reason TEXT, job TEXT, checked REAL DEFAULT 0)""")
        c.execute("""CREATE TABLE IF NOT EXISTS intake_inspections
            (key TEXT PRIMARY KEY, checked REAL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS intake_conditions
            (name TEXT PRIMARY KEY, generation INTEGER NOT NULL, active INTEGER NOT NULL, warning TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS intake_dispatch_checks
            (job TEXT PRIMARY KEY, source TEXT NOT NULL, assigned TEXT NOT NULL,
             email TEXT NOT NULL, technician TEXT NOT NULL, outcome TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS intake_held_sources
            (job TEXT PRIMARY KEY, source TEXT NOT NULL, released REAL)""")


def office_delivery_issues(db, *, limit=20):
    """Local read only. Caller must enforce the office recipient's identity.

    Never surface a sender, source key, message text or transport exception.
    The delivery incident stays visible even if its own email also bounces.
    """
    limit=max(1,min(int(limit),100))
    items=[]
    with db() as c:
        tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'intake_inspections' in tables and c.execute(
                "SELECT 1 FROM intake_inspections WHERE key='incident:office-delivery'").fetchone():
            items.append(dict(state='returned',kind='delivery',jobKey='',
                              summary='An office alert was returned or delayed. Check delivery reports and the intake queue.'))
        if not {'intake_office_alerts','intake_alert_attempts','intake_warnings'}<=tables:
            return items
        rows=c.execute("""WITH keys(k) AS (
                SELECT key FROM intake_warnings UNION SELECT message_key FROM intake_alert_attempts)
            SELECT k,a.state,COALESCE(NULLIF(w.job,''),t.job,'') FROM keys
            LEFT JOIN intake_office_alerts a ON a.message_key=k
            LEFT JOIN intake_alert_attempts t ON t.message_key=k
            LEFT JOIN intake_warnings w ON w.key=k
            WHERE COALESCE(a.state,'') NOT IN ('Verified in Sent Items','Superseded')
              AND k NOT LIKE 'incident:office-delivery:%'
              AND (COALESCE(a.state,'') NOT IN ('Sending','Accepted') OR COALESCE(t.started,0)<=?)
            ORDER BY CASE WHEN k LIKE 'action:%' OR k LIKE 'dispatch:%' OR k LIKE 'technician:%' THEN 0 ELSE 1 END,
                     COALESCE(t.started,w.checked) DESC,k LIMIT ?""",(time.time()-180,limit-len(items)))
        for key,state,job in rows:
            kind='intake'
            if key.startswith(('dispatch:','action:','technician:')):
                kind='dispatch'
            elif key.startswith('receipt:'):
                kind='receipt'
            elif key.startswith('delivery:'):
                kind='delivery'
            elif re.fullmatch('[0-9a-f]{64}',key):
                kind='review'
            if state=='Rejected':
                label,summary='rejected','Outlook rejected an office alert. Check the current intake status.'
            elif state:
                label,summary='unverified','Office alert delivery is unconfirmed. Check Sent Items and the current job.'
            else:
                label,summary='pending','An office alert is waiting to send. Check the intake queue.'
            if not re.fullmatch(r'(florence|columbia):[0-9]+',job):
                job=''
            items.append(dict(state=label,kind=kind,jobKey=job,summary=summary))
    return items


def _retire(c,key):
    # Never re-post a definitively rejected alert after its condition clears.
    # Uncertain sends remain available for reconciliation, never a second POST.
    c.execute("UPDATE intake_office_alerts SET state='Superseded' WHERE message_key=? AND state='Rejected'",(key,))
    c.execute("""DELETE FROM intake_warnings WHERE key=? AND NOT EXISTS (
              SELECT 1 FROM intake_office_alerts WHERE message_key=? AND state IN
              ('Sending','Accepted','Delivery could not be confirmed'))""",(key,key))


def _conditions(db,group,problems,*,complete=True):
    """Alert once until resolution. A recurrence is a different incident."""
    prefix=group+'/'
    current=set()
    with db() as c:
        active={name for name, in c.execute(
            'SELECT name FROM intake_conditions WHERE active=1 AND name LIKE ?',(prefix+'%',))}
        for key,(subject,reason,job) in problems.items():
            name=prefix+key
            active.discard(name)
            old=c.execute('SELECT generation,active,warning FROM intake_conditions WHERE name=?',(name,)).fetchone()
            if old and old[1]:
                warning=old[2]
            else:
                generation=old[0]+1 if old else 1
                warning=key if generation==1 else key+':repeat:'+str(generation)
                c.execute('INSERT OR REPLACE INTO intake_conditions VALUES (?,?,1,?)',(name,generation,warning))
                c.execute('INSERT OR IGNORE INTO intake_warnings(key,subject,reason,job) VALUES (?,?,?,?)',
                          (warning,str(subject or '')[:250],reason[:450],job))
            current.add(warning)
            if group=='assignment' or key.startswith('missing-window:'):
                # A missing assignee can become a phone verification issue
                # with the same source, even before the first board scan.
                c.execute('UPDATE intake_warnings SET subject=?,reason=?,job=? WHERE key=?',
                          (str(subject or '')[:250],reason[:450],job,warning))
        for name in active if complete else ():
            warning=c.execute('SELECT warning FROM intake_conditions WHERE name=?',(name,)).fetchone()[0]
            _retire(c,warning)
            c.execute('UPDATE intake_conditions SET active=0 WHERE name=?',(name,))
    return current


def _warn(db,key,subject,reason,job=''):
    with db() as c:
        c.execute('INSERT OR IGNORE INTO intake_warnings(key,subject,reason,job) VALUES (?,?,?,?)',
                  (key,str(subject or '')[:250],str(reason)[:450],job))


def _dispatch_current(c,key,job,reason,jobs):
    """Only a full board scan can validate a delayed dispatch instruction."""
    values=jobs.get(job)
    if not values:
        return False
    v=values[0]
    status=_norm(v.get('Status'))
    if (v.get('Date Completed') or v.get('Portal Original Job Key')
            or _norm(v.get('Archived')) in ('true','yes','1','checked')
            or status in ('deleted','archived','dismissed')):
        return False
    # Other action alerts include legitimate hold/release instructions.
    assignment=(key.startswith(('dispatch:','technician:')) or
                re.search('outage saved unassigned|outage assignment is missing|phone (?:delivery|alert|acceptance)',reason,re.I))
    if not assignment:
        return status=='on hold' or receipts._active(job.split(':')[0],v)
    if not receipts._active(job.split(':')[0],v) or status=='hold':
        return False
    return bool(c.execute("""SELECT 1 FROM intake_conditions WHERE active=1 AND
                            name LIKE 'assignment/%' AND warning=?""",(key,)).fetchone())


def _deliver(db,token,key,stats,*,jobs=None,initial=False):
    # Claim this attempt before remote I/O. A second worker cannot start a
    # parallel send. Uncertain outcomes only get read-only Sent Items checks.
    with db() as c:
        now=time.time()
        dispatch=key.startswith(('action:','dispatch:','technician:'))
        if dispatch and jobs is None:
            row=c.execute("""SELECT w.checked, a.state FROM intake_warnings w LEFT JOIN intake_office_alerts a
                             ON a.message_key=w.key WHERE w.key=?""",(key,)).fetchone()
            if not row or (row[1] in (None,'Rejected') and not (initial and row[0]==0 and not row[1])):
                return
        if not c.execute('UPDATE intake_warnings SET checked=? WHERE key=? AND checked<?',
                         (now,key,now-180)).rowcount:
            return
        subject,reason,job=c.execute('SELECT subject,reason,job FROM intake_warnings WHERE key=?',(key,)).fetchone()
    state=alerts.status(db,key)
    if state!='Verified in Sent Items' and alerts.already_sent(token,key):
        with db() as c:
            c.execute("INSERT OR REPLACE INTO intake_office_alerts VALUES (?,'Verified in Sent Items')",(key,))
        state='Verified in Sent Items'
    if state=='Verified in Sent Items':
        with db() as c:
            c.execute('DELETE FROM intake_warnings WHERE key=?',(key,))
    elif state=='Superseded':
        with db() as c:
            _retire(c,key)
    elif not state or state=='Rejected':
        if dispatch and jobs is not None:
            with db() as c:
                if not _dispatch_current(c,key,job,reason,jobs):
                    if not stats.get('unavailableBoards'):
                        _retire(c,key)
                    return
        result=alerts.notify(db,token,key,subject,reason,job_key=job,retry_verified=state=='Rejected')
        if result=='Accepted':
            stats['officeAlertsSent']=stats.get('officeAlertsSent',0)+1
    elif state in ('Sending','Accepted'):
        with db() as c:
            c.execute("""UPDATE intake_office_alerts SET state='Delivery could not be confirmed'
                         WHERE message_key=? AND state=? AND NOT EXISTS
                         (SELECT 1 FROM intake_alert_attempts WHERE message_key=? AND started>?)""",(key,state,key,now-180))


def report(db,token,stats,key,subject,reason,job=''):
    try:
        _setup(db)
        _warn(db,key,subject,reason,job)
        if token:
            _deliver(db,token,key,stats,initial=True)
    except Exception:
        stats['alertCheckErrors']=stats.get('alertCheckErrors',0)+1


def _flush(db,token,stats,*,jobs=None):
    with db() as c:
        # A worker can stop after reserving a direct alert and before the
        # ledger is updated. Reconcile even when no warning was ever queued.
        c.execute("""INSERT OR IGNORE INTO intake_warnings(key,subject,reason,job,checked)
                     SELECT a.message_key,'Office alert','Confirm delivery in Sent Items.',COALESCE(t.job,''),COALESCE(t.started,0)
                     FROM intake_office_alerts a LEFT JOIN intake_alert_attempts t ON a.message_key=t.message_key
                     WHERE a.state IN ('Sending','Delivery could not be confirmed')
                        OR (a.state='Accepted' AND t.message_key IS NOT NULL)""")
        keys=c.execute('''SELECT w.key FROM intake_warnings w
                 LEFT JOIN intake_office_alerts a ON w.key=a.message_key
                 WHERE w.checked<? AND COALESCE(a.state,'') NOT IN ('Verified in Sent Items','Superseded')
                 AND (? OR COALESCE(a.state,'') NOT IN ('','Rejected') OR
                     (w.key NOT LIKE 'action:%' AND w.key NOT LIKE 'dispatch:%' AND w.key NOT LIKE 'technician:%'))
                 ORDER BY w.checked,w.key LIMIT 12''',(time.time()-180,jobs is not None)).fetchall()
    for key, in keys:
        try:
            _deliver(db,token,key,stats,jobs=jobs)
        except Exception:
            stats['alertCheckErrors']=stats.get('alertCheckErrors',0)+1
    with db() as c:
        c.execute("""DELETE FROM intake_warnings WHERE key IN
                     (SELECT message_key FROM intake_office_alerts WHERE state IN ('Verified in Sent Items','Superseded'))""")
        stats['officeAlertsPending']=c.execute('SELECT COUNT(*) FROM intake_warnings').fetchone()[0]
    # Sent Items indexing lag is not a failed office notification.
    stats['officeDeliveryIssues']=len(office_delivery_issues(db,limit=100))


def _service(db,kind,reason):
    # One warning per incident. Clear the occurrence only on a healthy pass.
    key='incident:'+kind
    with db() as c:
        if not reason:
            prior=c.execute('SELECT checked FROM intake_inspections WHERE key=?',(key,)).fetchone()
            if prior:
                c.execute("""UPDATE intake_warnings SET subject='Automatic intake resumed',
                        reason=reason||' The latest check recovered. Check work received during the interruption.'
                        WHERE key=? AND checked=0""",(key+':'+str(int(prior[0])),))
                c.execute('DELETE FROM intake_inspections WHERE key=?',(key,))
            return
        c.execute('INSERT OR IGNORE INTO intake_inspections VALUES (?,?)',(key,time.time()))
        stamp=c.execute('SELECT checked FROM intake_inspections WHERE key=?',(key,)).fetchone()[0]
    _warn(db,key+':'+str(int(stamp)),'Check automatic job intake',reason)


def interrupted(db,token,stats):
    try:
        _setup(db)
        _service(db,'poll','Mailbox processing stopped before completion. Check the inbox, intake history and any partial saves before retrying.')
        if token:
            _flush(db,token,stats)
    except Exception:
        print('Office intake alert deferred. Check the intake monitor.',flush=True)


def _date(value):
    try:
        stamp=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (TypeError,ValueError,OverflowError):
        return None


_REPORT=re.compile(r'^(?:\[EXTERNAL\]\s*)*(?:undeliverable|delivery (?:has failed|failure|status notification\s*\((?:failure|delay)\))|'
                   r'undelivered mail returned to sender|mail delivery (?:failed|subsystem)|returned mail|message not delivered|'
                   r'delivery delayed|delayed delivery)(?:\s|:|$)',re.I)


def is_delivery_notice(message):
    """Classify system delivery reports, never an ordinary forwarded assignment."""
    if not isinstance(message,dict) or message.get('isDraft'):
        return False
    source=message.get('from')
    address=source.get('emailAddress') if isinstance(source,dict) else None
    sender=str(address.get('address') or '').strip() if isinstance(address,dict) else ''
    return bool(_REPORT.match(str(message.get('subject') or '').strip()) and
                re.fullmatch(r'(?:postmaster|mailer-daemon|microsoftExchange[0-9a-f]*|mail-delivery-subsystem|'
                             r'mailerdaemon|mail-daemon|no-?reply)@[^@\s]+',sender,re.I))


def _delivery_report(db,token,key,m,stats):
    """Report delivery trouble without forwarding its body or retrying a send."""
    alert='delivery:'+key
    stats['deliveryReports']=stats.get('deliveryReports',0)+1
    # An NDR about an office alert must not generate another new alert for
    # every bounce. Group these under one visible delivery incident below.
    if re.search(r'Graycliff assignment (?:needs office action|queued as Regular)',str(m.get('subject','')),re.I):
        stats['officeAlertBounces']=stats.get('officeAlertBounces',0)+1
        return
    with db() as c:
        if c.execute('SELECT 1 FROM intake_inspections WHERE key=?',('bounce:'+key,)).fetchone():
            stats['officeAlertBounces']=stats.get('officeAlertBounces',0)+1
            return
        if (c.execute('SELECT 1 FROM intake_warnings WHERE key=?',(alert,)).fetchone()
                or c.execute('SELECT 1 FROM intake_office_alerts WHERE message_key=?',(alert,)).fetchone()):
            return
    job=''
    # Link only by an exact deterministic receipt id from the report, never a
    # reused subject or a possibly ambiguous street name. NDR evidence is advisory.
    try:
        details=graph.get_message_details(token,m['id'])
        text=' '.join([str(h.get('value','')) for h in details.get('internetMessageHeaders',[])
                       if str(h.get('name','')).lower() in ('references','in-reply-to','original-message-id')]
                      +[str((details.get('body') or {}).get('content') or '')[:50000]])
        if re.search(r'\bfdgc-intake-[0-9a-f]{64}@firstdigitalsc\.com\b',text):
            with db() as c:
                c.execute('INSERT OR REPLACE INTO intake_inspections VALUES (?,?)',('bounce:'+key,time.time()))
            stats['officeAlertBounces']=stats.get('officeAlertBounces',0)+1
            return
        ids=set(re.findall(r'(?<![\w-])fdgc-receipt-[0-9a-f]{64}@firstdigitalsc\.com(?![\w.-])',text))
        if len(ids)==1:
            with db() as c:
                matches=[j for j, in c.execute('SELECT job_key FROM intake_receipts')
                         if receipts.receipt_id(j)[1:-1] in ids]
            if len(matches)==1:
                job=matches[0]
    except Exception:
        # Still escalate even if only the report envelope was retrievable.
        pass
    _warn(db,alert,'Outlook delivery problem',
          ('A job acknowledgment' if job else 'An outgoing mailbox message')+
          ' may have failed or been delayed. Check the delivery report received '+
          str(m.get('receivedDateTime') or '')[:40]+'. Verify the recipients before taking action. No automatic resend.',job)


def _mail(token,start,end,stats):
    iso=lambda t:t.strftime('%Y-%m-%dT%H:%M:%SZ')
    query=urlencode({'$top':50,'$orderby':'receivedDateTime asc',
        '$filter':f'receivedDateTime ge {iso(start)} and receivedDateTime lt {iso(end)}',
        '$select':'id,internetMessageId,receivedDateTime,from,isDraft,subject'})
    url=f'{graph.GRAPH_ROOT}/users/{quote(graph.mailbox(),safe="")}/messages?{query}'
    for page in graph.message_pages(token,url):
        for m in page:
            if not isinstance(m,dict) or not isinstance(m.get('id'),str) or not m['id'].strip():
                stats['unreadableHeaders']=stats.get('unreadableHeaders',0)+1
                continue
            if m.get('isDraft'):
                continue
            source=m.get('from')
            address=source.get('emailAddress') if isinstance(source,dict) else None
            origin=str(address.get('address') or '').strip() if isinstance(address,dict) else ''
            if not origin:
                stats['unreadableHeaders']=stats.get('unreadableHeaders',0)+1
                continue
            if not is_delivery_notice(m) and not re.fullmatch(r'[^@\s]+@(?:graycliffent|charter|spectrum)\.com',origin,re.I):
                continue
            key=hashlib.sha256(str(m.get('internetMessageId') or m['id']).encode()).hexdigest()
            yield key,m


def _financial(db):
    with db() as c:
        table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='financial_processing'").fetchone()
        return {r[0] for r in c.execute('SELECT message_key FROM financial_processing')} if table else set()


def _norm(value):
    return ' '.join(str(value or '').split()).casefold()


def record_dispatch(db,jobkey,message_key,values,result):
    """Persist the portal's actual response without polling a send endpoint."""
    owner=_norm(values.get('Portal Claimed By'))
    name=_norm(values.get('Assigned Technician'))
    assigned=str(values.get('Portal Assigned At') or '')
    state=str(result.get('state','')).upper() if isinstance(result,dict) else ''
    if state=='SUPERSEDED':
        return ''
    matches=(state=='ACCEPTED' and result.get('jobKey')==jobkey and name
             and _norm(result.get('technician'))==name and owner
             and message_key and values.get('Portal Intake Key')==message_key)
    if db is not None:
        _setup(db)
        with db() as c:
            c.execute('INSERT OR REPLACE INTO intake_dispatch_checks VALUES (?,?,?,?,?,?)',
                      (jobkey,message_key,assigned,owner,name,'ACCEPTED' if matches else 'CHECK'))
    if not matches:
        return 'Phone acceptance did not confirm this job and technician. Verify dispatch directly.'
    return ''


def _assignment_issues(store,db,targets,stats,since,now):
    # Same contact sheet used by app.active_technicians. The portal can also
    # have app-only users, for whom a matching push receipt is authoritative.
    problems={}
    if not targets:
        return problems
    import operations_intake as op
    directory=defaultdict(set)
    try:
        sheet=store.get_sheet(7015354675974020,force=True)
        for row in sheet['rows']:
            v=op.vals(sheet,row)
            email=_norm(v.get('Technician Email'))
            if email:
                enabled=_norm(v.get('Active')) in ('true','1','yes','checked')
                directory[email].add((_norm(v.get('Technician Name')),enabled))
    except Exception:
        stats['directoryUnavailable']=1
    with db() as c:
        for job,v,title in targets:
            source=str(v.get('Portal Intake Key') or '')
            email=_norm(v.get('Portal Claimed By'))
            name=_norm(v.get('Assigned Technician'))
            assigned=str(v.get('Portal Assigned At') or '')
            identity=directory.get(email)
            detail=''
            reason='technician:'
            if identity and identity!={(name,True)}:
                detail='The assigned name and email do not identify one active technician. Verify this outage assignment.'
            elif source:
                saved=c.execute('SELECT source,assigned,email,technician,outcome FROM intake_dispatch_checks WHERE job=?',(job,)).fetchone()
                assigned_at=_date(assigned)
                current=saved and tuple(saved[:4])==(source,assigned,email,name)
                if current and saved[4]!='ACCEPTED':
                    reason='action:'
                    detail='Phone acceptance was not confirmed for the assigned technician. Verify dispatch directly.'
                elif not current and (not assigned_at or since<=assigned_at<=now-timedelta(minutes=5)):
                    reason='dispatch:'
                    detail='No matching phone acceptance was recorded for this outage assignment. Confirm the technician was reached.'
            if detail:
                problems[reason+(source or job)]=(title,detail,job)
    return problems


def _last_window(v,planned):
    """Extend expiration only for a matching, ordered daily appointment."""
    first=str(v.get('Notes') or '').partition('\n')[0].strip()
    match=re.fullmatch(r'(CRQ[0-9]{6,15}) \| (20[0-9]{2}-[0-9]{2}-[0-9]{2}'
                       r'(?:, 20[0-9]{2}-[0-9]{2}-[0-9]{2}){1,13}) \| '
                       r'([0-2][0-9]):([0-5][0-9])-([0-2][0-9]):([0-5][0-9]) ET',first)
    if not match or match[1]!=str(v.get('Portal CRQ ID') or '').strip().upper():
        return planned
    start,minute,end,finish=map(int,match.group(3,4,5,6))
    if max(start,end)>23 or not 0<((end-start)*60+finish-minute)%1440<=960:
        return planned
    dates=match[2].split(', ')
    if any((planned+timedelta(days=i)).isoformat()!=day for i,day in enumerate(dates)):
        return planned
    return planned+timedelta(days=len(dates)-1)


def _readiness(v,job,title,now,problems):
    """Flag unresolved, operationally relevant problems without rescheduling work."""
    from zoneinfo import ZoneInfo
    status=_norm(v.get('Status'))
    if (not _norm(v.get('Task Name')) or v.get('Portal Original Job Key')
            or _norm(v.get('Archived')) in ('true','yes','1','checked')
            or status in ('archived','deleted','dismissed') or v.get('Date Completed')
            or _norm(v.get('Done')) in ('true','yes','1','checked')):
        return
    review=str(v.get('Portal Field Document Review') or '')
    warnings=sorted({line.strip() for line in review.splitlines()
                     if line.strip().startswith(('[Field files] ','Field-document extraction needs office review.'))})
    if warnings:
        stamp=hashlib.sha256('\n'.join(warnings).encode()).hexdigest()[:16]
        problems['field-check:'+job+':'+stamp]=(title,
            'Some field documents need attention. Check the private originals and the field visibility notes before dispatch.',job)
    raw=str(v.get('Portal Planned Date') or '').strip()
    if (not raw and _norm(v.get('Portal Job Type')) in ('crq','project')
            and status not in ('hold','on hold','held','pending','waiting')
            and re.fullmatch(r'CRQ[0-9]{6,15}',str(v.get('Portal CRQ ID') or '').strip(),re.I)):
        problems['missing-window:'+job+':'+_norm(v['Portal CRQ ID'])]=(title,'The active CRQ has no planned date. '
            'Confirm the work window before dispatch. No schedule was changed.',job)
        return
    if not raw or not (v.get('Portal CRQ ID') or _norm(v.get('Portal Job Type'))=='crq'
                       or re.search(r'\bCRQ(?:\d+)?\b',title,re.I)):
        return
    local=now.astimezone(ZoneInfo('America/New_York'))
    try:
        planned=datetime.strptime(raw,'%Y-%m-%d').date()
        planned=_last_window(v,planned)
        # Overnight work may legitimately finish the morning after its start.
        through=local-timedelta(hours=8) if _norm(v.get('Portal Work Shift'))=='night' else local
        if planned>=through.date():
            return
        detail='The planned CRQ window dated '+planned.isoformat()+' has passed.'
    except (ValueError,OverflowError):
        detail='The planned CRQ date could not be verified.'
    problems['window-check:'+job+':'+hashlib.sha256(raw.encode()).hexdigest()[:16]]=(title,
        detail+' Confirm completion or obtain a replacement window before dispatch. No dates or holds were changed.',job)


def _operational_boards(store,db,stats):
    """A missing sheet must not look like an empty board or a healthy poll."""
    import operations_intake as op
    from smartsheet_api import SmartsheetClient,validate_job_sheet
    boards = []
    unavailable = []
    for market, sid in op.AREA.items():
        try:
            sheet = store.get_sheet(sid,force=True)
            validate_job_sheet(sheet,sid,active=True,require_metadata=isinstance(store,SmartsheetClient))
            boards.append((market,sid,sheet))
        except Exception:
            unavailable.append(market)
    problems = {'board:'+market:('Job sheet unavailable: '+market,
                'The '+market+' job sheet could not be read. Check Smartsheet access and Deleted Items. '
                'Verify incoming work and crew dispatch in Outlook until the original sheet is available. '
                'Check existing jobs before creating replacements.', '') for market in unavailable}
    _conditions(db,'boards',problems,complete=not unavailable)
    if unavailable:
        stats['unavailableBoards'] = unavailable
    return boards


def _boards(store,db,stats,since,now,*,token=None):
    import operations_intake as op
    jobs={}
    holds,unassigned,targets={},{},[]
    readiness={}
    released=[]
    with db() as c:
        tracked={job:(source,stamp) for job,source,stamp in c.execute('SELECT job,source,released FROM intake_held_sources')}
    boards=_operational_boards(store,db,stats)
    partial=bool(stats.get('unavailableBoards'))
    for market,sid,sheet in boards:
        for row in sheet['rows']:
            v=op.vals(sheet,row)
            job=market.lower()+':'+str(row['id'])
            jobs[job]=(v,sid,row['id'])
            if not receipts._active(market.lower(),v) and _norm(v.get('Status'))!='on hold':
                continue
            if op.closed_job(market,v) or _norm(v.get('Done')) in ('true','yes','1') or v.get('Date Completed'):
                continue
            title=v.get('Task Name') or market+' job'
            source=str(v.get('Portal Intake Key') or '')
            held=_norm(v.get('Status'))=='on hold'
            _readiness(v,job,str(title),now,readiness)
            if not partial and held and source and tracked.get(job)!=(source,None):
                with db() as c:
                    c.execute('INSERT OR REPLACE INTO intake_held_sources VALUES (?,?,NULL)',(job,source))
            elif not partial and not held and source and job in tracked and tracked[job][0]==source:
                stamp=tracked[job][1]
                if stamp is None:
                    with db() as c:
                        c.execute('UPDATE intake_held_sources SET released=? WHERE job=?',(now.timestamp(),job))
                elif now.timestamp()-stamp>=300:
                    released.append((job,source,title))
            if held:
                if not (str(v.get('Portal Hold Reason') or '').strip() or str(v.get('Portal Hold Waiting') or '').strip()):
                    stats['undocumentedHolds']=stats.get('undocumentedHolds',0)+1
                    holds['hold:'+job]=(title,'Hold has no reason or next step. Confirm the blocker and document what is needed before release.',job)
            elif _norm(v.get('Portal Job Type'))=='outage':
                if not (_norm(v.get('Portal Claimed By')) and _norm(v.get('Assigned Technician'))):
                    stats['unassignedOutages']=stats.get('unassignedOutages',0)+1
                    unassigned['action:'+(source or job)]=(title,'Outage assignment is missing or incomplete. Confirm coverage and contact the technician now.',job)
                else:
                    targets.append((job,v,title))
    problems=_assignment_issues(store,db,targets,stats,since,now)
    stats['assignmentWarnings']=len(problems)
    current=_conditions(db,'assignment',{**unassigned,**problems},
                        complete=not partial and not stats.get('directoryUnavailable'))
    if partial:
        # Only freshly proven issues from readable boards may initiate a send.
        # Older claims cannot be retired or retried on an incomplete snapshot.
        if current and token:
            with db() as c:
                due=[key for key, in c.execute(
                    "SELECT key FROM intake_warnings WHERE checked<? ORDER BY checked,key",
                    (time.time()-180,)) if key in current]
            for key in due[:12]:
                try:
                    _deliver(db,token,key,stats,jobs=jobs)
                except Exception:
                    stats['alertCheckErrors']=stats.get('alertCheckErrors',0)+1
        raise RuntimeError('Operational board unavailable.')
    _conditions(db,'hold',holds)
    stats['fieldWarnings']=sum(k.startswith('field-check:') for k in readiness)
    stats['windowWarnings']=len(readiness)-stats['fieldWarnings']
    missing=defaultdict(list)
    for key in list(readiness):
        if key.startswith('missing-window:'):
            item=readiness.pop(key)
            missing[item[2].split(':')[0]].append((key,item))
    stats['missingWindowDates']=sum(map(len,missing.values()))
    # One notice per affected market prevents a flood from legacy jobs.
    for area,items in missing.items():
        if len(items)==1:
            key,item=items[0]
            readiness[key]=item
        else:
            readiness['missing-window:'+area]=(area.title()+' CRQ schedules need review',
                str(len(items))+' active CRQs have no planned date. Confirm work windows before dispatch.','')
    _conditions(db,'readiness',readiness)
    for job,source,title in released:
        if _released_receipt(db,token,job,source,stats,now):
            with db() as c:
                _retire(c,'receipt:'+job)
                c.execute('DELETE FROM intake_held_sources WHERE job=? AND source=? AND released IS NOT NULL',(job,source))
            continue
        _warn(db,'receipt:'+job,title,'This hold was released without a verified acknowledgment. Check the original thread before sending anything.',job)
        stats['releasedWarnings']=stats.get('releasedWarnings',0)+1
    return jobs


def _released_receipt(db,token,job,source,stats,now):
    """A hold can outlast the normal 24-hour receipt scan. Check only, never send."""
    cache='source:released:'+job+':'+source
    with db() as c:
        row=c.execute('SELECT state,draft FROM intake_receipts WHERE job_key=? AND message_key=?',
                      (job,source)).fetchone()
        if not row or row[0]=='VERIFIED_SENT':
            return bool(row)
        if not token or not row[1] or row[0] not in ('ACCEPTED','DISPATCHING','UNCERTAIN','CHECK_SENT'):
            return False
        if c.execute('SELECT 1 FROM intake_inspections WHERE key=? AND checked>?',
                     (cache,now.timestamp()-3600)).fetchone():
            return False
    try:
        if receipts._verify_sent(db,token,dict(job_key=job,message_key=source,state=row[0],draft=row[1])):
            stats['releasedVerified']=stats.get('releasedVerified',0)+1
            return True
    except receipts.ReceiptMismatch:
        pass
    except Exception:
        stats['sourceCheckErrors']=stats.get('sourceCheckErrors',0)+1
        return False
    with db() as c:
        c.execute('INSERT OR REPLACE INTO intake_inspections VALUES (?,?)',(cache,now.timestamp()))
    return False


def _claims(db,entries,now,stats):
    with db() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='portal_intake_review'").fetchone():
            return
        rows=c.execute("""SELECT message_key FROM portal_intake_review
                    WHERE COALESCE(started,0)<? AND (COALESCE(job_key,'')='' OR job_key LIKE 'PENDING:%')""",
                    (now.timestamp()-600,)).fetchall()
    for key, in rows:
        entry=entries.get(key,{})
        if entry.get('State') in ('Imported','Dismissed','No job needed'):
            continue
        stats['staleClaims']=stats.get('staleClaims',0)+1
        _warn(db,key,entry.get('Subject') or 'Interrupted office review',
              'The review save has been pending for over ten minutes. Verify the job and retained source before retrying.')


def _history(store,jobs,entries,since,stats):
    """Keep multiplicity, including simultaneous active and archive copies."""
    import operations_intake as op
    sources=defaultdict(set)
    transfers=defaultdict(set)
    archived={}
    for job,(v,sid,rid) in jobs.items():
        key=str(v.get('Portal Intake Key') or '')
        if key:
            sources[key].add(job)
    try:
        board=store.get_sheet(op.SEARCH_SHEETS['History'],force=True)
        for row in board['rows']:
            fields=op.vals(board,row)
            job='history:'+str(row['id'])
            archived[job]=fields
            key=str(fields.get('Portal Intake Key') or '')
            if key:
                sources[key].add(job)
            origin=str(fields.get('Portal Original Job Key') or '')
            if origin:
                transfers[origin].add(job)
    except Exception:
        stats['historyUnavailable']=1
    duplicates={}
    for key,linked in sources.items():
        if len(linked)<2:
            continue
        entry=entries.get(key,{})
        active=sorted(linked & jobs.keys())
        # Existing archival duplicates are counted separately. Never flood
        # the office with alerts for old completed work on deployment.
        if not active and not any(t and t>=since for t in
                                  (_date(entry.get('Received At')),_date(entry.get('Last Checked')))):
            stats['priorArchiveDuplicates']=stats.get('priorArchiveDuplicates',0)+1
            continue
        detail='An original intake key appears on multiple jobs. Compare the retained sources before dispatch or billing. '+', '.join(sorted(linked))
        duplicates['duplicate:'+key]=(entry.get('Subject') or 'Duplicate job source',detail,active[0] if active else '')
    stats['duplicateSources']=len(duplicates)
    return sources,transfers,archived,duplicates


def _inspect(store,db,token,jobs,entry,key,job,stats,history):
    import operations_intake as op
    subject=entry.get('Subject')
    sources,transfers,archived,duplicates=history
    if 'duplicate:'+key in duplicates:
        return
    linked=sources.get(key,set())
    moved=transfers.get(job,set())
    if linked and job not in linked and not (job not in jobs and
            (linked==moved or not moved and len(linked)==1 and linked.issubset(archived))):
        _warn(db,'wrong-job:'+key,subject,'The intake log and the original email key point to different jobs. Compare the originals before dispatch.',job)
        stats['linkWarnings']=stats.get('linkWarnings',0)+1
        return
    if job not in jobs:
        if job in archived or len(moved)==1 or linked and len(linked)==1 and linked.issubset(archived):
            return
        if stats.get('historyUnavailable'):
            stats['sourceCheckErrors']=stats.get('sourceCheckErrors',0)+1
            return
        _warn(db,'row:'+(job or key),subject,'Imported email has no matching active row. Confirm whether it moved to history or was removed. Check the original before recreating work.')
        return
    v,sid,rid=jobs[job]
    if ' Office action: ' in str(entry.get('Detail','')):
        _warn(db,'action:'+key,subject,entry['Detail'].split(' Office action: ',1)[1],job)
    held=_norm(v.get('Status'))=='on hold'
    cache='source:'+key+':'+job+(':held' if held else ':open')
    with db() as c:
        if c.execute('SELECT 1 FROM intake_inspections WHERE key=? AND checked>?',(cache,time.time()-3600)).fetchone():
            return
    originals=[a for a in store.list_row_attachments(sid,rid) if a.get('name') in op.review_source_names(key)]
    if not originals:
        _warn(db,cache,subject,'Original email is missing from the imported job. Verify and restore the original before retrying.',job)
        return
    if len(originals)!=1 or str(originals[0].get('size'))=='0':
        _warn(db,cache,subject,'Retained email is empty or ambiguous. Confirm the exact original for this job.',job)
        return
    if str(v.get('Portal Intake Key') or '')==key and not held:
        receipts.initialize(db)
        with db() as c:
            receipt=c.execute('SELECT state FROM intake_receipts WHERE job_key=? AND message_key=?',(job,key)).fetchone()
            tracked=c.execute('SELECT 1 FROM intake_held_sources WHERE job=? AND source=?',(job,key)).fetchone()
        if not receipt and not tracked:
            found=receipts.receipt_in_sent(token,job)
            reason=('A sent acknowledgment exists but no matching reservation or approved recipient list was found. Verify routing before taking action.' if found
                    else 'No acknowledgment reservation or sent receipt was found. Verify before sending anything.')
            _warn(db,'receipt:'+job,subject,reason,job)
            stats['missingReceiptRecords']=stats.get('missingReceiptRecords',0)+1
    with db() as c:
        c.execute('INSERT OR REPLACE INTO intake_inspections VALUES (?,?)',(cache,time.time()))


def _sweep(store,db,token,entries,since,now,stats):
    start=now-timedelta(hours=24)
    end=now-timedelta(minutes=5)
    by_key={str(v.get('Message Key')):v for v in entries}
    private=_financial(db)
    seen=set()
    _claims(db,by_key,now,stats)
    for key,m in _mail(token,start,end,stats):
        if is_delivery_notice(m):
            _delivery_report(db,token,key,m,stats)
            continue
        if key in seen or key in private:
            continue
        seen.add(key)
        if key not in by_key:
            _warn(db,'missing:'+key,m.get('subject'),
                  'Email received '+str(m.get('receivedDateTime',''))+' has no intake record. Check all mailbox folders and verify whether a job is needed.')
            stats['missingIntake']=stats.get('missingIntake',0)+1
    stats['inboundChecked']=len(seen)
    _service(db,'office-delivery','An office alert was returned or delayed. Verify office notification delivery and check the portal for pending work.'
             if stats.get('officeAlertBounces') else '')
    _service(db,'mail-metadata','One or more mailbox headers could not be read. Check the original messages.' if stats.get('unreadableHeaders') else '')
    jobs=_boards(store,db,stats,since,now,token=token)
    history=_history(store,jobs,by_key,since,stats)
    if not stats.get('historyUnavailable'):
        _conditions(db,'duplicate',history[-1])
        # A title can disappear long after import. Check every linked active
        # row, even when the source is outside the mailbox lookback window.
        sources,transfers,_,duplicates=history
        blank={}
        for key,entry in by_key.items():
            job=str(entry.get('Job Key') or '')
            if (entry.get('State')!='Imported' or key in private or job not in jobs
                    or job in transfers or 'duplicate:'+key in duplicates
                    or sources.get(key) and job not in sources[key]):
                continue
            values=jobs[job][0]
            status=_norm(values.get('Status'))
            if (_norm(values.get('Task Name')) or values.get('Portal Original Job Key')
                    or _norm(values.get('Archived')) in ('true','yes','1','checked')
                    or status in ('archived','dismissed','deleted') or values.get('Date Completed')
                    or status!='on hold' and not receipts._active(job.split(':')[0],values)):
                continue
            blank['blank-title:'+job]=('Imported job has a blank Task Name',
                'Check the original email and restore the title on the existing row '+job+
                '. Verify the job before creating another record.',job)
        stats['blankJobTitles']=len(blank)
        _conditions(db,'blank-title',blank)
    counts=defaultdict(int)
    for entry in entries:
        counts[str(entry.get('Message Key'))]+=1
    duplicate_ledger={}
    for key,v in by_key.items():
        if key in private or not re.fullmatch('[0-9a-f]{64}',key):
            continue
        stamp=_date(v.get('Received At'))
        checked=_date(v.get('Last Checked'))
        state=v.get('State')
        unresolved=state in ('Needs review','Import failed','Received','Processing','Saving job') or not state
        recent=stamp and start<=stamp<=end or checked and start<=checked<=end
        if key not in seen and not recent and not unresolved:
            continue
        if not recent and (stamp and stamp>end or checked and checked>end):
            continue
        if counts[key]>1:
            duplicate_ledger['ledger:'+key]=(v.get('Subject'),'Multiple intake log entries have the same source. Confirm each outcome and resolve the duplicate before retrying.','')
        detail=str(v.get('Detail',''))
        job=str(v.get('Job Key') or '')
        if re.match(r'^\s*(?:\[EXTERNAL\]\s*)*(?:Automatic reply:|Out of office:)',str(v.get('Subject') or ''),re.I):
            continue
        if ' Office alert: ' in detail and state=='Imported':
            _warn(db,key,v.get('Subject'),detail.split(' Office alert:',1)[0],job)
        if unresolved:
            if ' Office alert: ' not in detail or alerts.status(db,key)!='Verified in Sent Items':
                _warn(db,key,v.get('Subject'),'Intake is unresolved. Check the original email, intake history and existing job before retrying.',job)
            stats['unresolvedIntake']=stats.get('unresolvedIntake',0)+1
        elif state=='Imported' and any(t and t>=since for t in (stamp,checked)):
            if not job and detail.startswith('Separate work orders imported:'):
                expected=re.findall(r'\b(?:florence|columbia|history):\d+\b',detail.split('.',1)[0])
                children=[e.get('Job Key') for e in entries if e.get('State')=='Imported'
                          and str(e.get('Detail','')).startswith('Work order saved separately from the source email '+key[:16]+'.')]
                if not expected or sorted(expected)!=sorted(str(j) for j in children):
                    _warn(db,'split:'+key,v.get('Subject'),'Separate work orders are missing an exact child receipt. Check each job and original.')
                continue
            try:
                _inspect(store,db,token,jobs,v,key,job,stats,history)
            except Exception:
                stats['sourceCheckErrors']=stats.get('sourceCheckErrors',0)+1
    stats['duplicateLedger']=len(duplicate_ledger)
    _conditions(db,'ledger',duplicate_ledger)
    return jobs


def _prepare(db,stats,now):
    # A simultaneous billing write can temporarily hold SQLite's writer.
    # Retry only this local transaction, before any Graph or job operations.
    for attempt in range(2):
        try:
            _setup(db)
            with db() as c:
                c.execute("DELETE FROM intake_inspections WHERE (key LIKE 'source:%' OR key LIKE 'bounce:%') AND checked<?",
                          (now.timestamp()-172800,))
            return
        except sqlite3.OperationalError as exc:
            if attempt or getattr(exc,'sqlite_errorcode',None) not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                raise
            stats['watchDBRetry']=1
            time.sleep(0.4)


def _failure(stats,step,exc):
    # Keep provider details out of both the ledger and application logs.
    stats['watchErrors']=1
    stats['watchErrorStep']=step
    print('Independent intake verification deferred:',step,type(exc).__name__,flush=True)


def reconcile(store,db,token,sid,stats,*,at=None):
    """A failed cross-check never reverses an import or starts a second save."""
    import operations_intake as op
    now=at or datetime.now(timezone.utc)
    step='initialization'
    jobs=None
    try:
        _prepare(db,stats,now)
        step='poll history'
        _service(db,'poll','')
        failures=('ledgerWriteDeferred','interruptedSaves','malformedMessages','intakeCheckErrors',
                  'receiptCheckDeferred','reviewRetryDeferred')
        for name in failures:
            _service(db,name,('Check mailbox history and retained originals. Intake reported '+name+
                              '. Verify jobs before retrying.') if stats.get(name) else '')
        try:
            step='intake ledger'
            sheet=store.get_sheet(sid,force=True)
            entries=[op.vals(sheet,r) for r in sheet['rows']]
            system=next((v for v in entries if v.get('Message Key')=='SYSTEM'),{})
            last=_date(system.get('Last Checked'))
            try:
                prior=json.loads(str(system.get('Detail','')).partition('Inbox checked. ')[2])
            except (TypeError,ValueError):
                prior={}
            baseline=_date(prior.get('watchSince')) or now-timedelta(minutes=5)
            with db() as c:
                c.execute("INSERT OR IGNORE INTO intake_inspections VALUES ('start',?)",(baseline.timestamp(),))
                since=datetime.fromtimestamp(c.execute("SELECT checked FROM intake_inspections WHERE key='start'").fetchone()[0],timezone.utc)
            stats['watchSince']=since.isoformat()
            if last and now-last>timedelta(minutes=12):
                _warn(db,'restart:'+last.isoformat(),'Intake resumed after a gap',
                      'Last completed check was '+last.isoformat()+'. Verify that all jobs and acknowledgments were recovered.')
            if prior.get('watchErrors'):
                stats['watchResumed']=1
            # These two steps can fail outside the normal warning path.
            # Queue one durable notice when the monitor can write again.
            recovery=prior.get('watchErrors') and prior.get('watchErrorStep') in ('initialization','office notifications')
            _service(db,'monitor-recovery','An earlier intake verification or office notification check failed. '
                     'Check the intake queue and verify any outstanding dispatch alerts.' if recovery else '')
            checked=_date(prior.get('watchChecked'))
            if not checked or not timedelta()<=now-checked<timedelta(minutes=4):
                step='rotation'
                gaps=coverage.coverage_alerts(store,at=now,lookahead_hours=72)
                stats['rotationWarnings']=len(gaps)
                _conditions(db,'rotation',{key:('On-call coverage needs attention',reason,'') for key,reason in gaps})
                step='acknowledgments'
                issues=receipts.reconcile_recent(db,token)
                stats['receiptWarnings']=len(issues)
                for issue in issues:
                    _warn(db,'receipt:'+issue['job_key'],'Job acknowledgment needs attention',
                          str(issue['state'])+'. '+issue['detail'],issue['job_key'])
                step='mailbox and retained originals'
                jobs=_sweep(store,db,token,entries,since,now,stats)
                stats['watchChecked']=now.isoformat()
            else:
                for name in ('watchChecked','rotationWarnings','receiptWarnings','inboundChecked','blankJobTitles',
                             'unassignedOutages','undocumentedHolds','fieldWarnings','windowWarnings','missingWindowDates','missingIntake','unresolvedIntake','sourceCheckErrors','staleClaims',
                             'assignmentWarnings','missingReceiptRecords','releasedWarnings','releasedVerified','duplicateLedger','duplicateSources',
                             'deliveryReports','officeAlertBounces','unreadableHeaders','linkWarnings','priorArchiveDuplicates','directoryUnavailable','historyUnavailable'):
                    if name in prior:
                        stats[name]=prior[name]
            _service(db,'verification','One or more retained sources, archive links or technician identities could not be checked. Verify the affected jobs.'
                     if any(stats.get(k) for k in ('sourceCheckErrors','directoryUnavailable','historyUnavailable')) else '')
        except Exception as exc:
            if stats.get('unavailableBoards'):
                # A complete board read is required to retire any dispatch
                # warning or claim a successful independent verification.
                _failure(stats,'job sheets: '+', '.join(stats['unavailableBoards']),exc)
            else:
                _failure(stats,step,exc)
                _service(db,'verification','The independent mailbox, coverage or receipt check could not finish. Check the portal and mailbox.')
        step='office notifications'
        _flush(db,token,stats,jobs=jobs)
    except Exception as exc:
        _failure(stats,step,exc)
