from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.core.ipv4_pool import parse_ipv4_pool
from src.handlers.admin import servers
from src.handlers.admin.states import AdminStates
from src.models import Base, Server


def test_pool_parser_preserves_primary_and_order():
    assert parse_ipv4_pool(" 45.8.146.199, 195.133.11.5\n 1.1.1.1 ") == [
        "45.8.146.199",
        "195.133.11.5",
        "1.1.1.1",
    ]
    assert parse_ipv4_pool(" - ") == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "45.8.146.199 45.8.146.199",
        "example.com",
        "1.1.1.1:443",
        "1.1.1.1/32",
        "::1",
        "10.0.0.1",
        "100.64.0.1",
        "127.0.0.1",
        "0.0.0.0",
        "224.0.0.1",
        ", ".join(f"1.1.1.{i}" for i in range(1, 12)),
    ],
)
def test_pool_parser_rejects_invalid_lists(value):
    with pytest.raises(ValueError):
        parse_ipv4_pool(value)


async def test_pool_confirm_is_scoped_and_does_not_reprovision_server(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(servers, "is_admin", lambda user: user == 1)
    monkeypatch.setattr(servers, "async_session_maker", maker)
    monkeypatch.setattr(servers, "render_server_details", AsyncMock(return_value=None))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as session:
            row = Server(
                name="Location",
                flag="SE",
                host="48.102.166.199",
                port=443,
                public_key="pk",
                short_id="sid",
                agent_url="http://old-agent",
                agent_token="token",
                desired_generation=12,
            )
            session.add(row)
            await session.commit()
            id_ = row.id

        data = {"server_id": id_}

        async def update(**values):
            data.update(values)

        state = SimpleNamespace(
            get_data=AsyncMock(side_effect=lambda: dict(data)),
            update_data=AsyncMock(side_effect=update),
            clear=AsyncMock(),
            set_state=AsyncMock(),
        )
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=1), text="45.8.146.199, 195.133.11.5", answer=AsyncMock()
        )
        await servers.msg_admin_server_ipv4_pool(message, state)
        state.set_state.assert_awaited_once_with(AdminStates.confirming_server_ipv4_pool)
        confirmation = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

        async def current():
            async with maker() as s:
                return await s.get(Server, id_)

        assert (await current()).xhttp_ipv4_pool is None
        wrong = SimpleNamespace(
            from_user=SimpleNamespace(id=1), data=f"admin_server_ipv4_save:{id_}:00000000", answer=AsyncMock()
        )
        data["ipv4_nonce"] = "12345678"
        await servers.cq_admin_server_ipv4_save(wrong, state)
        wrong.answer.assert_awaited_once_with("Этот черновик неактуален", show_alert=True)
        assert (await current()).xhttp_ipv4_pool is None

        data["ipv4_nonce"] = confirmation.rsplit(":", 1)[1]
        call = SimpleNamespace(from_user=SimpleNamespace(id=2), data=confirmation, answer=AsyncMock())
        await servers.cq_admin_server_ipv4_save(call, state)
        call.answer.assert_awaited_once_with("Доступ запрещён", show_alert=True)
        assert (await current()).xhttp_ipv4_pool is None

        call.from_user.id = 1
        call.answer.reset_mock()
        await servers.cq_admin_server_ipv4_save(call, state)
        call.answer.assert_awaited_once_with("Пул IPv4 сохранён")
        node = await current()
        assert node.xhttp_ipv4_pool == ["45.8.146.199", "195.133.11.5"]
        assert (node.host, node.port, node.agent_url, node.public_key, node.short_id, node.desired_generation) == (
            "48.102.166.199",
            443,
            "http://old-agent",
            "pk",
            "sid",
            12,
        )
        message.text = "-"
        await servers.msg_admin_server_ipv4_pool(message, state)
        call.data = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await servers.cq_admin_server_ipv4_save(call, state)
        assert (await current()).xhttp_ipv4_pool is None
    finally:
        await engine.dispose()
