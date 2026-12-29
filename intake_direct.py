"""Catch new operational requests sent directly to the designated office mailbox.

Read only scoped metadata first. No rewrites, flags, moves or outbound mail
through that mailbox. Only a verified assignment can enter normal job intake.
"""
import base64
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesHeaderParser
from urllib.parse import quote, urlencode

import graph_import as graph
import intake_assignment as assignments
import intake_direct_updates as updates

SETTING='GRAYCLIFF_DIRECT_INTAKE'
_VERIFIED=object()
_PRIVATE=re.compile(r'\b(?:invoice\w*|billing|payroll|rates?|rate card|proposal|quotation|estimate|'
                    r'bids?|remittance|payments?|statement|insurance|employment|resume|benefits|confidential|'
                    r'password|security code|banking|beneficiary|tax form|W-?9|1099|compensation)\b',re.I)
_WORK=re.compile(r'\b(?:assign\w*|dispatch|outages?|NTP|work order|prism|PID|CRQ\d*|INC\d{6,}|'
                 r'no light|low light|light push|push light|enclo\w*|maintenance|splice\w*|splicing|'
                 r'cutover|down(?:ed)? (?:cable|fiber)|fiber cut|permanent repair|emergency|'
                 r'please (?:send|handle|take care)|\d{7,10}\s+\d{1,6}\b|[0-9][A-Z]\d{2,4}E)\b',re.I)
_REPLY=re.compile(r'^\s*(?:\[external\]\s*)*(?:re:|automatic reply:|out of office:|undeliverable:)',re.I)


def _time(value):
    stamp=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    if not stamp.tzinfo:
        raise ValueError('Missing time zone')
    return stamp.astimezone(timezone.utc)


def _addresses(m,field):
    return {str((x.get('emailAddress') or {}).get('address') or '').strip().casefold()
            for x in m.get(field) or []}


def direct(m,owner):
    targets=_addresses(m,'toRecipients') | _addresses(m,'ccRecipients')
    return (not m.get('isDraft') and assignments.trusted(m) and owner in targets
            and graph.mailbox().casefold() not in targets)


def authorized(m):
    return m.get('_direct_request') is _VERIFIED


def safe_content(m):
    content=graph._plain_text(str((m.get('body') or {}).get('content') or ''))
    # Accept wrapped, quoted standard disclaimers. Sensitive words anywhere
    # else in the source still exclude the whole packet from ingestion.
    content=' '.join(re.sub(r'(?m)^[ \t>]+',' ',content).split())
    content=re.sub(r'\bmay contain confidential and/or legally privileged\b','',content,flags=re.I)
    content=re.sub(r'\bmay contain information that is confidential, privileged or otherwise\s+protected from disclosure\b','',content,flags=re.I)
    content=re.sub(r'\bPID for billing\s*[-:#]\s*\d{7,12}\b','',content,flags=re.I)
    return not (_PRIVATE.search(content) or _PRIVATE.search(str(m.get('subject') or '')))


def candidate(m):
    subject=str(m.get('subject') or '')
    if _REPLY.match(subject) or not safe_content(m):
        return False
    note=assignments.cover_note(m)
    return bool(_WORK.search(subject+' '+note+' '+assignments.current(m)[1][:1200]))


def _metadata(token,root,start,end):
    stamp=lambda t:t.strftime('%Y-%m-%dT%H:%M:%SZ')
    query=urlencode({'$filter':f'receivedDateTime ge {stamp(start)} and receivedDateTime lt {stamp(end)}',
                     '$top':'75','$orderby':'receivedDateTime desc',
                     '$select':'id,receivedDateTime,from,sender,isDraft,internetMessageId,conversationId,toRecipients,ccRecipients'})
    for page in graph.message_pages(token,root+'/messages?'+query):
        yield from page


def _get(token,root,m,raw=False):
    query=urlencode({'$select':'id,subject,body,receivedDateTime,sentDateTime,from,sender,internetMessageId,internetMessageHeaders,conversationId,'
                               'toRecipients,ccRecipients,isDraft,hasAttachments'})
    return graph._request('GET',root+'/messages/'+quote(m['id'],safe='')+('/$value' if raw else '?'+query),token=token)


def _rendered(token,root,m):
    """Ask Outlook for its own plain rendering when a forwarded table obscures the headers."""
    if str((m.get('body') or {}).get('contentType','')).casefold()!='html':
        return m
    url=root+'/messages/'+quote(m['id'],safe='')+'?'+urlencode(
        {'$select':'id,internetMessageId,subject,body,from,receivedDateTime'})
    other=graph._request('GET',url,token=token,headers={'Prefer':'outlook.body-content-type="text"'})
    if (any(other.get(k)!=m.get(k) for k in ('id','internetMessageId','subject','from','receivedDateTime'))
            or str((other.get('body') or {}).get('contentType','')).casefold()!='text'):
        return m
    # Preserve display addresses in Outlook's angle brackets through HTML cleanup.
    from html import escape
    return dict(m,body={'contentType':'text','content':escape(other['body']['content'],quote=False)})


def _packet(token,root,message):
    import operations_intake as op
    raw=_get(token,root,message,True)
    if not isinstance(raw,bytes) or not raw or len(raw)>24*1024*1024:
        raise ValueError('Direct source unavailable or too large.')
    headers=BytesHeaderParser(policy=policy.default).parsebytes(raw)
    for header,field in (('To','toRecipients'),('Cc','ccRecipients')):
        values=headers.get_all(header,[])
        if len(values)>1 or {a.addr_spec.casefold() for v in values for a in v.addresses}!=_addresses(message,field):
            raise ValueError('Direct routing could not be verified.')
    if (len(headers.get_all('Message-ID',[]))!=1 or len(headers.get_all('Auto-Submitted',[]))>1
            or str(headers.get('Message-ID','')).strip()!=message['internetMessageId']
            or str(headers.get('Auto-Submitted','no')).casefold()!='no'
            or len(headers.get_all('From',[]))!=1 or len(headers['From'].addresses)!=1
            or headers['From'].addresses[0].addr_spec.casefold()!=message['from']['emailAddress']['address'].casefold()):
        raise ValueError('Original source was not confirmed.')
    files=[]
    for name,mime,data in op.source_attachments(raw):
        if _PRIVATE.search(name):
            raise ValueError('Mixed assignment and private file.')
        files.append({'@odata.type':'#microsoft.graph.fileAttachment','name':name,'size':len(data),
                      'isInline':mime.startswith('image/') and op.signature_graphic(name,mime,data),
                      'contentType':mime,'contentBytes':base64.b64encode(data).decode('ascii')})
    if message.get('hasAttachments') and not files:
        raise ValueError('Unconfirmed source attachments.')
    return dict(message,_direct_request=_VERIFIED,_direct_original=True,_original_mime=raw),files


def _confirmed_order(item,m,files):
    """Require specific order evidence for older NTP and carrier tower forms."""
    if (item.get('type')!='Standard' or not item.get('city') or not item.get('address')
            or not re.fullmatch(r'\d{7,12}',str(item.get('pid') or ''))):
        return False
    subject=m.get('subject','')
    pid=str(item['pid'])
    names=[str(f.get('name','')) for f in files if not f.get('isInline')]
    if item.get('wo') and item.get('ntp_due') and item.get('wo')!=pid:
        return bool(re.search(r'\b'+pid+r'\b',subject) and any(
            re.search(r'\bNTP\b.*\.pdf$',n,re.I)
            or re.fullmatch(r'WO[_ -]'+re.escape(str(item['wo']))+r'\.zip',n,re.I) for n in names))
    match=re.search(r'\b([0-9][A-Z]{2}\d{4}[A-Z])\s*-\s*NTP\s*&\s*COP\s*-\s*RIP\s*-',subject,re.I)
    if not (match and re.search(r'\bPID\s*[:#-]?\s*'+pid+r'\b',subject,re.I)):
        return False
    import operations_intake as op
    if (op.normalized_address(subject[match.end():].split(',')[0])!=op.normalized_address(item['address'])
            or not any(re.fullmatch(re.escape(match[1])+r'\s+CHARTER\s+COP\s+NTP\b.*\.(?:zip|pdf)',n,re.I) for n in names)):
        return False
    place=re.fullmatch(r'[^,]+,\s*([^,]+),\s*(SC|NC)(?:\s+\d{5})?\s*',subject[match.end():],re.I)
    if not place or place[1].strip().casefold()!=item['city'].strip().casefold():
        return False
    import intake_order_evidence as orders
    market=orders._market(item['city'],place[2].upper())
    if market and item.get('market') and market!=item['market']:
        return False
    if market:
        item['market']=market
    return True


def prepare(store,token,root,m,withdrawn):
    import operations_intake as op
    import billing_closeout,billing_recaps,kinetic_finance
    if not candidate(m) or updates.classify(m):
        raise ValueError('A direct update cannot create a new job.')
    text=graph._plain_text(str((m.get('body') or {}).get('content',''))).replace('*','').replace('\xa0',' ')
    if (re.match(r'^(?:\[external\]\s*)?fw(?:d)?:',str(m.get('subject','')).strip(),re.I)
            and re.search(r'\bperm(?:anent)?[\s-]+repair\b',str(m.get('subject',''))+' '+text,re.I)):
        # A forwarded outage repair order can be paperwork for work already done.
        # An old repair chain needs fresh instructions before a second truck roll.
        from intake_direct_forms import _same_day
        if (not _same_day(text,_time(m['receivedDateTime']).replace(tzinfo=None))
                and not re.search(r'\b(?:please (?:dispatch|send a splicer|start work)|ready to splice)\b',
                                  assignments.cover_note(m),re.I)):
            raise ValueError('A forwarded repair needs current dispatch instructions.')
    current=' '.join((assignments.cover_note(m)+' '+assignments.current(m)[1][:500]).split())
    current=re.sub(r'\b(?:when|once) construction is completed\b','on future construction release',current,flags=re.I)
    if re.search(r'\b(?:you (?:already )?(?:done|did|finished|completed)|'
                 r'(?:was|is|were|already) (?:done|completed|finished)|did (?:the )?job for)\b',
                 current,re.I):
        raise ValueError('Check previous work before processing a retrospective packet.')
    m,files=_packet(token,root,m)
    if any(module.candidate(m,files) for module in (billing_closeout,billing_recaps,kinetic_finance)):
        return None
    m['_withdrawn']=withdrawn
    try:
        item=op.message_item(store,m,files)
    except ValueError as exc:
        if str(exc) not in (op.BODY_DISPATCH_FORMAT_HOLD,op.SPECTRUM_SCOPE_HOLD):
            raise
        item={}
    evidence=any(item.get(k) for k in
            ('_verified_work_order','verified_work_package','_body_dispatch','_ntp_confirmed',
             '_scheduled_cutover','_verified_pid_light_dispatch','incident_id','crq_id'))
    future=bool(re.search(r'\b(?:when|once) construction is completed?\b',
                          ' '.join(graph._plain_text(str((m.get('body') or {}).get('content',''))).split()),re.I))
    if not item.get('_packets') and (future or not evidence and not _confirmed_order(item,m,files)):
        from intake_direct_forms import recover
        original=item
        if future:
            item={}
        backup=recover(m,files,item)
        if not backup:
            rendered=_rendered(token,root,m)
            if rendered is not m and candidate(rendered):
                backup=recover(rendered,files,item)
        if future and (not backup or not backup.get('_pending_order') or any(
                original.get(k) and original[k]!=backup.get(k) for k in ('pid','wo','market','crq_id','incident_id'))):
            raise ValueError('Confirm construction release before dispatch.')
        item=backup
    if (not item or item.get('_packets') or item.get('_format_fallback') or not item.get('address')
            or item.get('market') not in op.AREA):
        raise ValueError('Unconfirmed direct assignment.')
    return m,files,item


def _process(store,db,token,sid,root,m,key,stats,withdrawn):
    import operations_intake as op
    from intake_monitor import report
    prepared=prepare(store,token,root,m,withdrawn)
    if not prepared:
        return False
    m,files,item=prepared
    if op.thread_match(store,m) or op.locate(store,item):
        raise ValueError('Check the existing job before attaching directly addressed correspondence.')
    item['_packet_target']=None  # a new row only, rechecked under the job lock
    with op.message_guard(key):
        # The shared mailbox and this reader are serialized by the intake owner.
        # Reserve the exact original before saving. Never retry an uncertain write.
        with db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS operations_mail (message_key TEXT PRIMARY KEY,job_key TEXT,state TEXT)')
            if c.execute('SELECT 1 FROM operations_mail WHERE message_key=?',(key,)).fetchone():
                raise ValueError('Previous source claim needs confirmation.')
        if not op.record_intake_state(store,sid,key,stats,State='Received',Subject=m['subject'],
                                      Detail='Direct job source verified.',**{'Received At':m['receivedDateTime']}):
            raise ValueError('Receipt unavailable.')
        job=op.save_message(store,token,m,item,files,key,stats,db=db)
        with db() as c:
            c.execute('INSERT OR REPLACE INTO operations_mail VALUES (?,?,?)',(key,job,'Imported'))
        detail='Direct assignment and original retained.'
        if item.get('_pending_order') or item.get('_suppress_dispatch'):
            detail+=' Office tracking only. No acceptance or dispatch.'
        else:
            if stats.get('acknowledgment'):
                detail+=' Receipt acknowledgment: '+stats['acknowledgment']+'.'
            phone=op.notify_import_assignment(store,job,item.get('_alert_source') or key,db)
            if phone and str(phone.get('state','')).upper() not in ('ACCEPTED','SUPERSEDED','SENT','VERIFIED_SENT'):
                item['_office_action']='Confirm technician notification now.'
        issue=item.get('_office_action') or item.get('_source_followup')
        if item.get('_pending_order') and not issue:
            issue=item.get('_waiting_for') or item.get('_pending_reason')
        if issue:
            detail+=' Office action: '+issue
            report(db,token,stats,'action:'+key,'Check a directly received job',
                   'Review the verified job and its pending office instructions before dispatch.',job)
        if not op.record_intake_state(store,sid,key,stats,State='Imported',Detail=detail,**{'Job Key':job}):
            raise ValueError('Confirmation unavailable.')
        return True


def _alert(db,token,stats,key,m,reason='check',job='',*,primary=''):
    from intake_monitor import report
    if primary and not job:
        from intake_alerts import status
        # A control in one mailbox and an assignment in the other represent
        # one interruption. Respect the shared reader's durable alert claim.
        if status(db,primary) not in (None,'Rejected'):
            return
    stats['directAlerts']=stats.get('directAlerts',0)+1
    try:
        stamp=_time(m.get('receivedDateTime')).strftime('%Y-%m-%d %H:%M UTC')
    except (TypeError,ValueError,KeyError):
        stamp='an unconfirmed time'
    report(db,token,stats,primary or 'direct:'+key,'Check a directly addressed Graycliff request',
           updates.ACTIONS[reason]+' Check the office mailbox with its owner for mail received at '+stamp+'.',job)


def _screen(token,root,owner,start,now,known,db,stats):
    """Finish every metadata page and screen changes before allowing any job write."""
    from intake_monitor import report
    pending=[]
    for info in _metadata(token,root,start,now):
        try:
            if not direct(info,owner):
                continue
            stats['directChecked']+=1
            mid=info.get('internetMessageId')
            if not mid or not info.get('id'):
                raise ValueError('Missing direct mail identity.')
            key=hashlib.sha256(mid.encode()).hexdigest()
        except (ValueError,TypeError,AttributeError,KeyError):
            stats['directMetadataErrors']=stats.get('directMetadataErrors',0)+1
            if stats['directMetadataErrors']==1:
                report(db,token,stats,'direct-metadata:'+now.date().isoformat(),'Check direct job intake',
                       'An item in the office mailbox could not be identified. Check the original before dispatch.')
            if isinstance(info,dict) and info.get('conversationId'):
                pending.append((info,'','check',updates.scopes(owner,info)))
            continue
        if key in known:
            continue
        known.add(key)
        try:
            m=_get(token,root,info)
            if (not direct(m,owner) or m.get('internetMessageId')!=mid
                    or info.get('conversationId') and info['conversationId']!=m.get('conversationId')
                    or not start<=_time(m.get('receivedDateTime'))<now):
                raise ValueError('Source changed.')
            action=updates.classify(m)
            pending.append((m,key,action,updates.scopes(owner,m,control=bool(action))))
        except Exception:
            pending.append((info,key,'check',updates.scopes(owner,info)))
    return pending


def _remember(db,pending,now,blocked,*,shared=False):
    # Suppression is conservative and never a match for a board update.
    # A stop can precede its forwarded original. Preserve opaque keys through
    # later scans, including when the newer control is already marked checked.
    controls=updates.BLOCK|{'check','conditional'}
    sql=('INSERT OR REPLACE INTO shared_direct_stops(scope,stamp) VALUES (?,?)' if shared else
         'INSERT OR REPLACE INTO direct_stops(scope,stamp) VALUES (?,?)')
    with db() as c:
        for _,key,action,scopes in pending:
            if action in controls:
                for scope in scopes:
                    blocked.add(scope)
                    if action=='conditional':
                        # An unconfirmed instruction warrants review now. It
                        # cannot impose a two-day veto on subsequent orders.
                        continue
                    c.execute(sql,(scope,now.timestamp()))


def _screened_process(store,db,token,sid,stats,withdrawn,root,pending,now,end,blocked,covered,shared):
    import operations_intake as op
    controls=updates.BLOCK|{'check','conditional'}
    # Process the original request ahead of routine forwards on that thread.
    for m,key,action,scopes in sorted(pending,key=lambda p:str(p[0].get('receivedDateTime') or '')):
        if not key:
            continue
        try:
            if action:
                job=''
                if (action=='hold' and op.recent_source(m['receivedDateTime'],now)
                        and not any(other!=key and related & scopes and (reason or
                                    (candidate(other_mail) and _time(other_mail['receivedDateTime'])>=_time(m['receivedDateTime'])))
                                    for other_mail,other,reason,related in pending)):
                    job=updates.hold(store,token,root,m)
                _alert(db,token,stats,key,m,'held' if job else action,job,primary=covered.get(key,'') if not job else '')
            elif _time(m['receivedDateTime'])>=end and not (scopes & blocked):
                # Keep the normal shared-mailbox head start for new work.
                continue
            elif candidate(m):
                if scopes & blocked:
                    stats['directSuppressed']=stats.get('directSuppressed',0)+1
                    # A same-batch control already has one office alert.
                    if not any(reason in controls and related & scopes
                               for _,_,reason,related in pending):
                        primary=next((source for source,related in shared if related & scopes),'')
                        _alert(db,token,stats,key,m,primary=primary)
                elif not op.recent_source(m['receivedDateTime'],now):
                    raise ValueError('A delayed request needs confirmation before dispatch.')
                elif _process(store,db,token,sid,root,m,key,stats,withdrawn):
                    stats['directImported']=stats.get('directImported',0)+1
        except Exception:
            _alert(db,token,stats,key,m)
        finally:
            stats.pop('_saved_job_key',None)
            stats.pop('acknowledgment',None)
        with db() as c:
            c.execute('INSERT OR IGNORE INTO direct_checked VALUES (?,?)',(key,now.timestamp()))


def _shared_scopes(token,owner,m):
    """The shared inbox list omits reply headers. Restrict the extra read to
    trusted operational replies and bind the result to this exact source."""
    if m.get('internetMessageHeaders') is None and m.get('internetMessageId') and _REPLY.match(str(m.get('subject') or '')):
        try:
            details=graph.get_message_details(token,m['id'])
            if all(details.get(k)==m.get(k) for k in ('id','internetMessageId','receivedDateTime','subject','from')):
                return updates.scopes(owner,dict(m,internetMessageHeaders=details.get('internetMessageHeaders')),control=True)
        except Exception:
            # The verified thread, ticket and phase identifiers are still valid.
            pass
    return updates.scopes(owner,m,control=True)


def screen_run(store,db,token,sid,stats,incoming,*,at=None):
    """Read both routes before any assignment. Only opaque control keys persist."""
    raw=os.getenv(SETTING,'').strip()
    if not raw:
        return {}
    import operations_intake as op
    now=at or datetime.now(timezone.utc)
    try:
        config=json.loads(raw)
        owner=config['mailbox'].strip().casefold()
        if not re.fullmatch(r'[\w.+-]+@firstdigitalsc\.com',owner) or owner==graph.mailbox().casefold():
            raise ValueError('Invalid office intake mailbox.')
        root=graph.GRAPH_ROOT+'/users/'+quote(owner,safe='')
        activation=_time(config['after'])
        # A two-minute overlap lets the primary inbox or a simultaneous CC win.
        start=max(now-timedelta(hours=24),activation)
        end=now-timedelta(minutes=2)
        if start>=end:
            return {}
        ledger=store.get_sheet(sid,force=True)
        known={str(op.vals(ledger,r).get('Message Key')) for r in ledger.get('rows',[])}
        with db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS direct_checked (key TEXT PRIMARY KEY,stamp REAL)')
            c.execute('DELETE FROM direct_checked WHERE stamp<?',((now-timedelta(days=2)).timestamp(),))
            known.update(r[0] for r in c.execute('SELECT key FROM direct_checked'))
            c.execute('CREATE TABLE IF NOT EXISTS direct_stops (scope TEXT PRIMARY KEY,stamp REAL)')
            c.execute('DELETE FROM direct_stops WHERE stamp<?',((now-timedelta(days=2)).timestamp(),))
            blocked={r[0] for r in c.execute('SELECT scope FROM direct_stops')}
            c.execute('CREATE TABLE IF NOT EXISTS shared_direct_stops (scope TEXT PRIMARY KEY,stamp REAL)')
            c.execute('DELETE FROM shared_direct_stops WHERE stamp<?',((now-timedelta(days=2)).timestamp(),))
            shared_blocked={r[0] for r in c.execute('SELECT scope FROM shared_direct_stops')}
        shared=[]
        address=graph.mailbox().casefold()
        for m in incoming:
            if not isinstance(m,dict) or not m.get('id'):
                continue
            try:
                if (not assignments.trusted(m) or m.get('isDraft')
                        or address not in (_addresses(m,'toRecipients')|_addresses(m,'ccRecipients'))
                        or not start<=_time(m['receivedDateTime'])<=now):
                    continue
                if m.get('internetMessageId'):
                    known.add(hashlib.sha256(m['internetMessageId'].encode()).hexdigest())
                reason=updates.classify(m)
                if reason not in updates.BLOCK|{'conditional'}:
                    continue
                source=hashlib.sha256(str(m.get('internetMessageId') or m['id']).encode()).hexdigest()
                shared.append((m,source,reason,_shared_scopes(token,owner,m)))
            except (AttributeError,KeyError,TypeError,ValueError):
                # Malformed shared mail remains owned by its normal review path.
                continue
        _remember(db,shared,now,shared_blocked,shared=True)
        stats['directChecked']=0
        pending=_screen(token,root,owner,start,now,known,db,stats)
        _remember(db,pending,now,blocked)
        return dict(owner=owner,root=root,pending=pending,now=now,end=end,blocked=blocked,
                    shared_blocked=shared_blocked,covered={},shared=[(key,scopes) for _,key,_,scopes in shared])
    except Exception as exc:
        _deferred(db,token,stats,now,exc)
        return {}


def _deferred(db,token,stats,now,exc):
    from intake_monitor import report
    stats['directCheckErrors']=1
    print('Office source check deferred:',type(exc).__name__,getattr(exc.__cause__,'code',0),flush=True)
    report(db,token,stats,'direct-check:'+now.date().isoformat(),'Check direct job intake',
           'The secondary office mailbox could not be checked. The shared inbox is still processed.')


def conflict(screened,message,item):
    """Guard a shared assignment against an independently received direct stop."""
    if not screened or not screened['blocked'] or not assignments.trusted(message):
        return False
    if item.get('_pending_order') or item.get('_suppress_dispatch'):
        return False
    import intake_changes
    if intake_changes._HOLD.search(intake_changes._direct(message)):
        return False  # let the primary handler apply a safe hold on an existing job
    scopes=updates.scopes(screened['owner'],message)
    if not scopes & screened['blocked']:
        return False
    # The shared handler raises GuardReview with a fixed explanation. Avoid
    # sending a second warning for the very same conflict from the direct pass.
    for _,key,reason,related in screened['pending']:
        if reason in updates.BLOCK|{'conditional','check'} and related & scopes:
            source=message.get('internetMessageId') or message.get('id')
            if source:
                screened['covered'][key]=hashlib.sha256(str(source).encode()).hexdigest()
    return True


def check_direct(store,db,token,sid,stats,withdrawn,*,at=None,screened=None):
    if screened is None:
        screened=screen_run(store,db,token,sid,stats,(),at=at)
    if not screened:
        return
    try:
        _screened_process(store,db,token,sid,stats,withdrawn,screened['root'],screened['pending'],
                          screened['now'],screened['end'],screened['blocked']|screened['shared_blocked'],
                          screened['covered'],screened['shared'])
    except Exception as exc:
        _deferred(db,token,stats,screened['now'],exc)
