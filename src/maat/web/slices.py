from collections import defaultdict
from typing import Callable, Iterable, Iterator

from pydantic import BaseModel, Field

from maat.model import Report
from maat.utils.release_version import ReleaseVersion
from maat.web.report_info import ReportInfo

# Maximum number of recent nightly reports to show in the "Last N Nightlies" slice
MAX_RECENT_NIGHTLIES = 5


class Slice(BaseModel):
    title: str
    reports: list[ReportInfo] = Field(min_length=1)
    default: bool = False


def make_slices(reports: list[ReportInfo]) -> list[Slice]:
    slices = []

    def push_slice(title: str, reps: list[ReportInfo], default: bool = False):
        if reps:
            sl = Slice(title=title, reports=reps, default=default)
            slices.append(sl)

    all_nightly = [t for t in reports if t.report.workspace == "nightly"]

    # Get the latest nightly report by creation time
    latest_nightly = []
    if all_nightly:
        latest_nightly = [max(all_nightly, key=lambda t: t.report.created_at)]

    all_release = [
        t
        for t in reports
        if t.report.workspace == "release" and is_real_release(t.report)
    ]

    # Stable releases only (no RCs), used for the "Last N" release slices, so that
    # pre-releases never push the previous stable versions out (and get them gc'd).
    all_stable_release = [t for t in all_release if is_stable_release(t.report)]

    latest_release_by_scarb = max(
        all_release,
        default=None,
        key=by_version_preferring_scarb,
    )

    latest_release_by_foundry = max(
        all_release,
        default=None,
        key=by_version_preferring_foundry,
    )

    # If there is one report with both the highest scarb and highest foundry version,
    # then this will be one item. Otherwise, this will be a pair.
    latest_release: list[ReportInfo] = []
    if latest_release_by_scarb:
        latest_release.append(latest_release_by_scarb)

        if (
            latest_release_by_foundry
            and latest_release_by_foundry != latest_release_by_scarb
        ):
            latest_release.append(latest_release_by_foundry)

    # Nightly vs (Latest) Release
    if latest_nightly and latest_release:
        push_slice(
            "Nightly vs Release", [*latest_nightly, *latest_release], default=True
        )

    # Last N Nightlies
    last_n_nightlies = sorted(all_nightly, key=lambda t: t.report.created_at)[
        -MAX_RECENT_NIGHTLIES:
    ]
    push_slice(f"Last {len(last_n_nightlies)} Nightlies", last_n_nightlies)

    # Last N(<=3) stable Scarbs
    last_n_scarbs = list(
        unique_by(
            # Deduplicate same-scarb-different-foundry runs.
            sorted(
                all_stable_release,
                key=by_version_preferring_scarb,
            ),
            key=lambda t: t.report.scarb,
        )
    )[-3:]
    push_slice(f"Last {len(last_n_scarbs)} Scarbs", last_n_scarbs)

    # Last N(<=3) stable Foundries. Foundry targets 3 last release Scarb versions, so we add all of them.
    last_n_foundries = list(
        unique_by_at_most(
            sorted(
                all_stable_release,
                key=by_version_preferring_foundry,
            ),
            n=3,
            m=3,
            key=lambda t: t.report.foundry,
        )
    )

    push_slice(
        f"Last {len({x.report.foundry for x in last_n_foundries})} Foundries",
        last_n_foundries,
    )

    # Finally, the "All" slice.
    push_slice("All", reports)

    return slices


def unique_by[T, K](iterable: Iterable[T], /, key: Callable[[T], K]) -> Iterator[T]:
    buckets: dict[K, T] = {}
    for item in iterable:
        k = key(item)
        buckets[k] = item
    yield from buckets.values()


def unique_by_at_most[T, K](
    iterable: Iterable[T],
    /,
    n: int,
    m: int,
    key: Callable[[T], K],
) -> Iterator[T]:
    buckets = defaultdict(list)
    for item in iterable:
        k = key(item)
        buckets[k].append(item)
    for bucket in list(buckets.values())[-n:]:
        for item in bucket[-m:]:
            yield item


def is_real_release(report: Report) -> bool:
    """Whether both tools are releases (stable or pre-release), not nightlies etc."""
    return _versions(report) is not None


def is_stable_release(report: Report) -> bool:
    versions = _versions(report)
    return versions is not None and all(v.is_stable for v in versions)


def by_version_preferring_scarb(t: ReportInfo) -> tuple[ReleaseVersion, ReleaseVersion]:
    """Semver ordering key (``2.22.0-rc.1 < 2.22.0``) for reports from ``all_release``."""
    versions = _versions(t.report)
    assert versions is not None
    return versions


def by_version_preferring_foundry(
    t: ReportInfo,
) -> tuple[ReleaseVersion, ReleaseVersion]:
    """Semver ordering key (``2.22.0-rc.1 < 2.22.0``) for reports from ``all_release``."""
    versions = _versions(t.report)
    assert versions is not None
    scarb, foundry = versions
    return foundry, scarb


def _versions(report: Report) -> tuple[ReleaseVersion, ReleaseVersion] | None:
    scarb = ReleaseVersion.parse(report.scarb)
    foundry = ReleaseVersion.parse(report.foundry)
    if scarb is None or foundry is None:
        return None
    return scarb, foundry
