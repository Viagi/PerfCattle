# -*- coding: utf-8 -*-
"""GPU 显存读写带宽采集（Adreno 硬件计数器）。

对应 Snapdragon Profiler 的 GPU Memory Stats：
    a7xx / a8xx (GBIF): read = group 13 selectors 34+35, write = 46+47
    a6xx       (VBIF):  read = group 13 selector 63,    write = 84

一个 data beat 为 32 字节，输出单位 MB/s（按 1e6 计算）。
需要 /dev/kgsl-3d0 的 perfcounter 权限；被 SELinux 限制的机型上
prepare() 失败，指标直接缺席，不影响其他采集。
"""
import os
import subprocess
import time

from logzero import logger

from perfcattle.core.adb_client import adb
from perfcattle.core.platform import Platform

_BIN_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
    "assets", "bin", "android", "arm64",
)
_LOCAL_TOOL = os.path.join(_BIN_DIR, "gpu_counters")
_REMOTE_DIR = "/data/local/tmp/perfcattle"
_REMOTE_TOOL = f"{_REMOTE_DIR}/gpu_counters"
_PERFCOUNTER = "/sys/class/kgsl/kgsl-3d0/perfcounter"

_READY = {}  # deviceId -> True once the helper has been pushed successfully


def _decode(value):
    if isinstance(value, str):
        return value.strip()
    try:
        return value.decode("utf-8").strip()
    except UnicodeDecodeError:
        return value.decode("gbk", errors="replace").strip()


def _run(device_id, args, timeout=None):
    try:
        proc = subprocess.run(
            [adb.adb_path, "-s", device_id, *args],
            capture_output=True,
            timeout=timeout,
        )
        return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except Exception as e:
        return -1, "", str(e)


class GpuBandwidth(object):
    """采样 GPU 显存读写带宽（MB/s），设备不支持时返回 {}。"""

    INTERVAL_MS = 500

    def __init__(self, deviceId):
        self.deviceId = deviceId
        self._last_data = None
        self._last_ts = 0.0

    def _shell(self, cmd, timeout=10):
        return _run(self.deviceId, ["shell", cmd], timeout=timeout)

    def _push_tool(self):
        self._shell(f"mkdir -p {_REMOTE_DIR}")
        code, out, err = _run(
            self.deviceId, ["push", _LOCAL_TOOL, _REMOTE_TOOL], timeout=20
        )
        if code != 0:
            logger.debug(f"gpu bandwidth: push failed: {err or out}")
            return False
        self._shell(f"chmod 755 {_REMOTE_TOOL}")
        return True

    def prepare(self):
        if _READY.get(self.deviceId):
            return True
        if not os.path.exists(_LOCAL_TOOL):
            logger.debug("gpu bandwidth: helper binary missing")
            return False
        code, out, err = self._shell(f"ls {_PERFCOUNTER}")
        if code != 0 or "No such file" in (out + err):
            return False
        code, out, err = self._shell(f"echo 1 > {_PERFCOUNTER}")
        if code != 0 or "Permission" in (out + err) or "denied" in (out + err):
            return False
        if not self._push_tool():
            return False
        _READY[self.deviceId] = True
        return True

    def sample(self, platform=Platform.Android):
        if platform != Platform.Android:
            return {}
        if not self.prepare():
            return {}

        now = time.time()
        if self._last_data is not None and now - self._last_ts < 1.5:
            return dict(self._last_data)

        code, out, err = self._shell(
            f"{_REMOTE_TOOL} --bandwidth --interval-ms {self.INTERVAL_MS} --count 1"
        )
        lines = [line for line in (out or "").splitlines() if "," in line]
        for line in reversed(lines):
            parts = line.split(",")
            try:
                read = round(float(parts[1]), 2)
                write = round(float(parts[2]), 2)
            except (IndexError, ValueError):
                continue
            self._last_data = {"gpu_bw_read": read, "gpu_bw_write": write}
            self._last_ts = time.time()
            return dict(self._last_data)

        _READY.pop(self.deviceId, None)
        return {}


class GpuOverdraw(object):
    """采样 Adreno 硬件片段倍率（平均每个像素的片段着色倍率）。

    overdraw = PERF_RB_PS_INVOCATIONS / PERF_RB_Z_PASS，即片段着色调用数
    除以通过深度测试的片段数。两个计数器都在 RB 组（group 11），a6xx 与
    a7xx 的 selector 一致（见 Mesa freedreno ``*_perfcntrs.xml``）：

        shaded (PERF_RB_PS_INVOCATIONS) = 11:22
        passed  (PERF_RB_Z_PASS)        = 11:17

    kgsl perfcounter 是 GPU 全局且累加的：两次采样之间做差再取比值，得到
    该窗口内的平均 overdraw。设备不支持 / 权限不足时返回 {}，不影响其他
    采集。
    """

    SHADED = (11, 22)
    PASSED = (11, 17)
    CACHE_SECONDS = 1.5

    def __init__(self, deviceId):
        self.deviceId = deviceId
        self._bandwidth = GpuBandwidth(deviceId)
        self._last_shaded = None
        self._last_passed = None
        self._last_data = None
        self._last_ts = 0.0

    def _read_raw(self):
        """读一次两个计数器的累计值，返回 (shaded, passed) 或 (None, None)。"""
        code, out, err = _run(
            self.deviceId,
            [
                "shell",
                f"{_REMOTE_TOOL} --read "
                f"{self.SHADED[0]}:{self.SHADED[1]},"
                f"{self.PASSED[0]}:{self.PASSED[1]} --count 1",
            ],
            timeout=10,
        )
        # `--read` 每行形如 `<timestamp>,<shaded>,<passed>`（累计原始值），
        # 也可能不带时间戳；这里取最后两个逗号字段，兼容两种布局。
        for line in reversed((out or "").splitlines()):
            if "," not in line:
                continue
            parts = line.split(",")
            if len(parts) < 2:
                continue
            try:
                shaded = int(float(parts[-2]))
                passed = int(float(parts[-1]))
            except (IndexError, ValueError):
                continue
            if shaded < 0 or passed <= 0:
                continue
            return shaded, passed
        return None, None

    def sample(self, platform=Platform.Android):
        if platform != Platform.Android:
            return {}
        if not self._bandwidth.prepare():
            return {}
        now = time.time()
        if self._last_data is not None and now - self._last_ts < self.CACHE_SECONDS:
            return dict(self._last_data)

        shaded, passed = self._read_raw()
        if shaded is None or passed is None:
            return {}

        if self._last_shaded is not None and self._last_passed is not None:
            d_shaded = shaded - self._last_shaded
            d_passed = passed - self._last_passed
            self._last_shaded, self._last_passed = shaded, passed
            # 计数器复位（差值为负）或窗口内没有通过深度的片段时缺值。
            if d_passed <= 0 or d_shaded < 0:
                return {}
            self._last_data = {"gpu_overdraw": round(d_shaded / d_passed, 2)}
            self._last_ts = time.time()
            return dict(self._last_data)

        # 首次采样只记录基准，下一次采样才能算出窗口比值。
        self._last_shaded, self._last_passed = shaded, passed
        return {}
