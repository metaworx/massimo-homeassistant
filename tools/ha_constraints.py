"""Print the path of the constraints file of the Home Assistant installed
here: the versions it pins for itself, under which the test requirements
are installed a second time (CONTRIBUTING.md, "Setting up")."""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path


def main() -> None:
    """Print the path, without importing Home Assistant."""
    spec = find_spec("homeassistant")
    if spec is None or spec.origin is None:
        raise SystemExit("Home Assistant is not installed here")
    print(Path(spec.origin).parent / "package_constraints.txt")


if __name__ == "__main__":
    main()
