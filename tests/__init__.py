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
