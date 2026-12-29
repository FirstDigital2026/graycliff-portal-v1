"""Synthetic matching and disagreement cases for project title enrichment."""
import unittest
from unittest.mock import Mock, patch

import operations_intake as intake
from intake_evidence import charter_project_title
from test_assignment_evidence import mail


SUBJECT = '7999999 CCR PH 7&8'
NAME = 'CCR 7-8 Example Loop Relocation - Draft.pdf'
COVER = ('Spectrum\nExample Loop Road – Test Corridor, Sampleville SC\n'
         'CCR 7-8 EXAMPLE LOOP RD RELOCATION – DRAFT\n')
TITLE = 'CCR Phase 7 & 8 – Example Loop Relocation'


class ProjectTitleTests(unittest.TestCase):
    def test_matching_relocation_title(self):
        docs = [('CCR7-8 Print.pdf', 'Other Rd'), (NAME, COVER)]
        self.assertEqual(charter_project_title(SUBJECT, docs, 'Sampleville'), TITLE)
        self.assertEqual(charter_project_title('CCR Phase 7 and 8', docs, 'Sampleville'), TITLE)

    def test_must_corroborate_the_same_corridor_and_phases_in_one_plan(self):
        for docs in [
            [('CCR 7-8 Design.pdf', COVER)],
            [(NAME, COVER.replace('Spectrum', 'Other'))],
            [(NAME, COVER.replace('7-8', '7-9'))],
            [(NAME.replace('7-8', '7-9'), COVER)],
            [(NAME.replace('Example Loop', 'Other'), COVER)],
            [(NAME, COVER.replace('Example Loop', 'Other'))],
            [(NAME, COVER.replace('Sampleville', 'Other'))],
            [(NAME, COVER.replace('EXAMPLE LOOP RD RELOCATION', 'EXAMPLE LOOP RD MAP'))],
            [(NAME, '\n'.join(COVER.splitlines()[:2])), (NAME, COVER.splitlines()[2])],
            [(NAME, COVER), (NAME.replace('Example Loop', 'Other'),
                             COVER.upper().replace('EXAMPLE LOOP', 'OTHER'))],
        ]:
            with self.subTest(docs=docs):
                self.assertEqual(charter_project_title(SUBJECT, docs, 'Sampleville'), '')

    def test_only_expand_a_phase_only_subject(self):
        for subject in ['CCR PH 7&9', SUBJECT+' extension', 'Re: '+SUBJECT, 'Unknown job']:
            with self.subTest(subject=subject):
                self.assertEqual(charter_project_title(subject, [(NAME, COVER)], 'Sampleville'), '')

    def test_title_does_not_change_project_identity_or_route(self):
        request = mail(SUBJECT, 'Need a strand and case audit.')
        with patch.object(intake.graph, '_candidate_document_texts', return_value=[(NAME, COVER)]), \
             patch.object(intake.graph, 'COLUMBIA_CITIES', {'sampleville'}), \
             patch.object(intake.graph, '_market_for', return_value='Columbia'), \
             patch.object(intake, 'thread_match', return_value=None):
            item = intake.message_item(Mock(), request, [])
        self.assertEqual(item['address'], TITLE)
        self.assertEqual((item['pid'], item['type'], item['city'], item['market']),
                         ('7999999', 'Project', 'Sampleville', 'Columbia'))


if __name__ == '__main__':
    unittest.main()
