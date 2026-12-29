"""An explicit Spectrum return dispatch can follow completion of the original build."""
import re

import graph_import as graph
import intake_assignment as assignments
import intake_evidence as evidence
import intake_formats as formats
import intake_outage_evidence as outage
from intake_guards import GuardReview


_TOPIC = re.compile(r'(?:no|low)[ -]light (?:at|on) (?:the )?'
                    r'(?:(?P<operator>t[ -]?mobile|verizon|at&t) )?(?:cell )?(?:tower|site) in '
                    r'(?P<city>'+assignments._CITY+r')',re.I)
_RETURN = re.compile(r'\b(?:please|can you|could you) (?:send|dispatch|roll) '
                     r'(?:(?:your|a|the) )?(?:fiber )?splicers? back\b',re.I)
_DARK = re.compile(r"\b(?:(?:does not|doesn['’]t|has no|do not) (?:have )?(?:any )?light|"
                   r"(?:no|without|low) (?:any )?light)\b",re.I)
_BUILD = re.compile(r'\b(?:salesforce (?:is )?(?:shows?|showing) )?(?:original )?construction '
                    r'(?:(?:was|is) )?completed on \d{1,2}/\d{1,2}(?:/\d{2,4})?\b',re.I)
_STOP = re.compile(r"\b(?:if|unless|whether|pending|wait|stand down|hold|cancel\w*|"
                   r"do not|don['’]t(?! often get email)|no longer|already dispatched|back (?:online|up)|"
                   r"(?:now|already) (?:has|have) light|(?:has|have) light (?:now|again)|"
                   r"light (?:is )?(?:now )?(?:back|good|working|up))\b",re.I)
_CONTACT = re.compile(r'(?im)^[^\n]{0,80}\b(?:construction|field service|maintenance|operations)'
                      r'\s+(?:supervisor|manager|coordinator)\b')
_CONFLICT = 'Return dispatch needs one confirmed service address and project ID.'


def _report(text):
    # A contact's office is not the site. Preserve only field narrative before the signature.
    return ' '.join(_CONTACT.split(text,1)[0].split())


def recognize(message,attachments,documents):
    """Require a fresh Graycliff forward, current splicer request and same-site field report."""
    import operations_intake as op
    subject=str(message.get('subject') or '').strip()
    topic=_TOPIC.fullmatch(op.subject_key(subject))
    if (not topic or not re.match(r'^(?:\[EXTERNAL\]\s*)*FWD?:',subject,re.I)
            or message.get('isDraft') or not assignments.trusted(message)
            or not assignments.job_mailbox(message)):
        return None
    parts=outage._parts(message,subject,False)
    if not parts:
        return None
    _,envelope,_,requests,whole,_=parts
    first=_report(requests[0])
    if not _RETURN.search(first):
        return None
    direct=' '.join(assignments.cover_note(message).split())
    # Only a dated construction milestone in a *supporting* report may be
    # ignored. A resolution or stop anywhere in the chain still blocks dispatch.
    reports=[_BUILD.sub('',_report(r)) for r in requests[1:]]
    safety=[direct,first,*reports]
    for value in safety:
        sample=re.sub(r"\bi (?:do not|don['’]t) understand\b",'',value,flags=re.I)
        if (not assignments.assignment_allowed(subject,sample) or assignments.withheld_instruction(sample)
                or outage._HOLD.search(sample) or _STOP.search(sample)):
            raise GuardReview(op.LIGHT_RESOLUTION_HOLD)
    for value in [envelope,whole[0],*[_BUILD.sub('',' '.join(r.split())) for r in whole[1:]]]:
        if not assignments.assignment_allowed(subject,value) or assignments.withheld_instruction(value):
            raise GuardReview(op.LIGHT_RESOLUTION_HOLD)
    instructions='\n'.join(safety)
    pids=set(outage._PID.findall(first))
    if (not _DARK.search(first) or len(pids)!=1 or set(outage._PID.findall(instructions))!=pids
            or formats.crq_id(instructions) or formats.incident_id(instructions)
            or op.OTHER_CUSTOMER.search(instructions) or graph.parse_recognized_ntp(message)
            or getattr(documents,'unavailable',0)):
        raise GuardReview(_CONFLICT)
    city=topic['city'].title()
    market=assignments.market(city)
    if not market:
        raise GuardReview(_CONFLICT)
    # A previous request or just a matching email subject cannot supply the site.
    # The report must independently identify this tower, town and current fault.
    carrier=re.sub(r'[ -]','',topic['operator'] or '')
    site_label=re.compile(r'\b(?:(t[ -]?mobile|verizon|at&t) )?(?:cell )?(?:site|tower) in '
                          +re.escape(city)+r'\b',re.I)
    sites=[]
    for report in reports:
        label=site_label.search(report)
        if not label or not _DARK.search(report):
            continue
        if carrier and re.sub(r'[ -]','',(label[1] or '').lower())!=carrier:
            raise GuardReview(_CONFLICT)
        sites.extend(m for m in outage._SITE.finditer(report)
                     if m['state'] and m['zip'] and m['city'].casefold()==city.casefold())
    if not sites:
        raise GuardReview(_CONFLICT)
    site=sites[0]
    address=site['address']
    for value in safety:
        for found in outage._SITE.finditer(value):
            if (outage._site_key(found)!=outage._site_key(site)
                    or found['state'] and found['state'].upper()!='SC'
                    or found['zip'] and found['zip']!=site['zip']):
                raise GuardReview(_CONFLICT)
        if any(not op.normalized_address(address).startswith(op.normalized_address(m[0]))
               for m in re.finditer(r'(?<![\w/])'+outage._STREET+r'\b',value,re.I)):
            raise GuardReview(_CONFLICT)
    pid=next(iter(pids))
    printed=evidence.printed_identifiers(documents,address,{'pid':pid},attachments,
                                         allow_single_labeled_map=True)
    if (printed.get('pid',pid)!=pid or printed.get('crq_id')
            or op.normalized_address(printed.get('address',address))!=op.normalized_address(address)
            or printed.get('city',city).casefold()!=city.casefold()
            or any(assignments.FORM_IDS.search(t) or formats.crq_id(t)
                   or set(outage._PID.findall(t))-{pid} for _,t in documents)):
        raise GuardReview('The return dispatch conflicts with attached work instructions.')
    return dict(address=printed.get('address',address),city=city,market=market,
                subject=subject,body=instructions,pid=pid,wo=printed.get('wo',''),printed_identifiers=printed,
                crq_id='',incident_id='',type='Outage',ntp_due='',_body_dispatch=True,
                _verified_pid_light_dispatch=True,_return_visit=True,_incident_check_body=instructions)


def active_order(market,v,item):
    """An explicit return against a still-open construction order stays on it."""
    import operations_intake as op
    import intake_receipt
    if str(v.get('Status') or '').strip().casefold() in ('canceled','cancelled','declined','withdrawn'):
        raise GuardReview('Confirm the withdrawn order before opening a return visit.')
    if op.closed_job(market,v) or v.get('Date Completed') or str(v.get('Done')).casefold() in ('true','1','yes'):
        return False
    if (not intake_receipt._active(market.lower(),v) or str(v.get('Archived')).casefold() in ('true','1','yes')
            or re.search(r'\b(?:hold|deleted|archived)\b',str(v.get('Status') or ''),re.I)
            or v.get('Portal Hold Reason') or v.get('Portal Original Job Key')
            or not item.get('pid') or str(v.get('Portal Project ID') or '')!=str(item['pid'])
            or v.get('Portal Job Type')!='Standard' or not v.get('Portal Intake Key')
            or (item.get('wo') and item['wo']!=str(v.get('Portal Work Order') or ''))):
        raise GuardReview('Confirm the existing order before opening a return visit.')
    return True


def record_return(store,sid,row,old,item,message,key):
    """Keep assignment, scheduling, construction documents and the original source intact."""
    import operations_intake as op
    sheet=store.get_sheet(sid,force=True)
    matches=[op.vals(sheet,r) for r in sheet['rows'] if r['id']==row['id']]
    if (matches!=[old] or not active_order(item['market'],old,item)
            or not assignments.trusted(message) or not item.get('_verified_pid_light_dispatch')):
        raise GuardReview('The existing order changed. Verify the return request.')
    item['_office_action']='Urgent no-light return on an existing order. Confirm a splicer is responding now. No additional crew was dispatched.'
    stamp='No-light return requested '+str(message.get('receivedDateTime') or '')+' ['+key[:16]+']'
    notes=str(old.get('Notes') or '')
    if stamp in notes:
        return {}
    summary=stamp+'\n'+str(item['body'])[:1100]+'\n\n'
    if len((summary+notes).encode('utf-16-le'))>8000:
        item['_office_action']+=' Notes are full. See the retained return email.'
        return {}
    return {'Notes':summary+notes}
