import importlib
import sys
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class FakeIdResponse:
    status_code = 200

    def json(self):
        return {
            "identity": {
                "id": "ident-1",
                "public_code": "K7P",
            }
        }


class FakeBatchResponse:
    status_code = 201

    def json(self):
        return {
            "group": {"id": "batch-1"},
            "identities": [
                {"public_code": "K7P", "pin": "1234"},
                {"public_code": "M8Q", "pin": "5678"},
            ],
        }


class FakeSummaryResponse:
    status_code = 200

    def json(self):
        return {
            "total": 2,
            "active": 2,
            "inactive": 0,
            "groups": [{"id": "batch-1", "total": 2, "active": 2, "created_at": "2026-09-10T13:00:00+00:00"}],
        }


class FakeIdentitiesResponse:
    status_code = 200

    def json(self):
        return {
            "identities": [
                {"id": "ident-1", "public_code": "K7P", "active": True},
                {"id": "ident-2", "public_code": "M8Q", "active": True},
            ]
        }


class FakeIdentityLookupResponse:
    status_code = 200

    def json(self):
        return {"identity": {"id": "ident-1", "public_code": "K7P", "active": True}}


class FakeRegeneratePinResponse:
    status_code = 200

    def json(self):
        return {"id": "ident-1", "pin": "4321"}


class FakeAssignmentResponse:
    status_code = 201

    def json(self):
        return {
            "assignment": {
                "id": "assign-1",
                "group_id": "batch-1",
                "app_id": "eduhoot",
                "activity_id": "quiz-a",
                "title": "Quiz A",
            }
        }


class FakeAssignmentsResponse:
    status_code = 200

    def json(self):
        return {
            "assignments": [
                {
                    "id": "assign-1",
                    "group_id": "batch-1",
                    "app_id": "eduhoot",
                    "activity_id": "quiz-a",
                    "title": "Quiz A",
                }
            ]
        }


class FakeAssignmentResultsResponse:
    status_code = 200

    def json(self):
        return {
            "assignment": {"id": "assign-1", "group_id": "batch-1", "app_id": "eduhoot", "activity_id": "quiz-a"},
            "results": [{"public_code": "K7P", "attempts": 2, "best_score": 9, "last_score_at": "2026-09-10T19:00:00+00:00"}],
        }


def load_main(tmp_path, monkeypatch):
    monkeypatch.setenv("RECURSOS_DB", str(tmp_path / "recursos.db"))
    monkeypatch.setenv("RECURSOS_SECRET", "test-secret")
    monkeypatch.setenv("RECURSOS_COOKIE_SECURE", "0")
    monkeypatch.setenv("EDUTICTAC_ID_API_URL", "https://id-api.example.test")
    import app.config
    import app.db

    importlib.reload(app.config)
    importlib.reload(app.db)
    import main

    importlib.reload(main)
    return main


def request():
    return SimpleNamespace(cookies={}, client=SimpleNamespace(host="127.0.0.1"))


def test_student_login_creates_pseudonymous_session(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    calls = []

    def fake_post(url, json, headers, timeout):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return FakeIdResponse()

    monkeypatch.setattr(main.httpx, "post", fake_post)
    response = Response()
    result = main.student_login(
        main.StudentLoginIn(public_code="k7p", pin="1234"),
        request(),
        response,
    )

    assert result == {"ok": True, "student_code": "K7P"}
    assert calls == [
        {
            "url": "https://id-api.example.test/api/auth/student",
            "json": {"public_code": "k7p", "pin": "1234"},
            "headers": {"X-Real-IP": "127.0.0.1"},
            "timeout": 10,
        }
    ]
    cookie = next(value.decode() for key, value in response.raw_headers if key.lower() == b"set-cookie")
    jar = SimpleCookie()
    jar.load(cookie)
    session_value = jar[main.SESSION_COOKIE].value
    parsed = main.parse_session(session_value)
    assert parsed["uid"] == "student:K7P:ident-1"
    assert parsed["admin"] is False


def test_student_login_passes_on_the_attempt_limit(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main.httpx, "post", lambda *args, **kwargs: SimpleNamespace(status_code=429))
    with pytest.raises(HTTPException) as error:
        main.student_login(main.StudentLoginIn(public_code="k7p", pin="1234"), request(), Response())
    assert error.value.status_code == 429


def test_teacher_can_generate_student_batch(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_post(url, json, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return FakeBatchResponse()

    monkeypatch.setattr(main.httpx, "post", fake_post)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.create_student_batch(
        main.StudentBatchIn(count=2, pin_length=4),
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert result == {
        "batch_id": "batch-1",
        "credentials": [{"code": "K7P", "pin": "1234"}, {"code": "M8Q", "pin": "5678"}],
    }
    assert calls == [
        {
            "url": "https://id-api.example.test/api/identities/batch",
            "json": {"count": 2, "pin_length": 4, "tenant_id": "recursos"},
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 15,
        }
    ]


def test_teacher_can_read_student_summary(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return FakeSummaryResponse()

    monkeypatch.setattr(main.httpx, "get", fake_get)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.student_summary(
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert result["total"] == 2
    assert result["groups"][0]["id"] == "batch-1"
    assert calls == [
        {
            "url": "https://id-api.example.test/api/teacher/summary",
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_teacher_can_list_student_identities(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return FakeIdentitiesResponse()

    monkeypatch.setattr(main.httpx, "get", fake_get)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.student_identities(
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert [item["public_code"] for item in result["identities"]] == ["K7P", "M8Q"]
    assert calls == [
        {
            "url": "https://id-api.example.test/api/teacher/identities",
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_teacher_can_lookup_student_identity_by_code(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return FakeIdentityLookupResponse()

    monkeypatch.setattr(main.httpx, "get", fake_get)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.student_identity_by_code(
        "k-7p",
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert result["identity"]["id"] == "ident-1"
    assert calls == [
        {
            "url": "https://id-api.example.test/api/teacher/identities/by-code/K7P",
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_teacher_can_regenerate_student_pin(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_post(url, json=None, params=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "params": params, "headers": headers, "timeout": timeout})
        return FakeRegeneratePinResponse()

    monkeypatch.setattr(main.httpx, "post", fake_post)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.regenerate_student_pin(
        "ident-1",
        main.PinRegenerateIn(pin_length=4),
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert result == {"id": "ident-1", "pin": "4321"}
    assert calls == [
        {
            "url": "https://id-api.example.test/api/identities/ident-1/regenerate-pin",
            "json": None,
            "params": {"pin_length": 4},
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_teacher_can_create_activity_assignment(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_post(url, json=None, params=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return FakeAssignmentResponse()

    monkeypatch.setattr(main.httpx, "post", fake_post)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.create_activity_assignment(
        main.ActivityAssignmentIn(
            group_id="batch-1",
            app_id="EduHoot",
            activity_id="Quiz A",
            title="Quiz A",
        ),
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert result["assignment"]["id"] == "assign-1"
    assert calls == [
        {
            "url": "https://id-api.example.test/api/teacher/activity-assignments",
            "json": {
                "group_id": "batch-1",
                "app_id": "EduHoot",
                "activity_id": "Quiz A",
                "title": "Quiz A",
            },
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_teacher_can_list_activity_assignments(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        return FakeAssignmentsResponse()

    monkeypatch.setattr(main.httpx, "get", fake_get)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.activity_assignments(
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
        group_id="batch-1",
        limit=50,
    )

    assert [item["id"] for item in result["assignments"]] == ["assign-1"]
    assert calls == [
        {
            "url": "https://id-api.example.test/api/teacher/activity-assignments",
            "params": {"limit": 50, "group_id": "batch-1"},
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_teacher_can_read_activity_assignment_results(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(main, "EDUTICTAC_ID_TEACHER_TOKEN", "teacher-secret")
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers, "timeout": timeout})
        return FakeAssignmentResultsResponse()

    monkeypatch.setattr(main.httpx, "get", fake_get)
    teacher_cookie = main.make_session("oidc:teacher-sub", admin=False)
    result = main.activity_assignment_results(
        "assign-1",
        SimpleNamespace(cookies={main.SESSION_COOKIE: teacher_cookie}, client=SimpleNamespace(host="127.0.0.1")),
    )

    assert result["results"][0]["public_code"] == "K7P"
    assert calls == [
        {
            "url": "https://id-api.example.test/api/teacher/activity-assignments/assign-1/results",
            "headers": {"Authorization": "Bearer teacher-secret"},
            "timeout": 10,
        }
    ]


def test_cors_allows_edutictac_portal(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    cors = next(item for item in main.app.user_middleware if item.cls is CORSMiddleware)

    assert cors.kwargs["allow_origins"] == ["https://edutictac.es"]
    assert cors.kwargs["allow_credentials"] is True
    assert "POST" in cors.kwargs["allow_methods"]


def test_auth_next_url_allows_portal_and_rejects_external(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)

    assert main.auth_next_url("https://edutictac.es/tauler-professorat.html") == (
        "https://edutictac.es/tauler-professorat.html"
    )
    assert main.auth_next_url("https://evil.example/tauler-professorat.html") == "/"
    assert main.auth_next_url("http://edutictac.es/tauler-professorat.html") == "/"


def test_auth_callback_redirects_to_saved_next(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)

    monkeypatch.setattr(main.oidc, "enabled", lambda: True)
    monkeypatch.setattr(
        main.oidc,
        "handle_callback",
        lambda state, code, state_cookie: {"sub": "teacher-sub", "admin": False},
    )
    req = SimpleNamespace(
        cookies={
            main.oidc.OIDC_STATE_COOKIE: "state-cookie",
            main.AUTH_NEXT_COOKIE: "https://edutictac.es/tauler-professorat.html",
        },
        client=SimpleNamespace(host="127.0.0.1"),
    )

    response = main.auth_callback(req, code="code", state="state")

    assert response.headers["location"] == "https://edutictac.es/tauler-professorat.html"
