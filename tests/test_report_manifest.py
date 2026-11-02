"""Report package export excludes raw 1-second logs but keeps a manifest."""
import json
import zipfile

from perfcattle.report.package_export import ReportPackageExporter
from perfcattle.report.manager import ReportStore
from tests.test_compare_export import _write_report
from tests.test_unity_hotspots import _stream


def test_single_report_export_excludes_raw_logs_but_keeps_manifest(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "report").mkdir()
    store = ReportStore()
    report_dir = tmp_path / "report"
    raw_path = _stream(tmp_path)
    _write_report(report_dir, "run_a", raw_path=raw_path)

    exporter = ReportPackageExporter(log_io=store)
    result = exporter.export("Android", "run_a")

    assert result["package"] is True
    root = "run_a_export/"
    with zipfile.ZipFile(result["path"]) as bundle:
        names = set(bundle.namelist())
        # 1 秒采样的原始日志不再打入导出包。
        for name in (
            "cpu_app.log",
            "cpu_sys.log",
            "mem_total.log",
            "fps.log",
            "unity_stats.log",
            "gpu_stats.log",
        ):
            assert root + name not in names, name

        # 汇总、元信息与逐帧 Unity 数据保留，且都挂在同名根目录下。
        for name in (
            "run_a.xls",
            "result.json",
            "manifest.json",
            "unity/profiler.raw",
            "unity/profiler.json",
            "unity/meta.json",
        ):
            assert root + name in names, name

        manifest = json.loads(bundle.read(root + "manifest.json").decode("utf-8"))
        assert manifest["format"] == "perfcattle-report-manifest"
        assert manifest["root"] == "run_a_export"
        paths = {entry["path"] for entry in manifest["files"]}
        assert root + "run_a.xls" in paths
        assert root + "unity/profiler.raw" in paths
        assert root + "cpu_app.log" not in paths
