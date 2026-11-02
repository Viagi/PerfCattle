# -*- coding: utf-8 -*-
"""GPU 性能采集器"""
import datetime
import os

from logzero import logger

from perfcattle.core.platform import Platform
from perfcattle.core.adb_client import adb
from perfcattle.core.metrics import MetricSample, MetricStatus
from perfcattle.collector.base import (
    ReusableCollector,
    CachedSample,
    CollectorUnavailableError,
    adb_shell,
)
from perfcattle.collector.gpu_stats import (
    probe_util_source,
    describe_util_unavailable,
    parse_util_text,
)


class GPU(ReusableCollector):
    ADB_TIMEOUT = 5
    SAMPLER_INTERVAL_SECONDS = 1.0
    SAMPLER_STALE_TTL_SECONDS = 5.0
    _gpu_cache = {}
    # deviceId -> (source, path, semantics) 或 None（探测失败）；设备不支持的
    # 结论整场会话只算一次，避免每秒重试四条 adb 命令。
    _util_source_map = {}
    _util_unavailable_reason = {}

    def __init__(self, pkgName, deviceId, platform=Platform.Android):
        self.pkgName = pkgName
        self.deviceId = deviceId
        self.platform = platform
        self._last_gpu = self._gpu_cache.get(self._cache_key())
        self._previous_busy = None
        self._previous_total = None
        # None until a second reading reveals whether the node is cumulative.
        self._gpu_counter_mode = None
        self._counter_semantics = "unknown"
        self._counter_source = "kgsl_gpubusy"

    @classmethod
    def _make_cache_key(cls, platform, deviceId, pkgName):
        return platform, deviceId, pkgName

    @classmethod
    def _object_cache_key(cls, pkgName, deviceId, platform=Platform.Android):
        return cls._make_cache_key(platform, deviceId, pkgName)

    @classmethod
    def clear(cls):
        super().clear()
        cls._gpu_cache.clear()
        cls._util_source_map.clear()
        cls._util_unavailable_reason.clear()

    def _cache_key(self):
        return self._make_cache_key(self.platform, self.deviceId, self.pkgName)

    def _fallback_gpu_value(self):
        if self._last_gpu is not None:
            return CachedSample(self._last_gpu)
        cached = self._gpu_cache.get(self._cache_key())
        if cached is not None:
            self._last_gpu = cached
            return CachedSample(cached)
        raise CollectorUnavailableError("no valid GPU sample")

    def _util_source(self):
        """返回本设备可读的 GPU 占用率节点，整场会话只探测一次。"""
        key = self.deviceId
        if key in GPU._util_source_map:
            return GPU._util_source_map[key]
        source = probe_util_source(key)
        GPU._util_source_map[key] = source
        if source is None:
            reason = describe_util_unavailable(key)
            GPU._util_unavailable_reason[key] = reason
            # 只报一次：不支持的机型每秒采样一次，重复上报会把日志刷爆。
            logger.warning("[GPU] %s", reason)
        elif source[0] != "kgsl_gpubusy":
            logger.info("[GPU] using %s (%s)", source[0], source[1])
        return source

    def _sample_android_gpu_rate(self):
        source = self._util_source()
        if source is None:
            raise CollectorUnavailableError(
                GPU._util_unavailable_reason.get(
                    self.deviceId, "GPU 占用率不可读：没有可用的 GPU 节点"
                )
            )
        name, path, semantics = source
        self._counter_source = name
        result = adb_shell(adb, cmd="cat {}".format(path), deviceId=self.deviceId, timeout=self.ADB_TIMEOUT)
        text = (result or "").strip()
        if semantics != "cumulative_delta":
            value = parse_util_text(text, semantics)
            if value is None:
                raise CollectorUnavailableError("no valid GPU sample: invalid GPU counter")
            self._last_gpu = value
            self._gpu_cache[self._cache_key()] = value
            self._counter_semantics = "window_ratio"
            return value
        parts = text.split()
        if len(parts) < 2:
            raise CollectorUnavailableError("no valid GPU sample: invalid GPU counter")
        try:
            busy, total = int(parts[0]), int(parts[1])
        except ValueError as exc:
            raise CollectorUnavailableError("no valid GPU sample: invalid GPU counter") from exc
        if busy == 0 and total == 0:
            # An idle Adreno reports ``0 0``. That is a real 0% reading, not a
            # broken counter; treating it as invalid stopped the GPU curve
            # whenever the game was paused or backgrounded.
            self._last_gpu = 0
            self._gpu_cache[self._cache_key()] = 0
            return 0
        if busy < 0 or total <= 0 or busy > total:
            raise CollectorUnavailableError("no valid GPU sample: invalid GPU counter")

        # ``gpubusy`` semantics differ per kernel: some report cumulative
        # cycles since boot, others the busy/total of the current window (the
        # pair then drops or stalls between reads). Detect which one we have
        # instead of assuming, otherwise a windowed node looks like a counter
        # reset on every sample and the GPU curve stops.
        ratio = round(busy / total * 100, 2)
        previous = (self._previous_busy, self._previous_total)
        self._previous_busy, self._previous_total = busy, total

        if self._gpu_counter_mode == "ratio":
            gpu = ratio
        elif previous[0] is None or previous[1] is None:
            # A single reading is a valid measurement under both semantics;
            # decide the mode once the next pair arrives.
            gpu = ratio
        elif busy == previous[0] and total == previous[1]:
            # Counter has not advanced (GPU idle). Report the ratio for this
            # sample without reclassifying the node's semantics.
            gpu = ratio
        elif busy < previous[0] or total < previous[1]:
            # Counters went backwards: the node is a per-window value.
            self._gpu_counter_mode = "ratio"
            self._counter_semantics = "window_ratio"
            gpu = ratio
        else:
            busy_delta = busy - previous[0]
            total_delta = total - previous[1]
            if busy_delta > total_delta:
                self._gpu_counter_mode = "ratio"
                self._counter_semantics = "window_ratio"
                gpu = ratio
            else:
                self._gpu_counter_mode = "delta"
                self._counter_semantics = "cumulative_delta"
                gpu = round(busy_delta / total_delta * 100, 2)

        self._last_gpu = gpu
        self._gpu_cache[self._cache_key()] = gpu
        return gpu

    def getAndroidGpuRate(self, unified=None):
        try:
            result = self._sampled_value("gpu", lambda: self._sample_android_gpu_rate(), interval=self.SAMPLER_INTERVAL_SECONDS, stale_ttl=self.SAMPLER_STALE_TTL_SECONDS, background=True)
            if isinstance(result, MetricSample):
                return result
            return result
        except Exception as e:
            cached = self._cached_sampled_value("gpu", max_age=self.SAMPLER_STALE_TTL_SECONDS)
            if cached is not None:
                logger.warning("[GPU] %s, using cached value", e)
                return cached
            # 机型本身不支持时，探测阶段已经报过一次原因，这里不必每秒重复。
            if self.deviceId in GPU._util_source_map and GPU._util_source_map[self.deviceId] is None:
                logger.debug("[GPU] %s, no cached value", e)
            else:
                logger.warning("[GPU] %s, no cached value", e)
            raise

    def getiOSGpuRate(self):
        from perfcattle.collector.ios_perf import IOSPerformance
        return IOSPerformance(self.pkgName, self.deviceId).getPerformance(IOSPerformance.gpu)

    def getGPU(self, noLog=False, unified=False):
        _f = self._get_report_store()
        gpu = self.getAndroidGpuRate() if self.platform == Platform.Android else self.getiOSGpuRate()
        if noLog is False:
            apm_time = datetime.datetime.now().strftime("%H:%M:%S.%f")
            log_value = gpu.value if isinstance(gpu, MetricSample) else gpu
            if not isinstance(gpu, MetricSample) or gpu.status in (MetricStatus.OK, MetricStatus.CACHED):
                _f.add_log(os.path.join(_f.report_dir, "gpu.log"), apm_time, log_value)
        if unified:
            return gpu.to_dict() if isinstance(gpu, MetricSample) else MetricSample.ok("gpu", gpu, unit="percent", source=self._counter_source, aggregation=self._counter_semantics).to_dict()
        return gpu
