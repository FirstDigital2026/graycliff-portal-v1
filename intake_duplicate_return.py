"""Carry correspondence for an office-confirmed canceled return onto its active order."""
from datetime import datetime
import hashlib
import re

import intake_assignment as assignments
import intake_changes as changes
import intake_formats as formats
import intake_guards as guards
from intake_guards import GuardReview
import intake_return_visit as returns


_REVIEW='Check the canceled return and its active work order before linking this message.'
_ACK=re.compile(r"(?:thanks|thank you|okay|ok|got it|received|understood)"
                r"(?: for (?:the |your )?update)?[.! ]*",re.I)
_MARKER=re.compile(r'(?m)^[ \t]*\[Return follow-up: history:(\d+)\][ \t]*$')


def _require(condition):
    if not condition:
        raise GuardReview(_REVIEW)


def _site(values,archive=False):
    import operations_intake as op
    parts=[p.strip() for p in str(values.get('Task Name') or '').split('·')]
    pid=str(values.get('Portal Project ID') or '')
    _require(len(parts)==(3 if archive else 2) and re.fullmatch(r'\d{7,12}',pid)
             and parts[0]==pid and (not archive or parts[2].casefold()=='no light return visit')
             and len(guards.sites(parts[1]))==1)
    return pid,op.normalized_address(parts[1]),guards.city_key(values.get('City'))


def _target(store,message,linked):
    """Never choose between open jobs or infer a link from a shared street or PID."""
    import operations_intake as op
    _require(linked and linked[0]=='History')
    _,_,archive,old=linked
    notes=str(old.get('Notes') or '').splitlines()
    audit=str(old.get('Portal Field Audit') or '').splitlines()
    _require(old.get('Portal Job Type')=='Outage'
             and str(old.get('Status')).strip().casefold() in ('canceled','cancelled')
             and any(re.match(r'(?i)^Portal status:\s*cancell?ed\b',line.strip())
                     and reason.strip().casefold()=='duplicate job' for line,reason in zip(audit,audit[1:]))
             and len(notes)>1 and notes[0].strip()=='Service return.'
             and notes[1].startswith('Email intake: '))
    subject=str(message.get('subject') or '').strip()
    original=op.subject_key(notes[1][len('Email intake: '):])
    topic=returns._TOPIC.fullmatch(original)
    _require(changes._trusted(message) and topic and op.subject_key(subject)==original
             and not message.get('_direct_request') and not message.get('_separate_packet'))
    pid,street,town=_site(old,True)
    _require(guards.city_key(topic['city'])==town)
    source=str(old.get('Portal Intake Key') or '')
    current=str(message.get('internetMessageId') or message.get('id') or '')
    _require(re.fullmatch('[0-9a-f]{64}',source) and current
             and hashlib.sha256(current.encode()).hexdigest()!=source)
    choices=[]
    for area,sid in op.AREA.items():
        board=store.get_sheet(sid,force=True)
        for row in board['rows']:
            values=op.vals(board,row)
            marked=_MARKER.findall(str(values.get('Manager notes') or '').replace('\r',''))
            points_here=str(archive['id']) in marked
            same_pid=str(values.get('Portal Project ID') or '')==pid
            if points_here or (same_pid and not op.closed_job(area,values)):
                _require(points_here and same_pid and marked.count(str(archive['id']))==1)
                choices.append((area,sid,row,values))
    _require(len(choices)==1)
    area,sid,row,values=choices[0]
    _require(_site(values)==(pid,street,town) and area==assignments.market(topic['city'])
             and re.search(r'\bno[- ]light return requested\b',str(values.get('Notes') or ''),re.I)
             and values.get('Portal Intake Key')!=source
             and returns.active_order(area,values,{'pid':pid}))
    return choices[0]


def _current_note(message,values):
    import operations_intake as op
    # Read the newest request alone. The quoted thread contains staff addresses.
    note=changes._untrimmed(message)
    direct=changes._direct(message)
    if direct and note.startswith(direct):
        note=direct
    else:
        note=re.split(r'(?:\s-{3,}\s|\b(?:Graycliff Enterprises? Solutions|Communications & Broadband Services)\b)',
                      note,maxsplit=1,flags=re.I)[0].strip()
    pid=str(values['Portal Project ID'])
    wo=str(values.get('Portal Work Order') or '')
    roads=guards.sites(note)
    _require(not op.OTHER_CUSTOMER.search(note) and not guards.city_conflict(values,note)
             and not re.search(r'\b(?:CRQ|INC|NTP|NC|North Carolina)(?=\b|\d)',note,re.I)
             and all(guards.city_key(town)==guards.city_key(values['City']) for town in
                     re.findall(r'\b(?:tower|site|address|location) in ('+assignments._CITY+r')\b',note,re.I))
             and not re.search(r'\b(?:other|another|different|second|new) (?:job|site|tower|address|order)\b',note,re.I)
             and not (set(re.findall(r'\b(?:PID|PRISM(?: ID)?)[ :#=-]*(\d+)\b',note,re.I))-{pid})
             and not (set(re.findall(r'\b(?:WO|work order)[ :#=-]*(\d+)\b',note,re.I))-{wo})
             and (not roads or roads==guards.sites(values['Task Name'])))
    return note


def _identity(linked,target):
    area,sid,row,v=target
    return (linked[2]['id'],linked[3]['Portal Intake Key'],area,sid,row['id'],v['Portal Intake Key'],
            v.get('Portal Work Order'),_site(v))


def followup(store,message,linked,attachments,documents):
    import operations_intake as op
    if not linked or linked[0]!='History':
        return
    old=linked[3]
    if (old.get('Portal Job Type')!='Outage'
            or str(old.get('Status')).strip().casefold() not in ('canceled','cancelled')
            or not str(old.get('Notes') or '').startswith('Service return.')):
        return
    target=_target(store,message,linked)
    area,_,_,v=target
    _require(not documents and not getattr(documents,'unavailable',0)
             and all(a.get('isInline') and str(a.get('contentType') or '').lower().startswith('image/')
                     for a in attachments))
    note=_current_note(message,v)
    subject=str(message.get('subject') or '').strip()
    if not op.is_reply_subject(subject):
        # Only a corroborated repeat forward can reuse this office handoff.
        verified=returns.recognize(message,attachments,documents)
        _require(verified and verified['pid']==v['Portal Project ID']
                 and verified['market']==area and guards.city_key(verified['city'])==guards.city_key(v['City'])
                 and op.normalized_address(verified['address'])==_site(v)[1])
        note=verified['body']
    return dict(_return_handoff=_identity(linked,target),_suppress_dispatch=True,
                subject=subject,body=note,market=area,type='Standard',address=v['Task Name'].split('·')[1].strip(),
                city=v['City'],pid=v['Portal Project ID'],wo=v.get('Portal Work Order') or '',
                crq_id='',incident_id='',ntp_due='',email_deadline={})


def save_followup(store,message,item,key,state,linked):
    """Keep the original thread on the archive. Only change the active correspondence timestamp."""
    import operations_intake as op
    target=_target(store,message,linked)
    area,sid,row,v=target
    current=str(message.get('internetMessageId') or message.get('id') or '')
    _require(item['_return_handoff']==_identity(linked,target) and '_review_target' not in item
             and hashlib.sha256(current.encode()).hexdigest()==key
             and not item.get('_pending_order') and item.get('_suppress_dispatch')
             and (not op.is_reply_subject(item['subject']) or item['body']==_current_note(message,v)))
    guards.check_withdrawal(message,item,key,creating=False)
    stamp=str(message.get('receivedDateTime') or '')
    try:
        _require(datetime.fromisoformat(stamp.replace('Z','+00:00')).tzinfo is not None)
    except ValueError as exc:
        raise GuardReview(_REVIEW) from exc
    import intake_readback
    patch={}
    if formats.newer_source(stamp,v.get('Portal Email Updated At')) and stamp!=v.get('Portal Email Updated At'):
        patch['Portal Email Updated At']=stamp
    intake_readback.expect(item,v,patch)
    if patch:
        op.write(store,sid,patch,row['id'])
    if not _ACK.fullmatch(item['body']):
        item['_office_action']='Urgent return follow-up. Check the newest message and confirm crew instructions now. No assignment or dispatch changed.'
    state['updated']+=1
    return area,sid,row,'Standard',False
