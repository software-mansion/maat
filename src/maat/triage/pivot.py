"""
Deterministic pivot selection.

A pivot is a report the target is compared against. Strictly speaking, a comparison has one
pivot, and what is chosen here is a short list of candidate pivots: every report worth
comparing the target against, each with the reason it was picked. They are all called
"pivots" because each of them serves as the pivot of its own comparison.

Choosing them in code (rather than asking the LLM) keeps the analysis reproducible and cheap;
the reasons are recorded and shown to both the LLM and humans.
"""

from typing import Literal

from pydantic import BaseModel

from maat.triage.catalog import NamedReport
from maat.triage.versions import is_dated_build
from maat.utils.release_version import ReleaseVersion

MAX_PIVOTS = 2

type TargetKind = Literal["release", "nightly", "dev", "custom"]


class Pivot(BaseModel):
    name: str
    reason: str


class MissingPivotError(Exception):
    """The preceding stable release, which every target is compared against, is not in ``reports/``."""

    def __init__(self, target: NamedReport, expected: str):
        super().__init__(
            f"expected pivot for {target.name} is not in reports/: {expected}.\n"
            "It was probably pruned by gc-reports. Restore the report file from git history "
            "(`git log --diff-filter=D -- reports/`) or rerun that experiment locally, "
            "put the result in reports/ and run triage again."
        )


def target_kind(target: NamedReport) -> TargetKind:
    r = target.report
    if target.name.startswith("custom-"):
        return "custom"
    if r.workspace == "nightly":
        return "nightly"
    if ReleaseVersion.parse(r.scarb) and ReleaseVersion.parse(r.foundry):
        return "release"
    return "dev"


def choose_pivots(target: NamedReport, catalog: list[NamedReport]) -> list[Pivot]:
    """
    Choose up to ``MAX_PIVOTS`` reports to compare ``target`` against, most relevant first.

    The stable release preceding the target is always one of them; ``MissingPivotError`` is
    raised if it is not in the catalog.
    """
    # Only reports that existed when the target was produced are eligible. This also makes
    # offline replay of old reports behave like it would have in CI.
    cands = [
        c
        for c in catalog
        if c.name != target.name and c.report.created_at < target.report.created_at
    ]

    match target_kind(target):
        case "release":
            stable, picks = _release_pivots(target, cands)
        case "nightly":
            stable, picks = _nightly_pivots(target, cands)
        case "dev":
            stable, picks = _dev_pivots(target, cands)
        case "custom":
            stable, picks = _custom_pivots(target, cands)

    chosen: list[tuple[NamedReport, str]] = []
    for pick in picks:
        if pick is not None and all(pick[0].name != ref.name for ref, _ in chosen):
            chosen.append(pick)
    chosen = chosen[:MAX_PIVOTS]
    if all(ref.name != stable[0].name for ref, _ in chosen):
        # More specific pivots filled all the slots; the stable release takes the last one.
        chosen[-1] = stable
    return [Pivot(name=ref.name, reason=reason) for ref, reason in chosen]


type _Pick = tuple[NamedReport, str] | None

type _Picks = tuple[tuple[NamedReport, str], list[_Pick]]
"""The preceding stable release, and all picks (including it) in order of preference."""


def _scarb(ref: NamedReport) -> ReleaseVersion:
    version = ReleaseVersion.parse(ref.report.scarb)
    assert version is not None, f"{ref.name}: Scarb is not a release version"
    return version


def _foundry(ref: NamedReport) -> ReleaseVersion:
    version = ReleaseVersion.parse(ref.report.foundry)
    assert version is not None, f"{ref.name}: Foundry is not a release version"
    return version


def _latest(refs: list[NamedReport]) -> NamedReport | None:
    return max(refs, key=lambda r: r.report.created_at, default=None)


def _releases(cands: list[NamedReport], stable_only: bool = False) -> list[NamedReport]:
    """Reports of the release workspace where both tools are released versions."""
    result = []
    for c in cands:
        if c.report.workspace != "release" or c.name.startswith("custom-"):
            continue
        scarb = ReleaseVersion.parse(c.report.scarb)
        foundry = ReleaseVersion.parse(c.report.foundry)
        if not scarb or not foundry:
            continue
        if stable_only and not (scarb.is_stable and foundry.is_stable):
            continue
        result.append(c)
    return result


def _nightlies(cands: list[NamedReport]) -> list[NamedReport]:
    return [
        c
        for c in cands
        if c.report.workspace == "nightly" and c.name.startswith("nightly-")
    ]


def _previous_scarb(
    releases: list[NamedReport], scarb: ReleaseVersion, foundry: ReleaseVersion
) -> NamedReport | None:
    """
    The report of the Scarb version directly preceding ``scarb`` among ``releases``.

    That Scarb version may have been run with several Foundry versions; the run with
    ``foundry`` is preferred (so that only Scarb differs), otherwise the newest Foundry wins.
    The most recent run breaks the remaining ties.
    """
    older = [r for r in releases if _scarb(r) < scarb]
    if not older:
        return None
    previous = max(_scarb(r) for r in older)
    runs = [r for r in older if _scarb(r) == previous]
    return _latest([r for r in runs if _foundry(r) == foundry]) or _newest_foundry(runs)


def _newest_foundry(releases: list[NamedReport]) -> NamedReport | None:
    """The most recent run of the highest Foundry version among ``releases``."""
    if not releases:
        return None
    newest = max(_foundry(r) for r in releases)
    return _latest([r for r in releases if _foundry(r) == newest])


def _release_pivots(target: NamedReport, cands: list[NamedReport]) -> _Picks:
    s, f = _scarb(target), _foundry(target)
    releases = _releases(cands)
    stable = _releases(cands, stable_only=True)

    identical = _latest([r for r in releases if (_scarb(r), _foundry(r)) == (s, f)])
    rerun = identical and (
        identical,
        "earlier run with identical tool versions (noise/flakiness baseline)",
    )

    prev_foundry = _newest_foundry(
        [r for r in releases if _scarb(r) == s and _foundry(r) < f]
    )
    prev_foundry_pick = prev_foundry and (
        prev_foundry,
        f"same Scarb {target.report.scarb}, previous Starknet Foundry {prev_foundry.report.foundry} (isolates the Foundry change)",
    )

    prev_stable = _previous_scarb(stable, s, f)
    if prev_stable is None:
        raise MissingPivotError(
            target, f"a stable release with Scarb older than {target.report.scarb}"
        )

    if not s.is_stable:
        prev_pre = _previous_scarb(
            [r for r in releases if _scarb(r).base == s.base], s, f
        )
        # A first RC is cut from main, so the latest nightly tells whether a change is
        # already on main or specific to the release branch.
        nightly = _latest(_nightlies(cands))
        stable_pick = (
            prev_stable,
            f"previous stable release ({prev_stable.report.scarb} / {prev_stable.report.foundry})",
        )
        return stable_pick, [
            prev_pre
            and (
                prev_pre,
                f"previous pre-release of the same version ({prev_pre.report.scarb})",
            ),
            stable_pick,
            prev_foundry_pick,
            rerun,
            nightly
            and (nightly, "most recent nightly (already on main or new in the RC?)"),
        ]

    prev_scarb_pick = (
        prev_stable,
        f"previous stable Scarb {prev_stable.report.scarb}"
        + (
            " with the same Foundry (isolates the Scarb change)"
            if _foundry(prev_stable) == f
            else f" (Foundry {prev_stable.report.foundry})"
        ),
    )

    # The release candidate of this version: rc → final should differ very little.
    latest_pre = _previous_scarb(
        [r for r in releases if _scarb(r).base == s.base and not _scarb(r).is_stable],
        s,
        f,
    )
    pre_pick = latest_pre and (
        latest_pre,
        f"release candidate of this version ({latest_pre.report.scarb} / {latest_pre.report.foundry})",
    )

    scarb_is_new = not any(_scarb(r) == s for r in releases)
    if scarb_is_new:
        return prev_scarb_pick, [prev_scarb_pick, prev_foundry_pick, pre_pick, rerun]
    # Scarb was tested before, so the new thing is Foundry (or this is a rerun).
    return prev_scarb_pick, [prev_foundry_pick, prev_scarb_pick, rerun]


def _latest_stable_release(
    target: NamedReport, cands: list[NamedReport]
) -> tuple[NamedReport, str]:
    stable = _releases(cands, stable_only=True)
    if not stable:
        raise MissingPivotError(target, "a stable release older than this report")
    newest = max(stable, key=lambda r: (_scarb(r), _foundry(r), r.report.created_at))
    return (
        newest,
        f"latest stable release ({newest.report.scarb} / {newest.report.foundry}) — drift from stable",
    )


def _nightly_pivots(target: NamedReport, cands: list[NamedReport]) -> _Picks:
    stable = _latest_stable_release(target, cands)
    prev = _latest(_nightlies(cands))
    return stable, [prev and (prev, "previous nightly"), stable]


def _dev_pivots(target: NamedReport, cands: list[NamedReport]) -> _Picks:
    stable = _latest_stable_release(target, cands)
    prev_dev = _latest(
        [
            c
            for c in cands
            if c.report.workspace == target.report.workspace
            and not c.name.startswith("custom-")
            and is_dated_build(c.report.scarb)
        ]
    )
    nightly = _latest(_nightlies(cands))
    return stable, [
        prev_dev and (prev_dev, f"previous dev build (Scarb {prev_dev.report.scarb})"),
        nightly and (nightly, "most recent nightly"),
        stable,
    ]


def _custom_pivots(target: NamedReport, cands: list[NamedReport]) -> _Picks:
    stable = _latest_stable_release(target, cands)
    series = strip_run_number(target.name)
    same_series = _latest([c for c in cands if strip_run_number(c.name) == series])
    picks: list[_Pick] = [
        same_series and (same_series, "previous run of this custom experiment"),
    ]
    if target.report.workspace == "nightly":
        nightly = _latest(_nightlies(cands))
        picks.append(nightly and (nightly, "most recent nightly"))
    picks.append(stable)
    return stable, picks


def strip_run_number(name: str) -> str:
    head, sep, tail = name.rpartition("-")
    return head if sep and tail.isdigit() else name
