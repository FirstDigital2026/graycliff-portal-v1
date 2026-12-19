import operations_intake as op
from test_email_attachments import Store

base={'subject':'PID 9000001 999 Test Road Columbia SC','body':{'content':'Spectrum work order. Address: 999 Test Road, Columbia SC.'}}
assert op.message_item(Store(),base,[])['pid']=='9000001'
for excluded in ['Lumos','SEGRA','Kinetic','SEFH15101','Lewisville']:
    for message in [dict(base,subject=base['subject']+' '+excluded),dict(base,conversationId='known-chain',body={'content':'Spectrum and '+excluded})]:
        try:op.message_item(Store(),message,[])
        except ValueError as exc:assert 'Spectrum scope' in str(exc)
        else:raise AssertionError('Non-Spectrum mail reached an operational job')
try:op.message_item(Store(),dict(base,body={'content':'Graycliff job with no verified customer'}),[])
except ValueError as exc:assert 'scope is not established' in str(exc)
else:raise AssertionError('Unknown new customer accepted')
reply={'subject':'Re: PID 7021433 5033 Erwin Ct','body':{'content':'Follow-up photos'},'conversationId':'known-chain'}
assert op.message_item(Store(),reply,[])['pid']=='7021433'
print('Spectrum-only creation, mixed/out-of-scope rejection, and existing-job replies passed.')

# A synthetic form and stand-in JPEG exercise the image-only path without
# committing customer paperwork or depending on any live integration.
from unittest.mock import patch

form = '\n'.join([
    '                               WORK ORDER',
    'PRISM ID: 9000001                  Work Order #: 3000001',
    'Vendor Name: Graycliff Enterprise   Issued By: Example, Case',
    'Job       Job Address              Site Contact Name     Site Phone',
    'Work Order Details:',
])
image_data = b'x' * 15648
doc = ('NTP.pdf', form)
pdf = {'name': 'NTP.pdf', 'contentBytes': 'fixture'}
graycliff = {'subject': '9000001 999 Test Road', 'body': {'content': 'Regards'},
             'from': {'emailAddress': {'address': 'coordinator@graycliffent.com'}}}

class Logo(dict):
    def get_object(self):
        return self
    def get_data(self):
        return image_data

class Page(dict):
    def __init__(self):
        super().__init__({'/Resources': {'/XObject': {'/Logo': Logo({
            '/Subtype': '/Image', '/Filter': '/DCTDecode', '/Width': 360, '/Height': 80})}}})
    def extract_text(self, **kwargs):
        return form
    def get_contents(self):
        return type('Contents', (), {'operations': [(['/Logo'], b'Do')]})()

with patch.object(op.graph, '_candidate_document_texts', return_value=[doc]), \
     patch.object(op.graph, 'attachment_bytes', return_value=('NTP.pdf', 'application/pdf', b'%PDF-fixture')), \
     patch.object(op, 'PdfReader', return_value=type('Pdf', (), {'pages': [Page()]})()), \
     patch.object(op, 'SPECTRUM_WORK_ORDER_LOGO', op.hashlib.sha256(image_data).hexdigest()):
    assert op.spectrum_scope(graycliff, [pdf])
    assert op.spectrum_scope(dict(graycliff, subject='9000001 999 Test Road Push Light'), [pdf])
    assert not op.spectrum_scope(graycliff, [])
    assert not op.spectrum_scope(dict(graycliff, subject='9000002 999 Test Road'), [pdf])
    assert not op.spectrum_scope(dict(graycliff, **{'from': {'emailAddress': {'address': 'attacker@example.com'}}}), [pdf])
    with patch.object(op, 'SPECTRUM_WORK_ORDER_LOGO', 'different'):
        assert not op.spectrum_scope(graycliff, [pdf])
    with patch.object(op.graph, '_candidate_document_texts', return_value=[doc, ('other.pdf', form.replace('3000001', '3000002'))]):
        assert not op.spectrum_scope(graycliff, [pdf])
    for client in ('Lumos', 'Kinetic', 'SEGRA'):
        try:
            op.spectrum_scope(dict(graycliff, body={'content': client}), [pdf])
        except ValueError as exc:
            assert 'Outside or mixed Spectrum scope' in str(exc)
        else:
            raise AssertionError('A known logo must not override an out-of-scope client.')

# A manually returned scope hold is found in Inbox only. Other held messages,
# and the generic retry allowlist, are unaffected.
keys = ['scope-hold', 'unrelated-hold', 'new-message']
columns = [{'id': i, 'title': t} for i, t in enumerate(('Message Key', 'State', 'Detail'), 1)]
ledger = {'columns': columns, 'rows': [
    {'cells': [{'columnId': i, 'value': value} for i,value in enumerate(values, 1)]}
    for values in (
        (keys[0], 'Needs review', op.SPECTRUM_SCOPE_HOLD),
        (keys[1], 'Needs review', 'Unexpected attachment.'),
        (keys[2], 'Received', 'Processing email and documents.'),
    )
]}
assert op.spectrum_scope_recovery_keys(ledger) == {'scope-hold'}
print('Image-only Spectrum template, scope exclusions, and manual recovery selection passed.')

assert op.graph._market_for('Winnsboro', '999 Test Road') == 'Columbia'
assert op.graph._market_for('Salley', '999 Test Road') == 'Columbia'
with patch.object(op, 'save_message', return_value='columbia:1') as save:
    op.save_intake_delivery(None, 'fixture-db', 'token', {}, {}, [], 'scope-hold', {}, True)
    assert save.call_args.kwargs == {'retry_db': 'fixture-db'}
    op.save_intake_delivery(None, 'fixture-db', 'token', {}, {}, [], 'new-message', {}, False)
    assert save.call_args.kwargs == {'db': 'fixture-db'}
print('Columbia city mapping and quiet receipt recovery passed.')
