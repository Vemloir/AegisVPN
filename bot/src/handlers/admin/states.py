from aiogram.fsm.state import State, StatesGroup


class AdminStates(StatesGroup):
    gemini_edit = State()
    gemini_resolver = State()
    waiting_user_lookup = State()
    waiting_server_allow_user = State()
    waiting_server_revoke_user = State()
    waiting_server_ipv4_pool = State()
    confirming_server_ipv4_pool = State()
    waiting_plan_price = State()
    waiting_plan_rub = State()
    waiting_plan_new_days = State()
    waiting_plan_new_stars = State()
    waiting_plan_new_rub = State()
    waiting_user_issue_days = State()
    waiting_bulk_extend_days = State()
    waiting_user_conn_limit = State()
