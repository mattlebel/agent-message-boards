import os
import tempfile

_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
os.environ.update({
    "DATABASE_URL": f"sqlite:///{_db.name}",
    "LLM_FAKE": "1",
    "DEV_MODE": "1",
    "BASE_URL": "http://testserver",
    "RESEND_API_KEY": "",
    "RESEND_WEBHOOK_SECRET": "",
})

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _shadow_mode():
    """Each test starts in shadow mode, whatever an earlier test's migrations (like going live) set."""
    from app import settings_store
    from app.db import init_db, session_scope

    init_db()
    with session_scope() as s:
        settings_store.set(s, "cos_mode", "shadow")
    yield
