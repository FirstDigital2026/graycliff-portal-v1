"""Office notifications for unresolved assignments and unknown job types."""

import json
from urllib.parse import quote

import graph_import as graph


RECIPIENT = 'jason.mosqueda@firstdigitalsc.com'
PORTAL = 'https://firstdigitalsc.com/graycliff-office/'


def notify(db, token, key, subject, reason, *, regular=False):
    """Reserve one internal alert per source before asking Outlook to send it."""
    with db() as connection:
        connection.execute('CREATE TABLE IF NOT EXISTS intake_office_alerts (message_key TEXT PRIMARY KEY, state TEXT NOT NULL)')
        inserted = connection.execute('INSERT OR IGNORE INTO intake_office_alerts VALUES (?, ?)',
                                      (key, 'Sending')).rowcount
    if not inserted:
        return None
    title = 'Graycliff assignment queued as Regular' if regular else 'Graycliff assignment needs office action'
    content = '\n'.join((str(subject or '(No subject)')[:250], str(reason)[:450], '', PORTAL))
    message = {
        'subject': title,
        'body': {'contentType': 'Text', 'content': content},
        'toRecipients': [{'emailAddress': {'address': RECIPIENT}}],
    }
    state = 'Accepted'
    try:
        graph._request('POST', f'{graph.GRAPH_ROOT}/users/{quote(graph.mailbox(), safe="")}/sendMail',
                       token=token, body=json.dumps({'message': message, 'saveToSentItems': True}).encode(),
                       headers={'Content-Type': 'application/json'})
    except Exception:
        # A lost response could follow an accepted send. Keep the durable record
        # and surface uncertainty without sending a second copy every poll.
        state = 'Delivery could not be confirmed'
    with db() as connection:
        connection.execute('UPDATE intake_office_alerts SET state=? WHERE message_key=?', (state,key))
    return state
