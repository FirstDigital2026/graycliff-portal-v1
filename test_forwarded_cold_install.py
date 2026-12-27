import base64
import io
import unittest
from reportlab.pdfgen import canvas
from intake_pdf_text import read_text
import operations_intake as intake

TECH = '''42
Example Street
42
Other Street
2F55EA
FE1      2F55E_SE_002      MAKER      FTTX_SPL_DIST
FT1      2F55E_FT_004      MAKER      FTTX_CO_A_04_OTE      4
FA1      2F55E      MAKER      FTTX_VN_ENTRA_SF-4X_OLT'''

def message(subject='FW: [EXTERNAL] FW: Cold install',
            first='Please send someone out to the location below. OTE should have 3 active but only has 1.\nPID: 1234567',
            second='We will be completing a cold install. Could we please get a fiber splicer out to activate the other 2 ports?\nNode: 2F55E',
            origin='work@graycliffent.com',coordinator='dispatch@spectrum.com',recipient='work@graycliffent.com',older=''):
    return {'subject':subject,'body':{'content':(
        f'Forwarded\nFrom: Coordinator <{coordinator}>\nSent: Sunday\nTo: Supervisor <{recipient}>\nSubject: FW: Cold install\n\n'
        f'{first}\n\nFrom: Technician <tech@spectrum.com>\nTo: Coordinator <dispatch@spectrum.com>\nSubject: Cold install\n\n{second}\n{older}'), 'contentType':'text'}, 'from':{'emailAddress':{'address':origin}}}

def packet(filename='42 Example St, Bennettsville, SC 29512.pdf', text=TECH):
    b=io.BytesIO(); c=canvas.Canvas(b)
    for i,line in enumerate(text.splitlines()): c.drawString(20,770-i*18,line)
    c.save(); raw=b.getvalue()
    return ([{'name':filename,'@odata.type':'#microsoft.graph.fileAttachment','contentType':'application/pdf','contentBytes':base64.b64encode(raw).decode()}],[(filename,read_text(raw))])

class ColdInstallTests(unittest.TestCase):
    def check(self,msg=None,pack=None):
        return intake.forwarded_cold_install(msg or message(), *(pack or packet()))
    def parse(self,msg=None,pack=None,**kwargs):
        a,d=pack or packet(); return intake.parse(msg or message(),a,documents=d,**kwargs)
    def test_regular_repeated_house_numbers(self):
        for r in (self.check(),self.parse()):
            self.assertEqual((r['pid'],r['address'],r['market'],r['type']),('1234567','42 Example St','Florence','Standard'))
            self.assertEqual(r['ntp_due'],'')
            self.assertEqual(r['printed_identifiers'],{})
    def test_html_forward(self):
        from html import escape
        mail=message()
        mail['body']={'contentType':'html', 'content':''.join('<div>'+escape(line)+'</div>' for line in mail['body']['content'].splitlines())}
        self.assertEqual(self.parse(msg=mail)['pid'],'1234567')
    def test_only_explicit_current_outage_classification(self):
        mail=message(); mail['body']['content']=mail['body']['content'].replace('Forwarded\n','Please run this as a no light.\n',1)
        self.assertEqual(self.parse(msg=mail)['type'],'Outage')
        self.assertEqual(self.parse()['type'],'Standard')
        mail['body']['content']=mail['body']['content'].replace('Please run this','Do not run this',1)
        self.assertIsNone(self.check(msg=mail))
    def test_crq(self):
        r=self.check(pack=packet(text=TECH+'\nPID: 1234567\nCRQ: 123456789\n')); self.assertEqual(r['type'],'CRQ')
    def test_same_typed_address(self):
        r=self.check(msg=message(second='Please get a fiber splicer out to activate the other 2 ports?\nNode: 2F55E\n42 Example Street, Bennettsville, SC 29512')); self.assertEqual(r['address'],'42 Example St')
    def test_refusals(self):
        for msg in [message(subject='RE: Cold install'),message(subject='FW: Job'),message(first='FYI\nPID: 1234567'),message(first='Please send someone out to the location below. OTE should have 3 active but only has 1.\nPID: 1234567\nPID: 7654321'),message(second='Please get a fiber splicer out to activate the other 1 ports?\nNode: 2F55E'),message(origin='outside@example.invalid'),message(recipient='other@graycliffent.com'),message(first='Please send someone out to the location below. OTE should have 3 active but only has 1.\nPID: 1234567\nStand down'),message(second='Please get a fiber splicer out to activate the other 2 ports?\nNode: 2F55E\n42 Different Street, Bennettsville, SC 29512')]:
            with self.subTest(msg=msg): self.assertIsNone(self.check(msg=msg))
        for p in [packet(text='2F55E_SE_002'),packet(text=TECH.replace('2F55E','2F56E')),packet(text=TECH+'\nFT2      2F56E_FT_123    MAKER    FTTX_CO_A_04_OTE'),packet(filename='map.pdf'),packet(text=TECH+'\nSite address: 42 Different St, Bennettsville, SC 29512')]: self.assertIsNone(self.check(pack=p))
        files,docs=packet(); self.assertIsNone(self.check(pack=(files+files,docs+docs)))
    def test_pid_conflict(self):
        with self.assertRaises(ValueError): self.check(pack=packet(text=TECH+'\nPID: 7654321'))
    def test_hold_and_replies_excluded(self):
        with self.assertRaises(ValueError): self.parse(allow_body_dispatch=False)
        with self.assertRaises(ValueError): self.parse(msg=message(subject='RE: Cold install'))

if __name__=='__main__': unittest.main()
