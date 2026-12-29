"""One-time, explicit relocation of verified archive copies. No delete operation."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

NAME = 'Graycliff Duplicate History - Private'


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _id(value):
    _require(type(value) is int and 0 < value < 2**53, 'Invalid sheet or row identifier.')
    return value


def _check_time(expires):
    remaining=expires-datetime.now(timezone.utc)
    _require(timedelta(0)<remaining<=timedelta(hours=1),'Expired or invalid relocation window.')


def _config(raw):
    _require(isinstance(raw,str) and len(raw)<=1000,'Invalid relocation selection.')
    value=json.loads(raw)
    _require(isinstance(value,dict) and set(value) in ({'expires','pairs'},{'expires','pairs','destination'}),
             'Invalid relocation options.')
    expires=datetime.fromisoformat(value['expires'].replace('Z','+00:00'))
    _require(expires.utcoffset()==timedelta(0),'UTC expiration required.')
    _check_time(expires)
    pairs=value['pairs']
    _require(isinstance(pairs,list) and 1<=len(pairs)<=2 and
             all(isinstance(pair,list) and len(pair)==2 for pair in pairs),'Expected one or two row pairs.')
    _require(len({_id(i) for pair in pairs for i in pair})==2*len(pairs),'Row selections overlap.')
    return expires,sorted(pairs),_id(value['destination']) if 'destination' in value else None


def _get(store,path,**query):
    return store._request('GET',path,query=query,retries=2)


def _list(store,path):
    obj=_get(store,path,includeAll='true')
    data=obj.get('data')
    _require(isinstance(data,list) and obj.get('totalCount',len(data))==len(data)
             and (obj.get('totalPages') or 0)<=1 and not obj.get('lastKey'),'Incomplete list response.')
    return data


def _sheet(store,sid):
    # Never exclude filtered rows. A child row omitted from the check could
    # follow its parent to the destination.
    sheet=_get(store,f'/sheets/{sid}',pageSize=10000,include='attachments,discussions')
    rows=sheet.get('rows')
    _require(sheet.get('id')==sid and isinstance(rows,list) and sheet.get('totalRowCount')==len(rows)
             and len({r['id'] for r in rows})==len(rows),'Incomplete sheet response.')
    return sheet


def _private(store,sheet):
    sid=sheet['id']
    _require(sheet.get('name')==NAME and sheet.get('accessLevel')=='OWNER' and not sheet.get('workspace'),
             'Expected a dedicated, privately owned destination.')
    shares=_get(store,'/shares',assetId=sid,assetType='sheet',sharingInclude='WORKSPACE')
    _require(isinstance(shares.get('items'),list) and not shares.get('lastKey')
             and all(s.get('accessLevel')=='OWNER' for s in shares['items']),
             'Destination shares could not be verified as private.')


def _schema(sheet):
    cols=[]
    for col in sheet['columns']:
        _require(col.get('type') in ('TEXT_NUMBER','CHECKBOX','DATE','PICKLIST') and
                 not any(col.get(k) for k in ('formula','autoNumberFormat','systemColumnType','symbol')),
                 'Archive schema cannot safely be cloned.')
        spec={'title':col['title'],'type':col['type']}
        if col.get('primary'):
            spec['primary']=True
        if col['type']=='PICKLIST':
            spec['options']=col['options']
        cols.append(spec)
    _require(len({x['title'] for x in cols})==len(cols) and sum(bool(x.get('primary')) for x in cols)==1,
             'Expected unique columns and a single primary column.')
    return cols


def _cells(sheet,row):
    names={c['id']:c['title'] for c in sheet['columns']}
    cells={}
    for cell in row['cells']:
        name=names[cell['columnId']]
        _require(name not in cells and not any(cell.get(k) for k in
                 ('formula','linkInFromCell','linksOutToCells','image','hyperlink','objectValue')),
                 'A selected row contains unverified cell content.')
        if cell.get('value') is not None or cell.get('displayValue') is not None:
            cells[name]={k:cell[k] for k in ('value','displayValue') if k in cell}
    return cells


def _snapshot(store,sheet,rid):
    row=next((r for r in sheet['rows'] if r['id']==rid),None)
    _require(row and not row.get('parentId') and not row.get('locked') and not row.get('discussions')
             and not any(r.get('parentId')==rid for r in sheet['rows']),'Missing or linked archive record.')
    fields=_cells(sheet,row)
    for col in ('Portal Original Job Key','Portal Intake Key'):
        _require(str(fields.get(col,{}).get('value') or '').strip(),'Missing archive identity.')
    _require(str(fields.get('Status',{}).get('value','')).strip().casefold() in ('complete','completed'),
             'Only completed jobs are eligible.')
    path=f"/sheets/{sheet['id']}/rows/{rid}"
    _require(not _list(store,path+'/discussions'),'Archive entry contains discussions.')
    attachments=_list(store,path+'/attachments')
    files=[]
    for a in attachments:
        meta=(a.get('name'),a.get('sizeInKb'),a.get('mimeType'),a.get('createdAt'),a.get('attachmentType'))
        _require(meta[0] and type(meta[1]) in (float,int) and meta[1]>=0 and meta[2] and meta[3]
                 and meta[4]=='FILE','Incomplete or unsupported attachment metadata.')
        files.append(meta)
    _require(files,'Expected archived source attachments.')
    return json.dumps(fields,sort_keys=True),sorted(files)


def _claim(db,operation):
    with db() as c:
        c.execute('CREATE TABLE IF NOT EXISTS intake_archival_claims (operation TEXT PRIMARY KEY)')
        _require(c.execute('INSERT OR IGNORE INTO intake_archival_claims VALUES (?)',(operation,)).rowcount==1,
                 'Previous operation was not verified. Inspect the sheets before any retry.')


def _target(store,db,source,destination,expires):
    candidates=[x['id'] for x in _list(store,'/sheets') if x.get('name')==NAME]
    _require(len(candidates)<=1 and (destination is None or candidates==[destination]),
             'Destination does not uniquely match the selected private sheet.')
    if candidates:
        sid=_id(candidates[0])
    else:
        _check_time(expires)
        _claim(db,'create:'+NAME)
        result=store._request('POST','/sheets',body={'name':NAME,'columns':_schema(source)},retries=1)
        _require(result.get('resultCode')==0 and not result.get('failedItems'),'Destination creation not confirmed.')
        sid=_id(result['result']['id'])
    _require(sid!=source['id'],'History cannot be its own destination.')
    target=_sheet(store,sid)
    _private(store,target)
    _require(_schema(target)==_schema(source),'Destination structure differs from history.')
    return target


def _check_result(store,source,target,pairs,originals):
    _private(store,target)
    _require(_schema(target)==_schema(source),'Archive structures changed.')
    _require(len(target['rows'])==len(pairs),'Unexpected number of relocated records.')
    copies=[_snapshot(store,target,r['id']) for r in target['rows']]
    for keep,move in pairs:
        _require(not any(r['id']==move for r in source['rows']),'Relocation not confirmed.')
        retained=_snapshot(store,source,keep)
        _require(retained==originals[keep] and copies.count(retained)==1,
                 'Relocated content or retained record changed.')
    return sum(len(x[1]) for x in copies)


def run(store,db,config_text):
    """Verify both pairs before the only move request. An ambiguous response permits reads only."""
    import operations_intake as op
    expires,pairs,destination=_config(config_text)
    sid=op.SEARCH_SHEETS['History']
    source=_sheet(store,sid)
    _schema(source)
    present={r['id'] for r in source['rows']}
    originals={}
    missing=[]
    for keep,move in pairs:
        originals[keep]=_snapshot(store,source,keep)
        if move not in present:
            missing.append(move)
        else:
            _require(_snapshot(store,source,move)==originals[keep],'Archive entries are not exact copies.')
    _require(len({x[0] for x in originals.values()})==len(pairs),'Duplicate pair selection.')
    _require(not missing or len(missing)==len(pairs),'Partial relocation requires office verification.')
    if missing:
        _require(any(x.get('name')==NAME for x in _list(store,'/sheets')),'Missing original entries.')
    target=_target(store,db,source,destination,expires)
    dest=target['id']
    if not missing:
        _require(not target['rows'],'Expected an empty holding sheet before relocation.')
        # Recheck the current versions after attachment, discussion and share
        # reads. Never retry a write or move a row selected only by its title.
        for sheet in (source,target):
            version=_get(store,f"/sheets/{sheet['id']}/version").get('version')
            _require(type(version) is int and version==sheet.get('version'),'Sheet changed during verification.')
        _check_time(expires)
        token=hashlib.sha256(json.dumps([sid,pairs],sort_keys=True).encode()).hexdigest()
        _claim(db,'move:'+token)
        try:
            store._request('POST',f'/sheets/{sid}/rows/move',query={'include':'attachments,discussions',
                           'ignoreRowsNotFound':'false'},body={'rowIds':[pair[1] for pair in pairs],
                           'to':{'sheetId':dest}},retries=1)
        except Exception:
            # A timeout could have followed a committed move. Reread both ends.
            pass
        for current in (sid,dest):
            store.invalidate(f'sheet:{current}')
        source=_sheet(store,sid)
        target=_sheet(store,dest)
    n=_check_result(store,source,target,pairs,originals)
    return {'moved':0 if missing else len(pairs),'verified':len(pairs),'attachments':n,'destination':dest}
