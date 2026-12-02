"""Single source of truth for the current legal-document version.

Acceptance stored on a user (``accepted_terms_version``) is only valid when it
equals :data:`TERMS_VERSION`. Bumping this constant re-prompts every user with
the acceptance gate on their next interaction.
"""

from pathlib import Path

# Bump this when the Privacy Policy or the Terms of Service materially changes.
TERMS_VERSION = "2026-07-27"
_DOCS_DIR = Path(__file__).resolve().parent.parent / "privacy"


def _load_doc(name: str) -> str:
    try:
        return (_DOCS_DIR / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def load_privacy_text(language: str) -> str:
    lang = language if language in ("ru", "en") else "ru"
    text = _load_doc(f"privacy_{lang}.md")
    return text or "Privacy policy is currently unavailable."


def load_tos_text() -> str:
    return _load_doc("tos_ru.md") or "Пользовательское соглашение временно недоступно."
