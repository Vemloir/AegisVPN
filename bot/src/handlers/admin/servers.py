"""Server management: list, access mode toggle, per-user access grants."""

from secrets import token_hex

from aiogram import F, Router, html
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.orm import load_only

from src.core.config import settings
from src.core.database import async_session_maker
from src.core.ipv4_pool import MAX_IPV4_POOL_SIZE, parse_ipv4_pool
from src.models import Server, User
from src.services import ServerAccessService

from .common import is_admin
from .keyboards import (
    DISABLED_SERVERS_PREFIX,
    SERVERS_NOOP,
    admin_server_label,
    confirmation_keyboard,
    server_list_keyboard,
)
from .rendering import render_server_details
from .states import AdminStates

router = Router()


async def _show_server_list(call: CallbackQuery, state: FSMContext, *, disabled_page: int | None = None):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    await state.clear()
    async with async_session_maker() as session:
        # Include names from both views to keep the same IDs on duplicates,
        # without loading credentials or access-grant data into the list view.
        servers = list(
            await session.scalars(
                select(Server)
                .options(
                    load_only(
                        Server.id,
                        Server.name,
                        Server.is_active,
                        Server.node_role,
                        Server.hidden_from_subscription,
                        Server.preview_only,
                    )
                )
                .order_by(Server.id)
            )
        )

    if disabled_page is None:
        text = html.bold("Серверы")
        if not any(server.is_active for server in servers):
            text += "\n\nАктивных локаций нет."
    else:
        text = html.bold("Отключённые локации")
        count = sum(not server.is_active for server in servers)
        text += f"\n\nВсего: {count}." if count else "\n\nОтключённых локаций нет."
    await call.message.edit_text(  # type: ignore[union-attr]
        text,
        parse_mode="HTML",
        reply_markup=server_list_keyboard(servers, disabled_page=disabled_page),
    )
    await call.answer()


@router.callback_query(F.data == "admin_servers")
async def cq_admin_servers(call: CallbackQuery, state: FSMContext):
    await _show_server_list(call, state)


@router.callback_query(F.data.regexp(rf"^{DISABLED_SERVERS_PREFIX}[0-9]{{1,9}}$"))
async def cq_admin_servers_disabled(call: CallbackQuery, state: FSMContext):
    assert call.data is not None
    await _show_server_list(call, state, disabled_page=int(call.data.removeprefix(DISABLED_SERVERS_PREFIX)))


@router.callback_query(F.data == SERVERS_NOOP)
async def cq_admin_servers_noop(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return
    await call.answer()


@router.callback_query(F.data.startswith("admin_server_manage:"))
async def cq_admin_server_manage(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    await state.clear()
    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    rendered = await render_server_details(server_id)
    if rendered is None:
        await call.answer("Сервер не найден", show_alert=True)
        return

    text, keyboard = rendered
    await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)  # type: ignore
    await call.answer()


@router.callback_query(F.data.regexp(r"^admin_server_ipv4_edit:[0-9]{1,18}$"))
async def cq_admin_server_ipv4_edit(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    assert call.data is not None
    server_id = int(call.data.rsplit(":", 1)[1])
    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
    if server is None:
        await call.answer("Сервер не найден", show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminStates.waiting_server_ipv4_pool)
    await state.update_data(server_id=server_id)
    pool = server.xhttp_ipv4_pool or []
    current = html.code(", ".join(pool)) if pool else f"по умолчанию ({html.quote(server.host)})"
    rows = [[InlineKeyboardButton(text="Отмена", callback_data=f"admin_server_manage:{server_id}")]]
    note = ""
    if replacement := settings.xhttp_subscription_nodes.get(server_id):
        note = f"\nЕсли в подписке используется подмена на ноду №{replacement}, действует её пул."
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text=f"К пулу ноды №{replacement}",
                    callback_data=f"admin_server_ipv4_edit:{replacement}",
                )
            ],
        )
    if server_id in settings.xhttp_subscription_ipv6:
        note += "\nЗаданный IPv6 имеет приоритет над этим пулом."
    await call.message.edit_text(  # type: ignore[union-attr]
        f"{html.bold(admin_server_label(server))}\n\n"
        f"Пул IPv4 (XHTTP): {current}\n\n"
        f"Пришлите до {MAX_IPV4_POOL_SIZE} публичных IPv4 через запятую, пробел или с новой строки. "
        "Первый адрес будет основным в подписке, остальные хранятся для ручной смены. "
        "Все адреса должны вести на тот же XHTTP-профиль. Отправьте - для сброса."
        f"{note}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.message(AdminStates.waiting_server_ipv4_pool, F.text, ~F.text.startswith("/"))
async def msg_admin_server_ipv4_pool(message: Message, state: FSMContext):
    if not message.from_user or not is_admin(message.from_user.id):
        return

    server_id = (await state.get_data()).get("server_id")
    if server_id is None:
        await state.clear()
        await message.answer("Сервер не выбран.")
        return
    try:
        addresses = parse_ipv4_pool(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return

    nonce = token_hex(4)
    await state.update_data(ipv4_pool=addresses, ipv4_nonce=nonce)
    await state.set_state(AdminStates.confirming_server_ipv4_pool)
    if addresses:
        summary = f"Основной IPv4: {addresses[0]}\nЗапасные: {', '.join(addresses[1:]) or 'нет'}"
    else:
        summary = "Сбросить пул и вернуть адрес ноды по умолчанию?"
    await message.answer(
        summary,
        reply_markup=confirmation_keyboard(
            f"admin_server_ipv4_save:{server_id}:{nonce}",
            f"admin_server_manage:{server_id}",
        ),
    )


@router.callback_query(
    AdminStates.confirming_server_ipv4_pool, F.data.regexp(r"^admin_server_ipv4_save:[0-9]{1,18}:[0-9a-f]{8}$")
)
async def cq_admin_server_ipv4_save(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    assert call.data is not None
    _, node, nonce = call.data.split(":")
    server_id = int(node)
    draft = await state.get_data()
    if draft.get("server_id") != server_id or draft.get("ipv4_nonce") != nonce or "ipv4_pool" not in draft:
        await call.answer("Этот черновик неактуален", show_alert=True)
        return

    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        if server is None:
            await state.clear()
            await call.answer("Сервер не найден", show_alert=True)
            return
        server.xhttp_ipv4_pool = draft["ipv4_pool"] or None
        await session.commit()

    await state.clear()
    if rendered := await render_server_details(server_id):
        text, keyboard = rendered
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)  # type: ignore[union-attr]
    await call.answer("Пул IPv4 сохранён")


@router.callback_query(F.data.startswith("admin_server_toggle:"))
async def cq_admin_server_toggle(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        if server is None:
            await call.answer("Сервер не найден", show_alert=True)
            return

        new_mode = "public" if server.access_mode == "restricted" else "restricted"
        await ServerAccessService.set_server_access_mode(session, server, new_mode)
        await session.commit()

    await state.clear()
    rendered = await render_server_details(server_id)
    assert rendered is not None
    text, keyboard = rendered
    await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)  # type: ignore
    await call.answer("Настройки доступа обновлены")


@router.callback_query(F.data.startswith("admin_server_active_toggle:"))
async def cq_admin_server_active_toggle(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        if server is None:
            await call.answer("Сервер не найден", show_alert=True)
            return

        target = not server.is_active
        await ServerAccessService.set_server_active(session, server, target)
        await session.commit()

    await state.clear()
    rendered = await render_server_details(server_id)
    assert rendered is not None
    text, keyboard = rendered
    await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)  # type: ignore
    await call.answer("Локация включена" if target else "Локация отключена — убрана у всех пользователей")


@router.callback_query(F.data.startswith("admin_server_hide_toggle:"))
async def cq_admin_server_hide_toggle(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        if server is None:
            await call.answer("Сервер не найден", show_alert=True)
            return

        # Deliberately NOT ServerAccessService: that path reconciles access and
        # strips the node's live control-plane client list. This flag only
        # changes what SubscriptionService renders — existing clients already
        # synced to this server keep connecting on their saved config.
        server.hidden_from_subscription = not server.hidden_from_subscription
        target = server.hidden_from_subscription
        await session.commit()

    await state.clear()
    rendered = await render_server_details(server_id)
    assert rendered is not None
    text, keyboard = rendered
    await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)  # type: ignore
    await call.answer("Убрана из выдачи подписки" if target else "Возвращена в выдачу подписки")


@router.callback_query(F.data.startswith("admin_server_preview_toggle:"))
async def cq_admin_server_preview_toggle(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        if server is None:
            await call.answer("Сервер не найден", show_alert=True)
            return
        # Like the hide toggle, only what is shown changes, never who has
        # access: clients already synced to the node keep their config.
        server.preview_only = not server.preview_only
        target = server.preview_only
        await session.commit()

    await state.clear()
    rendered = await render_server_details(server_id)
    assert rendered is not None
    text, keyboard = rendered
    await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)  # type: ignore
    await call.answer("Теперь видна только тестерам" if target else "Открыта всем")


@router.callback_query(F.data.startswith("admin_server_allow_start:"))
async def cq_admin_server_allow_start(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    await state.set_state(AdminStates.waiting_server_allow_user)
    await state.update_data(server_id=server_id)
    await call.message.edit_text(  # type: ignore
        "Отправьте Telegram ID пользователя, которому нужно разрешить доступ к серверу.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Назад к серверу", callback_data=f"admin_server_manage:{server_id}")]
            ]
        ),
    )
    await call.answer()


@router.message(AdminStates.waiting_server_allow_user, ~F.text.startswith("/"))
async def msg_admin_server_allow_user(message: Message, state: FSMContext):
    if not message.from_user or not is_admin(message.from_user.id):
        return

    data = await state.get_data()
    server_id = data.get("server_id")
    if not server_id:
        await state.clear()
        await message.answer("Сервер не выбран.")
        return

    try:
        tg_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("Нужен числовой Telegram ID.")
        return

    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        user_result = await session.execute(select(User).where(User.tg_id == tg_id))
        user = user_result.scalar_one_or_none()

        if server is None or user is None:
            await message.answer("Не удалось найти сервер или пользователя.")
            return

        created = await ServerAccessService.grant_user_access(session, server, user)
        await session.commit()

    await state.clear()
    rendered = await render_server_details(server_id)
    assert rendered is not None
    text, keyboard = rendered
    await message.answer("Доступ выдан." if created else "Доступ уже был выдан.")
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data.startswith("admin_server_revoke_start:"))
async def cq_admin_server_revoke_start(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Доступ запрещён", show_alert=True)
        return

    server_id = int(call.data.split(":", 1)[1])  # type: ignore[arg-type]
    await state.set_state(AdminStates.waiting_server_revoke_user)
    await state.update_data(server_id=server_id)
    await call.message.edit_text(  # type: ignore
        "Отправьте Telegram ID пользователя, у которого нужно забрать доступ к серверу.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Назад к серверу", callback_data=f"admin_server_manage:{server_id}")]
            ]
        ),
    )
    await call.answer()


@router.message(AdminStates.waiting_server_revoke_user, ~F.text.startswith("/"))
async def msg_admin_server_revoke_user(message: Message, state: FSMContext):
    if not message.from_user or not is_admin(message.from_user.id):
        return

    data = await state.get_data()
    server_id = data.get("server_id")
    if not server_id:
        await state.clear()
        await message.answer("Сервер не выбран.")
        return

    try:
        tg_id = int((message.text or "").strip())
    except ValueError:
        await message.answer("Нужен числовой Telegram ID.")
        return

    async with async_session_maker() as session:
        server = await session.get(Server, server_id)
        user_result = await session.execute(select(User).where(User.tg_id == tg_id))
        user = user_result.scalar_one_or_none()

        if server is None or user is None:
            await message.answer("Не удалось найти сервер или пользователя.")
            return

        removed = await ServerAccessService.revoke_user_access(session, server, user)
        await session.commit()

    await state.clear()
    rendered = await render_server_details(server_id)
    assert rendered is not None
    text, keyboard = rendered
    await message.answer("Доступ забран." if removed else "У пользователя и так не было доступа.")
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)
