"""Signed portal workflow for held assignment emails. Originals are never deleted."""
import hashlib, hmac, json, os, re, sqlite3, time, urllib.parse
from datetime import date
import graph_import as graph
import operations_intake as intake
import intake_formats as formats
import intake_evidence as evidence
import intake_assignment as assignments
from intake_instructions import is_instruction

PATH = '/api/portal/intake-review'
STATES = {'Needs review', 'Import failed', 'Received'}

def authenticated(raw, headers, secret):
    stamp = headers.get('X-FDGC-Time', '')
    if not secret or not stamp.isdigit() or abs(time.time()-int(stamp)) > 300:
        return False
    canonical = 'fdgc-mail-bridge-v1\n'+stamp+'\nPOST\n'+PATH+'\n'+hashlib.sha256(raw).hexdigest()
    return hmac.compare_digest(hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest(), headers.get('X-FDGC-Signature',''))

def records(store):
    sid = intake.ledger_id(store)
    sheet = store.get_sheet(sid, force=True)
    return sid, [intake.vals(sheet, row) for row in sheet.get('rows', [])]

def find_message(token, key, include_inbox=False):
    # Resolve by stable source hash, never by a browser-supplied mailbox or Graph ID.
    user = urllib.parse.quote(graph.mailbox(), safe='')
    folders = ('Manual Review', 'Import Failed', 'inbox') if include_inbox else ('Manual Review', 'Import Failed')
    incomplete = False
    for name in folders:
        folder = 'inbox' if name == 'inbox' else graph.find_mail_folder_id(token, name)
        if not folder:
            continue
        url = graph.GRAPH_ROOT+'/users/'+user+'/mailFolders/'+urllib.parse.quote(folder,safe='')+'/messages?$top=100&$select=id,internetMessageId'
        try:
            for page in graph.message_pages(token, url):
                for item in page:
                    if hashlib.sha256(str(item.get('internetMessageId') or item['id']).encode()).hexdigest() == key:
                        return graph.get_message_details(token, item['id'])
        except ValueError:
            incomplete = True
    if incomplete:
        raise ValueError('Outlook returned an incomplete source listing. The email is still held. Refresh the queue and retry.')
    raise ValueError('This email is no longer in the review folders. Refresh the queue before continuing.')

def _review_source(message):
    """Do not treat an HTML quote without a From line as this sender's request."""
    body = message.get('body') or {}
    content = re.split(r'(?i)<blockquote\b|<div\b[^>]*\bclass=["\x27]gmail_quote\b',
                       str(body.get('content') or ''),maxsplit=1)[0]
    return dict(message,subject=str(message.get('subject') or ''),body=dict(body,content=content))


def _current_pid(message, address):
    """A label belongs to this site only when both occur in the current request."""
    if not (address and assignments.trusted(message)):
        return ''
    subject = str(message.get('subject') or '')
    if intake.is_reply_subject(subject):
        return ''
    direct, forwarded = assignments.current(_review_source(message))
    if not assignments.job_mailbox(message):
        forwarded = ''
    current = '\n'.join((subject, direct, forwarded))
    if not assignments.assignment_allowed(subject, direct+'\n'+forwarded) or intake.OTHER_CUSTOMER.search(current):
        return ''
    label = re.compile(r'\b(?:PID|PRISM)(?:[ \t]+(?:ID|Number|No\.?|for billing))?[ \t:#=-]*(\d{7,12})\b',re.I)
    ids = set(label.findall(current))
    if len(ids) != 1:
        return ''
    street = formats.STREET.replace('TRACE|TRCE', 'TRACE|TRCE|LOOP|LP|RUN|PL|PLACE|TRL|TRAIL|TER|TERRACE')
    sites = {intake.normalized_address(m[0]) for m in re.finditer(r'\b'+street+r'\b',current,re.I)}
    target = re.match(street+r'\b',address,re.I)
    if not target or sites != {intake.normalized_address(target[0])}:
        return ''
    # A different job's forwarded PID must not fill a street in the cover note.
    if forwarded and not label.search(subject+'\n'+direct) and not any(
            intake.normalized_address(m[0]) in sites for m in re.finditer(r'\b'+street+r'\b',forwarded,re.I)):
        return ''
    return next(iter(ids))


def _review_identifiers(item, message, *, suggest=False, linking=False):
    """Discard address-number defaults before they can match an unrelated row."""
    address = str(item.get('address') or '').strip()
    house = re.match(r'^(?:#\s*)?(\d{1,6})(?=(?:[A-Za-z]|-\w+)?\s+\S)',address)
    printed = item.get('printed_identifiers') or {}
    for field in ('pid','wo'):
        if printed.get(field):
            item[field] = printed[field]
            continue
        value = str(item.get(field) or '').strip()
        copied = bool(house and value.isdigit() and value.lstrip('0') == house[1].lstrip('0'))
        if copied:
            item[field] = ''
        # A deliberately empty field on an office save stays empty. For links,
        # empty values allow save_job_row to retain the existing identifiers.
        if field == 'pid' and not linking and (copied or (suggest and not value)):
            item[field] = _current_pid(message, address)


def suggested_review_fields(message, attachments, role):
    """Prefill evidence found in the source while leaving unknown fields editable."""
    if is_instruction(message):
        return {}
    try:
        item = intake.parse(message, attachments, allow_body_dispatch=False)
    except ValueError as exc:
        if str(exc) != intake.BODY_DISPATCH_FORMAT_HOLD:
            return {}
        try:
            documents = graph._candidate_document_texts(attachments)
            scope = intake.spectrum_scope(message,attachments,documents=documents)
            item = assignments.direct_dispatch(_review_source(message),attachments,documents,scope)
        except ValueError:
            return {}
        if not item:
            return {}
    _review_identifiers(item, message, suggest=True)
    suggested = {key: item[key] for key in ('address','city','market','type','pid','wo','ntp_due')
                 if item.get(key)}
    if item.get('type') == 'Project':
        if role != 'office':
            suggested.pop('type', None)
        elif not suggested.get('address') and item.get('pid'):
            title = re.sub(r'^\s*'+re.escape(item['pid'])+r'\s+', '', item['subject']).strip()
            if title and len(title) <= 250:
                suggested['address'] = title
    return suggested


def reviewed_item(payload, message):
    item = {k:str(payload.get(k,'')).strip() for k in ('address','city','market','type','pid','wo','ntp_due','body')}
    if item['market'] not in intake.AREA or not item['address'] or len(item['address'])>250:
        raise ValueError('Enter a job location and select Florence or Columbia.')
    job_types = ('Standard', 'CRQ', 'Outage', 'Project') if payload.get('role') == 'office' else ('Standard', 'CRQ', 'Outage')
    if item['type'] not in job_types:
        raise ValueError('Select a job category available to your account.')
    if not item['body'] or len(item['body'])>3000:
        raise ValueError('Enter reviewed work instructions, up to 3,000 characters.')
    if item['ntp_due']:
        date.fromisoformat(item['ntp_due'])
    item['subject'] = message.get('subject','')
    item['incident_id'] = formats.incident_id(item['subject'])
    _review_identifiers(item, message, linking=bool(payload.get('target')))
    return item

def handle(store, db, payload):
    if payload.get('action') not in ('resolve', 'dismiss'):
        return _handle(store, db, payload)
    key = str(payload.get('messageKey', ''))
    if not re.fullmatch(r'[a-f0-9]{64}', key):
        return _handle(store, db, payload)
    guard = intake.message_guard(key)
    if not guard.acquire(timeout=4):
        raise ValueError('This email is currently being saved. Check the queue for its result before trying again.')
    try:
        return _handle(store, db, payload)
    finally:
        guard.release()


def saved_review_job(store, key):
    """Find a partially created job by the immutable source email key."""
    matches = []
    for market, sheet_id in intake.AREA.items():
        sheet = store.get_sheet(sheet_id, force=True)
        for row in sheet.get('rows', []):
            if str(intake.vals(sheet, row).get('Portal Intake Key', '')) == key:
                matches.append(market.lower()+':'+str(row['id']))
    if len(matches) > 1:
        raise ValueError('More than one job contains this exact source key. Verify the matching job before proceeding.')
    return matches[0] if matches else ''


def _handle(store, db, payload):
    if payload.get('role') not in ('office','lead') or not str(payload.get('actor','')).strip():
        raise ValueError('Office or lead technician access required.')
    key = str(payload.get('messageKey',''))
    if not re.fullmatch(r'[a-f0-9]{64}',key):
        raise ValueError('Select an email from Manual Review.')
    sid, rows = records(store)
    row = next((r for r in rows if r.get('Message Key') == key),None)
    if not row:
        raise ValueError('Email intake record not found.')
    if row.get('State') == 'Imported':
        return {'jobKey':row.get('Job Key',''),'message':'This email has already been imported.'}
    if row.get('State') == 'Dismissed':
        return {'message':'This email was marked no job needed. Its original is retained.'}
    if row.get('State') not in STATES:
        raise ValueError('This record is not awaiting intake review.')
    action = payload.get('action')
    if action not in ('detail', 'resolve', 'dismiss'):
        raise ValueError('Unknown review action.')
    if action == 'dismiss':
        reason = str(payload.get('reason', '')).strip()
        if not reason or len(reason) > 1000:
            raise ValueError('Enter why no job is needed, up to 1,000 characters.')
        with db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS portal_intake_review (message_key TEXT PRIMARY KEY, actor TEXT, started REAL, job_key TEXT)')
            if c.execute('SELECT 1 FROM portal_intake_review WHERE message_key=?', (key,)).fetchone():
                raise ValueError('A review save has already started for this email. Check its job before marking it no job needed.')
    token = graph.access_token()
    message = find_message(token, key, include_inbox=True)
    if action == 'dismiss':
        destination = graph.ensure_mail_folder(token, 'Reviewed - No job')
        with db() as c:
            try:
                c.execute('INSERT INTO portal_intake_review VALUES (?,?,?,?)', (key, payload['actor'], time.time(), 'DISMISSED'))
            except sqlite3.IntegrityError:
                raise ValueError('Another review action is already recorded. Refresh before continuing.')
        detail = 'No job needed. Reviewed by '+str(payload['actor'])[:200]+'. Reason: '+reason+' Original email and files retained.'
        intake.audit(store, sid, key, State='Dismissed', Detail=detail)
        with db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS operations_mail (message_key TEXT PRIMARY KEY, job_key TEXT, state TEXT)')
            c.execute('INSERT OR REPLACE INTO operations_mail VALUES (?,?,?)', (key, '', 'Dismissed'))
        warning = ''
        try:
            graph.move_message(token, message['id'], destination)
        except Exception:
            warning = ' The original remains in Manual Review in Outlook; its archive move needs attention.'
        return {'message':'Marked no job needed. No job was created; original email and files retained.'+warning}
    if payload.get('action') == 'detail':
        # Raw source is office-only; leads receive the subject, reason and operational form.
        result = {'subject':message.get('subject',''),'received':message.get('receivedDateTime',''),'reason':row.get('Detail','')}
        metadata = []
        if payload['role']=='office':
            result['body'] = graph._plain_text(message.get('body',{}).get('content',''))[:24000]
            metadata = graph.list_attachment_metadata(token,message['id'])
            result['files'] = [a.get('name','File') for a in metadata]
        result['suggested'] = suggested_review_fields(message, metadata, payload['role'])
        return result
    if payload.get('action') != 'resolve':
        raise ValueError('Unknown review action.')
    if is_instruction(message):
        raise ValueError('Confirm the affected job separately, apply the instruction there and mark the message no job needed.')
    item = reviewed_item(payload, message)
    expected = str(payload.get('target', ''))
    with db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS portal_intake_review (message_key TEXT PRIMARY KEY, actor TEXT, started REAL, job_key TEXT)')
        prior = c.execute('SELECT * FROM portal_intake_review WHERE message_key=?', (key,)).fetchone()
    previous = str(prior['job_key'] or '') if prior else ''
    pending_target = previous.removeprefix('PENDING:') if previous.startswith('PENDING:') else ''
    if pending_target:
        if expected and expected != pending_target:
            raise ValueError('This email already has a different job selected. Retry with the original job.')
        expected = pending_target
    recovered = saved_review_job(store, key) if prior and not pending_target else ''
    if previous and not pending_target:
        if recovered and recovered != previous or not intake.retained_import(store, key, previous):
            raise ValueError('The previous save could not be verified. Its job and original email must be checked before retrying.')
        recovered = previous
    if recovered and expected and expected != recovered:
        raise ValueError('This email was already saved to a different job. Refresh and open the saved job before retrying.')
    stats = dict(created=0, updated=0, failed=0, ignored=0, replies=0)
    if recovered:
        market, rid = recovered.split(':', 1)
        if market.title() not in intake.AREA:
            raise ValueError('The saved job is no longer on an active board.')
        if not prior['job_key']:
            files, stream = intake.review_attachment_inputs(token, message['id'])
            stats['attachment_followup'] = intake.capture_review_files(
                store, token, message, intake.AREA[market.title()], int(rid), files, key, stream=stream)
        jobkey = recovered
        import intake_readback
        intake_readback.recheck(store,db,jobkey,key)
    else:
        item['_review_target'] = expected
        files, stream = intake.review_attachment_inputs(token, message['id'])
        printed = evidence.printed_identifiers(graph._candidate_document_texts(files), item.get('address',''), item, files)
        if printed:
            item.update(printed, printed_identifiers=printed)
            if printed.get('city'):
                city = printed['city']
                market = assignments.market(city)
                if not market:
                    raise ValueError('The printed city is not mapped to a portal area. Check the job routing.')
                item['market'] = market
        linked = intake.thread_match(store, message)
        if linked:
            item.update(intake.retained_printed_identifiers(linked[3], item))
        found = intake.locate(store, item, linked)
        if expected:
            if not found or found[0].lower()+':'+str(found[2]['id']) != expected:
                raise ValueError('The reviewed details do not uniquely match the selected existing job. Check its location, PID and work order.')
            if found[0] == 'History':
                raise ValueError('Historical jobs require office review before changing their source record.')
        elif found:
            raise ValueError('An existing job matches this email. Select that job to link the source instead of creating a duplicate.')
        with db() as c:
            claim = 'PENDING:'+expected if expected else ''
            c.execute(
                'INSERT INTO portal_intake_review VALUES (?,?,?,?) ON CONFLICT(message_key) DO UPDATE SET actor=excluded.actor, started=excluded.started, job_key=excluded.job_key',
                (key, payload['actor'], time.time(), claim),
            )
        item['_review_stream'] = stream
        jobkey = intake.save_message(store, token, message, item, files, key, stats, db=db)
    if expected and jobkey != expected:
        raise ValueError('Source job changed while saving. Office review required.')
    area,rid = jobkey.split(':')
    attachments = store.list_row_attachments(intake.AREA[area.title()],int(rid))
    if not any(a.get('name') in intake.review_source_names(key) for a in attachments):
        raise ValueError('Original email retention could not be confirmed. Review the saved job before retrying.')
    if recovered and payload['role']=='office':
        from intake_receipt import recover_waiting
        stats['acknowledgment'] = recover_waiting(store,db,token,jobkey,key)
    file_followup = stats.get('attachment_followup', '')
    if file_followup:
        intake.write(store, intake.AREA[area.title()], {
            'Portal Field Document Review': 'Source file follow-up: '+file_followup,
        }, int(rid))
    detail = 'Reviewed in portal by '+str(payload['actor'])[:200]+'. '
    detail += ('Original email retained. Source file follow-up: '+file_followup
               if file_followup else 'Source email and work files retained.')
    if stats.get('acknowledgment'):detail+=' Receipt acknowledgment: '+stats['acknowledgment']+'.'
    with db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS operations_mail (message_key TEXT PRIMARY KEY, job_key TEXT, state TEXT)')
        c.execute('INSERT OR REPLACE INTO operations_mail VALUES (?,?,?)', (key, jobkey, 'Imported'))
        c.execute('UPDATE portal_intake_review SET job_key=? WHERE message_key=?', (jobkey, key))
    intake.audit(store,sid,key,State='Imported',Detail=detail,**{'Job Key':jobkey})
    warning = ''
    try:
        graph.move_message(token,message['id'],graph.ensure_mail_folder(token,'Imported'))
    except Exception:
        warning = ' The original remains in Outlook; its folder move needs office attention.'
    confirmation = ('Job saved and original email retained. Attachment follow-up: '+file_followup
                    if file_followup else 'Job saved. Original email and work files retained.')
    return {'jobKey': jobkey, 'message': confirmation+warning}

def install(app, store, db):
    from flask import request, jsonify
    @app.post(PATH)
    def portal_intake_review():
        secret=os.getenv('GRAYCLIFF_BRIDGE_SECRET','') or store.token
        if not authenticated(request.get_data(),request.headers,secret):
            return jsonify({'error':'Unauthorized'}),403
        try:
            return jsonify(handle(store,db,request.get_json() or {}))
        except ValueError as exc:
            return jsonify({'error':str(exc)}),400
        except Exception as exc:
            app.logger.warning('Manual Review save interrupted (%s, status %s)', type(exc).__name__, getattr(exc, 'code', 'unknown'))
            return jsonify({'error':'The review could not finish saving. Retry this review to resume the same job and its remaining files.'}),503
