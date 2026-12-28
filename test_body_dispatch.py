import unittest
from unittest.mock import Mock, patch

import operations_intake as intake


def message(body, subject='Fw: [EXTERNAL] FW: Refer to construction',
            sender='supervisor@graycliffent.com', content_type='text'):
    return dict(subject=subject, body=dict(content=body, contentType=content_type),
                **{'from': {'emailAddress': {'address': sender}}})


def forwarded(request, author='dispatch@spectrum.com', recipient='supervisor@graycliffent.com'):
    return (f'Forwarded for intake\nFrom: Dispatch <{author}>\nSent: Sunday 08:39\n'
            f'To: Supervisor <{recipient}>\nSubject: [EXTERNAL] FW: Refer to construction\n\n'
            f'Graycliff,\n\n{request}\n\nThanks.\nFrom: Earlier <earlier@spectrum.com>\n'
            'Subject: Earlier thread\nBystander address: 44 Earlier Rd., Camden, SC.\n')


REQUEST = 'Please send splicer to replace this OTE in 2C17E 10 Sample Store Rd. Camden, SC.'


class BodyDispatchTests(unittest.TestCase):
    def test_current_forward_routed_as_repair(self):
        email = message(forwarded(REQUEST))
        with patch.object(intake, 'thread_match', return_value=None):
            result = intake.message_item(Mock(), email, [])
        self.assertEqual(('10 Sample Store Rd', 'Camden', 'Columbia', 'Standard'),
                         tuple(result[k] for k in ('address', 'city', 'market', 'type')))

    def test_html_forward_and_explicit_outage(self):
        from html import escape
        html = ''.join('<div>'+escape(line)+'</div>' for line in
                       forwarded('Outage. '+REQUEST).splitlines())
        result = intake.parse(message(html, content_type='html'), [])
        self.assertEqual(('Camden', 'Outage'), (result['city'], result['type']))

    def test_direct_from_spectrum(self):
        result = intake.parse(message(REQUEST, 'Repair request', 'dispatch@spectrum.com'), [])
        self.assertEqual('Columbia', result['market'])

    def test_existing_hold_not_released_by_new_rule(self):
        with self.assertRaisesRegex(ValueError, 'no reliable PID'):
            intake.parse(message(forwarded(REQUEST)), [], allow_body_dispatch=False)

    def test_confirmed_bishopville_nodes_only(self):
        for node in ('2C17E', '2H17E'):
            value = intake.parse(message(forwarded(
                REQUEST.replace('2C17E', node).replace('Camden', 'Bishopville'))), [])
            self.assertEqual('Florence', value['market'])
        with self.assertRaisesRegex(ValueError, 'portal area is not mapped'):
            intake.parse(message(forwarded(REQUEST.replace('2C17E', '2A11E').replace('Camden', 'Bishopville'))), [])

    def test_unmapped_town_requires_office_routing(self):
        with self.assertRaisesRegex(ValueError, 'portal area is not mapped'):
            intake.parse(message(forwarded(REQUEST.replace('Camden', 'Unmappedville'))), [])

    def test_reject_stale_or_ambiguous_instructions(self):
        for mail in [
            message(forwarded('For reference only. '+REQUEST)),
            message(forwarded(REQUEST + ' Stand down; the terminal is already replaced.')),
            message(forwarded('See below.') + '\n' + REQUEST),
            message(forwarded(REQUEST+' Alt site is 88 Other Rd., Camden, SC.')),
            message(forwarded('Earlier they asked us to send splicer to replace the OTE at 10 Sample Store Rd. Camden, SC.')),
            message(forwarded(REQUEST, author='elsewhere@example.test')),
            message(forwarded(REQUEST, recipient='elsewhere@example.test')),
            message(forwarded(REQUEST), sender='external@example.test'),
            message(forwarded(REQUEST), subject='Re: Refer to construction'),
            message(forwarded(REQUEST).replace('Forwarded for intake', 'Disregard')),
        ]:
            with self.subTest(mail=mail), self.assertRaisesRegex(ValueError, 'no reliable PID'):
                intake.parse(mail, [])

    def test_conflicting_linked_job_not_reused(self):
        item = intake.parse(message(forwarded(REQUEST)), [])
        with patch.object(intake, 'thread_match', return_value=(
                'Columbia', 1, {'id': 42}, {'Task Name': '55 Wrong Rd', 'City': 'Camden'}
        )), patch.object(intake, 'locate', return_value=None):
            with self.assertRaisesRegex(ValueError, 'site conflicts'):
                intake.save_job_row(Mock(), {}, item, 'a'*64, {}, None)

    def test_existing_scope_guard_remains(self):
        with self.assertRaisesRegex(ValueError, 'Outside or mixed Spectrum scope'):
            intake.message_item(Mock(), message(forwarded(REQUEST+' Lumos is the owner.')), [])

class MorningLightDispatchTests(unittest.TestCase):
    rawhide = '8349000000000001 42 Example Ct, Nichols, SC Node 2B09E'
    oliver = 'No light Low light 2B04E'

    def night_forward(self, subject, dispatch, report, history='', opening='Another one for in the morning'):
        return message(
            f'{opening}\n\nFrom: Coordinator <dispatch@spectrum.com>\n'
            f'Subject: RE: {subject}\n\nAdding Graycliff.\n\n'
            f'From: Lead <lead@spectrum.com>\nSubject: FW: {subject}\n\n{dispatch}\n\n'
            f'From: Technician\n <tech@spectrum.com>\nSubject: {subject}\n\n{report}\n\n{history}',
            subject='Fw: [EXTERNAL] RE: '+subject,
        )

    def oliver_forward(self, history=''):
        return self.night_forward(self.oliver, 'Can you get this one over to the contractors to work.',
                                  'No light/low light\n2B04E\n53 Sample Rd Hamer SC 29547', history)

    def test_morning_assignment_uses_stated_service_site_and_node_map(self):
        email = self.night_forward(self.rawhide, 'Can we get someone there first thing in the morning.',
                                   'Low Light/No Light\nNode 2B09E\n42 Example Ct, Nichols, SC',
                                   opening='They are asking to just get on it in the morning.')
        docs = [('packet.pdf', '2B09E_A\nSplice design')]
        for html in (False, True):
            with self.subTest(html=html):
                if html:
                    from html import escape
                    source = email['body']['content']
                    email['body'] = dict(contentType='html', content=''.join(
                        '<div>'+escape(line)+'</div>' for line in source.splitlines()))
                item = intake.parse(email, [], documents=docs)
                self.assertEqual((item['address'], item['city'], item['market'], item['type']),
                                 ('42 Example Ct', 'Nichols', 'Florence', 'Outage'))
                self.assertEqual(item['pid'], '')
                self.assertTrue(item['_defer_on_call'])

    def test_older_restoration_for_a_different_address_does_not_close_dispatch(self):
        history = (
            'From: Tech <tech@spectrum.com>\nSubject: Re: jobs\n\n'
            '8349000000000002 53 Sample Rd\nUnable to get customer online.\n'
            'Resolution refer to maintenance\n\n'
            'From: Tech <tech@spectrum.com>\nSubject: Re: jobs\n\n'
            '8349000000000003 99 Earlier Ct\nRestored dial tone.\n'
        )
        email = self.oliver_forward(history)
        docs = [('packet.pdf', '2B04E_A')]
        item = intake.parse(email, [], documents=docs)
        self.assertEqual((item['address'], item['city'], item['market']), ('53 Sample Rd', 'Hamer', 'Florence'))
        self.assertNotIn('99 Earlier Ct', item['_incident_check_body'])
        self.assertIn('99 Earlier Ct', item['body'])
        with patch.object(intake, 'thread_match', return_value=None), patch.object(intake, 'locate', return_value=None), \
                patch.object(intake, 'ensure_columns'), patch.object(intake, 'write', return_value={'id': 42}) as write:
            store = Mock()
            store.get_sheet.return_value = {'rows': []}
            _, sid, row, _, _ = intake.save_job_row(store, email, item, 'a'*64, {'created':0}, None)
            self.assertEqual((sid, row['id']), (intake.AREA['Florence'], 42))
            write.assert_called_once()
            store.list_sheets.assert_not_called()

    def test_same_site_restoration_and_conflicting_locations_remain_held(self):
        restored = ('From: Tech <tech@spectrum.com>\nSubject: Re: jobs\n\n'
                    '8349000000000002 53 Sample Rd\nService restored.')
        with self.assertRaisesRegex(ValueError, 'includes a resolution'):
            intake.parse(self.oliver_forward(restored), [], documents=[('packet.pdf', '2B04E_A')])
        email = self.night_forward(self.rawhide, 'Can we get someone there first thing in the morning.',
                                   'No light\n999 Other Rd, Nichols, SC')
        with self.assertRaisesRegex(ValueError, 'conflicting service locations'):
            intake.parse(email, [], documents=[('packet.pdf', '2B09E_A')])

    def test_recent_retry_uses_existing_no_acknowledgment_path(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 23, 2, tzinfo=timezone.utc)
        email = self.oliver_forward()
        hold = {'State':'Needs review', 'Detail':intake.LIGHT_RESOLUTION_HOLD,
                'Subject':email['subject'], 'Received At':'2026-12-23T01:15:00Z'}
        self.assertTrue(intake.morning_light_retry(hold, now))
        self.assertFalse(intake.morning_light_retry(dict(hold, **{'Job Key':'florence:42'}), now))
        self.assertFalse(intake.morning_light_retry(dict(hold, **{'Received At':'2026-12-21T01:00:00Z'}), now))
        item = intake.parse(email, [], documents=[('packet.pdf','2B04E_A')], allow_body_dispatch=False,
                            morning_light_retry_detail=hold['Detail'])
        with patch.object(intake, 'save_message', return_value='florence:42') as save:
            db, stats = Mock(), {}
            self.assertEqual(intake.save_intake_delivery(None, db, 'token', email, item, [], 'key', stats, True),
                             'florence:42')
            save.assert_called_once_with(None, 'token', email, item, [], 'key', stats, retry_db=db)
        for invalid in ([], [('packet.pdf','2B09E_A')]):
            with self.subTest(documents=invalid), self.assertRaisesRegex(ValueError, 'includes a resolution'):
                intake.parse(email, [], documents=invalid, allow_body_dispatch=False,
                             morning_light_retry_detail=hold['Detail'])



    def test_explicitly_linked_morning_hold_retains_source_on_standard_job(self):
        import hashlib
        original = self.oliver_forward()
        original['internetMessageId'] = '<example@graycliffent.com>'
        key = hashlib.sha256(original['internetMessageId'].encode()).hexdigest()
        old = {'Task Name':'53 Sample Rd · 2B04E','City':'Hamer','Portal Job Type':'Standard',
               'Portal Intake Key':key, 'Portal Planned Date':'2026-12-23','Status':'Not Started'}
        def exercise(record):
            with patch.object(intake, 'thread_match', return_value=('Florence',intake.AREA['Florence'],{'id':42},record)), \
                    patch.object(intake, 'spectrum_scope', return_value=True), \
                    patch.object(intake, 'parse', side_effect=ValueError(intake.LIGHT_RESOLUTION_HOLD)):
                return intake.message_item(Mock(),original,[],allow_body_dispatch=False,
                                           morning_light_retry_detail=intake.LIGHT_RESOLUTION_HOLD)
        result = exercise(old)
        self.assertEqual((result['market'], result['address'], result['type']),
                         ('Florence','53 Sample Rd · 2B04E','Standard'))
        for changed in ({'Portal Intake Key':'b'*64}, {'Status':'Complete'}, {'Portal Planned Date':''}, {'Portal Job Type':'Outage'}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError,'includes a resolution'):
                exercise(dict(old,**changed))


    def test_outlook_html_nonbreaking_space_after_morning_handoff(self):
        from html import escape
        for subject, email, node, expected in (
                (self.oliver, self.oliver_forward(), '2B04E', '53 Sample Rd'),
                (self.rawhide, self.night_forward(self.rawhide,
                    'Can we get someone there first thing in the morning.',
                    'No light\n42 Example Ct, Nichols, SC',
                    opening='They are asking to just get on it in the morning.'), '2B09E', '42 Example Ct')):
            with self.subTest(subject=subject):
                lines = email['body']['content'].splitlines()
                html = '<div>'+escape(lines[0])+'&nbsp;</div>'+'\n'+''.join(
                    '<div>'+escape(line)+'</div>' for line in lines[1:])
                email['body'] = dict(contentType='html',content=html)
                result = intake.forwarded_morning_light_dispatch(email, [], [('map.pdf',node+'_A')])
                self.assertIsNotNone(result)
                self.assertEqual((result['address'],result['market']),(expected,'Florence'))
                self.assertTrue(result['_defer_on_call'])


class DownedCableDispatchTests(unittest.TestCase):
    subject = 'Fw: [EXTERNAL] Down cable on Sample Rd Marion'
    request = ('Please send an aerial crew and splicer to 125 SAMPLE RD MARION SC – 29571.\n'
               'Please verify light at the houses OTE before leaving.')

    def email(self, request=None, opening='Forwarded for dispatch', inner=None):
        return message(
            f'{opening}\nFrom: Dispatch <dispatch@spectrum.com>\nSent: Thursday 08:34\n'
            'To: Area Supervisor <supervisor@graycliffent.com>\n'
            f'Subject: {inner or self.subject}\n\nSupervisor,\n{request or self.request}\n'
            'From: Original Reporter <reporter@example.test>\nSubject: Down cable\n'
            'Cut cable reported on Sample Rd. Earlier work at 77 Old Rd, Marion, SC was restored.',
            subject=self.subject,
        )

    def test_fresh_outage_dispatch_routes_to_florence(self):
        email = self.email()
        with patch.object(intake, 'thread_match', return_value=None):
            item = intake.message_item(Mock(), email, [])
        self.assertEqual((item['address'].title(), item['city'], item['market'], item['type']),
                         ('125 Sample Rd', 'Marion', 'Florence', 'Outage'))
        self.assertNotIn('77 Old Rd', item['_incident_check_body'])
        self.assertNotIn('_defer_on_call', item)

    def test_html_dispatch_and_map_evidence(self):
        from html import escape
        email = self.email()
        email['body'] = dict(contentType='html', content=''.join(
            '<div>'+escape(line)+'</div>' for line in email['body']['content'].splitlines()))
        map_text = '125 SAMPLE RD\nJob Address: 125 Sample Rd, Marion SC\nCRQ 123456789'
        item = intake.parse(email, [], documents=[('area print.pdf', map_text)])
        self.assertEqual((item['address'], item['city'], item['type'], item['crq_id']),
                         ('125 Sample Rd', 'Marion', 'Outage', 'CRQ123456789'))
        item = intake.parse(email, [], documents=[('area print.pdf', map_text.replace('Marion', 'Mation'))])
        self.assertEqual((item['address'].title(), item['city']), ('125 Sample Rd', 'Marion'))

    def test_no_dispatch_from_replies_or_forwards_without_one_current_site(self):
        for email in (
            self.email('See prior message.'),
            self.email(opening='Stand down.'),
            self.email(self.request + ' Also dispatch a crew to 78 Other Rd Marion SC.'),
            self.email(inner='FW: Old unrelated cable issue'),
            dict(self.email(), subject='Re: '+self.subject),
            dict(self.email(), **{'from': {'emailAddress': {'address': 'unknown@example.test'}}}),
        ):
            with self.subTest(email=email), self.assertRaisesRegex(ValueError, 'no reliable PID'):
                intake.parse(email, [])
        with self.assertRaisesRegex(ValueError, 'no reliable PID'):
            intake.parse(self.email(), [], allow_body_dispatch=False)



class MissedMstEmergencyTests(unittest.TestCase):
    head = 'NODE 2F91E :::::: 901 Example Crest Ln Florence SC :::::: jb#900012'
    map_docs = [('fixture-plan.pdf', '901\nExample Crest Ln\n2F91E\nFT37')]
    wo = '1999999000001234'

    def forward(self, urgent='We need to address this ASAP.', current='Forwarded for intake', state=''):
        body = (
            f'{current}\nFrom: Coordinator <coord@spectrum.com>\n'
            f'Subject: [EXTERNAL] FW: {self.head}\n'
            f'Graycliff,\n{urgent}\n'
            f'From: Supervisor <sup@spectrum.com>\nSubject: RE: {self.head}\nCan you investigate this no MST?\n'
            f'From: Tech <tech@spectrum.com>\nSubject: {self.head}\n'
            'Cold installing this one with a missed MST in the PED.\nNODE 2F91E.\n'
            'Address : 901 Example Crest Ln Florence SC\nJb# 900012\nAct:9999999000008888\n'
            f'Wo# {self.wo}\nReason: no tap in the ped just main line wrapped up inside\n{state}'
        )
        return message(body,'Fw: [EXTERNAL] FW: '+self.head)

    def test_parse_emergency_and_use_live_on_call_when_new(self):
        msg=self.forward()
        with patch.object(intake.graph,'_candidate_document_texts',return_value=self.map_docs), \
             patch.object(intake,'thread_match',return_value=None), patch.object(intake,'locate',return_value=None):
            item=intake.message_item(Mock(),msg,[])
        self.assertEqual((item['type'],item['market'],item['pid'],item['job_number'],item['wo']),
                         ('Outage','Florence','','900012',self.wo))
        self.assertNotIn('_defer_on_call',item)
        roster={'columns':[], 'rows':[{'id':90}]}
        def get_sheet(sid,**kwargs):
            return roster if sid==12 else {'rows':[]}
        store=Mock()
        store.get_sheet.side_effect=get_sheet
        store.list_sheets.return_value=[{'name':'Graycliff On Call Rotation','id':12}]
        active={'Area':'Florence','Start Date':'2000-01-01','End Date':'2099-01-01',
                'Email':'oncall@example.invalid','Technician':'Current on-call fixture'}
        with patch.object(intake,'thread_match',return_value=None), patch.object(intake,'locate',return_value=None), \
             patch.object(intake,'ensure_columns'),patch.object(intake,'vals',return_value=active), \
             patch.object(intake,'write',return_value={'id':99}) as write:
            _,_,_,kind,_=intake.save_job_row(store,msg,item,'2'*64,{'created':0},None)
        self.assertEqual(kind,'Outage')
        self.assertEqual(write.call_args.args[2]['Assigned Technician'],'Current on-call fixture')
        self.assertEqual(write.call_args.args[2]['Portal Work Order'],self.wo)
        self.assertEqual(write.call_args.args[2]['Portal Project ID'],'')

    def test_quoted_generic_or_conflicting_forms_not_promoted(self):
        for bad in (self.forward(urgent='Can you take a look sometime?'),
                    self.forward(current='FYI only.'),
                    self.forward(state='Already replaced; stand down.'),
                    self.forward() | {'subject':'Re: Fw: '+self.head},
                    self.forward() | {'subject':'Fw: NODE 2F91E :::::: 901 Example Crest Ln Florence SC :::::: jb#900099'}):
            with self.subTest(subject=bad['subject'], body=bad['body']['content'][:30]):
                self.assertIsNone(intake.forwarded_missing_mst_emergency(bad,[],self.map_docs))
        self.assertIsNone(intake.forwarded_missing_mst_emergency(self.forward(),[],[('fixture-plan.pdf','2F11E\nFT37')]))
        with self.assertRaisesRegex(ValueError,'no reliable PID'):
            intake.parse(self.forward(),[],allow_body_dispatch=False,documents=self.map_docs)

    def test_existing_exact_work_order_does_not_open_or_assign_another(self):
        msg=self.forward()
        item=intake.parse(msg,[],documents=self.map_docs)
        assert item['wo']==self.wo
        store=Mock()
        current={'id':999}
        current_values={'Portal Work Order':self.wo,'Portal Job Type':'Outage','Status':'Assigned'}
        sid=intake.AREA['Florence']
        with patch.object(intake,'thread_match',return_value=None), \
             patch.object(intake,'locate',return_value=('Florence',sid,current,current_values)), \
             patch.object(intake,'ensure_columns'),patch.object(intake,'write') as write:
            state={'created':0,'updated':0}
            _,_,row,_,_=intake.save_job_row(store,msg,item,'d'*64,state,None)
        self.assertEqual(row,current)
        self.assertEqual(state,{'created':0,'updated':1})
        self.assertNotIn('Assigned Technician',write.call_args.args[2])
        store.list_sheets.assert_not_called()


if __name__ == '__main__':
    unittest.main()
