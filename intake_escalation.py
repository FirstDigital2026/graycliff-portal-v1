"""A direct coordinator clarification can promote one existing cold install."""
from datetime import datetime, timedelta
import re

import intake_assignment as assignments


_ORDER = re.compile(
    r"(?:(?:no|yes)(?: sir)?[,.! ]+)?"
    r"(?:(?:i've|i have|we've|we have) been (?:told|asked|instructed) to |"
    r"(?:per (?:the )?coordinator|please)[, ]+)?"
    r"(?:run|treat|handle|classify|dispatch) (?:this|it|this one|this job|the job) as "
    r"(?:an? )?(?:no[ -]light|low[ -]light|outage|emergency)"
    r"(?:[.,! ]+per (?:the )?coordinator)?[.!]?", re.I)


def instruction(message, attachments):
    import operations_intake as op
    subject = str(message.get('subject') or '').strip()
    if (not re.match(r'^(?:\[EXTERNAL\]\s*)*RE:',subject,re.I)
            or op.subject_key(subject)!='cold install'
            or not assignments.trusted(message) or not assignments.job_mailbox(message)
            or any(not a.get('isInline') or not str(a.get('contentType') or '').startswith('image/')
                   for a in attachments)):
        return False
    note = ' '.join(assignments.cover_note(message).split()).replace('\u2019',"'")
    return bool(_ORDER.fullmatch(note))


def eligible(message, linked):
    """Require the original intake, exact thread and a newer, active job."""
    import operations_intake as op
    if not linked:
        return False
    market, sid, row, old = linked
    status = str(old.get('Status') or '').strip().casefold()
    if (op.AREA.get(market)!=sid or not message.get('conversationId')
            or old.get('Portal Job Type')!='Standard' or op.closed_job(market,old)
            or status not in ('','new','available','not started','assigned','in progress','open','unassigned')
            or not re.fullmatch(r'[a-f0-9]{64}',str(old.get('Portal Intake Key') or ''))
            or not re.fullmatch(r'\d{7,12}',str(old.get('Portal Project ID') or ''))
            or not old.get('City') or not old.get('Task Name')
            or any(old.get(k) for k in ('Portal Hold Reason','Portal Hold Waiting','Portal CRQ ID',
                     'Portal Incident ID','Portal Planned Date','Portal Planning Audit','Portal Job Type Audit',
                     'Portal Billing Status','Portal Submitted At','Date Completed','Done'))):
        return False
    first = str(old.get('Notes') or '').partition('\n')[0].strip()
    if not first.startswith('Email intake: ') or op.subject_key(first[len('Email intake: '):])!='cold install':
        return False
    try:
        def stamp(value):
            return datetime.fromisoformat(str(value).replace('Z','+00:00'))
        elapsed = stamp(message['receivedDateTime']) - stamp(old.get('Portal Email Updated At'))
    except (ValueError, TypeError, KeyError):
        return False
    return timedelta(0)<elapsed<=timedelta(days=2)
