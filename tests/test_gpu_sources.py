"""GPU 占用率的多数据源探测。

背景：不少机型（user 版 + SELinux Enforcing）对 shell 关掉了 kgsl sysfs，
但同机往往还有 /sys/kernel/gpu/gpu_busy 之类的节点可读。主 GPU 曲线过去
只读 kgsl，读不到就整条曲线是空的；这里覆盖“换源”和“全部不可读时的说明”。
"""
from unittest.mock import MagicMock

import pytest

from perfcattle.collector import gpu as gpu_module
from perfcattle.collector import gpu_stats as gpu_stats_module
from perfcattle.collector.gpu import GPU

KGSL = "/sys/class/kgsl/kgsl-3d0/gpubusy"
KERNEL_BUSY = "/sys/kernel/gpu/gpu_busy"


@pytest.fixture(autouse=True)
def clear_gpu_caches():
    GPU.clear()
    yield
    GPU.clear()


def _mock_adb(responses):
    """responses: path -> 输出；未列出的节点抛错（模拟无权限）。"""

    def shell(cmd, deviceId=None, timeout=None):
        path = cmd.strip()
        if path.startswith("cat "):
            path = path[4:].strip()
        for key, value in responses.items():
            if path == key:
                return value
        raise RuntimeError("Permission denied")

    mock = MagicMock()
    mock.shell.side_effect = shell
    return mock


def test_gpu_falls_back_to_kernel_busy_node(monkeypatch):
    mock = _mock_adb({KERNEL_BUSY: "37\n"})
    monkeypatch.setattr(gpu_stats_module, "adb", mock)
    monkeypatch.setattr(gpu_module, "adb", mock)

    gpu = GPU("com.example", "device-fallback")

    assert gpu._sample_android_gpu_rate() == 37.0
    assert gpu._counter_source == "kernel_gpu_busy"


def test_gpu_uses_kernel_node_after_kgsl_was_cached_unreadable(monkeypatch):
    """探测结果按设备缓存，不会每秒把四条节点再问一遍。"""
    calls = {"count": 0}

    def shell(cmd, deviceId=None, timeout=None):
        calls["count"] += 1
        text = "Permission denied"
        if cmd.strip().endswith(KERNEL_BUSY):
            return "12\n"
        return text

    mock = MagicMock()
    mock.shell.side_effect = shell
    monkeypatch.setattr(gpu_stats_module, "adb", mock)
    monkeypatch.setattr(gpu_module, "adb", mock)

    gpu = GPU("com.example", "device-cached")
    assert gpu._sample_android_gpu_rate() == 12.0
    after_first = calls["count"]
    assert gpu._sample_android_gpu_rate() == 12.0
    # 第二次采样只需要读一次节点，不再重复探测。
    assert calls["count"] == after_first + 1


def test_gpu_unavailable_reports_why_and_probes_once(monkeypatch):
    calls = {"count": 0}

    def shell(cmd, deviceId=None, timeout=None):
        calls["count"] += 1
        return "cat: {}: Permission denied".format(KGSL)

    mock = MagicMock()
    mock.shell.side_effect = shell
    monkeypatch.setattr(gpu_stats_module, "adb", mock)
    monkeypatch.setattr(gpu_module, "adb", mock)

    gpu = GPU("com.example", "device-blocked")
    with pytest.raises(RuntimeError) as first:
        gpu._sample_android_gpu_rate()
    message = str(first.value)
    assert "不可读" in message
    assert "Permission denied" in message

    after_first = calls["count"]
    with pytest.raises(RuntimeError):
        gpu._sample_android_gpu_rate()
    # 结论已缓存：第二次采样不再探测四个节点。
    assert calls["count"] == after_first
