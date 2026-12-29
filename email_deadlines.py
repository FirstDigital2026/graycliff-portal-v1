"""Explicit customer completion instructions, separate from the original NTP."""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def completion_deadline(message, body):
    sender = str((message.get('from') or {}).get('emailAddress', {}).get('address', '')).lower()
    # Accept direct Graycliff mail and its first forwarded block from our office.
    trusted = sender.endswith(('@graycliffent.com', '@firstdigitalsc.com'))
    actual_sender = str(((message.get('sender') or {}).get('emailAddress') or {}).get('address') or '').lower()
    if actual_sender and actual_sender != sender:
        return {}
    text = body.strip()
    if sender.endswith('@firstdigitalsc.com'):
        header = re.search(r'(?im)^\s*From:[^\n]*@graycliffent\.com\b[^\n]*', text)
        if header and not text[:header.start()].strip():
            trusted = True
            text = text[header.end():].lstrip()
            text = re.sub(r'(?im)^(?:Sent|Date|To|Cc|Subject):[^\n]*\n?', '', text).lstrip()
    if not trusted:
        return {}
    text = re.split(r'(?im)^\s*(?:From:|Sent:|Date:|-----Original Message|On .+wrote:|>|Thanks\b|Regards\b)', text, maxsplit=1)[0]
    try:
        received = datetime.fromisoformat(str(message.get('receivedDateTime', '')).replace('Z', '+00:00')).astimezone(ZoneInfo('America/New_York')).date()
    except (ValueError, TypeError):
        return {}
    date_pattern = r'((?:today|tomorrow)(?:\s+(?:the\s+)?\d{1,2}(?:st|nd|rd|th)?)?\b|\d{1,2}[./]\d{1,2}[./](?:20\d{2}|\d{2})\b|\d{1,2}/\d{1,2}|(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}(?:,?\s+20\d{2})?)(?![/\d])'
    patterns = [
        r'\b(?:must|needs?\s+to|has\s+to|will\s+need\s+to)\s+be\s+(?:spliced|completed|finished|done)\s+(?:on\s+or\s+before|no\s+later\s+than|by)\s+(?:EOD\s*|end\s+of\s+(?:the\s+)?day\s*)?'+date_pattern,
        r'\b(?:please\s+)?(?:complete|finish|splice)\s+(?:(?:this|the)\s+(?:job|work)\s+)?by\s+(?:EOD\s*|end\s+of\s+(?:the\s+)?day\s*)?'+date_pattern,
        r'\b(?:this(?:\s+(?:one|job))?\s+(?:is\s+due|has\s+a\s+due\s+date\s+of)|due\s+date(?:\s+(?:for|on)\s+(?:this|the)(?:\s+(?:one|job|project|order))?)?\s*(?:is|:))\s*'+date_pattern,
        r'\b(?:completion\s+deadline|new\s+due\s+date|revised\s+due\s+date)\s*(?:is\s*|:|=)\s*'+date_pattern,
    ]
    candidates = {}
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.I):
            # Questions, negations and tentative proposals are not instructions.
            sentence = re.split(r'[.!?\n]', text[:match.start()])[-1] + match.group()
            tail = text[match.end():].split('\n', 1)[0]
            if re.search(r'\b(?:not|never|could|would|possibly|tentative|proposed|can we|if|pending|ignore|disregard|old|original|previous)\b', sentence, re.I) or re.search(r'^[^.!?\n]*(?:\?|\b(?:if|unless|tentative|pending)\b)',tail,re.I):
                continue
            raw = match.group(1).replace('.', '/')
            relative = re.fullmatch(r'(today|tomorrow)(?:\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?)?',raw,re.I)
            if relative:
                target = received + timedelta(days=int(relative[1].lower()=='tomorrow'))
                if relative[2] and target.day!=int(relative[2]):
                    raise ValueError('Relative due date and stated day disagree. Verify the deadline.')
                if re.match(r'\s+(?:the\s+)?(?:[A-Za-z]+\s+)?\d',tail):
                    raise ValueError('Relative due date needs confirmation before scheduling.')
                candidates[target.isoformat()] = match.group().strip()
                continue
            try:
                if '/' in raw:
                    parts = list(map(int, raw.split('/')))
                    explicit_year = len(parts) == 3
                    year = parts[2] if explicit_year else received.year
                    target = date(year + 2000 if year < 100 else year, parts[0], parts[1])
                else:
                    explicit_year = bool(re.search(r'20\d{2}$', raw))
                    target = datetime.strptime(raw.replace(',', '') + ('' if explicit_year else ' '+str(received.year)), '%B %d %Y').date()
                if not explicit_year:
                    if received.month == 12 and target.month == 1:
                        target = target.replace(year=received.year+1)
                    elif received.month == 1 and target.month == 12:
                        target = target.replace(year=received.year-1)
                candidates[target.isoformat()] = match.group().strip()
            except ValueError:
                continue
    if len(candidates) > 1:
        raise ValueError('Conflicting email completion deadlines. Office review required.')
    return dict(zip(('date', 'instruction'), next(iter(candidates.items())))) if candidates else {}


def deadline_values(item, old, message, key, eligible, jobtype):
    """Only a newer explicit instruction replaces an email deadline."""
    from intake_formats import newer_source
    if not eligible or jobtype not in {'Standard', 'Project'}:
        return {}
    stamp = message.get('receivedDateTime', '')
    incoming = item.get('email_deadline') or {}
    if (not incoming or not stamp or not newer_source(stamp, old.get('Portal Email Due Updated At'))
            or not newer_source(stamp,old.get('Portal Email Updated At'))):
        return {}
    return {'Portal Email Due Date': incoming['date'],
            'Portal Email Due Updated At': stamp,
            'Portal Email Due Source': key,
            'Portal Email Due Instruction': incoming['instruction'],
            'Due Date': (date.fromisoformat(incoming['date'])-timedelta(days=1)).isoformat()}
