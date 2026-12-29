"""Validate forwarded, site-specific CRQ appointments before any schedule write."""
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

import graph_import as graph
import intake_assignment as assignments
import intake_formats as formats


_ERROR='Verify the original CRQ appointment, work location and dates before scheduling.'
_PID=re.compile(r'\b(?:PID|PRISM(?: ID)?)\s*[:#-]?\s*(\d{7,12})\b',re.I)
_CRQ=re.compile(r'\bCRQ\s*[-#:]?\s*(\d{6,15})\b',re.I)
_STOP=re.compile(
    r"\b(?:cancel\w*|tentative\w*|withdraw\w*|declined|postpon\w*|disregard|ignore|hold|paused?|"
    r"stand down|waiting (?:on|for)|awaiting|pending|proposed|unconfirmed|unapproved|superseded|"
    r"(?:do not|don't|never) (?:dispatch|proceed|work|schedule|send|roll|start|do|use|move|go)|"
    r"(?:stop|halt|suspend|skip|defer) (?:work|this|the|dispatch)|(?:date|time|schedule|window) (?:is |has )?(?:wrong|changed|moved)|"
    r"not (?:yet )?(?:approved|confirmed|ready|scheduled)|no longer|for reference|reschedul\w*)\b",re.I)
_CLOCK=r'\d{1,2}:\d{2}\s*[ap]\.?\s*m\.?'
_RANGE=r'('+_CLOCK+r')\s*(?:-|to)\s*('+_CLOCK+r')'
_MDY=r'\d{1,2}/\d{1,2}/20\d{2}'
_DAY=r'(?:Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)'
_DATE=r'(?:'+_DAY+r',?\s+)?(?:'+_MDY+r'|[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2})'
_EASTERN=ZoneInfo('America/New_York')


def _check(valid):
    if not valid:
        raise ValueError(_ERROR)


def _plain(raw):
    raw=re.sub(r'(?is)<(?:head|style|script)\b[^>]*>.*?</(?:head|style|script)>','',raw)
    raw=re.sub(r'<([\w.+%-]+@[\w.-]+)>',r' \1 ',raw)
    raw=re.sub(r'</(?:div|tr|li)>|<hr\b[^>]*>', '\n',raw,flags=re.I)
    raw=re.sub(r'\[([^\]\n]{1,200})\]\([^)]{0,1000}\)',r'\1',raw)
    raw=graph._plain_text(raw).replace('**','').replace('\u200b','').replace('\u2019',"'")
    return '\n'.join(' '.join(line.split()) for line in raw.replace('–','-').replace('—','-').splitlines())


def _title(s):
    s=re.sub(r'^(?:(?:fw|fwd):\s*|\[external\]\s*)+','',' '.join(s.split()),flags=re.I)
    return s.strip().casefold().replace('–','-').replace('—','-')


def _trusted(message):
    def addr(field):
        return str(((message.get(field) or {}).get('emailAddress') or {}).get('address') or '').strip().casefold()
    origin,sender=addr('from'),addr('sender')
    carrier=re.fullmatch(r'[^@\s]+@(?:charter|spectrum)\.com',origin)
    forwarded=carrier and (sender in ('',origin) or re.fullmatch(r'[^@\s]+@graycliffent\.com',sender))
    return (not message.get('isDraft') and not message.get('_direct_request')
            and assignments.job_mailbox(message) and (assignments.trusted(message) or forwarded))


def _day(value):
    weekday=re.match(r'^('+_DAY+r'),?\s+',value,re.I)
    value=value[weekday.end():] if weekday else value
    for pattern in ('%m/%d/%Y','%B %d %Y','%b %d %Y'):
        try:
            result=datetime.strptime(value.replace(',',''),pattern).date()
            break
        except ValueError:
            continue
    else:
        raise ValueError(_ERROR)
    _check(not weekday or weekday[1][:3].lower()==result.strftime('%a').lower())
    return result


def _clock(value):
    return datetime.strptime(re.sub(r'[\s.]','',value.upper()),'%I:%M%p').time()


def _window(when):
    when=' '.join(when.split()).rstrip('.')
    when=re.sub(r'\s+(?:\(UTC-05:00\)\s+)?Eastern Time(?: \(US & Canada\))?$|\s+ET$','',when,flags=re.I)
    repeat=re.fullmatch(r'Occurs every day from '+_RANGE+r' effective ('+_MDY+r') until ('+_MDY+
                        r')\.?(?: There are (\d+) more occurrences)?',when,re.I)
    if repeat:
        start,end=map(_clock,repeat.group(1,2))
        first,last=map(_day,repeat.group(3,4))
        count=(last-first).days+1
        _check(1<=count<=14 and (not repeat[5] or int(repeat[5])==count))
        days=[first+timedelta(days=i) for i in range(count)]
    else:
        single=re.fullmatch(r'('+_DATE+r')\s+'+_RANGE,when,re.I)
        _check(single)
        start,end=map(_clock,single.group(2,3))
        days=[_day(single[1])]
    _check(start!=end)
    for day in days:
        begin=datetime.combine(day,start,_EASTERN)
        finish=datetime.combine(day+timedelta(days=end<start),end,_EASTERN)
        _check(finish-begin<=timedelta(hours=16))
        for stamp in (begin,finish):
            _check(stamp.utcoffset()==stamp.replace(fold=1).utcoffset())
    return days,start,end


def _confirm_work(statement,days,start,end):
    text=' '.join(statement.split())
    if not re.search(r'\bwork runs\b',text,re.I):
        return
    claims=list(re.finditer(r'\bwork runs\s+'+_RANGE+r'\s+on\s+',text,re.I))
    _check(len(claims)==1 and len(re.findall(r'\bwork runs\b',text,re.I))==1)
    match=claims[0]
    _check((_clock(match[1]),_clock(match[2]))==(start,end))
    rest=text[match.end():]
    for index,day in enumerate(days):
        if index:
            sep=re.match(r'(?:,\s*(?:and )?| and )',rest,re.I)
            _check(sep)
            rest=rest[sep.end():]
        token=re.match(r'(?:('+_DAY+r'),? )?([A-Za-z]{3,9}) (\d{1,2})\b(?:,? (20\d{2}))?',rest,re.I)
        _check(token and (not token[1] or token[1][:3].lower()==day.strftime('%a').lower())
               and token[2].lower() in (day.strftime('%b').lower(),day.strftime('%B').lower())
               and int(token[3])==day.day and (not token[4] or int(token[4])==day.year))
        rest=rest[token.end():]
    _check(not rest or rest.startswith('.') or re.match(r'^\s+CRQ(?:\b|\d)',rest,re.I))


def _extract(message):
    subject=' '.join(str(message.get('subject') or '').split())
    if not re.match(r'^(?:\[external\]\s*)*(?:fw|fwd):',subject,re.I):
        return None
    pid=_PID.search(subject)
    crq=_CRQ.search(subject)
    if not (pid and crq and re.match(r'\s*/\s*\d{1,6}\s+',subject[pid.end():])):
        return None
    raw=str((message.get('body') or {}).get('content') or '')
    _check(len(raw)<=300000)
    text=_plain(raw)
    if not re.search(r'(?im)^(?:when|where)\s*:',text):
        return None
    _check(_trusted(message))
    headings=list(re.finditer(r'(?im)^(from|subject|when|where)[ \t]*:[ \t]*',text))
    _check([h[1].lower() for h in headings]==['from','subject','when','where'])
    origin,heading,when,where=headings
    cover=text[:origin.start()]
    _check(not _STOP.search(cover) and '?' not in cover and
           not re.search(r"\b(?:if|unless|maybe|instead|wrong|incorrect|moved|revised|change[ds]?|"
                         r"delay(?:ed)?|reference only|stand by|standby|not yet|no go|no work|"
                         r"do not|don't)\b|\b\d{1,2}:\d{2}\b|\b\d{1,2}/\d{1,2}\b",cover,re.I))
    header=text[origin.end():heading.start()]
    author=re.split(r'(?im)^(?:sent|to|cc):',header,maxsplit=1)[0]
    senders=re.findall(r'[\w.+%-]+@[\w.-]+',author)
    _check(senders and all(re.fullmatch(r'[^@\s]+@(?:spectrum|charter)\.com',a,re.I) for a in senders))
    _check(_title(text[heading.end():when.start()])==_title(subject))
    days,start,end=_window(text[when.end():where.start()])
    location=text[where.end():].lstrip()
    site=re.match(r"([A-Za-z0-9 .#'/-]{2,96}),\s*([A-Za-z .'-]{2,35}),\s*"
                  r"(SC|NC|South Carolina|North Carolina)(?:\s+\d{5}(?:-\d{4})?)?"
                  r"(?:\s*,\s*United\s+States)?\.?(?=\n|$)",location,re.I)
    _check(site)
    street,city,state=site.groups()
    state='NC' if state.lower() in ('nc','north carolina') else 'SC'
    _check(re.fullmatch(formats.STREET,street,re.I))
    title_site=re.split(r'\s+[-–—]\s+|\s+\(|\s+\||\s+CRQ',subject[pid.end():].lstrip(' /'),maxsplit=1,flags=re.I)[0]
    import operations_intake as op
    _check(op.normalized_address(street)==op.normalized_address(title_site))
    instructions=re.split(r'(?im)^(?:the contents of this e-mail|important:|confidentiality notice)',location[site.end():],maxsplit=1)[0]
    for other in re.finditer(r'(?im)^(?:job (?:address|site)|work location|service address)\s*:\s*('
                             +formats.STREET+r')\b',instructions):
        _check(op.normalized_address(other[1])==op.normalized_address(street))
    evidence=subject+'\n'+cover+'\n'+instructions
    _check(not _STOP.search(evidence) and set(_PID.findall(evidence))=={pid[1]}
           and set(_CRQ.findall(evidence))=={crq[1]})
    _confirm_work(instructions,days,start,end)
    for field in ('receivedDateTime','_intake_at'):
        if message.get(field):
            stamp=datetime.fromisoformat(str(message[field]).replace('Z','+00:00'))
            _check(stamp.tzinfo and stamp.astimezone(_EASTERN)<datetime.combine(
                days[0]+timedelta(days=end<start),end,_EASTERN))
    return dict(pid=pid[1],crq_id='CRQ'+crq[1],address=street,city=city.strip().title(),state=state,
                dates=[day.isoformat() for day in days],start=start.strftime('%H:%M'),end=end.strftime('%H:%M'),
                shift='Night' if start.hour<6 or start.hour>=18 else 'Day')


def extract(message):
    """Return a confirmed local appointment, or leave unrelated mail to other rules."""
    try:
        return _extract(message)
    except (ValueError,TypeError,OverflowError,AttributeError):
        raise ValueError(_ERROR) from None
