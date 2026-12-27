import os
from contextlib import contextmanager

from camoufox.sync_api import Camoufox
from browserforge.fingerprints import Screen

WAIT_FOR_TIMEOUT_MS = 10_000


def _headless_enabled() -> bool:
    return os.environ.get("TRAVIAN_HEADLESS", "").strip().lower() in ("1", "true", "yes")


@contextmanager
def browser_page():
    constrains = Screen(max_width=1920, max_height=1080)
    with Camoufox(
        headless=_headless_enabled(),
        fingerprint_preset=True,
        humanize=True,
        screen=constrains,
    ) as browser:
        yield browser.new_page()
