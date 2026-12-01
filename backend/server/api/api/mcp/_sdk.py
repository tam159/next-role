from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version

from packaging.requirements import Requirement

SDK_DISTRIBUTION = "mcp"
# The SDK band this server is written against. The server packages are imported
# from source here, not installed as a distribution, so the requirement is
# declared in place; keep it equal to the `mcp` pin in backend/pyproject.toml.
SDK_REQUIREMENT = "mcp<3,>=2.3.0"


@dataclass(frozen=True, slots=True)
class InstalledSdk:
    required: Requirement
    installed: str | None

    @classmethod
    def find(cls) -> InstalledSdk:
        return cls(_declared_requirement(), _installed_version())

    @property
    def is_supported(self) -> bool:
        return self.installed is not None and self.required.specifier.contains(
            self.installed,
            prereleases=True,
        )


def _declared_requirement() -> Requirement:
    return Requirement(SDK_REQUIREMENT)


def _installed_version() -> str | None:
    try:
        return version(SDK_DISTRIBUTION)
    except PackageNotFoundError:
        return None
