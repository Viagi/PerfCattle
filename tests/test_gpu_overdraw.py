"""GpuOverdraw: windowed overdraw ratio from Adreno RB perfcounters."""
from perfcattle.collector.gpu_counters import GpuOverdraw
from perfcattle.core.platform import Platform


def _overdraw(read_values):
    ov = GpuOverdraw("device")
    ov._bandwidth.prepare = lambda: True
    ov._read_raw = lambda: read_values.pop(0)
    return ov


def test_overdraw_is_window_ratio_of_two_reads():
    ov = _overdraw([(1000, 400), (1100, 450)])
    # First sample only records the baseline; the ratio needs two reads.
    assert ov.sample(Platform.Android) == {}
    assert ov.sample(Platform.Android) == {"gpu_overdraw": 2.0}


def test_overdraw_skips_window_without_depth_pass():
    ov = _overdraw([(1000, 400), (1000, 400)])
    ov.sample(Platform.Android)
    assert ov.sample(Platform.Android) == {}


def test_overdraw_skips_counter_reset():
    ov = _overdraw([(1000, 400), (50, 20)])
    ov.sample(Platform.Android)
    assert ov.sample(Platform.Android) == {}


def test_overdraw_absent_on_non_android():
    ov = _overdraw([(1000, 400)])
    assert ov.sample(Platform.iOS) == {}


def test_overdraw_caches_recent_value():
    ov = _overdraw([(1000, 400), (1100, 450)])
    ov.sample(Platform.Android)
    first = ov.sample(Platform.Android)
    assert first == {"gpu_overdraw": 2.0}
    # The cached value is returned without another raw read.
    assert ov.sample(Platform.Android) == first
