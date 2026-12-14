"""MDA browser use: `browser.py` gives each thread its own LangSmith browser.

Thread scope keeps a browser, and whatever someone signed in to through `browser_handoff`, inside
the one thread; it is also the scope whose browser reaches the thread's computer on localhost.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from managed_deepagents import BrowserDefinition

ROOT = Path(__file__).resolve().parents[2]


def test_each_thread_gets_its_own_browser_that_reaches_any_site() -> None:
    spec = importlib.util.spec_from_file_location("mda_browser", ROOT / "browser.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    browser = module.browser
    assert isinstance(browser, BrowserDefinition)
    assert browser.scope == "thread"
    assert browser.allow_list is None, "people ask for screenshots of any public site"
