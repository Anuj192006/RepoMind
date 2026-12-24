"""Visitors must never see each other's repositories. Until ADR 0008 one index was shared:
an upload replaced what every visitor saw, and anyone could reset it."""

from __future__ import annotations

import gc

import pytest

from conftest import upload

SESSION = "X-RepoMind-Session"
ALICE = {"alice/secrets.py": "def rotate_alice_key():\n    return 'alice-only'\n"}
BOB = {"bob/billing.py": "def charge_bob_card():\n    return 'bob-only'\n"}


def _session(client, files, **kwargs) -> dict:
    response = upload(client, files, **kwargs)
    assert response.status_code == 200, response.text
    return {SESSION: response.json()["session"]}


def _search(client, query, headers=None):
    return client.post("/api/search", json={"query": query}, headers=headers or {})


def _everything_visible(client, headers) -> str:
    """All a caller can get out of the API without guessing a path."""
    parts = [client.get(url, headers=headers).text for url in ("/api/repo", "/api/tree", "/api/health")]
    parts += [_search(client, query, headers).text for query in ("rotate alice key", "charge bob card", "return")]
    return " ".join(parts)


def test_two_visitors_and_the_demo_are_isolated(make_client):
    client = make_client()
    alice, bob = _session(client, ALICE), _session(client, BOB)
    assert alice != bob

    assert "alice-only" in _everything_visible(client, alice)
    assert "bob-only" in _everything_visible(client, bob)
    assert "bob" not in _everything_visible(client, alice).replace("charge bob card", "")
    assert "alice" not in _everything_visible(client, bob)
    assert "alice-only" not in _everything_visible(client, {}) and "bob-only" not in _everything_visible(client, {})

    # Knowing another visitor's path does not help either.
    for headers in (bob, {}):
        assert client.get("/api/file-content", params={"path": "secrets.py"}, headers=headers).status_code == 404
    assert client.get("/api/file-content", params={"path": "secrets.py"}, headers=alice).status_code == 200


def test_uploads_do_not_change_the_demo(make_client):
    client = make_client()
    before = client.get("/api/repo").json(), _search(client, "blueprint").json()
    _session(client, ALICE)
    assert (client.get("/api/repo").json(), _search(client, "blueprint").json()) == before
    assert before[0]["source"] == "demo"


@pytest.mark.parametrize("token", ["guess", "0" * 43])
def test_an_unknown_token_gets_nothing_and_is_never_adopted(make_client, token):
    """If an upload kept a token the client made up, an attacker could hand someone a
    token and later read what they uploaded."""
    client = make_client()
    for url in ("/api/repo", "/api/tree", "/api/file-content?path=a.py"):
        assert client.get(url, headers={SESSION: token}).status_code == 410
    assert _search(client, "x", {SESSION: token}).status_code == 410
    assert _session(client, ALICE, session=token)[SESSION] != token
    assert client.get("/api/repo", headers={SESSION: token}).status_code == 410


def test_tokens_are_not_exposed(make_client):
    client = make_client()
    session = _session(client, ALICE)
    assert session[SESSION] not in client.get("/api/health").text
    assert len(session[SESSION]) >= 43  # 256 bits


def test_a_new_upload_replaces_the_visitors_own_repository(make_client):
    client = make_client()
    alice = _session(client, ALICE)
    old_files = client.app.state.service.visitors.get(alice[SESSION]).temp_dir
    assert _session(client, BOB, session=alice[SESSION]) == alice
    assert client.get("/api/repo", headers=alice).json()["name"] == "bob"
    assert client.get("/api/health").json()["visitor_repos"]["loaded"] == 1
    assert not old_files.exists()


def test_a_failed_upload_keeps_the_visitors_previous_repository(make_client):
    client = make_client()
    alice = _session(client, ALICE)
    assert upload(client, b"not a zip", session=alice[SESSION]).status_code == 400
    assert client.get("/api/repo", headers=alice).json()["name"] == "alice"


def test_a_refused_upload_does_not_stay_in_memory(make_client):
    """The exception's traceback used to keep the partial index alive until the garbage
    collector ran, so each refused upload added up to a full budget of chunks."""
    client = make_client(budget_chunks=20)
    too_big = {f"r/f{i}.py": f"def refused_{i}():\n    return {i}\n" for i in range(40)}
    gc.collect()
    gc.disable()
    try:
        assert upload(client, too_big).status_code == 413
        left = [o for o in gc.get_objects() if type(o) is dict and str(o.get("symbol_name")).startswith("refused_")]
    finally:
        gc.enable()
    assert left == []


def test_least_recently_used_repository_is_unloaded_when_memory_is_needed(make_client):
    client = make_client(budget_chunks=2)
    alice, bob = _session(client, ALICE), _session(client, BOB)
    alice_files = client.app.state.service.visitors.get(alice[SESSION]).temp_dir
    _search(client, "x", bob)
    _search(client, "x", alice)  # alice is now the more recent of the two

    carol = _session(client, {"carol/c.py": "def carol():\n    pass\n"})
    gone = client.get("/api/repo", headers=bob)
    assert gone.status_code == 410
    assert "Upload it again" in gone.json()["detail"]
    assert client.get("/api/repo", headers=alice).status_code == 200
    assert client.get("/api/repo", headers=carol).status_code == 200
    assert client.get("/api/repo").status_code == 200  # the demo is never unloaded

    client.delete("/api/repo", headers=alice)
    assert client.get("/api/repo", headers=alice).status_code == 410
    assert not alice_files.exists()


def test_unloading_needs_the_token_and_cannot_touch_others_or_the_demo(make_client):
    client = make_client()
    alice = _session(client, ALICE)
    assert client.delete("/api/repo").status_code == 204
    assert client.delete("/api/repo", headers={SESSION: "guess"}).status_code == 204
    assert client.get("/api/repo", headers=alice).status_code == 200
    assert client.get("/api/repo").status_code == 200


@pytest.mark.parametrize("url", ["/api/reset", "/reset"])
def test_no_visitor_can_reset_the_server(client, url):
    assert client.get(url).status_code == 404


def test_repository_name_comes_from_the_wrapper_directory_or_the_file_name(make_client):
    client = make_client()
    assert upload(client, ALICE).json()["repo"]["name"] == "alice"
    flat = {"a.py": "def a():\n    pass\n", "b.py": "def b():\n    pass\n"}
    assert upload(client, flat, name="my-app.zip").json()["repo"]["name"] == "my-app"


def test_shutdown_deletes_every_file(make_client):
    client = make_client()
    alice = _session(client, ALICE)
    service = client.app.state.service
    directories = [service.demo.temp_dir, service.visitors.get(alice[SESSION]).temp_dir]
    assert all(directory.exists() for directory in directories)
    service.close()
    assert not any(directory.exists() for directory in directories)
