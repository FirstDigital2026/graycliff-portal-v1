"""Synthetic evidence for office-only unissued orders. Never contact a mailbox."""
import base64
import io
import subprocess
import unittest
from unittest.mock import patch

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject

import intake_map_image as image
from intake_pending_order import pending_order
from test_pending_order import handoff, issued
from test_assignment_evidence import order


TITLE = ('Survey Info\rPRISM ID: 7999555 Originator: Test\r'
         'Construction Type: Residential Serviceability Address: 132 EXAMPLE RD\r'
         'Process State: Survey in Review City/State/Zip: MARSTON, NC 28000\r'
         'Project Status: In Progress')
LABEL = '7999555 AFTER 9A00E TEST PAGE 1 OF 3'
OCR = '7999555\n132 EXAMPLE RD\nMARSTON, NC 28000'
NAME = '9999999_7999666_FWM.pdf'
PLAN = [(NAME, 'Example Road\nFIBER EQUIPMENT\nFE1 EXAMPLE FTTX_CO_EXAMPLE')]


def pdf(*texts, hidden=False):
    writer=PdfWriter()
    page=writer.add_blank_page(width=800,height=600)
    page[NameObject('/Annots')]=ArrayObject([
        DictionaryObject({NameObject('/Subtype'):NameObject('/FreeText'),
                          NameObject('/Rect'):ArrayObject(NumberObject(n) for n in (5,5,700,500)),
                          NameObject('/F'):NumberObject(2 if hidden else 4),
                          NameObject('/Contents'):TextStringObject(s)}) for s in texts])
    target=io.BytesIO()
    writer.write(target)
    return target.getvalue()


def attachment(raw):
    return {'name':NAME,'@odata.type':'#microsoft.graph.fileAttachment',
            'contentType':'application/pdf','contentBytes':base64.b64encode(raw).decode()}


def resolve(title=TITLE, *others):
    return pending_order(handoff(), [attachment(pdf(title,*others))], PLAN, 'Standard')


class SurveyEvidence(unittest.TestCase):
    def test_complete_survey_uses_its_own_id_and_no_order_from_filename(self):
        row=resolve()
        self.assertEqual((row['address'],row['pid'],row['wo']),('132 Example Rd','7999555',''))
        self.assertTrue(row['_survey_corrected'])
        self.assertTrue(row['_pending_order'])
        self.assertEqual(row['printed_identifiers'],{'pid':'7999555','address':'132 Example Rd'})
        self.assertFalse(row.get('ntp_due') or row.get('planned_date') or row.get('crq_id'))

    def test_exact_match_does_not_mark_a_correction(self):
        row=resolve(TITLE.replace('132','123'))
        self.assertEqual((row['pid'],row['address']),('7999555','123 Example Rd'))
        self.assertFalse(row['_survey_corrected'])

    def test_do_not_override_street_city_state_unrelated_site_or_conflicting_design(self):
        for title in (TITLE.replace('132','789'),TITLE.replace('132','1320'),
                      TITLE.replace('EXAMPLE','OTHER'),TITLE.replace('MARSTON','ANOTHER'),
                      TITLE.replace('NC','SC'),TITLE.replace('In Progress','Closed'),
                      TITLE.replace('Residential Serviceability','Plant replacement')):
            with self.subTest(title=title):
                with patch.object(image,'_worker',side_effect=image._read):
                    row=resolve(title)
                self.assertEqual((row['address'],row['pid']),('123 Example Rd',''))
                self.assertTrue(row['_pending_order'])
        for raw in (pdf(TITLE,hidden=True),pdf(TITLE,TITLE),pdf(LABEL),
                    pdf(TITLE,LABEL.replace('7999555','7999556'))):
            self.assertEqual(image._read(raw),{})

    def test_no_guess_from_filenames_or_missing_maps(self):
        source=attachment(pdf(TITLE))
        for attachments in ([source,source],[dict(source,isInline=True)],[dict(source,contentBytes='')]):
            if attachments[0].get('isInline'):
                with self.assertRaises(ValueError):
                    pending_order(handoff(),attachments,PLAN,'Standard')
                continue
            row=pending_order(handoff(),attachments,PLAN,'Standard')
            self.assertFalse(row['pid'] or row['_survey_corrected'])

    def test_no_ocr_for_an_issued_form(self):
        docs=order(address='110 South Fictional Road')
        with patch.object(image,'_worker') as worker:
            row=pending_order(issued(),[{'name':n} for n,_ in docs],docs,'Standard')
            worker.assert_not_called()
            self.assertEqual(row['wo'],'3999901')

    def test_timeout_malformed_input_and_large_file_leave_hold_provisional(self):
        with patch.object(subprocess,'run',side_effect=subprocess.TimeoutExpired('reader',12)):
            row=resolve()
            self.assertEqual((row['pid'],row['address']),('','123 Example Rd'))
        with patch.object(subprocess,'run') as worker:
            self.assertEqual(image._worker(b'not a PDF'),{})
            self.assertEqual(image._worker(b'%PDF-'+b'\0'*image._MAX_BYTES),{})
            worker.assert_not_called()

    def test_raster_requires_two_matching_reads_and_an_independent_design_label(self):
        stamp=Image.new('L',(751,314),255)
        with patch.object(image,'_stamp_image',return_value=stamp):
            with patch.object(image,'_ocr',side_effect=['',OCR,OCR]):
                self.assertEqual(image._stamp({},'7999555')['address'],'132 EXAMPLE RD')
            with patch.object(image,'_ocr',return_value=OCR):
                self.assertEqual(image._stamp({},'7999666'),{})
            for alt in ('',OCR.replace('132','123'),OCR.replace('7999555','7999556'),
                        OCR.replace('MARSTON','OTHER')):
                with patch.object(image,'_ocr',side_effect=[OCR,alt,'','']):
                    self.assertEqual(image._stamp({},'7999555'),{})


if __name__=='__main__':
    unittest.main()
