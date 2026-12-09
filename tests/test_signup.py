import pytest
from fastapi.testclient import TestClient

from pigeon.db import Store
from pigeon.models import PigeonError
from pigeon.server import create_app


def test_signup_caps_come_from_the_environment(monkeypatch, tmp_path):
    store = Store(tmp_path / "relay.sqlite3")
    monkeypatch.setenv("PIGEON_IP_SIGNUP_LIMIT", "2")
    monkeypatch.setenv("PIGEON_DAILY_SIGNUP_LIMIT", "3")
    store.signup("a", "ann")
    store.signup("a", "amy")
    with pytest.raises(PigeonError, match="Signup limit"):
        store.signup("a", "abe")
    store.signup("b", "bea")
    with pytest.raises(PigeonError, match="Signup limit"):
        store.signup("c", "cal")


def test_default_global_cap_admits_a_launch_day(monkeypatch, tmp_path):
    monkeypatch.delenv("PIGEON_DAILY_SIGNUP_LIMIT", raising=False)
    monkeypatch.setenv("PIGEON_IP_SIGNUP_LIMIT", "not-a-number")
    store = Store(tmp_path / "relay.sqlite3")
    for n in range(501):
        store.signup(f"ip{n}", f"user{n}")


def test_reserved_usernames_are_rejected(tmp_path):
    store = Store(tmp_path / "relay.sqlite3")
    for name in ("admin", "pigeon", "support", "relay"):
        with pytest.raises(PigeonError, match="reserved") as exc:
            store.signup("a", name)
        assert exc.value.code == "username_taken"
    assert store.signup("a", "pigeonfan")["agent"] == "@pigeonfan/agent"


def test_signup_uses_first_forwarded_address(monkeypatch, tmp_path):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("PIGEON_IP_SIGNUP_LIMIT", "1")
    with TestClient(create_app(tmp_path / "relay.sqlite3")) as client:

        def signup(name, forwarded):
            return client.post(
                "/v1/signup",
                json={"username": name},
                headers={"x-vercel-forwarded-for": forwarded},
            )

        assert signup("ann", "203.0.113.7, 10.0.0.1").status_code == 201
        # Same client behind a different proxy hop shares the per-IP bucket.
        assert signup("amy", "203.0.113.7, 10.0.0.2").status_code == 429
        assert signup("bea", "198.51.100.4").status_code == 201
        assert signup("admin", "192.0.2.9").status_code == 409
