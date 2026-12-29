"""Offline job packet, current-instruction and cross-thread update checks."""
import unittest
from unittest.mock import Mock, patch
from email import policy
from email.parser import BytesParser
import operations_intake as op
import intake_assignment as assignments


def mail(subject, text):
    return {'from':{'emailAddress':{'address':'operator@graycliffent.com'}},
            'toRecipients':[{'emailAddress':{'address':'graycliffjobs@firstdigitalsc.com'}}],
            'receivedDateTime':'2026-12-20T16:00:00Z','subject':subject,'body':{'content':text}}


def order(city='Aiken', address='110 Fictional Rd'):
    title = 'Job'.ljust(34)+'Job Address'.ljust(39)+'Site Contact Name'
    return [('NTP.pdf', '\n'.join([
        '               WORK ORDER', 'PRISM ID: 7999800    Work Order #: 3999901',
        'Vendor Name: Graycliff Enterprise       Issued By: Example',
        'Est. Completion: 01/02/2027', title, 'NAME'.ljust(34)+address.ljust(39)+'NAME',
        ' '*34+city+', SC 29803','Work Order Details:','Push Light']))]


class Assignments(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.get_sheet.return_value = {'rows':[],'columns':[]}

    def recognize(self, msg, docs=(), **options):
        with patch.object(op.graph,'_candidate_document_texts',return_value=docs):
            return op.message_item(self.store,msg,[],**options)

    def test_issued_order_overrides_wrong_subject_on_same_site(self):
        msg = mail('Re: 7999820 110 Fictional Rd Aiken Push Light','This one is due 1.2.27\nRespectfully')
        item = self.recognize(msg,order())
        self.assertEqual((item['pid'],item['wo'],item['address'],item['city'],item['market']),
                         ('7999800','3999901','110 Fictional Rd','Aiken','Columbia'))
        self.assertEqual(item['printed_identifiers']['pid'],'7999800')
        self.assertEqual(item['email_deadline']['date'],'2027-01-02')
        self.assertEqual(item['ntp_due'],'2027-01-02')
        self.assertEqual(op.internal_due(item['ntp_due']),'2027-01-01')
        with self.assertRaisesRegex(ValueError,'conflicts'):
            self.recognize(msg,order('Aiken','999 Other Rd'))
        with self.assertRaisesRegex(ValueError,'conflicts'):
            self.recognize(msg,order('Florence'))
        with self.assertRaises(ValueError):
            self.recognize(dict(msg,toRecipients=[]),order())

    def test_short_directional_town_only_from_form_not_street(self):
        msg=mail('7999800 110 Fictional Rd Push Light','This has a due date of 1.2.27')
        docs=op.graph.DocumentTexts()
        docs.extend(order('North'))
        docs.unavailable=1
        item=self.recognize(msg,docs)
        self.assertEqual((item['market'],item['city']),('Columbia','North'))
        self.assertEqual(item['email_deadline']['date'],'2027-01-02')
        self.assertEqual(self.recognize(mail('7999800 50 North St','Attached'),order('Florence','50 North St'))['market'],'Florence')
        self.assertEqual(self.recognize(msg,order('Ninety Six'))['market'],'Columbia')

    def test_before_and_after_agree_on_different_pid(self):
        msg = mail('7999820 110 Fictional Rd Aiken Push Light','Respectfully')
        docs = [('7999800_BEFORE_FIBER.pdf','Span'),('7999800_AFTER_FIBER.pdf','Span')]
        with patch.object(op.graph,'_candidate_document_texts',return_value=docs):
            item = op.message_item(self.store,msg,[{'name':name} for name,_ in docs])
        self.assertEqual((item['pid'],item['city'],item['market']),('7999800','Aiken','Columbia'))
        self.assertEqual(item['printed_identifiers']['pid'],'7999800')
        self.assertFalse(assignments.paired_design(msg,[{'name':docs[0][0]}],docs,'110 Fictional Rd'))
        mixed = [docs[0],('7999801_AFTER_FIBER.pdf','Span')]
        with self.assertRaisesRegex(ValueError,'different projects'):
            assignments.paired_design(msg,[{'name':name} for name,_ in mixed],mixed,'110 Fictional Rd')

    def test_generic_direct_dispatch_and_forward(self):
        for request in ('Please dispatch a splicer to 50 Example Road, Florence, SC 29501.',
                        'Please fix this MST.\nJob address: 50 Example Road, Florence, SC 29501.'):
            msg = mail('Work for today',request+'\nPID 7999821\nRespectfully\n170 Office Road, Columbia, SC')
            item=self.recognize(msg)
            self.assertEqual((item['type'],item['market'],item['pid']),('Standard','Florence','7999821'))
            fw = mail('FW: Another request','From: dispatch@spectrum.com\nTo: operator@graycliffent.com\nSubject: Assistance\n'+request+' Customer offline.')
            item=self.recognize(fw)
            self.assertEqual((item['market'],item['type']),('Florence','Outage'))

    def test_nonassignments_conflicts_and_ineligible_senders(self):
        msg=mail('Another repair', 'Please fix this MST. 50 Example Rd, Florence, SC 29501.\nPID 7999821')
        for changed in [dict(msg,subject='RE: Another repair'),dict(msg,toRecipients=[]),
                        dict(msg,sender={'emailAddress':{'address':'another@example.invalid'}}),
                        dict(msg,subject='FYI'),dict(msg,subject='Stand down')]:
            with self.assertRaises(ValueError):
                self.recognize(changed)
        for tail in ('\n55 Second St, Florence, SC', '\nPID 7999822','\nSEGRA','\nCancel this job.'):
            with self.assertRaises(ValueError):
                self.recognize(mail('Work',msg['body']['content']+tail))

    def test_scheduled_intersection_and_matching_earlier_source(self):
        subject='FW: [EXTERNAL] Sample at Testing Rd CRQ005000999999 for 1/5/27'
        text=('Respectfully\n123 Signature Dr, Other, SC\nFrom: Supervisor <lead@spectrum.com>\n'
              'To: dispatch@graycliffent.com\nSubject: Sample at Testing Rd CRQ005000999999\n'
              'This is your CRQ for splicing. CRQ005000999999\nScheduled:\nFrom 1/5/2027 12:00:00 AM\n'
              'Till 1/5/2027 6:00:00 AM\nSurvey Info\nPRISM ID: 7999888\n'
              'Business/Company Name: FR- Sample Dr at Testing Rd Realignments Calhoun County')
        msg=mail(subject,text)
        item=self.recognize(msg,[('CRQChangePrint.pdf','CRQ005000999999 Gaston, SC 29053')],allow_body_dispatch=False)
        self.assertEqual((item['pid'],item['crq_id'],item['market'],item['address'],item['city']),
                         ('7999888','CRQ005000999999','Columbia','Sample Dr & Testing Rd','Gaston'))
        self.assertEqual((item['type'],item['planned_date'],item['work_shift']),('CRQ','2027-01-05','Night'))
        self.assertEqual(self.recognize(msg)['city'],'Calhoun County')
        self.assertFalse(assignments.scheduled_cutover(mail(subject,text+' Cancelled'),[]))
        self.assertFalse(assignments.scheduled_cutover(mail(subject.replace('999999','999998'),text),[]))
        earlier=mail('7999888 Sample Dr CRQ cut over','Spectrum. Tentative 1/4/27.')
        old=self.recognize(earlier,[('Print.pdf','Sample Drive')],allow_body_dispatch=False)
        self.assertEqual(old['pid'],item['pid'])
        with self.assertRaisesRegex(ValueError,'location is missing'):
            op.save_job_row(self.store,earlier,old,'key',{},None)
        target = ('Columbia',op.AREA['Columbia'],{'id':123},
                  {'Portal Project ID':'7999888','Portal Job Type':'CRQ','Task Name':'7999888 · Sample Dr & Testing Rd'})
        with patch.object(op,'locate',return_value=target), patch.object(op,'write') as write, patch.object(op,'ensure_columns'):
            op.save_job_row(self.store,earlier,old,'key',{'updated':0},None)
            self.assertNotIn('Portal Planned Date',write.call_args.args[2])
            self.assertEqual(write.call_args.args[3],123)


if __name__=='__main__':
    unittest.main()
