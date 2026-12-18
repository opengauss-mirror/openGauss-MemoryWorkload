from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, distribution
import shutil
import tarfile
import tempfile
from pathlib import Path

import memory_bench_platform
import schemas
import skills


def _locomo_package_root() -> Path:
    # Resolve the checkout or unified wheel, never an unrelated locomo_test on sys.path.
    platform_root = Path(__file__).resolve().parents[5]
    source = platform_root.parent / "locomo_test" / "locomo_test"
    if platform_root.name == "memory_bench_platform" and (source / "cli.py").is_file():
        return source
    try:
        bundled = Path(distribution("memory-workload-test").locate_file("locomo_test"))
    except PackageNotFoundError:
        pass
    else:
        if bundled.resolve().parent == platform_root and (bundled / "cli.py").is_file():
            return bundled
    raise RuntimeError(
        "LoCoMo external runners require the unified installation. "
        "Run python3 -m pip install -e . from the repository root."
    )


def _locomo_configs_root(package_root: Path) -> Path:
    packaged_configs = package_root / "configs"
    if packaged_configs.is_dir():
        return packaged_configs
    source_configs = package_root.parent / "configs"
    if source_configs.is_dir():
        return source_configs
    raise RuntimeError("locomo-test configuration files are unavailable")


def build_bundle(output_path: Path) -> None:
    """Build the source layout expected by the remote LoCoMo runner."""
    locomo_package_root = _locomo_package_root()
    with tempfile.TemporaryDirectory(prefix="locomo-runtime-bundle-") as tmp:
        staging = Path(tmp)
        locomo_root = staging / "locomo_test"
        platform_root = staging / "memory_bench_platform"
        locomo_root.mkdir()
        platform_root.mkdir()

        shutil.copytree(locomo_package_root, locomo_root / "locomo_test")
        shutil.copytree(
            _locomo_configs_root(locomo_package_root),
            locomo_root / "configs",
        )
        shutil.copytree(
            Path(memory_bench_platform.__file__).resolve().parent,
            platform_root / "memory_bench_platform",
        )
        shutil.copytree(Path(skills.__file__).resolve().parent, platform_root / "skills")
        shutil.copytree(Path(schemas.__file__).resolve().parent, platform_root / "schemas")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(output_path, "w:gz") as archive:
            archive.add(locomo_root, arcname="locomo_test")
            archive.add(platform_root, arcname="memory_bench_platform")


def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output")
    mode.add_argument("--print-locomo-root", action="store_true")
    args = parser.parse_args()
    if args.print_locomo_root:
        print(_locomo_package_root().parent)
    else:
        build_bundle(Path(args.output))


if __name__ == "__main__":
    main()
