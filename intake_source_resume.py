"""Resume a confirmed return job after an empty attachment page interrupted filing."""
import hashlib
import json
import re

import intake_receipt
import operations_intake as op


def eligible(fields, now):
    return (fields.get('State') == 'Import failed'
            and bool(re.fullmatch(r'(florence|columbia):[1-9][0-9]*', str(fields.get('Job Key') or '')))
            and str(fields.get('Detail') or '').startswith(
                'Failed while saving job and source files. SmartsheetError: Attachment pagination changed during retrieval.')
            and op.recent_source(fields.get('Received At'), now)
            and op.recognition_retry_due(fields, now, delay_minutes=1))


def _target(store, db, key, job, item):
    area, rid = job.split(':')
    sid = op.AREA[area.title()]
    if not item.get('_return_visit') or item.get('market') != area.title() or not item.get('pid'):
        raise ValueError('Return request not verified.')
    with db() as c:
        claim = c.execute('SELECT actor,job_key FROM portal_intake_review WHERE message_key=?', (key,)).fetchone()
        prior = c.execute('SELECT state,job_key FROM operations_mail WHERE message_key=?', (key,)).fetchone()
        receipt = c.execute('SELECT state,draft FROM intake_receipts WHERE job_key=? AND message_key=?', (job,key)).fetchone()
        shift = c.execute('SELECT value FROM operations_meta WHERE key=?', ('auto_shift:'+key,)).fetchone()
    if ((claim and (claim[0] != 'Automatic intake reconciliation' or claim[1]))
            or (prior and (prior[0] != 'Saving job' or prior[1]))
            or not (claim or prior) or not shift or not receipt
            or receipt[0] != 'WAITING_SOURCE' or receipt[1] is not None):
        raise ValueError('Office or delivery claim changed.')
    expected = json.loads(shift[0])
    v = intake_receipt._current_job(store, sid, rid, area, key)
    title = f"{item['pid']} · {item['address']} · No light return visit"
    if (v.get('Status') != 'Assigned' or v.get('Portal Job Type') != 'Outage'
            or str(v.get('Portal Project ID')) != str(item['pid']) or v.get('Task Name') != title
            or v.get('City') != item['city'] or not isinstance(expected, dict)
            or any(not expected.get(k) or expected[k] != v.get(k)
                   for k in ('Portal Claimed By','Assigned Technician','Portal Assigned At'))):
        raise ValueError('The saved return or assignment changed.')
    found = []
    for board in op.AREA.values():
        sheet = store.get_sheet(board, force=True)
        found.extend((board, str(r['id'])) for r in sheet['rows']
                     if op.vals(sheet, r).get('Portal Intake Key') == key)
    if found != [(sid, rid)]:
        raise ValueError('Ambiguous original job.')
    return sid, int(rid), expected


def resume(store, db, token, ledger_id, failed, imported, holds, now, stats, direct):
    from intake_direct import conflict
    from intake_guards import check_withdrawal, withdrawals
    from intake_monitor import report
    candidates = {k:v for k,v in holds.items() if eligible(v,now)}
    if not candidates:
        return
    for key, mid in op.retry_candidates(token, failed, candidates, set(), limit=4):
        guard = op.message_guard(key)
        if not guard.acquire(blocking=False):
            continue
        fields = candidates[key]
        job = fields['Job Key']
        try:
            message = op.graph.get_message_details(token,mid)
            if (hashlib.sha256(str(message.get('internetMessageId') or '').encode()).hexdigest() != key
                    or not op.assignments.trusted(message)
                    or not op.recent_source(message.get('receivedDateTime'),now)):
                raise ValueError('Unverified assignment.')
            files = op.graph.list_attachments(token,mid,inline_content=False)
            if message.get('hasAttachments') or any(not a.get('isInline') for a in files):
                raise ValueError('Work attachments require verification.')
            item = op.message_item(store,message,files)
            if not item.get('_return_visit') or conflict(direct,message,item):
                raise ValueError('Return instructions could not be verified.')
            def confirm():
                sheet = store.get_sheet(ledger_id,force=True)
                rows = [op.vals(sheet,r) for r in sheet['rows']]
                entries = [r for r in rows if r.get('Message Key') == key]
                if len(entries)!=1 or entries[0].get('Job Key')!=job or not eligible(entries[0],now):
                    raise ValueError('Intake record changed.')
                check_withdrawal(dict(message,_withdrawn=withdrawals(rows)),item,key,creating=True)
                return _target(store,db,key,job,item)
            sid,rid,expected = confirm()
            message['_original_mime'] = op.original_before_write(token,message)
            op.capture_email_files(store,token,message,sid,rid,files,key)
            if not op.retained_import(store,key,job) or confirm() != (sid,rid,expected):
                raise ValueError('Return source not verified.')
            import intake_readback
            intake_readback.recheck(store,db,job,key)
            phone = op.notify_import_assignment(store,job,key,db,expected=expected) or {}
            ack = intake_receipt.recover_waiting(store,db,token,job,key)
            reason = []
            if phone.get('state') != 'ACCEPTED':
                reason.append('Confirm dispatch with the technician now.')
            if ack not in ('ACCEPTED','VERIFIED_SENT'):
                reason.append('Verify the acknowledgment against Sent Items before retrying.')
            try:
                from field_documents import sync_row
                sync_row(store,sid,rid)
            except Exception:
                reason.append('Check field visibility of retained files.')
            with db() as c:
                c.execute("INSERT OR REPLACE INTO operations_mail VALUES (?,?, 'Imported')",(key,job))
                c.execute("UPDATE portal_intake_review SET job_key=? WHERE message_key=? AND actor=?",
                          (job,key,'Automatic intake reconciliation'))
            detail = ('Original email restored to verified return job. Receipt acknowledgment: '+str(ack)
                      +'. Phone alert: '+str(phone.get('state') or 'CHECK')+'.')
            if reason:
                detail += ' Office action: '+' '.join(reason)
                report(db,token,stats,'action:'+key,fields.get('Subject'),' '.join(reason),job)
            if op.record_intake_state(store,ledger_id,key,stats,State='Imported',Detail=detail,**{'Job Key':job}):
                op.move_intake_message(token,mid,imported,stats)
            stats['sourceRestored'] = stats.get('sourceRestored',0)+1
        except Exception as exc:
            stats['sourceDeferred'] = stats.get('sourceDeferred',0)+1
            import traceback
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            print('Return source deferred:',type(exc).__name__,frame.name,frame.lineno,flush=True)
            report(db,token,stats,'action:'+key,fields.get('Subject'),
                   'Source recovery incomplete. Confirm dispatch and check the existing job before retrying.',job)
        finally:
            guard.release()
