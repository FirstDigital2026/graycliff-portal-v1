import base64
import io
import unittest
from unittest.mock import Mock, patch
from pypdf import PdfWriter
from pypdf.annotations import FreeText
import operations_intake as intake
from intake_pdf_text import map_site_annotations

def map_packet(label='42 Example Loop, Florence, SC 29501\nNode- 2F41E'):
    writer=PdfWriter()
    writer.add_blank_page(width=612,height=792)
    writer.add_annotation(0, FreeText(text=label,rect=(10,10,300,90)))
    buffer=io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()

def forward(action='Matt, please send a splicer over to replace the port on the OTE at this location.',
            subject='FW: [EXTERNAL] FW: Job', author='dispatch@spectrum.com',
            recipient='supervisor@graycliffent.com', sender='supervisor@graycliffent.com',
            address='42 Example Lp, Florence, SC 29501', extra='', older=''):
    body=(f'Forwarded for intake\nFrom: Coordinator <{author}>\nSent: Wednesday, 7:29 AM\n'
          f'To: Supervisor <{recipient}>\nCc: Office <office@spectrum.com>\nSubject: [EXTERNAL] FW: Job\n\n'
          f'{action}\n\n{address}\nNode- 2F41E\nPort-2\nBroken mst port\n{extra}\nThank You,\n'
          f'Coordinator | Construction Coordinator\n3235 Example Dr, Florence SC 29501\n{older}')
    return dict(subject=subject,body=dict(content=body,contentType='text'),
                **{'from':{'emailAddress':{'address':sender}}})

class ForwardedPortDispatchTests(unittest.TestCase):
    def setUp(self):
        self.raw=map_packet()
        self.attachments=[{'name':'FWM.pdf','@odata.type':'#microsoft.graph.fileAttachment',
                           'contentType':'application/pdf','contentBytes':base64.b64encode(self.raw).decode()}]
        self.documents=[('FWM.pdf','2F41E_SE_002 COMMSCOPE\nSUMMER STREET')]
    def parse(self,msg,**kwargs):
        return intake.parse(msg,self.attachments,documents=self.documents,**kwargs)
    def test_label_and_dispatch(self):
        self.assertIn('42 Example Loop',map_site_annotations(self.raw))
        result=self.parse(forward())
        self.assertEqual(('42 Example Loop','Florence','Florence','Standard'),
                         tuple(result[k] for k in ('address','city','market','type')))
        self.assertEqual(result['pid'],'')
    def test_reject_invalid_current_instructions(self):
        cases=[forward(action='See below.'),forward(author='someone@example.test'),
               forward(recipient='other@graycliffent.com'),forward(sender='fake@example.test'),
               forward(extra='Stand down; the terminal is already replaced.'),
               forward(extra='88 Other Loop, Florence, SC 29501'),forward(address='7 Incorrect Rd, Florence, SC 29501'),
               forward(subject='Re: Job')]
        for msg in cases:
            with self.subTest(msg=msg['body']['content']),self.assertRaises(ValueError):
                self.parse(msg)
    def test_no_map_missing_node_no_release_of_older_hold(self):
        with self.assertRaises(ValueError):
            intake.parse(forward(),self.attachments,documents=[])
        with self.assertRaises(ValueError):
            self.parse(forward(),allow_body_dispatch=False)
        with self.assertRaises(ValueError):
            intake.parse(forward(),self.attachments,documents=[('FWM.pdf','2F42E_SE_002')])
    def test_same_site_old_resolution_held(self):
        older='From: Earlier <tech@spectrum.com>\nSubject: Job\n42 Example Lp, Florence, SC 29501\nService restored.'
        with self.assertRaisesRegex(ValueError,'includes a resolution'):
            self.parse(forward(older=older))
    def test_only_current_explicit_emergency_promotes(self):
        self.assertEqual('Outage',self.parse(forward(extra='Emergency outage.'))['type'])
    def test_linked_loop_alias(self):
        item=self.parse(forward())
        store=Mock()
        with patch.object(intake,'thread_match',return_value=('Florence',1,{'id':42},{'Task Name':'42 Example Lp','City':'Florence','Portal Job Type':'Outage','Portal Email Updated At':'2026-12-22T12:00:00Z'})), \
             patch.object(intake,'locate',return_value=None),patch.object(intake,'ensure_columns'),patch.object(intake,'write') as write:
            self.assertEqual('Outage',intake.save_job_row(store,{},item,'a'*64,{'updated':0},None)[3])
            write.assert_called_once()

if __name__=='__main__':
    unittest.main()
