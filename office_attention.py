"""Office-only billing exceptions and per-job acknowledgment checks."""

import hashlib
import json
import re
from urllib.parse import quote, urlencode

import billing_closeout
import billing_recaps
import financial_workflow
import graph_import as graph
import intake_alerts
import intake_receipt
import operations_intake as intake


def mailbox_key(message):
    return hashlib.sha256(str(message.get('internetMessageId') or message['id']).encode()).hexdigest()


def billing_messages(token):
    folder = graph.find_mail_folder_id(token,'Billing Review')
    if not folder:
        return []
    fields = urlencode({'$top':'50', '$select':'id,subject,receivedDateTime,internetMessageId'})
    url = f'{graph.GRAPH_ROOT}/users/{quote(graph.mailbox(),safe="")}/mailFolders/{quote(folder,safe="")}/messages?{fields}'
    return [message for page in graph.message_pages(token,url) for message in page]


def billing_row(db, message):
    key = mailbox_key(message)
    with db() as connection:
        recorded = connection.execute('SELECT kind,state,detail FROM financial_processing WHERE message_key=?',(key,)).fetchone()
        saved = connection.execute('SELECT snapshot FROM private_billing_closeout_messages WHERE message_key=?',(key,)).fetchone()
    matches = []
    if saved:
        matches = [{'key':job['jobKey'], 'title':job['title']} for job in json.loads(saved['snapshot'])
                   if job.get('jobKey') and job.get('title')]
    return {'messageKey':key, 'subject':message.get('subject') or '(No subject)', 'received':message.get('receivedDateTime',''),
            'kind':recorded[0] if recorded else 'Billing email', 'state':recorded[1] if recorded else 'Needs attention',
            'detail':recorded[2] if recorded else 'No previous billing check is recorded. Recheck to verify the source and find the job.',
            'matches':matches}


def billing_match(store, db, token, key, messages):
    source = next((message for message in messages if mailbox_key(message)==key),None)
    if not source:
        raise ValueError('This message has left Billing Review. Refresh the list.')
    attachments = graph.list_attachment_metadata(token,source['id'])
    names = [file['name'] for file in attachments if billing_closeout.issued_workbook(file.get('name',''))]
    jobs = billing_closeout.jobs(store) if names else []
    row = billing_row(db,source)
    if not row['matches']:
        matches = [billing_closeout.sheets.match_job(name,jobs,source.get('subject','')) for name in names]
        row['matches'] = [{'key':job['jobKey'],'title':job['title']} for job in matches if job]
        if names and not row['matches']:
            row['detail'] += ' The workbook does not uniquely identify a job.'
    return row


def recheck_billing(store,db,token,key,messages):
    source = next((message for message in messages if mailbox_key(message)==key),None)
    if not source:
        raise ValueError('This message has left Billing Review. Refresh the list.')
    with intake.message_guard(key):
        # Resolve a source ID from the actual folder again under the same lock as intake.
        current = next((message for message in billing_messages(token) if mailbox_key(message)==key),None)
        if not current:
            raise ValueError('This message has left Billing Review. Refresh the list.')
        message = graph.get_message_details(token,current['id'])
        if mailbox_key(message) != key:
            raise ValueError('Outlook returned a different billing source.')
        attachments = graph.list_attachments(token,message['id'],inline_content=False)
        kind = 'Billing email'
        try:
            if billing_closeout.candidate(message,attachments):
                kind = 'Issued billing'
                result = billing_closeout.ingest(store,db,message,attachments,key,token)
            elif billing_recaps.candidate(message,attachments):
                kind = 'Billing recap'
                sid = intake.ledger_id(store)
                result = billing_recaps.ingest(store,db,message,attachments,key,token,sid)
                waiting = result['state']=='Needs review'
                intake.audit(store,sid,key,State='Billing review' if waiting else result['state'],Detail=result['detail'])
                result['state'] = 'Needs attention' if waiting else 'Completed'
            else:
                raise ValueError('The attachments do not identify an issued billing package or recap. Check the original email in Outlook.')
        except ValueError as exc:
            result = {'state':'Needs attention','detail':str(exc)[:350]}
        except Exception:
            result = {'state':'Needs attention','detail':'Billing confirmation was interrupted. The original email is still in Billing Review.'}
        financial_workflow.record(db,key,kind,result['state'],result['detail'],message.get('subject',''),message.get('receivedDateTime',''))
        if result['state']=='Completed':
            graph.move_message(token,message['id'],graph.ensure_mail_folder(token,'Imported'))
        return result


def handle(store,db,payload):
    action, role = payload.get('action'), payload.get('role')
    if role not in ('office','lead'):
        raise PermissionError('Office or lead technician access required.')
    if action=='delivery_issues':
        # The signed office bridge supplies the authenticated portal actor.
        actor=payload.get('actor')
        if not isinstance(actor,str) or actor.strip().casefold()!=intake_alerts.RECIPIENT.casefold():
            raise PermissionError('Only the designated intake recipient can view delivery issues.')
        from intake_monitor import office_delivery_issues
        return {'issues':office_delivery_issues(db)}
    if action in ('billing_list','billing_inspect','billing_recheck'):
        if role!='office':
            raise PermissionError('Office access is required for billing review.')
        financial_workflow.initialize(db)
        billing_closeout.initialize(db)
        token = graph.access_token()
        messages = billing_messages(token)
        if action=='billing_list':
            rows = [billing_row(db,message) for message in messages]
            return {'rows':sorted(rows,key=lambda row:row['received'],reverse=True)}
        key = str(payload.get('messageKey') or '')
        if not re.fullmatch(r'[0-9a-f]{64}',key):
            raise ValueError('Choose a message in Billing Review.')
        if action=='billing_inspect':
            return billing_match(store,db,token,key,messages)
        return recheck_billing(store,db,token,key,messages)
    if action=='review_alert':
        key = str(payload.get('messageKey') or '')
        if not re.fullmatch(r'[0-9a-f]{64}',key):
            raise ValueError('Choose an assignment awaiting review.')
        return {'alert':intake_alerts.status(db,key,graph.access_token())}
    if action not in ('status','reconcile','retry','alert_reconcile'):
        raise ValueError('Choose an available office action.')
    if action=='retry' and role!='office':
        raise PermissionError('Office access is required to retry customer mail.')
    jobkey = str(payload.get('jobKey') or '')
    if not re.fullmatch(r'(florence|columbia|history):[0-9]+',jobkey):
        raise ValueError('Choose an operational job.')
    if role!='office' and jobkey.startswith('history:'):
        raise PermissionError('Office access is required for archived jobs.')
    result = intake_receipt.office_status(store,db,jobkey, 'status' if action=='alert_reconcile' else action)
    key = str(payload.get('messageKey') or '')
    if re.fullmatch(r'[0-9a-f]{64}',key):
        result['alert'] = intake_alerts.status(db,key, graph.access_token() if action=='alert_reconcile' else None)
    return result
