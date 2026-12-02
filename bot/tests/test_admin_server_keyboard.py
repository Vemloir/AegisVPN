"""Admin server card keyboard: the location ON/OFF (is_active) toggle and the
access-mode (public/restricted) toggle. Disabling a location is the clean
decommission path for a node we stopped paying for — it must be reachable from
the card and labelled by current state."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.handlers.admin import servers
from src.handlers.admin.keyboards import SERVERS_NOOP, server_list_keyboard, server_manage_keyboard
from src.models import Server


def _server(**kwargs) -> Server:
    base = {
        "id": 5,
        "name": "Testland",
        "flag": "\U0001f1ec\U0001f1f7",
        "host": "h",
        "port": 443,
        "public_key": "p",
        "short_id": "s",
        "access_mode": "public",
        "is_active": True,
    }
    base.update(kwargs)
    return Server(**base)


def _callbacks(kb) -> list[str]:
    return [btn.callback_data for row in kb.inline_keyboard for btn in row]


def _texts(kb) -> list[str]:
    return [btn.text for row in kb.inline_keyboard for btn in row]


def test_active_server_card_offers_disable_toggle():
    kb = server_manage_keyboard(_server(is_active=True))
    cbs = _callbacks(kb)
    # The active toggle is the first, most prominent action.
    assert cbs[0] == "admin_server_active_toggle:5"
    assert _texts(kb)[0] == "Отключить локацию"
    # The access-mode toggle is still present and distinct.
    assert "admin_server_toggle:5" in cbs
    assert "admin_server_ipv4_edit:5" in cbs


def test_inactive_server_card_offers_enable_toggle():
    kb = server_manage_keyboard(_server(is_active=False))
    assert _callbacks(kb)[0] == "admin_server_active_toggle:5"
    assert _texts(kb)[0] == "Включить локацию"
    assert _callbacks(server_manage_keyboard(_server(is_active=False), disabled_page=2))[-1] == "admin_servers_off:2"


def test_access_toggle_label_follows_mode():
    assert _texts(server_manage_keyboard(_server(access_mode="public")))[1] == "Ограничить доступ"
    assert _texts(server_manage_keyboard(_server(access_mode="restricted")))[1] == "Сделать доступным всем"


def test_active_servers_are_grouped_into_two_columns_and_disabled_are_separate():
    entry = _server(id=1, name="Moscow", node_role="entry", hidden_from_subscription=True, preview_only=True)
    exit_ = _server(id=2, name="Frankfurt", node_role="exit")
    both = _server(id=3, name="Stockholm", node_role="both")
    off = _server(id=4, name="Stockholm", is_active=False, node_role="both")
    kb = server_list_keyboard([entry, exit_, both, off])
    assert [[button.text for button in row] for row in kb.inline_keyboard] == [
        ["Вход", "Выход"],
        ["Moscow (Preview, скрыт)", "Frankfurt"],
        ["-", "Stockholm №3"],
        ["Отключённые локации (1)"],
        ["Назад в админку"],
    ]
    assert _callbacks(kb) == [
        SERVERS_NOOP,
        SERVERS_NOOP,
        "admin_server_manage:1",
        "admin_server_manage:2",
        SERVERS_NOOP,
        "admin_server_manage:3",
        "admin_servers_off:0",
        "admin_back",
    ]


@pytest.mark.parametrize(
    ("page", "ids", "span", "prev", "next_"),
    [
        (-1, range(1, 11), "1-10", SERVERS_NOOP, "admin_servers_off:1"),
        (1, range(11, 21), "11-20", "admin_servers_off:0", "admin_servers_off:2"),
        (9, range(21, 24), "21-23", "admin_servers_off:1", SERVERS_NOOP),
    ],
)
def test_disabled_servers_are_paginated_in_groups_of_ten(page, ids, span, prev, next_):
    active = _server(id=24, name="Testland", node_role="exit")
    disabled = [_server(id=i, is_active=False) for i in range(1, 24)]
    kb = server_list_keyboard([active, *disabled], disabled_page=page)
    assert _texts(kb)[:-5] == [f"Testland №{i}" for i in ids]
    assert _callbacks(kb)[:-5] == [f"admin_server_manage:{i}" for i in ids]
    pager = kb.inline_keyboard[-3]
    assert [b.text for b in pager] == ["<", span, ">"]
    assert [b.callback_data for b in pager] == [prev, SERVERS_NOOP, next_]
    assert _callbacks(kb)[-2:] == ["admin_servers", "admin_back"]


def test_empty_disabled_page_only_has_navigation():
    kb = server_list_keyboard([_server(node_role="entry")], disabled_page=10)
    assert _texts(kb) == ["<", "0-0", ">", "К активным локациям", "Назад в админку"]
    assert _callbacks(kb)[:3] == [SERVERS_NOOP] * 3


async def test_disabled_pager_callback_keeps_admin_check(monkeypatch):
    monkeypatch.setattr(servers, "is_admin", lambda _: False)
    call = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock(), data="admin_servers_off:2")
    state = SimpleNamespace(clear=AsyncMock())
    await servers.cq_admin_servers_disabled(call, state)
    state.clear.assert_not_awaited()
    call.answer.assert_awaited_once_with("Доступ запрещён", show_alert=True)
