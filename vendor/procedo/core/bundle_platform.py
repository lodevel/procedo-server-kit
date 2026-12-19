"""The platform a self-sufficient bundle can install on."""

from __future__ import annotations

import sysconfig
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache


@cache
def platform_tag() -> str:
    return sysconfig.get_platform().replace("-", "_").replace(".", "_")


def platform_name(tag: str) -> str:
    system = tag.split("_", 1)[0]
    return {"win": "Windows", "linux": "Linux"}.get(system, system)


def platform_description(tag: str) -> str:
    return f"{platform_name(tag)} 64-bit"


@dataclass(frozen=True)
class OfflineBundle:
    platform: str

    @property
    def fits(self) -> bool:
        return self.platform == platform_tag()

    @property
    def label(self) -> str:
        return f"offline · {platform_name(self.platform)}"

    @property
    def description(self) -> str:
        return platform_description(self.platform)

    @property
    def tooltip(self) -> str:
        if self.fits:
            return (
                "Self-sufficient: installs without internet. "
                f"Built for {self.description} PCs, like this one."
            )
        return (
            f"Self-sufficient for {self.description} PCs only: "
            f"it cannot install on this {platform_name(platform_tag())} PC."
        )

    @property
    def install_line(self) -> str:
        text = f"Self-sufficient: installs without internet, on {self.description} PCs only"
        if not self.fits:
            text += f" — not this {platform_name(platform_tag())} PC"
        return text

    def import_message(self, name: str) -> str:
        return (
            f"{name} is self-sufficient for {self.description} PCs: the Python packages "
            f"inside it are made for {platform_name(self.platform)}, so it cannot install "
            f"on this {platform_name(platform_tag())} PC.\n\n"
            "Pick a version without the “offline” label (it downloads its packages), "
            "or build this bundle again on this PC."
        )

    def project_message(self, name: str) -> str:
        return (
            f"This project's bundle, {name}, is self-sufficient for {self.description} PCs "
            f"and cannot install on this {platform_name(platform_tag())} PC.\n\n"
            "In Project › Configuration › Bundle, choose Change… and pick a version "
            "without the “offline” label, or build one on this PC.\n"
            "Nothing was changed: the project and its other files are as they were."
        )


def offline_bundle(manifest: Mapping[str, object]) -> OfflineBundle | None:
    """The offline label and its fit, or no label for an online bundle."""
    platform = manifest.get("platform")
    if manifest.get("self_sufficient") is True and isinstance(platform, str):
        return OfflineBundle(platform)
    return None
