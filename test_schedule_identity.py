"""In-memory CRQ changes, explicit units and repeated sites. No network or live data."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import intake_guards as guards
import intake_replay as replay
import operations_intake as op
from test_assignment_evidence import mail


class ScheduleIdentity(unittest.TestCase):
    def setUp(self):
        self.sid=op.AREA['Florence']
        self.title='Re: CRQ005009999901 PID 7999901 42 Synthetic Rd Florence SC'
        self.old={'Task Name':'7999901 · 42 Synthetic Rd','City':'Florence',
                  'Portal Intake Key':'synthetic','Portal Email Threads':'["thread"]',
                  'Portal Project ID':'7999901','Portal Job Type':'CRQ','Portal CRQ ID':'CRQ005009999901',
                  'Portal Email Updated At':'2026-12-20T13:00:00Z','Due Date':'2027-01-15',
                  'Portal Planned Date':'2027-01-15','Portal Work Shift':'Night'}
        self.enterContext(patch.object(op,'assign_on_call',return_value='Synthetic dispatch'))

    def message(self,note,subject=None):
        return dict(mail(subject or self.title,note),id='test-message',conversationId='thread',
                    receivedDateTime='2026-12-29T16:00:00Z')

    def run_case(self,note,subject=None,**overrides):
        board=replay.SimulatedBoards()
        op.write(board,self.sid,{**self.old,**overrides})
        before=deepcopy(board.boards)
        try:
            rows=replay.simulate(self.message(note,subject),[],board)
        except guards.GuardReview:
            self.assertEqual(board.boards,before)
            raise
        self.assertEqual(len(rows),1)
        created,area,kind,row,part=rows[0]
        self.assertEqual((created,area,kind),(0,'Florence','CRQ'))
        self.assertEqual(row['Portal CRQ ID'],self.old['Portal CRQ ID'])
        self.assertEqual(row['Task Name'],overrides.get('Task Name',self.old['Task Name']))
        op.assign_on_call.assert_not_called()
        return row,part

    def confirmed(self,note,date,shift,subject=None,**overrides):
        row,part=self.run_case(note,subject,**overrides)
        self.assertFalse(part.get('_office_action'))
        self.assertEqual((row['Portal Planned Date'],row['Due Date'],row['Portal Work Shift']),
                         (date,date,shift))

    def review(self,note,subject=None,**overrides):
        try:
            row,part=self.run_case(note,subject,**overrides)
        except guards.GuardReview:
            return
        for key in ('Due Date','Portal Planned Date','Portal Work Shift'):
            self.assertEqual(row[key],self.old[key])
        self.assertTrue(part['_suppress_dispatch'])
        self.assertTrue(part['_office_action'])

    def test_from_to_uses_new_appointment_not_old_time(self):
        self.confirmed('The window was rescheduled from 1/15/27 at 10:00 PM to 1/17/27 at 10:00 AM.',
                       '2027-01-17','Day')
        self.confirmed('The window was rescheduled from 1/12/27 at 09:00 AM to 1/17/27 at 10:00 PM.',
                       '2027-01-17','Night')
        self.confirmed('CRQ005009999901 moved from 1/15/27 to 1/17/27 at 8:00 p.m.',
                       '2027-01-17','Night')
        self.review('Rescheduled from 1/15/27 at 09:00 AM to 1/17/27.')

    def test_ranges_keep_first_date(self):
        for window in ('1/6/27 22:00 to 1/7/27 06:00','1/6/27 10:00 p.m. to 1/7/27 6:00 a.m.',
                       '1/6/27 22:00–06:00','1/6/27 00:00 to 06:00','1/6/27 from 10:00 PM - 6:00 AM'):
            with self.subTest(window=window):
                self.confirmed('Window confirmed for '+window+'.','2027-01-06','Night')

    def test_clock_and_date_convert_to_eastern(self):
        for stamp,date,shift in [
            ('8:00 p.m.','2027-01-07','Night'), ('5:00 p.m.','2027-01-07','Day'),
            ('12:00 a.m.','2027-01-07','Night'), ('12:00 p.m.','2027-01-07','Day'),
            ('06:30 UTC','2027-01-07','Night'), ('03:30 UTC','2027-01-06','Night'),
            ('13:30 +05:30','2027-01-07','Night'), ('17:30 UTC-06:00','2027-01-07','Night'),
            ('16:00 -0700','2027-01-07','Night'),('01:30 to 04:30 UTC','2027-01-06','Night'),
            ('12:00 EST','2027-01-07','Day'), ('03:30Z','2027-01-06','Night')]:
            with self.subTest(stamp=stamp):
                self.confirmed('Window confirmed for 1/7/27 at '+stamp,date,shift)
        self.confirmed('Window confirmed for 7/7/27 at 10:30 UTC.','2027-07-07','Day')

    def test_choices_uncertainty_and_invalid_clocks_never_replace_the_schedule(self):
        for stamp in ('1/7/27 10:00 AM or 1/9/27 at 11:00 PM','1/7/27 10:00 AM or 8:00 PM',
                      '1/7/27 10:00 AM, 1/9/27 11:00 PM','1/7/27 at 26:00',
                      '1/7/27 at 18:00 PM','1/7/27 at 10:00 UTC+32:00','1/7/27 10:00 MST',
                      '1/7/27 at 10:00 AM if approved','1/7/27 at 10:00 AM to 1/14/27 11:00 AM',
                      '3/14/27 at 2:30 AM','11/7/27 at 1:30 AM','12/29/26 at 13:00 UTC'):
            with self.subTest(stamp=stamp):
                self.review('Window confirmed for '+stamp+'.')

    def test_contradictory_cities_or_streets_block_changes(self):
        for old,new in (('Florence','Columbia'),('Florence','Scranton'),('42 ','420 '),
                        ('Synthetic Rd','Other Rd'),('Synthetic Rd','Synthetic Ave')):
            with self.subTest(new=new):
                self.review('Window confirmed for 1/7/27 at 10:00 AM.',self.title.replace(old,new))
        self.review('Window confirmed for 1/7/27 at 10:00 AM in Columbia SC.')
        self.review('Window confirmed for 1/7/27 at 10:00 AM for 42 Synthetic Rd Unit #B, Florence SC.')
        self.confirmed('Window confirmed for 1/7/27 at 10:00 AM.','2027-01-07','Day',
                       self.title.replace('Rd','Road'),City='Florence, SC 29501')

    def test_units_cannot_be_silently_dropped(self):
        for current,other in [('Apt. A','Apt. B'),('Apartment A','Apartment B'),
                              ('Unit #A','Unit #B'),('#A','#B'),('A','B'),('Unit 5','Unit 50'),
                              ('Suite 12','Ste. 13'),('Bldg A','Lot A'),('1','2')]:
            with self.subTest(current=current,other=other):
                self.review('Confirmed for 1/7/27 at 10:00 AM.',self.title.replace('Rd ',f'Rd {other} '),
                            **{'Task Name':self.old['Task Name']+' '+current})
        for alias in ('Unit A','Unit #A','Apt. A','Apartment A','#A','A'):
            with self.subTest(alias=alias):
                self.confirmed('Confirmed for 1/7/27 at 10:00 AM.','2027-01-07','Day',
                               self.title.replace('Rd ',f'Road {alias} '),
                               **{'Task Name':self.old['Task Name']+' Unit #A'})

    def test_unit_is_retained_on_a_new_outage(self):
        for unit in ('Apartment A','Unit #A','Apt. A'):
            with self.subTest(unit=unit):
                address='42 Synthetic Rd '+unit+' Florence, SC'
                msg=self.message('Spectrum outage. Please send a splicer to '+address+'.','Outage '+address)
                rows=replay.simulate(msg,[])
                self.assertEqual(rows[0][0],1)
                self.assertEqual(rows[0][3]['Task Name'],'42 Synthetic Rd Unit A')
        self.assertTrue(guards.same_unit_site('42 Synthetic Road, Apt. A',{'address':'42 Synthetic Rd Unit A'}))
        self.assertFalse(guards.same_unit_site('42 Synthetic Road, Apt. B',{'address':'42 Synthetic Rd Unit A'}))

    def test_issued_plan_keeps_precedence_and_office_schedule_stays_locked(self):
        item={'address':'42 Synthetic Rd Apartment A','printed_identifiers':{'address':'42 Synthetic Rd Apartment A'}}
        guards.prepare_site(self.message('Work confirmed.',self.title.replace('Rd ','Rd Unit #B ')),item)
        self.assertEqual(item['address'],'42 Synthetic Rd Apartment A')
        self.review('Confirmed for 1/7/27 at 10:00 AM.',**{'Status':'On hold'})


if __name__=='__main__':
    unittest.main()
