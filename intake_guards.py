"""Reconcile an explicitly withdrawn assignment and linked work phases."""
import json
import re


class Withdrawn(ValueError):
    """No new job, dispatch, or acknowledgment for this exact cancelled request."""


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


def check_withdrawal(message,item,key):
    import operations_intake as op
    if '_review_target' in item or not message.get('_withdrawn'):
        return
    address=op.normalized_address(item.get('address') or '')
    city=str(item.get('city') or '').partition(',')[0].strip().casefold()
    for pid,street,place,market in message['_withdrawn']:
        if (str(item.get('pid') or '')==pid and address==street
                and (not city or city==place) and item.get('market') in ('',None,market)):
            raise Withdrawn('Previously withdrawn work was received again. Confirm a new authorization before creating a job.')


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
