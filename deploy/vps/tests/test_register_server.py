import sqlite3
import sys

import pytest
from deploy.vps import register_external_server as register
from deploy.vps import resync_server_by_id as resync


@pytest.fixture
def node_db(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE servers (
                id INTEGER PRIMARY KEY, name TEXT, flag TEXT, host TEXT, port INTEGER,
                public_key TEXT, short_id TEXT, agent_url TEXT, agent_token TEXT,
                access_mode TEXT, subscription_group TEXT, is_active INTEGER,
                tcp_port INTEGER, country_code TEXT, display_order INTEGER,
                control_mode TEXT, control_token_hash TEXT, control_cert_fingerprint TEXT,
                created_at TEXT, hidden_from_subscription INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE subscriptions (
                id INTEGER PRIMARY KEY, user_id INTEGER, client_uuid TEXT, is_active INTEGER
            );
            CREATE TABLE server_access_grants (server_id INTEGER, user_id INTEGER);
            CREATE TABLE devices (
                id INTEGER, uuid TEXT, subscription_id INTEGER, is_active INTEGER, is_suspended INTEGER
            );
            CREATE TABLE subscription_servers (
                subscription_id INTEGER, server_id INTEGER, is_synced INTEGER, created_at TEXT,
                PRIMARY KEY(subscription_id, server_id)
            );
        """)
    monkeypatch.setattr(register, "DB_PATH", db)
    monkeypatch.setattr(resync, "DB_PATH", db)
    values = {
        "SERVER_NAME": "Germany | Frankfurt", "SERVER_FLAG": "DE",
        "SERVER_HOST": "192.0.2.10", "SERVER_PORT": "443",
        "PUBLIC_KEY": "test-public-key", "SHORT_ID": "test-short-id",
        "AGENT_URL": "http://192.0.2.10:8444", "AGENT_TOKEN": "test-only-token",
        "HIDDEN_FROM_SUBSCRIPTION": "1",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return db


def test_registration_can_stage_a_location_hidden_then_publish_it(node_db, monkeypatch):
    db = node_db
    register.main()
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT id,hidden_from_subscription FROM servers").fetchone()
    assert row[1] == 1
    monkeypatch.delenv("HIDDEN_FROM_SUBSCRIPTION")
    register.main()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id,hidden_from_subscription FROM servers").fetchall() == [(row[0], 0)]


def test_guarded_registration_never_updates_a_matching_host_or_agent(node_db, monkeypatch):
    register.main()
    monkeypatch.setenv("REQUIRE_NEW_SERVER", "1")
    monkeypatch.setenv("SERVER_NAME", "Different name")
    monkeypatch.setenv("PUBLIC_KEY", "different-key")
    with pytest.raises(SystemExit, match="existing host or agent URL"):
        register.main()
    with sqlite3.connect(node_db) as conn:
        assert conn.execute("SELECT name, public_key FROM servers").fetchall() == [
            ("Germany | Frankfurt", "test-public-key"),
        ]


def test_restricted_node_pushes_only_granted_identities(node_db, monkeypatch):
    monkeypatch.setenv("ACCESS_MODE", "restricted")
    monkeypatch.setenv("CONTROL_MODE", "observe")
    monkeypatch.setenv("SERVER_FLAG", "")
    with sqlite3.connect(node_db) as conn:
        conn.executescript("""
            INSERT INTO subscriptions VALUES (1, 10, 'granted', 1), (2, 20, 'denied', 1);
            INSERT INTO devices VALUES (3, 'granted-device', 1, 1, 0), (4, 'denied-device', 2, 1, 0);
        """)
    sent = []
    monkeypatch.setattr(register, "add_client", lambda _url, _token, uuid, _email: sent.append(uuid) or True)
    register.main()
    assert not sent
    with sqlite3.connect(node_db) as conn:
        server_id, flag = conn.execute("SELECT id, flag FROM servers").fetchone()
        assert flag == ""
        assert conn.execute("SELECT COUNT(*) FROM subscription_servers").fetchone() == (0,)
        conn.execute("INSERT INTO server_access_grants VALUES (?, 10)", (server_id,))
    register.main()
    assert sent == ["granted", "granted-device"]

    sent.clear()
    monkeypatch.setattr(sys, "argv", ["resync_server_by_id.py", str(server_id)])
    monkeypatch.setattr(resync, "post_json", lambda _url, _token, body: (200, sent.append(body["uuid"]) or ""))
    assert resync.main() == 0
    assert sent == ["granted", "granted-device"]
