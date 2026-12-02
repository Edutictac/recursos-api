"""Generated catalogue thumbnails are served only by their exact safe name."""
from pathlib import Path

from fastapi.testclient import TestClient

from test_play_ingest import load_main


def test_serves_generated_png_and_rejects_other_names(tmp_path, monkeypatch):
    directory = tmp_path / "thumbs"
    directory.mkdir()
    monkeypatch.setenv("RECURSOS_GAME_THUMB_DIR", str(directory))
    main = load_main(tmp_path, monkeypatch)
    name = "b" * 32 + ".png"
    (directory / name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
    client = TestClient(main.app)
    response = client.get(f"/api/game-thumb/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert "immutable" in response.headers["cache-control"]
    assert client.get("/api/game-thumb/../../etc/passwd").status_code == 404
    assert client.get(f"/api/game-thumb/{'c' * 32}.png").status_code == 404
