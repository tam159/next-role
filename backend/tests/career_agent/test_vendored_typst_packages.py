"""The Typst packages rendercv imports are vendored for the backend image.

rendercv bundles its own Typst package but not that package's dependencies, so
Typst downloads them on the first render in a fresh container. The Dockerfile
seeds Typst's cache from `vendor/typst_packages` instead. A rendercv upgrade
that imports another version would silently bring the download back: these
tests fail first.
"""

import re
from pathlib import Path

import rendercv

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_VENDOR_DIR = _BACKEND_DIR / "vendor" / "typst_packages"
_RENDERCV_DIR = Path(rendercv.__file__).parent

_IMPORT_RE = re.compile(r'@preview/([\w-]+):(\d+\.\d+\.\d+)"')

#: Served by rendercv itself, through the `package_path` it hands Typst.
_BUNDLED_WITH_RENDERCV = "rendercv"


def _imported_packages(root: Path) -> set[tuple[str, str]]:
    """`(name, version)` of every `@preview` package imported under `root`."""
    return {
        (name, version)
        for path in root.rglob("*.typ")
        for name, version in _IMPORT_RE.findall(path.read_text(encoding="utf-8"))
        if name != _BUNDLED_WITH_RENDERCV
    }


def test_every_typst_package_rendercv_needs_is_vendored():
    needed = _imported_packages(_RENDERCV_DIR)
    # An empty set means the scan broke or rendercv dropped the dependency;
    # in the second case, delete the vendored package and these tests.
    assert needed, "no @preview imports found in rendercv"

    # Vendored packages may import others, which Typst would download too.
    needed |= _imported_packages(_VENDOR_DIR)

    vendored = {
        (manifest.parent.parent.name, manifest.parent.name)
        for manifest in (_VENDOR_DIR / "preview").glob("*/*/typst.toml")
    }
    assert vendored == needed, (
        "backend/vendor/typst_packages is out of step with rendercv: copy the needed "
        "versions from github.com/typst/packages and delete the unused ones"
    )


def test_dockerfile_seeds_the_typst_cache():
    dockerfile = (_BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")

    assert "COPY vendor/typst_packages /root/.cache/typst/packages\n" in dockerfile
