"""Shared projects: the one part of codecalc that connects to a database.

Only `codecalc/project/database.py` may import a Postgres driver, and
tests/test_offline.py fails if anything else does. tests/test_default_no_sockets.py
checks that the server starts, and every basic tool runs, without one being
loaded. So importing any module here must work with no driver installed.

Nothing here connects until a person starts or joins a project.
"""

from __future__ import annotations
