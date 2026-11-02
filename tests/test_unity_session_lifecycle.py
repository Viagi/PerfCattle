"""Unity 连接的生命周期：离开页面释放会话、主动连接前先释放旧占用。

PlayerConnection 只有一个槽位，退出页面时残留的空闲会话会让下一次连接
一直握手超时，这里的用例锁住“主动连接前先释放”和“录制中不被误停”两条规则。
"""
import os

import pytest

from perfcattle.unity.manager import UnityCapture


class FakeBackend:
    mode = "protocol"

    def __init__(self, files=None):
        self.files = files if files is not None else [{"name": "profiler.raw", "size": 1024}]

    def status(self):
        return {}

    def stop(self, discard=False):
        return {"status": 1}

    def close(self):
        return None


def _idle_capture(tmp_path, recording=False, files=None):
    capture = UnityCapture()
    capture.device = "device-1"
    capture.pkg = "com.example.game"
    capture.mode = "protocol"
    capture.backend = FakeBackend(files)
    capture.available = True
    capture.recording = recording
    staging = tmp_path / "unity_20260101_000000"
    staging.mkdir(exist_ok=True)
    capture.staging_dir = str(staging)
    return capture, staging


def test_arm_fresh_releases_previous_idle_session(monkeypatch, tmp_path):
    capture, _ = _idle_capture(tmp_path)
    monkeypatch.setattr(capture, "_auto_connect_loop", lambda *a, **k: None)
    monkeypatch.setattr(capture, "_target_running", lambda *a, **k: True)

    capture.arm("device-1", "com.example.game", fresh=True)

    assert capture.available is False
    assert capture.backend is None


def test_arm_without_fresh_keeps_live_session(monkeypatch, tmp_path):
    capture, _ = _idle_capture(tmp_path)
    monkeypatch.setattr(capture, "_auto_connect_loop", lambda *a, **k: None)

    result = capture.arm("device-1", "com.example.game")

    assert result["available"] is True
    assert capture.available is True


def test_disarm_idle_only_leaves_recording_session_alone(tmp_path):
    capture, _ = _idle_capture(tmp_path, recording=True)

    result = capture.disarm(stop=True, discard=True, idle_only=True)

    assert capture.available is True
    assert result["available"] is True


def test_stop_keeps_files_from_an_interrupted_recording(tmp_path):
    capture, staging = _idle_capture(tmp_path, recording=True)

    capture.stop(discard=True)

    # 录制中途离开页面：连接释放，但已经写到磁盘的数据不能删。
    assert capture.available is False
    assert os.path.isdir(str(staging))


def test_stop_discards_a_staging_dir_with_nothing_captured(tmp_path):
    capture, staging = _idle_capture(tmp_path, recording=False, files=[])

    capture.stop(discard=True)

    assert not os.path.isdir(str(staging))
    assert capture.staging_dir is None


def test_attach_finished_after_disarm_is_dropped(tmp_path):
    """取消发生在握手期间：会话不能留下来继续占着 PlayerConnection。"""
    capture = UnityCapture()
    staging = tmp_path / "unity_20260101_000000"
    staging.mkdir()
    capture.staging_dir = str(staging)
    capture._auto_generation = 5

    result = capture._attach_cancelled(4, FakeBackend(files=[]))

    assert result["available"] is False
    assert "cancelled" in result["msg"]
    assert capture.available is False
    assert capture.staging_dir is None
    assert not staging.exists()


def test_attach_for_current_generation_is_adopted(tmp_path):
    capture = UnityCapture()
    capture._auto_generation = 7

    assert capture._attach_cancelled(7, FakeBackend()) is None
