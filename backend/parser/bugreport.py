"""
bugreport.py — ZIP 解包 + 单遍流式状态机解析 orchestrator
支持:
  1. 双层 ZIP: outer.zip → inner.zip → bugreport-*.txt
  2. 单层 ZIP: outer.zip → bugreport-*.txt
  3. 目录 ZIP: outer.zip → subdir/bugreport-*.txt
  4. 原始 .txt 文件字节
"""
import io
import re
import zipfile
from typing import Callable, Generator

from .battery_stats import parse_drain_stats, parse_statistics_block
from .device_signals import parse_device_signals
from .cpu_usage import parse_cpu_usage
from .wakelock import parse_wakelock_log
from .memory import parse_meminfo
from .errors import parse_errors_from_lines
from .feedback_signals import parse_feedback_signals

# 触发 section 切换的哨兵字节串（按出现顺序大致有序，但状态机支持乱序）
SENTINELS = {
    "cpu_usage":    b"CPU usage from ",
    "drain_stats":  b"Drain stats:",
    "partial_wl":   b"Partial Wakelock Log:",
    "full_wl":      b"Full Wakelock Log:",
    "stats_charge": b"Statistics since last charge:",
    "meminfo":      b"MemFree:",
    "proc_died":    b"am_proc_died",
    "device_info":  b"Build fingerprint:",
}

# uid→package 映射：直接用正则从全文扫描，不依赖 section 缓冲
# 格式1 (dumpsys package): "    Package [com.foo.bar] (token):\n      userId=10123"
# 格式2 (batterystats uid line 已含 uid，此处只补包名)
_RE_PKG_NAME   = re.compile(rb'^\s+Package \[([^\]]+)\]')
# 兼容两种格式：appId=10270 (新版 MIUI/Android) 和 userId=10270 (旧版)
_RE_PKG_UID    = re.compile(rb'(?:appId|userId)=(\d+)')


_KNOWN_SYSTEM_UIDS = {
    "0":    "root",
    "1000": "android (system_server)",
    "1001": "radio",
    "2000": "shell",
    "9999": "nobody",
}

def _uid_str_to_appid(uid: str) -> str:
    """
    将 batterystats 里的 uid 字符串转为 appId 数字字符串，用于包名查找。
    u0a144  →  10144   (user 0, app 144, appId = 10000+144)
    u0a23   →  10023
    1000    →  1000    (系统 uid，直接返回)
    """
    m = re.match(r'^u(\d+)a(\d+)$', uid)
    if m:
        user_id, app_id = int(m.group(1)), int(m.group(2))
        return str(10000 * (user_id + 1) + app_id)
    return uid  # 已经是纯数字


def _build_uid_pkg_map(file_bytes: bytes) -> dict[str, str]:
    """
    全文扫描 Packages: 段，提取 appId → package name 映射。
    通过 'Packages:' 行定位段落起始，遇到空行+非缩进行时退出。
    同时建立 uid字符串(u0aXXX) → package 的映射供 power_by_uid 使用。
    """
    # 找到 Packages: 段的字节位置（可能出现多次，取最后一个最完整的）
    pkg_section_start = -1
    pos = 0
    marker = b'\nPackages:\n'
    while True:
        idx = file_bytes.find(marker, pos)
        if idx == -1:
            break
        pkg_section_start = idx + len(marker)
        pos = idx + 1

    if pkg_section_start == -1:
        return {}

    uid_map: dict[str, str] = {}  # appId(str) → package
    current_pkg = b""
    view = file_bytes[pkg_section_start:]

    for raw_line in io.BytesIO(view):
        # 遇到非缩进的非空行（新段落开始）时退出
        if raw_line.strip() and not raw_line.startswith(b' ') and not raw_line.startswith(b'\t'):
            break
        m = _RE_PKG_NAME.match(raw_line)
        if m:
            current_pkg = m.group(1)
            continue
        if current_pkg:
            m = _RE_PKG_UID.search(raw_line)
            if m:
                app_id_str = m.group(1).decode()
                uid_map[app_id_str] = current_pkg.decode()
                current_pkg = b""
    return uid_map

# section 结束哨兵（遇到新的 ------ 块或已知的下一个节开头时停止缓冲）
SECTION_END_PAT = re.compile(rb'^------\s+')


def _iter_txt_from_zip(data: bytes) -> Generator[bytes, None, None]:
    """递归处理 ZIP，找到 bugreport-*.txt 后逐行 yield。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        # 不是 ZIP，当作原始文本
        yield from io.BytesIO(data)
        return

    names = zf.namelist()
    # 先找直接的 bugreport-*.txt
    txt_names = [
        n for n in names
        if re.search(r'bugreport[^/]*\.txt$', n, re.I)
        or re.search(r'(?:^|/)dumpstate_board\.txt$', n, re.I)
    ]
    if txt_names:
        txt_names.sort(key=lambda n: (0 if re.search(r'bugreport[^/]*\.txt$', n, re.I) else 1, n))
        for name in txt_names:
            with zf.open(name) as f:
                yield from f
        return

    # 找内层 ZIP
    inner_zips = [n for n in names if n.lower().endswith('.zip') and 'bugreport' in n.lower()]
    if inner_zips:
        inner_data = zf.read(inner_zips[0])
        yield from _iter_txt_from_zip(inner_data)
        return

    # 兜底：找任意 .txt
    any_txt = [n for n in names if n.lower().endswith('.txt')]
    if any_txt:
        with zf.open(any_txt[0]) as f:
            yield from f


def open_bugreport_lines(file_bytes: bytes) -> Generator[bytes, None, None]:
    """对外接口：接受文件字节，yield 逐行 bytes。"""
    # ZIP magic: PK\x03\x04
    if file_bytes[:4] == b'PK\x03\x04':
        yield from _iter_txt_from_zip(file_bytes)
    else:
        yield from io.BytesIO(file_bytes)


def parse_bugreport(file_bytes: bytes, progress_cb: Callable[[float, str], None] | None = None) -> dict:
    """
    主入口：单遍流式解析 bugreport。
    返回各子解析器的原始 metric dict，供 comparator 使用。
    """
    # section 行缓冲
    buffers: dict[str, list[str]] = {k: [] for k in SENTINELS}
    current_section: str | None = None
    signal_lines: list[str] = []
    feedback_lines: list[str] = []
    in_battery_history = False

    # 设备元数据
    metadata: dict = {
        "device": "",
        "build": "",
        "fingerprint": "",
        "timestamp": "",
        "duration_secs": 0.0,
    }

    RE_FINGERPRINT = re.compile(rb'Build fingerprint:\s+[\'"]?([^\'"\\n]+)[\'"]?')
    RE_BUILD_TIME = re.compile(rb'Build date UTC:\s+(\S+)')
    RE_UPTIME = re.compile(rb'uptime:\s+([\d.]+)')

    line_count = 0

    for raw_line in open_bugreport_lines(file_bytes):
        line_count += 1
        if progress_cb and line_count % 200_000 == 0:
            # 粗略进度：假设大约 900 万行
            progress_cb(min(line_count / 9_000_000, 0.95), f"Parsed {line_count//1000}K lines…")

        # 检测 section 边界
        new_section: str | None = None
        for sec_key, sentinel in SENTINELS.items():
            if sentinel in raw_line:
                new_section = sec_key
                break

        if new_section:
            current_section = new_section

        if b"Battery History [" in raw_line:
            in_battery_history = True
        elif in_battery_history and b"Statistics since last charge:" in raw_line:
            in_battery_history = False

        if current_section:
            try:
                decoded_line = raw_line.decode("utf-8", errors="replace")
                buffers[current_section].append(decoded_line)
            except Exception:
                pass

        # Keep only lines relevant to display/audio/capacity parsing. This avoids
        # retaining a second copy of a very large bugreport in memory.
        if any(token in raw_line for token in (
            b"BrightnessEvent",
            b"brigntness",
            b"dbv_brightness",
            b"volume_changed:",
            b"VOLUME_CHANGED",
            b"setStreamVolume",
            b"STREAM_",
            b"battery capacity:",
            b"soc_rpmh_master_print_one",
            b"[xiaomi_power] [",
        )):
            try:
                signal_lines.append(raw_line.decode("utf-8", errors="replace"))
            except Exception:
                pass

        if (in_battery_history and re.match(rb"\s*\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", raw_line)) or any(token in raw_line for token in (
            b"Battery History [", b"RESET:TIME", b"Dump time:", b"PARTIAL_WAKE_LOCK",
            b"reverse_chg_mode", b"set reverse charge:",
            b"soc:mca_strategy_wireless_revchg_class", b"Statistics since last charge:",
            b"Time on battery", b"Screen off discharge:", b"Screen on discharge:",
            b"Device full idling:", b"Idle mode full time:", b"Total partial wakelock",
            b"Total full wakelock", b"System starts:",
        )):
            try:
                feedback_lines.append(raw_line.decode("utf-8", errors="replace"))
            except Exception:
                pass

        # 元数据快速抓取
        if b'Build fingerprint:' in raw_line:
            m = RE_FINGERPRINT.search(raw_line)
            if m:
                fp = m.group(1).decode("utf-8", errors="replace").strip()
                metadata["fingerprint"] = fp
                # 从 fingerprint 提取设备/build
                parts = fp.split("/")
                if len(parts) >= 3:
                    metadata["device"] = parts[2] if len(parts) > 2 else ""
                    metadata["build"] = parts[-1] if parts else ""
        elif b'Build date UTC:' in raw_line:
            m = RE_BUILD_TIME.search(raw_line)
            if m:
                metadata["timestamp"] = m.group(1).decode("utf-8", errors="replace").strip()

    if progress_cb:
        progress_cb(0.97, "Running sub-parsers…")

    # 调用子解析器
    battery = parse_drain_stats(buffers["drain_stats"])
    battery.update(parse_statistics_block(buffers["stats_charge"] + signal_lines))
    battery.update(parse_device_signals(signal_lines))
    cpu = parse_cpu_usage(buffers["cpu_usage"])
    partial_wl = parse_wakelock_log(buffers["partial_wl"], "partial")
    full_wl = parse_wakelock_log(buffers["full_wl"], "full")
    memory = parse_meminfo(buffers["meminfo"])
    errors = parse_errors_from_lines(buffers["proc_died"])
    report_year = None
    year_match = re.search(r"(20\d{2})-", metadata.get("timestamp", ""))
    if year_match:
        report_year = int(year_match.group(1))
    feedback = parse_feedback_signals(
        feedback_lines + buffers["partial_wl"] + buffers["full_wl"],
        report_year=report_year,
    )

    # 补充 uid→package 映射到 power_by_uid（全文扫描，不依赖 section 缓冲）
    uid_pkg_map = _build_uid_pkg_map(file_bytes)
    for entry in battery.get("power_by_uid", []):
        if entry.get("package"):
            continue
        uid = entry.get("uid", "")
        # 系统已知 uid 直接用硬编码名称
        if uid in _KNOWN_SYSTEM_UIDS:
            entry["package"] = _KNOWN_SYSTEM_UIDS[uid]
            continue
        # 先用原始 uid 查，再用转换后的 appId 查（u0a144 → 10144）
        pkg = uid_pkg_map.get(uid) or uid_pkg_map.get(_uid_str_to_appid(uid), "")
        entry["package"] = pkg

    return {
        "metadata": metadata,
        "battery": battery,
        "cpu": cpu,
        "wakelocks": partial_wl + full_wl,
        "memory": memory,
        "errors": errors,
        "feedback": feedback,
    }


def parse_historian_signals(file_bytes: bytes) -> dict:
    """Stream only the signal lines needed by the Historian result sidebar."""
    signal_lines: list[str] = []
    metadata = {
        "device": "",
        "build": "",
        "fingerprint": "",
        "timestamp": "",
        "report_timestamp": "",
        "timezone_offset": "",
        "duration_secs": 0.0,
    }
    fingerprint_re = re.compile(rb'Build fingerprint:\s+[\'\"]?([^\'\"\n]+)[\'\"]?')
    build_time_re = re.compile(rb'Build date UTC:\s+(\S+)')
    dump_time_re = re.compile(
        rb'(?:dumpstate:|Dump time:)\s*'
        rb'(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?)'
        rb'(?:\s+GMT([+-]\d{2}:\d{2}))?',
        re.IGNORECASE,
    )
    signal_tokens = (
        b"BrightnessEvent",
        b"brigntness",
        b"dbv_brightness",
        b"volume_changed:",
        b"VOLUME_CHANGED",
        b"setStreamVolume",
        b"STREAM_",
        b"battery capacity:",
        b"soc_rpmh_master_print_one",
        b"[xiaomi_power] [",
    )

    for raw_line in open_bugreport_lines(file_bytes):
        if any(token in raw_line for token in signal_tokens):
            signal_lines.append(raw_line.decode("utf-8", errors="replace"))

        if b"dumpstate:" in raw_line.lower() or b"dump time:" in raw_line.lower():
            match = dump_time_re.search(raw_line)
            if match:
                report_timestamp = match.group(1).decode("ascii", errors="ignore")
                timezone_offset = (
                    match.group(2).decode("ascii", errors="ignore")
                    if match.group(2)
                    else ""
                )
                if not metadata["report_timestamp"] or timezone_offset:
                    metadata["report_timestamp"] = report_timestamp
                if timezone_offset:
                    metadata["timezone_offset"] = timezone_offset

        if not metadata["fingerprint"] and b"Build fingerprint:" in raw_line:
            match = fingerprint_re.search(raw_line)
            if match:
                fingerprint = match.group(1).decode("utf-8", errors="replace").strip()
                metadata["fingerprint"] = fingerprint
                parts = fingerprint.split("/")
                if len(parts) >= 3:
                    metadata["device"] = parts[2]
                    metadata["build"] = parts[-1]
        elif not metadata["timestamp"] and b"Build date UTC:" in raw_line:
            match = build_time_re.search(raw_line)
            if match:
                metadata["timestamp"] = match.group(1).decode("utf-8", errors="replace").strip()

    battery = parse_statistics_block(signal_lines)
    battery.update(parse_device_signals(signal_lines))
    return {
        "metadata": metadata,
        "battery": battery,
        "cpu": {},
        "wakelocks": [],
        "memory": {},
        "errors": {},
    }
