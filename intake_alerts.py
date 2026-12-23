"""Office notifications for unresolved assignments and unknown job types."""

import base64
import hashlib
import re
from email import policy
from email.message import EmailMessage
from email.utils import formatdate
from urllib.parse import quote, urlencode

import graph_import as graph


RECIPIENT = 'jason.mosqueda@firstdigitalsc.com'
PORTAL = 'https://firstdigitalsc.com/graycliff-office/'


def initialize(db):
    with db() as connection:
        connection.execute('CREATE TABLE IF NOT EXISTS intake_office_alerts (message_key TEXT PRIMARY KEY, state TEXT NOT NULL)')


def alert_id(key):
    return '<fdgc-intake-'+hashlib.sha256(key.encode()).hexdigest()+'@firstdigitalsc.com>'


def status(db, key, token=None):
    initialize(db)
    with db() as connection:
        row = connection.execute('SELECT state FROM intake_office_alerts WHERE message_key=?',(key,)).fetchone()
    if not row:
        return None
    state = row[0]
    if token and state in ('Accepted', 'Sending', 'Delivery could not be confirmed'):
        query = urlencode({'$filter':"internetMessageId eq '"+alert_id(key)+"'", '$select':'internetMessageId,toRecipients', '$top':'2'})
        found = graph._request('GET', f'{graph.GRAPH_ROOT}/users/{quote(graph.mailbox(), safe="")}/mailFolders/sentitems/messages?{query}',token=token)
        matches = found.get('value') if isinstance(found,dict) else None
        if not isinstance(matches, list):
            raise ValueError('Sent Items lookup was not confirmed.')
        if len(matches)==1 and matches[0].get('internetMessageId') == alert_id(key) and [r.get('emailAddress',{}).get('address','').lower() for r in matches[0].get('toRecipients',[])] == [RECIPIENT]:
            state = 'Verified in Sent Items'
            with db() as connection:
                connection.execute('UPDATE intake_office_alerts SET state=? WHERE message_key=?',(state,key))
    return state


def notify(db, token, key, subject, reason, *, regular=False, job_key=''):
    """Reserve one internal alert per source before asking Outlook to send it."""
    initialize(db)
    with db() as connection:
        inserted = connection.execute('INSERT OR IGNORE INTO intake_office_alerts VALUES (?, ?)',
                                      (key, 'Sending')).rowcount
    if not inserted:
        return None
    title = 'Graycliff assignment queued as Regular' if regular else 'Graycliff assignment needs office action'
    if regular and re.fullmatch(r'(?:florence|columbia):[0-9]+', job_key):
        url = PORTAL+'?'+urlencode({'job':job_key})
    elif re.fullmatch(r'[0-9a-f]{64}', key):
        url = PORTAL+'?'+urlencode({'review':key})
    else:
        url = PORTAL
    message = EmailMessage(policy=policy.SMTP)
    message['From'] = graph.mailbox()
    message['To'] = RECIPIENT
    message['Subject'] = title
    message['Date'] = formatdate(localtime=False)
    message['Message-ID'] = alert_id(key)
    message['Auto-Submitted'] = 'auto-generated'
    message.set_content('\n'.join((str(subject or '(No subject)')[:250], str(reason)[:450], '', url)))
    state = 'Accepted'
    try:
        graph._request('POST', f'{graph.GRAPH_ROOT}/users/{quote(graph.mailbox(), safe="")}/sendMail',
                       token=token, body=base64.b64encode(message.as_bytes()), headers={'Content-Type': 'text/plain'})
    except Exception:
        # A lost response could follow an accepted send. Keep the durable record
        # and surface uncertainty without sending a second copy every poll.
        state = 'Delivery could not be confirmed'
    with db() as connection:
        connection.execute('UPDATE intake_office_alerts SET state=? WHERE message_key=?', (state,key))
    return state
