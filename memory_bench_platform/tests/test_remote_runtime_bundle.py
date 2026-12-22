from __future__ import annotations

import tarfile

from skills.benchmarks.locomo.tooling.test_entrypoints.build_remote_runtime_bundle import (
    build_bundle,
)


def test_remote_runtime_bundle_contains_installed_runtime_layout(tmp_path):
    bundle = tmp_path / "runtime.tar.gz"
    build_bundle(bundle)

    with tarfile.open(bundle, "r:gz") as archive:
        names = set(archive.getnames())

    assert "locomo_test/locomo_test/cli.py" in names
    assert "locomo_test/configs/openviking-small-stable.toml" in names
    assert "memory_bench_platform/memory_bench_platform/cli.py" in names
    assert "memory_bench_platform/skills/benchmarks/locomo/manifest.yaml" in names
    assert "memory_bench_platform/schemas/benchmark-manifest.schema.json" in names


def test_checkout_takes_priority_over_separate_legacy_package(monkeypatch, tmp_path):
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from skills.benchmarks.locomo.tooling.test_entrypoints import build_remote_runtime_bundle as runtime

    monkeypatch.setitem(sys.modules, "locomo_test", SimpleNamespace(__file__=str(tmp_path / "__init__.py")))
    assert runtime._locomo_package_root() == Path(__file__).resolve().parents[2] / "locomo_test/locomo_test"


def test_platform_alone_does_not_use_unrelated_locomo_package(tmp_path, monkeypatch):
    import pytest
    from skills.benchmarks.locomo.tooling.test_entrypoints import build_remote_runtime_bundle as runtime

    def missing(name):
        raise runtime.PackageNotFoundError(name)

    monkeypatch.setattr(runtime, "__file__", str(tmp_path / "skills/benchmarks/locomo/tooling/test_entrypoints/build.py"))
    monkeypatch.setattr(runtime, "distribution", missing)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "locomo_test").mkdir()
    (tmp_path / "locomo_test/__init__.py").touch()
    (tmp_path / "locomo_test/cli.py").touch()
    with pytest.raises(RuntimeError, match="repository root"):
        runtime._locomo_package_root()
