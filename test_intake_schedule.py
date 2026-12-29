"""Synthetic invitations exercise lookup, scheduling, readback and replay without network I/O."""
import json
import unittest

import intake_readback
import intake_replay
import operations_intake as op
from intake_guards import GuardReview
from test_calendar_window import appointment

BOARD=op.AREA['Columbia']
PID='7999800'
CRQ='CRQ009999999001'
REASON='The CRQ work window has not been scheduled.'
WAIT='Graycliff to provide the assigned CRQ number and confirm the work window.'


def planning(date='',shift='Night'):
    event={'before':{'planned':date,'shift':shift},'after':{'Portal Planned Date':'',
           'Portal Office Due Date':'','Portal Work Shift':shift}}
    return 'Office planning edit | example | 2026-12-01T00:00:00Z\n'+json.dumps(event)


def setup(project=False,**changes):
    store=intake_replay.SimulatedBoards()
    sheet=store.get_sheet(BOARD)
    job={'Task Name':PID+' · '+('Example Rd' if project else '25 Example Rd'),'City':'Columbia',
         'Portal Project ID':PID,'Portal Job Type':'Project' if project else 'CRQ','Notes':'Original scope',
         'Portal Intake Key':'d'*64,'Portal Email Updated At':'2026-12-01T00:00:00Z',
         'Portal Planning Audit':planning(shift='Day' if project else 'Night')}
    if project:
        job.update({'Due Date':'crq','Portal Work Shift':'Day'})
    else:
        job.update({'Status':'On hold','Portal Hold Reason':REASON,'Portal Hold Waiting':WAIT,
                    'Portal Field Audit':'Earlier audit','Portal Printed Identifiers':json.dumps({'pid':PID})})
    job.update(changes)
    for name in job:
        if name not in intake_replay.COLUMNS:
            sheet['columns'].append({'title':name,'id':len(sheet['columns'])+1})
    op.write(store,BOARD,job)
    return store


def run(store,m):
    [(created,market,kind,j,item)]=intake_replay.simulate(dict(m,id='synthetic-invite'),[],store)
    intake_readback.verify(store,BOARD,1,item)
    return created,j,item


class Schedule(unittest.TestCase):
    def test_recurring_project_updates_one_row_only(self):
        m=appointment(True)
        m['body']['content']=m['body']['content'].replace('Columbia, SC','Irmo, SC')
        store=setup(True)
        for attempt in range(2):
            n,j,i=run(store,m)
            self.assertEqual(n,0)
            self.assertEqual(j['City'],'Irmo')
            self.assertEqual(j['Portal Job Type'],'Project')
            self.assertEqual(j['Portal Planned Date'],'2027-01-04')
            self.assertEqual(j['Due Date'],'2027-01-05')
            self.assertEqual(j['Notes'].splitlines()[0],CRQ+' | 2027-01-04, 2027-01-05 | 08:00-17:00 ET')
            self.assertEqual(j['Notes'].count('08:00-17:00 ET'),1)
            self.assertIn('First two cases',j['Notes'])
            self.assertTrue(j['Notes'].endswith('Original scope'))
            self.assertTrue(i['_suppress_dispatch'])
            self.assertFalse(i.get('_office_action'))
            self.assertEqual(len(store.get_sheet(BOARD)['rows']),1)

    def test_midnight_and_schedule_only_hold(self):
        for reason,waiting in [(REASON,WAIT),('A maintenance window has been requested but is not confirmed.',
                'Obtain the approved CRQ and work window before dispatch.')]:
            b=setup(**{'Portal Hold Reason':reason,'Portal Hold Waiting':waiting})
            for attempt in range(2):
                n,j,i=run(b,appointment())
                self.assertEqual((n,j['Status'],j['Portal Work Shift']),(0,'Available','Night'))
                self.assertEqual(j['Portal CRQ ID'],CRQ)
                self.assertEqual(j['Portal Planned Date'],'2027-01-20')
                self.assertEqual(j['Notes'].splitlines()[0],CRQ+' | 2027-01-20 | 00:00-06:00 ET')
                self.assertIn('Earlier audit',j['Portal Field Audit'])
                self.assertEqual(j['Portal Field Audit'].count('Scheduling hold cleared'),1)
                self.assertFalse(any(j.get(k) for k in ('Portal Hold Reason','Portal Hold Waiting',
                                          'Assigned Technician','Portal Claimed By')))
                self.assertTrue(i['_suppress_dispatch'])

    def test_protect_crew_other_holds_later_data_and_cleared_dates(self):
        for col,value in [('Portal Planning Audit',planning('2027-01-12')),('Portal Planning Audit','Manual'),
                          ('Portal Office Due Date','2027-02-09'),('Portal Planned Date','2027-01-11'),
                          ('Portal Hold Reason','Engineering stop'),('Portal Hold Waiting','Await funding'),
                          ('Status','En route'),('Assigned Technician','Example Technician'),
                          ('Portal Email Updated At','2026-12-22T19:55:00Z'),
                          ('Portal Last Field Update','2026-12-22T19:55:00Z')]:
            with self.subTest(col=col):
                n,j,i=run(setup(**{col:value}),appointment())
                self.assertEqual(n,0)
                self.assertEqual(j[col],value)
                self.assertEqual(j['Status'],value if col=='Status' else 'On hold')
                self.assertEqual(j['Notes'],'Original scope')
                self.assertTrue(i.get('_office_action'))
                self.assertTrue(i['_suppress_dispatch'])
                self.assertFalse(j.get('Portal CRQ ID'))

    def test_competing_identity_or_site_stops_before_write(self):
        for col,value in [('City','Newberry'),('Task Name',PID+' · 27 Example Rd'),
                          ('Portal Printed Identifiers','{"pid":"7999812"}'),
                          ('Portal CRQ ID','CRQ009999999002'),('Portal Job Type','Standard')]:
            with self.subTest(col=col),self.assertRaises(GuardReview):
                run(setup(**{col:value}),appointment())

    def test_no_silent_switch_between_parse_and_persist(self):
        m=appointment()
        b=setup()
        item=op.message_item(b,m,[])
        b.get_sheet(BOARD)['rows'][0]['id']=2
        with self.assertRaises(GuardReview):
            op.save_job_row(b,m,item,'f'*64,{'created':0,'updated':0},None)

    def test_new_confirmed_assignment_then_replay(self):
        for repeating in (True,False):
            m=appointment(repeating)
            m['body']['content']=m['body']['content'].replace('Work runs','Graycliff will splice the fiber. Work runs')
            store=intake_replay.SimulatedBoards()
            for count in (1,0):
                n,j,i=run(store,m)
                self.assertEqual(n,count)
                self.assertEqual(j['Portal Job Type'],'CRQ')
                self.assertEqual(j['Portal CRQ ID'],CRQ)
                self.assertEqual(j['Due Date'],'2027-01-05' if repeating else '2027-01-20')
                self.assertFalse(j.get('Assigned Technician'))

    def test_other_due_date_is_preserved(self):
        n,j,i=run(setup(True,**{'Due Date':'2027-02-05'}),appointment(True))
        self.assertEqual((j['Due Date'],j['Portal Planned Date']),('2027-02-05','2027-01-04'))

    def test_health_reports_incomplete_verification(self):
        for key in ('unavailableBoards','watchErrors','alertCheckErrors','sourceCheckErrors','directoryUnavailable',
                    'historyUnavailable','directCheckErrors','unreadableHeaders','officeAlertBounces',
                    'officeDeliveryIssues','receiptCheckDeferred','intakeCheckErrors','sourceScanDeferred','failed'):
            self.assertTrue(op.incomplete_poll({key:1}),key)
        self.assertFalse(op.incomplete_poll({'failed':0,'officeAlertsPending':1,'watchResumed':1}))
