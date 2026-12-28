"""
Report slices shown in the web UI.

Slices also drive ``gc-reports``: every report that is not part of a slice other than
"All" gets deleted. The retention policy is therefore defined here:

- release reports for the last ``MAX_STABLE_SCARBS`` stable Scarb versions, with every
  stable Foundry they were run with (the latest run of each pairing),
- all Scarb release candidates of versions without a stable release yet (the latest
  run of each pairing), e.g. every ``2.23.0-rc.N`` while the latest stable is ``2.22.0``,
- the last ``MAX_RECENT_NIGHTLIES`` nightly reports,
- the last ``MAX_RECENT_DEVS`` Scarb dev-build reports not older than ``MAX_DEV_AGE``.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator

from pydantic import BaseModel, Field

from maat.model import Report
from maat.utils.release_version import ReleaseVersion
from maat.web.report_info import ReportInfo

# Number of the most recent stable Scarb versions to keep.
MAX_STABLE_SCARBS = 3

# Maximum number of recent nightly reports to show in the "Last N Nightlies" slice.
MAX_RECENT_NIGHTLIES = 2

# Maximum number of recent Scarb dev-build reports to show in the "Last N Dev Builds" slice.
MAX_RECENT_DEVS = 2

# Scarb dev-build reports older than this are dropped regardless of MAX_RECENT_DEVS.
MAX_DEV_AGE = timedelta(days=90)

_DEV_BUILD = re.compile(r"^dev-\d{4}-\d{2}-\d{2}(?:\.\d+)?$")


class Slice(BaseModel):
    title: str
    reports: list[ReportInfo] = Field(min_length=1)
    default: bool = False


def make_slices(reports: list[ReportInfo], now: datetime | None = None) -> list[Slice]:
    now = now or datetime.now(timezone.utc)
    slices = []

    def push_slice(title: str, reps: list[ReportInfo], default: bool = False):
        if reps:
            sl = Slice(title=title, reports=reps, default=default)
            slices.append(sl)

    all_nightly = [t for t in reports if t.report.workspace == "nightly"]
    last_nightlies = sorted(all_nightly, key=_created_at)[-MAX_RECENT_NIGHTLIES:]

    # Release reports with both tools being releases (stable or pre-release).
    all_release = [
        t
        for t in reports
        if t.report.workspace == "release" and _versions(t.report) is not None
    ]

    # Stable Scarb x stable Foundry pairings for the last N stable Scarbs.
    stable_release = [t for t in all_release if is_stable_release(t.report)]
    last_stable_scarbs = sorted({_scarb(t) for t in stable_release})[
        -MAX_STABLE_SCARBS:
    ]
    stable_pairings = sorted(
        latest_by(
            (t for t in stable_release if _scarb(t) in last_stable_scarbs),
            key=lambda t: (_scarb(t), _foundry(t)),
        ),
        key=lambda t: (_scarb(t), _foundry(t)),
    )

    # One report per Scarb: the one with the newest Foundry.
    last_scarbs = list(unique_by(stable_pairings, key=_scarb))

    # Scarb release candidates of versions without a stable release yet (e.g. every
    # 2.23.0-rc.N while the latest stable is 2.22.0), the latest run of each pairing.
    # Once the stable version is out, its RCs are dropped.
    latest_stable_base = _scarb(last_scarbs[-1]).base if last_scarbs else None
    upcoming_rcs = sorted(
        latest_by(
            (
                t
                for t in all_release
                if not _scarb(t).is_stable
                and (latest_stable_base is None or _scarb(t).base > latest_stable_base)
            ),
            key=lambda t: (_scarb(t), _foundry(t)),
        ),
        key=lambda t: (_scarb(t), _foundry(t)),
    )
    latest_rc = upcoming_rcs[-1] if upcoming_rcs else None

    # Nightly vs (Latest) Release
    latest_release = [*last_scarbs[-1:], *([latest_rc] if latest_rc else [])]
    if last_nightlies and latest_release:
        push_slice(
            "Nightly vs Release", [last_nightlies[-1], *latest_release], default=True
        )

    push_slice(f"Last {len(last_nightlies)} Nightlies", last_nightlies)

    push_slice(f"Last {len(last_scarbs)} Scarbs", last_scarbs)

    upcoming_bases = sorted({_scarb(t).base for t in upcoming_rcs})
    push_slice(
        f"{'.'.join(map(str, upcoming_bases[0]))} RCs"
        if len(upcoming_bases) == 1
        else "Upcoming RCs",
        upcoming_rcs,
    )

    # All Foundries the last stable Scarbs were run with, ordered by Foundry. Only shown
    # (and needed for retention) if some Scarb was run with more than one Foundry.
    if len(stable_pairings) > len(last_scarbs):
        push_slice(
            f"Last {len(last_scarbs)} Scarbs × Foundries",
            sorted(stable_pairings, key=lambda t: (_foundry(t), _scarb(t))),
        )

    # Last N Scarb dev builds, skipping ones older than MAX_DEV_AGE.
    recent_devs = [
        t
        for t in reports
        if t.report.workspace == "release"
        and _DEV_BUILD.match(t.report.scarb)
        and now - _created_at(t) <= MAX_DEV_AGE
    ]
    last_devs = sorted(recent_devs, key=_created_at)[-MAX_RECENT_DEVS:]
    push_slice(f"Last {len(last_devs)} Dev Builds", last_devs)

    # Finally, the "All" slice.
    push_slice("All", reports)

    return slices


def latest_by[K](
    iterable: Iterable[ReportInfo], /, key: Callable[[ReportInfo], K]
) -> Iterator[ReportInfo]:
    """Keep the most recently created report for each key."""
    buckets: dict[K, ReportInfo] = {}
    for item in sorted(iterable, key=_created_at):
        buckets[key(item)] = item
    yield from buckets.values()


def unique_by[T, K](iterable: Iterable[T], /, key: Callable[[T], K]) -> Iterator[T]:
    """Keep the last item for each key."""
    buckets: dict[K, T] = {}
    for item in iterable:
        buckets[key(item)] = item
    yield from buckets.values()


def is_stable_release(report: Report) -> bool:
    versions = _versions(report)
    return versions is not None and all(v.is_stable for v in versions)


def _versions(report: Report) -> tuple[ReleaseVersion, ReleaseVersion] | None:
    scarb = ReleaseVersion.parse(report.scarb)
    foundry = ReleaseVersion.parse(report.foundry)
    if scarb is None or foundry is None:
        return None
    return scarb, foundry


def _scarb(t: ReportInfo) -> ReleaseVersion:
    version = ReleaseVersion.parse(t.report.scarb)
    assert version is not None
    return version


def _foundry(t: ReportInfo) -> ReleaseVersion:
    version = ReleaseVersion.parse(t.report.foundry)
    assert version is not None
    return version


def _created_at(t: ReportInfo) -> datetime:
    return t.report.created_at
