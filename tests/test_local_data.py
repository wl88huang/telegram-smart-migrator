import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from travel_migrator.classify import PENDING, Classifier, map_evidence
from travel_migrator.extract import attachment_evidence, expand_short, office_text
from travel_migrator.model import Message
from travel_migrator.report import write_report
from travel_migrator.store import Store

DATE = "2024-03-01T00:00:00+00:00"


class LocalDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.classifier = Classifier()

    def classify(self, text="", links=None, evidence=None):
        return self.classifier.classify([Message(1, DATE, text, links or [], evidence or {})])

    def test_language_map_unknown_and_conflicts(self):
        self.assertEqual(self.classify("일본 교토 호텔").topic, "日本・京都｜住宿")
        self.assertEqual(self.classify("부산 맛집").topic, "韓國・釜山｜美食")
        self.assertEqual(self.classify("Busan hotel").topic, "韓國・釜山｜住宿")
        self.assertEqual(self.classify("#東京 航空券").topic, "日本・東京｜機票")
        self.assertEqual(self.classify(links=["https://www.google.com/maps/search/%E5%8F%B0%E5%8C%97"]).city, "台北")
        self.assertEqual(self.classify("首爾 東京").topic, PENDING)
        self.assertEqual(self.classify("沖繩").city, "")
        self.assertEqual(self.classify(links=["https://www.instagram.com/p/anything/"]).topic, PENDING)
        self.assertEqual(self.classify(evidence={"OCR": "Busan hotel"}).topic, PENDING)
        self.assertEqual(self.classify(evidence={"預覽": "釜山 交通"}).topic, "韓國・釜山｜交通")

    def test_coordinates_and_map_host_allowlist(self):
        self.assertEqual(self.classify(links=["https://maps.google.com/?q=35.6895,139.6917"]).city, "東京")
        self.assertEqual(map_evidence("https://www.google.com.evil.invalid/maps/place/Busan"), ("", []))
        self.assertEqual(map_evidence("https://map.naver.com/p/search/%EB%B6%80%EC%82%B0")[0], "부산")

    def test_shortener_validates_each_step_and_uses_no_page_scraping(self):
        with patch("travel_migrator.extract.http.client.HTTPSConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 302
            response.getheader.return_value = "https://www.google.com/maps/place/Busan"
            self.assertEqual(expand_short("https://maps.app.goo.gl/short"), response.getheader.return_value)
            conn.return_value.request.assert_called_once()
            self.assertEqual(conn.return_value.request.call_args.args[:2], ("HEAD", "/short"))

            for value in ("http://www.google.com/maps/place/Busan", "https://127.0.0.1/internal",
                          "https://www.google.com@127.0.0.1/internal"):
                response.getheader.return_value = value
                self.assertIsNone(expand_short("https://maps.app.goo.gl/short"))
            conn.reset_mock()
            self.assertIsNone(expand_short("https://www.instagram.com/reel/known"))
            conn.assert_not_called()

    def test_office_documents_and_pdf_text_are_local(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        as_zip = io.BytesIO()
        with zipfile.ZipFile(as_zip, "w") as doc:
            doc.writestr("word/document.xml", "<document><t>東京旅館</t></document>")
            doc.writestr("xl/sharedStrings.xml", "<sst><si><t>Busan Hotel</t></si></sst>")
            doc.writestr("../escape.txt", "skip")
        self.assertEqual(office_text(as_zip.getvalue()), "東京旅館\nBusan Hotel")

        output = io.BytesIO()
        writer = PdfWriter()
        page = writer.add_blank_page(200, 200)
        contents = DecodedStreamObject()
        contents.set_data(b"BT /F1 12 Tf 5 80 Td (Tokyo Hotel) Tj ET")
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        page[NameObject("/Contents")] = writer._add_object(contents)
        writer.write(output)
        extracted = attachment_evidence(output.getvalue(), {"mime": "application/pdf"})
        self.assertIn("Tokyo Hotel", extracted["PDF"])

    def test_exif_coordinates_are_read_from_image(self):
        from PIL import Image
        from PIL.TiffImagePlugin import IFDRational
        image = Image.new("RGB", (32, 24), "white")
        exif = image.getexif()
        exif[34853] = {
            1: "N", 2: tuple(map(IFDRational, [35, 41, 22])),
            3: "E", 4: tuple(map(IFDRational, [139, 41, 30])),
        }
        output = io.BytesIO()
        image.save(output, format="JPEG", exif=exif)
        result = attachment_evidence(output.getvalue(), {"kind": "photo"})
        latitude, longitude = result["座標"][0]
        self.assertAlmostEqual(latitude, 35.68944, places=4)
        self.assertAlmostEqual(longitude, 139.69167, places=4)

    def test_html_and_csv_exports_treat_private_data_as_text(self):
        with tempfile.TemporaryDirectory() as path:
            folder = Path(path)
            store = Store(folder / "local.sqlite")
            scope = (1, 100)
            message = Message(1, DATE, ' =SUM(1+2) <script>alert("x")</script>')
            store.ingest(scope, [(message, self.classify(message.text))])
            write_report(folder, store.items(scope))
            with (folder / "verification.csv").open(encoding="utf-8-sig") as csvfile:
                self.assertTrue(next(csv.DictReader(csvfile))["文字"].startswith("' ="))
            html = (folder / "verification.html").read_text(encoding="utf-8")
            self.assertIn("&lt;script&gt;", html)
            self.assertNotIn("<script>", html)
            report = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
            self.assertEqual(report["訊息"][0]["文字"], message.text)
            store.db.close()
