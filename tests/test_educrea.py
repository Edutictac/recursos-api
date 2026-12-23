"""EduCrea publication review, public CSP and catalogue indexing."""
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from test_play_ingest import load_main

ACTIVITY = "01234567-89ab-cdef-0123-456789abcdef"
PUBLISHER = "synthetic-educrea-publisher"
TOKEN = "synthetic-educrea-token"


def package(title="Una activitat", html=None):
    meta = {"format": "educrea-publication", "version": 1, "engine": "educrea-template-v1",
            "title": title, "description": "Una activitat de prova.", "author": "Aula de prova",
            "license": "CC BY-NC-SA 4.0", "language": "ca", "template": "bateria",
            "subject": "Musica", "educational_stage": "Primaria"}
    body = html or ('<!doctype html><html lang="ca"><head><meta charset="utf-8"><style>body{color:#123}</style></head>'
                    '<body><main id="app"></main><script>document.querySelector("#app").textContent="Hola";</script>'
                    '</body></html>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("banc.json", json.dumps(meta))
        archive.writestr("index.html", body)
    return out.getvalue()


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("RECURSOS_EDUCREA_AUTO_PUBLISH", "0")  # review mode, kept for deployments that want it
    monkeypatch.setenv("RECURSOS_EDUCREA_INGEST_TOKEN", TOKEN)
    monkeypatch.setenv("RECURSOS_EDUCREA_REVIEW_TOKEN", "synthetic-review-token")
    monkeypatch.setenv("EDUCREA_PUBLIC_BASE_URL", "http://testserver")
    module = load_main(tmp_path, monkeypatch)
    client = TestClient(module.app)
    client.headers.update({"Authorization": f"Bearer {TOKEN}", "X-Educrea-Publisher": PUBLISHER})
    return module, client


@pytest.fixture
def direct(tmp_path, monkeypatch):
    monkeypatch.delenv("RECURSOS_EDUCREA_AUTO_PUBLISH", raising=False)  # default: teachers publish directly
    monkeypatch.setenv("RECURSOS_EDUCREA_INGEST_TOKEN", TOKEN)
    monkeypatch.setenv("RECURSOS_EDUCREA_REVIEW_TOKEN", "synthetic-review-token")
    monkeypatch.setenv("EDUCREA_PUBLIC_BASE_URL", "http://testserver")
    module = load_main(tmp_path, monkeypatch)
    client = TestClient(module.app)
    client.headers.update({"Authorization": f"Bearer {TOKEN}", "X-Educrea-Publisher": PUBLISHER})
    return module, client


def review(client, key, decision="approve", feedback=""):
    return client.post(f"/api/internal/educrea/reviews/{key}",
                       headers={"Authorization": "Bearer synthetic-review-token", "If-Match": '"1"'},
                       json={"decision": decision, "feedback": feedback})


def test_review_then_publish_and_withdraw(api):
    module, client = api
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    draft = client.get(route).json()
    assert draft["published"] is False and draft["status"] == "draft"
    submitted = client.post(route, content=package(), headers={"If-Match": '"0"'})
    assert submitted.status_code == 200, submitted.text
    result = submitted.json()
    key, revision = result["id"], result["revision"]
    assert result["status"] == "pending" and result["published"] is False
    assert client.get(f"/api/educrea/public/{key}/index.html").status_code == 404
    pending = client.get("/api/internal/educrea/reviews", headers={"Authorization": "Bearer synthetic-review-token"}).json()
    assert [item["id"] for item in pending["items"]] == [key]
    approved = review(client, key)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved" and approved.json()["published"] is True
    public = client.get(f"/api/educrea/public/{key}/index.html")
    assert public.status_code == 200 and "Hola" in public.text
    assert "sandbox allow-scripts" in public.headers["Content-Security-Policy"]
    assert "allow-same-origin" not in public.headers["Content-Security-Policy"]
    assert client.get("/api/resources?provider=edutictac-educrea").json()["items"][0]["external_id"] == key
    indexed = client.get("/api/resources?provider=edutictac-educrea").json()["items"][0]
    assert indexed["subject"] == "Musica" and indexed["educational_stage"] == "Primaria"
    assert indexed["educational_level"] == ["Primaria"]

    updated = client.post(route, content=package(title="Actualitzada"), headers={"If-Match": f'"{revision}"'})
    assert updated.json()["status"] == "pending"
    assert client.get(f"/api/educrea/public/{key}/index.html").status_code == 200
    assert client.delete(route, headers={"If-Match": f'"{updated.json()["revision"]}"'}).status_code == 200
    assert client.get(f"/api/educrea/public/{key}/index.html").status_code == 404
    assert client.get("/api/resources?provider=edutictac-educrea").json()["items"] == []


def test_taxonomy_endpoint_returns_canonical_areas_and_stages(api):
    module, client = api
    data = client.get("/api/integrations/educrea/taxonomy").json()
    assert "Musica" in data["areas"] and data["stages"] == ["Infantil", "Primaria", "Secundaria"]


def test_return_keeps_previous_publication(api):
    module, client = api
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    first = client.post(route, content=package(), headers={"If-Match": '"0"'}).json()
    key = first["id"]
    review(client, key)
    second = client.post(route, content=package(title="Canvi"), headers={"If-Match": f'"{first["revision"]}"'}).json()
    response = client.post(f"/api/internal/educrea/reviews/{key}",
                           headers={"Authorization": "Bearer synthetic-review-token", "If-Match": f'"{second["revision"]}"'},
                           json={"decision": "return", "feedback": "Cal revisar el títol"})
    assert response.status_code == 200 and response.json()["status"] == "returned"
    assert response.json()["published"] is True
    assert client.get(f"/api/educrea/public/{key}/index.html").status_code == 200


def test_rejects_external_resources_extra_files_and_bad_token(api):
    module, client = api
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    external = '<!doctype html><html><head><script src="https://example.invalid/x.js"></script></head><body></body></html>'
    assert client.post(route, content=package(html=external), headers={"If-Match": '"0"'}).status_code == 422
    extra = io.BytesIO()
    with zipfile.ZipFile(extra, "w") as archive:
        archive.writestr("banc.json", json.dumps({"format": "educrea-publication", "version": 1}))
        archive.writestr("index.html", "<!doctype html><html></html>")
        archive.writestr("evil.js", "alert(1)")
    assert client.post(route, content=extra.getvalue(), headers={"If-Match": '"0"'}).status_code == 422
    bad = TestClient(module.app)
    bad.headers.update({"Authorization": "Bearer wrong", "X-Educrea-Publisher": PUBLISHER})
    assert bad.get(route).status_code == 401


def test_admin_session_lists_previews_and_approves_without_internal_token(api):
    module, client = api
    submitted = client.post(f"/api/integrations/educrea/activities/{ACTIVITY}", content=package(),
                            headers={"If-Match": '"0"'}).json()
    admin = TestClient(module.app)
    admin.cookies.set(module.SESSION_COOKIE, module.make_session("admin", True))
    listing = admin.get("/api/admin/educrea/reviews")
    assert listing.status_code == 200
    item = listing.json()["items"][0]
    assert item["id"] == submitted["id"]
    preview = admin.get(f"/api/admin/educrea/reviews/{item['id']}/preview")
    assert preview.status_code == 200 and "Hola" in preview.text
    decision = admin.post(f"/api/admin/educrea/reviews/{item['id']}",
                          headers={"If-Match": f'"{item["revision"]}"'},
                          json={"decision": "approve", "feedback": ""})
    assert decision.status_code == 200 and decision.json()["status"] == "approved"
    anonymous = TestClient(module.app)
    assert anonymous.get("/api/admin/educrea/reviews").status_code == 403


def test_owner_sub_marks_only_that_teachers_publications(api):
    module, client = api
    sub = "synthetic-owner-sub"
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    submitted = client.post(route, content=package(),
                            headers={"If-Match": '"0"', "X-Educrea-Owner-Sub": sub}).json()
    review(client, submitted["id"])

    def indexed(session_uid=""):
        reader = TestClient(module.app)
        if session_uid:
            reader.cookies.set(module.SESSION_COOKIE, module.make_session(session_uid))
        return reader.get("/api/resources?provider=edutictac-educrea").json()["items"][0]

    assert indexed("oidc:" + sub)["owned"] is True
    assert indexed("oidc:another-teacher")["owned"] is False
    assert indexed()["owned"] is False


def test_rejects_invalid_owner_sub(api):
    module, client = api
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    response = client.post(route, content=package(),
                           headers={"If-Match": '"0"', "X-Educrea-Owner-Sub": "bad sub with spaces"})
    assert response.status_code == 422


def test_teacher_publishes_directly_with_short_share_link_and_admin_can_take_it_down(direct):
    module, client = direct
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    result = client.post(route, content=package(), headers={"If-Match": '"0"'}).json()
    key = result["id"]
    assert result["status"] == "approved" and result["published"] is True
    assert result["share_url"] == f"http://testserver/api/educrea/public/{key}/index.html"
    shared = TestClient(module.app).get(result["share_url"].replace("http://testserver", ""))
    assert shared.status_code == 200 and "Hola" in shared.text
    assert "sandbox allow-scripts" in shared.headers["Content-Security-Policy"]
    indexed = client.get("/api/resources?provider=edutictac-educrea").json()["items"][0]
    assert indexed["external_id"] == key
    # republishing replaces the live version immediately
    again = client.post(route, content=package(title="Nova versio"), headers={"If-Match": f'"{result["revision"]}"'}).json()
    assert again["status"] == "approved" and again["revision"] == result["revision"] + 1
    assert client.get("/api/resources?provider=edutictac-educrea").json()["items"][0]["indexed_at"] == indexed["indexed_at"]
    # the administrator can still take a live publication down
    down = review(client, key, "return", "No es adequada")
    assert down.status_code == 412  # wrong revision in If-Match
    down = client.post(f"/api/internal/educrea/reviews/{key}", headers={
        "Authorization": "Bearer synthetic-review-token", "If-Match": f'"{again["revision"]}"'},
        json={"decision": "return", "feedback": "No es adequada"})
    assert down.status_code == 200 and down.json()["status"] == "returned" and down.json()["share_url"] is None
    assert TestClient(module.app).get(f"/api/educrea/public/{key}/index.html").status_code == 404
    assert client.get("/api/resources?provider=edutictac-educrea").json()["items"] == []


def with_formats(files, template="ficha", title="L'hort de l'escola"):
    raw = io.BytesIO(package(title=title))
    with zipfile.ZipFile(raw, "a", zipfile.ZIP_DEFLATED) as archive:
        meta = json.loads(archive.read("banc.json"))
        page = archive.read("index.html")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("banc.json", json.dumps({**meta, "template": template}))
        archive.writestr("index.html", page)
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def test_a_publication_offers_its_other_formats(direct):
    module, client = direct
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    files = {"scorm.zip": b"PK\x03\x04scorm", "ficha.docx": b"PK\x03\x04word", "ficha.pdf": b"%PDF-1.7 one"}
    first = client.post(route, content=with_formats(files), headers={"If-Match": '"0"'})
    assert first.status_code == 200, first.text
    key = first.json()["id"]
    assert first.json()["formats"] == ["ficha.pdf", "ficha.docx", "scorm.zip"]
    downloads = client.get("/api/resources?provider=edutictac-educrea").json()["items"][0]["metadata_json"]["downloads"]
    assert [item["labels"]["ca"] for item in downloads] == ["PDF", "Word", "SCORM"]
    reader = TestClient(module.app)
    pdf = reader.get(downloads[0]["url"].replace("http://testserver", ""))
    assert pdf.content == b"%PDF-1.7 one" and pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"] == 'attachment; filename="l-hort-de-l-escola.pdf"'
    assert "sandbox" in pdf.headers["content-security-policy"]
    page = reader.get(f"/api/educrea/public/{key}/index.html")
    assert 'href="files/ficha.pdf"' in page.text and "Descarrega:" in page.text and "@media print" in page.text
    assert reader.get(f"/api/educrea/public/{key}/files/tarjetas.pdf").status_code == 404
    assert reader.get(f"/api/educrea/public/{key}/files/banc.json").status_code == 404
    # a new version replaces every file; an activity does not show the downloads to students
    second = client.post(route, content=with_formats({"ficha.pdf": b"%PDF-1.7 two"}, "bateria"), headers={"If-Match": '"1"'})
    assert reader.get(f"/api/educrea/public/{key}/files/ficha.pdf").content == b"%PDF-1.7 two"
    assert reader.get(f"/api/educrea/public/{key}/files/scorm.zip").status_code == 404
    assert "files/ficha.pdf" not in reader.get(f"/api/educrea/public/{key}/index.html").text
    assert client.delete(route, headers={"If-Match": f'"{second.json()["revision"]}"'}).status_code == 200
    assert reader.get(f"/api/educrea/public/{key}/files/ficha.pdf").status_code == 404
    with module.get_conn() as db:
        assert db.execute("SELECT count(*) FROM educrea_files").fetchone()[0] == 0


def test_formats_wait_for_review_and_must_be_what_they_say(api):
    module, client = api
    route = f"/api/integrations/educrea/activities/{ACTIVITY}"
    for bad in ({"ficha.pdf": b"<html>no"}, {"otro.pdf": b"%PDF-1.7"}, {"scorm.zip": b"%PDF-1.7"}):
        assert client.post(route, content=with_formats(bad), headers={"If-Match": '"0"'}).status_code == 422
    key = client.post(route, content=with_formats({"ficha.pdf": b"%PDF-1.7 one"}), headers={"If-Match": '"0"'}).json()["id"]
    path = f"/api/educrea/public/{key}/files/ficha.pdf"
    assert client.get(path).status_code == 404
    review(client, key)
    assert client.get(path).content == b"%PDF-1.7 one"
    client.post(route, content=with_formats({"ficha.pdf": b"%PDF-1.7 two"}), headers={"If-Match": '"1"'})
    assert client.get(path).content == b"%PDF-1.7 one"  # still the approved one
    client.post(f"/api/internal/educrea/reviews/{key}", headers={"Authorization": "Bearer synthetic-review-token",
                "If-Match": '"2"'}, json={"decision": "return", "feedback": "Canvis"})
    assert client.get(path).content == b"%PDF-1.7 one"
