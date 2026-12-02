"""Inline keyboard builders and small display helpers for the admin panel."""

from collections import Counter
from itertools import zip_longest

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.models import Plan, Server, User
from src.services import SubscriptionService

DISABLED_SERVERS_PAGE_SIZE = 10
DISABLED_SERVERS_PREFIX = "admin_servers_off:"
SERVERS_NOOP = "admin_servers_noop"


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Статистика", callback_data="admin_stats")],
            [InlineKeyboardButton(text="Серверы", callback_data="admin_servers")],
            [InlineKeyboardButton(text="Тарифы", callback_data="admin_plans")],
            [InlineKeyboardButton(text="Пользователи", callback_data="admin_users")],
            [InlineKeyboardButton(text="Продлить всем активным", callback_data="admin_bulk_extend_active_start")],
            [InlineKeyboardButton(text="Скачать бекапп", callback_data="admin_download_db")],
        ]
    )


def admin_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Назад в админку", callback_data="admin_back")]]
    )


def admin_stats_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Обновить", callback_data="admin_stats")],
            [InlineKeyboardButton(text="Назад в админку", callback_data="admin_back")],
        ]
    )


def build_duplicate_name_keys(servers: list[Server]) -> set[str]:
    # Key on the full display name so two identically named nodes — e.g. an old
    # inactive Germany | Frankfurt and a new one — both get the №id suffix.
    counts = Counter(SubscriptionService.server_display_name(server).casefold() for server in servers)
    return {name for name, count in counts.items() if count > 1}


def admin_server_label(server: Server, duplicate_name_keys: set[str] | None = None) -> str:
    label = SubscriptionService.server_display_name(server)
    if duplicate_name_keys and label.casefold() in duplicate_name_keys:
        label += f" №{server.id}"
    statuses = []
    if server.preview_only:
        statuses.append("Preview")
    if server.hidden_from_subscription:
        statuses.append("скрыт")
    return f"{label} ({', '.join(statuses)})" if statuses else label


def _server_list_button(server: Server, duplicate_name_keys: set[str]) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=admin_server_label(server, duplicate_name_keys), callback_data=f"admin_server_manage:{server.id}"
    )


def server_list_keyboard(servers: list[Server], *, disabled_page: int | None = None) -> InlineKeyboardMarkup:
    duplicate_name_keys = build_duplicate_name_keys(servers)
    disabled = [server for server in servers if not server.is_active]
    rows: list[list[InlineKeyboardButton]] = []
    if disabled_page is None:
        active = [server for server in servers if server.is_active]
        if active:
            entries = [
                _server_list_button(server, duplicate_name_keys) for server in active if server.node_role == "entry"
            ]
            # Ordinary direct nodes have role `both`; show them once, with exits.
            exits = [
                _server_list_button(server, duplicate_name_keys) for server in active if server.node_role != "entry"
            ]
            rows.append([InlineKeyboardButton(text=title, callback_data=SERVERS_NOOP) for title in ("Вход", "Выход")])
            placeholder = InlineKeyboardButton(text="-", callback_data=SERVERS_NOOP)
            rows.extend([entry, exit_] for entry, exit_ in zip_longest(entries, exits, fillvalue=placeholder))
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"Отключённые локации ({len(disabled)})",
                    callback_data=f"{DISABLED_SERVERS_PREFIX}0",
                )
            ]
        )
    else:
        size = DISABLED_SERVERS_PAGE_SIZE
        last = max(0, (len(disabled) - 1) // size)
        page = min(max(0, disabled_page), last)
        start = page * size
        locations = disabled[start : start + size]
        rows.extend([_server_list_button(server, duplicate_name_keys)] for server in locations)
        span = f"{start + 1}-{start + len(locations)}" if locations else "0-0"
        rows.append(
            [
                InlineKeyboardButton(
                    text="<", callback_data=f"{DISABLED_SERVERS_PREFIX}{page - 1}" if page > 0 else SERVERS_NOOP
                ),
                InlineKeyboardButton(text=span, callback_data=SERVERS_NOOP),
                InlineKeyboardButton(
                    text=">", callback_data=f"{DISABLED_SERVERS_PREFIX}{page + 1}" if page < last else SERVERS_NOOP
                ),
            ]
        )
        rows.append([InlineKeyboardButton(text="К активным локациям", callback_data="admin_servers")])
    rows.append([InlineKeyboardButton(text="Назад в админку", callback_data="admin_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def server_manage_keyboard(server: Server, *, disabled_page: int = 0) -> InlineKeyboardMarkup:
    active_text = "Включить локацию" if not server.is_active else "Отключить локацию"
    toggle_text = "Сделать доступным всем" if server.access_mode == "restricted" else "Ограничить доступ"
    hide_text = "Вернуть в выдачу подписки" if server.hidden_from_subscription else "Убрать из выдачи подписки"
    preview_text = "Открыть всем (снять превью)" if server.preview_only else "Сделать превью (только тестерам)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=active_text, callback_data=f"admin_server_active_toggle:{server.id}")],
            [InlineKeyboardButton(text=toggle_text, callback_data=f"admin_server_toggle:{server.id}")],
            [InlineKeyboardButton(text=hide_text, callback_data=f"admin_server_hide_toggle:{server.id}")],
            [InlineKeyboardButton(text=preview_text, callback_data=f"admin_server_preview_toggle:{server.id}")],
            [InlineKeyboardButton(text="Пул IPv4", callback_data=f"admin_server_ipv4_edit:{server.id}")],
            [InlineKeyboardButton(text="Доступ к Gemini", callback_data=f"gemini:open:{server.id}")],
            [
                InlineKeyboardButton(
                    text="Разрешить пользователю", callback_data=f"admin_server_allow_start:{server.id}"
                )
            ],
            [InlineKeyboardButton(text="Забрать доступ", callback_data=f"admin_server_revoke_start:{server.id}")],
            [
                InlineKeyboardButton(
                    text="К списку серверов",
                    callback_data="admin_servers" if server.is_active else f"{DISABLED_SERVERS_PREFIX}{disabled_page}",
                )
            ],
        ]
    )


def users_lookup_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Назад в админку", callback_data="admin_back")]]
    )


def plan_list_keyboard(plans: list[Plan]) -> InlineKeyboardMarkup:
    rows = []
    for plan in plans:
        price = " / ".join(
            part
            for part in (
                f"{plan.stars_price} ⭐" if plan.stars_price else "",
                f"{plan.rub_price}₽" if plan.rub_price else "",
            )
            if part
        )
        base_mark = "⭐ " if plan.is_base else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{base_mark}ID {plan.id}: {plan.days} дн ({price})",
                    callback_data=f"admin_plan_show:{plan.id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="Создать тариф", callback_data="admin_plan_create")])
    rows.append([InlineKeyboardButton(text="Назад в админку", callback_data="admin_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plan_detail_keyboard(plan_id: int, is_base: bool = False) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="Изменить цены", callback_data=f"admin_plan_edit:{plan_id}")]]
    # Nothing to press when it is already the base — there is no "unset", because
    # a catalogue with no reference plan has nothing to compare against.
    if not is_base:
        rows.append([InlineKeyboardButton(text="Сделать базовым", callback_data=f"admin_plan_base:{plan_id}")])
    rows.append([InlineKeyboardButton(text="Удалить тариф", callback_data=f"admin_plan_delete:{plan_id}")])
    rows.append([InlineKeyboardButton(text="Назад к тарифам", callback_data="admin_plans")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def user_manage_keyboard(user: User, has_active_subscription: bool) -> InlineKeyboardMarkup:
    issue_text = "Продлить подписку" if has_active_subscription else "Выдать подписку"
    ban_text = "Разбанить" if user.is_banned else "Забанить"
    rows = [
        [InlineKeyboardButton(text=issue_text, callback_data=f"admin_user_issue_start:{user.tg_id}")],
        [InlineKeyboardButton(text="Выдать навсегда", callback_data=f"admin_user_issue_lifetime_start:{user.tg_id}")],
        [InlineKeyboardButton(text="Удалить подписку", callback_data=f"admin_user_revoke_prompt:{user.tg_id}")],
        [InlineKeyboardButton(text="Лимит подключений", callback_data=f"admin_user_connlimit:{user.tg_id}")],
        [InlineKeyboardButton(text=ban_text, callback_data=f"admin_user_toggle_ban:{user.tg_id}")],
        [InlineKeyboardButton(text="Другой пользователь", callback_data="admin_users")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def user_conn_limit_keyboard(tg_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="Без лимита (∞)", callback_data=f"admin_user_connlimit_set:{tg_id}:0")],
        [InlineKeyboardButton(text="Задать число", callback_data=f"admin_user_connlimit_custom:{tg_id}")],
        [InlineKeyboardButton(text="Назад", callback_data=f"admin_user_show:{tg_id}")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirmation_keyboard(confirm_data: str, cancel_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Подтвердить", callback_data=confirm_data),
                InlineKeyboardButton(text="Отмена", callback_data=cancel_data),
            ]
        ]
    )


def cancel_keyboard(callback_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Отмена", callback_data=callback_data)]])
