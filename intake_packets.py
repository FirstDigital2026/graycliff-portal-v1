"""Separate verified work orders without guessing which job owns a file."""
import base64
import hashlib
import re
from pathlib import PurePosixPath

import graph_import as graph
import intake_formats as formats
import operations_intake as intake


HOLD = 'Multiple work orders are attached. '
SUPPORT = re.compile(r'\b(?:schematic(?: fiber)?|splice matrix|diagram|photographs?|photos?|pictures?)\b', re.I)


def _require(condition, detail):
    if not condition:
        raise ValueError(HOLD + detail)


def _name(filename):
    return PurePosixPath(filename.replace('\\', '/')).name.casefold()


def _group_files(attachments, documents, orders):
    """Keep each archive intact. Never give a technician a sibling job's ZIP."""
    index = {}
    for name, text in documents:
        index.setdefault(_name(name), []).append((name, text))
    # Separate WO archives often each contain "NTP.pdf". Recheck the actual
    # bytes for these collisions rather than guessing by Graph traversal order.
    repeated = {name for name, docs in index.items() if len(docs) > 1}
    _require(sum(len(index[n]) for n in repeated) <= 8, 'Too many repeated PDF names to verify.')
    grouped = {pair: [] for pair in orders}
    unassigned, office_only = [], []
    forms = {}
    node_owners = {}
    for attachment in attachments:
        if attachment.get('isInline') and str(attachment.get('contentType', '')).lower().startswith('image/'):
            continue
        decoded = graph.attachment_bytes(attachment)
        _require(decoded, 'A work file could not be verified.')
        name, mime, data = decoded
        if intake.signature_graphic(name, mime, data):
            continue
        owners, docs, errors = set(), [], []
        def inspect(filename, content_type, raw):
            owners.update(pair for pair in orders if any(
                re.search(r'(?<!\d)' + identifier + r'(?!\d)', filename) for identifier in pair))
            if not (filename.lower().endswith('.pdf') or content_type == 'application/pdf'):
                return
            key = _name(filename)
            candidates = index.get(key)
            if not candidates and filename == name and SUPPORT.search(name.replace('_', ' ')):
                office_only.append(filename)
                return
            _require(candidates, 'A PDF could not be matched to a readable document.')
            if key in repeated:
                fresh = graph._pdf_text(raw, timeout=3)
                doc = next((entry for entry in candidates if entry[1] == fresh), None)
                _require(doc, 'A repeated PDF filename could not be verified against the original.')
            else:
                doc = candidates[0]
            candidates.remove(doc)
            if not candidates:
                del index[key]
            docs.append(doc)
            for column, kind in enumerate(('pid', 'wo')):
                for value in intake.evidence.PRINT_FIELDS[kind].findall(doc[1]):
                    matches = {pair for pair in orders if pair[column] == value}
                    _require(matches, 'A document references another order.')
                    owners.update(matches)
            for pair in {m.groups() for m in intake.SPECTRUM_FORM_IDS.finditer(doc[1])}:
                encoded = base64.b64encode(raw).decode()
                _require(pair not in forms or forms[pair][1]['contentBytes'] == encoded,
                         'More than one version of a work order was supplied.')
                forms[pair] = (doc, {'@odata.type': '#microsoft.graph.fileAttachment',
                                     'name': filename, 'contentType': 'application/pdf', 'contentBytes': encoded})
                owners.add(pair)
        inspect(name, mime, data)
        for member in intake.iter_zip_member_files([decoded], errors):
            inspect(*member)
        _require(not errors and len(owners) <= 1, 'A file or ZIP cannot be assigned to just one job.')
        if name in office_only:
            continue
        if not owners:
            unassigned.append((attachment, docs))
            continue
        owner = owners.pop()
        grouped[owner].append((attachment, docs))
        for _, text in docs:
            for node in formats.NODE.findall(text.replace('_', ' ')):
                node_owners.setdefault(node.upper(), set()).add(owner)
    _require(not index and set(forms) == orders, 'A work order could not be matched to its original file.')
    # A loose splice matrix may carry the exact node from a PID-labeled plan.
    # No inference by attachment order or by elimination.
    for attachment, docs in unassigned:
        name = attachment['name'].replace('_', ' ')
        nodes = {node.upper() for node in formats.NODE.findall(name)}
        nodes.update(node.upper() for _, text in docs for node in formats.NODE.findall(text.replace('_', ' ')))
        matches = set().union(*(node_owners.get(node, set()) for node in nodes))
        # Keep an unlinked supporting drawing or photograph with the office
        # original and alert the office. A labeled map remains authoritative.
        if not matches and ((SUPPORT.search(name) and len(docs) == 1
                             and not intake.evidence.MAP_ADDRESS.search(docs[0][1]))
                            or (not docs and attachment.get('contentType', '').lower().startswith('image/'))):
            office_only.append(attachment['name'])
            continue
        _require(len(nodes) == len(matches) == 1 and re.search(r'splice[ _-]*matrix', name, re.I),
                 'A supporting file does not identify a unique job.')
        grouped[matches.pop()].append((attachment, docs))
    return grouped, forms, office_only


def plan_packets(store, message, attachments, documents, *, allow_new):
    """Validate all destinations, scope and existing jobs before the first write."""
    orders = {m.groups() for _, text in documents for m in intake.SPECTRUM_FORM_IDS.finditer(text)}
    if len(orders) < 2:
        return None
    _require(len(orders) == len({pid for pid, _ in orders}) == len({wo for _, wo in orders}),
             'The orders share a PID or work order number.')
    origin, sender = (str(((message.get(field) or {}).get('emailAddress') or {}).get('address') or '')
                      .strip().casefold() for field in ('from', 'sender'))
    subject = str(message.get('subject') or '')
    # Trim signatures before evaluating words like "only" and "billing".
    request, forwarded = intake.assignments.current(message)
    pids, work_orders = {pid for pid, _ in orders}, {wo for _, wo in orders}
    numbers = set(re.findall(r'(?<!\d)(\d{6,12})(?!\d)', subject))
    listed = pids <= numbers or work_orders <= numbers
    instruction = re.split(r'(?im)^\s*(?:thanks\b|thank you\b|regards\b|respectfully\b)', request, maxsplit=1)[0]
    current = subject + '\n' + instruction
    _require(allow_new and re.fullmatch(r'[^@\s]+@graycliffent\.com', origin)
             and (not sender or sender == origin) and not intake.is_reply_subject(subject)
             and intake.assignments.assignment_allowed(subject, instruction+'\n'+forwarded)
             and not intake.BODY_DISPATCH_STOP.search(current)
             and not formats.resolved_incident(instruction, ignore_future_conditions=True)
             and not re.search(r"\b(?:hold|cancel\w*|disregard|do not|don['’]t|invoice|billing|closeout|"
                               r"quote|estimate|FYI|for reference|audit|project work|repaired|only|except|exclude|"
                               r"instead|withdraw\w*|ignore|status|any updates?|pending|not assigned|"
                               r"not (?:a )?new|already (?:sent|assigned)|for comparison|duplicate)\b",
                               current, re.I)
             and intake.category_for_subject(current) == 'Standard'
             and (listed or re.search(r'\b(?:jobs|assignments|orders|NTPs|both|please (?:splice|schedule|complete))\b',
                                      current, re.I)),
             'Confirm these are current, separate regular assignments.')
    _require(not listed or numbers <= pids | work_orders,
             'The subject lists additional possible orders.')
    for kind, allowed in (('pid', pids), ('wo', work_orders)):
        _require(set(intake.evidence.PRINT_FIELDS[kind].findall(current)) <= allowed,
                 'The email refers to a different order.')
    _require(not intake.thread_match(store, message), 'This conversation already belongs to a job.')
    _require(not intake.email_deadlines.completion_deadline(message, request),
             'Confirm the email deadline for each job.')
    # Reject explicit non-Spectrum evidence anywhere in the source. A positive
    # result for the bundle is never enough to validate an individual order.
    intake.spectrum_scope(message, attachments, fillin=False, documents=documents)
    grouped, forms, office_only = _group_files(attachments, documents, orders)
    packets, sites, targets, missing = [], set(), set(), []
    for pid, wo in sorted(orders):
        entries = grouped[(pid, wo)]
        files = [file for file, _ in entries]
        docs = [doc for _, packet_docs in entries for doc in packet_docs]
        form, form_file = forms[(pid, wo)]
        # The original Outlook conversation covers multiple jobs. Future
        # correspondence can link by the individual PID/WO, never this thread.
        child = dict(message, conversationId='', subject=f'PID {pid} WO {wo}',
                     body={'content': ''}, _separate_packet=True)
        _require(intake.spectrum_scope(child, [form_file], fillin=False, documents=[form]),
                 'A work order lacks independent Spectrum evidence.')
        item = intake.parse(child, files, documents=docs)
        _require((item['pid'], item['wo']) == (pid, wo) and item['type'] == 'Standard',
                 'A work order type or identifier conflicts with the packet.')
        if not (item['market'] in intake.AREA and item['address'] and item['city']):
            missing.append(f'PID {pid} WO {wo}')
            continue
        site = intake.normalized_address(item['address'])
        title_site = re.search(r'(?<!\d)'+pid+r'[\s:–—-]+('+formats.STREET+r')(?![a-z])',subject,re.I)
        _require(not title_site or intake.normalized_address(title_site[1]) == site,
                 'The subject lists a different site for this order.')
        if office_only:
            item['_document_followup'] = 'Unmatched files retained in the original email: '+', '.join(office_only)[:250]
        _require(site and site not in sites, 'Work orders share a service address.')
        sites.add(site)
        item['body'] = request
        existing = intake.locate(store, item)
        target = None
        if existing:
            area, sid, row, values = existing
            target = (sid, row['id'])
            _require(target not in targets and area in (item['market'], 'History')
                     and str(values.get('Portal Project ID')) == pid
                     and str(values.get('Portal Work Order')) == wo,
                     'A potential existing job does not match both identifiers.')
            targets.add(target)
        item['_packet_target'] = target
        packets.append((child, item, files))
    _require(packets, 'No work order has a confirmed site and service area.')
    if missing:
        packets[0][1]['_missing_sites'] = missing
    return packets


def save_packets(store, db, token, ledger, message, key, packets, stats, imported):
    """Keep per-job receipts and a parent ledger entry with no arbitrary job link."""
    jobs = []
    deferred = False
    for child, item, files in packets:
        stats.pop('_saved_job_key', None)
        stats.pop('acknowledgment', None)
        identity = f"{key}:{item['pid']}:{item['wo']}"
        child_key = hashlib.sha256(identity.encode()).hexdigest()
        with db() as connection:
            prior = connection.execute('SELECT job_key,state FROM operations_mail WHERE message_key=?',
                                       (child_key,)).fetchone()
            if not prior:
                # Do not blindly reissue a write if Smartsheet times out.
                connection.execute("INSERT INTO operations_mail VALUES (?, '', 'Saving packet')", (child_key,))
        if prior:
            job, state = prior
            _require(state in ('Imported', 'Packet saved') and intake.retained_import(store, child_key, job),
                     'A previous packet save could not be verified. Check the existing job.')
        else:
            job = intake.save_message(store, token, child, item, files, child_key, stats, db=db)
            # A confirmed job and an incomplete ledger are separate outcomes.
            # A retry can finish the ledger without saving a row or sending again.
            state = 'Packet saved'
            with db() as connection:
                connection.execute("UPDATE operations_mail SET job_key=?,state=? WHERE message_key=?",
                                   (job, state, child_key))
        if state == 'Packet saved':
            detail = f"Work order saved separately from the source email {key[:16]}."
            if stats.get('acknowledgment'):
                detail += ' Receipt acknowledgment: ' + stats['acknowledgment'] + '.'
            if not intake.record_intake_state(store, ledger, child_key, stats, State='Imported',
                    Subject=child['subject'], Detail=detail,
                    **{'Job Key': job, 'Received At': message.get('receivedDateTime', '')}):
                deferred = True
                continue
            with db() as connection:
                connection.execute("UPDATE operations_mail SET job_key=?,state='Imported' WHERE message_key=?",
                                   (job, child_key))
        jobs.append(job)
    stats.pop('_saved_job_key', None)
    if deferred:
        # Leave the source in the Inbox for the next poll.
        return
    detail = 'Separate work orders imported: ' + ', '.join(jobs)
    pending = packets[0][1].get('_missing_sites')
    followup = packets[0][1].get('_document_followup')
    if pending:
        detail += '. Still needs a site or area: ' + ', '.join(pending)
    if followup:
        detail += '. ' + followup
    if pending or followup:
        detail = intake.intake_alert_detail(db, token, key, message, detail)
    if pending:
        imported = graph.ensure_mail_folder(token, 'Manual Review')
    with db() as connection:
        connection.execute("INSERT OR REPLACE INTO operations_mail VALUES (?, '', ?)",
                           (key, 'Partial split' if pending else 'Split'))
    if intake.record_intake_state(store, ledger, key, stats, State='Needs review' if pending else 'Imported',
                                  Detail=detail,
                                  **{'Job Key': ''}):
        intake.move_intake_message(token, message['id'], imported, stats)
