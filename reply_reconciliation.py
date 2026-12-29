"""Reconcile one verified internal reply to a held job without releasing any work."""
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesHeaderParser
import hashlib
import json
import os
import re

import field_documents as docs
import operations_intake as op


def _require(value):
    if not value:
        raise ValueError('Reply reconciliation could not be confirmed.')


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _files(store,sid,rid):
    files=store.list_row_attachments(sid,rid)
    result={f['name']:f for f in files}
    _require(len(result)==len(files))
    return result


def _evidence(store,sid,source,target,spec):
    """Check the held copies without deleting or bulk copying any attachments."""
    reply='Email-'+spec['reply'][:20]+'.eml'
    _require(reply in source and len(source)==spec['source_count'])
    _require(len(target)-int(reply in target)==spec['existing_count'])
    _require(len(op.review_source_names(spec['anchor']).intersection(target))==1)
    def download(f):
        _require(0<int(f['sizeInKb'])<=24576)
        raw,name,_=store.download_attachment(sid,f['id'])
        _require(name==f['name'] and 0<len(raw)<=25*1024**2)
        return raw
    raw=download(source[reply])
    header=BytesHeaderParser(policy=policy.default).parsebytes(raw)
    _require(len(header.get_all('Message-ID',[]))==1 and
             _hash(str(header['Message-ID']).strip().encode())==spec['reply'])
    _require(len(header.get_all('From',[]))==1 and len(header['From'].addresses)==1
             and header['From'].addresses[0].domain.casefold()=='firstdigitalsc.com')
    _require(op.is_reply_subject(str(header['Subject'])) and spec['pid'] in str(header['Subject']))
    count=pairs=0
    for name,f in source.items():
        if name==reply:
            continue
        if name in target:
            _require(f['sizeInKb']==target[name]['sizeInKb'])
            count+=1
            continue
        if re.fullmatch(r'(?:emailbanner|graycliffemailonly)[\w.-]*\.png',name,re.I):
            continue
        stem,ext=os.path.splitext(name)
        digest=_hash(download(f))
        dest=target.get(stem+'-'+digest[:10]+ext)
        _require(dest and _hash(download(dest))==digest)
        pairs+=1
    _require(count==spec['same'] and pairs==spec['file_pairs'])
    return reply,raw


def reconcile(store,db,spec,now):
    expiry=datetime.fromisoformat(spec['expires'].replace('Z','+00:00'))
    _require(now<expiry<=now+timedelta(minutes=30))
    market=spec['market']
    sid=op.AREA[market]
    src,dst=spec['src'],spec['dst']
    old,new=(market.lower()+':'+str(r) for r in (src,dst))
    _require(src!=dst and spec['anchor']!=spec['reply'] and all(
        re.fullmatch('[a-f0-9]{64}',spec[key]) for key in ('anchor','reply','thread')))
    ledger,=[s['id'] for s in store.list_sheets() if s['name']==op.LEDGER]

    def check():
        board=store.get_sheet(sid,force=True)
        rows={r['id']:op.vals(board,r) for r in board['rows'] if r['id'] in (src,dst)}
        a,b=rows[src],rows[dst]
        _require(not any(a.get(k) for k in ('Task Name','Status','Portal Intake Key','Portal Project ID',
                                           'Assigned Technician','Portal Claimed By','Portal Email Threads')))
        _require(b.get('Task Name')==spec['title'] and b.get('Portal Intake Key')==spec['anchor']
                 and b.get('Portal Project ID')==spec['pid'] and b.get('Status')=='On hold'
                 and not docs._protected(b) and not b.get('Assigned Technician') and not b.get('Portal Claimed By'))
        _require(any(_hash(t.encode())==spec['thread'] for t in json.loads(b['Portal Email Threads'])))
        log=store.get_sheet(ledger,force=True)
        records=[(r['id'],op.vals(log,r)) for r in log['rows']]
        (row,entry),=[pair for pair in records if pair[1].get('Message Key')==spec['reply']]
        parent,=[v for _,v in records if v.get('Message Key')==spec['anchor']]
        _require(row==spec['reply_row'] and entry.get('State')==parent.get('State')=='Imported'
                 and entry.get('Job Key') in (old,new) and parent.get('Job Key')==new
                 and op.subject_key(entry.get('Subject',''))==op.subject_key(parent.get('Subject',''))
                 and parent['Received At']<entry['Received At'])
        return b,entry

    prior,record=check()
    name,raw=_evidence(store,sid,_files(store,sid,src),_files(store,sid,dst),spec)
    with op.JOB_WRITE_GUARD,docs._locked():
        current,entry=check()
        _require(record==entry and current==prior and datetime.now(timezone.utc)<expiry)
        files=_files(store,sid,dst)
        policy_map=docs.read_policy(current)
        _require(policy_map.get('_version')==docs.POLICY_VERSION and policy_map.get('_held'))
        decisions={k for k in policy_map if k.isdecimal()}
        existing={str(f['id']) for filename,f in files.items() if filename!=name}
        _require(decisions==existing or (name in files and decisions==existing|{str(files[name]['id'])}))
        if name not in files:
            _require(len(files)==spec['existing_count'])
            store.attach_file_to_row(sid,dst,filename=name,mime_type='message/rfc822',data=raw)
            files=_files(store,sid,dst)
        aid=files[name]['id']
        _require(store.download_attachment(sid,aid)[0]==raw)
        current,entry=check()
        _require(prior==current and entry==record)
        decision={k:v for k,v in policy_map.items() if k.isdecimal()}
        decision[str(aid)]={'mode':'office'}
        _require(set(decision)=={str(f['id']) for f in files.values()})
        patch,_,_=docs._pack(decision,current,policy_map.get('_ntp'),held=True)
        if (current.get('Portal Email Updated At') or '')<entry['Received At']:
            patch['Portal Email Updated At']=entry['Received At']
        if any(current.get(k)!=v for k,v in patch.items()):
            op.write(store,sid,patch,dst)
        updated,entry=check()
        _require(entry==record and docs.read_policy(updated).get(str(aid),{}).get('mode')=='office')
        _require(all(updated.get(k)==v for k,v in patch.items()))
        if entry['Job Key']==old:
            op.write(store,ledger,{'Job Key':new,
                     'Detail':'Internal reply verified against the original thread and retained on the held job. Prior attachment row preserved.'},
                     spec['reply_row'])
        _require(check()[1]['Job Key']==new)
        with db() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations_mail'").fetchone():
                conn.execute("UPDATE operations_mail SET job_key=? WHERE message_key=? AND job_key=? AND state='Imported'",
                             (new,spec['reply'],old))
        return len(files)


def selected(store,db):
    from mail_automation import OWNER_SERVICE
    if os.getenv('RENDER_SERVICE_ID')!=OWNER_SERVICE:
        return
    try:
        spec=json.loads(os.environ['GRAYCLIFF_REPLY_REPAIR'])
        size=reconcile(store,db,spec,datetime.now(timezone.utc))
        print('Reply reconciliation verified',size,flush=True)
    except Exception as exc:
        import traceback
        print('Reply reconciliation stopped',type(exc).__name__,
              [f.lineno for f in traceback.extract_tb(exc.__traceback__) if f.filename.endswith(('reply_reconciliation.py','smartsheet_api.py'))],
              getattr(exc.__cause__,'code',0),flush=True)
