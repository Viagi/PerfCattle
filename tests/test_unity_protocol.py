"""Protocol capture: profiler.raw is opened at the recording start."""
import struct
from unittest.mock import patch

import pytest

from perfcattle.unity.profiles import FEATURE_PROFILER_STREAM
from perfcattle.unity.protocol import UnityProtocolSession


class FakeProfile:
    label = "Unity 2022.3"

    @staticmethod
    def supports(feature):
        return feature == FEATURE_PROFILER_STREAM

    @staticmethod
    def message(area, name):
        return "0" * 32


def _session():
    session = UnityProtocolSession("device", "com.example.game")
    session._running = True
    session.deep_profiling = True
    session.areas = ["CPU", "GPU"]
    session.profile = FakeProfile()
    return session


def _frame_debugger_session():
    session = _session()
    session.sock = object()
    session.profile.supports = staticmethod(lambda feature: True)
    session.profile.message = staticmethod(
        lambda group, name: "8f448ceb744d42ba80a854f56e43b77e"
    )
    return session


def _pad(out):
    while len(out) % 4:
        out.append(0)


def _put_string(out, text):
    _pad(out)
    data = text.encode("utf-8")
    out += struct.pack("<I", len(data))
    out += data


def _event_list_message(frame_hash, limit, total, events):
    out = bytearray(
        struct.pack("<6I", 21, 5, frame_hash, limit, total, len(events))
    )
    for name, event_type in events:
        _put_string(out, name)
        out += struct.pack("<I", event_type)
    return bytes(out)


def _detail_message(index=0, **overrides):
    values = {
        "strings": [
            "RT_Main",
            "OriginalShader",
            "RealShader",
            "ForwardBase",
            "PassName",
            "ComputeName",
            "ComputeKernel",
            "RayTracingShader",
            "RayGen",
            "RayPass",
            "AccelerationStructure",
        ],
        "vertex_count": 120,
        "index_count": 240,
        "instance_count": 1,
        "draw_call_count": 1,
        "sub_shader_index": 0,
        "shader_pass_index": 1,
        "compute": [0, 0, 0, 0, 0, 0],
        "ray": [0, 0, 0, 0, 0, 0],
        "mesh_subset": 0,
        "render_target": [1920, 1080, 4, 2, 0, 0, 0, 0, 0, 0],
        "render_target_clear": [0.1, 0.2, 0.3, 1.0, 1.0],
        "render_target_clear_stencil": 0,
        "render_target_count": 1,
        "render_target_flags": [1, 0, 1],
        "preview": None,
        "state_flags": [0, 0],
        "raster": [2, 0, 1.5],
        "raster_flags": [1, 0],
        "depth": [1, 3],
        "stencil": [0, 255, 255, 0, 1, 2, 3, 4, 5, 6, 7, 8],
        "stencil_ref": 1,
        "clear_color": [0.4, 0.5, 0.6, 1.0, 0.9],
        "clear_stencil": 7,
        "batch_break_cause": 2,
        "shader_info": {
            "keywords": [("_MAIN_LIGHT_SHADOWS", 5, True, False)],
            "floats": [("_Time", 1, 12.5)],
            "ints": [("_Layer", 0, 3)],
            "vectors": [("_Color", 0, [1.0, 0.5, 0.25, 1.0])],
            "matrices": [("_World", 0, list(range(16)))],
            "textures": [("_MainTex", 1, "_MainTex")],
        },
        "mesh": {
            "name": "Cube",
            "vertices": [(1.0, 2.0, 3.0), (4.0, 5.0, 6.0)],
            "index_format": 1,
            "submeshes": [
                {"index_count": 3, "first_index": 0, "indices": [0, 1, 2]}
            ],
        },
    }
    string_names = [
        "render_target_name",
        "original_shader_name",
        "real_shader_name",
        "pass_light_mode",
        "pass_name",
        "compute_shader_name",
        "compute_shader_kernel_name",
        "ray_tracing_shader_name",
        "ray_tracing_shader_ray_gen_shader_name",
        "ray_tracing_shader_pass_name",
        "ray_tracing_shader_acceleration_structure_name",
    ]
    for position, name in enumerate(string_names):
        if name in overrides:
            values["strings"][position] = overrides[name]
    values.update(
        {key: value for key, value in overrides.items() if key not in string_names}
    )
    out = bytearray(struct.pack("<II", 21, 6))
    for text in values["strings"]:
        _put_string(out, text)
    _pad(out)
    out += struct.pack(
        "<7I",
        index,
        values["vertex_count"],
        values["index_count"],
        values["instance_count"],
        values["draw_call_count"],
        values["sub_shader_index"],
        values["shader_pass_index"],
    )
    out += struct.pack("<6I", *values["compute"])
    out += struct.pack("<6I", *values["ray"])
    out += struct.pack("<I", values["mesh_subset"])
    out += struct.pack("<10I", *values["render_target"])
    out += struct.pack("<5f", *values["render_target_clear"])
    out += struct.pack(
        "<2I",
        values["render_target_clear_stencil"],
        values["render_target_count"],
    )
    out += bytes(1 if flag else 0 for flag in values["render_target_flags"])
    preview = values["preview"]
    if preview is None:
        out += struct.pack("<II", 0, 0)
    else:
        width, height, pixels = preview
        out += struct.pack("<II", width, height)
        out += pixels
    _pad(out)
    out += bytes(1 if flag else 0 for flag in values["state_flags"])
    _pad(out)
    blend_count = 8 if values["state_flags"][1] else 1
    for _ in range(blend_count):
        out += bytes([0x0F, 1, 0, 1, 0, 0, 0])
    _pad(out)
    out += struct.pack(
        "<IIf", values["raster"][0], values["raster"][1], values["raster"][2]
    )
    out += bytes(1 if flag else 0 for flag in values["raster_flags"])
    out += struct.pack("<B", values["depth"][0])
    out += struct.pack("<B", values["depth"][1])
    _pad(out)
    out += bytes(values["stencil"][0:1])
    out += bytes(values["stencil"][1:12])
    out += struct.pack(
        "<I5f2I",
        values["stencil_ref"],
        *values["clear_color"],
        values["clear_stencil"],
        values["batch_break_cause"],
    )
    shader_info = values["shader_info"]
    out += struct.pack(
        "<6I",
        len(shader_info["keywords"]),
        len(shader_info["floats"]),
        len(shader_info["ints"]),
        len(shader_info["vectors"]),
        len(shader_info["matrices"]),
        len(shader_info["textures"]),
    )
    for name, flags, is_global, is_dynamic in shader_info["keywords"]:
        _put_string(out, name)
        _pad(out)
        out += struct.pack("<I", flags)
        out += bytes([1 if is_global else 0, 1 if is_dynamic else 0])
    for name, flags, value in shader_info["floats"]:
        _put_string(out, name)
        _pad(out)
        out += struct.pack("<If", flags, value)
    for name, flags, value in shader_info["ints"]:
        _put_string(out, name)
        _pad(out)
        out += struct.pack("<II", flags, value)
    for name, flags, vector in shader_info["vectors"]:
        _put_string(out, name)
        _pad(out)
        out += struct.pack("<I4f", flags, *vector)
    for name, flags, matrix in shader_info["matrices"]:
        _put_string(out, name)
        _pad(out)
        out += struct.pack("<I16f", flags, *matrix)
    for name, flags, texture_name in shader_info["textures"]:
        _put_string(out, name)
        _pad(out)
        out += struct.pack("<I", flags)
        _put_string(out, texture_name)
    mesh = values["mesh"]
    if mesh is None:
        _put_string(out, "<NotAvailable>")
        out += struct.pack("<I", 0)
    else:
        _put_string(out, mesh["name"])
        _pad(out)
        out += struct.pack("<I", len(mesh["vertices"]))
        for vertex in mesh["vertices"]:
            out += struct.pack("<3f", *vertex)
        out += struct.pack("<II", mesh["index_format"], len(mesh["submeshes"]))
        for submesh in mesh["submeshes"]:
            out += struct.pack(
                "<II", submesh["index_count"], submesh.get("first_index", 0)
            )
            if mesh["index_format"] == 1:
                out += struct.pack(
                    "<{}I".format(submesh["index_count"]), *submesh["indices"]
                )
            else:
                out += struct.pack(
                    "<{}H".format(submesh["index_count"]), *submesh["indices"]
                )
    return bytes(out)


def test_find_port_prefers_the_active_player_connection_port():
    session = UnityProtocolSession("device", "com.example.game", pid=123)
    session._shell = lambda cmd: (
        0,
        "10493" if cmd.startswith("stat ") else
        """sl\n  0: 00000000:D6D8 00000000:0000 0A 00000000:00000000 00:00000000 00000000 10493\n  1: 00000000:D6D9 00000000:0000 0A 00000000:00000000 00:00000000 00000000 10493""",
    )

    assert session._find_port() == 55001


def test_frame_debugger_message_guids_are_registered():
    from perfcattle.unity.profiles import UNITY_2022_3

    assert UNITY_2022_3.frame_debugger["editor_to_player"] == "035c0cae2e03494894aabe3955d4bf43"
    assert UNITY_2022_3.frame_debugger["player_to_editor"] == "8f448ceb744d42ba80a854f56e43b77e"


def test_frame_debugger_payload_command_uses_protocol_version_and_command():
    from perfcattle.unity.protocol import frame_debugger_payload

    assert frame_debugger_payload(0) == bytes.fromhex("1500000000000000")
    assert frame_debugger_payload(1) == bytes.fromhex("1500000001000000")
    assert frame_debugger_payload(2, 3) == bytes.fromhex("150000000200000003000000")


def test_frame_debugger_payload_rejects_unknown_command():
    from perfcattle.unity.protocol import frame_debugger_payload

    with pytest.raises(ValueError, match="unsupported FrameDebugger command"):
        frame_debugger_payload(4)


def test_frame_debugger_message_header_is_decoded():
    from perfcattle.unity.protocol import parse_frame_debugger_message

    result = parse_frame_debugger_message(
        struct.pack("<II", 21, 5) + struct.pack("<IIII", 2, 7, 3, 9)
    )

    assert result == {
        "protocol_version": 21,
        "message_type": 5,
        "kind": "event_list",
        "payload": struct.pack("<IIII", 2, 7, 3, 9),
    }


def test_frame_debugger_event_list_is_parsed_from_native_layout():
    from perfcattle.unity.protocol import parse_frame_debugger_event_list

    raw = _event_list_message(
        0x12345678, 2, 5, [("Draw Mesh", 14), ("Draw Dynamic", 15)]
    )

    result = parse_frame_debugger_event_list(raw)

    assert result["frame_hash"] == 0x12345678
    assert result["draw_call_limit"] == 2
    assert result["total_draw_calls"] == 5
    assert result["event_count"] == 2
    assert result["events"] == [
        {"index": 0, "name": "Draw Mesh", "type": 14, "type_name": "Mesh"},
        {
            "index": 1,
            "name": "Draw Dynamic",
            "type": 15,
            "type_name": "DynamicGeometry",
        },
    ]


def test_frame_debugger_event_detail_is_parsed_from_native_layout():
    from perfcattle.unity.protocol import parse_frame_debugger_event_detail

    result = parse_frame_debugger_event_detail(_detail_message(index=7))

    assert result["frame_event_index"] == 7
    assert result["vertex_count"] == 120
    assert result["index_count"] == 240
    assert result["instance_count"] == 1
    assert result["draw_call_count"] == 1
    assert result["sub_shader_index"] == 0
    assert result["shader_pass_index"] == 1
    assert result["render_target_name"] == "RT_Main"
    assert result["original_shader_name"] == "OriginalShader"
    assert result["real_shader_name"] == "RealShader"
    assert result["pass_name"] == "PassName"
    assert result["pass_light_mode"] == "ForwardBase"
    assert result["compute_shader_name"] == "ComputeName"
    assert result["compute_shader_kernel_name"] == "ComputeKernel"
    assert result["ray_tracing_shader_name"] == "RayTracingShader"
    assert result["render_target"] == {
        "width": 1920,
        "height": 1080,
        "format": 4,
        "dimension": 2,
        "cubemap_face": 0,
        "foveated_rendering_mode": 0,
        "load_action": 0,
        "store_action": 0,
        "depth_load_action": 0,
        "depth_store_action": 0,
    }
    assert result["render_target_clear_color"] == pytest.approx(
        [0.1, 0.2, 0.3, 1.0]
    )
    assert result["render_target_count"] == 1
    assert result["render_target_is_back_buffer"] is True
    assert result["blend_state"]["src_blend"] == 1
    assert result["raster_state"] == {
        "cull_mode": 2,
        "depth_bias": 0,
        "slope_scaled_depth_bias": pytest.approx(1.5),
        "depth_clip": True,
        "conservative": False,
    }
    assert result["depth_state"] == {"depth_write": True, "depth_func": 3}
    assert result["stencil_state"]["enable"] is False
    assert result["stencil_state"]["func_front"] == 1
    assert result["stencil_ref"] == 1
    assert result["clear_color"] == pytest.approx([0.4, 0.5, 0.6, 1.0])
    assert result["clear_depth"] == pytest.approx(0.9)
    assert result["clear_stencil"] == 7
    assert result["batch_break_cause"] == 2
    assert result["shader_info"]["keywords"] == [
        {
            "name": "_MAIN_LIGHT_SHADOWS",
            "flags": 5,
            "global": True,
            "dynamic": False,
        }
    ]
    assert result["shader_info"]["floats"] == [
        {"name": "_Time", "flags": 1, "value": pytest.approx(12.5)}
    ]
    assert result["shader_info"]["ints"] == [
        {"name": "_Layer", "flags": 0, "value": 3}
    ]
    assert result["shader_info"]["matrices"] == [
        {"name": "_World", "flags": 0, "value": list(range(16))}
    ]
    assert result["shader_info"]["textures"] == [
        {"name": "_MainTex", "flags": 1, "texture_name": "_MainTex"}
    ]
    assert result["mesh"] == {
        "name": "Cube",
        "vertex_count": 2,
        "index_format": "uint32",
        "submesh_count": 1,
        "submeshes": [{"index_count": 3, "first_index": 0}],
    }


def test_frame_debugger_detail_compaction_strips_repeated_preview_pixels():
    from perfcattle.unity.protocol import (
        _compact_frame_debugger_payload,
        parse_frame_debugger_event_detail,
    )

    pixels = bytes(range(8))  # 2x1 RGBA
    raw = _detail_message(index=4, preview=(2, 1, pixels))
    original = parse_frame_debugger_event_detail(raw)
    assert original["render_target_preview"]["width"] == 2
    assert original["render_target_preview"]["has_pixels"] is True

    compact = _compact_frame_debugger_payload(raw)

    assert len(compact) == len(raw) - len(pixels)
    parsed = parse_frame_debugger_event_detail(compact)
    assert parsed["frame_event_index"] == 4
    assert parsed["render_target_preview"]["width"] == 0
    assert parsed["mesh"]["name"] == "Cube"


def test_frame_debugger_frames_are_kept_separately_from_profiler_stream():
    session = _session()
    session._on_frame_debugger_frame(b"event-list")

    assert session.frame_debugger_frames == [b"event-list"]
    assert session._stream_bytes == 0


def test_frame_debugger_capture_collects_list_and_all_event_details(tmp_path):
    from perfcattle.unity.protocol import guid_from_hex

    session = _frame_debugger_session()
    sent = []

    def send(packet):
        sent.append(packet)
        command = struct.unpack_from("<I", packet, 28)[0]
        if command == 0:
            session._on_frame_debugger_frame(
                _event_list_message(
                    0xAABBCCDD,
                    2,
                    2,
                    [("Draw Mesh", 14), ("Draw Dynamic", 15)],
                )
            )
        elif command == 2:
            limit = struct.unpack_from("<I", packet, 32)[0]
            session._on_frame_debugger_frame(
                _detail_message(index=limit - 1, real_shader_name="Shader{}".format(limit))
            )

    session._send = send
    path = str(tmp_path / "frame-debugger.raw")
    result = session.capture_frame_debugger(path, timeout=0.5)

    assert [packet[24:] for packet in sent] == [
        bytes.fromhex("1500000000000000"),
        bytes.fromhex("150000000200000001000000"),
        bytes.fromhex("150000000200000002000000"),
        bytes.fromhex("1500000001000000"),
    ]
    assert all(
        packet[4:20] == guid_from_hex("8f448ceb744d42ba80a854f56e43b77e")
        for packet in sent
    )
    assert result["event_count"] == 2
    assert [event["name"] for event in result["events"]] == [
        "Draw Mesh",
        "Draw Dynamic",
    ]
    assert [event["detail"]["frame_event_index"] for event in result["events"]] == [
        0,
        1,
    ]
    assert result["events"][0]["detail"]["real_shader_name"] == "Shader1"
    assert result["events"][1]["detail"]["real_shader_name"] == "Shader2"
    assert result["messages"] == 3
    assert (tmp_path / "frame-debugger.raw").exists()


def test_frame_debugger_capture_retries_when_another_frame_replaces_target(tmp_path):
    session = _frame_debugger_session()
    sent = []

    def send(packet):
        sent.append(packet)
        command = struct.unpack_from("<I", packet, 28)[0]
        if command == 0:
            session._on_frame_debugger_frame(
                _event_list_message(0x111, 1, 1, [("Target", 14)])
            )
        elif command == 2:
            if sent.count(packet) == 1:
                session._on_frame_debugger_frame(
                    _event_list_message(0x222, 1, 1, [("Other", 15)])
                )
                session._on_frame_debugger_frame(_detail_message(index=0))
                session._on_frame_debugger_frame(
                    _event_list_message(0x111, 1, 1, [("Target", 14)])
                )
            else:
                session._on_frame_debugger_frame(
                    _detail_message(index=0, real_shader_name="TargetShader")
                )

    session._send = send
    result = session.capture_frame_debugger(
        str(tmp_path / "retry.raw"), timeout=0.5
    )

    assert result["frame_hash"] == 0x111
    assert result["events"][0]["name"] == "Target"
    assert result["events"][0]["detail"]["real_shader_name"] == "TargetShader"
    assert [packet[24:] for packet in sent] == [
        bytes.fromhex("1500000000000000"),
        bytes.fromhex("150000000200000001000000"),
        bytes.fromhex("150000000200000001000000"),
        bytes.fromhex("1500000001000000"),
    ]


def test_frame_debugger_capture_dedupes_repeated_event_lists_in_raw(tmp_path):
    session = _frame_debugger_session()
    list_raw = _event_list_message(0x111, 1, 1, [("Target", 14)])
    sent = []

    def send(packet):
        sent.append(packet)
        command = struct.unpack_from("<I", packet, 28)[0]
        if command == 0:
            session._on_frame_debugger_frame(list_raw)
            session._on_frame_debugger_frame(list_raw)
        elif command == 2:
            session._on_frame_debugger_frame(_detail_message(index=0))

    session._send = send
    result = session.capture_frame_debugger(
        str(tmp_path / "dedupe.raw"), timeout=0.5
    )

    assert result["event_count"] == 1
    assert result["messages"] == 2
    raw = (tmp_path / "dedupe.raw").read_bytes()
    lengths = []
    pos = 0
    while pos < len(raw):
        length = struct.unpack_from("<I", raw, pos)[0]
        lengths.append(length)
        pos += 4 + length
    assert lengths == [len(list_raw), len(_detail_message(index=0))]


def test_frame_debugger_capture_handles_empty_event_list(tmp_path):
    session = _frame_debugger_session()
    sent = []

    def send(packet):
        sent.append(packet)
        if struct.unpack_from("<I", packet, 28)[0] == 0:
            session._on_frame_debugger_frame(
                _event_list_message(0x11, 0, 0, [])
            )

    session._send = send
    result = session.capture_frame_debugger(
        str(tmp_path / "empty.raw"), timeout=0.5
    )

    assert [packet[24:32] for packet in sent] == [
        bytes.fromhex("1500000000000000"),
        bytes.fromhex("1500000001000000"),
    ]
    assert result["event_count"] == 0
    assert result["events"] == []


def test_frame_debugger_state_is_cleared_after_send_failure():
    session = _frame_debugger_session()
    session._send = lambda packet: (_ for _ in ()).throw(OSError("closed"))

    with pytest.raises(OSError, match="closed"):
        session.capture_frame_debugger("/tmp/fd.raw", timeout=0.01)

    assert session._frame_debugger_active is False


def test_frame_debugger_capture_requires_a_path():
    from perfcattle.unity.protocol import UnityProtocolError

    session = _frame_debugger_session()

    with pytest.raises(UnityProtocolError, match="capture path is required"):
        session.capture_frame_debugger()


def test_frame_debugger_capture_times_out_when_player_returns_no_frames():
    from perfcattle.unity.protocol import UnityProtocolError

    session = _frame_debugger_session()
    sent = []
    session._send = sent.append

    with pytest.raises(UnityProtocolError, match="FrameDebugger timed out"):
        session.capture_frame_debugger(
            "/tmp/unused-frame-debugger.raw", timeout=0.02
        )

    assert session._frame_debugger_active is False
    assert [packet[24:32] for packet in sent] == [
        bytes.fromhex("1500000000000000"),
        bytes.fromhex("1500000001000000"),
    ]


def test_begin_record_restarts_capture_into_a_raw_file():
    session = _session()
    with patch.object(session, "stop_profiler") as stop, patch.object(
        session, "start_profiler"
    ) as start:
        session.begin_record("/tmp/profiler.raw")

    stop.assert_called_once_with()
    start.assert_called_once_with(
        "/tmp/profiler.raw", deep_profiling=True, areas=["CPU", "GPU"]
    )
    # A fresh parser is needed because the restarted stream has its own header.
    assert session.stats_parser.snapshot()["available"] is False


def test_begin_record_is_a_noop_when_already_recording():
    session = _session()
    session._raw_file = object()
    with patch.object(session, "stop_profiler") as stop, patch.object(
        session, "start_profiler"
    ) as start:
        session.begin_record("/tmp/profiler.raw")

    stop.assert_not_called()
    start.assert_not_called()


def test_begin_record_works_without_manually_assigned_areas():
    """Regression: the session must own ``areas``.

    ``begin_record`` reads ``self.areas``; it used to be defined only on the
    backend, so a real attach-then-record raised AttributeError after the
    stream had already been stopped, blanking the live panel forever.
    """
    session = UnityProtocolSession("device", "com.example.game")
    session._running = True
    session.profile = FakeProfile()

    with patch.object(session, "stop_profiler") as stop, patch.object(
        session, "start_profiler"
    ) as start:
        session.begin_record("/tmp/profiler.raw")

    stop.assert_called_once_with()
    start.assert_called_once_with(
        "/tmp/profiler.raw", deep_profiling=False, areas=None
    )


def test_set_areas_is_stored_on_the_session():
    profile = FakeProfile()
    profile.normalize_areas = staticmethod(lambda areas: list(areas))
    profile.categories_for_areas = staticmethod(lambda areas: ["Scripts"])
    profile.supports = staticmethod(lambda feature: True)

    session = UnityProtocolSession("device", "com.example.game")
    session.profile = profile
    with patch.object(session, "_send"):
        session.set_areas(["CPU", "GPU"])

    assert session.areas == ["CPU", "GPU"]


def test_attach_streams_without_opening_a_raw_file(tmp_path):
    session = _session()
    raw_path = tmp_path / "profiler.raw"
    with patch.object(session, "set_deep_profiling"), patch.object(
        session, "set_areas"
    ), patch.object(session, "_send"), patch(
        "perfcattle.unity.protocol.threading.Thread"
    ) as thread:
        session.start_profiler(None, deep_profiling=False, areas=None)

    assert session.raw_path is None
    assert session._raw_file is None
    assert session.raw_bytes == 0
    assert not raw_path.exists()
    # The reader starts even without a file so the panel gets counters.
    thread.return_value.start.assert_called_once_with()


def test_stats_snapshot_keeps_last_values_while_restarting():
    """Rebuilding the stream must not blank the live panel."""
    session = _session()
    session._last_snapshot = {
        "available": True,
        "values": {"cpu_frame_ms": 5.0},
        "frame": 10,
    }

    snapshot = session.stats_snapshot()

    assert snapshot["available"] is True
    assert snapshot["values"] == {"cpu_frame_ms": 5.0}
    assert snapshot["stale"] is True
    # The fresh parser still owns the real (empty) state.
    assert session.stats_parser.snapshot()["available"] is False


def test_wait_stream_idle_returns_once_data_stops():
    import time as _time

    session = _session()
    session._stream_bytes = 100
    started = _time.monotonic()
    assert session._wait_stream_idle(idle_seconds=0.05, timeout=1.0) is True
    assert _time.monotonic() - started < 0.6


def test_start_profiler_resets_integrity_state(tmp_path):
    """A new stream must not inherit a previous truncation flag."""
    session = _session()
    session._truncated = True
    session._error = "frame payload truncated"
    session._last_snapshot = {"available": True, "values": {}, "frame": 1}

    with patch.object(session, "set_deep_profiling"), patch.object(
        session, "set_areas"
    ), patch.object(session, "_send"), patch(
        "perfcattle.unity.protocol.threading.Thread"
    ):
        session.start_profiler(str(tmp_path / "profiler.raw"))

    assert session.raw_complete is True
    assert session.error is None
    assert session._last_snapshot is None


def test_start_profiler_refuses_a_second_reader(tmp_path):
    from perfcattle.unity.protocol import UnityProtocolError

    session = _session()
    alive = type("T", (), {"is_alive": lambda self: True})()
    session._reader = alive

    with pytest.raises(UnityProtocolError, match="reader is still running"):
        session.start_profiler(str(tmp_path / "profiler.raw"))
