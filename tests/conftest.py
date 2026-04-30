"""
tests/conftest.py
-----------------
Session-wide pytest fixtures that prevent test output from polluting
the real output/ directory (events.log, alarms.log, run.log, etc.).

Root cause prevented:
    src/event_logger.py uses a RotatingFileHandler that writes to
    output/events.log in append mode. Python's logging module caches
    the logger by name, so once the real handler is registered any
    test that instantiates Reconciler, Reporter, or LiveEngine without
    explicitly mocking get_logger() will write real entries to the
    production log file.

Fix:
    An autouse session fixture patches the real logger singleton's
    handlers out before any test runs, replacing them with a NullHandler.
    Individual tests that need to assert on logger calls can still
    patch get_logger() locally with a MagicMock — that takes precedence
    over this fixture for the duration of that test.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Silence the real events.log for every test
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _suppress_real_event_logger():
    """
    Replace the real recon.events logger handlers with a NullHandler for the
    duration of every test so no entries are written to output/events.log.

    Restores the original handlers afterwards so a full application run
    (outside pytest) is not affected.
    """
    logger_name = "recon.events"
    logger = logging.getLogger(logger_name)

    original_handlers = logger.handlers[:]
    original_level = logger.level
    original_propagate = logger.propagate

    # Swap to a NullHandler — no file I/O, no stdout noise during tests
    logger.handlers = [logging.NullHandler()]
    logger.setLevel(logging.CRITICAL + 1)   # suppress everything
    logger.propagate = False

    yield

    # Restore
    logger.handlers = original_handlers
    logger.level = original_level
    logger.propagate = original_propagate


# ---------------------------------------------------------------------------
# Silence the real alarms.log for every test
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _suppress_real_alarm_manager():
    """
    Prevent AlarmManager from writing to output/alarms.log or printing
    banners during tests. Patches the module-level singleton getter.
    """
    mock_alarms = MagicMock()
    mock_alarms.is_live = False

    with patch("src.alarm.get_alarm_manager", return_value=mock_alarms), \
         patch("src.reporter.get_alarm_manager", return_value=mock_alarms):
        yield mock_alarms

