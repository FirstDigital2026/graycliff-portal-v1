"""Expiring, explicitly selected transfer between linked phases on the same board."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re


def _check(ok):
    if not ok:
        raise ValueError('Phase copy verification failed.')


def _transfer(store,db,raw):
    import operations_intake as op
    cfg=json.loads(raw)
    _check(set(cfg)=={'source','target','files','expires','crq'})
    source,target,ids=cfg['source'],cfg['target'],cfg['files']
    _check(isinstance(ids,list) and len(ids)==4 and len(set(ids))==4 and source!=target
           and all(type(v) is int and 0<v<2**53 for v in [source,target,*ids]))
    _check(re.fullmatch(r'CRQ\d{6,15}',cfg['crq']))
    expires=datetime.fromisoformat(cfg['expires'].replace('Z','+00:00'))
    sid=op.AREA['Florence']

    def current():
        _check(expires.utcoffset()==timedelta(0) and
               timedelta(0)<expires-datetime.now(timezone.utc)<=timedelta(hours=1))
        board=store.get_sheet(sid,force=True)
        def row(rid):
            match,=[r for r in board['rows'] if r['id']==rid]
            return op.vals(board,match)
        parent,child=row(source),row(target)
        _check(parent.get('Portal Job Type')=='Standard' and child.get('Portal Job Type')=='CRQ'
               and child.get('Portal CRQ ID')==cfg['crq']
               and child.get('Portal Project ID') and parent.get('Portal Project ID')==child['Portal Project ID']
               and str(child.get('Notes') or '').split('\n')[0].strip()=='Overnight cutover for florence:'+str(source))
        return child['Portal Project ID']

    def files(rid):
        data=store._request('GET',f'/sheets/{sid}/rows/{rid}/attachments',
                            query={'includeAll':'true'},retries=2)
        items=data['data']
        _check(isinstance(items,list) and data.get('totalCount',len(items))==len(items)
               and (data.get('totalPages') or 0)<=1)
        return items

    def read(a):
        name=a['name']
        _check(a.get('attachmentType')=='FILE' and re.fullmatch(r'[^"\\/\x00-\x1f]+\.(?:xlsx|pdf)',name,re.I))
        body,actual,mime=store.download_attachment(sid,a['id'])
        _check(name==actual and body.startswith(b'%PDF-' if name.lower().endswith('.pdf') else b'PK\x03\x04'))
        return body,hashlib.sha256(body).digest()

    def exists(name,digest):
        matches=[a for a in files(target) if a['name'].casefold()==name.casefold()]
        if not matches:
            return False
        _check(len(matches)==1 and matches[0]['name']==name and read(matches[0])[1]==digest)
        return True

    pid=current()
    selected=[a for a in files(source) if a['id'] in ids]
    _check(len(selected)==4 and {a['id'] for a in selected}==set(ids)
           and len({a['name'].casefold() for a in selected})==4)
    # Validate all four sources and any preexisting targets before writing.
    plan=[(a,read(a)[1]) for a in selected]
    missing=[(a,d) for a,d in plan if not exists(a['name'],d)]
    for a,digest in missing:
        name=a['name']
        _check(current()==pid and a in files(source))
        body,again=read(a)
        _check(again==digest)
        if exists(name,digest):
            continue
        with db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS intake_phase_claims (target INTEGER, file INTEGER, PRIMARY KEY(target,file))')
            _check(c.execute('INSERT OR IGNORE INTO intake_phase_claims VALUES (?,?)',(target,a['id'])).rowcount==1)
        _check(datetime.now(timezone.utc)<expires)
        mime='application/pdf' if name.lower().endswith('.pdf') else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        try:
            store.attach_file_to_row(sid,target,filename=name,mime_type=mime,data=body)
        except Exception:
            # A timeout can follow acceptance. Verify bytes, never issue another blind upload.
            pass
        _check(exists(name,digest))
        del body
    _check(current()==pid and all(exists(a['name'],d) for a,d in plan))
    return {'verified':4}


def run(store,db,config_text):
    try:
        return _transfer(store,db,config_text)
    except Exception:
        raise ValueError('Phase copy could not be verified. Inspect both rows before retrying.') from None
