"""Route project and enterprise packet regression tests."""
import unittest
from unittest.mock import patch
import intake_assignment as assignments
import operations_intake as op
from test_assignment_evidence import mail
from intake_replay import SimulatedBoards, simulate, verdict


class Audit(unittest.TestCase):
    def setUp(self):
        self.mail = mail("7999901 Sliver Ridge Rd", "This one needs the case audit done.")
        self.mail.update(id="fake-route", internetMessageId="<example@example.invalid>")
        self.files = [{"name": "Silver Ridge Before Fiber (Exported).pdf"},
                      {"name": "Silver Ridge Stand Audit.pdf"}]
        self.text = "Silver Ridge Road\nFE2 1XSC-CHAPIN TYCO\nFIBER TERMINATION POINTS\n"
        self.docs = [(a["name"], self.text) for a in self.files]

    def test_map_names_the_route_not_a_customer_house(self):
        with patch.object(op.graph, "_candidate_document_texts", return_value=self.docs):
            boards = SimulatedBoards()
            result, = simulate(self.mail, self.files, boards)
            self.assertEqual(result[:3], (1, "Columbia", "Project"))
            self.assertEqual(result[-1]["address"], "Silver Ridge Road")
            self.assertEqual(result[-1]["city"], "")
            self.assertEqual(simulate(self.mail, self.files, boards)[0][0], 0)

    def test_dont_infer_route_without_agreement(self):
        def parse(docs):
            return assignments.route_audit(self.mail, self.files, docs, {"chapin","dillon"})
        self.assertIsNone(parse(self.docs[:1]))
        for change in ["Silver Ledge Road", "Silver Ridge Drive", "Silver Ridge Roadway"]:
            self.assertIsNone(parse([(n, t.replace("Silver Ridge Road", change)) for n,t in self.docs]))
        self.assertIsNone(parse(self.docs[:1]+[(self.docs[1][0],self.text.replace("CHAPIN","DILLON"))]))
        self.assertIsNone(parse([(n,t+"FE3 2ASC-DILLON EXAMPLE\n") for n,t in self.docs]))
        self.mail["subject"] = "7999901 Silver Creek Rd"
        self.assertIsNone(parse(self.docs))

    def test_trusted_job_request_only(self):
        for k, v in [("from", {"emailAddress":{"address":"operator@example.invalid"}}),
                     ("toRecipients", []), ("body", {"content":"Please do not schedule."})]:
            with patch.dict(self.mail,{k:v}):
                self.assertIsNone(assignments.route_audit(self.mail,self.files,self.docs,{"chapin"}))

    def test_prospective_completion_is_not_a_closeout(self):
        words = "We are helping get this temp and address completed."
        self.assertTrue(assignments.assignment_allowed("Greenfield", words))
        self.assertFalse(assignments.assignment_allowed("Greenfield", words+" Service restored."))
        self.assertFalse(assignments.assignment_allowed("Greenfield", "Address completed."))

    def test_audit_cannot_start_another_project(self):
        from test_assignment_evidence import order
        m = mail("7999999 Sample Blvd", "Let me know when to schedule a CRQ to start the case audits")
        with patch.object(op.graph, "_candidate_document_texts", return_value=order()):
            with self.assertRaisesRegex(ValueError,"different projects"):
                op.message_item(SimulatedBoards(), m, [])

    def test_subdivision_form_and_corroborating_matrix(self):
        import intake_evidence as ev
        import io, zipfile
        m = mail("FW: Fiber Verification For : Work Order for Pine Hill Sub PID 7999902",
                 "Please get this spliced and the node fired up.\nFrom: operator@spectrum.com\n"
                 "To: desk@graycliffent.com\nSubject: Work Order\nHere is the fiber verification.")
        files = [{"name":name} for name in ("7999902_FINAL_DESIGN_FIBER.zip","Verification.xlsx","2Z123E Matrix.pdf")]
        docs = [("2Z123E Matrix.pdf","PORT 2Z123E_SE_001")]
        info = dict(A1="FIBER REQUEST FORM",A8="Business Name:",B8="Pine Hill",A17="Hub",B17="Florence TESTSCXX")
        blob = io.BytesIO()
        with zipfile.ZipFile(blob,'w') as book:
            book.writestr("mock","test")
        with patch.object(op.graph,"attachment_bytes",return_value=("name","type",blob.getvalue())), \
             patch.object(ev,"_first_sheet_cells",return_value=info):
            item = ev.subdivision_order(m,files,docs)
            self.assertEqual((item["market"],item["address"]),("Florence","Pine Hill Subdivision 2Z123"))
            self.assertIsNone(ev.subdivision_order(m,files,[]))
            for change in [dict(B6="7000000"),dict(B8="Another Place"),dict(B17="Other TESTSCXX")]:
                with patch.dict(info,change):
                    self.assertIsNone(ev.subdivision_order(m,files,docs))

    def test_tower_notice_precedes_unrelated_houses(self):
        m = mail("FW: PID 7999999 7XY9090A- NTP & COP - 195 Example Road, Olanta, SC","New installation")
        text = "Site Name: 7XY9090A\nStreet: 195 Example Road   Latitude: 33\nCity: Olanta   Longitude: -79\nState: SC"
        files = [("7XY9090A CHARTER COP NTP.docx.pdf",text),("BEFORE_FIBER.pdf","192 Other Street")]
        self.assertEqual(assignments.tower_site(m,files),("195 Example Road","Olanta"))
        self.assertIsNone(assignments.tower_site(m,[(files[0][0],text.replace("7XY9090A","9XX1111A"))]))

    def test_incomplete_order_cannot_use_a_signature(self):
        from test_assignment_evidence import order
        m = mail("Ready","Ready\n. |\nGraycliff Enterprises\n990 Office Road, Florence, SC 29501 Office: 555")
        with patch.object(op.graph,"_extract_work_order_document",return_value={}):
            self.assertIsNone(op.verified_regular_assignment(m,[],order()))

    def test_completed_work_does_not_start_again(self):
        from test_assignment_evidence import order
        m = mail("7999800 110 Fictional Rd Aiken Push Light","This is the NTP for the one you done last week.")
        m.update(id="late-paperwork")
        with patch.object(op.graph,"_candidate_document_texts",return_value=order()):
            with self.assertRaisesRegex(ValueError,"Late paperwork"):
                simulate(m,[])

    def test_ignore_instructions_and_withheld_releases(self):
        from test_assignment_evidence import order
        with patch.object(op.graph,"_candidate_document_texts",return_value=order()):
            for text in ("Duplicate, please ignore.", "Please disregard this job.", "Waiting on approval.",
                         "Pending funding.", "Funding is pending.", "This job is not yet approved."):
                m = mail("7999800 110 Fictional Rd Aiken Push Light",text)
                m.update(id="withheld")
                with self.subTest(text=text):
                    self.assertIsInstance(verdict(m,[])[0],str)
        for text in ("Please ignore the old attachment and use the new map.",
                     "Do not ignore this one. Please proceed.",
                     "Permit has been approved.", "Please get locates called in while the permit is pending."):
            self.assertFalse(assignments.withheld_instruction(text))

    def test_phone_quoted_handoff_after_signature(self):
        body = "Thank you,\nExample Team\n>>> On Monday, operator@example.invalid\nwrote:\n>>> Please roll a splicer\n>>> 30 Test Ln Elgin, SC 29045\n>>> Get Outlook for iOS"
        self.assertIn("30 Test Ln",op.formats.incident_text(body))

    def test_contact_details_do_not_replace_the_incident(self):
        examples = [
            ("FW: Node 100% down", "Please respond to this event at 155 Example Way, Chapin, SC and update this email.\n"
             "Thanks.\nConstruction Coordinator\n850 Business Rd, Florence SC", "155 Example Way","Chapin"),
            ("FW: DOWN FIBER @ 230 Sample Dr Aiken SC", "Project Manager: 555\nAddress: 170 Office Center Dr Florence, SC\n"
             "From: crew@spectrum.com\nSubject: DOWN FIBER\n230 Sample Dr, Aiken, SC 29803","230 Sample Dr","Aiken"),
            ("FW: Node 100% down","No site yet.\nRespectfully\nOffice: 555\nAddress: 120 Contact Rd Florence SC","",""),
        ]
        for subject, body, street, city in examples:
            with self.subTest(street=street):
                item = op.parse(mail(subject,body),[])
                self.assertEqual((item['address'],item['city']),(street,city))

    def test_explicit_enterprise_town(self):
        m = mail("FW: [EXTERNAL] PID 7999999 - 201 Sample Rd, Society Hill 29593",
                 "New enterprise job.\nFrom: test@spectrum.com\nTo: desk@graycliffent.com\n"
                 "Subject: New enterprise\nPlease get locates called in.")
        item = op.message_item(SimulatedBoards(),m,[])
        self.assertEqual((item['address'],item['city'],item['market']),("201 Sample Rd","Society Hill","Florence"))


if __name__ == "__main__":
    unittest.main()
