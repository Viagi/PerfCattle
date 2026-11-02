"""Unity 连接的失败路径：等待窗口给足时间、保留真实原因、目标没跑就别连。"""
import time

from perfcattle.unity.manager import UnityCapture


def test_wait_connected_keeps_reason_even_if_cleared_mid_retry(monkeypatch):
    """重试会把 last_error 清空；等待结束时不能只剩一句兜底文案。"""
    capture = UnityCapture()
    capture.last_error = "protocol: handshake failed: timed out"

    def fake_wait(timeout):
        # 模拟一次新的 attach 尝试：start() 先把 last_error 置空再失败/超时。
        capture.last_error = None
        time.sleep(timeout)
        return False

    monkeypatch.setattr(capture._connected, "wait", fake_wait)

    result = capture.wait_connected(0.1)

    assert result["available"] is False
    assert "handshake failed" in result["msg"]


def test_wait_connected_falls_back_to_generic_message():
    capture = UnityCapture()
    capture.last_error = None

    result = capture.wait_connected(0)

    assert result["available"] is False
    assert result["msg"] == "unity is not connected"


def test_start_refuses_when_target_app_is_not_running(monkeypatch, tmp_path):
    capture = UnityCapture()
    monkeypatch.setattr(capture, "_new_staging_dir", lambda: str(tmp_path / "staging"))
    monkeypatch.setattr(capture, "_target_running", lambda *args, **kwargs: False)

    result = capture.start("device-1", "com.example.game")

    assert result["available"] is False
    assert "未运行" in result["msg"]
    assert capture.available is False
    assert capture.staging_dir is None
