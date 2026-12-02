import hashlib
import json

import pytest

from deploy.vps import promote_cascade as promotion


@pytest.mark.parametrize(
    ("state", "apply"), [("preview", False), ("public", True), ("staged", True)]
)
@pytest.mark.parametrize("after", [None, 9])
def test_public_promotion_refuses_unowned_stage_and_does_not_write_on_plan_or_repeat(
    monkeypatch, state, apply, after
):
    raw = json.dumps(
        dict(
            route_id=10,
            hostname="de.notes.example.org",
            exit_ipv4="8.8.8.8",
            body_sha256="0" * 64,
            transits=[dict(name="relay", ipv4="1.1.1.1", port=24450)],
        )
    ).encode()
    digest = hashlib.sha256(raw).hexdigest()

    def ssh(host, cmd):
        if (
            isinstance(cmd, list)
            and (promotion.ADD_META if after else promotion.META) in cmd
        ):
            assert cmd[-1] == str(after or 29)
            return json.dumps(
                [
                    35,
                    "8.8.4.4",
                    39,
                    "Germany | Frankfurt",
                    "DE",
                    "de.notes.example.org",
                    "http://8.8.8.8:8444",
                    "9.9.9.9",
                    digest,
                    *([29, 38] if after else []),
                ]
            ).encode()
        if isinstance(cmd, list) and cmd[0] == "docker":
            return (
                hashlib.sha256(
                    (
                        promotion.HERE.parents[1]
                        / "bot/src/services/cascade_service.py"
                    ).read_bytes()
                )
                .hexdigest()
                .encode()
            )
        if isinstance(cmd, list) and "manifest.json" in cmd[-1]:
            return raw
        if isinstance(cmd, str) and cmd.startswith("test ! -e "):
            return b""
        pytest.fail(f"unexpected deployment action {cmd!r}")

    checked = []

    def worker(_ssh, _host, path, args, **kw):
        if path.name == "exit_check.py":
            checked.append("listener")
            return b""
        assert args[0] == "status"
        meta = json.loads(args[1])
        assert meta["source"] == 29 and meta.get("after_route") == after
        if after:
            assert meta["anchor_exit"] == 38
        return state.encode()

    monkeypatch.setattr(promotion, "worker", worker)
    monkeypatch.setattr(promotion, "verify_https", lambda *_: checked.append("path"))
    monkeypatch.setattr(promotion, "verify_rpc", lambda *_: checked.append("route"))
    args = (
        ssh,
        dict(control="c", entry="8.8.4.4", entry_name="notes.example.org"),
        10,
        None if after else 29,
        apply,
    )
    if state == "staged":
        with pytest.raises(RuntimeError, match="without rollback receipt"):
            promotion.promote(*args, after_route=after)
    else:
        promotion.promote(*args, after_route=after)
    assert checked == ["listener", "path", "route"]
