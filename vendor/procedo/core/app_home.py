"""Filesystem locations shared by the checkout and the installed application."""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path

from procedo.core.app_identity import local_data_dir

_INSTALL_MARKER = ".procedo-install"

_SHARED_HELP = frozenset(
    {
        "report_keywords.md",
        "report_tools.md",
        "servers.md",
        "word_export_keywords.md",
        "wizards.md",
        "authoring-a-skill.md",
    }
)


def root() -> Path:
    """Return the directory containing the application library, bundles and AI Kit."""
    return _location()[0]


def is_installed() -> bool:
    """Whether this process uses an installed version image."""
    return _location()[1]


def library_root() -> Path:
    """The writable library base shared across installed versions."""
    if is_installed():
        from .project_local_state import application_library_root

        return application_library_root()
    return root()


def check_writable_location(location: Path) -> None:
    """Refuse library mutations in an installed image, including through a link."""
    if not is_installed():
        return
    image = root()
    spelling = Path(os.path.abspath(location))
    if spelling.is_relative_to(image) or location.resolve().is_relative_to(image):
        raise PermissionError(f"Procedo installation files are read-only: {location}")


def _location() -> tuple[Path, bool]:
    override = os.environ.get("PROCEDO_HOME")
    return _discover(override) if override else _DEFAULT_LOCATION


@lru_cache(maxsize=1)
def _discover(override: str | None) -> tuple[Path, bool]:
    if override:
        home = Path(override).expanduser().resolve()
        return home, (home / _INSTALL_MARKER).is_file()

    module = Path(__file__).resolve()
    checkout = module.parents[3]
    expected = checkout / "src" / "procedo" / "core" / module.name
    if expected == module and (checkout / "pyproject.toml").is_file():
        return checkout, False

    image = Path(sys.prefix).resolve().parent
    if (image / _INSTALL_MARKER).is_file() or (
        (image / "ai_kit" / "README.md").is_file() and (image / "packages" / "builtin").is_dir()
    ):
        return image, True

    return local_data_dir(), False


# The application image stays fixed for the process. Resolve it at import before a
# window asks for its library or the bundled Studio.
_DEFAULT_LOCATION = _discover(None)


def _validate_markdown_name(name: str) -> None:
    if Path(name).name != name or Path(name).suffix != ".md" or "\\" in name:
        raise ValueError(f"Expected a Markdown filename, got {name!r}")


def author_reference_dir() -> Path:
    return root() / "ai_kit" / "reference"


def author_reference(name: str) -> Path:
    _validate_markdown_name(name)
    return author_reference_dir() / name


def help_path(name: str, *, app_root: Path | None = None) -> Path:
    """Locate a Markdown user help page by filename."""
    _validate_markdown_name(name)
    if name in _SHARED_HELP:
        return (app_root if app_root is not None else root()) / "ai_kit" / "reference" / name
    return Path(__file__).resolve().parents[1] / "ui" / "help" / name


#: The setup was made with ``scripts/build_windows_setup.py --test-build``, which puts this file.
TEST_BUILD = (root() / "test-build.txt").is_file()
