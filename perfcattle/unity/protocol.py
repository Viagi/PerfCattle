# -*- coding: utf-8 -*-
"""Unity PlayerConnection 协议层。

本文件只负责“怎么把消息发出去、怎么把帧读回来”，不关心具体 Unity 版本，
也不关心采集文件怎么落盘。版本相关的消息 ID 全部来自
``perfcattle.unity.profiles``。

线格式（与 Unity Editor 一致）::

    uint32 magic = 0x67a54e8f
    uint8[16] message GUID
    uint32 payload length
    uint8[payload]

消息 GUID 由 32 位十六进制字符串经 ``UnityGUID::Generate`` 生成：每 8 个字符
打包成一个 little-endian uint32（等价于每 4 字节组反序）。该规则已用 Player
自己发出的 PlayerInfo 帧验证。
"""
import os
import socket
import struct
import threading
import time

from logzero import logger

from perfcattle.core.adb_client import adb
from perfcattle.unity.profiles import (
    FEATURE_DEEP_PROFILING,
    FEATURE_ENABLED_CATEGORIES,
    FEATURE_MEMORY_SNAPSHOT,
    FEATURE_PROFILER_STREAM,
    get_profile,
    supported_labels,
)
from perfcattle.unity.raw_reader import RawStatsParser

MAGIC = 0x67A54E8F
MAX_PAYLOAD = 0x10000000
PROFILER_PORT_RANGE = range(55000, 55512)

# UnityEditorInternal.FrameDebuggerInternal.FrameEventType values from 2022.3.
FRAME_EVENT_TYPE_NAMES = {
    0: "ClearNone",
    1: "ClearColor",
    2: "ClearDepth",
    3: "ClearColorDepth",
    4: "ClearStencil",
    5: "ClearColorStencil",
    6: "ClearDepthStencil",
    7: "ClearAll",
    8: "SetRenderTarget",
    9: "ResolveRT",
    10: "ResolveDepth",
    11: "GrabIntoRT",
    12: "StaticBatch",
    13: "DynamicBatch",
    14: "Mesh",
    15: "DynamicGeometry",
    16: "GLDraw",
    17: "SkinOnGPU",
    18: "DrawProcedural",
    19: "DrawProceduralIndirect",
    20: "DrawProceduralIndexed",
    21: "DrawProceduralIndexedIndirect",
    22: "ComputeDispatch",
    23: "RayTracingDispatch",
    24: "PluginEvent",
    25: "InstancedMesh",
    26: "BeginSubpass",
    27: "SRPBatch",
    28: "HierarchyLevelBreak",
    29: "HybridBatch",
    30: "ConfigureFoveatedRendering",
}

# CaptureFlags: ManagedObjects | NativeObjects | NativeAllocations |
# NativeAllocationSites | NativeStackTraces
DEFAULT_CAPTURE_FLAGS = 31


def guid_from_hex(text):
    """Mirror UnityGUID::Generate for a 32-character hex string."""
    if len(text) != 32:
        raise ValueError("message id must be 32 hex characters")
    out = bytearray()
    for group in range(4):
        chunk = text[group * 8:(group + 1) * 8]
        nibbles = [int(c, 16) for c in chunk]
        word = 0
        for i in range(8):
            word |= nibbles[7 - i] << (28 - 4 * i)
        out += struct.pack("<I", word)
    return bytes(out)


class UnityProtocolError(Exception):
    pass


class UnsupportedUnityVersion(UnityProtocolError):
    def __init__(self, connection_version):
        self.connection_version = connection_version
        supported = ", ".join(supported_labels()) or "none"
        super().__init__(
            "Unity PlayerConnection version {} is not supported yet "
            "(supported: {})".format(connection_version, supported)
        )


class Frame(object):
    __slots__ = ("guid", "payload")

    def __init__(self, guid, payload):
        self.guid = guid
        self.payload = payload


def read_frame(sock, timeout):
    sock.settimeout(timeout)
    header = b""
    while len(header) < 24:
        chunk = sock.recv(24 - len(header))
        if not chunk:
            return None
        header += chunk
    magic = struct.unpack_from("<I", header, 0)[0]
    if magic != MAGIC:
        raise UnityProtocolError("bad frame magic 0x{:08x}".format(magic))
    length = struct.unpack_from("<I", header, 20)[0]
    if length > MAX_PAYLOAD:
        raise UnityProtocolError("frame too large: {}".format(length))
    chunks = []
    remaining = length
    while remaining > 0:
        chunk = sock.recv(min(1 << 20, remaining))
        if not chunk:
            # The peer closed mid-frame. Do not return a short frame, which
            # would silently truncate profiler.raw while still looking valid.
            raise UnityProtocolError("frame payload truncated")
        chunks.append(chunk)
        remaining -= len(chunk)
    return Frame(header[4:20], b"".join(chunks))


def build_packet(guid_hex, payload=b""):
    return (
        struct.pack("<I", MAGIC)
        + guid_from_hex(guid_hex)
        + struct.pack("<I", len(payload))
        + payload
    )


def frame_debugger_payload(command, value=None):
    """Build the Unity 2022.3 FrameDebugger command payload.

    Commands verified from Unity 2022.3.62f1 libunity.so:
    0 = enable, 1 = disable, 2 = set draw call limit (one int),
    3 = set render target display options (handled separately).
    """
    if command not in (0, 1, 2, 3):
        raise ValueError("unsupported FrameDebugger command: {}".format(command))
    if command in (0, 1) and value is not None:
        raise ValueError("FrameDebugger command {} takes no value".format(command))
    if command in (2, 3) and value is None:
        raise ValueError("FrameDebugger command {} requires a value".format(command))
    payload = struct.pack("<II", 21, command)
    if value is not None:
        payload += struct.pack("<I", value)
    return payload


class _WireReader(object):
    """Read the aligned little-endian fields written by ConnectionDataWriter."""

    def __init__(self, data):
        self.data = data
        self.pos = 0

    def _take(self, size):
        if size < 0 or self.pos + size > len(self.data):
            raise UnityProtocolError("FrameDebugger message truncated")
        start = self.pos
        self.pos += size
        return self.data[start:self.pos]

    def skip(self, size):
        self._take(size)

    def align4(self):
        padding = (-self.pos) % 4
        if padding:
            self._take(padding)

    def u32(self):
        return struct.unpack("<I", self._take(4))[0]

    def i32(self):
        return struct.unpack("<i", self._take(4))[0]

    def f32(self):
        return struct.unpack("<f", self._take(4))[0]

    def u16(self):
        return struct.unpack("<H", self._take(2))[0]

    def u8(self):
        return self._take(1)[0]

    def boolean(self):
        return bool(self.u8())

    def string(self):
        self.align4()
        size = self.u32()
        return self._take(size).decode("utf-8", "replace")

    def vec3(self):
        return [self.f32() for _ in range(3)]


def parse_frame_debugger_message(payload):
    """Decode the common protocol header used by Unity FrameDebugger messages."""
    if len(payload) < 8:
        raise UnityProtocolError("FrameDebugger message header truncated")
    version, message_type = struct.unpack_from("<II", payload)
    if version != 21:
        raise UnityProtocolError(
            "unsupported FrameDebugger protocol version {}".format(version)
        )
    kinds = {5: "event_list", 6: "event_detail"}
    if message_type not in kinds:
        raise UnityProtocolError(
            "unsupported FrameDebugger message type {}".format(message_type)
        )
    return {
        "protocol_version": version,
        "message_type": message_type,
        "kind": kinds[message_type],
        "payload": payload[8:],
    }


def parse_frame_debugger_event_list(payload):
    """Parse a player-to-editor type 5 event-list message."""
    message = parse_frame_debugger_message(payload)
    if message["kind"] != "event_list":
        raise UnityProtocolError("expected FrameDebugger event list")
    reader = _WireReader(message["payload"])
    frame_hash = reader.u32()
    draw_call_limit = reader.u32()
    total_draw_calls = reader.u32()
    event_count = reader.u32()
    events = []
    for index in range(event_count):
        name = reader.string()
        event_type = reader.u32()
        events.append(
            {
                "index": index,
                "name": name,
                "type": event_type,
                "type_name": FRAME_EVENT_TYPE_NAMES.get(
                    event_type, "Unknown({})".format(event_type)
                ),
            }
        )
    return {
        "frame_hash": frame_hash,
        "draw_call_limit": draw_call_limit,
        "total_draw_calls": total_draw_calls,
        "event_count": event_count,
        "events": events,
    }


def _parse_shader_info(reader):
    counts = [reader.u32() for _ in range(6)]
    keyword_count, float_count, int_count, vector_count, matrix_count, texture_count = counts

    keywords = []
    for _ in range(keyword_count):
        name = reader.string()
        reader.align4()
        keywords.append(
            {
                "name": name,
                "flags": reader.u32(),
                "global": reader.boolean(),
                "dynamic": reader.boolean(),
            }
        )

    floats = []
    for _ in range(float_count):
        name = reader.string()
        reader.align4()
        floats.append({"name": name, "flags": reader.u32(), "value": reader.f32()})

    ints = []
    for _ in range(int_count):
        name = reader.string()
        reader.align4()
        ints.append({"name": name, "flags": reader.u32(), "value": reader.i32()})

    vectors = []
    for _ in range(vector_count):
        name = reader.string()
        reader.align4()
        flags = reader.u32()
        vectors.append(
            {"name": name, "flags": flags, "value": [reader.f32() for _ in range(4)]}
        )

    matrices = []
    for _ in range(matrix_count):
        name = reader.string()
        reader.align4()
        flags = reader.u32()
        matrices.append(
            {"name": name, "flags": flags, "value": [reader.f32() for _ in range(16)]}
        )

    textures = []
    for _ in range(texture_count):
        name = reader.string()
        reader.align4()
        flags = reader.u32()
        texture_name = reader.string()
        textures.append(
            {"name": name, "flags": flags, "texture_name": texture_name}
        )

    return {
        "counts": {
            "keywords": keyword_count,
            "floats": float_count,
            "ints": int_count,
            "vectors": vector_count,
            "matrices": matrix_count,
            "textures": texture_count,
        },
        "keywords": keywords,
        "floats": floats,
        "ints": ints,
        "vectors": vectors,
        "matrices": matrices,
        "textures": textures,
    }


def _parse_mesh(reader):
    name = reader.string()
    reader.align4()
    vertex_count = reader.u32()
    result = {"name": name, "vertex_count": vertex_count}
    if vertex_count == 0:
        return result
    # Raw vertex positions are kept in the .raw capture; the JSON stores counts
    # so one frame with thousands of vertices remains cheap to analyse.
    reader.skip(vertex_count * 12)
    index_format = reader.u32()
    submesh_count = reader.u32()
    submeshes = []
    index_size = 4 if index_format == 1 else 2
    for _ in range(submesh_count):
        index_count = reader.u32()
        first_index = reader.u32()
        reader.skip(index_count * index_size)
        submeshes.append(
            {"index_count": index_count, "first_index": first_index}
        )
    result.update(
        {
            "index_format": "uint32" if index_format == 1 else "uint16",
            "submesh_count": submesh_count,
            "submeshes": submeshes,
        }
    )
    return result


def parse_frame_debugger_event_detail(payload):
    """Parse a player-to-editor type 6 event-detail message."""
    message = parse_frame_debugger_message(payload)
    if message["kind"] != "event_detail":
        raise UnityProtocolError("expected FrameDebugger event detail")
    reader = _WireReader(message["payload"])

    strings = [reader.string() for _ in range(11)]
    reader.align4()

    frame_event_index = reader.i32()
    vertex_count = reader.u32()
    index_count = reader.u32()
    instance_count = reader.u32()
    draw_call_count = reader.u32()
    sub_shader_index = reader.u32()
    shader_pass_index = reader.u32()

    compute_values = [reader.u32() for _ in range(6)]
    ray_values = [reader.u32() for _ in range(6)]
    mesh_subset = reader.i32()
    render_target_values = [reader.u32() for _ in range(10)]
    clear_color = [reader.f32() for _ in range(4)]
    render_target_clear_depth = reader.f32()
    render_target_clear_stencil = reader.u32()
    render_target_count = reader.u32()
    render_target_has_depth_texture = reader.boolean()
    render_target_memoryless = reader.boolean()
    render_target_is_back_buffer = reader.boolean()

    preview_width = reader.u32()
    preview_height = reader.u32()
    if preview_width and preview_height:
        reader.skip(preview_width * preview_height * 4)

    reader.align4()
    state_flag = reader.boolean()
    per_render_target_blend = reader.boolean()
    reader.align4()
    blend_count = 8 if per_render_target_blend else 1
    blend_states = []
    for _ in range(blend_count):
        blend_states.append(
            {
                "write_mask": reader.u8(),
                "src_blend": reader.u8(),
                "dst_blend": reader.u8(),
                "src_blend_alpha": reader.u8(),
                "dst_blend_alpha": reader.u8(),
                "blend_op": reader.u8(),
                "blend_op_alpha": reader.u8(),
            }
        )
    reader.align4()

    raster_cull_mode = reader.u32()
    raster_depth_bias = reader.i32()
    raster_slope_scaled_depth_bias = reader.f32()
    raster_depth_clip = reader.boolean()
    raster_conservative = reader.boolean()
    depth_write = reader.boolean()
    depth_func = reader.u8()
    reader.align4()

    stencil_enable = reader.boolean()
    stencil_read_mask = reader.u8()
    stencil_write_mask = reader.u8()
    stencil_padding = reader.u8()
    stencil_values = [reader.u8() for _ in range(8)]
    stencil_ref = reader.u32()
    clear_values = [reader.f32() for _ in range(5)]
    clear_stencil = reader.u32()
    batch_break_cause = reader.u32()

    shader_info = _parse_shader_info(reader)
    mesh = _parse_mesh(reader)

    return {
        "render_target_name": strings[0],
        "original_shader_name": strings[1],
        "real_shader_name": strings[2],
        "pass_light_mode": strings[3],
        "pass_name": strings[4],
        "compute_shader_name": strings[5],
        "compute_shader_kernel_name": strings[6],
        "ray_tracing_shader_name": strings[7],
        "ray_tracing_shader_ray_gen_shader_name": strings[8],
        "ray_tracing_shader_pass_name": strings[9],
        "ray_tracing_shader_acceleration_structure_name": strings[10],
        "frame_event_index": frame_event_index,
        "vertex_count": vertex_count,
        "index_count": index_count,
        "instance_count": instance_count,
        "draw_call_count": draw_call_count,
        "sub_shader_index": sub_shader_index,
        "shader_pass_index": shader_pass_index,
        "compute_shader": {
            "thread_groups": compute_values[:3],
            "group_size": compute_values[3:],
        },
        "ray_tracing_shader": {
            "max_recursion_depth": ray_values[0],
            "width": ray_values[1],
            "height": ray_values[2],
            "depth": ray_values[3],
            "miss_shader_count": ray_values[4],
            "callable_shader_count": ray_values[5],
        },
        "mesh_subset": mesh_subset,
        "render_target": {
            "width": render_target_values[0],
            "height": render_target_values[1],
            "format": render_target_values[2],
            "dimension": render_target_values[3],
            "cubemap_face": render_target_values[4],
            "foveated_rendering_mode": render_target_values[5],
            "load_action": render_target_values[6],
            "store_action": render_target_values[7],
            "depth_load_action": render_target_values[8],
            "depth_store_action": render_target_values[9],
        },
        "render_target_clear_color": clear_color,
        "render_target_clear_depth": render_target_clear_depth,
        "render_target_clear_stencil": render_target_clear_stencil,
        "render_target_count": render_target_count,
        "render_target_has_depth_texture": render_target_has_depth_texture,
        "render_target_memoryless": render_target_memoryless,
        "render_target_is_back_buffer": render_target_is_back_buffer,
        "render_target_preview": {
            "width": preview_width,
            "height": preview_height,
            "has_pixels": bool(preview_width and preview_height),
        },
        "state_flags": {
            "state_flag": state_flag,
            "per_render_target_blend": per_render_target_blend,
        },
        "blend_state": blend_states[0],
        "blend_states": blend_states,
        "raster_state": {
            "cull_mode": raster_cull_mode,
            "depth_bias": raster_depth_bias,
            "slope_scaled_depth_bias": raster_slope_scaled_depth_bias,
            "depth_clip": raster_depth_clip,
            "conservative": raster_conservative,
        },
        "depth_state": {"depth_write": depth_write, "depth_func": depth_func},
        "stencil_state": {
            "enable": stencil_enable,
            "read_mask": stencil_read_mask,
            "write_mask": stencil_write_mask,
            "padding": stencil_padding,
            "func_front": stencil_values[0],
            "pass_op_front": stencil_values[1],
            "fail_op_front": stencil_values[2],
            "zfail_op_front": stencil_values[3],
            "func_back": stencil_values[4],
            "pass_op_back": stencil_values[5],
            "fail_op_back": stencil_values[6],
            "zfail_op_back": stencil_values[7],
        },
        "stencil_ref": stencil_ref,
        "clear_color": clear_values[:4],
        "clear_depth": clear_values[4],
        "clear_stencil": clear_stencil,
        "batch_break_cause": batch_break_cause,
        "shader_info": shader_info,
        "mesh": mesh,
    }


def _compact_frame_debugger_payload(payload):
    """Drop redundant screenshot pixels from a detail message.

    Unity sends the full RGBA render-target screenshot inside every event
    detail (often >10 MB per event). The text/state details are useful, the
    repeated pixels are not, so the archived raw message keeps every other
    byte and replaces the preview block with width=0, height=0.
    """
    if len(payload) < 8:
        return payload
    version, message_type = struct.unpack_from("<II", payload)
    if version != 21 or message_type != 6:
        return payload
    body = payload[8:]
    reader = _WireReader(body)
    try:
        for _ in range(11):
            reader.string()
        reader.align4()
        reader.skip(30 * 4)  # draw metadata + compute + ray tracing + render target ints
        reader.skip(5 * 4)   # render target clear color/depth
        reader.skip(2 * 4)   # clear stencil + render target count
        reader.skip(3)       # render target flags
        width_pos = reader.pos
        width = reader.u32()
        height = reader.u32()
        if not width or not height:
            return payload
        pixel_size = width * height * 4
        if pixel_size > len(body) - reader.pos:
            return payload
    except UnityProtocolError:
        return payload
    compact = body[:width_pos] + struct.pack("<II", 0, 0) + body[reader.pos + pixel_size:]
    return struct.pack("<II", version, message_type) + compact


class UnityPlayerInfo(object):
    def __init__(self):
        self.version = None
        self.project = ""
        self.player_id = ""
        self.raw = ""
        self.port = None

    @property
    def profile(self):
        return get_profile(self.version)

    @property
    def supported(self):
        return self.profile is not None

    @property
    def label(self):
        profile = self.profile
        return profile.label if profile else str(self.version)

    def to_dict(self):
        return {
            "version": self.version,
            "unity": self.label,
            "project": self.project,
            "player_id": self.player_id,
            "port": self.port,
            "supported": self.supported,
            "features": sorted(self.profile.features) if self.profile else [],
        }


def parse_player_info(text, port=None):
    info = UnityPlayerInfo()
    info.raw = text
    info.port = port
    for token in ("Version", "ProjectName", "Id"):
        marker = "[{}]".format(token)
        index = text.find(marker)
        if index < 0:
            continue
        value = text[index + len(marker):].lstrip(" ")
        end = value.find(" [")
        value = value[:end] if end >= 0 else value
        value = value.strip().strip("\x00")
        if token == "Version":
            try:
                info.version = int(value)
            except ValueError:
                info.version = None
        elif token == "ProjectName":
            info.project = value
        else:
            info.player_id = value
    return info


class UnityProtocolSession(object):
    """One player connection shared by the profiler stream and snapshots."""

    def __init__(self, device_id, pkg_name, pid=None):
        self.device_id = device_id
        self.pkg_name = pkg_name
        self.pid = pid
        self.info = UnityPlayerInfo()
        self.profile = None
        self.local_port = None
        self.remote_port = None
        self.sock = None
        self._send_lock = threading.Lock()
        self._reader = None
        self._running = False
        self._raw_file = None
        self._raw_bytes = 0
        self._raw_path = None
        # Attach only streams for the live panel (`_raw_file` is None); the
        # archived stream is opened at the recording start by begin_record.
        self._stream_bytes = 0
        self._snap_lock = threading.Lock()
        self._snap_state = None
        self._frame_debugger_lock = threading.Lock()
        self._frame_debugger_cond = threading.Condition(self._frame_debugger_lock)
        self._frame_debugger_active = False
        self._frame_debugger_frames = []
        self.frame_debugger_frames = self._frame_debugger_frames
        self._error = None
        self._truncated = False
        self._last_snapshot = None
        self.stats_parser = RawStatsParser()
        self.deep_profiling = False
        # None 表示从未发送过 set_enabled_categories，Player 保留自己的默认值。
        self.enabled_categories = None
        self.areas = None
        self._areas_to_apply = None
        self._area_thread = None

    # ------------------------------------------------------------- adb

    def _shell(self, cmd, timeout=8):
        import subprocess

        try:
            proc = subprocess.run(
                [adb.adb_path, "-s", self.device_id, "shell", cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
            return proc.returncode, proc.stdout.decode("utf-8", "replace").strip()
        except Exception as e:
            return -1, str(e)

    def _forward(self, remote_port):
        import subprocess

        proc = subprocess.run(
            [adb.adb_path, "-s", self.device_id, "forward", "tcp:0",
             "tcp:{}".format(remote_port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
        out = proc.stdout.decode("utf-8", "replace").strip()
        if proc.returncode != 0 or not out.isdigit():
            raise UnityProtocolError("adb forward failed: {}".format(out))
        return int(out)

    def _unforward(self):
        import subprocess

        if self.local_port:
            subprocess.run(
                [adb.adb_path, "-s", self.device_id, "forward", "--remove",
                 "tcp:{}".format(self.local_port)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            self.local_port = None

    def _find_pid(self):
        if self.pid:
            return str(self.pid)
        code, out = self._shell("pidof {}".format(self.pkg_name))
        return out.split()[0] if code == 0 and out.split() else None

    def _find_port(self):
        pid = self._find_pid()
        uid = None
        if pid:
            code, out = self._shell("stat -c %u /proc/{}".format(pid))
            if code == 0 and out.isdigit():
                uid = int(out)
        code, table = self._shell("cat /proc/net/tcp /proc/net/tcp6")
        candidates = []
        if code == 0:
            for line in table.splitlines()[1:]:
                fields = line.split()
                if len(fields) < 8 or fields[3] != "0A":
                    continue
                try:
                    port = int(fields[1].rsplit(":", 1)[1], 16)
                    socket_uid = int(fields[7])
                except (ValueError, IndexError):
                    continue
                if port not in PROFILER_PORT_RANGE:
                    continue
                if uid is not None:
                    if socket_uid != uid:
                        continue
                elif not (55000 <= port <= 55010):
                    continue
                candidates.append(port)
        if candidates:
            base = [p for p in candidates if 55000 <= p <= 55010]
            # Unity can leave an older listener open while the active Player
            # uses the next port. Prefer the newest listener for this UID.
            return max(base) if base else max(candidates)
        return 55000

    # ---------------------------------------------------------- attach

    def attach(self):
        """Find the player, connect, read PlayerInfo and resolve the profile."""
        self.remote_port = self._find_port()
        self.local_port = self._forward(self.remote_port)
        try:
            self.sock = socket.create_connection(
                ("127.0.0.1", self.local_port), timeout=5
            )
        except OSError as e:
            self._unforward()
            raise UnityProtocolError(
                "cannot connect to Unity player on {}: {}".format(self.remote_port, e)
            )
        deadline = time.time() + 5
        frames = 0
        try:
            while time.time() < deadline and frames < 4:
                frame = read_frame(self.sock, max(0.2, deadline - time.time()))
                if frame is None:
                    break
                frames += 1
                text = frame.payload.decode("utf-8", "replace")
                if "[IP]" in text or "[Version]" in text:
                    self.info = parse_player_info(text, self.remote_port)
                    break
        except (OSError, UnityProtocolError) as e:
            self.close()
            raise UnityProtocolError("handshake failed: {}".format(e))
        if self.info.version is None:
            self.close()
            raise UnityProtocolError("no PlayerInfo received from Unity player")
        self.profile = get_profile(self.info.version)
        if self.profile is None:
            self.close()
            raise UnsupportedUnityVersion(self.info.version)
        logger.info(
            "[Unity] player {} (connection version {}) project={} port={}".format(
                self.profile.label, self.info.version, self.info.project,
                self.remote_port,
            )
        )
        return self.info

    # --------------------------------------------------------- profiler

    def set_deep_profiling(self, enabled):
        """Toggle Deep Profiling on the player.

        Payload is a single little-endian uint32 (0/1). The build must have
        "Deep Profiling Support" enabled, otherwise the player ignores it.
        """
        if self.profile is None:
            raise UnityProtocolError("not attached to a Unity player")
        if not self.profile.supports(FEATURE_DEEP_PROFILING):
            raise UnityProtocolError(
                "Unity {} profile does not support deep profiling".format(
                    self.profile.label
                )
            )
        enabled = bool(enabled)
        self._send(
            build_packet(
                self.profile.message("profiler", "set_deep_profiler"),
                struct.pack("<I", 1 if enabled else 0),
            )
        )
        self.deep_profiling = enabled
        logger.info("[Unity] deep profiling {}".format("on" if enabled else "off"))

    def set_enabled_categories(self, categories):
        """Replace the player's enabled profiler category set.

        The native handler parses a NUL-separated list of ``ProfilerCategory``
        names and enables exactly those categories. It is a full replacement,
        so callers must always pass the complete desired set. ``None`` means
        "leave the player default untouched".
        """
        if self.profile is None:
            raise UnityProtocolError("not attached to a Unity player")
        if not self.profile.supports(FEATURE_ENABLED_CATEGORIES):
            raise UnityProtocolError(
                "Unity {} profile does not support profiler categories".format(
                    self.profile.label
                )
            )
        if categories is None:
            return
        names = []
        for name in categories:
            name = (name or "").strip()
            if name and name not in names:
                names.append(name)
        payload = b"".join(name.encode("utf-8") + b"\x00" for name in names)
        self._send(
            build_packet(
                self.profile.message("profiler", "set_enabled_categories"),
                payload,
            )
        )
        self.enabled_categories = names
        logger.info(
            "[Unity] enabled categories: {}".format(
                ", ".join(names) if names else "(none)"
            )
        )

    def set_areas(self, areas):
        """Translate ProfilerArea names and apply their categories live."""
        if self.profile is None:
            raise UnityProtocolError("not attached to a Unity player")
        normalized = self.profile.normalize_areas(areas)
        if normalized is None:
            return None
        self.areas = normalized
        categories = self.profile.categories_for_areas(normalized)
        self.set_enabled_categories(categories)
        return categories

    def start_profiler(self, raw_path=None, deep_profiling=False, areas=None):
        """Enable capture and optionally stream profiler data into raw_path.

        ``raw_path=None`` starts the stream for the live counters only (the
        state used after attaching). Beginning a recording re-opens a fresh
        stream so ``profiler.raw`` starts with its own PD3U header and marker
        metadata; without that header the hotspot analysis cannot resolve
        marker names.

        ``areas`` is a list of ``ProfilerArea`` names. ``None`` keeps the
        player's default category set; an empty list disables all categories.
        """
        if self.profile is None:
            raise UnityProtocolError("not attached to a Unity player")
        if not self.profile.supports(FEATURE_PROFILER_STREAM):
            raise UnityProtocolError(
                "Unity {} profile does not expose a profiler stream".format(
                    self.profile.label
                )
            )
        if self.profile.supports(FEATURE_DEEP_PROFILING):
            self.set_deep_profiling(bool(deep_profiling))
        self._areas_to_apply = None
        self.enabled_categories = None
        if areas is not None:
            self._areas_to_apply = list(areas)
            # Best effort before the stream starts; the player may not have
            # registered its categories yet, so it is re-applied after the
            # first profiler frame below.
            self.set_areas(self._areas_to_apply)
        self._raw_path = raw_path
        self._stream_bytes = 0
        if raw_path:
            os.makedirs(os.path.dirname(raw_path), exist_ok=True)
            self._raw_file = open(raw_path, "wb")
            self._raw_bytes = 0
        else:
            self._raw_file = None
            self._raw_bytes = 0
        if self._reader is not None and self._reader.is_alive():
            # Two readers on one socket would interleave frames and corrupt
            # the archive; refuse to start a second one.
            raise UnityProtocolError("previous profiler reader is still running")
        self._running = True
        # Each (re)started stream owns its own integrity state, so a stale
        # truncation from a previous stream cannot leak into meta.json.
        self._truncated = False
        self._error = None
        self._last_snapshot = None
        self._send(
            build_packet(
                self.profile.message("profiler", "enable_capture"),
                struct.pack("<I", 1),
            )
        )
        self._reader = threading.Thread(
            target=self._reader_loop, name="unity-profiler"
        )
        self._reader.daemon = True
        self._reader.start()
        if self._areas_to_apply is not None:
            self._area_thread = threading.Thread(
                target=self._apply_areas_when_ready, name="unity-areas"
            )
            self._area_thread.daemon = True
            self._area_thread.start()

    def _apply_areas_when_ready(self):
        """Re-apply category state once the player has emitted categories.

        At attach time the player's category registry can still be empty; the
        first profiler frames register the built-in categories. Sending the
        list again then makes the selection effective for the whole capture.
        """
        deadline = time.time() + 3.0
        while (
            self._running
            and self._stream_bytes == 0
            and time.time() < deadline
        ):
            time.sleep(0.05)
        if not self._running or self._areas_to_apply is None:
            return
        try:
            self.set_areas(self._areas_to_apply)
        except (OSError, UnityProtocolError) as e:
            self._error = str(e)
            logger.warning("[Unity] cannot apply profiler areas: {}".format(e))

    def begin_record(self, raw_path, deep_profiling=None, areas=None):
        """Re-open the profiler stream so the archive starts at Start.

        Attaching keeps a stream alive for the live panel without writing a
        file. Beginning a recording restarts capture: Unity sends a fresh
        PD3U header, sampler/thread metadata and frames, so ``profiler.raw``
        starts at the recording start without losing marker names.
        """
        if not self._running:
            return
        if self._raw_file is not None:
            return
        self.stop_profiler()
        # The restarted stream begins with a new header; reuse the player's
        # current options so Deep Profiler / Categories stay as configured.
        self.stats_parser = RawStatsParser()
        self.start_profiler(
            raw_path,
            deep_profiling=self.deep_profiling if deep_profiling is None else deep_profiling,
            areas=self.areas if areas is None else areas,
        )

    def _wait_stream_idle(self, idle_seconds=0.12, timeout=0.8):
        """Wait until the player stops pushing profiler data.

        Replacing the old fixed ``sleep(0.8)`` keeps the recording start fast
        (typically ~150 ms) while still giving the player a chance to flush the
        final frames of the previous stream.
        """
        deadline = time.monotonic() + timeout
        last_bytes = self._stream_bytes
        idle_since = time.monotonic()
        while time.monotonic() < deadline:
            time.sleep(0.02)
            if self._stream_bytes != last_bytes:
                last_bytes = self._stream_bytes
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since >= idle_seconds:
                return True
        return False

    def stop_profiler(self):
        if not self._running:
            return
        self._areas_to_apply = None
        try:
            self._send(
                build_packet(
                    self.profile.message("profiler", "enable_capture"),
                    struct.pack("<I", 0),
                )
            )
        except OSError:
            pass
        self._wait_stream_idle()
        self._running = False
        if self._area_thread:
            self._area_thread.join(timeout=1)
            self._area_thread = None
        if self._reader:
            # read_frame may block up to 10 s on a half-read payload, so the
            # join must outlast it; otherwise a lingering reader would race
            # the next stream on the same socket.
            self._reader.join(timeout=12)
            if self._reader.is_alive():
                logger.warning("[Unity] profiler reader did not stop in time")
        if self._raw_file:
            try:
                self._raw_file.flush()
                self._raw_file.close()
            except OSError:
                pass
            self._raw_file = None

    # --------------------------------------------------------- snapshot

    def take_snapshot(self, path, flags=DEFAULT_CAPTURE_FLAGS, timeout=300):
        if not self.sock:
            raise UnityProtocolError("not connected")
        if not self.profile.supports(FEATURE_MEMORY_SNAPSHOT):
            raise UnityProtocolError(
                "Unity {} profile does not expose MemoryProfiler snapshots".format(
                    self.profile.label
                )
            )
        with self._snap_lock:
            self._snap_state = {
                "path": path,
                "buffer": bytearray(),
                "done": threading.Event(),
                "error": None,
                "chunks": 0,
            }
            state = self._snap_state
        self._send(
            build_packet(
                self.profile.message("snapshot", "request"),
                struct.pack("<I", flags),
            )
        )
        if not state["done"].wait(timeout):
            with self._snap_lock:
                self._snap_state = None
            raise UnityProtocolError("snapshot timed out")
        if state["error"]:
            raise UnityProtocolError(state["error"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fp:
            fp.write(state["buffer"])
        return {"path": path, "size": len(state["buffer"]), "chunks": state["chunks"]}

    # ------------------------------------------------------- transport

    def _send(self, packet):
        with self._send_lock:
            if not self.sock:
                raise UnityProtocolError("not connected")
            self.sock.sendall(packet)

    def _reader_loop(self):
        import select

        profile = self.profile
        data_guid = guid_from_hex(profile.message("profiler", "data"))
        begin = guid_from_hex(profile.message("snapshot", "begin"))
        chunk = guid_from_hex(profile.message("snapshot", "chunk"))
        end = guid_from_hex(profile.message("snapshot", "end"))
        terminate = guid_from_hex(profile.message("snapshot", "terminate"))
        frame_debugger = (
            guid_from_hex(profile.message("frame_debugger", "player_to_editor"))
            if profile.supports("frame_debugger") else None
        )
        while self._running:
            try:
                ready, _, _ = select.select([self.sock], [], [], 0.5)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                frame = read_frame(self.sock, 10)
            except (OSError, UnityProtocolError) as e:
                if self._running:
                    self._error = str(e)
                    self._truncated = True
                    logger.warning("[Unity] stream stopped: {}".format(e))
                break
            if frame is None:
                if self._running:
                    self._truncated = True
                break
            if frame.guid == data_guid:
                payload = frame.payload
                self._stream_bytes += len(payload)
                if self._raw_file is not None:
                    try:
                        self._raw_file.write(payload)
                        self._raw_bytes += len(payload)
                    except (OSError, ValueError) as e:
                        self._error = str(e)
                        self._raw_file = None
                try:
                    self.stats_parser.feed(payload)
                except Exception as e:
                    # Parsing must never stop the capture stream.
                    logger.warning("[Unity] stats parse failed: {}".format(e))
            elif frame.guid in (begin, chunk, end, terminate):
                self._on_snapshot_frame(
                    frame.guid, frame.payload, begin, chunk, end, terminate
                )
            elif frame_debugger is not None and frame.guid == frame_debugger:
                self._on_frame_debugger_frame(frame.payload)
        self._running = False

    def _on_snapshot_frame(self, guid, payload, begin, chunk, end, terminate):
        with self._snap_lock:
            state = self._snap_state
            if state is None:
                return
            if guid == begin:
                state["buffer"] = bytearray()
            elif guid == chunk:
                state["buffer"] += payload
                state["chunks"] += 1
            elif guid in (end, terminate):
                state["done"].set()

    def _frame_debugger_guid(self):
        return self.profile.message("frame_debugger", "editor_to_player")

    def _send_frame_debugger_command(self, command, value=None):
        self._send(
            build_packet(
                self._frame_debugger_guid(),
                frame_debugger_payload(command, value),
            )
        )

    def capture_frame_debugger(self, path=None, timeout=10):
        if not self.sock or self.profile is None:
            raise UnityProtocolError("not connected")
        if not self.profile.supports("frame_debugger"):
            raise UnityProtocolError("FrameDebugger is not supported by this Unity profile")
        if not path:
            raise UnityProtocolError("FrameDebugger capture path is required")
        with self._frame_debugger_cond:
            if self._frame_debugger_active:
                raise UnityProtocolError("FrameDebugger capture is already running")
            self._frame_debugger_active = True
            self._frame_debugger_frames = []
            self.frame_debugger_frames = self._frame_debugger_frames

        cursor = 0
        pending_details = {}
        event_list = None
        target_hash = None
        latest_hash = None

        def next_frame(deadline):
            nonlocal cursor
            with self._frame_debugger_cond:
                while cursor >= len(self._frame_debugger_frames):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._frame_debugger_cond.wait(remaining)
                frame = self._frame_debugger_frames[cursor]
                cursor += 1
                return frame

        def remember_detail(raw, expected_index=None):
            detail = parse_frame_debugger_event_detail(raw)
            if latest_hash != target_hash:
                return False
            index = detail["frame_event_index"]
            if not 0 <= index < event_list["event_count"]:
                return False
            pending_details.setdefault(index, detail)
            return index == expected_index

        try:
            self._send_frame_debugger_command(0)
            deadline = time.monotonic() + timeout
            while event_list is None:
                raw = next_frame(deadline)
                if raw is None:
                    raise UnityProtocolError(
                        "FrameDebugger timed out waiting for player data"
                    )
                message = parse_frame_debugger_message(raw)
                if message["kind"] == "event_list":
                    event_list = parse_frame_debugger_event_list(raw)
                    target_hash = event_list["frame_hash"]
                    latest_hash = target_hash
                # Details before the first list have no frame identity and are
                # discarded; the player will resend one after a limit change.

            for event in event_list["events"]:
                index = event["index"]
                if index in pending_details:
                    continue
                request_deadline = time.monotonic() + timeout
                while index not in pending_details:
                    if time.monotonic() >= request_deadline:
                        raise UnityProtocolError(
                            "FrameDebugger event {} detail timed out".format(index)
                        )
                    if latest_hash != target_hash:
                        raw = next_frame(request_deadline)
                        if raw is None:
                            raise UnityProtocolError(
                                "FrameDebugger event {} detail timed out".format(index)
                            )
                        message = parse_frame_debugger_message(raw)
                        if message["kind"] == "event_list":
                            latest_hash = parse_frame_debugger_event_list(raw)[
                                "frame_hash"
                            ]
                        elif message["kind"] == "event_detail":
                            remember_detail(raw)
                        continue

                    self._send_frame_debugger_command(2, index + 1)
                    while index not in pending_details and latest_hash == target_hash:
                        raw = next_frame(request_deadline)
                        if raw is None:
                            raise UnityProtocolError(
                                "FrameDebugger event {} detail timed out".format(index)
                            )
                        message = parse_frame_debugger_message(raw)
                        if message["kind"] == "event_list":
                            latest_hash = parse_frame_debugger_event_list(raw)[
                                "frame_hash"
                            ]
                        elif message["kind"] == "event_detail":
                            remember_detail(raw, expected_index=index)
        finally:
            try:
                self._send_frame_debugger_command(1)
            except (OSError, UnityProtocolError):
                pass
            with self._frame_debugger_cond:
                self._frame_debugger_active = False

        with self._frame_debugger_cond:
            frames = list(self._frame_debugger_frames)
        if not frames:
            raise UnityProtocolError("FrameDebugger returned no player data")
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(path, "wb") as fp:
            seen_lists = set()
            written = 0
            for payload in frames:
                if len(payload) >= 8 and struct.unpack_from("<I", payload, 4)[0] == 5:
                    info = parse_frame_debugger_event_list(payload)
                    key = (
                        info["frame_hash"],
                        info["event_count"],
                        info["total_draw_calls"],
                    )
                    if key in seen_lists:
                        continue
                    seen_lists.add(key)
                fp.write(struct.pack("<I", len(payload)))
                fp.write(payload)
                written += 1

        events = []
        for event in event_list["events"]:
            index = event["index"]
            events.append(
                {
                    "index": index,
                    "name": event["name"],
                    "type": event["type"],
                    "type_name": event.get("type_name"),
                    "detail": pending_details.get(index),
                }
            )
        return {
            "path": path,
            "size": os.path.getsize(path),
            "messages": written,
            "protocol_version": 21,
            "frame_hash": event_list["frame_hash"],
            "draw_call_limit": event_list["draw_call_limit"],
            "total_draw_calls": event_list["total_draw_calls"],
            "event_count": event_list["event_count"],
            "events": events,
        }

    def _on_frame_debugger_frame(self, payload):
        payload = _compact_frame_debugger_payload(bytes(payload))
        with self._frame_debugger_cond:
            self._frame_debugger_frames.append(payload)
            self._frame_debugger_cond.notify_all()

    # ------------------------------------------------------------ close

    def close(self):
        self.stop_profiler()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._unforward()

    def stats_snapshot(self):
        snapshot = self.stats_parser.snapshot()
        if snapshot.get("available"):
            self._last_snapshot = snapshot
            return snapshot
        if self._last_snapshot is not None:
            # The stream was just restarted for recording; keep the panel on
            # the last known values until the new stream emits its first frame.
            stale = dict(self._last_snapshot)
            stale["stale"] = True
            return stale
        return snapshot

    @property
    def raw_bytes(self):
        return self._raw_bytes

    @property
    def raw_path(self):
        return self._raw_path

    @property
    def error(self):
        return self._error

    @property
    def raw_complete(self):
        """True when the profiler stream ended cleanly, False when truncated."""
        return not self._truncated
