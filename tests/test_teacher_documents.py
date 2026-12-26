"""Límits de lectura i visibilitat dels documents docents."""
import asyncio

import pytest
from fastapi import HTTPException, Request

from test_packages import client_for, load_main


def test_document_limit_stops_reading_at_first_excess(tmp_path, monkeypatch):
    monkeypatch.setenv("RECURSOS_DOCUMENTS_DIR", str(tmp_path / "documents"))
    monkeypatch.setenv("RECURSOS_DOCUMENTS_MAX_BYTES", "4")
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main.sessions, "require_teacher", lambda request: "oidc:owner")
    chunks = iter([b"1234", b"5", b"6"])

    async def receive():
        chunk = next(chunks)
        return {"type": "http.request", "body": chunk, "more_body": chunk != b"6"}

    request = Request({"type": "http", "headers": [(b"x-upload-filename", b"test.pdf")]}, receive)
    with pytest.raises(HTTPException) as error:
        asyncio.run(main.teacher_documents.upload_teacher_document(request))
    assert error.value.status_code == 413
    assert list(chunks) == [b"6"]
    assert not (tmp_path / "documents").exists()


def test_document_at_limit_is_private(tmp_path, monkeypatch):
    monkeypatch.setenv("RECURSOS_DOCUMENTS_DIR", str(tmp_path / "documents"))
    monkeypatch.setenv("RECURSOS_DOCUMENTS_MAX_BYTES", "4")
    main = load_main(tmp_path, monkeypatch)
    owner = client_for(main, "oidc:owner")
    headers = {"X-Upload-Filename": "test.pdf"}
    assert owner.post("/api/teacher/documents", content=b"12345", headers=headers).status_code == 413
    saved = owner.post("/api/teacher/documents", content=b"%PDF", headers=headers)
    assert saved.status_code == 201
    key = saved.json()["external_id"].split(":")[1]
    path = f"/api/documents/{key}/download"
    assert owner.get(path).content == b"%PDF"
    assert client_for(main, "oidc:other").get(path).status_code == 401
    assert client_for(main).get(path).status_code == 401


def test_public_summaries_skip_private_document_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("RECURSOS_DOCUMENTS_DIR", str(tmp_path / "documents"))
    main = load_main(tmp_path, monkeypatch)
    owner = client_for(main, "oidc:owner")
    document = owner.post("/api/teacher/documents", content=b"%PDF",
                          headers={"X-Upload-Filename": "test.pdf"}).json()
    private = [document["external_id"], document["download_url"]]
    for key in [*private, "public-game"]:
        assert owner.post("/api/ratings", json={"game_key": key, "value": 5}).status_code == 200
        assert owner.post("/api/reports", json={"game_key": key}).status_code == 200
    seen = client_for(main).get("/api/preferences").json()
    assert not any(key in seen[name] for key in private for name in ("rating_summary", "broken_reports"))
    assert seen["rating_summary"]["public-game"] == {"avg": 5, "count": 1}
    assert seen["broken_reports"]["public-game"]["count"] == 1
    own = owner.get("/api/preferences").json()
    assert all(key in own["rating_summary"] and key in own["broken_reports"] for key in private)
