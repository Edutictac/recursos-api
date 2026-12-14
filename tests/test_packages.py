import importlib
import io
import json
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

VIEWER = "https://visor.edutictac.es"


def load_main(tmp_path, monkeypatch, max_bytes=None):
    monkeypatch.setenv("RECURSOS_DB", str(tmp_path / "recursos.db"))
    monkeypatch.setenv("RECURSOS_SECRET", "test-secret")
    monkeypatch.setenv("RECURSOS_COOKIE_SECURE", "0")
    monkeypatch.setenv("RECURSOS_PACKAGES_DIR", str(tmp_path / "packages"))
    if max_bytes:
        monkeypatch.setenv("RECURSOS_PACKAGES_MAX_BYTES", str(max_bytes))
    import app.config
    import app.db

    importlib.reload(app.config)
    importlib.reload(app.db)
    import main

    return importlib.reload(main)


def client_for(main, uid=None):
    client = TestClient(main.app)
    if uid:
        client.cookies.set(main.SESSION_COOKIE, main.make_session(uid))
    return client


def zip_of(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


def upload(client, filename, data, **headers):
    sent = {"X-Upload-Filename": filename, "Content-Type": "application/octet-stream"}
    sent.update({f"X-Upload-{key.replace('_', '-').title()}": quote(value) for key, value in headers.items()})
    return client.post("/api/teacher/packages", content=data, headers=sent)


SCORM_MANIFEST = b"""<?xml version="1.0"?>
<manifest identifier="m1" xmlns="http://www.imsproject.org/xsd/imscp_rootv1p1p2"
  xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_rootv1p2">
  <metadata><schema>ADL SCORM</schema><schemaversion>1.2</schemaversion></metadata>
  <organizations default="o"><organization identifier="o"><title>Curso SCORM</title>
  <item identifier="i" identifierref="r"><title>Leccion</title></item></organization></organizations>
  <resources><resource identifier="r" type="webcontent" adlcp:scormtype="sco" href="index.html"/></resources>
</manifest>"""


def test_single_html_is_published_as_zip_for_the_viewer(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    html = "<!doctype html><title>Fracciones</title><p>Hola</p>".encode()
    response = upload(teacher, "app.html", html, subject="Matemáticas", stage="primaria", license="CC BY-SA")
    assert response.status_code == 201, response.text
    item = response.json()
    assert item["title"] == "Fracciones"
    assert item["format"] == "html"
    assert item["educational_stage"] == "Primaria"
    assert item["license"] == "CC BY-SA"
    assert "owner_uid" not in item["metadata_json"]
    assert item["play_url"].startswith(VIEWER + "/?url=")
    assert item["play_url"].endswith("&embed=1")

    download = item["download_url"].replace(main.config.APP_BASE_URL, "")
    anonymous = client_for(main)
    response = anonymous.get(download, headers={"Origin": VIEWER})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == VIEWER
    assert response.headers["content-type"] == "application/zip"
    assert "immutable" in response.headers["cache-control"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        assert zf.read("index.html") == html

    # Publicado al momento: aparece en el catálogo público y es del docente.
    public = anonymous.get("/api/resources", params={"provider": "teacher-package"}).json()
    assert public["total"] == 1
    assert public["items"][0]["owned"] is False
    assert "owner_uid" not in public["items"][0]["metadata_json"]
    own = teacher.get("/api/resources", params={"provider": "teacher-package"}).json()
    assert own["items"][0]["owned"] is True


def test_scorm_zip_is_detected(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    data = zip_of({"imsmanifest.xml": SCORM_MANIFEST, "index.html": b"<html></html>"})
    item = upload(teacher, "curso.zip", data).json()
    assert item["format"] == "scorm"
    assert item["metadata_json"]["scorm_version"] == "1.2"


def test_web_zip_without_manifest_is_html(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    item = upload(teacher, "web.zip", zip_of({"web/index.html": b"<html></html>"}), title="Mi web").json()
    assert item["format"] == "html"
    assert item["title"] == "Mi web"


@pytest.mark.parametrize("filename,data,code", [
    ("doc.pdf", b"%PDF-1.4", "package_extension_not_allowed"),
    ("x.zip", b"not a zip", "package_not_zip"),
    ("x.zip", None, "package_without_html"),
    ("evil.zip", "slip", "package_unsafe_zip"),
    ("x.h5p", "h5p-nolib", "h5p_missing_libraries"),
    ("x.html", b"\xff\xfe\x00", "html_not_utf8"),
])
def test_invalid_packages_are_rejected(tmp_path, monkeypatch, filename, data, code):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    if data is None:
        data = zip_of({"notes.txt": b"hola"})
    elif data == "slip":
        data = zip_of({"../evil.html": b"<html>"})
    elif data == "h5p-nolib":
        data = zip_of({"h5p.json": json.dumps({"title": "Quiz", "mainLibrary": "H5P.MultiChoice",
                                                "preloadedDependencies": [{"machineName": "H5P.MultiChoice"}]}),
                       "content/content.json": b"{}"})
    response = upload(teacher, filename, data)
    assert response.status_code in (400, 422)
    assert response.json()["detail"] == code
    assert not list((tmp_path / "packages").glob("*")) if (tmp_path / "packages").exists() else True


def test_complete_h5p_is_accepted(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    data = zip_of({"h5p.json": json.dumps({"title": "Quiz", "mainLibrary": "H5P.MultiChoice",
                                            "preloadedDependencies": [{"machineName": "H5P.MultiChoice"},
                                                                      {"machineName": "H5P.Question"}]}),
                   "content/content.json": b"{}",
                   "H5P.MultiChoice-1.16/library.json": b"{}",
                   "H5P.Question-1.5/library.json": b"{}"})
    item = upload(teacher, "quiz.h5p", data).json()
    assert item["format"] == "h5p"
    assert item["title"] == "Quiz"
    assert item["download_url"].endswith(".h5p")


def test_size_limit(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch, max_bytes=1000)
    teacher = client_for(main, "oidc:teacher-1")
    response = upload(teacher, "big.html", b"<p>" + b"a" * 2000)
    assert response.status_code == 413


def test_upload_requires_teacher_session(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    assert upload(client_for(main), "a.html", b"<p>x</p>").status_code == 401
    assert upload(client_for(main, "student:ABC:1"), "a.html", b"<p>x</p>").status_code == 401


def test_replace_changes_url_and_only_owner_can_change(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    other = client_for(main, "oidc:teacher-2")
    first = upload(teacher, "a.html", b"<p>v1</p>").json()
    package_id = first["package_id"]
    headers = {"X-Upload-Filename": "a.html"}

    assert other.post(f"/api/teacher/packages/{package_id}/file", content=b"<p>x</p>", headers=headers).status_code == 403
    assert other.delete(f"/api/teacher/packages/{package_id}").status_code == 403

    second = teacher.post(f"/api/teacher/packages/{package_id}/file", content=b"<p>v2</p>", headers=headers).json()
    assert second["download_url"] != first["download_url"]
    anonymous = client_for(main)
    assert anonymous.get(first["download_url"].replace(main.config.APP_BASE_URL, "")).status_code == 404
    assert anonymous.get(second["download_url"].replace(main.config.APP_BASE_URL, "")).status_code == 200
    assert len(list((tmp_path / "packages").glob("*"))) == 1

    assert [i["package_id"] for i in teacher.get("/api/teacher/packages").json()["items"]] == [package_id]
    assert teacher.delete(f"/api/teacher/packages/{package_id}").status_code == 204
    assert anonymous.get(second["download_url"].replace(main.config.APP_BASE_URL, "")).status_code == 404
    assert anonymous.get("/api/resources", params={"provider": "teacher-package"}).json()["total"] == 0
    assert not list((tmp_path / "packages").glob("*"))


def test_download_rejects_tampered_names(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    item = upload(teacher, "a.html", b"<p>v1</p>").json()
    anonymous = client_for(main)
    base = f"/api/packages/{item['package_id']}/"
    for name in ("0000000000000000.zip", "..%2f..%2fetc.zip", "index.html"):
        assert anonymous.get(base + name).status_code == 404


def test_owner_renames_and_deletes_package_from_catalogue(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:teacher-1")
    other = client_for(main, "oidc:teacher-2")
    item = upload(teacher, "a.html", b"<p>v1</p>").json()
    package_id = item["package_id"]
    edit = {"title": "Fraccions", "notes": "Per a 4t", "url": "javascript:ignored"}
    assert other.patch(f"/api/teacher/resources/teacher-package/{package_id}", json=edit).status_code == 403
    assert teacher.patch(f"/api/teacher/resources/teacher-package/{package_id}", json=edit).status_code == 200
    saved = client_for(main).get("/api/resources", params={"provider": "teacher-package"}).json()["items"][0]
    assert (saved["title"], saved["description"], saved["play_url"]) == ("Fraccions", "Per a 4t", item["play_url"])
    assert teacher.delete(f"/api/teacher/resources/teacher-package/{package_id}").status_code == 204
    assert client_for(main).get("/api/resources", params={"provider": "teacher-package"}).json()["total"] == 0
    assert not list((tmp_path / "packages").glob("*"))
