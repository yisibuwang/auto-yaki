"""Tests for external Nonoka Sub X detector and live Sidecar handshake."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from app.adapters.nonoka_detector import NonokaDetector, resolve_runtime_dir
from app.adapters.nonoka_sidecar import NonokaExternalAdapter
from app.db.models import NonokaStatus


def test_detector_reports_not_installed_for_missing_dir(tmp_path: Path) -> None:
    detector = NonokaDetector(
        data_dir_override=tmp_path / "does-not-exist",
        skip_process_check=True,
    )
    res = detector.detect()
    assert res.status == NonokaStatus.NOT_INSTALLED
    assert not res.can_run_ai


def test_detector_resolves_official_app_resources_and_storage_json(tmp_path: Path) -> None:
    data_dir = tmp_path / "Nonoka X"
    relocated_runtime = tmp_path / "CustomRuntime"
    relocated_runtime.mkdir(parents=True)
    data_dir.mkdir(parents=True)

    (data_dir / "storage.json").write_text(
        json.dumps({"schema": 1, "runtimeDir": str(relocated_runtime)}),
        encoding="utf-8",
    )
    script_dir = data_dir / "app-resources" / "abc12345" / "nonoka_x" / "scripts"
    script_dir.mkdir(parents=True)
    (script_dir / "run_local_sidecar.py").write_text("# stub\n", encoding="utf-8")
    (data_dir / "app-resources" / "abc12345" / "nonoka_x" / "engines").mkdir(parents=True)

    # Without bootstrap python -> RUNTIME_INCOMPLETE
    det_incomplete = NonokaDetector(
        data_dir_override=data_dir,
        skip_process_check=True,
        skip_python_probe=True,
    )
    res1 = det_incomplete.detect()
    assert res1.status == NonokaStatus.RUNTIME_INCOMPLETE
    assert resolve_runtime_dir(data_dir) == relocated_runtime

    # With bootstrap python -> READY
    py_exe = data_dir / "bootstrap" / "launcher" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python3")
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("", encoding="utf-8")

    det_ready = NonokaDetector(
        data_dir_override=data_dir,
        skip_process_check=True,
        skip_python_probe=True,
    )
    res2 = det_ready.detect()
    assert res2.status == NonokaStatus.READY
    assert res2.can_run_ai
    assert Path(res2.install_dir) == relocated_runtime


def test_live_sidecar_handshake_against_local_vendor_checkout(tmp_path: Path) -> None:
    """Integration check: verify external sidecar handshake protocol against vendor/nonoka-sub-x."""
    vendor_root = Path(__file__).resolve().parents[2] / "vendor" / "nonoka-sub-x"
    if not (vendor_root / "scripts" / "run_local_sidecar.py").is_file():
        pytest.skip("vendor/nonoka-sub-x not present")

    data_dir = tmp_path / "nonoka-data"
    data_dir.mkdir(parents=True)
    detector = NonokaDetector(
        data_dir_override=data_dir,
        source_dir_override=vendor_root,
        python_override=sys.executable,
        skip_process_check=True,
    )
    res = detector.detect()
    assert res.status == NonokaStatus.READY

    adapter = NonokaExternalAdapter(detector, startup_timeout_sec=20.0)
    try:
        caps = adapter.start_session()
        assert isinstance(caps, dict)
        assert adapter.is_running
    finally:
        adapter.stop_session()
        assert not adapter.is_running
