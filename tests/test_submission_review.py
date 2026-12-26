"""Revisió de propostes de professorat: acceptar-les al catàleg o rebutjar-les."""
from test_packages import client_for, load_main


def propose(client, **extra):
    payload = {"title": "Els insectes", "url": "https://example.org/insectes", "notes": "Per a 3r",
               "area": "Conocimiento del Medio", "language": "va", "name": "DMG", **extra}
    response = client.post("/api/submissions", json=payload)
    assert response.status_code == 201
    return response.json()["id"]


def ids(client):
    return {item["id"] for item in client.get("/api/submissions").json()}


def admin_client(main):
    client = client_for(main)
    client.cookies.set(main.SESSION_COOKIE, main.make_session("admin", True))
    return client


def test_only_admin_can_decide(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    anonymous = client_for(main)
    key = propose(anonymous)
    assert anonymous.post(f"/api/admin/submissions/{key}", json={"decision": "approve"}).status_code == 403
    teacher = client_for(main, "oidc:teacher-1")
    assert teacher.post(f"/api/admin/submissions/{key}", json={"decision": "reject"}).status_code == 403
    assert key in ids(anonymous)


def test_approve_moves_submission_to_catalogue(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    anonymous = client_for(main)
    key = propose(anonymous)
    admin = admin_client(main)
    response = admin.post(f"/api/admin/submissions/{key}", json={"decision": "approve"})
    assert response.status_code == 200
    assert key not in ids(anonymous)
    items = anonymous.get("/api/resources", params={"provider": "teacher-link"}).json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["title"] == "Els insectes"
    assert item["play_url"] == "https://example.org/insectes"
    assert item["author"] == "DMG"
    assert item["subject"] == "Conocimiento del Medio"
    assert item["language"] == ["va"]
    assert item["external_id"] == f"teacher-link:{key}"
    assert admin.post(f"/api/admin/submissions/{key}", json={"decision": "approve"}).status_code == 404


def test_reject_deletes_and_invalid_input(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    anonymous = client_for(main)
    admin = admin_client(main)
    key = propose(anonymous)
    assert admin.post(f"/api/admin/submissions/{key}", json={"decision": "maybe"}).status_code == 422
    assert admin.post(f"/api/admin/submissions/{key}", content=b"[]").status_code == 422
    assert admin.post(f"/api/admin/submissions/{key}", json={"decision": "reject"}).status_code == 200
    assert key not in ids(anonymous)
    assert anonymous.get("/api/resources", params={"provider": "teacher-link"}).json()["total"] == 0


def test_unsafe_url_is_not_approved(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    anonymous = client_for(main)
    key = propose(anonymous, url="javascript:alert(1)")
    admin = admin_client(main)
    assert admin.post(f"/api/admin/submissions/{key}", json={"decision": "approve"}).status_code == 422
    assert key in ids(anonymous)


def test_public_list_omits_unsafe_urls(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    anonymous = client_for(main)
    unsafe, safe = propose(anonymous, url="javascript:alert(1)"), propose(anonymous)
    urls = {item["id"]: item["url"] for item in anonymous.get("/api/submissions").json()}
    assert urls[unsafe] == "" and urls[safe] == "https://example.org/insectes"
