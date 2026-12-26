"""Catalogue export uses the current index and requires server authentication."""
import json

import pytest
from fastapi.testclient import TestClient

from test_teacher_favorites import load_main


def test_export_current_index_preserves_tags_without_legacy_input(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    main.import_catalog({"items": [{
        "provider": "commons", "external_id": "story", "title": "Un conte",
        "format": "h5p", "tags": ["lectura", "Valencià"],
        "thumbnail_url": "/images/story.png",
    }]})
    output = tmp_path / "catalogue"
    result = main.export_catalog(out_dir=str(output))
    games = json.loads((output / "games.json").read_text())
    home = json.loads((output / "games-home.json").read_text())
    assert result == {"total": 1, "home": 1, "by_provider": {"commons": 1}}
    assert len(games) == 1 and games[0]["id"] == "story"
    assert games[0]["tags"] == ["lectura", "Valencià"]
    assert games[0]["indexed_at"]
    assert home == games


def test_export_puts_novedad_resources_first(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    main.import_catalog({"items": [
        {
            "provider": "legacy", "external_id": "normal", "title": "Normal",
            "format": "html5", "metadata_json": {},
        },
        {
            "provider": "legacy", "external_id": "novedad", "title": "Novedad",
            "format": "html5", "metadata_json": {"novedad": True},
        },
    ]})
    output = tmp_path / "catalogue"
    main.export_catalog(out_dir=str(output))
    games = json.loads((output / "games.json").read_text())
    assert [game["id"] for game in games] == ["novedad", "normal"]
    assert games[0]["novedad"] is True
    assert "novedad" not in games[1]


def test_export_applies_safe_curated_image_overrides(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    main.import_catalog({"items": [
        {"provider": "commons", "external_id": "story", "title": "Story", "thumbnail_url": "/old.png"},
        {"provider": "commons", "external_id": "bad", "title": "Bad"},
    ]})
    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"commons:story": "assets/game-images/story.png", "commons:bad": "../../private.png"}))
    monkeypatch.setenv("RECURSOS_IMAGE_OVERRIDES", str(overrides))
    output = tmp_path / "catalogue"
    main.export_catalog(out_dir=str(output))
    games = {g["id"]: g for g in json.loads((output / "games.json").read_text())}
    assert games["story"]["image"] == "assets/game-images/story.png"
    assert "image" not in games["bad"]


@pytest.mark.parametrize("authorization", [None, "Bearer incorrect"])
def test_export_endpoint_rejects_unauthorized_requests_before_writing(tmp_path, monkeypatch, authorization):
    main = load_main(tmp_path, monkeypatch)
    output = tmp_path / "catalogue"
    monkeypatch.setattr(main, "RESOURCES_IMPORT_TOKEN", "synthetic-export-token")
    monkeypatch.setattr(main, "EXPORT_CATALOG_DIR", str(output))
    headers = {"Authorization": authorization} if authorization else {}
    with TestClient(main.app) as client:
        assert client.post("/api/internal/export-catalog", headers=headers).status_code == 401
    assert not output.exists()


def test_export_endpoint_requires_configuration_then_writes_current_index(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "RESOURCES_IMPORT_TOKEN", "synthetic-export-token")
    monkeypatch.setattr(main, "EXPORT_CATALOG_DIR", "")
    headers = {"Authorization": "Bearer synthetic-export-token"}
    with TestClient(main.app) as client:
        assert client.post("/api/internal/export-catalog", headers=headers).status_code == 503
        output = tmp_path / "catalogue"
        monkeypatch.setattr(main, "EXPORT_CATALOG_DIR", str(output))
        response = client.post("/api/internal/export-catalog", headers=headers)
        assert response.status_code == 200 and response.json()["total"] == 0
    assert json.loads((output / "games.json").read_text()) == []
    assert json.loads((output / "games-home.json").read_text()) == []


def test_export_accepts_generated_thumbnail_overrides(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    main.import_catalog({"items": [{"provider": "h5p", "external_id": "7", "title": "H5P"}]})
    name = "a" * 32 + ".png"
    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"h5p:7": f"/api/game-thumb/{name}"}))
    monkeypatch.setenv("RECURSOS_IMAGE_OVERRIDES", str(overrides))
    output = tmp_path / "catalogue"
    main.export_catalog(out_dir=str(output))
    games = json.loads((output / "games.json").read_text())
    assert games[0]["image"] == f"/api/game-thumb/{name}"


def test_public_catalogues_skip_private_documents_and_legacy_copies(tmp_path, monkeypatch):
    from test_packages import client_for

    monkeypatch.setenv("RECURSOS_DOCUMENTS_DIR", str(tmp_path / "documents"))
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, "oidc:owner")
    document = teacher.post("/api/teacher/documents", content=b"%PDF-1.4",
                            headers={"X-Upload-Filename": "privat.pdf"}).json()
    key = document["external_id"]
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps([
        {"source": "teacher-upload", "id": key, "title": "Privat", "url": document["source_url"],
         "image": "/private.png"},
        {"id": "public", "title": "Conte", "image": "/public.png"},
    ]))
    output = tmp_path / "catalogue"
    main.export_catalog(games_path=str(legacy), out_dir=str(output))
    for filename in ("games.json", "games-home.json"):
        assert [row["id"] for row in json.loads((output / filename).read_text())] == ["public"]
    assert key not in client_for(main).get("/api/resources").text
    assert key in teacher.get("/api/resources").text


def test_existing_legacy_document_stays_out_of_public_views(tmp_path, monkeypatch):
    from test_packages import client_for

    main = load_main(tmp_path, monkeypatch)
    key = "teacher-upload:old"
    with main.get_conn() as db:
        db.execute("INSERT INTO resources (provider, external_id, title, thumbnail_url, active) "
                   "VALUES ('legacy', ?, 'Privat', '/old.png', 1)", (key,))
        db.execute("INSERT INTO favorites VALUES ('oidc:reader', ?, '2026')", (key,))
    output = tmp_path / "catalogue"
    main.export_catalog(out_dir=str(output))
    assert json.loads((output / "games-home.json").read_text()) == []
    assert key not in client_for(main).get("/api/resources").text
    assert key not in client_for(main, "oidc:reader").get("/api/teacher/favorites").text
