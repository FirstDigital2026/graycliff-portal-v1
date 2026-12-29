"""Prefer an explicit node corner over a spelling variant in directions to a crew."""
import re

# Only a terminal variant can differ. Do not use fuzzy matching at an
# intersection: house numbers, prefixes and the other road must not change.
_SUFFIX = re.compile(r'([a-z]{4,})(?:burgh|burg|berg)', re.I)
_LOGO = re.compile(r'(?:graycliffemailonly|emailbanner\d+(?:-\d+)?)_[0-9a-f-]{36}\.(?:png|jpe?g)', re.I)
_CHANGE = re.compile(r'\b(?:correct\w*|revis\w*|updat\w*|instead|change\w*|redirect\w*|actually|'
                     r'moved?|relocat\w*|different|wrong|use|ignore|disregard|new|alternate|'
                     r'not|only|avoid|forget|replace\w*|rerout\w*|rather|print|map|attach\w*|see below|coordinates?|address|location|'
                     r'exact|confirmed|second|another|previous\w*|mistake|typo|spelling)\b', re.I)


def _matching_roads(route, corner):
    def split(value):
        return re.split(r' (?:and|&) ', value.lower())
    left, right = split(route), split(corner)
    if len(left)!=2 or len(right)!=2:
        return False
    changed = 0
    for a,b in zip(left,right):
        if a==b:
            continue
        x,y = a.split(),b.split()
        if len(x)<2 or len(x)!=len(y) or x[:-2]!=y[:-2] or x[-1]!=y[-1]:
            return False
        first,second = _SUFFIX.fullmatch(x[-2]),_SUFFIX.fullmatch(y[-2])
        if not first or not second or first[1]!=second[1]:
            return False
        changed += 1
    return changed==1


def _new_material(message, attachments, documents):
    if documents or getattr(documents,'unavailable',0) or message.get('hasAttachments'):
        return True
    # An inline image within the old report belongs to that report. Any new
    # image except a known banner, or a file whose source is unclear, wins
    # over this fallback. Leave all normal map/conflict checks in place.
    raw = str((message.get('body') or {}).get('content') or '')
    start = re.search(r'\bnode\s+is\s+at\s+the\s+corner\s+of\b',raw,re.I)
    for a in attachments:
        name = str(a.get('name') or '')
        if not a.get('isInline') or not str(a.get('contentType') or '').lower().startswith('image/'):
            return True
        if _LOGO.fullmatch(name):
            continue
        refs = list(re.finditer(r'cid:'+re.escape(name)+r'(?=[@)"\x27\s>])',raw,re.I)) if name else []
        if not start or len(refs)!=1 or refs[0].start()<start.end():
            return True
    return False


def reported_crossing(message, attachments, documents, node, current, later, address, city):
    """Called only after the forwarded-outage sender, thread and dispatch checks."""
    import operations_intake as op
    import intake_assignment as assignments
    if (len(later)!=1 or not re.fullmatch(r'\d[A-Z]\d{1,3}',node,re.I)
            or not re.fullmatch(re.escape(node)+r' HFC node (?:no|low)[ -]light',
                                op.subject_key(message.get('subject','')),re.I)
            or not assignments.trusted(message) or not assignments.job_mailbox(message)
            or assignments.cover_note(message) or _CHANGE.search(current)
            or {v.upper() for v in re.findall(r'\b\d[A-Z]\d{1,3}E?\b',current,re.I)}-{node.upper()}
            or not re.search(r'\b(?:rolling|roll) towards? '+re.escape(address)+r' in '
                             +re.escape(city)+r'\b',current,re.I)
            or _new_material(message,attachments,documents)):
        return address
    report = re.fullmatch(r'node is at the corner of ([A-Za-z .&-]{8,105}) in '
                          +re.escape(city)+r',? SC\.?',later[0],re.I)
    if report and _matching_roads(address,report[1]):
        return report[1]
    return address
