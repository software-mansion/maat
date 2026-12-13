import re

_DATED_BUILD = re.compile(r"^(?:nightly|dev)-\d{4}-\d{2}-\d{2}(?:\.\d+)?$")


def is_dated_build(version: str) -> bool:
    """Whether this is a ``nightly-YYYY-MM-DD`` or ``dev-YYYY-MM-DD[.N]`` build."""
    return bool(_DATED_BUILD.match(version))
