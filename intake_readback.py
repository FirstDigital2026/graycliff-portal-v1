"""Confirm the intended operational row after filing, before any external release."""
from datetime import datetime, timezone
import hashlib
import json
import re

from intake_guards import GuardReview


_IDENTITY=('Task Name','City','Portal Intake Key','Portal Job Type','Portal Project ID',
           'Portal Work Order','Portal CRQ ID','Portal Incident ID','Portal Printed Identifiers')
_SCHEDULE=('Due Date','Portal NTP Due Date','Portal Planned Date','Portal Work Shift',
           'Portal Office Due Date','Portal Email Due Date','Portal Email Due Updated At',
           'Portal Email Due Source','Portal Email Due Instruction','Portal Planning Audit',
           'Portal Hold Reason','Portal Hold Waiting')
_WRITTEN=('Status','Assigned Technician','Portal Claimed By','Portal Assigned At',
          'Portal Email Threads','Portal Email Updated At','Notes','Portal Field Audit')
_DETAIL='Saved job could not be verified. Check the existing row and original email before retrying.'


def _normalize(field,value):
    value='' if value is None else str(value).strip().replace('\r\n','\n')
    if field in ('Portal Project ID','Portal Work Order'):
        return re.sub(r'^(\d+)\.0+$',r'\1',value)
    if field.endswith(' At') and value:
        try:
            stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
            if stamp.tzinfo:
                return stamp.astimezone(timezone.utc).isoformat()
        except (ValueError,OverflowError):
            pass
    if field in ('Portal Printed Identifiers','Portal Email Threads') and value:
        try:
            return json.dumps(json.loads(value),sort_keys=True,separators=(',',':'))
        except (TypeError,ValueError):
            pass
    return value


def _digest(field,value):
    return hashlib.sha256((field+'\0'+_normalize(field,value)).encode()).hexdigest()


def expect(item,old,values,*,prior_key=None):
    """Snapshot intended fields, never infer a successful write from the response."""
    wanted={**old,**values}
    if prior_key is not None:
        # A concurrent first save may already have the key, but it must also
        # represent this job. Do not invent a fresh thread or timestamp here.
        wanted=dict(old)
        wanted.update({k:v for k,v in values.items() if k in _IDENTITY+_SCHEDULE and v})
        wanted['Portal Intake Key']=prior_key
        wanted['City']=item.get('city') or ''
        wanted['Task Name']=((str(item['pid'])+' · ' if item.get('pid') else '')+item['address']
                             +(' · No light return visit' if item.get('_return_visit') else ''))
        if item.get('type')=='Outage' and not item.get('incident_id'):
            wanted['Portal Incident ID']='EV-'+hashlib.sha256(prior_key.encode()).hexdigest()[:12].upper()
    fields=set(_IDENTITY+_SCHEDULE).intersection(wanted)
    fields.update(set(_WRITTEN).intersection(values if prior_key is None else old))
    if item.get('_pending_order') and not old:
        # A new hold must not silently acquire a crew or a work window.
        fields.update(('Assigned Technician','Portal Assigned At','Portal Claimed By',
                       'Due Date','Portal Planned Date','Portal NTP Due Date'))
    item['_readback']={field:_digest(field,wanted.get(field)) for field in sorted(fields)}


def _confirm(store,sid,rid,checks):
    import operations_intake as op
    if not checks or 'Task Name' not in checks:
        raise GuardReview(_DETAIL)
    try:
        sheet=store.get_sheet(sid,force=True)
        rows=[r for r in sheet['rows'] if str(r['id'])==str(rid)]
        if len(rows)!=1:
            raise GuardReview(_DETAIL)
        current=op.vals(sheet,rows[0])
        if not str(current.get('Task Name') or '').strip():
            raise GuardReview(_DETAIL)
        if current.get('Portal Intake Key'):
            keys={str(c['id']) for c in sheet['columns'] if c.get('title')=='Portal Intake Key'}
            matches=sum(any(str(c.get('columnId')) in keys
                            and c.get('value',c.get('displayValue'))==current['Portal Intake Key']
                            for c in r.get('cells',[])) for r in sheet['rows'])
            if matches!=1:
                raise GuardReview(_DETAIL)
        changed=[f for f,digest in checks.items() if f in _IDENTITY+_SCHEDULE+_WRITTEN
                 and _digest(f,current.get(f))!=digest]
        if changed:
            raise GuardReview('Saved fields need verification ('+', '.join(changed)+'). '+_DETAIL)
    except GuardReview:
        raise
    except Exception as exc:
        raise GuardReview(_DETAIL) from exc


def _retain(db,job,key,checks,*,hold):
    # Only field fingerprints are stored. A crash during file capture must
    # leave the same verification requirement for a resumed receipt.
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS intake_readback_failures(
            job TEXT, source TEXT, checks TEXT NOT NULL, PRIMARY KEY(job,source))""")
        c.execute('INSERT OR IGNORE INTO intake_readback_failures VALUES (?,?,?)',
                  (job,key,json.dumps(checks,sort_keys=True)))
        if hold and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='intake_receipts'").fetchone():
            c.execute("""UPDATE intake_receipts SET state='NEEDS_REVIEW', detail=?
                         WHERE job_key=? AND message_key=? AND state='WAITING_SOURCE' AND draft IS NULL""",
                      (_DETAIL,job,key))


def remember(db,jobkey,key,item):
    """Persist before reserving a new receipt. This does not claim delivery."""
    checks=item.get('_readback')
    if not checks or 'Task Name' not in checks:
        raise GuardReview(_DETAIL)
    _retain(db,jobkey,key,checks,hold=False)
    item['_readback_pending']=jobkey


def _clear(db,jobkey,key,checks):
    with db() as c:
        c.execute('DELETE FROM intake_readback_failures WHERE job=? AND source=? AND checks=?',
                  (jobkey,key,json.dumps(checks,sort_keys=True)))


def verify(store,sid,rid,item,*,db=None,key=None):
    import operations_intake as op
    checks=item.get('_readback')
    try:
        _confirm(store,sid,rid,checks)
    except GuardReview:
        market=next((name for name,board in op.SEARCH_SHEETS.items() if board==sid),None)
        if db is not None and key and market:
            try:
                _retain(db,market.lower()+':'+str(rid),key,checks,hold=True)
            except Exception as exc:
                raise GuardReview(_DETAIL) from exc
        raise
    if db is not None and key and item.get('_readback_pending'):
        _clear(db,item['_readback_pending'],key,checks)
        item.pop('_readback_pending',None)


def recheck(store,db,jobkey,key):
    """A retained email alone cannot clear a failed field verification."""
    import operations_intake as op
    with db() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='intake_readback_failures'").fetchone():
            return
        row=c.execute('SELECT checks FROM intake_readback_failures WHERE job=? AND source=?',(jobkey,key)).fetchone()
    if row is None:
        return
    area,_,rid=jobkey.partition(':')
    sid=op.SEARCH_SHEETS.get(area.title())
    if not sid or not rid.isdecimal():
        raise GuardReview(_DETAIL)
    checks=json.loads(row[0])
    try:
        _confirm(store,sid,rid,checks)
    except GuardReview:
        _retain(db,jobkey,key,checks,hold=True)
        raise
    _clear(db,jobkey,key,checks)
