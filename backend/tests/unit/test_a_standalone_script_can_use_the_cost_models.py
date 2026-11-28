"""A script that imports only the cost models must be able to run a query (2026-11-28).

From 2026-11-26 (accounts) to 2026-11-28 it could not: AccountMembership named its User
relationship by a registry string, which resolves only when the user module has already been
imported. The running app imports every module, so nothing looked wrong there - but the corpus
feed lane (scripts/feed_tender_prices.py) and the regression battery import the cost models
alone and died at the first query: "When initializing mapper Mapper[AccountMembership] ...
failed to locate a name". Nobody noticed because nothing was fed in those two days.

The check runs in a fresh interpreter: inside the test process every model is already loaded.
"""
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]

PROBE = """
import sys
from app.modules.costs.models import CostItem          # what a feed lane imports
import app.modules.accounts.models                     # pulled in by the account scope
assert "app.modules.users.models" not in sys.modules, "the probe must start without the user model"
from sqlalchemy.orm import configure_mappers
configure_mappers()                                     # what the first query does
from app.modules.accounts.models import AccountMembership
print("configured", AccountMembership.user.property.mapper.class_.__name__)
"""


def test_mappers_configure_without_the_user_module_imported_first():
    env = dict(os.environ)
    env.setdefault("DATABASE_URL", "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/none")   # an engine object only, never connected
    r = subprocess.run([sys.executable, "-c", PROBE], cwd=str(BACKEND), env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, (r.stdout + r.stderr)[-900:]
    assert "configured User" in r.stdout
