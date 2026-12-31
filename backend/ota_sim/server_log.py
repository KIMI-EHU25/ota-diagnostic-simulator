"""The server's log: always the terminal, and a file of limited size when one is named.

``OTA_LOG_FILE`` names the file. It receives the same lines as the terminal, with the
time in UTC before each: the lines of the web server, the errors of the API and the
runner's operator lines. Uvicorn's access lines are in neither (see ``api.app``). The
file never grows past ``MAX_BYTES``; it is then renamed to ``<name>.1`` and a new one is
begun. ``OLDER_FILES`` older files are kept, so there are five in all.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024
OLDER_FILES = 4

_lines = logging.getLogger("ota_sim.lines")
_lines.propagate = False
_lines.setLevel(logging.INFO)
_lines.addHandler(logging.NullHandler())


class LogFileError(RuntimeError):
    """The log file cannot be used. The message never contains its path."""


class _Format(logging.Formatter):
    """One line: time in UTC, level, message; ASCII only, so a character is a byte.

    The rotation compares the length of the text with the limit in bytes. An escaped
    text has the same length in both, so the limit holds exactly.
    """

    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).encode("ascii", "backslashreplace").decode("ascii")


class _LimitedFile(RotatingFileHandler):
    """A log file that never disturbs the program when it cannot be written later."""

    _reported = False

    def handleError(self, record: logging.LogRecord) -> None:
        # The library would print a traceback with the arguments for every line.
        if not self._reported:
            self._reported = True
            kind = type(sys.exc_info()[1]).__name__
            print(
                f"server log: the log file cannot be written ({kind}); "
                "every line still appears here",
                file=sys.stderr,
                flush=True,
            )


def open_log_file(path: str) -> logging.Handler:
    """Open the file for appending, or say in one sentence why it cannot be used."""

    target = Path(path)
    try:
        if target.exists() and not target.is_file():
            raise LogFileError("OTA_LOG_FILE cannot be written: it is not an ordinary file.")
        handler = _LimitedFile(
            target, maxBytes=MAX_BYTES, backupCount=OLDER_FILES, encoding="ascii"
        )
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise LogFileError(f"OTA_LOG_FILE cannot be written: {reason}.") from None
    if not os.access(target.absolute().parent, os.W_OK | os.X_OK):
        handler.close()
        raise LogFileError(
            "OTA_LOG_FILE cannot be written: its folder allows no new files, "
            "which the older log files need."
        )
    handler.setFormatter(
        _Format("%(asctime)s.%(msecs)03dZ %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S")
    )
    return handler


def start_log_file(path: str | None) -> None:
    """Send every line of the terminal's log to the file as well; None changes nothing."""

    if path is None:
        return
    handler = open_log_file(path)
    root = logging.getLogger()
    if not root.handlers and logging.lastResort is not None:
        # Without any handler Python prints warnings and errors by itself, and stops doing
        # so once there is one. Name that printer, so the terminal loses nothing.
        root.addHandler(logging.lastResort)
    root.addHandler(handler)
    web_server = logging.getLogger("uvicorn")
    if not web_server.propagate:
        web_server.addHandler(handler)
    _lines.addHandler(handler)


def write_line(line: str) -> None:
    """Print one operator line to the terminal, and to the file when there is one."""

    print(line, file=sys.stderr, flush=True)
    _lines.warning("%s", line)
