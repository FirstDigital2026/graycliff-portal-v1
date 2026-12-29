"""Exercise the shared inbox with separate office instructions. Synthetic only."""
import unittest
from unittest.mock import patch

import intake_alerts
import intake_direct as direct
import intake_direct_updates as updates
import office_attention
import test_direct_updates as fixtures


class DispatchChecks(unittest.TestCase):
    setUp=fixtures.CrossMailbox.setUp
    route=fixtures.CrossMailbox.route
    poll=fixtures.CrossMailbox.poll

    def separate(self,order_topic,order_note,stop_topic,stop_note):
        incoming=dict(self.c.source,subject=order_topic,body={'content':order_note})
        stop=dict(self.stop,conversationId='different-thread',subject=stop_topic,body={'content':stop_note})
        self.route(stop,incoming)
        stats=self.poll()
        self.assertEqual(stats['created'],0)
        self.assertIn('office instruction',self.c.info['Detail'])
        self.phone.assert_not_called()
        self.packet.assert_not_called()

    def test_body_only_stop(self):
        self.separate('Outage INC009999999992 42 Synthetic Rd Florence, SC',
                      'Spectrum outage. Please send a splicer to 42 Synthetic Rd, Florence, SC.',
                      'Update','Do not dispatch. INC009999999992')

    def test_body_only_dispatch_identity(self):
        self.separate('Outage 42 Synthetic Rd Florence, SC',
                      'INC009999999992. Spectrum outage. Please send a splicer to 42 Synthetic Rd, Florence, SC.',
                      'Update INC009999999992','Do not dispatch.')

    def test_document_and_body_keys_work_in_both_directions(self):
        for identity,item in [('PID 7999800',{'pid':'7999800'}),('WO 3765453',{'wo':'3765453'}),
                             ('CRQ009999999991',{'crq_id':'CRQ009999999991'}),
                             ('INC009999999992',{'incident_id':'INC009999999992'})]:
            stop=dict(self.stop,conversationId='external',subject='New instruction',
                      body={'content':'Do not dispatch. '+identity})
            source=dict(self.c.source,subject='Assignment',body={'content':'Please send a splicer.'})
            screened={'owner':self.owner,'pending':[],'blocked':updates.scopes(self.owner,stop,control=True)}
            self.assertTrue(direct.conflict(screened,source,item),identity)
            self.assertTrue(direct.conflict(screened,source,{'_packets':[(source,item,[])]}))
            self.assertFalse(direct.conflict(screened,source,{}))

    def test_quoted_ticket_or_different_ticket_does_not_stop_work(self):
        for note in ('Do not dispatch INC009999999993.',
                     'Do not dispatch.<blockquote>INC009999999992</blockquote>',
                     'Do not dispatch.<br>From: office@example.invalid<br>INC009999999992'):
            control=dict(self.stop,conversationId='elsewhere',subject='New instruction',body={'content':note})
            screening={'owner':self.owner,'pending':[],'blocked':updates.scopes(self.owner,control,control=True)}
            self.assertFalse(direct.conflict(screening,self.c.source,{'incident_id':'INC009999999992'}))


class DeliveryInbox(unittest.TestCase):
    def test_restricted_to_authenticated_recipient(self):
        with patch.object(intake_alerts,'RECIPIENT','unit@example.invalid'),patch(
                'intake_monitor.office_delivery_issues',return_value=[]) as inspect:
            for role,actor in (('tech','unit@example.invalid'),('office',None),('customer','unit@example.invalid'),
                               ('lead','other@example.invalid'),('office','other@example.invalid')):
                with self.assertRaises(PermissionError):
                    office_attention.handle(None,None,dict(action='delivery_issues',role=role,actor=actor))
            inspect.assert_not_called()
            for role in ('office','lead'):
                self.assertEqual(office_attention.handle(None,None,dict(action='delivery_issues',role=role,
                    actor='Unit@example.invalid')),{'issues':[]})
            self.assertEqual(inspect.call_count,2)
