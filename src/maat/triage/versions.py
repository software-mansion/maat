import re
from dataclasses import dataclass
from functools import total_ordering
from typing import Self

_RELEASE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.]+))?$")
_DATED_BUILD = re.compile(r"^(?:nightly|dev)-\d{4}-\d{2}-\d{2}(?:\.\d+)?$")


@total_ordering
@dataclass(frozen=True)
class ReleaseVersion:
    """
    A released tool version: ``2.21.0`` or a pre-release such as ``2.21.0-rc.0``.

    Ordered by semver precedence, so ``2.21.0-rc.0 < 2.21.0-rc.1 < 2.21.0``.
    """

    base: tuple[int, int, int]
    """``(MAJOR, MINOR, PATCH)``."""
    prerelease: tuple[str, ...] = ()
    """Dot-separated pre-release identifiers, empty for a stable release."""

    @classmethod
    def parse(cls, version: str) -> Self | None:
        """Parse a tool version, returning ``None`` if it is not a release (e.g. a nightly)."""
        m = _RELEASE.match(version)
        if not m:
            return None
        return cls(
            base=(int(m[1]), int(m[2]), int(m[3])),
            prerelease=tuple(m[4].split(".")) if m[4] else (),
        )

    @property
    def is_stable(self) -> bool:
        return not self.prerelease

    def __lt__(self, other: Self) -> bool:
        return self._precedence() < other._precedence()

    def _precedence(self) -> tuple:
        # Semver §11: a pre-release precedes its stable release, numeric identifiers
        # compare as numbers and precede alphanumeric ones.
        identifiers = tuple(
            (0, int(p), "") if p.isdigit() else (1, 0, p) for p in self.prerelease
        )
        return self.base, self.is_stable, identifiers


def is_dated_build(version: str) -> bool:
    """Whether this is a ``nightly-YYYY-MM-DD`` or ``dev-YYYY-MM-DD[.N]`` build."""
    return bool(_DATED_BUILD.match(version))
