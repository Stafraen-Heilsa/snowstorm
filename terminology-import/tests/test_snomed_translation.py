import io
import json
import os
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout

from terminology_import import cli, snomed_translation, snowstorm
from tests.test_snowstorm import FakeSnowstorm

HEADER = ["Flokkur", "SNOMED CT kóði", "Enskt heiti", "Íslensk þýðing", "Tegund færslu"]
ROWS = [
    ["Fæðuofnæmi", "712839001", "Allergy to almond", "Ofnæmi fyrir möndlum", "Aðalþýðing"],
    ["Fæðuofnæmi", "712839001", "Allergy to almond", "Möndluofnæmi", "Samheiti / önnur þýðing"],
    ["Fæðuofnæmi", "712839001", "Allergy to almond", "  Möndluofnæmi ", "Samheiti / önnur þýðing"],  # duplicate
    ["Lyfjaofnæmi", 294742003, "Allergy to acarbose", "Ofnæmi fyrir akarbósa", "Aðalþýðing"],  # numeric cell
    ["Umhverfi og annað", "609328004", "Allergic disposition", None, "Samheiti / önnur þýðing"],  # no term
    ["Umhverfi og annað", "609328004", "Allergic disposition", "Ofnæmishneigð", "Aðalþýðing"],
]


def write_xlsx(path, rows, sheet="Allar færslur"):
    """A minimal workbook: shared strings for text, plain numbers for numeric cells."""
    strings, xml_rows = [], []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            ref = "%s%d" % (chr(65 + c), r)
            if value is None:
                continue
            if isinstance(value, int):
                cells.append('<c r="%s"><v>%d</v></c>' % (ref, value))
            else:
                strings.append(value)
                cells.append('<c r="%s" t="s"><v>%d</v></c>' % (ref, len(strings) - 1))
        xml_rows.append('<row r="%d">%s</row>' % (r, "".join(cells)))
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    from xml.sax.saxutils import escape
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/workbook.xml", '<workbook xmlns="%s" xmlns:r="%s"><sheets>'
                         '<sheet name="Yfirlit" sheetId="1" r:id="rId1"/>'
                         '<sheet name="%s" sheetId="2" r:id="rId2"/></sheets></workbook>' % (main, rel, escape(sheet)))
        archive.writestr("xl/_rels/workbook.xml.rels",
                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                         '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                         '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
        archive.writestr("xl/sharedStrings.xml", '<sst xmlns="%s">%s</sst>' % (
            main, "".join("<si><t>%s</t></si>" % escape(s) for s in strings)))
        archive.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="%s"><sheetData/></worksheet>' % main)
        archive.writestr("xl/worksheets/sheet2.xml",
                         '<worksheet xmlns="%s"><sheetData>%s</sheetData></worksheet>' % (main, "".join(xml_rows)))


def rf2_rows(text):
    lines = text.strip("\r\n").split("\r\n")
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"))) for line in lines[1:]]


class ReadTermsTest(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = directory.name
        self.path = os.path.join(self.dir, "ofnaemi.xlsx")

    def test_reads_terms_skipping_blanks_and_duplicates(self):
        write_xlsx(self.path, [HEADER] + ROWS)
        terms = snomed_translation.read_terms(self.path)
        self.assertEqual([("712839001", "Ofnæmi fyrir möndlum", True), ("712839001", "Möndluofnæmi", False),
                          ("294742003", "Ofnæmi fyrir akarbósa", True), ("609328004", "Ofnæmishneigð", True)],
                         [(t["code"], t["term"], t["main"]) for t in terms])

    def test_a_code_without_a_main_translation_is_an_error(self):
        write_xlsx(self.path, [HEADER, ROWS[1]])
        with self.assertRaisesRegex(snomed_translation.TranslationError, "no main translation"):
            snomed_translation.read_terms(self.path)

    def test_two_main_translations_is_an_error(self):
        write_xlsx(self.path, [HEADER, ROWS[0], ROWS[1][:4] + ["Aðalþýðing"]])
        with self.assertRaisesRegex(snomed_translation.TranslationError, "two main translations"):
            snomed_translation.read_terms(self.path)

    def test_missing_sheet_is_an_error(self):
        write_xlsx(self.path, [HEADER] + ROWS, sheet="Annað")
        with self.assertRaisesRegex(snomed_translation.TranslationError, "no sheet"):
            snomed_translation.read_terms(self.path)


class BuildDeltaTest(unittest.TestCase):
    TERMS = [{"code": "712839001", "english": "", "term": "Ofnæmi fyrir möndlum", "main": True},
             {"code": "712839001", "english": "", "term": "Möndluofnæmi", "main": False}]

    def test_ids_are_valid_sctids_in_the_namespace(self):
        files, ids = snomed_translation.build_delta(self.TERMS, "1000999", "20261211")
        descriptions = rf2_rows(next(v for k, v in files.items() if "Description" in k))
        all_ids = list(ids.values()) + [d["id"] for d in descriptions]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        for sctid in all_ids:
            self.assertTrue(snomed_translation.is_valid_sctid(sctid), sctid)
            self.assertEqual("1000999", sctid[-10:-3], sctid)
        self.assertEqual("10", ids["refset"][-3:-1])

    def test_main_translation_is_preferred_and_synonyms_acceptable(self):
        files, ids = snomed_translation.build_delta(self.TERMS, "1000999", "20261211")
        descriptions = {d["id"]: d for d in rf2_rows(next(v for k, v in files.items() if "Description" in k))}
        members = [m for m in rf2_rows(next(v for k, v in files.items() if "Language" in k))
                   if m["refsetId"] == ids["refset"]]
        by_term = {descriptions[m["referencedComponentId"]]["term"]: m["acceptabilityId"] for m in members}
        self.assertEqual({"Ofnæmi fyrir möndlum": snomed_translation.PREFERRED,
                          "Möndluofnæmi": snomed_translation.ACCEPTABLE}, by_term)
        icelandic = [d for d in descriptions.values() if d["languageCode"] == "is"]
        self.assertEqual({"712839001"}, {d["conceptId"] for d in icelandic})
        self.assertEqual({snomed_translation.SYNONYM}, {d["typeId"] for d in icelandic})

    def test_same_rows_give_the_same_ids(self):
        first, _ = snomed_translation.build_delta(self.TERMS, "1000999", "20261211")
        second, _ = snomed_translation.build_delta(list(reversed(self.TERMS)), "1000999", "20261211")
        self.assertEqual(first, second)

    def test_rejects_a_bad_namespace(self):
        for namespace in ("0000000", "123", "abcdefg"):
            with self.assertRaises(snomed_translation.TranslationError):
                snomed_translation.build_delta(self.TERMS, namespace, "20261211")

    def test_check_digit_matches_known_ids(self):
        for sctid in ("116680003", "900000000000013009", "404684003", "13221000122100"):
            self.assertTrue(snomed_translation.is_valid_sctid(sctid))
        self.assertFalse(snomed_translation.is_valid_sctid("116680004"))


class CliTest(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.xlsx = os.path.join(directory.name, "ofnaemi.xlsx")
        self.out = os.path.join(directory.name, "delta.zip")
        write_xlsx(self.xlsx, [HEADER] + ROWS)

    def run_cli(self, *extra):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["snomed-translation", "--xlsx", self.xlsx, "--namespace", "1000999",
                             "--effective-time", "20261211", "--out", self.out, *extra])
        return code, output.getvalue()

    def test_writes_the_delta_zip(self):
        code, output = self.run_cli()
        self.assertEqual(0, code)
        with zipfile.ZipFile(self.out) as archive:
            names = archive.namelist()
        self.assertIn("SnomedCT_IcelandExtension/Delta/Terminology/sct2_Description_Delta-is_IS1000999_20261211.txt",
                      names)
        self.assertIn("Accept-Language: is-X-", output)

    def test_load_skips_unknown_concepts_creates_the_code_system_and_imports(self):
        fake = FakeSnowstorm()
        self.addCleanup(fake.close)
        fake.responses["/MAIN/concepts"] = (200, json.dumps({"items": [
            {"conceptId": "712839001"}, {"conceptId": "609328004"}]}).encode())
        fake.responses["/codesystems/SNOMEDCT-IS"] = (404, b"not found")
        fake.responses["/codesystems"] = (201, b"")
        fake.responses["/imports"] = (201, b"", {"Location": fake.url + "/imports/abc-123"})
        fake.responses["/imports/abc-123/archive"] = (200, b"")
        fake.responses["/imports/abc-123"] = (200, json.dumps({"status": "COMPLETED"}).encode())
        fake.responses["/browser/MAIN/SNOMEDCT-IS/concepts/712839001"] = (
            200, json.dumps({"pt": {"term": "Ofnæmi fyrir möndlum", "lang": "is"}}).encode())

        code, output = self.run_cli("--load", fake.url)

        self.assertEqual(0, code, output)
        self.assertIn("Skipping 1 concepts", output)
        paths = [(r["method"], r["path"].split("?")[0]) for r in fake.requests]
        self.assertIn(("POST", "/codesystems"), paths)
        self.assertIn(("POST", "/imports/abc-123/archive"), paths)
        created = json.loads(next(r["body"] for r in fake.requests if r["path"] == "/codesystems"))
        self.assertEqual({"shortName": "SNOMEDCT-IS", "branchPath": "MAIN/SNOMEDCT-IS"},
                         {k: created[k] for k in ("shortName", "branchPath")})
        check = next(r for r in fake.requests if r["path"].startswith("/browser/"))
        self.assertTrue(check["accept_language"].startswith("is-X-"))
        with zipfile.ZipFile(self.out) as archive:
            descriptions = archive.read(next(n for n in archive.namelist() if "Description" in n)).decode()
        self.assertNotIn("294742003", descriptions)

    def test_failed_import_is_reported(self):
        fake = FakeSnowstorm()
        self.addCleanup(fake.close)
        fake.responses["/MAIN/concepts"] = (200, json.dumps({"items": [
            {"conceptId": c} for c in ("712839001", "294742003", "609328004")]}).encode())
        fake.responses["/codesystems/SNOMEDCT-IS"] = (200, b"{}")
        fake.responses["/imports"] = (201, b"", {"Location": fake.url + "/imports/x"})
        fake.responses["/imports/x/archive"] = (200, b"")
        fake.responses["/imports/x"] = (200, json.dumps({"status": "FAILED", "errorMessage": "bad"}).encode())
        code, _ = self.run_cli("--load", fake.url)
        self.assertEqual(1, code)
