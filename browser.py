"""Browser use on Managed Deep Agents: a LangSmith browser for each thread.

MDA finds this declaration and gives the agent Stagehand's `browser_run`, `browser_snapshot` and
`browser_screenshot`, `browser_record` (an mp4 of the tab) and `browser_handoff` (the person takes
the window, to sign in say). The browser is its own LangSmith sandbox and reaches the web; the
agent's computer keeps no egress. What the browser saves lands in that computer under
`/workspace`, so the stills and video skills use a site's screenshots like any other file.

A thread's browser is its own, starts signed out of everything, and reaches servers in that
thread's computer at `http://localhost:<port>`. Local and self-hosted runs have no browser
(docs/upstream.md).
"""

from managed_deepagents import define_browser

browser = define_browser(scope="thread")
