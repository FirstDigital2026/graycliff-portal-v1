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

def finish(store,db,token,jobkey,key,*,expected_route=None,separate=False):
    initialize(db)
    with db() as c:row=c.execute('SELECT * FROM intake_receipts WHERE job_key=?',(jobkey,)).fetchone()
    if not row or row['message_key']!=key:return None
    if row['state'] not in ('WAITING_SOURCE',):return row['state']
    try:
        mail.initialize(db)
        with db() as c:policy=c.execute("SELECT value FROM mail_bridge_meta WHERE key='live_after'").fetchone()
        if not mail.SEND_ARMED or not policy or not mail.after_activation(row['created_at'],policy[0]):
            with db() as c:c.execute("UPDATE intake_receipts SET state='PAUSED',detail='Receipt sending is paused. No automatic release.' WHERE job_key=? AND state='WAITING_SOURCE'",(jobkey,))
            return 'PAUSED'
        import operations_intake as intake
        area,rid=jobkey.split(':');sid=intake.AREA[area.title()]
        sheet=store.get_sheet(sid,force=True);record=next((r for r in sheet['rows'] if str(r['id'])==rid),None)
        if not record:raise ValueError('New job no longer exists.')
        values=intake.vals(sheet,record)
        from intake_tracking import office_hold
        if office_hold(values):
            raise ValueError('A job on office hold cannot be acknowledged.')
        if values.get('Portal Intake Key')!=key:raise ValueError('Receipt source does not identify this new job.')
        class SourceStore:
            def list_row_attachments(self,sheet_id,row_id):
                return [a for a in store.list_row_attachments(sheet_id,row_id) if a.get('name') in intake.review_source_names(key)]
            def download_attachment(self,*args):return store.download_attachment(*args)
        route=mail.resolve_thread(SourceStore(),token,{'sheetId':sid,'rowId':rid})
        if expected_route is not None and route != expected_route:
            raise ValueError('Receipt routing changed after approval.')
        message=draft(jobkey,str(values.get('Task Name','')),route)
        if separate:
            message.update(subject='Job received - '+message['title'],parent='',references=[])
        with db() as c:
            changed=c.execute("UPDATE intake_receipts SET state='DISPATCHING',draft=?,detail='Receipt claimed before transport.' WHERE job_key=? AND state='WAITING_SOURCE'",(json.dumps(message),jobkey)).rowcount
        if changed!=1:return 'ALREADY_CLAIMED'
        try:
            graph._request('POST',graph.GRAPH_ROOT+'/users/'+urllib.parse.quote(mail.SENDER,safe='')+'/sendMail',token=token,body=base64.b64encode(mail.mime_message(message)),headers={'Content-Type':'text/plain'})
        except Exception as exc:
            # These HTTP responses explicitly rejected the request. A timeout or
            # server error might have followed acceptance and is never retried.
            failure = exc.__cause__ if isinstance(exc,graph.GraphImportError) else exc
            rejected = isinstance(failure,HTTPError) and failure.code in (400,401,403,404,413,415,422,429)
            state, detail = ('REJECTED',f'Microsoft rejected the acknowledgment (HTTP {failure.code}).') if rejected else (
                'UNCERTAIN','Provider outcome uncertain. Check Sent Items before taking further action.')
            with db() as c:c.execute('UPDATE intake_receipts SET state=?,detail=? WHERE job_key=?',(state,detail,jobkey))
            return state
        with db() as c:c.execute("UPDATE intake_receipts SET state='ACCEPTED',detail='Receipt accepted by Microsoft; delivery not confirmed.' WHERE job_key=?",(jobkey,))
        return 'ACCEPTED'
    except Exception:
        with db() as c:c.execute("UPDATE intake_receipts SET state='NEEDS_REVIEW',detail='Original-thread receipt needs review. Job import remains saved; no recipients guessed.' WHERE job_key=? AND state='WAITING_SOURCE'",(jobkey,))
        return 'NEEDS_REVIEW'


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


def receipt_in_sent(token, jobkey):
    event = 'receipt-'+hashlib.sha256(jobkey.encode()).hexdigest()
    mid = '<fdgc-'+event+'@firstdigitalsc.com>'
    query = urllib.parse.urlencode({
        '$filter':"internetMessageId eq '"+mid+"'",
        '$select':'internetMessageId',
        '$top':'2',
    })
    result = graph._request('GET', graph.GRAPH_ROOT+'/users/'+urllib.parse.quote(mail.SENDER,safe='')+
                            '/mailFolders/sentitems/messages?'+query, token=token)
    if not isinstance(result, dict) or not isinstance(result.get('value'), list):
        raise ValueError('Sent Items lookup was not confirmed.')
    hits = result['value']
    if any(hit.get('internetMessageId') != mid for hit in hits):
        raise ValueError('Sent Items lookup returned an unexpected result.')
    return bool(hits)


def office_status(store, db, jobkey, action='status'):
    """Inspect one receipt; only an explicit pre-send failure can be retried."""
    initialize(db)
    with db() as connection:
        row = connection.execute('SELECT * FROM intake_receipts WHERE job_key=?',(jobkey,)).fetchone()
    if not row:
        return {'state':'NOT_RECORDED','detail':'No automatic acknowledgment is recorded for this job.','canRetry':False}
    state, detail = row['state'], row['detail'] or ''
    can_retry = state == 'REJECTED' or (state == 'NEEDS_REVIEW' and not row['draft'])
    if action == 'status' or state == 'VERIFIED_SENT':
        return {'state':state,'detail':detail,'canRetry':can_retry}
    token = graph.access_token()
    if receipt_in_sent(token,jobkey):
        detail = 'The exact acknowledgment is present in Outlook Sent Items.'
        with db() as connection:
            connection.execute("UPDATE intake_receipts SET state='VERIFIED_SENT',detail=? WHERE job_key=?",(detail,jobkey))
        return {'state':'VERIFIED_SENT','detail':detail,'canRetry':False}
    if action == 'reconcile':
        return {'state':state,'detail':detail+' No exact acknowledgment was found in Sent Items.','canRetry':can_retry}
    if not can_retry:
        raise ValueError('Retry requires a confirmed rejection or an acknowledgment that never reached Microsoft.')
    import operations_intake as intake
    ledger = store.get_sheet(intake.ledger_id(store),force=True)
    key = row['message_key']
    matches = [v for record in ledger.get('rows',[]) if (v:=intake.vals(ledger,record)).get('Message Key')==key]
    if len(matches)!=1 or matches[0].get('State')!='Imported' or matches[0].get('Job Key')!=jobkey:
        raise ValueError('The original intake must be confirmed before retrying an acknowledgment.')
    if not intake.retained_import(store,key,jobkey):
        raise ValueError('The original assignment could not be confirmed on this job.')
    with db() as connection:
        claimed = connection.execute("UPDATE intake_receipts SET state='WAITING_SOURCE',detail=? WHERE job_key=? AND message_key=? AND state=?",
                                     ('Office requested a verified retry.', jobkey,key,state)).rowcount
    if not claimed:
        return office_status(store,db,jobkey)
    separate = str(matches[0].get('Detail') or '').startswith('Work order saved separately from the source email ')
    finish(store,db,token,jobkey,key,separate=separate)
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
        from intake_tracking import office_hold
        if office_hold(intake.vals(sheet,rows[0])):
            raise ValueError('A job on office hold cannot be acknowledged.')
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
