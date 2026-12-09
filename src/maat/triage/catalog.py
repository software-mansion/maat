"""
Inventory of the reports that can serve as pivots: everything currently in ``reports/``.

Reports pruned by ``gc-reports`` are deliberately not looked up in git history. If triage
needs one of them, it fails and asks for the report to be restored (see ``pivot.py``).
"""

from pathlib import Path
from typing import NamedTuple

from maat.installation import REPO
from maat.model import Report
from maat.report.io import read_report


class NamedReport(NamedTuple):
    name: str
    report: Report


def read_named_report(path: Path) -> NamedReport:
    return NamedReport(name=path.stem, report=read_report(path))


def build_catalog() -> list[NamedReport]:
    return [
        read_named_report(path) for path in sorted((REPO / "reports").glob("*.json"))
    ]
