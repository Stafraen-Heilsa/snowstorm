"""The two Snowstorm calls the import needs: upload a FHIR package, and count what is loaded."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Snowstorm indexes the whole package before it answers.
LOAD_TIMEOUT_SECONDS = 1800
QUERY_TIMEOUT_SECONDS = 60


class SnowstormError(Exception):
    """Snowstorm rejected a request or could not be reached."""


def load_package(base_url, package_path):
    """Upload a FHIR package and import every CodeSystem and ValueSet in it."""
    with open(package_path, "rb") as file:
        package = file.read()
    boundary = uuid.uuid4().hex
    body = b"".join([
        _part_header(boundary, 'name="resourceUrls"'), b"*\r\n",
        _part_header(boundary, 'name="file"; filename="%s"' % os.path.basename(package_path),
                     "application/gzip"), package, b"\r\n",
        ("--%s--\r\n" % boundary).encode(),
    ])
    request = urllib.request.Request(_url(base_url, "fhir-admin/load-package"), data=body, method="POST",
                                     headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    _send(request, LOAD_TIMEOUT_SECONDS)


def count_concepts(base_url, code_system_url):
    """Number of concepts Snowstorm holds for a code system; 0 if the code system is not loaded."""
    query = urllib.parse.urlencode({"url": code_system_url + "?fhir_vs", "count": 1})
    request = urllib.request.Request(_url(base_url, "fhir/ValueSet/$expand?" + query))
    try:
        response = _send(request, QUERY_TIMEOUT_SECONDS)
    except SnowstormError as error:
        if "Code system not found" in str(error):
            return 0
        raise
    return json.loads(response)["expansion"]["total"]


def _url(base_url, path):
    return base_url.rstrip("/") + "/" + path


def _part_header(boundary, disposition, content_type=None):
    header = "--%s\r\nContent-Disposition: form-data; %s\r\n" % (boundary, disposition)
    if content_type:
        header += "Content-Type: %s\r\n" % content_type
    return (header + "\r\n").encode()


def _send(request, timeout):
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise SnowstormError("%s %s answered %d: %s" % (request.get_method(), request.full_url, error.code, detail))
    except OSError as error:
        raise SnowstormError("%s %s failed: %s" % (request.get_method(), request.full_url, error))


# --- SNOMED CT extension (RF2) -----------------------------------------------------------------

IMPORT_POLL_SECONDS = 5


def existing_concepts(base_url, branch, concept_ids, batch=200):
    """The subset of concept_ids that exist (active or not) on the branch."""
    found = set()
    ids = sorted(set(concept_ids))
    for start in range(0, len(ids), batch):
        chunk = ids[start:start + batch]
        query = urllib.parse.urlencode([("conceptIds", c) for c in chunk] + [("limit", len(chunk))])
        response = _send(urllib.request.Request(_url(base_url, "%s/concepts?%s" % (branch, query))),
                         QUERY_TIMEOUT_SECONDS)
        found.update(item["conceptId"] for item in json.loads(response)["items"])
    return found


def ensure_code_system(base_url, short_name, branch, country_code, language_code):
    """Create the extension code system on its branch unless it is already there."""
    try:
        _send(urllib.request.Request(_url(base_url, "codesystems/" + short_name)), QUERY_TIMEOUT_SECONDS)
        return False
    except SnowstormError as error:
        if " 404:" not in str(error):
            raise
    body = json.dumps({"shortName": short_name, "branchPath": branch, "countryCode": country_code,
                       "defaultLanguageCode": language_code, "name": short_name}).encode("utf-8")
    _send(urllib.request.Request(_url(base_url, "codesystems"), data=body, method="POST",
                                 headers={"Content-Type": "application/json"}), QUERY_TIMEOUT_SECONDS)
    return True


def import_rf2_delta(base_url, branch, zip_path, sleep=None):
    """Import an RF2 delta zip onto a branch and wait until Snowstorm has finished."""
    import time
    sleep = sleep or time.sleep
    body = json.dumps({"type": "DELTA", "branchPath": branch, "createCodeSystemVersion": False}).encode()
    request = urllib.request.Request(_url(base_url, "imports"), data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=QUERY_TIMEOUT_SECONDS) as response:
            location = response.headers.get("Location", "")
    except urllib.error.HTTPError as error:
        raise SnowstormError("POST %s answered %d: %s" % (request.full_url, error.code,
                                                           error.read().decode("utf-8", errors="replace")))
    except OSError as error:
        raise SnowstormError("POST %s failed: %s" % (request.full_url, error))
    import_id = location.rstrip("/").rsplit("/", 1)[-1]
    if not import_id:
        raise SnowstormError("Snowstorm did not return an import id.")

    with open(zip_path, "rb") as file:
        archive = file.read()
    boundary = uuid.uuid4().hex
    multipart = b"".join([
        _part_header(boundary, 'name="file"; filename="%s"' % os.path.basename(zip_path), "application/zip"),
        archive, b"\r\n", ("--%s--\r\n" % boundary).encode(),
    ])
    _send(urllib.request.Request(_url(base_url, "imports/%s/archive" % import_id), data=multipart, method="POST",
                                 headers={"Content-Type": "multipart/form-data; boundary=" + boundary}),
          LOAD_TIMEOUT_SECONDS)

    waited = 0
    while True:
        job = json.loads(_send(urllib.request.Request(_url(base_url, "imports/" + import_id)),
                               QUERY_TIMEOUT_SECONDS))
        status = job.get("status")
        if status == "COMPLETED":
            return import_id
        if status == "FAILED":
            raise SnowstormError("import %s failed: %s" % (import_id, job.get("errorMessage", "no message")))
        if waited >= LOAD_TIMEOUT_SECONDS:
            raise SnowstormError("import %s still %s after %ds." % (import_id, status, waited))
        sleep(IMPORT_POLL_SECONDS)
        waited += IMPORT_POLL_SECONDS


def preferred_term(base_url, branch, concept_id, accept_language):
    """The preferred term Snowstorm returns for the concept and language: (term, lang)."""
    request = urllib.request.Request(_url(base_url, "browser/%s/concepts/%s" % (branch, concept_id)),
                                     headers={"Accept-Language": accept_language})
    pt = json.loads(_send(request, QUERY_TIMEOUT_SECONDS)).get("pt") or {}
    return pt.get("term"), pt.get("lang")
