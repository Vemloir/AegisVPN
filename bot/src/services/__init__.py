from importlib import import_module
from typing import TYPE_CHECKING

from .admin_service import AdminService
from .agent_client import AgentClient
from .node_control_service import NodeControlService
from .server_access_service import ServerAccessService
from .subscription_service import SubscriptionService
from .user_service import UserService, pick_language

if TYPE_CHECKING:
    from .i18n import get_user_language, language_label, set_user_language, t
    from .payment_service import apply_paid_subscription, confirm_platega_payment, user_grant_lock

# Loading an unrelated service in siteapi must not initialize Aiogram's
# Telegram models. Keep these public re-exports for callers that do use them.
_TELEGRAM_EXPORTS = dict.fromkeys(("get_user_language", "language_label", "set_user_language", "t"), ".i18n")
_TELEGRAM_EXPORTS.update(dict.fromkeys(("apply_paid_subscription", "confirm_platega_payment", "user_grant_lock"), ".payment_service"))


def __getattr__(name: str):
    module = _TELEGRAM_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value

__all__ = [
    "AdminService",
    "AgentClient",
    "NodeControlService",
    "ServerAccessService",
    "SubscriptionService",
    "UserService",
    "apply_paid_subscription",
    "confirm_platega_payment",
    "user_grant_lock",
    "get_user_language",
    "language_label",
    "pick_language",
    "set_user_language",
    "t",
]
