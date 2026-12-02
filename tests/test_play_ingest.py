import importlib
import sys
import pytest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def load_main(tmp_path, monkeypatch):
    monkeypatch.setenv("RECURSOS_DB", str(tmp_path / "recursos.db"))
    monkeypatch.setenv("RECURSOS_SECRET", "test-secret")
    monkeypatch.setenv("RECURSOS_COOKIE_SECURE", "0")
    monkeypatch.setenv("PLAY_INGEST_TOKEN", "play-test-token")
    monkeypatch.setenv("PLAY_ALLOWED_HOSTS", "play.example.test")
    monkeypatch.delenv("PLAY_PUBLIC_URL", raising=False)
    import app.config
    import app.db

    importlib.reload(app.config)
    importlib.reload(app.db)
    import main

    return importlib.reload(main)


def request(token="play-test-token"):
    return SimpleNamespace(headers={"Authorization": f"Bearer {token}"})


def payload(version="v1"):
    return {
        "contract_version": "1",
        "external_id": "edutictac-play:Ab12Cd34",
        "version": version,
        "idempotency_key": f"edutictac-play:Ab12Cd34:{version}",
        "metadata": {
            "title": "Animales",
            "description": "Una actividad de ciencias.",
            "type": "multiple-choice",
            "language": "es",
            "subject": "Ciencias",
            "educational_stage": "Primaria",
            "tags": ["ciencias"],
            "license": "CC BY-SA",
            "author_pseudonym": "Aula 1",
        },
        "visibility": "public",
        "canonical_url": "https://play.example.test/play/Ab12Cd34",
        "download_url": "https://play.example.test/play/api/activities/Ab12Cd34/download",
        "package": {"format": "h5p", "delivery": "download_url"},
    }


def test_play_publish_is_idempotent_and_unpublishable(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    activity = main.PlayResourcePublishIn(**payload())

    first = main.publish_play_activity("Ab12Cd34", activity, request())
    duplicate = main.publish_play_activity("Ab12Cd34", activity, request())

    assert first["status"] == "published"
    assert duplicate["status"] == "published"
    assert duplicate["resource_id"] == "edutictac-play:Ab12Cd34"
    with main.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM resources WHERE provider = 'edutictac-play'").fetchone()["n"] == 1
        original = conn.execute("SELECT indexed_at, created_at_source FROM resources WHERE provider = 'edutictac-play'").fetchone()
    main.publish_play_activity("Ab12Cd34", main.PlayResourcePublishIn(**payload("v2")), request())
    with main.get_conn() as conn:
        updated = conn.execute("SELECT indexed_at, created_at_source FROM resources WHERE provider = 'edutictac-play'").fetchone()
        assert tuple(updated) == tuple(original)

    current = main.get_play_activity("Ab12Cd34", request())
    assert current["status"] == "published"
    unpublished = main.unpublish_play_activity("Ab12Cd34", request())
    assert unpublished["status"] == "unpublished"
    assert main.get_play_activity("Ab12Cd34", request())["status"] == "unpublished"


def test_play_publish_rejects_wrong_token_and_private_activity(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    activity_data = payload()
    activity_data["visibility"] = "private"
    activity = main.PlayResourcePublishIn(**activity_data)

    try:
        main.publish_play_activity("Ab12Cd34", activity, request("wrong"))
    except main.HTTPException as exc:
        assert exc.status_code == 401
    else:
        raise AssertionError("wrong token was accepted")

    try:
        main.publish_play_activity("Ab12Cd34", activity, request())
    except main.HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("private activity was accepted")


def test_play_publish_accepts_configured_classroom_http_origin(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main.config, "PLAY_ALLOWED_HOSTS", {"edutictac.local"})
    monkeypatch.setattr(main.config, "PLAY_PUBLIC_URL", "http://edutictac.local:8084")
    data = payload()
    data["canonical_url"] = "http://edutictac.local:8084/play/Ab12Cd34"
    data["download_url"] = "http://edutictac.local:8084/api/activities/Ab12Cd34/download"
    result = main.publish_play_activity("Ab12Cd34", main.PlayResourcePublishIn(**data), request())
    assert result["status"] == "published"


@pytest.mark.parametrize("url", [
    "http://edutictac.local:8085/play/test",
    "http://other.local:8084/play/test",
    "http://user:password@edutictac.local:8084/play/test",
    "http://edutictac.local:not-a-port/play/test",
    "http:///play/test",
    "javascript:alert(1)",
])
def test_classroom_http_exception_does_not_admit_other_origins(tmp_path, monkeypatch, url):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main.config, "PLAY_ALLOWED_HOSTS", {"edutictac.local", "other.local"})
    monkeypatch.setattr(main.config, "PLAY_PUBLIC_URL", "http://edutictac.local:8084")
    with pytest.raises(main.HTTPException) as error:
        main._play_url(url, "canonical_url")
    assert error.value.status_code == 400


def test_http_requires_explicit_classroom_origin(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main.config, "PLAY_ALLOWED_HOSTS", {"edutictac.local"})
    with pytest.raises(main.HTTPException) as error:
        main._play_url("http://edutictac.local:8084/play/test", "canonical_url")
    assert error.value.status_code == 400


@pytest.mark.parametrize('kind', ['multiple-choice','true-false','memory','matching','classify','ordering',
    'fill-blanks','find-words','drag-text','mark-words','dialog-cards','crossword','compound'])
def test_every_supported_play_type_can_be_indexed_idempotently(tmp_path, monkeypatch, kind):
    main=load_main(tmp_path,monkeypatch)
    data=payload();data['metadata']['type']=kind
    model=main.PlayResourcePublishIn(**data)
    first=main.publish_play_activity('Ab12Cd34',model,request())
    duplicate=main.publish_play_activity('Ab12Cd34',model,request())
    assert first['resource_id']==duplicate['resource_id']
    assert duplicate['status']=='published'


def test_unknown_play_type_is_not_accepted(tmp_path, monkeypatch):
    main=load_main(tmp_path,monkeypatch)
    data=payload();data['metadata']['type']='executable'
    with pytest.raises(main.HTTPException) as error:
        main.publish_play_activity('Ab12Cd34',main.PlayResourcePublishIn(**data),request())
    assert error.value.status_code==400
