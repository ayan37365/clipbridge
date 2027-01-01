"""Pytest suite for ClipBridge backend and macOS receiver."""

from __future__ import annotations

import logging
import time

import pytest
from fastapi.testclient import TestClient

import receiver
from server import ClipStore, Settings, TOKEN_HEADER_NAME, create_app, is_http_url

TEST_TOKEN = "test-secret-token-xyz-123456"


def make_client(**overrides) -> TestClient:
    defaults = dict(
        host="127.0.0.1",
        port=8000,
        clip_token=TEST_TOKEN,
        db_path=":memory:",
        max_clips=50,
        max_clip_length=4096,
        max_source_length=64,
        clip_ttl_seconds=86400,
        rate_limit_per_minute=60,
        allowed_origins=("http://localhost:8000", "http://127.0.0.1:8000"),
    )
    defaults.update(overrides)
    app = create_app(Settings(**defaults))
    return TestClient(app)


# --- Health ---


def test_health_no_auth_required() -> None:
    with make_client() as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert resp.headers.get("x-content-type-options") == "nosniff"


# --- Auth ---


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/clip", {"text": "hello"}),
    ("GET", "/clips", None),
    ("GET", "/clips?since=0", None),
])
def test_missing_token_returns_401(method: str, path: str, body: dict | None) -> None:
    with make_client() as client:
        resp = client.request(method, path, json=body)
    assert resp.status_code == 401
    assert resp.headers.get("www-authenticate") == TOKEN_HEADER_NAME


@pytest.mark.parametrize("bad_token", ["wrong", "", "test-secret-token-xyz-123457"])
def test_invalid_token_returns_401_and_does_not_leak_token(
    bad_token: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="clipbridge"):
        with make_client() as client:
            resp = client.post(
                "/clip",
                json={"text": "https://example.com"},
                headers={TOKEN_HEADER_NAME: bad_token},
            )
    assert resp.status_code == 401
    assert TEST_TOKEN not in resp.text
    assert TEST_TOKEN not in caplog.text
    if bad_token:
        assert bad_token not in resp.text
        assert bad_token not in caplog.text


def test_empty_server_token_fails_closed() -> None:
    with make_client(clip_token="") as client:
        resp = client.get("/clips", headers={TOKEN_HEADER_NAME: ""})
        assert resp.status_code == 401
        resp2 = client.post(
            "/clip",
            json={"text": "hello"},
            headers={TOKEN_HEADER_NAME: "anything"},
        )
        assert resp2.status_code == 401


def test_valid_clip_does_not_log_secret_or_content(caplog: pytest.LogCaptureFixture) -> None:
    secret_snippet = "sensitive-one-time-note-999"
    with caplog.at_level(logging.INFO, logger="clipbridge"):
        with make_client() as client:
            resp = client.post(
                "/clip",
                json={"text": secret_snippet, "source": "android"},
                headers={TOKEN_HEADER_NAME: TEST_TOKEN},
            )
    assert resp.status_code == 201
    assert TEST_TOKEN not in caplog.text
    assert secret_snippet not in caplog.text


# --- Validation ---


@pytest.mark.parametrize("bad_payload", [
    {"text": ""},
    {"text": "   \n\t  "},
    {"text": "a" * 4097},
    {"text": "ok", "source": "s" * 65},
    {"text": "ok", "extra_field": "nope"},
    {},
    {"text": 123},
])
def test_clip_validation_rejects_invalid_payloads(bad_payload: dict) -> None:
    with make_client() as client:
        resp = client.post(
            "/clip",
            json=bad_payload,
            headers={TOKEN_HEADER_NAME: TEST_TOKEN},
        )
    assert resp.status_code == 422


def test_clip_accepts_exact_max_length_and_strips_whitespace() -> None:
    exact = "x" * 4096
    with make_client() as client:
        r1 = client.post(
            "/clip",
            json={"text": exact, "source": "  pixel  "},
            headers={TOKEN_HEADER_NAME: TEST_TOKEN},
        )
        assert r1.status_code == 201
        data = r1.json()
        assert data["text"] == exact
        assert data["source"] == "pixel"
        assert data["is_url"] is False
        assert r1.headers.get("cache-control") == "no-store"

        r2 = client.post(
            "/clip",
            json={"text": "  https://example.com/path?a=1\n"},
            headers={TOKEN_HEADER_NAME: TEST_TOKEN},
        )
        assert r2.status_code == 201
        d2 = r2.json()
        assert d2["text"] == "https://example.com/path?a=1"
        assert d2["source"] is None
        assert d2["is_url"] is True


def test_custom_max_clip_length() -> None:
    with make_client(max_clip_length=10) as client:
        headers = {TOKEN_HEADER_NAME: TEST_TOKEN}
        assert client.post("/clip", json={"text": "1234567890"}, headers=headers).status_code == 201
        assert client.post("/clip", json={"text": "12345678901"}, headers=headers).status_code == 422


# --- Storage, Retention, TTL & Polling ---


def test_polling_with_since_and_ordering() -> None:
    with make_client() as client:
        headers = {TOKEN_HEADER_NAME: TEST_TOKEN}
        c1 = client.post("/clip", json={"text": "first"}, headers=headers).json()
        c2 = client.post("/clip", json={"text": "https://example.org"}, headers=headers).json()
        c3 = client.post("/clip", json={"text": "third"}, headers=headers).json()

        all_resp = client.get("/clips?since=0", headers=headers)
        assert all_resp.status_code == 200
        assert all_resp.headers.get("cache-control") == "no-store"
        body = all_resp.json()
        assert [c["id"] for c in body["clips"]] == [c1["id"], c2["id"], c3["id"]]
        assert body["latest_id"] == c3["id"]

        since_resp = client.get(f"/clips?since={c1['id']}", headers=headers).json()
        assert [c["id"] for c in since_resp["clips"]] == [c2["id"], c3["id"]]
        assert since_resp["latest_id"] == c3["id"]

        empty_resp = client.get(f"/clips?since={c3['id']}", headers=headers).json()
        assert empty_resp["clips"] == []
        assert empty_resp["latest_id"] == c3["id"]

        limited_resp = client.get("/clips?since=0&limit=2", headers=headers).json()
        assert [c["id"] for c in limited_resp["clips"]] == [c1["id"], c2["id"]]


def test_negative_since_rejected() -> None:
    with make_client() as client:
        resp = client.get("/clips?since=-1", headers={TOKEN_HEADER_NAME: TEST_TOKEN})
    assert resp.status_code == 422


def test_store_keeps_only_last_n_clips() -> None:
    store = ClipStore(":memory:", max_clips=3, ttl_seconds=3600)
    try:
        for i in range(5):
            store.add(f"clip-{i}", "android", now=1000.0 + i)
        clips, latest_id = store.list_since(0, now=1010.0)
        assert [c["text"] for c in clips] == ["clip-2", "clip-3", "clip-4"]
        assert latest_id == 5
    finally:
        store.close()


def test_store_expires_clips_past_ttl() -> None:
    store = ClipStore(":memory:", max_clips=50, ttl_seconds=60)
    try:
        t0 = time.time() - 120
        store.add("old-clip", "android", now=t0)
        store.add("fresh-clip", "android", now=t0 + 100)
        clips, latest_id = store.list_since(0, now=t0 + 120)
        assert [c["text"] for c in clips] == ["fresh-clip"]
        assert latest_id == 2
    finally:
        store.close()


# --- Rate Limiting ---


def test_rate_limiting_returns_429() -> None:
    with make_client(rate_limit_per_minute=2) as client:
        headers = {TOKEN_HEADER_NAME: TEST_TOKEN}
        assert client.get("/clips", headers=headers).status_code == 200
        assert client.get("/clips", headers=headers).status_code == 200
        blocked = client.get("/clips", headers=headers)
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1
        # Health remains accessible
        assert client.get("/health").status_code == 200


# --- CORS ---


def test_cors_allows_explicit_origin_and_blocks_others() -> None:
    with make_client(allowed_origins=("http://localhost:8000",)) as client:
        allowed = client.options(
            "/clip",
            headers={
                "Origin": "http://localhost:8000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": TOKEN_HEADER_NAME,
            },
        )
        assert allowed.headers.get("access-control-allow-origin") == "http://localhost:8000"

        blocked = client.options(
            "/clip",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": TOKEN_HEADER_NAME,
            },
        )
        assert blocked.headers.get("access-control-allow-origin") is None


def test_cors_wildcard_rejected_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_ORIGINS", "*")
    with pytest.raises(ValueError, match="Wildcard"):
        Settings.from_env()


# --- URL Helper ---


@pytest.mark.parametrize("text,expected", [
    ("https://example.com", True),
    ("http://192.168.1.5:8000/test", True),
    ("javascript:alert(1)", False),
    ("file:///etc/passwd", False),
    ("data:text/html,<h1>hi</h1>", False),
    ("https://example.com with spaces", False),
    ("plain text note", False),
    ("", False),
])
def test_url_detection(text: str, expected: bool) -> None:
    assert is_http_url(text) is expected
    assert receiver.is_safe_http_url(text) is expected


# --- Receiver behavior ---


def test_receiver_deduplicates_and_does_not_auto_copy_or_open() -> None:
    copied: list[str] = []
    opened: list[str] = []
    notified: list[tuple[str, str]] = []
    printed: list[str] = []

    rec = receiver.ClipReceiver(
        auto_copy=False,
        notify=True,
        copy_fn=lambda t: (copied.append(t) or True),
        open_fn=lambda t: (opened.append(t) or True),
        notify_fn=lambda title, msg: (notified.append((title, msg)) or True),
        print_fn=printed.append,
    )

    payload = {
        "clips": [
            {"id": 1, "text": "https://example.com", "source": "android", "created_at": "2027-01-01T00:00:00Z"},
            {"id": 1, "text": "https://example.com", "source": "android", "created_at": "2027-01-01T00:00:00Z"},
        ],
        "latest_id": 1,
    }
    new1 = rec.ingest_response(payload)
    new2 = rec.ingest_response(payload)

    assert len(new1) == 1
    assert new2 == []
    assert rec.since_id == 1
    assert copied == []
    assert opened == []
    assert len(notified) == 1
    assert len(printed) == 1

    # Explicit user action copies / opens
    assert rec.copy_clip() is True
    assert copied == ["https://example.com"]
    assert rec.open_clip() is True
    assert opened == ["https://example.com"]


def test_receiver_auto_copy_opt_in_still_never_auto_opens() -> None:
    copied: list[str] = []
    opened: list[str] = []
    rec = receiver.ClipReceiver(
        auto_copy=True,
        notify=False,
        copy_fn=lambda t: (copied.append(t) or True),
        open_fn=lambda t: (opened.append(t) or True),
        print_fn=lambda _m: None,
    )
    rec.ingest_response({
        "clips": [
            {"id": 4, "text": "https://example.org", "source": "android", "created_at": "2027-01-01T00:00:00Z"}
        ],
        "latest_id": 4,
    })
    assert copied == ["https://example.org"]
    assert opened == []


def test_receiver_refuses_to_open_non_http_url() -> None:
    opened: list[str] = []
    rec = receiver.ClipReceiver(
        auto_copy=False,
        notify=False,
        open_fn=lambda t: (opened.append(t) or True),
        print_fn=lambda _m: None,
    )
    rec.ingest_response({
        "clips": [
            {"id": 2, "text": "javascript:alert(1)", "source": "android", "created_at": "2027-01-01T00:00:00Z"}
        ],
        "latest_id": 2,
    })
    assert rec.open_clip(2) is False
    assert opened == []
