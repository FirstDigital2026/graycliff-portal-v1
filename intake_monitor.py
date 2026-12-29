"""Independent mailbox, source retention, dispatch and acknowledgment checks.

Only the live intake owner schedules this pass. It may notify the office.
It cannot create jobs, release holds, move mail or send customer receipts.
"""

import hashlib
import json
import re
import sqlite3
import time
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


def _warn(db,key,subject,reason,job=''):
    with db() as c:
        c.execute('INSERT OR IGNORE INTO intake_warnings(key,subject,reason,job) VALUES (?,?,?,?)',
                  (key,str(subject or '')[:250],str(reason)[:450],job))


def _deliver(db,token,key,stats):
    # Claim this attempt before remote I/O. A second worker cannot start a
    # parallel send. Uncertain outcomes only get read-only Sent Items checks.
    with db() as c:
        now=time.time()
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
    elif not state or state=='Rejected':
        result=alerts.notify(db,token,key,subject,reason,job_key=job)
        if result=='Accepted':
            stats['officeAlertsSent']=stats.get('officeAlertsSent',0)+1


def report(db,token,stats,key,subject,reason,job=''):
    try:
        _setup(db)
        _warn(db,key,subject,reason,job)
        if token:
            _deliver(db,token,key,stats)
    except Exception:
        stats['alertCheckErrors']=stats.get('alertCheckErrors',0)+1


def _flush(db,token,stats):
    with db() as c:
        keys=c.execute('''SELECT w.key FROM intake_warnings w
                 LEFT JOIN intake_office_alerts a ON w.key=a.message_key
                 WHERE w.checked<? AND COALESCE(a.state,'')!='Verified in Sent Items'
                 ORDER BY w.checked,w.key LIMIT 12''',(time.time()-180,)).fetchall()
    for key, in keys:
        try:
            _deliver(db,token,key,stats)
        except Exception:
            stats['alertCheckErrors']=stats.get('alertCheckErrors',0)+1
    with db() as c:
        c.execute("""DELETE FROM intake_warnings WHERE key IN
                     (SELECT message_key FROM intake_office_alerts WHERE state='Verified in Sent Items')""")
        stats['officeAlertsPending']=c.execute('SELECT COUNT(*) FROM intake_warnings').fetchone()[0]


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


def _mail(token,start,end):
    iso=lambda t:t.strftime('%Y-%m-%dT%H:%M:%SZ')
    query=urlencode({'$top':50,'$orderby':'receivedDateTime asc',
        '$filter':f'receivedDateTime ge {iso(start)} and receivedDateTime lt {iso(end)}',
        '$select':'id,internetMessageId,receivedDateTime,from,isDraft,subject'})
    url=f'{graph.GRAPH_ROOT}/users/{quote(graph.mailbox(),safe="")}/messages?{query}'
    for page in graph.message_pages(token,url):
        for m in page:
            if not isinstance(m,dict) or not m.get('id'):
                raise ValueError('Incomplete mailbox metadata.')
            if m.get('isDraft'):
                continue
            origin=str(((m.get('from') or {}).get('emailAddress') or {}).get('address') or '')
            if not re.fullmatch(r'[^@\s]+@(?:graycliffent|charter|spectrum)\.com',origin,re.I):
                continue
            key=hashlib.sha256(str(m.get('internetMessageId') or m['id']).encode()).hexdigest()
            yield key,m


def _financial(db):
    with db() as c:
        table=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='financial_processing'").fetchone()
        return {r[0] for r in c.execute('SELECT message_key FROM financial_processing')} if table else set()


def _boards(store,db,stats):
    import operations_intake as op
    jobs={}
    for market,sid in op.AREA.items():
        sheet=store.get_sheet(sid,force=True)
        for row in sheet['rows']:
            v=op.vals(sheet,row)
            job=market.lower()+':'+str(row['id'])
            jobs[job]=(v,sid,row['id'])
            if op.closed_job(market,v) or v.get('Done') or v.get('Date Completed'):
                continue
            title=v.get('Task Name') or market+' job'
            if str(v.get('Status','')).strip().lower()=='on hold':
                if not (str(v.get('Portal Hold Reason') or '').strip() or str(v.get('Portal Hold Waiting') or '').strip()):
                    stats['undocumentedHolds']=stats.get('undocumentedHolds',0)+1
                    _warn(db,'hold:'+job,title,'Hold has no reason or next step. Confirm the blocker and document what is needed before release.',job)
            elif v.get('Portal Job Type')=='Outage' and not (v.get('Portal Claimed By') and v.get('Assigned Technician')):
                stats['unassignedOutages']=stats.get('unassignedOutages',0)+1
                _warn(db,'action:'+str(v.get('Portal Intake Key') or job),title,
                      'Outage assignment is missing or incomplete. Confirm coverage and contact the technician now.',job)
    return jobs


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


def _inspect(store,db,token,jobs,entry,key,job,stats,history):
    import operations_intake as op
    subject=entry.get('Subject')
    if job.startswith('history:'):
        return
    if job not in jobs:
        if job:
            if not history:
                sid=op.SEARCH_SHEETS['History']
                board=store.get_sheet(sid,force=True)
                history['keys']={str(op.vals(board,row).get('Portal Intake Key') or '') for row in board['rows']}
            if key in history['keys']:
                return
        _warn(db,'row:'+(job or key),subject,'Imported email has no matching active row. Confirm whether it moved to history or was removed. Check the original before recreating work.')
        return
    v,sid,rid=jobs[job]
    if ' Office action: ' in str(entry.get('Detail','')):
        _warn(db,'action:'+key,subject,entry['Detail'].split(' Office action: ',1)[1],job)
    cache='source:'+key+':'+job
    with db() as c:
        if c.execute('SELECT 1 FROM intake_inspections WHERE key=? AND checked>?',(cache,time.time()-3600)).fetchone():
            return
    if not any(a.get('name') in op.review_source_names(key) for a in store.list_row_attachments(sid,rid)):
        _warn(db,cache,subject,'Original email is missing from the imported job. Verify and restore the original before retrying.',job)
        return
    if (str(v.get('Portal Intake Key') or '')==key and str(v.get('Status','')).strip().lower()!='on hold'
            and 'Office tracking only.' not in str(entry.get('Detail',''))):
        receipts.initialize(db)
        with db() as c:
            receipt=c.execute('SELECT state FROM intake_receipts WHERE job_key=? AND message_key=?',(job,key)).fetchone()
        if not receipt and not receipts.receipt_in_sent(token,job):
            _warn(db,'receipt:'+job,subject,'No acknowledgment reservation or sent receipt was found. Verify before sending anything.',job)
    with db() as c:
        c.execute('INSERT OR REPLACE INTO intake_inspections VALUES (?,?)',(cache,time.time()))


def _sweep(store,db,token,entries,since,now,stats):
    start=now-timedelta(hours=24)
    end=now-timedelta(minutes=5)
    by_key={str(v.get('Message Key')):v for v in entries}
    private=_financial(db)
    seen=set()
    history={}
    _claims(db,by_key,now,stats)
    for key,m in _mail(token,start,end):
        if key in seen or key in private:
            continue
        seen.add(key)
        if key not in by_key:
            _warn(db,'missing:'+key,m.get('subject'),
                  'Email received '+str(m.get('receivedDateTime',''))+' has no intake record. Check all mailbox folders and verify whether a job is needed.')
            stats['missingIntake']=stats.get('missingIntake',0)+1
    stats['inboundChecked']=len(seen)
    jobs=_boards(store,db,stats)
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


def _prepare(db,stats,now):
    # A simultaneous billing write can temporarily hold SQLite's writer.
    # Retry only this local transaction, before any Graph or job operations.
    for attempt in range(2):
        try:
            _setup(db)
            with db() as c:
                c.execute("DELETE FROM intake_inspections WHERE key LIKE 'source:%' AND checked<?",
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
            checked=_date(prior.get('watchChecked'))
            if not checked or not timedelta()<=now-checked<timedelta(minutes=4):
                step='rotation'
                gaps=coverage.coverage_alerts(store,at=now,lookahead_hours=72)
                stats['rotationWarnings']=len(gaps)
                for key,reason in gaps:
                    _warn(db,key,'On-call coverage needs attention',reason)
                step='acknowledgments'
                issues=receipts.reconcile_recent(db,token)
                stats['receiptWarnings']=len(issues)
                for issue in issues:
                    _warn(db,'receipt:'+issue['job_key'],'Job acknowledgment needs attention',
                          str(issue['state'])+'. '+issue['detail'],issue['job_key'])
                step='mailbox and retained originals'
                _sweep(store,db,token,entries,since,now,stats)
                stats['watchChecked']=now.isoformat()
            else:
                for name in ('watchChecked','rotationWarnings','receiptWarnings','inboundChecked',
                             'unassignedOutages','undocumentedHolds','missingIntake','unresolvedIntake','sourceCheckErrors','staleClaims'):
                    if name in prior:
                        stats[name]=prior[name]
            _service(db,'verification','One or more retained sources could not be checked. Verify the affected jobs.' if stats.get('sourceCheckErrors') else '')
        except Exception as exc:
            _failure(stats,step,exc)
            _service(db,'verification','The independent mailbox, coverage or receipt check could not finish. Check the portal and mailbox.')
        step='office notifications'
        _flush(db,token,stats)
    except Exception as exc:
        _failure(stats,step,exc)
