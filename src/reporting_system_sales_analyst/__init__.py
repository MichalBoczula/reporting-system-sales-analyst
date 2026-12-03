"""Sales analysis for board reporting."""

from .analysis import analyze
from .workbooks import WorkbookError

__all__ = ["WorkbookError", "analyze"]
