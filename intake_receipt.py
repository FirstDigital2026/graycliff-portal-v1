"""One receipt per genuinely new intake job; never scans historical jobs."""
import base64, hashlib, html, json, logging, os, re, urllib.parse
from urllib.error import HTTPError
from datetime import datetime, timedelta, timezone
import mail_automation as mail
import graph_import as graph

def initialize(db):
    with db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS intake_receipts (job_key TEXT PRIMARY KEY,message_key TEXT NOT NULL,state TEXT NOT NULL,created_at TEXT NOT NULL,draft TEXT,detail TEXT)')

def reserve(db,jobkey,key):
    # Called only immediately after a new operational row is created.
    initialize(db)
    with db() as c:c.execute('INSERT OR IGNORE INTO intake_receipts VALUES (?,?,?,?,?,?)',(jobkey,key,'WAITING_SOURCE',mail.now(),None,'Waiting for the original email and work files to be saved.'))

def draft(jobkey,title,route):
    text="Thank you—we’ve received this job and added it to our work queue.\n\n"+title+"\n\nFirst Digital Operations\n"+mail.SENDER
    body='<p>Thank you—we’ve received this job and added it to our work queue.</p><p>'+html.escape(title)+'</p><hr><img src="'+mail.LOGO+'" width="170" alt="First Digital"><p><strong>First Digital Operations</strong><br>'+mail.SENDER+'</p>'
    subject=route['subject'] if route['subject'].lower().startswith('re:') else 'Re: '+route['subject']
    import hashlib
    return {'subject':subject,'to':route['to'],'cc':route['cc'],'parent':route['messageId'],'references':list(dict.fromkeys(route.get('references',[])+[route['messageId']]))[-30:],'text':text,'html':body,'eventId':'receipt-'+hashlib.sha256(jobkey.encode()).hexdigest(),'title':title,'jobKey':jobkey}

def _active(area, values):
    import operations_intake as intake
    status = str(values.get('Status') or '').strip().lower()
    return (not intake.closed_job(area.title(),values)
            and not re.search(r'\b(?:on hold|held|closed|declined|withdrawn|invoiced|resolved|removed)\b',status)
            and str(values.get('Done') or '').lower() not in ('true','yes','1'))


class _ReceiptBlocked(ValueError):
    """Only controlled, noncustomer text from this exception goes to the office."""


def _current_job(store,sid,rid,area,key):
    import operations_intake as intake
    try:
        sheet=store.get_sheet(sid,force=True)
        matches=[intake.vals(sheet,r) for r in sheet['rows'] if str(r['id'])==rid]
    except Exception as exc:
        raise _ReceiptBlocked('Current job details could not be confirmed.') from exc
    if len(matches)!=1:
        raise _ReceiptBlocked('The active job is missing or ambiguous.')
    values=matches[0]
    if (not _active(area,values) or values.get('Date Completed')
            or str(values.get('Archived') or '').strip().casefold() in ('true','yes','1')
            or re.search(r'\b(?:hold|archived|deleted)\b',str(values.get('Status') or ''),re.I)):
        raise _ReceiptBlocked('The job is on hold, closed or no longer active.')
    if values.get('Portal Intake Key')!=key or not str(values.get('Task Name') or '').strip():
        raise _ReceiptBlocked('The job title or original intake source could not be confirmed.')
    return values


class _ReceiptSource:
    """Pin the retained original while resolving a possibly forwarded thread."""
    def __init__(self,store,key):
        import operations_intake as intake
        self.store=store
        self.names=intake.review_source_names(key)
        self.original=None

    def list_row_attachments(self,sid,rid):
        try:
            files=[a for a in self.store.list_row_attachments(sid,rid) if a.get('name') in self.names]
        except Exception as exc:
            raise _ReceiptBlocked('The original email could not be confirmed.') from exc
        if len(files)!=1 or not files[0].get('id') or str(files[0].get('size'))=='0':
            raise _ReceiptBlocked('The original email is missing, empty or ambiguous.')
        identity=tuple(files[0].get(k) for k in ('id','name','size','createdAt'))
        if self.original is not None and self.original!=identity:
            raise _ReceiptBlocked('The original email changed during verification.')
        self.original=identity
        return files

    def download_attachment(self,*args):
        return self.store.download_attachment(*args)


def _recovery_route(store,token,sid,rid,key,values,separate):
    """Check the retained MIME identity, then resolve that same copy and no other."""
    import operations_intake as intake
    files = [a for a in store.list_row_attachments(sid,int(rid))
             if a.get('name') in intake.review_source_names(key)]
    if len(files)!=1:
        raise ValueError('A unique original assignment is required for recovery.')
    attachment = files[0]
    saved = store.download_attachment(sid,attachment['id'])
    class Retained:
        def list_row_attachments(self,*args):
            return files
        def download_attachment(self,*args):
            return saved
    source = mail.routing_source(Retained(),sid,attachment)
    mid = source.get('messageId')
    if not mid:
        raise ValueError('Original assignment identity is missing.')
    expected = hashlib.sha256(mid.encode()).hexdigest()
    if separate:
        pid,wo = values.get('Portal Project ID'),values.get('Portal Work Order')
        if not pid or not wo:
            raise ValueError('A split receipt requires its original order identifiers.')
        expected = hashlib.sha256(f'{expected}:{pid}:{wo}'.encode()).hexdigest()
    if expected!=key:
        raise ValueError('Original assignment does not match this receipt.')
    return mail.resolve_thread(Retained(),token,{'sheetId':sid,'rowId':rid})


def finish(store,db,token,jobkey,key,*,expected_route=None,separate=False,recovery=False):
    initialize(db)
    with db() as c:row=c.execute('SELECT * FROM intake_receipts WHERE job_key=?',(jobkey,)).fetchone()
    if not row or row['message_key']!=key:return None
    if row['state']!='WAITING_SOURCE' or (recovery and row['draft'] is not None):return row['state']
    try:
        import intake_readback
        intake_readback.recheck(store,db,jobkey,key)
        mail.initialize(db)
        with db() as c:policy=c.execute("SELECT value FROM mail_bridge_meta WHERE key='live_after'").fetchone()
        if not mail.SEND_ARMED or not policy or not mail.after_activation(row['created_at'],policy[0]):
            with db() as c:c.execute("UPDATE intake_receipts SET state='PAUSED',detail='Receipt sending is paused. No automatic release.' WHERE job_key=? AND state='WAITING_SOURCE'",(jobkey,))
            return 'PAUSED'
        import operations_intake as intake
        area,rid=jobkey.split(':');sid=intake.AREA[area.title()]
        values=_current_job(store,sid,rid,area,key)
        source=_ReceiptSource(store,key)
        route=(_recovery_route(source,token,sid,rid,key,values,separate) if recovery else
               mail.resolve_thread(source,token,{'sheetId':sid,'rowId':rid}))
        if expected_route is not None and route != expected_route:
            raise _ReceiptBlocked('Receipt routing changed after approval.')
        message=draft(jobkey,str(values.get('Task Name','')),route)
        if separate:
            message.update(subject='Job received - '+message['title'],parent='',references=[])
        # A local serialization failure is safe for office retry. Only claim
        # transport once we have the complete message ready for Microsoft.
        payload=base64.b64encode(mail.mime_message(message))
        # Original-thread lookup and serialization can outlast an office edit.
        # Recheck after both, immediately before the atomic transport claim.
        if source.original is not None:
            source.list_row_attachments(sid,int(rid))
        latest=_current_job(store,sid,rid,area,key)
        if any(latest.get(field)!=values.get(field) for field in
               ('Task Name','City','Portal Project ID','Portal Work Order',
                'Portal Job Type','Portal CRQ ID','Portal Incident ID')):
            raise _ReceiptBlocked('Job details changed while preparing the acknowledgment.')
        with db() as c:
            changed=c.execute("UPDATE intake_receipts SET state='DISPATCHING',draft=?,detail='Receipt claimed before transport.' WHERE job_key=? AND message_key=? AND state='WAITING_SOURCE'",(json.dumps(message),jobkey,key)).rowcount
        if changed!=1:return 'ALREADY_CLAIMED'
        try:
            graph._request('POST',graph.GRAPH_ROOT+'/users/'+urllib.parse.quote(mail.SENDER,safe='')+'/sendMail',token=token,body=payload,headers={'Content-Type':'text/plain'})
        except Exception as exc:
            # These HTTP responses explicitly rejected the request. A timeout or
            # server error might have followed acceptance and is never retried.
            failure = exc.__cause__ if isinstance(exc,graph.GraphImportError) else exc
            rejected = isinstance(failure,HTTPError) and failure.code in (400,401,403,404,413,415,422,429)
            state, detail = ('REJECTED',f'Microsoft rejected the acknowledgment (HTTP {failure.code}).') if rejected else (
                'UNCERTAIN','Provider outcome uncertain. Check Sent Items before taking further action.')
            with db() as c:c.execute("UPDATE intake_receipts SET state=?,detail=? WHERE job_key=? AND state='DISPATCHING'",(state,detail,jobkey))
            return state
        with db() as c:c.execute("UPDATE intake_receipts SET state='ACCEPTED',detail='Receipt accepted by Microsoft; delivery not confirmed.' WHERE job_key=? AND state='DISPATCHING'",(jobkey,))
        return 'ACCEPTED'
    except Exception as exc:
        blocked=isinstance(exc,_ReceiptBlocked)
        detail=(f'No acknowledgment sent. {exc} Check the job and original email before retrying.' if blocked else
                'Original-thread receipt needs review. Job import remains saved; no recipients guessed.')
        with db() as c:
            changed=c.execute("UPDATE intake_receipts SET state='NEEDS_REVIEW',detail=? WHERE job_key=? AND message_key=? AND state='WAITING_SOURCE'",(detail,jobkey,key)).rowcount
            state=c.execute('SELECT state FROM intake_receipts WHERE job_key=?',(jobkey,)).fetchone()[0]
        if changed and blocked:
            # Queue under the same per-job key as reconciliation. Only the
            # monitor sends the office alert, even if two workers race here.
            from intake_monitor import report
            report(db,None,{},'receipt:'+jobkey,'Job acknowledgment needs attention',detail,jobkey)
        return state


RECOVERY_CONFIG = 'GRAYCLIFF_RECEIPT_RECOVERY'


def recovery_selection(raw):
    """Validate an operator's short-lived list; never infer jobs or recipients."""
    if len(raw) > 12000:
        raise ValueError('Recovery selection is invalid.')
    config = json.loads(raw)
    expires = datetime.fromisoformat(config['expiresAt'].replace('Z', '+00:00'))
    now = datetime.now(timezone.utc)
    if expires.utcoffset() != timedelta(0) or not now < expires <= now + timedelta(minutes=15):
        raise ValueError('Recovery selection is expired or outside its time window.')
    sender, jobs = config['sender'], config['jobs']
    if not re.fullmatch(r'[a-z0-9_.+-]+@graycliffent\.com', sender) or not isinstance(jobs, list) or not 1 <= len(jobs) <= 3:
        raise ValueError('Recovery selection must name one to three explicitly approved jobs.')
    for j in jobs:
        if not re.fullmatch(r'(florence|columbia):[1-9][0-9]{0,15}', j['jobKey']) or not re.fullmatch(r'[0-9a-f]{64}', j['messageKey']):
            raise ValueError('Recovery source identifiers are invalid.')
        for field in ('to', 'cc'):
            values = j[field]
            if not isinstance(values, list) or len(values) > 12 or any(
                    not re.fullmatch(r'[a-z0-9_.+-]+@(?:graycliffent|firstdigitalsc)\.com', addr) for addr in values):
                raise ValueError('Recovery recipient list is invalid.')
            if len(set(values)) != len(values) or mail.SENDER in values:
                raise ValueError('Recovery recipient list is invalid.')
        if sender not in j['to'] or set(j['to']) & set(j['cc']):
            raise ValueError('Recovery recipient list is invalid.')
    if len({j['jobKey'] for j in jobs}) != len(jobs) or len({j['messageKey'] for j in jobs}) != len(jobs):
        raise ValueError('Recovery selection contains duplicate sources.')
    return sender, jobs, expires


class ReceiptMismatch(ValueError):
    """A copy exists but it does not prove the intended delivery."""


def receipt_id(jobkey):
    return '<fdgc-receipt-'+hashlib.sha256(jobkey.encode()).hexdigest()+'@firstdigitalsc.com>'


def _check_destination(hit, jobkey, expected):
    # Outlook can reorder recipients or recase an address. No additional,
    # duplicated or missing recipient should count as the approved envelope.
    def addresses(items):
        if not isinstance(items,list) or not all(isinstance(x,str) and x.strip() for x in items):
            raise ValueError
        result=sorted(s.strip().casefold() for s in items)
        if len(result)!=len(set(result)):
            raise ValueError
        return result
    try:
        draft=json.loads(expected) if isinstance(expected,str) else expected
        if not draft or draft['jobKey']!=jobkey or not draft['to']:
            raise ValueError
        for name in ('to','cc','bcc'):
            actual=[item['emailAddress']['address'] for item in hit[name+'Recipients']]
            if addresses(actual)!=addresses(draft[name] if name!='bcc' else []):
                raise ValueError
        if ' '.join(hit['subject'].split())!=' '.join(draft['subject'].split()):
            raise ValueError
        headers=hit['internetMessageHeaders']
        if not isinstance(headers,list) or not headers:
            raise ValueError
        def field(name):
            return [h['value'].strip() for h in headers if h['name'].casefold()==name]
        # Separate packets deliberately get their own conversations. Ordinary
        # acknowledgments must reply to this precise parent, not a similar subject.
        parent=draft['parent']
        if (field('in-reply-to')!=([parent] if parent else [])
                or (not parent and field('references'))):
            raise ValueError
    except (ValueError,KeyError,TypeError,AttributeError) as exc:
        raise ReceiptMismatch('A sent copy exists, but its recipients, subject or reply thread could not be confirmed. Check the saved draft and Sent Items. Do not resend automatically.') from exc


_PRESENCE_ONLY=object()


def receipt_in_sent(token, jobkey, *, expected=_PRESENCE_ONLY):
    """A presence check can block a duplicate. Verification requires a draft."""
    mid = receipt_id(jobkey)
    query = urllib.parse.urlencode({
        '$filter':"internetMessageId eq '"+mid+"'",
        '$select':'internetMessageId,isDraft,subject,toRecipients,ccRecipients,bccRecipients,internetMessageHeaders',
        '$top':'2',
    })
    result = graph._request('GET', graph.GRAPH_ROOT+'/users/'+urllib.parse.quote(mail.SENDER,safe='')+
                            '/mailFolders/sentitems/messages?'+query, token=token)
    if not isinstance(result, dict) or not isinstance(result.get('value'), list):
        raise ValueError('Sent Items lookup was not confirmed.')
    hits = result['value']
    if (len(hits)>1 or result.get('@odata.nextLink') or any(not isinstance(hit,dict)
            or hit.get('internetMessageId')!=mid or hit.get('isDraft') for hit in hits)):
        raise ValueError('Sent Items lookup returned an unexpected result.')
    if hits and expected is not _PRESENCE_ONLY:
        _check_destination(hits[0],jobkey,expected)
    return bool(hits)


_SENT_DETAIL = 'The acknowledgment, recipients and reply thread match the saved draft in Outlook Sent Items.'


def _verify_sent(db,token,row):
    try:
        if not receipt_in_sent(token,row['job_key'],expected=row['draft']):
            return False
    except ReceiptMismatch as exc:
        with db() as connection:
            connection.execute("""UPDATE intake_receipts SET state='CHECK_SENT',detail=?
                WHERE job_key=? AND message_key=? AND state=? AND draft IS ?""",
                (str(exc),row['job_key'],row['message_key'],row['state'],row['draft']))
        raise
    with db() as connection:
        return connection.execute("""UPDATE intake_receipts SET state='VERIFIED_SENT',detail=?
            WHERE job_key=? AND message_key=? AND state=? AND draft IS ?""",
            (_SENT_DETAIL,row['job_key'],row['message_key'],row['state'],row['draft'])).rowcount==1


def recover_waiting(store,db,token,jobkey,key):
    """An office save resumed after file recovery. Never create a reservation."""
    initialize(db)
    with db() as c:
        row=c.execute('SELECT * FROM intake_receipts WHERE job_key=? AND message_key=?',
                      (jobkey,key)).fetchone()
    if not row:
        return None
    if row['state']!='WAITING_SOURCE' or row['draft'] is not None:
        return row['state']
    try:
        if _verify_sent(db,token,row):
            return 'VERIFIED_SENT'
    except ReceiptMismatch:
        return 'CHECK_SENT'
    except Exception:
        # Do not block the completed job save or send if lookup is unavailable.
        return 'WAITING_SOURCE'
    return finish(store,db,token,jobkey,key,recovery=True)


def reconcile_recent(db,token,*,limit=10):
    """Read-only Outlook checks for recent receipts. Never retry a send here."""
    initialize(db)
    now=datetime.now(timezone.utc)
    limit=max(0,min(int(limit),10))
    window=((now-timedelta(hours=24)).isoformat(),(now-timedelta(minutes=5)).isoformat())
    # Rotate the oldest checks first so a few stubborn failures can't hide
    # later ones. The transport grace period also avoids reporting live saves.
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS intake_receipt_checks
                  (job_key TEXT PRIMARY KEY, checked_at TEXT NOT NULL, checked_state TEXT NOT NULL, detail TEXT NOT NULL)""")
        c.execute('DELETE FROM intake_receipt_checks WHERE checked_at<?',(window[0],))
        rows=c.execute("""SELECT r.job_key,r.message_key,r.state,r.detail,r.created_at,r.draft
            FROM intake_receipts r LEFT JOIN intake_receipt_checks v
              ON r.job_key=v.job_key AND r.state=v.checked_state
            WHERE r.created_at BETWEEN ? AND ? AND r.state IN ('ACCEPTED','DISPATCHING','UNCERTAIN')
              AND (v.checked_at IS NULL OR v.checked_at<=?)
            ORDER BY v.checked_at,r.created_at,r.job_key LIMIT ?""",
            (*window,window[1],limit)).fetchall()
    for row in rows:
        try:
            if _verify_sent(db,token,row):
                continue
            detail='No exact acknowledgment found in Sent Items. Verify before taking further action.'
        except ReceiptMismatch as exc:
            detail=str(exc)
        except Exception:
            detail='Sent Items could not be checked. Delivery remains unconfirmed.'
        with db() as c:
            c.execute('INSERT OR REPLACE INTO intake_receipt_checks VALUES (?,?,?,?)',
                      (row['job_key'],now.isoformat(),row['state'],detail))
    # Check budget and cooldown apply to Outlook reads only. A warning stays
    # visible between polls until it clears or leaves the recent window.
    with db() as c:
        issues=c.execute("""SELECT r.job_key,r.message_key,r.state,
                  COALESCE(v.detail,r.detail,'Check the acknowledgment in the office portal.') AS detail
            FROM intake_receipts r LEFT JOIN intake_receipt_checks v
              ON r.job_key=v.job_key AND r.state=v.checked_state
            WHERE r.created_at BETWEEN ? AND ? AND r.state!='VERIFIED_SENT'
              AND (r.state!='ACCEPTED' OR (r.created_at<=? AND v.job_key IS NOT NULL))
            ORDER BY r.created_at,r.job_key""",(*window,(now-timedelta(minutes=15)).isoformat())).fetchall()
    return [dict(row) for row in issues]


def office_status(store, db, jobkey, action='status'):
    """Inspect one receipt; only an explicit pre-send failure can be retried."""
    initialize(db)
    with db() as connection:
        row = connection.execute('SELECT * FROM intake_receipts WHERE job_key=?',(jobkey,)).fetchone()
    if not row:
        return {'state':'NOT_RECORDED','detail':'No automatic acknowledgment is recorded for this job.','canRetry':False}
    state, detail = row['state'], row['detail'] or ''
    can_retry = state == 'REJECTED' or (state in ('WAITING_SOURCE','NEEDS_REVIEW') and row['draft'] is None)
    if action == 'status' or state == 'VERIFIED_SENT':
        return {'state':state,'detail':detail,'canRetry':can_retry}
    token = graph.access_token()
    try:
        if _verify_sent(db,token,row):
            return {'state':'VERIFIED_SENT','detail':_SENT_DETAIL,'canRetry':False}
    except ReceiptMismatch as exc:
        return {'state':'CHECK_SENT','detail':str(exc),'canRetry':False}
    if action == 'reconcile':
        return {'state':state,'detail':detail+' No exact acknowledgment was found in Sent Items.','canRetry':can_retry}
    if action!='retry' or not can_retry:
        raise ValueError('Retry requires a confirmed rejection or an acknowledgment that never reached Microsoft.')
    import operations_intake as intake
    ledger = store.get_sheet(intake.ledger_id(store),force=True)
    key = row['message_key']
    matches = [v for record in ledger.get('rows',[]) if (v:=intake.vals(ledger,record)).get('Message Key')==key]
    if len(matches)!=1 or matches[0].get('State')!='Imported' or matches[0].get('Job Key')!=jobkey:
        raise ValueError('The original intake must be confirmed before retrying an acknowledgment.')
    if not intake.retained_import(store,key,jobkey):
        raise ValueError('The original assignment could not be confirmed on this job.')
    import intake_readback
    intake_readback.recheck(store,db,jobkey,key)
    with db() as connection:
        claimed = connection.execute("UPDATE intake_receipts SET state='WAITING_SOURCE',draft=NULL,detail=? WHERE job_key=? AND message_key=? AND state=?",
                                     ('Office requested a verified retry.', jobkey,key,state)).rowcount
    if not claimed:
        return office_status(store,db,jobkey)
    separate = str(matches[0].get('Detail') or '').startswith('Work order saved separately from the source email ')
    finish(store,db,token,jobkey,key,separate=separate,recovery=True)
    return office_status(store,db,jobkey)


def recover_selected(store, db, token, ledger, raw):
    """Preflight all explicitly authorized holds, then use the normal send path."""
    import operations_intake as intake
    sender, jobs, expires = recovery_selection(raw)
    if not mail.SEND_ARMED:
        raise ValueError('Receipt sending is paused.')
    initialize(db)
    mail.initialize(db)
    sheets, ready, results = {}, [], {}
    ledger_values = [intake.vals(ledger, row) for row in ledger.get('rows', [])]
    with db() as c:
        enabled = c.execute("SELECT value FROM mail_bridge_meta WHERE key='live_after'").fetchone()
        if not enabled or not mail.after_activation(mail.now(), enabled[0]):
            raise ValueError('Receipt sending policy is not active.')
    for j in jobs:
        jobkey, key = j['jobKey'], j['messageKey']
        matching = [v for v in ledger_values if v.get('Message Key') == key]
        if len(matching) != 1 or matching[0].get('State') != 'Imported' or matching[0].get('Job Key') != jobkey:
            raise ValueError('An approved pair has no exact Imported ledger receipt.')
        with db() as c:
            imported = c.execute('SELECT * FROM operations_mail WHERE message_key=?',(key,)).fetchone()
            prior = c.execute('SELECT * FROM intake_receipts WHERE job_key=?',(jobkey,)).fetchone()
        if not imported or imported['state'] != 'Imported' or imported['job_key'] != jobkey:
            raise ValueError('An approved source is not confirmed in the import store.')
        if prior and prior['message_key'] != key:
            raise ValueError('An existing receipt belongs to a different original source.')
        area, rid = jobkey.split(':')
        sid = intake.AREA[area.title()]
        if sid not in sheets:
            sheets[sid] = store.get_sheet(sid, force=True)
        sheet = sheets[sid]
        rows = [r for r in sheet['rows'] if str(r['id']) == rid]
        if len(rows) != 1 or intake.vals(sheet,rows[0]).get('Portal Intake Key') != key:
            raise ValueError('An approved job no longer identifies the same original source.')
        if not _active(area,intake.vals(sheet,rows[0])):
            raise ValueError('A held or closed job cannot be acknowledged.')
        attachments = [a for a in store.list_row_attachments(sid,int(rid))
                       if a.get('name') in intake.review_source_names(key)]
        if len(attachments) != 1:
            raise ValueError('The original source email is missing or ambiguous.')
        route = mail.validate_route(mail.routing_source(store,sid,attachments[0]))
        if (route['from'] != [sender] or hashlib.sha256(route['messageId'].encode()).hexdigest() != key
                or set(route['to']) != set(j['to']) or set(route['cc']) != set(j['cc'])):
            raise ValueError('The retained original sender, thread or approved recipients do not match.')
        if prior and prior['state'] != 'WAITING_SOURCE':
            results[jobkey] = prior['state']
        elif receipt_in_sent(token, jobkey):
            results[jobkey] = 'ALREADY_IN_SENT'
        else:
            ready.append((jobkey, key, route))
    # No reservations or sends occur before every approved item is verified.
    for jobkey, key, route in ready:
        if datetime.now(timezone.utc) >= expires:
            results[jobkey] = 'EXPIRED'
            continue
        reserve(db,jobkey,key)
        results[jobkey] = finish(store,db,token,jobkey,key,expected_route=route) or 'NO_RECEIPT'
    return results


def run_configured_recovery(store, db, token, ledger):
    raw = os.getenv(RECOVERY_CONFIG,'').strip()
    if not raw or os.getenv('RENDER_SERVICE_ID','') != mail.OWNER_SERVICE:
        return
    # Avoid rereading the same approved or rejected batch every intake interval
    # on this process. Receipt state and exact Sent lookup also protect restarts.
    digest = hashlib.sha256(raw.encode()).hexdigest()
    if getattr(run_configured_recovery,'seen',None) == digest:
        return
    run_configured_recovery.seen = digest
    logger = logging.getLogger(__name__)
    try:
        results = recover_selected(store,db,token,ledger,raw)
    except Exception as exc:
        # Report only controlled messages, not provider payloads or routing data.
        if type(exc) is ValueError and str(exc).startswith(('Recovery selection', 'Recovery source',
                'Recovery recipient', 'Receipt sending', 'An approved', 'An existing',
                'The original source', 'The retained original', 'Sent Items lookup')):
            logger.warning('Scoped intake receipt recovery stopped: %s', str(exc))
        else:
            logger.warning('Scoped intake receipt recovery stopped (%s).', type(exc).__name__)
        return
    logger.warning('Scoped intake receipt recovery outcomes: %s',
                ', '.join(str(state) for state in results.values()))
