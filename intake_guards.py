"""Reconcile an explicitly withdrawn assignment and linked work phases."""
import json
import re
import intake_assignment as assignments


class Withdrawn(ValueError):
    """No new job, dispatch, or acknowledgment for this exact cancelled request."""


class GuardReview(ValueError):
    """Conflicting job evidence needs an office alert even on an existing thread."""


_STREET=re.compile(r'(?<![\w:/.])'+assignments._STREET+r'\b',re.I)
_UNIT=re.compile(
    r'[\s,]*(?:(?:(?P<kind>unit|apartment|apt|suite|ste|building|bldg|lot)\b\.?\s*#?\s*|#\s*)'
    r'(?P<number>(?!\d{7,}\b)[a-z0-9][a-z0-9-]{0,9})\b|(?P<bare>[a-z]|\d{1,3}[a-z]?)'
    r'(?=\s*(?:[,;]|\.(?!\d)|$|'+assignments._CITY+r'\b)))',re.I)
_HAS_UNIT=re.compile(r'#|\b(?:unit|apt|apartment|suite|ste|building|bldg|lot)\b|\s(?:[a-z]|\d{1,3}[a-z]?)$',re.I)
_ALIASES={'loop':'lp','place':'pl','terrace':'ter','trail':'trl','boulevard':'blvd',
          'parkway':'pkwy','circle':'cir','trace':'trce','extension':'ext'}
_TOWN=re.compile(r'\b('+assignments._CITY+r')[, ]+(?:SC|South Carolina)\b',re.I)


def city_key(city):
    city=re.sub(r'(?:,|\s)+(?:S\.?C\.?|South Carolina)(?:\s+\d{5}(?:-\d{4})?)?$','',
                str(city or '').strip(),flags=re.I)
    return re.sub('[^a-z0-9]','',city.casefold())


def city_conflict(old,*texts):
    city=city_key(old.get('City'))
    return bool(city and any(city_key(town)!=city for text in texts for town in _TOWN.findall(text)))


def sites(text):
    """Compare service addresses without treating a bare street as a unit."""
    import operations_intake as op
    found=set()
    text=str(text or '')
    for street in _STREET.finditer(text):
        key=op.normalized_address(re.sub(r'\b[a-z]+\b',lambda m:_ALIASES.get(m[0],m[0]),street[0].lower()))
        unit=_UNIT.match(text,street.end())
        suffix=''
        if unit:
            kind=(unit['kind'] or '').lower()
            label={'building':'Bldg','bldg':'Bldg','lot':'Lot','ste':'Suite','suite':'Suite'}.get(kind,'Unit')
            suffix=label+' '+(unit['number'] or unit['bare']).upper()
        found.add((key,suffix))
    return found


def same_unit_site(title,item):
    address=str(item.get('address') or '')
    if not _HAS_UNIT.search(address) or not _HAS_UNIT.search(title):
        return False
    incoming=sites(address)
    return len(incoming)==1 and bool(next(iter(incoming))[1]) and incoming==sites(title)


def prepare_site(message,item):
    """Retain a unit explicitly tied to the same street in the current assignment."""
    if ('_review_target' in item or (item.get('printed_identifiers') or {}).get('address')
            or not item.get('address') or not assignments.trusted(message)
            or not assignments.job_mailbox(message) or message.get('isDraft')):
        return
    parsed=sites(item['address'])
    stated=sites(message.get('subject'))|sites(assignments.cover_note(message))
    if len(parsed)!=1 or not stated:
        return
    street,unit=next(iter(parsed))
    units={suffix for key,suffix in stated if key==street and suffix}
    if not units:
        return
    if len(units)>1 or unit and unit not in units:
        raise GuardReview('The request identifies different units. Confirm the correct service address.')
    if not unit:
        item['address']=str(item['address']).rstrip(' ,.')+' '+next(iter(units))


def site_conflict(old,item):
    city=city_key(old.get('City'))
    incoming=city_key(item.get('city'))
    if city and incoming and city!=incoming:
        return True
    current=sites(item.get('address'))
    stored=sites(old.get('Task Name'))
    return bool(current and stored and current!=stored)


def withdrawals(entries):
    import operations_intake as op
    rules=[]
    for row in entries:
        if row.get('State')!='Withdrawn' or not str(row.get('Message Key') or '').startswith('withdrawn:'):
            continue
        try:
            spec=json.loads(row.get('Detail',''))
            pid=str(spec['pid'])
            street=op.normalized_address(spec['address'])
            city=str(spec['city']).strip().casefold()
            market=str(spec['market'])
            if not (re.fullmatch(r'\d{7,12}',pid) and street and city and market in op.AREA):
                raise ValueError('Withdrawal identity missing.')
            rules.append((pid,street,city,market))
        except (TypeError,KeyError,ValueError,AttributeError):
            # An invalid note cannot disable other areas or behave like a wildcard.
            continue
    return tuple(rules)


def check_withdrawal(message,item,key,*,creating=False):
    import operations_intake as op
    if '_review_target' in item or not message.get('_withdrawn'):
        return
    address=op.normalized_address(item.get('address') or '')
    city=str(item.get('city') or '').partition(',')[0].strip().casefold()
    for pid,street,place,market in message['_withdrawn']:
        if address!=street or (city and city!=place) or item.get('market') not in ('',None,market):
            continue
        if str(item.get('pid') or '')==pid:
            raise Withdrawn('Previously withdrawn work was received again. Confirm a new authorization before creating a job.')
        # No PID is not proof of a cancellation or of a new assignment.
        # A separately numbered incident or cutover is independent work.
        if (creating and not item.get('pid') and not op.formats.incident_id(item.get('incident_id'))
                and not op.formats.crq_id(str(item.get('crq_id') or ''))):
            raise GuardReview('This site had withdrawn work. The new request lacks a project ID. '
                              'Verify the new assignment before dispatch.')


def check_match(target,item,linked):
    """An identifier may be shared by multiple sites or work phases."""
    import operations_intake as op
    if not target:
        return
    old=target[3]
    same_thread=bool(linked and (linked[1],linked[2]['id'])==(target[1],target[2]['id']))
    title=str(old.get('Task Name') or '')
    prior=(op.formats.crq_id(str(old.get('Portal CRQ ID') or '')) or op.formats.crq_id(title)
           or op.formats.crq_id(str(old.get('Notes') or '')))
    crq=item.get('crq_id')
    if crq and prior and crq!=prior and not (same_thread and op.may_correct_typed_id(old,item,'crq_id')):
        raise GuardReview('This job has a different CRQ. Verify the separate maintenance event before linking.')
    if ((crq or item.get('type')=='CRQ') and old.get('Portal Job Type')=='Standard'
            and not (prior and crq==prior and same_thread)):
        raise GuardReview('The matching job is a daytime installation. Verify a separate cutover before linking.')
    if (not same_thread and old.get('Portal Job Type')=='CRQ' and not crq
            and item.get('type')=='Standard' and (item.get('pid') or item.get('wo'))):
        raise GuardReview('A daytime request matches a cutover. Verify the separate installation before linking.')
    # A field crew can confirm the damage site later in the same incident.
    # Preserve the completed row and only record its missing incident number.
    if (same_thread and op.closed_job(target[0],old) and old.get('Portal Job Type')=='Outage'
            and item.get('type')=='Outage' and op.formats.incident_id(item.get('incident_id'))
            and not (crq or item.get('pid') or item.get('wo') or item.get('printed_identifiers'))):
        return
    # Allow a corroborated plan to correct a typed site on its original chain.
    # A bare PID or work order must never move a different street onto this job.
    evidence=item.get('printed_identifiers') or {}
    if (same_thread and evidence.get('address') and
            ((evidence.get('pid') and str(evidence['pid'])==str(old.get('Portal Project ID')))
             or (prior and evidence.get('crq_id')==prior))):
        return
    if site_conflict(old,item):
        raise GuardReview('The same identifier names a different city, street or unit. Verify the work site before linking.')


def phase_matches(found,item,linked):
    """A staged cutover and daytime installation can share a site and PID.

    Only disambiguate a pair with an explicit reference to the original job.
    Never prefer a phase over a conflicting thread or a distinct work order.
    """
    if len(found)!=2:
        return found
    for child,parent in (found,found[::-1]):
        v=child[3]
        tag='Overnight cutover for '+parent[0].lower()+':'+str(parent[2]['id'])
        if (child[0]!=parent[0] or child[0]=='History' or v.get('Portal Job Type')!='CRQ'
                or parent[3].get('Portal Job Type')!='Standard'
                or str(v.get('Notes') or '').split('\n')[0].strip()!=tag
                or not v.get('Portal CRQ ID') or not v.get('Portal Project ID')
                or str(v['Portal Project ID'])!=str(parent[3].get('Portal Project ID'))
                or item.get('pid') and str(item['pid'])!=str(v['Portal Project ID'])):
            continue
        if item.get('crq_id')==v['Portal CRQ ID']:
            choice=child
        elif not item.get('crq_id') and item.get('type')=='Standard':
            choice=parent
        else:
            return found
        if linked and (linked[1],linked[2]['id'])!=(choice[1],choice[2]['id']):
            return found
        if item.get('wo') and choice[3].get('Portal Work Order') and item['wo']!=str(choice[3]['Portal Work Order']):
            return found
        return [choice]
    return found
