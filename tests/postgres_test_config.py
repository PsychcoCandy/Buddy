"""Immutable database URLs captured before pytest switches the app to SQLite."""

import os

from dotenv import load_dotenv


# This module is deliberately separate from conftest.py. Pytest may load a
# conftest module under a different name than ordinary Python imports; keeping
# the capture here guarantees all integration modules share one cached module.
load_dotenv()
NORMAL_DATABASE_URL = os.environ.get("DATABASE_URL")
POSTGRES_TEST_DATABASE_URL = os.environ.get("BUDDY_TEST_DATABASE_URL")
