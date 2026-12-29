"""Keep cancellations and corrections out of automatic job and reply writes."""
import re

import intake_assignment as assignments
import intake_formats as formats


_AUTOMATIC = re.compile(r'^(?:(?:re|fw|fwd):\s*|\[external\]\s*)*'
                        r'(?:automatic reply|out of office|undeliverable|delivery status notification)\b', re.I)
_QUEUE = r'(?:from|out of|off(?: of)?) (?:the |your |our )?(?:job |work |dispatch )?(?:queue|schedule|board|job list)'
_PUSH = r'(?:push[ -]light|light[ -]push)'
_JOB = r'(?:job|assignment|project|work order|dispatch|outage|request|PID|PRISM|WO|CRQ|'+_PUSH+r')'
_CANCEL = re.compile(
    r'\b(?:remove|pull|drop|take|delete)\b[^!;?]{0,130}?\b'+_QUEUE+r'\b'
    r'|\b(?:cancel|withdraw|disregard|ignore|remove|delete|drop) (?:this |that |the |our |your )?'+_JOB+
    r'\b(?! (?:file|photo|picture|attachment|note|code|number|name|label|folder|line item)s?\b)'
    r'|\b(?:'+_JOB+r'|(?:this|that)(?: one)?|it) (?:has been |is |was )?(?:cancelled|canceled|withdrawn|no longer needed)\b'
    r'|\b(?:no longer (?:need|require)|(?:do not|don\'t) (?:need|require)|no need (?:for|to (?:send|dispatch))) '
    r'(?:(?:a|an|your|the|our|this|that|any|another) )?(?:fiber )?(?:crew|splicer|truck|technician|tech|dispatch|repair|job|work|help|service|anyone|anybody)s?\b'
    r'|\bno longer need (?:you|your team) to (?:send|come|go|splice|dispatch|work|handle|do)\b'
    r'|\b(?:crews?|splicers?|techs?|dispatch|work|repairs?) (?:is |are )?no longer (?:needed|required)\b'
    r'|\b(?:disregard|ignore) (?:this|that|the) (?:one|email|message|request)\b'
    r'|\b(?:stand down|stop work|call off (?:the |your )?(?:dispatch|crew|job|work))\b'
    r'|^(?:please )?stop[.!]?$'
    r'|\b(?:cancel|withdraw|disregard|remove|delete) (?:the |this )?(?:\d{7,12}|'+formats.STREET+r')\b'
    r'|(?:^|[.!:,] )(?:(?:please|kindly) )?(?:cancel(?:led|ed)?|withdrawn|disregard)'
    r'(?: this(?: one)?)?(?=[.!,]|$)', re.I)
_FIELD = r'(?:(?:job|site|service|street|project) )?(?:address|location|PID|PRISM(?: ID)?|WO|work order(?: number)?|CRQ(?: number)?)'
_CHANGE = re.compile(
    r'\b(?:correct|update|change|replace|fix) (?:the |this |that )?'+_FIELD+r' (?:to|from|on|for)\b'
    r'|\b(?:wrong|incorrect) '+_FIELD+r'\b'
    r'|\b'+_FIELD+r' (?:is (?:wrong|incorrect)|should be|correction|was incorrect)\b'
    r'|\bcorrection[:, -]+(?:use )?(?:the )?'+_FIELD+r'\b'
    r'|\b(?:correct|change|replace) (?:the )?'+_FIELD+r'(?: is|[:#]| \d{1,12}\b)'
    r'|\b(?:correction|corrected address|new address)[: -]+\d{1,6} [a-z]', re.I)
_CITY_PUSH = re.compile(r'(?:please |kindly )?(?:remove|take|pull|drop|delete) (?:the )?'
                        r"([a-z][a-z .'-]{1,32}) "+_PUSH+r'(?: job)? '+_QUEUE+r'[.!]?', re.I)
_IDS = {
    'Portal Project ID': re.compile(r'\b(?:PID|PRISM(?: ID)?)[: #=-]*(\d{7,12})\b', re.I),
    'Portal Work Order': re.compile(r'\b(?:WO|work order(?: number)?)[: #=-]*(\d{6,12})\b', re.I),
    'Portal CRQ ID': re.compile(r'\b(CRQ\d{6,15})\b', re.I),
}


class OfficeInstruction(ValueError):
    """An optional candidate is a hint for an office reviewer, never a write target."""
    def __init__(self, kind, job_key=''):
        self.job_key = job_key
        self.kind = kind
        hint = (f'Check candidate {job_key} against the current note.' if job_key
                else 'No unique target verified. Confirm the intended job with the sender.')
        super().__init__(f'Graycliff {kind} request. {hint} The subject may name a different job. '
                         'No job changed or dispatched. Do not create a new job from this instruction.')


def _instruction(message):
    if (not assignments.trusted(message) or not assignments.job_mailbox(message) or message.get('isDraft')
            or _AUTOMATIC.match(str(message.get('subject') or '').strip())):
        return '', ''
    raw = str((message.get('body') or {}).get('content') or '')
    top = re.split(r'(?i)<div\b[^>]*\bid=["\x27]?(?:x_)?divRplyFwdMsg\b|'
                   r'<div\b[^>]*\bclass=["\x27](?:yahoo_quoted|moz-cite-prefix)\b',raw,maxsplit=1)[0]
    direct = assignments.cover_note(dict(message,body={'content':top}))
    note = ' '.join(direct.split()).replace('\u2019', "'")
    note = re.sub(r"\b(?:do not|don't|never|no need to) (?:please )?"
                  r'(?:cancel|withdraw|disregard|ignore|stand down|stop work|call off|remove|pull|take|delete|drop|change|replace|update)\b',
                  'keep', note, flags=re.I)
    if _CANCEL.search(note):
        return 'cancellation or removal', note
    if _CHANGE.search(note):
        return 'job correction', note
    return '', ''


def is_instruction(message):
    """Allow only current, trusted instructions through the normal reply alert filter."""
    return bool(_instruction(message)[0])


def _candidate(store, note):
    """Ignore subject, attachments and thread. Require two current, matching facts."""
    import operations_intake as op
    push = _CITY_PUSH.fullmatch(note)
    ids = {field:{s.upper() for s in pattern.findall(note)} for field,pattern in _IDS.items()}
    seen = {field:next(iter(values)) for field,values in ids.items() if values}
    streets = {op.normalized_address(m[0]) for m in re.finditer(r'\b'+formats.STREET+r'\b', note, re.I)}
    if (any(len(v)>1 for v in ids.values()) or len(streets)>1
            or re.search(r'\b(?:both|except|instead|but|other|another|multiple|not|keep|to \d+)\b',note,re.I)
            or (not push and len(seen)+len(streets)<2)):
        return ''
    matches = []
    for market, sid in op.AREA.items():
        sheet = store.get_sheet(sid, force=True)
        for row in sheet['rows']:
            fields = op.vals(sheet, row)
            if (op.closed_job(market, fields) or str(fields.get('Done','')).lower() in ('true','yes','1')
                    or str(fields.get('Status','')).lower() in ('closed','declined')):
                continue
            title = str(fields.get('Task Name') or '')
            if push:
                city = str(fields.get('City') or '').split(',')[0].strip()
                if city.casefold()!=push[1].casefold() or fields.get('Portal Job Type')!='Standard':
                    continue
                # Any other active regular job in town prevents this inference.
                first = str(fields.get('Notes') or '').partition('\n')[0]
                label = title+' '+(first if first.lower().startswith('email intake:') else '')
                if not re.search(r'\b'+_PUSH+r'\b',label,re.I):
                    return ''
            else:
                if any(str(fields.get(k) or '').upper()!=v for k,v in seen.items()):
                    continue
                if streets and streets!={op.normalized_address(m[0]) for m in
                                         re.finditer(r'\b'+formats.STREET+r'\b',title,re.I)}:
                    continue
            matches.append(f"{market.lower()}:{int(row['id'])}")
    return matches[0] if len(matches)==1 else ''


def require_office_review(store, message):
    """Call before planning packets, parsing attachments or matching a reply."""
    kind, note = _instruction(message)
    if not kind:
        return
    try:
        hint = _candidate(store, note)
    except Exception:
        # A partial board read must never turn an instruction into ordinary intake.
        hint = ''
    raise OfficeInstruction(kind, hint)
