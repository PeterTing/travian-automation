"""Test setup: an in-memory config store, so the real bot_config.json is never read or written."""

import copy
import sys
import types

MEMORY = {"automations": {"farm_list": {"enabled": True}}, "clocks": {}}


def _load():
    return copy.deepcopy(MEMORY)


def _update(mutator):
    mutator(MEMORY)
    return copy.deepcopy(MEMORY)


_store = types.ModuleType("travian.store")
_store.load = _load
_store.update = _update
_store.MEMORY = MEMORY
sys.modules.setdefault("travian.store", _store)
_browser = types.ModuleType("travian.browser")
_browser.WAIT_FOR_TIMEOUT_MS = 5000
_browser.browser_page = None
sys.modules.setdefault("travian.browser", _browser)

# Isolate the troop ledger from the application's real SQLite database.
import atexit as _atexit
import shutil as _shutil
import tempfile as _tempfile
from pathlib import Path as _Path

from travian.modules import troop_ledger as _troop_ledger

_LEDGER_TMP = _tempfile.mkdtemp(prefix="travian-test-ledger-")
_troop_ledger.DB_PATH = _Path(_LEDGER_TMP) / "troop_ledger.sqlite3"
_atexit.register(_shutil.rmtree, _LEDGER_TMP, True)

from tests.start_all_compat import install as _install_start_all_compat
_install_start_all_compat()

from travian.modules import oasis_cache as _oasis_cache
_oasis_cache.DB_PATH = _Path(_LEDGER_TMP) / "oasis_cache.sqlite3"
_oasis_cache.REPORT_DB_PATH = _Path(_LEDGER_TMP) / "reports.sqlite3"
