"""Helpers for computing publish image tags.

This module mirrors the tag generation logic from:
- `.github/workflows/publish.yml` (Python images)
- `.github/workflows/publish-js.yml` (JS images)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


@dataclass(frozen=True)
class PublishTags:
    regular: list[str]
    floating: list[str]


def _require_non_empty(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _normalize_projects(projects: Iterable[str]) -> list[str]:
    return [p.strip() for p in projects if p and p.strip()]


def _sorted_unique(tags: Iterable[str]) -> list[str]:
    return sorted({tag for tag in tags if tag})


def _release_channel_alias(channel: str) -> str:
    normalized = _require_non_empty("release_channel", channel).lower()
    if normalized not in {"stable", "rc", "latest"}:
        raise ValueError("release_channel must be one of: stable, rc, latest")
    return normalized


def _stable_or_channel_tag(
    *,
    is_stable_channel: bool,
    stable_tag: str,
    channel_pinned_alias: str,
) -> str:
    """Use legacy stable tag format, otherwise channel-scoped pin."""
    if is_stable_channel:
        return stable_tag
    return channel_pinned_alias


def _python_suffix(distro: str) -> str:
    if distro == "base":
        return ""
    if distro == "bookworm":
        return "-bookworm"
    if distro == "wolfi":
        return "-wolfi"
    raise ValueError(f"Unsupported distro: {distro}")


def compute_python_publish_tags(
    *,
    py_version: str,
    distro: str,
    licensed: bool,
    sha: str,
    ver_patch: str,
    ver_major: str,
    ver_minor: str,
    release_channel: str,
    test_mode: bool,
    ar_project: str,
    ecr_prefix: str,
    img_api_dh: str,
    img_svr_dh: str,
    fips: bool = False,
    base_image_ar_projects: Iterable[str] = (),
) -> PublishTags:
    """Compute Python publish tags with workflow-compatible behavior."""
    py_version = _require_non_empty("py_version", py_version)
    distro = _require_non_empty("distro", distro)
    if fips and distro != "wolfi":
        raise ValueError("fips is only supported for wolfi images")
    sha = _require_non_empty("sha", sha)
    ver_patch = _require_non_empty("ver_patch", ver_patch)
    ver_major = _require_non_empty("ver_major", ver_major)
    ver_minor = _require_non_empty("ver_minor", ver_minor)
    ar_project = _require_non_empty("ar_project", ar_project)
    ecr_prefix = _require_non_empty("ecr_prefix", ecr_prefix)
    img_api_dh = _require_non_empty("img_api_dh", img_api_dh)
    img_svr_dh = _require_non_empty("img_svr_dh", img_svr_dh)
    base_image_projects = _normalize_projects(base_image_ar_projects)
    channel = _release_channel_alias(release_channel)

    suf = _python_suffix(distro)
    if fips:
        suf = f"{suf}-fips"
    pyfrag = f"py{py_version}"
    runtime_alias = f"{py_version}{suf}" if channel == "stable" else f"{channel}-{pyfrag}{suf}"
    is_stable_channel = channel == "stable"
    channel_pinned_alias = (
        f"{runtime_alias}-{sha}" if is_stable_channel else f"{ver_patch}-{pyfrag}{suf}"
    )
    secondary_tag = _stable_or_channel_tag(
        is_stable_channel=is_stable_channel,
        stable_tag=f"{ver_patch}-{pyfrag}{suf}",
        channel_pinned_alias=channel_pinned_alias,
    )
    sha_tag = _stable_or_channel_tag(
        is_stable_channel=is_stable_channel,
        stable_tag=f"{py_version}{suf}-{sha}",
        channel_pinned_alias=channel_pinned_alias,
    )

    if licensed:
        gar_name = f"{ar_project}/langgraph-api"
        # Only publish to ECR for unlicensed images
        ecr_name = None
    else:
        gar_name = f"{ar_project}/langgraph-api-unlicensed"
        ecr_name = f"{ecr_prefix}/langgraph-api-unlicensed"

    tags: list[str] = []
    floating: list[str] = []
    if test_mode:
        test_tag = f"test-{pyfrag}{suf}"
        tags.append(f"{gar_name}:{test_tag}")
        if not licensed:
            for project in base_image_projects:
                tags.append(f"{project}/langgraph-api-unlicensed:{test_tag}")
        if not licensed:
            if ecr_name is None:
                raise ValueError("ecr_name must be set for unlicensed tags")
            tags.append(f"{ecr_name}:{test_tag}")
        return PublishTags(_sorted_unique(tags), [])

    if licensed:
        tags.append(f"{img_api_dh}:{sha_tag}")
        tags.append(f"{img_api_dh}:{secondary_tag}")
        floating.append(f"{img_api_dh}:{runtime_alias}")

    tags.append(f"{gar_name}:{secondary_tag}")
    floating.append(f"{gar_name}:{runtime_alias}")
    if not licensed:
        for project in base_image_projects:
            base_image_gar_name = f"{project}/langgraph-api-unlicensed"
            tags.append(f"{base_image_gar_name}:{secondary_tag}")
            floating.append(f"{base_image_gar_name}:{runtime_alias}")
        if ecr_name is None:
            raise ValueError("ecr_name must be set for unlicensed tags")
        tags.append(f"{ecr_name}:{secondary_tag}")
        floating.append(f"{ecr_name}:{runtime_alias}")

    if licensed and is_stable_channel:
        tags.append(f"{img_svr_dh}:{ver_patch}-{pyfrag}{suf}")
        floating.append(f"{img_svr_dh}:{ver_major}-{pyfrag}{suf}")
        floating.append(f"{img_svr_dh}:{ver_minor}-{pyfrag}{suf}")

    return PublishTags(_sorted_unique(tags), _sorted_unique(floating))


def compute_js_publish_tags(
    *,
    node_version: str,
    tag_suffix: str,
    licensed: bool,
    sha: str,
    ver_patch: str,
    release_channel: str,
    test_mode: bool,
    ar_project: str,
    ecr_prefix: str,
    img_js_dh: str,
    fips: bool = False,
    base_image_ar_projects: Iterable[str] = (),
) -> PublishTags:
    """Compute JS publish tags with workflow-compatible behavior."""
    node_version = _require_non_empty("node_version", node_version)
    if fips and tag_suffix != "wolfi":
        raise ValueError("fips is only supported for wolfi images")
    sha = _require_non_empty("sha", sha)
    ver_patch = _require_non_empty("ver_patch", ver_patch)
    ar_project = _require_non_empty("ar_project", ar_project)
    ecr_prefix = _require_non_empty("ecr_prefix", ecr_prefix)
    img_js_dh = _require_non_empty("img_js_dh", img_js_dh)
    base_image_projects = _normalize_projects(base_image_ar_projects)
    channel = _release_channel_alias(release_channel)

    suffix = f"-{tag_suffix}" if tag_suffix else ""
    if fips:
        suffix = f"{suffix}-fips"
    repo_base = "langgraphjs-api" if licensed else "langgraphjs-api-unlicensed"
    runtime_alias = (
        f"{node_version}{suffix}"
        if channel == "stable"
        else f"{channel}-node{node_version}{suffix}"
    )
    is_stable_channel = channel == "stable"
    channel_pinned_alias = (
        f"{runtime_alias}-{sha}" if is_stable_channel else f"{ver_patch}-node{node_version}{suffix}"
    )
    secondary_tag = _stable_or_channel_tag(
        is_stable_channel=is_stable_channel,
        stable_tag=f"{ver_patch}-node{node_version}{suffix}",
        channel_pinned_alias=channel_pinned_alias,
    )
    sha_tag = _stable_or_channel_tag(
        is_stable_channel=is_stable_channel,
        stable_tag=f"{node_version}{suffix}-{sha}",
        channel_pinned_alias=channel_pinned_alias,
    )

    tags: list[str] = []
    floating: list[str] = []
    if test_mode:
        test_tag = f"test-node{node_version}{suffix}"
        tags.append(f"{ar_project}/{repo_base}:{test_tag}")
        if not licensed:
            for project in base_image_projects:
                tags.append(f"{project}/{repo_base}:{test_tag}")
            tags.append(f"{ecr_prefix}/{repo_base}:{test_tag}")
        return PublishTags(_sorted_unique(tags), [])

    if licensed:
        tags.append(f"{img_js_dh}:{sha_tag}")
        tags.append(f"{img_js_dh}:{secondary_tag}")
        floating.append(f"{img_js_dh}:{runtime_alias}")

    gar_name = f"{ar_project}/{repo_base}"
    tags.append(f"{gar_name}:{secondary_tag}")
    floating.append(f"{gar_name}:{runtime_alias}")

    if not licensed:
        for project in base_image_projects:
            base_image_gar_name = f"{project}/{repo_base}"
            tags.append(f"{base_image_gar_name}:{secondary_tag}")
            floating.append(f"{base_image_gar_name}:{runtime_alias}")
        ecr_name = f"{ecr_prefix}/{repo_base}"
        tags.append(f"{ecr_name}:{secondary_tag}")
        floating.append(f"{ecr_name}:{runtime_alias}")

    return PublishTags(_sorted_unique(tags), _sorted_unique(floating))


def floating_tag_sources(
    *,
    regular: Iterable[str],
    floating: Iterable[str],
    version: str,
) -> list[tuple[str, str]]:
    """Pair each floating tag with its versioned tag in the same repository."""
    version = _require_non_empty("version", version)
    pinned: dict[str, str] = {}
    for tag in regular:
        repo, _, name = tag.rpartition(":")
        if name.startswith(f"{version}-"):
            pinned[repo] = tag
    pairs: list[tuple[str, str]] = []
    for tag in sorted(set(floating)):
        repo = tag.rpartition(":")[0]
        if repo not in pinned:
            raise ValueError(f"No {version} tag in {repo} to point {tag} at")
        pairs.append((tag, pinned[repo]))
    return pairs
