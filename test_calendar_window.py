"""Synthetic calendar evidence, with no live calendar or mailbox access."""
from copy import deepcopy
import html
import unittest

from intake_calendar_window import extract
from test_assignment_evidence import mail


def appointment(repeat=False):
    task='Splice Case Audit' if repeat else 'Fiber Splicing'
    site='7300 Block of Example Rd' if repeat else '25 Example Rd'
    subject=f'{task} for PID 7999800 / {site} - First two cases (Graycliff) (CRQ009999999001)'
    when=('Occurs every day from 8:00 AM to 5:00 PM effective 1/4/2027 until 1/5/2027. '
          'There are 2 more occurrences.' if repeat else 'Wednesday, January 20, 2027 12:00 AM-6:00 AM.')
    detail=('8:00 AM to 5:00 PM on Monday, Jan 4 and Tuesday, Jan 5.' if repeat
            else '12:00 AM to 6:00 AM on Wednesday, Jan 20.')
    msg=mail('Fw: [EXTERNAL] '+subject,
             'Get Outlook for iOS\nFrom: Planner <dispatch@spectrum.com>\n'
             'Sent: Wednesday, December 16, 2026 8:30 AM\nTo: operator@graycliffent.com\n'
             f'Subject: [EXTERNAL] {subject}\nWhen: {when}\nWhere: {site}, Columbia, SC 29201\n\n'
             f'Work runs {detail}\nCRQ009999999001')
    msg['sender']=msg['from']
    msg['from']={'emailAddress':{'address':'dispatch@spectrum.com'}}
    return msg


def replace(msg,old,new):
    raw=msg['body']['content']
    assert old in raw
    return dict(msg,body={'content':raw.replace(old,new,1)})


class Appointment(unittest.TestCase):
    def test_day_and_night_evidence(self):
        for repeat in (False,True):
            m=appointment(repeat)
            before=deepcopy(m)
            self.assertEqual(extract(m),dict(
                pid='7999800',crq_id='CRQ009999999001',
                address='7300 Block of Example Rd' if repeat else '25 Example Rd',
                city='Columbia',state='SC',dates=['2027-01-04','2027-01-05'] if repeat else ['2027-01-20'],
                start='08:00' if repeat else '00:00',end='17:00' if repeat else '06:00',
                shift='Day' if repeat else 'Night'))
            self.assertEqual(m,before)

    def test_outlook_renderings_preserve_calendar_and_quoted_addresses(self):
        for repeat in (False,True):
            m=appointment(repeat)
            expected=extract(m)
            raw=m['body']['content']
            markdown=raw.replace('Outlook for iOS','[Outlook for iOS](https://example.invalid/app)')
            for field in ('From','Sent','To','Subject','When','Where'):
                markdown=markdown.replace(field+':','**'+field+':**')
            markdown=markdown.replace('First two','First\ntwo').replace('more occurrences','more\noccurrences')
            for value in (markdown,html.escape(raw).replace('\n','<br>'),
                          '<div>'+html.escape(raw).replace('\n','</div><div>')+'</div>'):
                self.assertEqual(extract(dict(m,body={'content':value})),expected)

    def test_explicit_local_single_clock_without_duplicate_work_line(self):
        m=appointment()
        raw=m['body']['content'].split('Work runs')[0]
        raw=raw.replace('6:00 AM.','6:00 AM (UTC-05:00) Eastern Time\n(US & Canada).')
        raw=raw.replace('Columbia, SC 29201','Columbia, South Carolina 29201, United\nStates')
        m.pop('sender')
        self.assertEqual(extract(dict(m,body={'content':raw}))['start'],'00:00')
        self.assertEqual(extract(dict(m,body={'content':raw},**{'from':appointment()['sender']}))['state'],'SC')

    def test_conflicts_do_not_authorize_a_change(self):
        m=appointment()
        for old,new in [('Where: 25','Where: 26'),('PID 7999800','PID 7999801'),
                        ('CRQ009999999001','CRQ009999999002'),('Jan 20','Jan 21'),('Jan 20','Jan 20 and Jan 21'),
                        ('Work runs 12:00','Work runs 1:00'),('Wednesday, January','Thursday, January'),
                        ('Get Outlook for iOS','Please disregard this.'),('Work runs','On hold. Work runs'),
                        ('Get Outlook for iOS','Please stop work.'),('Get Outlook for iOS','Use 1/22 instead.'),
                        ('Get Outlook for iOS','Do not start yet.'),('Work runs','Job site: 55 Other Rd\nWork runs'),
                        ('Get Outlook','This is tentative. Get Outlook'),('From:','From: different@untrusted.invalid\nFrom:'),
                        ('Where:','When: another appointment\nWhere:'),('6:00 AM.','6:00 AM Pacific.'),
                        ('dispatch@spectrum.com','dispatch@spectrum.com.invalid')]:
            with self.subTest(change=new),self.assertRaisesRegex(ValueError,'Verify the original CRQ'):
                extract(replace(m,old,new))

    def test_invalid_daily_windows_and_contradictory_days(self):
        m=appointment(True)
        for old,new in [('2 more','4 more'),('until 1/5/2027','until 1/2/2027'),
                        ('1/4/2027','2/30/2027'),('Tuesday, Jan 5','Tuesday, Jan 6'),
                        ('Monday, Jan 4','Sunday, Jan 4'),(' and Tuesday, Jan 5',''),
                        ('5:00 PM effective','4:00 PM effective'),('every day','every week')]:
            with self.subTest(change=new),self.assertRaises(ValueError):
                extract(replace(m,old,new))

    def test_untrusted_or_expired_evidence_rejected(self):
        m=appointment()
        bad={'emailAddress':{'address':'random@example.invalid'}}
        for changes in ({'sender':bad},{'from':bad},{'toRecipients':[]},{'isDraft':True},
                        {'receivedDateTime':'2027-01-21T00:00:00Z'},{'_intake_at':'2027-01-20T11:00:00Z'}):
            with self.subTest(fields=list(changes)),self.assertRaises(ValueError):
                extract({**m,**changes})

    def test_dst_ambiguity_and_overnight_shift(self):
        m=appointment()
        raw=m['body']['content'].split('Work runs')[0]
        for when in ('Sunday, March 14, 2027 2:30 AM-4:00 AM','Sunday, November 7, 2027 1:30 AM-3:00 AM'):
            with self.assertRaises(ValueError):
                extract(dict(m,body={'content':raw.replace('Wednesday, January 20, 2027 12:00 AM-6:00 AM',when)}))
        overnight=extract(dict(m,body={'content':raw.replace('12:00 AM-6:00 AM','11:30 PM-3:00 AM')}))
        self.assertEqual((overnight['dates'],overnight['shift'],overnight['end']),(['2027-01-20'],'Night','03:00'))

    def test_unrelated_letters_and_legacy_road_only_stay_out(self):
        m=appointment()
        for old,new in [('Fw:','Re:'),('PID 7999800','Other'),('25 Example Rd','Example Rd'),
                        ('CRQ009999999001','No change ticket')]:
            self.assertIsNone(extract(dict(m,subject=m['subject'].replace(old,new))))
        self.assertIsNone(extract(dict(m,body={'content':'Please check the new drawing.'})))
