"""Synthetic constructed repair referrals. No live mail or boards."""
from html import escape
import re
import unittest
from unittest.mock import patch

import intake_ote as ote
import intake_replay as replay
import operations_intake as op
from test_assignment_evidence import mail, order


SUBJECT = 'Fiber repair request'
LOCATION = '71 Example Store Ln'
DISPATCH = 'Please dispatch a fiber splicer to repair the fiber terminal at '+LOCATION+', Camden, SC.'
FAULT = 'The field crew found a broken OTE. Please deploy a technician.'
REPORT = LOCATION.replace('Ln','Lane')+'\nThe tap port is broken.'
FILES = [{'name':'Drawing.pdf'}]
DOCS = [('Drawing.pdf','FT8 EXAMPLE-0001 FTTX_CO_MODEL_OTE4\nFA1 2Z98E')]


def packet(request=DISPATCH, fault=FAULT, report=REPORT, cover='', html=False):
    def block(address, day, title, body):
        return ('\nFrom: Test <'+address+'>\nSent: '+day+' 08:39\nTo: Operator <operator@graycliffent.com>'
                '\nSubject: '+title+'\n\n'+body+'\n')
    text = (cover + block('office@spectrum.com','Sunday, 20 December 2026','FW: '+SUBJECT,request)
            + block('lead@charter.com','December 20, 2026','RE: '+SUBJECT,fault)
            + block('field@spectrum.com','December 19, 2026',SUBJECT,report))
    if html:
        text = ''.join('<div>'+escape(line)+'</div>' for line in text.splitlines())
    m = mail('FW: [EXTERNAL] '+SUBJECT,text)
    m['body']['contentType'] = 'html' if html else 'text'
    return dict(m,id='test',conversationId='repair')


def confirmed(m, files=FILES, docs=DOCS):
    body = m['body']['content']
    if m['body'].get('contentType')=='html':
        body = op.graph._plain_text(re.sub(r'</div>','\n',body))
    segments = re.split(r'(?im)^[ \t]*From:[ \t]*',body)
    return ote.confirmed_terminal_fault(m,segments,LOCATION,'Camden',files,docs)


class CorroboratedRepair(unittest.TestCase):
    def test_damage_packet_makes_one_outage_and_does_not_copy_matrix_ids(self):
        for html in (False,True):
            b=replay.SimulatedBoards()
            msg=packet(html=html)
            with patch.object(op.graph,'_candidate_document_texts',return_value=DOCS):
                for expected in (1,0):
                    made,area,kind,fields,part = replay.simulate(msg,FILES,b)[0]
                    self.assertEqual((made,area,kind),(expected,'Columbia','Outage'))
                    self.assertEqual((part['address'],part['city']),(LOCATION,'Camden'))
                    self.assertFalse(part['pid'] or part['wo'])
                    self.assertFalse(fields.get('Portal CRQ ID'))
                    self.assertTrue(fields.get('Portal Incident ID'))

    def test_missing_corroboration_leaves_an_ordinary_repair_alone(self):
        for msg in [packet(fault='A customer needs additional ports.'),
                    packet(report=LOCATION), packet(fault='Damaged MST.'),
                    packet(report='A damaged tap port was discovered.')]:
            self.assertFalse(confirmed(msg))
            self.assertEqual(op.body_dispatch(msg,FILES,DOCS)['type'],'Standard')
        self.assertFalse(confirmed(packet(),files=[]))
        self.assertFalse(confirmed(packet(),docs=[]))
        self.assertFalse(confirmed(packet(),docs=DOCS+order()))
        self.assertFalse(confirmed(packet(),docs=DOCS+[('Map.pdf','Job Address: 72 Example Store Ln, Camden SC')]))
        self.assertFalse(confirmed(packet(),files=[dict(FILES[0],isInline=True)]))

    def test_older_untrusted_or_different_referrals_cannot_trigger_emergency(self):
        self.assertTrue(confirmed(packet()))
        for before,after in [('December 19','October 19'),('December 19','December 21'),
                             ('lead@charter.com','field@spectrum.com'),('field@spectrum.com','field@spectrum.com.invalid'),
                             ('RE: '+SUBJECT,'RE: Previous work'),('Sent:', 'Unknown:')]:
            msg=packet()
            msg['body']['content']=msg['body']['content'].replace(before,after)
            self.assertFalse(confirmed(msg))
        for msg in [dict(packet(),toRecipients=[]),dict(packet(),subject='RE: '+SUBJECT),
                    dict(packet(),sender={'emailAddress':{'address':'third@example.invalid'}}),
                    packet(report=REPORT.replace('71','72')),packet(fault=FAULT+'\n72 Other Rd'),
                    packet(report=REPORT+'\n72 Other Rd')]:
            self.assertFalse(confirmed(msg))

    def test_service_recovery_and_holds_win(self):
        for caution in ('Hold off.','Service restored.','Already repaired.','Pending approval.',
                        'Stand down.','CRQ requested.','Not an emergency.','FYI only.','Duplicate.',
                        'This is scheduled.','No damage.','Regular work.'):
            for msg in [packet(cover=caution),packet(request=DISPATCH+' '+caution),
                        packet(fault=FAULT+' '+caution),packet(report=REPORT+' '+caution)]:
                with self.subTest(caution=caution):
                    self.assertFalse(confirmed(msg))


if __name__=='__main__':
    unittest.main()
