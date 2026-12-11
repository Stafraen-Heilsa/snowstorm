"""Icelandic SNOMED CT translations from a spreadsheet, as an RF2 delta for a Snowstorm extension.

The spreadsheet (e.g. SNOMED_ofnaemi_flokkad.xlsx) has a sheet "Allar færslur" with one row per term:

    Flokkur | SNOMED CT kóði | Enskt heiti | Íslensk þýðing | Tegund færslu | ...

"Tegund færslu" is "Aðalþýðing" for the main translation (one per code) and "Samheiti / önnur þýðing"
for synonyms. Every Icelandic term becomes a synonym description (language "is") of the existing
International concept. The main translation is PREFERRED in the Icelandic language reference set and
the synonyms ACCEPTABLE, so Snowstorm shows Icelandic for `Accept-Language: is-X-<refset>` and falls
back to English for concepts without a translation.

The delta also defines the two concepts the extension needs: its module and the Icelandic language
reference set. Every component gets an SCTID in the given extension namespace.
"""
import hashlib
import io
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET

SHEET = "Allar færslur"
MAIN = "Aðalþýðing"

# International concepts the delta points at.
SYNONYM = "900000000000013009"
FSN = "900000000000003001"
CASE_INITIAL_INSENSITIVE = "900000000000020002"
PREFERRED = "900000000000548007"
ACCEPTABLE = "900000000000549004"
IS_A = "116680003"
LANGUAGE_REFSET_PARENT = "900000000000506000"  # Language type reference set
MODULE_PARENT = "900000000000443000"  # Module
DEFINITION_PRIMITIVE = "900000000000074008"
INFERRED = "900000000000011006"
EXISTENTIAL = "900000000000451002"
US_ENGLISH = "900000000000509007"

# SCTID partition identifiers for extension components.
CONCEPT_PARTITION = "10"
DESCRIPTION_PARTITION = "11"
RELATIONSHIP_PARTITION = "12"


class TranslationError(Exception):
    """The spreadsheet or the arguments cannot produce a valid delta."""


def read_terms(xlsx_path, sheet=SHEET):
    """Rows of the sheet as dicts: code, english, term, main (bool). Rows without code or term are skipped."""
    rows = _read_sheet(xlsx_path, sheet)
    if not rows:
        raise TranslationError("sheet %r is empty." % sheet)
    header = [str(value or "").strip() for value in rows[0]]
    try:
        code_col = header.index("SNOMED CT kóði")
        english_col = header.index("Enskt heiti")
        term_col = header.index("Íslensk þýðing")
        kind_col = header.index("Tegund færslu")
    except ValueError as error:
        raise TranslationError("sheet %r is missing a column: %s" % (sheet, error))

    terms, seen = [], set()
    for row in rows[1:]:
        row = list(row) + [None] * (len(header) - len(row))
        code = str(row[code_col] or "").strip()
        term = " ".join(str(row[term_col] or "").split())
        if not code or not term:
            continue
        if not re.fullmatch(r"\d{6,18}", code):
            raise TranslationError("%r is not a SNOMED CT concept id." % code)
        if (code, term) in seen:
            continue
        seen.add((code, term))
        terms.append({"code": code, "english": str(row[english_col] or "").strip(), "term": term,
                      "main": str(row[kind_col] or "").strip() == MAIN})
    _check_one_main(terms)
    return terms


def _check_one_main(terms):
    mains = {}
    for term in terms:
        if term["main"]:
            if term["code"] in mains:
                raise TranslationError("%s has two main translations: %r and %r."
                                       % (term["code"], mains[term["code"]], term["term"]))
            mains[term["code"]] = term["term"]
    missing = sorted({t["code"] for t in terms} - set(mains))
    if missing:
        raise TranslationError("%d codes have no main translation, e.g. %s." % (len(missing), missing[0]))


def build_delta(terms, namespace, effective_time):
    """RF2 files of the extension, as {file name: text}, and the module and refset ids.

    Ids are deterministic: the module and refset are items 1 and 2, every other description's item is
    derived from its concept and term. Building again from the same rows gives the same ids, so loading
    a new version of the spreadsheet updates instead of duplicating. A term removed from the
    spreadsheet stays in Snowstorm until it is inactivated by hand.
    """
    namespace = str(namespace)
    if not re.fullmatch(r"\d{7}", namespace) or namespace == "0000000":
        raise TranslationError("namespace must be a 7-digit SNOMED CT extension namespace, got %r." % namespace)
    if not re.fullmatch(r"\d{8}", effective_time):
        raise TranslationError("effective time must be YYYYMMDD, got %r." % effective_time)

    ids = _IdGenerator(namespace)
    module = ids.fixed(1, CONCEPT_PARTITION)
    refset = ids.fixed(2, CONCEPT_PARTITION)

    concepts = [[module, effective_time, "1", module, DEFINITION_PRIMITIVE],
                [refset, effective_time, "1", module, DEFINITION_PRIMITIVE]]
    descriptions, language = [], []
    relationships = [
        [ids.fixed(3, RELATIONSHIP_PARTITION), effective_time, "1", module, module, MODULE_PARENT, "0", IS_A,
         INFERRED, EXISTENTIAL],
        [ids.fixed(4, RELATIONSHIP_PARTITION), effective_time, "1", module, refset, LANGUAGE_REFSET_PARENT, "0",
         IS_A, INFERRED, EXISTENTIAL],
    ]

    def english(concept, fsn, synonym, items):
        for type_id, text, item in zip((FSN, SYNONYM), (fsn, synonym), items):
            description = ids.fixed(item, DESCRIPTION_PARTITION)
            descriptions.append([description, effective_time, "1", module, concept, "en", type_id, text,
                                 CASE_INITIAL_INSENSITIVE])
            language.append([str(uuid.uuid5(uuid.NAMESPACE_OID, description + US_ENGLISH)), effective_time,
                             "1", module, US_ENGLISH, description, PREFERRED])

    english(module, "Iceland extension module (core metadata concept)", "Iceland extension module", (5, 6))
    english(refset, "Icelandic language reference set (foundation metadata concept)",
            "Icelandic language reference set", (7, 8))

    for term in sorted(terms, key=lambda t: (t["code"], t["term"])):
        description = ids.hashed(term["code"] + "|" + term["term"], DESCRIPTION_PARTITION)
        descriptions.append([description, effective_time, "1", module, term["code"], "is", SYNONYM,
                             term["term"], CASE_INITIAL_INSENSITIVE])
        language.append([str(uuid.uuid5(uuid.NAMESPACE_OID, description + refset)), effective_time, "1",
                         module, refset, description, PREFERRED if term["main"] else ACCEPTABLE])

    tag = "IS%s_%s" % (namespace, effective_time)
    return {
        "sct2_Concept_Delta_%s.txt" % tag: _rf2(
            ["id", "effectiveTime", "active", "moduleId", "definitionStatusId"], concepts),
        "sct2_Description_Delta-is_%s.txt" % tag: _rf2(
            ["id", "effectiveTime", "active", "moduleId", "conceptId", "languageCode", "typeId", "term",
             "caseSignificanceId"], descriptions),
        "sct2_Relationship_Delta_%s.txt" % tag: _rf2(
            ["id", "effectiveTime", "active", "moduleId", "sourceId", "destinationId", "relationshipGroup",
             "typeId", "characteristicTypeId", "modifierId"], relationships),
        "der2_cRefset_LanguageDelta-is_%s.txt" % tag: _rf2(
            ["id", "effectiveTime", "active", "moduleId", "refsetId", "referencedComponentId",
             "acceptabilityId"], language),
    }, {"module": module, "refset": refset}


def write_zip(path, files):
    """Write the RF2 files into a zip in the Delta/Terminology and Delta/Refset/Language layout."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            folder = "Refset/Language" if name.startswith("der2_") else "Terminology"
            archive.writestr("SnomedCT_IcelandExtension/Delta/%s/%s" % (folder, name), text.encode("utf-8"))


def _rf2(header, rows):
    lines = ["\t".join(header)] + ["\t".join(row) for row in rows]
    return "\r\n".join(lines) + "\r\n"


class _IdGenerator:
    """Item ids 1-999 are fixed metadata; descriptions get items from a hash of their content."""
    FIRST_HASHED = 1000
    LAST_ITEM = 99999999  # 8 digits keeps the SCTID within 18 digits

    def __init__(self, namespace):
        self.namespace = namespace
        self.used = set()

    def fixed(self, item, partition):
        return self._sctid(item, partition)

    def hashed(self, key, partition):
        span = self.LAST_ITEM - self.FIRST_HASHED + 1
        item = self.FIRST_HASHED + int(hashlib.sha256(key.encode("utf-8")).hexdigest(), 16) % span
        while (item, partition) in self.used:  # a collision moves to the next free item, deterministically
            item = self.FIRST_HASHED + (item - self.FIRST_HASHED + 1) % span
        return self._sctid(item, partition)

    def _sctid(self, item, partition):
        if (item, partition) in self.used:
            raise TranslationError("item %d used twice in partition %s." % (item, partition))
        self.used.add((item, partition))
        body = "%d%s%s" % (item, self.namespace, partition)
        return body + verhoeff_check_digit(body)


_D = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
      [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
      [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
      [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]]
_P = [[0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
      [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
      [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]]
_INV = [0, 4, 3, 2, 1, 5, 6, 7, 8, 9]


def verhoeff_check_digit(number):
    check = 0
    for i, digit in enumerate(reversed(number)):
        check = _D[check][_P[(i + 1) % 8][int(digit)]]
    return str(_INV[check])


def is_valid_sctid(sctid):
    return sctid[:-1] != "" and verhoeff_check_digit(sctid[:-1]) == sctid[-1]


# --- Minimal .xlsx reader (stdlib only) ---------------------------------------------------------

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}


def _read_sheet(path, sheet_name):
    with zipfile.ZipFile(path) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {rel.get("Id"): rel.get("Target") for rel in rels.findall("rel:Relationship", _NS)}
        target = None
        for sheet in workbook.find("m:sheets", _NS):
            if sheet.get("name") == sheet_name:
                target = targets[sheet.get("{%s}id" % _NS["r"])]
        if target is None:
            raise TranslationError("the workbook has no sheet %r." % sheet_name)
        target = target.lstrip("/")
        if not target.startswith("xl/"):
            target = "xl/" + target
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            for item in ET.fromstring(archive.read("xl/sharedStrings.xml")).findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in item.iter("{%s}t" % _NS["m"])))
        root = ET.parse(io.BytesIO(archive.read(target))).getroot()

    rows = []
    for row in root.iter("{%s}row" % _NS["m"]):
        values = {}
        for cell in row.findall("m:c", _NS):
            column = _column_index(cell.get("r"))
            kind = cell.get("t")
            if kind == "inlineStr":
                value = "".join(t.text or "" for t in cell.iter("{%s}t" % _NS["m"]))
            else:
                raw = cell.find("m:v", _NS)
                value = None if raw is None else raw.text
                if kind == "s" and value is not None:
                    value = shared[int(value)]
                elif value is not None and kind not in ("str", "b", "e") and re.fullmatch(r"\d+\.0", value):
                    value = value[:-2]
            values[column] = value
        rows.append([values.get(i) for i in range(max(values) + 1)] if values else [])
    return rows


def _column_index(reference):
    letters = re.match(r"[A-Z]+", reference).group(0)
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - 64
    return index - 1
