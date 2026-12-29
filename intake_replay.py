"""Opt-in read-only recognition diagnostics. No live sheet, mail mutation or receipt path."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import time
import urllib.parse

import graph_import as graph
import operations_intake as intake

SETTING = 'GRAYCLIFF_INTAKE_REPLAY'
LIMIT = 24 * 1024 * 1024
COLUMNS = list(dict.fromkeys(['Task Name','City','Status','Due Date','Notes','Portal Printed Identifiers',
                             'Portal Planned Date','Portal Work Shift','Portal Hold Reason','Portal Hold Waiting',*intake.EXTRA]))


def fingerprint(s):
    return hashlib.sha256(str(s).encode()).hexdigest()[:24]


class SimulatedBoards:
    """Implements only in-memory creation/updates. Does not own a real API client."""
    def __init__(self):
        self.boards = {sid:{'columns':[{'title':col,'id':i} for i,col in enumerate(COLUMNS,1)],
                            'rows':[]} for sid in intake.SEARCH_SHEETS.values()}

    def get_sheet(self, sid, force=False):
        return self.boards[sid]

    def list_sheets(self):
        return []

    def invalidate(self, *args):
        pass

    def _request(self, method, path, *, body, retries):
        match = re.fullmatch(r'/sheets/(\d+)/rows',path)
        if not match or len(body)!=1 or method not in ('POST','PUT'):
            raise RuntimeError('Unexpected simulation operation')
        rows = self.boards[int(match[1])]['rows']
        if method=='POST':
            row = {'id':len(rows)+1,'cells':[]}
            rows.append(row)
        else:
            row = next(r for r in rows if r['id']==body[0]['id'])
        cells = {cell['columnId']:cell for cell in row['cells']+body[0]['cells']}
        row['cells'] = list(cells.values())
        return {'result':[row]}


def simulate(message, attachments, boards=None):
    """Run classification, duplicate checks, routing and the actual row builder."""
    import billing_closeout, billing_recaps, kinetic_finance
    if any(module.candidate(message,attachments) for module in (billing_closeout, kinetic_finance, billing_recaps)):
        return []
    if boards is None:
        boards = SimulatedBoards()
    source = hashlib.sha256(str(message.get('internetMessageId') or message['id']).encode()).hexdigest()
    item = intake.message_item(boards,message,attachments)
    result = []
    for child, part, files in item.get('_packets', [(message,item,attachments)]):
        identity = source
        if '_packets' in item:
            identity = hashlib.sha256(f"{source}:{part['pid']}:{part['wo']}".encode()).hexdigest()
        counts = {'created':0,'updated':0}
        area, sid, row, kind, closed = intake.save_job_row(boards,child,part,identity,counts,None)
        values = intake.vals(boards.get_sheet(sid),row)
        result.append((counts['created'],area,kind,values,part))
    return result


def category(exc):
    # Exceptions may contain addresses or excerpts. Never publish provider text.
    if isinstance(exc,intake.IncompleteIntakeEvidence):
        return 'unreadable'
    if isinstance(exc,graph.GraphImportError):
        return 'provider'
    if not isinstance(exc,ValueError):
        return 'error'
    reason = str(exc).lower()
    for label, words in (
        ('location',('area','location is missing','city','market')),
        ('format',('no reliable','format needs')),
        ('scope',('spectrum','customer')), ('resolved',('resolution','no longer active','not an active')),
        ('multiple',('multiple','more than one')),('conflict',('conflict','differ','another','match')),
        ('document',('document','attachment','map')),('date',('date','window'))):
        if any(word in reason for word in words):
            return label
    return 'review'


def verdict(message, attachments, boards=None):
    try:
        result = simulate(message,attachments,boards)
        if not result:
            return ['financial']
        out = []
        for created,area,kind,fields,part in result:
            if area not in intake.AREA or kind not in {'Standard','Project','Outage','CRQ'}:
                return ['unexpected']
            code = 'new' if created else 'linked'
            if part.get('_missing_sites'):
                code='partial'
            out.append([code,area,kind,*[fingerprint(value)[:12] if value else '-' for value in (
                intake.normalized_address(part.get('address') or ''),fields.get('Portal Project ID'),
                fields.get('Portal Work Order'),fields.get('Portal CRQ ID'))]])
            if part.get('_pending_order'):
                if (fields.get('Status')!='On hold' or not fields.get('Portal Hold Reason')
                        or not fields.get('Portal Hold Waiting') or any(fields.get(k) for k in
                        ('Assigned Technician','Portal Claimed By','Portal Assigned At','Due Date',
                         'Portal Planned Date','Portal NTP Due Date','Portal Email Due Date'))):
                    return ['unsafe']
                out[-1].append('on-hold')
        return out
    except Exception as exc:
        return [category(exc)]


def config(raw, now):
    spec = json.loads(raw)
    start, end, expiry = [datetime.fromisoformat(spec[k].replace('Z','+00:00')) for k in ('from','until','expires')]
    keys = spec['keys']
    if (not all(t.utcoffset()==timedelta(0) for t in (start,end,expiry))
            or not now < expiry <= now+timedelta(minutes=30)
            or not now-timedelta(days=100) <= start < end <= now
            or not isinstance(keys,list) or not 1 <= len(keys) <= 350
            or any(not isinstance(k,str) or not re.fullmatch('[a-f0-9]{24}',k) for k in keys)
            or len(set(keys))!=len(keys) or not re.fullmatch('[a-f0-9]{8}',spec['run'])):
        raise ValueError('Invalid read-only selection')
    return start,end,expiry,{k:i for i,k in enumerate(keys)},spec['run']


def examine(token,message,boards=None):
    metadata = graph.list_attachment_metadata(token,message['id'])
    total = sum(int(a.get('size') or 0) for a in metadata if not a.get('isInline')
                or not str(a.get('contentType') or '').lower().startswith('image/'))
    if total > LIMIT:
        return ['oversize']
    attachments = []
    if metadata:
        if sum(int(a.get('size') or 0) for a in metadata) <= LIMIT:
            # Fetch a bounded collection in one pass. Drop the same inline
            # image bytes ignored by normal ingestion. Check all IDs before use.
            attachments = graph.list_attachments(token,message['id'])
            if sorted(str(a.get('id')) for a in attachments)!=sorted(str(a.get('id')) for a in metadata):
                return ['provider']
            for a in attachments:
                if a.get('isInline') and str(a.get('contentType') or '').lower().startswith('image/'):
                    a.pop('contentBytes',None)
        else:
            attachments = graph.list_attachments(token,message['id'],inline_content=False)
    attachments = intake.formats.enrich_push_parent(token,message,attachments)
    from intake_site_recovery import hydrate
    return verdict(message,hydrate(token,message,attachments),boards)


def run(selection):
    start,end,expiry,wanted,run_id = selection
    token = graph.access_token()
    mailbox = urllib.parse.quote(graph.mailbox(),safe='')
    iso = lambda t:t.strftime('%Y-%m-%dT%H:%M:%SZ')
    query = urllib.parse.urlencode({
        '$top':'25','$orderby':'receivedDateTime asc',
        '$filter':f'receivedDateTime ge {iso(start)} and receivedDateTime lt {iso(end)}',
        '$select':'id,subject,receivedDateTime,body,bodyPreview,hasAttachments,internetMessageId,conversationId,from,sender,toRecipients,ccRecipients'})
    url = f'{graph.GRAPH_ROOT}/users/{mailbox}/messages?{query}'
    pending = []
    threads = {}
    def flush():
        if pending:
            print('Replay '+run_id+' '+json.dumps(pending,separators=(',',':')),flush=True)
            pending.clear()
    for page in graph.message_pages(token,url):
        for message in page:
            if datetime.now(timezone.utc)>=expiry:
                flush()
                return
            key = fingerprint(message.get('internetMessageId') or message['id'])
            if key not in wanted:
                continue
            index = wanted.pop(key)
            try:
                # Reuse an in-memory board only for a selected cold-install
                # conversation, so later instructions must update the same row.
                boards = None
                thread = message.get('conversationId')
                if thread and intake.subject_key(message.get('subject',''))=='cold install':
                    if thread not in threads:
                        threads[thread]=SimulatedBoards()
                    boards=threads[thread]
                result = examine(token,message,boards)
            except Exception as exc:
                result = [category(exc)]
            pending.append([index,result])
            if len(pending)>=5:
                flush()
            time.sleep(0.1)
        if not wanted:
            break
    flush()
    print('Replay '+run_id+' remaining '+str(len(wanted)),flush=True)


def office_replay(selection,windows):
    """Apply the same checks to selected originals, without any live board or mail write."""
    import intake_direct as direct
    start,end,expiry,wanted,run_id=selection
    owner=json.loads(os.environ[direct.SETTING])['mailbox'].casefold()
    if not re.fullmatch(r'[\w.+-]+@firstdigitalsc\.com',owner) or owner==graph.mailbox():
        return
    token=graph.access_token()
    root=graph.GRAPH_ROOT+'/users/'+urllib.parse.quote(owner,safe='')
    def rows():
        # A few selected time windows avoid enumerating weeks of unrelated mail.
        for low,high in windows:
            left,right=direct._time(low),direct._time(high)
            if not start<=left<right<=end:
                raise ValueError()
            yield from direct._metadata(token,root,left,right)
    for info in rows():
        if datetime.now(timezone.utc)>=expiry or not wanted:
            break
        key=fingerprint(info.get('internetMessageId',''))
        if key not in wanted:
            continue
        idx=wanted.pop(key)
        stage='routing'
        try:
            if not direct.direct(info,owner):
                raise ValueError()
            msg=direct._get(token,root,info)
            if msg['internetMessageId']!=info['internetMessageId'] or not direct.direct(msg,owner):
                raise ValueError()
            stage='screen'
            if not direct.candidate(msg):
                raise ValueError()
            stage='evidence'
            boards=SimulatedBoards()
            prepared=direct.prepare(boards,token,root,msg,())
            if not prepared:
                raise ValueError()
            msg,files,item=prepared
            stage='link'
            if intake.thread_match(boards,msg) or intake.locate(boards,item):
                raise ValueError()
            item['_packet_target']=None
            stage='row'
            count={'created':0,'updated':0}
            _,_,_,kind,_=intake.save_job_row(boards,msg,item,fingerprint(info['internetMessageId']),count,None)
            result=['new' if count['created']==1 else 'unexpected',item.get('market'),kind,
                *[fingerprint(value)[:12] if value else '-' for value in
                  (intake.normalized_address(item['address']),item.get('pid'),item.get('wo'))]]
        except Exception as exc:
            result=[stage,category(exc)]
        print('Replay '+run_id+' '+json.dumps([[idx,result]],separators=(',',':')),flush=True)
    print('Replay '+run_id+' remaining '+str(len(wanted)),flush=True)


# Run only as a standalone, explicitly selected diagnostic. Never from the scheduler.
if __name__=='__main__':
    try:
        import resource
        os.nice(12)
        resource.setrlimit(resource.RLIMIT_CPU,(300,310))
        # The isolated PDF worker sets its own 320 MiB cap. A lower inherited
        # hard limit would prevent the worker from even starting its reader.
        resource.setrlimit(resource.RLIMIT_AS,(256*1024**2,320*1024**2))
        raw=os.environ[SETTING]
        selected=config(raw,datetime.now(timezone.utc))
        extra=json.loads(raw).get('office')
        if extra:
            try:
                office_replay(config(json.dumps(extra),datetime.now(timezone.utc)),extra['windows'])
            except Exception as exc:
                print('Office replay stopped',type(exc).__name__,flush=True)
        run(selected)
    except Exception:
        print('Replay stopped without changing live records.',flush=True)
