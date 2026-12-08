"""
trace.py — 解析 Perfetto trace 文件（二进制 proto 或文本 ftrace/systrace）

主路径：检测到 trace_processor_shell 时，用 SQL 查询精确提取数据
降级路径：文本正则解析（systrace / atrace / ftrace 文本格式）

从 trace 提取与 bugreport 兼容的功耗指标:
  - CPU 使用率 (per-process, total)
  - CPU 频率分布（每核 avg/max，DVFS 驻留占比）
  - GPU 频率分布
  - Wakelock 持锁时长
  - Suspend/Resume 事件统计
  - 电池电流（如有 android.battery 数据）
"""
from __future__ import annotations
import io
import os
import re
import json
import subprocess
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Generator


# ── trace_processor_shell 路径 ──────────────────────────────────────────────
_TP_SHELL = Path(__file__).parent.parent.parent / "bin" / "trace_processor_shell.exe"


# ── 正则：ftrace / systrace 文本格式（降级路径用）──────────────────────────
RE_FTRACE_LINE = re.compile(
    r'^\s*(.+)-(\d+)\s+\(\s*[\d-]+\s*\)\s+\[(\d+)\]\s+[\w.]+\s+([\d.]+):\s+(\S+):\s*(.*)'
)
RE_CPU_FREQ_ARGS = re.compile(r'state=(\d+).*?cpu_id=(\d+)')
RE_CPU_FREQ_LINE = re.compile(r'cpu_frequency:\s+state=(\d+).*?cpu_id=(\d+)')
RE_CPU_FREQ2     = re.compile(r'cpu=(\d+).*?freq=(\d+)')
RE_GPU_FREQ_ARGS = re.compile(r'state=(\d+).*?gpu_id=(\d+)')
RE_GPU_KGSL      = re.compile(r'freq=(\d+)')
RE_WL_NAME       = re.compile(r'name=(.+?)\s+state=')
RE_SUSPEND_ARGS  = re.compile(r'action=(\S+)')
RE_SCHED_SWITCH  = re.compile(
    r'prev_comm=(.+?)\s+prev_pid=(\d+)\s+prev_prio=\d+\s+prev_state=\S+\s+==>\s+next_comm=(.+?)\s+next_pid=(\d+)'
)


def _is_binary_perfetto(data: bytes) -> bool:
    """判断是否为 Perfetto 二进制 proto 格式。"""
    # proto 格式第一字节通常是 field tag，\x0a 是最常见的（field 1, wire type 2）
    if len(data) < 4:
        return False
    # 检查前 500 字节中不可打印字符占比
    sample = data[:500]
    non_text = sum(1 for b in sample if b < 32 and b not in (9, 10, 13))
    return non_text > len(sample) * 0.1


def _run_tp_sql(trace_path: str, sql: str) -> list[dict] | None:
    """
    用 trace_processor_shell 执行 SQL，返回结果行列表（dict）。
    失败返回 None。
    """
    if not _TP_SHELL.exists():
        return None
    try:
        # 使用系统临时目录（Windows 原生路径，避免 WSL /tmp 问题）
        tmp_dir = os.environ.get('TEMP') or os.environ.get('TMP') or str(Path.home())
        sql_path = os.path.join(tmp_dir, f'tp_query_{os.getpid()}.sql')
        with open(sql_path, 'w', encoding='utf-8') as f:
            f.write(sql)

        result = subprocess.run(
            [str(_TP_SHELL), '--query-file', sql_path, trace_path],
            capture_output=True, timeout=180,
        )
        try:
            os.unlink(sql_path)
        except Exception:
            pass

        # trace_processor_shell 把查询结果输出到 stdout（带 \r\n）
        output = result.stdout.decode('utf-8', errors='replace')
        if not output.strip():
            # 有时结果在 stderr（旧版本）
            output = result.stderr.decode('utf-8', errors='replace')

        rows = []
        headers = None
        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue
            # 跳过调试/错误行
            if (line.startswith('[') or 'Error stats' in line or line.startswith('---')
                    or line.startswith('column ') or 'Loading trace' in line
                    or 'Traceback' in line or line.startswith('unknown_')):
                continue
            if headers is None:
                if line.startswith('"'):
                    headers = [p.strip('"') for p in line.split(',')]
                continue
            # 数据行
            parts = line.split(',')
            if len(parts) >= len(headers):
                if len(parts) > len(headers):
                    extra = len(parts) - len(headers)
                    parts = [','.join(parts[:extra+1])] + parts[extra+1:]
                rows.append(dict(zip(headers, parts)))
        return rows
    except Exception:
        return None


def _parse_with_tp(data: bytes) -> dict | None:
    """
    主解析路径：将文件写入临时文件，用 trace_processor_shell SQL 查询提取所有指标。
    返回与 parse_bugreport 兼容的 dict，或 None（失败时降级）。
    """
    if not _TP_SHELL.exists():
        return None

    # 必须用 Windows 原生路径，trace_processor_shell 是 Windows 可执行文件
    tmp_dir = os.environ.get('TEMP') or os.environ.get('TMP') or str(Path.home())
    tmp_path = os.path.join(tmp_dir, f'pa_trace_{os.getpid()}.perfetto-trace')
    try:
        with open(tmp_path, 'wb') as f:
            f.write(data)
        return _query_all(tmp_path)
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def _query_all(tp: str) -> dict | None:
    """对给定 trace 文件执行所有 SQL 查询，组装结果 dict。"""

    # ── 1. trace 时长 ────────────────────────────────────────────────────────
    dur_rows = _run_tp_sql(tp, "SELECT start_ts, end_ts, (end_ts - start_ts) / 1e9 AS dur_s FROM trace_bounds;")
    if not dur_rows:
        return None
    try:
        duration_s = float(dur_rows[0].get('dur_s', 0) or 0)
    except Exception:
        duration_s = 0.0
    if duration_s <= 0:
        return None

    # ── 2. CPU 进程占用（sched_slice） ───────────────────────────────────────
    cpu_proc_sql = """
SELECT p.name AS proc_name, SUM(s.dur) AS total_ns
FROM __intrinsic_sched_slice s
JOIN __intrinsic_thread t ON s.utid = t.id
JOIN __intrinsic_process p ON t.upid = p.id
WHERE s.utid != 0
GROUP BY p.name
ORDER BY total_ns DESC
LIMIT 25;
"""
    cpu_rows = _run_tp_sql(tp, cpu_proc_sql) or []

    # ── 3. 总 CPU 核数（用于计算利用率） ───────────────────────────────────
    cpu_count_rows = _run_tp_sql(tp, "SELECT COUNT(DISTINCT cpu) AS n FROM __intrinsic_sched_slice WHERE utid != 0;") or []
    try:
        num_cpus = max(1, int(cpu_count_rows[0].get('n', 1) or 1))
    except Exception:
        num_cpus = 1

    total_avail_ns = duration_s * num_cpus * 1e9 or 1
    total_cpu_ns = sum(int(r.get('total_ns', 0) or 0) for r in cpu_rows)
    total_cpu_pct = round(total_cpu_ns / total_avail_ns * 100, 2)

    processes = []
    for r in cpu_rows:
        ns = int(r.get('total_ns', 0) or 0)
        pct = round(ns / total_avail_ns * 100, 2)
        proc_name = (r.get('proc_name', '') or '').strip('"')
        processes.append({
            "process": proc_name,
            "pid": 0,
            "total_pct": pct,
            "user_pct": round(pct * 0.7, 2),
            "kernel_pct": round(pct * 0.3, 2),
        })

    # ── 4. CPU 频率（DVFS 驻留，linux.cpu.frequency 模块） ──────────────────
    cpu_freq_sql = """
INCLUDE PERFETTO MODULE linux.cpu.frequency;
SELECT cpu, freq AS freq_khz, SUM(dur) AS total_dur_ns
FROM cpu_frequency_counters
GROUP BY cpu, freq_khz
ORDER BY cpu, total_dur_ns DESC;
"""
    freq_rows = _run_tp_sql(tp, cpu_freq_sql) or []

    # 按核聚合
    cpu_freq_by_core: dict[int, dict] = defaultdict(lambda: {"total_ns": 0, "weighted_sum": 0.0, "max_khz": 0, "dist": {}})
    for r in freq_rows:
        try:
            cpu_id  = int(r.get('cpu', 0) or 0)
            freq_khz = int(r.get('freq_khz', 0) or 0)
            dur_ns  = int(r.get('total_dur_ns', 0) or 0)
        except Exception:
            continue
        info = cpu_freq_by_core[cpu_id]
        info["total_ns"] += dur_ns
        info["weighted_sum"] += freq_khz * dur_ns
        info["max_khz"] = max(info["max_khz"], freq_khz)
        freq_mhz_key = str(round(freq_khz / 1000))
        info["dist"][freq_mhz_key] = info["dist"].get(freq_mhz_key, 0) + dur_ns

    # 如果 linux.cpu.frequency 没有数据，尝试 android.dvfs
    if not cpu_freq_by_core:
        dvfs_sql = """
INCLUDE PERFETTO MODULE android.dvfs;
SELECT counter_name, freq_value, SUM(dur) AS total_dur_ns
FROM android_dvfs_counter_residency
WHERE counter_name LIKE '%cpu%' OR counter_name LIKE '%CPU%'
GROUP BY counter_name, freq_value
ORDER BY counter_name, total_dur_ns DESC;
"""
        dvfs_rows = _run_tp_sql(tp, dvfs_sql) or []
        # 从 counter_name 里提取 cpu id（如 "cpu0-freq" / "CPU0"）
        re_cpu_id = re.compile(r'cpu(\d+)', re.I)
        for r in dvfs_rows:
            name = r.get('counter_name', '')
            m = re_cpu_id.search(name)
            if not m:
                continue
            try:
                cpu_id   = int(m.group(1))
                freq_khz = int(float(r.get('freq_value', 0) or 0))
                dur_ns   = int(r.get('total_dur_ns', 0) or 0)
            except Exception:
                continue
            info = cpu_freq_by_core[cpu_id]
            info["total_ns"] += dur_ns
            info["weighted_sum"] += freq_khz * dur_ns
            info["max_khz"] = max(info["max_khz"], freq_khz)
            freq_mhz_key = str(round(freq_khz / 1000))
            info["dist"][freq_mhz_key] = info["dist"].get(freq_mhz_key, 0) + dur_ns

    freq_summary: dict[str, dict] = {}
    for cpu_id, info in sorted(cpu_freq_by_core.items()):
        total_ns = info["total_ns"] or 1
        avg_khz  = info["weighted_sum"] / total_ns
        avg_mhz  = round(avg_khz / 1000, 1)
        max_mhz  = round(info["max_khz"] / 1000, 1)
        # dist：把 ns 转换为百分比占比（保留 ns 用于调试，展示用 pct）
        dist_pct = {k: round(v / total_ns * 100, 1) for k, v in sorted(info["dist"].items(), key=lambda x: int(x[0]))}
        freq_summary[str(cpu_id)] = {
            "avg_mhz": avg_mhz,
            "max_mhz": max_mhz,
            "samples": total_ns,
            "dist": dist_pct,
        }

    # ── 5. GPU 频率（android.dvfs 模块） ─────────────────────────────────────
    gpu_dvfs_sql = """
INCLUDE PERFETTO MODULE android.dvfs;
SELECT counter_name, freq_value, SUM(dur) AS total_dur_ns
FROM android_dvfs_counter_residency
WHERE counter_name LIKE '%gpu%' OR counter_name LIKE '%GPU%'
GROUP BY counter_name, freq_value
ORDER BY counter_name, total_dur_ns DESC;
"""
    gpu_dvfs_rows = _run_tp_sql(tp, gpu_dvfs_sql) or []

    gpu_freq_by_core: dict[int, dict] = defaultdict(lambda: {"total_ns": 0, "weighted_sum": 0.0, "max_mhz": 0, "dist": {}})
    re_gpu_id = re.compile(r'gpu(\d+)', re.I)
    for r in gpu_dvfs_rows:
        name = r.get('counter_name', '')
        m = re_gpu_id.search(name)
        gpu_id = int(m.group(1)) if m else 0
        try:
            freq_val = float(r.get('freq_value', 0) or 0)
            dur_ns   = int(r.get('total_dur_ns', 0) or 0)
        except Exception:
            continue
        # freq_value 可能是 MHz 或 kHz，超过 10000 视为 kHz
        freq_mhz = round(freq_val / 1000, 1) if freq_val > 10000 else round(freq_val, 1)
        info = gpu_freq_by_core[gpu_id]
        info["total_ns"] += dur_ns
        info["weighted_sum"] += freq_mhz * dur_ns
        info["max_mhz"] = max(info["max_mhz"], freq_mhz)
        key = str(int(freq_mhz))
        info["dist"][key] = info["dist"].get(key, 0) + dur_ns

    gpu_freq_summary: dict[str, dict] = {}
    for gpu_id, info in sorted(gpu_freq_by_core.items()):
        total_ns = info["total_ns"] or 1
        avg_mhz  = round(info["weighted_sum"] / total_ns, 1)
        dist_pct = {k: round(v / total_ns * 100, 1) for k, v in sorted(info["dist"].items(), key=lambda x: int(x[0]))}
        gpu_freq_summary[str(gpu_id)] = {
            "avg_mhz": avg_mhz,
            "max_mhz": round(info["max_mhz"], 1),
            "samples": total_ns,
            "dist": dist_pct,
        }

    # ── 6. Wakelock（android.kernel_wakelocks） ──────────────────────────────
    wl_sql = """
INCLUDE PERFETTO MODULE android.kernel_wakelocks;
SELECT name, type, SUM(dur) / 1e6 AS total_ms, COUNT(*) AS cnt
FROM android_kernel_wakelocks
GROUP BY name, type
ORDER BY total_ms DESC
LIMIT 50;
"""
    wl_rows = _run_tp_sql(tp, wl_sql) or []
    wakelock_list = []
    for r in wl_rows:
        try:
            total_ms = float(r.get('total_ms', 0) or 0)
        except Exception:
            total_ms = 0.0
        wakelock_list.append({
            "lock_name": r.get('name', ''),
            "uid": "0",
            "package": _uid_to_pkg_hint(r.get('name', '')),
            "total_hold_ms": int(total_ms),
            "count": int(r.get('cnt', 0) or 0),
            "unreleased": False,
            "type": r.get('type', 'partial'),
        })

    # ── 7. Suspend 统计（android.suspend） ──────────────────────────────────
    suspend_sql = """
INCLUDE PERFETTO MODULE android.suspend;
SELECT state, SUM(dur) / 1e6 AS total_ms, COUNT(*) AS cnt
FROM android_suspend_state
GROUP BY state;
"""
    suspend_rows = _run_tp_sql(tp, suspend_sql) or []
    total_suspend_ms = 0.0
    suspend_count = 0
    for r in suspend_rows:
        state = (r.get('state') or '').lower()
        if 'suspend' in state or 'sleep' in state:
            try:
                total_suspend_ms += float(r.get('total_ms', 0) or 0)
                suspend_count    += int(r.get('cnt', 0) or 0)
            except Exception:
                pass

    # ── 8. 电池电流（android.battery，有些 trace 没有） ─────────────────────
    battery_sql = """
INCLUDE PERFETTO MODULE android.battery;
    SELECT COUNT(current_avg_ua) AS sample_count,
           AVG(current_avg_ua) AS avg_ua,
           MIN(current_avg_ua) AS min_ua,
           MAX(current_avg_ua) AS max_ua
FROM android_battery_charge
WHERE current_avg_ua IS NOT NULL AND current_avg_ua != 0;
"""
    counter_sql = """
    SELECT t.name, COUNT(c.value) AS sample_count,
           AVG(c.value) AS avg_value, MIN(c.value) AS min_value,
           MAX(c.value) AS max_value
    FROM counter c
    JOIN counter_track t ON c.track_id = t.id
    WHERE t.name IN ('batt.current_ua', 'batt.charge_uah')
    GROUP BY t.name;
    """
    counter_rows = _run_tp_sql(tp, counter_sql) or []
    batt_rows = []
    if not counter_rows:
        batt_rows = _run_tp_sql(tp, battery_sql) or []
    counter_by_name = {
        str(row.get("name", "")).strip('"'): row for row in counter_rows
    }
    raw_current = counter_by_name.get("batt.current_ua")
    raw_charge = counter_by_name.get("batt.charge_uah")
    quality_sql = """
    SELECT name, MAX(value) AS value
    FROM stats
    WHERE name IN (
        'traced_buf_sequence_packet_loss', 'clock_sync_failure',
        'slice_out_of_order', 'sorter_push_event_out_of_order',
        'tokenizer_skipped_packets', 'track_event_parser_errors',
        'traced_chunks_discarded', 'counter_events_out_of_order',
        'invalid_clock_snapshots'
    )
    GROUP BY name;
    """
    quality_rows = _run_tp_sql(tp, quality_sql) or []
    quality_signals = {}
    for row in quality_rows:
        name = str(row.get("name", "")).strip('"')
        try:
            quality_signals[name] = int(float(row.get("value", 0) or 0))
        except (TypeError, ValueError):
            continue
    avg_current_ma = 0.0
    current_info = {
        "sample_count": 0,
        "avg_ma": 0.0,
        "min_ma": 0.0,
        "max_ma": 0.0,
        "span_ma": 0.0,
        "fixed": False,
        "source": "none",
        "charge_counter_samples": 0,
        "charge_counter_delta_uah": 0.0,
        "charge_counter_fixed_zero": False,
    }
    current_row = raw_current or (batt_rows[0] if batt_rows else None)
    if current_row:
        try:
            avg_ua = float(current_row.get('avg_value', current_row.get('avg_ua', 0)) or 0)
            min_ua = float(current_row.get('min_value', current_row.get('min_ua', 0)) or 0)
            max_ua = float(current_row.get('max_value', current_row.get('max_ua', 0)) or 0)
            sample_count = int(float(current_row.get('sample_count', 0) or 0))
            avg_current_ma = round(abs(avg_ua) / 1000, 2)
            min_ma = abs(min_ua) / 1000
            max_ma = abs(max_ua) / 1000
            span_ma = abs(max_ua - min_ua) / 1000
            current_info = {
                "sample_count": sample_count,
                "avg_ma": avg_current_ma,
                "min_ma": round(min_ma, 2),
                "max_ma": round(max_ma, 2),
                "span_ma": round(span_ma, 3),
                "fixed": sample_count >= 3 and span_ma <= 1.0,
                "source": "counter_track" if raw_current else "android.battery",
            }
        except Exception:
            pass
    if raw_charge:
        try:
            charge_samples = int(float(raw_charge.get("sample_count", 0) or 0))
            charge_min = float(raw_charge.get("min_value", 0) or 0)
            charge_max = float(raw_charge.get("max_value", 0) or 0)
            current_info["charge_counter_samples"] = charge_samples
            current_info["charge_counter_delta_uah"] = round(charge_max - charge_min, 3)
            current_info["charge_counter_fixed_zero"] = (
                charge_samples >= 3 and abs(charge_min) < 0.01 and abs(charge_max) < 0.01
            )
        except Exception:
            pass

    return {
        "metadata": {
            "device": "",
            "build": "",
            "fingerprint": "",
            "timestamp": f"trace {duration_s:.1f}s",
            "duration_secs": duration_s,
            "source_type": "trace",
        },
        "battery": {
            "nonDoze_intr_rate_mah_h": 0.0,
            "nonDoze_nonintr_rate_mah_h": 0.0,
            "deep_nonintr_rate_mah_h": 0.0,
            "discharge_mah": 0.0,
            "capacity_mah": 0,
            "screen_on_secs": 0.0,
            "time_on_battery_secs": duration_s,
            "power_by_uid": [],
            "drain_stats_raw": [],
            "avg_current_ma": avg_current_ma,
        },
        "cpu": {
            "window": f"0s ~ {duration_s:.1f}s",
            "total_pct": total_cpu_pct,
            "user_pct": round(total_cpu_pct * 0.7, 2),
            "kernel_pct": round(total_cpu_pct * 0.3, 2),
            "iowait_pct": 0.0,
            "irq_pct": 0.0,
            "processes": processes,
        },
        "wakelocks": wakelock_list,
        "memory": {
            "mem_available_kb": 0,
            "swap_used_kb": 0,
            "swap_total_kb": 0,
            "kswapd_ssru_pct": 0.0,
        },
        "errors": {
            "proc_died_count": 0,
            "anr_count": 0,
            "top_dying": [],
            "crash_loops": [],
            "anrs": [],
        },
        "trace_extra": {
            "duration_s": duration_s,
            "num_cpus": num_cpus,
            "cpu_freq": freq_summary,
            "gpu_freq": gpu_freq_summary,
            "battery_current": current_info,
            "quality_signals": quality_signals,
            "suspend_count": suspend_count,
            "resume_count": suspend_count,
            "total_suspend_ms": total_suspend_ms,
            "parsed_by": "trace_processor",
        },
    }


# ── 文本格式降级解析（systrace / atrace / ftrace 文本）─────────────────────

def _extract_text_from_file(data: bytes) -> Generator[bytes, None, None]:
    if data[:4] == b'PK\x03\x04':
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            names = zf.namelist()
            for ext in ('.perfetto-trace', '.txt', '.html', '.trace'):
                matches = [n for n in names if n.lower().endswith(ext)]
                if matches:
                    with zf.open(matches[0]) as f:
                        yield from f
                    return
            if names:
                with zf.open(names[0]) as f:
                    yield from f
        except zipfile.BadZipFile:
            yield from io.BytesIO(data)
        return

    if b'<!-- BEGIN TRACE -->' in data[:8192]:
        start = data.find(b'<!-- BEGIN TRACE -->')
        end   = data.find(b'<!-- END TRACE -->')
        if start != -1 and end != -1:
            inner = data[start + len(b'<!-- BEGIN TRACE -->'):end]
            inner = inner.replace(b'<![CDATA[', b'').replace(b']]>', b'')
            yield from io.BytesIO(inner)
            return

    yield from io.BytesIO(data)


def _parse_text_fallback(data: bytes) -> dict:
    """降级：文本正则解析 ftrace/systrace 格式。"""
    proc_cpu_ns: dict[str, int] = defaultdict(int)
    cpu_freq_dist: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    gpu_freq_dist: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    gpu_last_freq: dict[int, tuple[float, int]] = {}
    wl_active: dict[str, float] = {}
    wl_done: dict[str, list] = defaultdict(lambda: [0.0, 0])
    suspend_count = 0
    last_suspend_ts: float | None = None
    total_suspend_ms = 0.0
    proc_last_on: dict[str, float] = {}
    ts_min: float = float('inf')
    ts_max: float = 0.0
    line_count = 0

    for raw_line in _extract_text_from_file(data):
        line_count += 1
        try:
            line = raw_line.decode('utf-8', errors='replace').rstrip('\n')
        except Exception:
            continue

        m = RE_FTRACE_LINE.match(line)
        if m:
            comm   = m.group(1).strip()
            cpu_id = m.group(3)
            ts     = float(m.group(4))
            event  = m.group(5)
            args   = m.group(6)
            ts_min = min(ts_min, ts)
            ts_max = max(ts_max, ts)

            if event == 'sched_switch':
                ms = RE_SCHED_SWITCH.search(args)
                if ms:
                    prev_comm, prev_pid, next_comm, next_pid = ms.groups()
                    prev_comm = prev_comm.strip()
                    next_comm = next_comm.strip()
                    prev_key  = f"{prev_comm}({prev_pid})"
                    next_key  = f"{next_comm}({next_pid})"
                    if prev_key in proc_last_on:
                        on_ns = int((ts - proc_last_on.pop(prev_key)) * 1e9)
                        if 0 < on_ns < 60_000_000_000:
                            proc_cpu_ns[prev_comm] += on_ns
                    proc_last_on[next_key] = ts
            elif event == 'cpu_frequency':
                mf = RE_CPU_FREQ_ARGS.search(args)
                if mf:
                    freq, cpu_n = int(mf.group(1)), int(mf.group(2))
                    cpu_freq_dist[cpu_n][freq] += 1
            elif event == 'gpu_frequency':
                mg = RE_GPU_FREQ_ARGS.search(args)
                if mg:
                    freq_khz = int(mg.group(1))
                    gpu_id   = int(mg.group(2))
                    freq_mhz = max(1, round(freq_khz / 1000) if freq_khz > 10000 else freq_khz)
                    if gpu_id in gpu_last_freq:
                        prev_ts, prev_mhz = gpu_last_freq[gpu_id]
                        gpu_freq_dist[gpu_id][prev_mhz] += max(1, int((ts - prev_ts) * 1000))
                    gpu_last_freq[gpu_id] = (ts, freq_mhz)
            elif event in ('kgsl_pwrlevel', 'kgsl_gpubusy'):
                mk = RE_GPU_KGSL.search(args)
                if mk:
                    freq_mhz = max(1, round(int(mk.group(1)) / 1_000_000))
                    gpu_id = 0
                    if gpu_id in gpu_last_freq:
                        prev_ts, prev_mhz = gpu_last_freq[gpu_id]
                        gpu_freq_dist[gpu_id][prev_mhz] += max(1, int((ts - prev_ts) * 1000))
                    gpu_last_freq[gpu_id] = (ts, freq_mhz)
            elif event == 'wakeup_source_activate':
                mw = RE_WL_NAME.search(args)
                if mw:
                    wl_active[mw.group(1)] = ts
            elif event == 'wakeup_source_deactivate':
                mw = RE_WL_NAME.search(args)
                if mw:
                    name = mw.group(1)
                    if name in wl_active:
                        hold_ms = (ts - wl_active.pop(name)) * 1000
                        wl_done[name][0] += hold_ms
                        wl_done[name][1] += 1
            elif event == 'suspend_resume':
                ms_ev = RE_SUSPEND_ARGS.search(args)
                if ms_ev:
                    action = ms_ev.group(1)
                    if 'suspend_enter' in action or action == 'suspend':
                        suspend_count += 1
                        last_suspend_ts = ts
                    elif 'resume_complete' in action or action == 'resume':
                        if last_suspend_ts is not None:
                            total_suspend_ms += (ts - last_suspend_ts) * 1000
                            last_suspend_ts = None
            continue

        mf_line = RE_CPU_FREQ_LINE.search(line)
        if mf_line:
            cpu_freq_dist[int(mf_line.group(2))][int(mf_line.group(1))] += 1
            continue
        mf2 = RE_CPU_FREQ2.search(line)
        if mf2:
            cpu_freq_dist[int(mf2.group(1))][int(mf2.group(2))] += 1

    trace_duration_s = (ts_max - ts_min) if ts_max > ts_min else 1.0

    for gpu_id, (last_ts, last_mhz) in gpu_last_freq.items():
        gpu_freq_dist[gpu_id][last_mhz] += max(1, int((ts_max - last_ts) * 1000))
    for name, act_ts in wl_active.items():
        hold_ms = (ts_max - act_ts) * 1000
        wl_done[name][0] += hold_ms
        wl_done[name][1] += 1

    num_cpus = max(len(cpu_freq_dist), 1)
    total_avail_ns = int(trace_duration_s * num_cpus * 1e9) or 1
    total_cpu_ns   = sum(proc_cpu_ns.values()) or 1
    total_cpu_pct  = round(total_cpu_ns / total_avail_ns * 100, 2)

    processes = []
    for proc_name, ns in sorted(proc_cpu_ns.items(), key=lambda x: -x[1])[:20]:
        pct = round(ns / total_avail_ns * 100, 2)
        processes.append({"process": proc_name, "pid": 0, "total_pct": pct,
                          "user_pct": round(pct * 0.7, 2), "kernel_pct": round(pct * 0.3, 2)})

    wakelock_list = []
    for name, (total_ms, count) in sorted(wl_done.items(), key=lambda x: -x[1][0])[:50]:
        uid_m = re.search(r'(\d{4,})', name)
        wakelock_list.append({
            "lock_name": name, "uid": uid_m.group(1) if uid_m else "0",
            "package": _uid_to_pkg_hint(name), "total_hold_ms": int(total_ms),
            "count": count, "unreleased": name in wl_active, "type": "partial",
        })

    freq_summary: dict[str, dict] = {}
    for cpu_id, freq_counts in sorted(cpu_freq_dist.items()):
        total_s = sum(freq_counts.values()) or 1
        avg_khz = sum(f * c for f, c in freq_counts.items()) / total_s
        max_khz = max(freq_counts.keys()) if freq_counts else 0
        freq_summary[str(cpu_id)] = {
            "avg_mhz": round(avg_khz / 1000, 1) if avg_khz > 10000 else round(avg_khz, 1),
            "max_mhz": round(max_khz / 1000, 1) if max_khz > 10000 else max_khz,
            "samples": total_s,
            "dist": {str(round(f / 1000) if f > 10000 else f): c for f, c in sorted(freq_counts.items())},
        }

    gpu_freq_summary: dict[str, dict] = {}
    for gpu_id, freq_dur in sorted(gpu_freq_dist.items()):
        total_d = sum(freq_dur.values()) or 1
        avg_mhz = sum(f * d for f, d in freq_dur.items()) / total_d
        gpu_freq_summary[str(gpu_id)] = {
            "avg_mhz": round(avg_mhz, 1),
            "max_mhz": round(max(freq_dur.keys()), 1),
            "samples": total_d,
            "dist": {str(f): d for f, d in sorted(freq_dur.items())},
        }

    return {
        "metadata": {
            "device": "", "build": "", "fingerprint": "",
            "timestamp": f"trace {trace_duration_s:.1f}s",
            "duration_secs": trace_duration_s,
            "source_type": "trace",
        },
        "battery": {
            "nonDoze_intr_rate_mah_h": 0.0, "nonDoze_nonintr_rate_mah_h": 0.0,
            "deep_nonintr_rate_mah_h": 0.0, "discharge_mah": 0.0,
            "capacity_mah": 0, "screen_on_secs": 0.0,
            "time_on_battery_secs": trace_duration_s,
            "power_by_uid": [], "drain_stats_raw": [],
        },
        "cpu": {
            "window": f"{ts_min:.3f}s ~ {ts_max:.3f}s",
            "total_pct": total_cpu_pct,
            "user_pct": round(total_cpu_pct * 0.7, 2),
            "kernel_pct": round(total_cpu_pct * 0.3, 2),
            "iowait_pct": 0.0, "irq_pct": 0.0,
            "processes": processes,
        },
        "wakelocks": wakelock_list,
        "memory": {"mem_available_kb": 0, "swap_used_kb": 0, "swap_total_kb": 0, "kswapd_ssru_pct": 0.0},
        "errors": {"proc_died_count": 0, "anr_count": 0, "top_dying": [], "crash_loops": [], "anrs": []},
        "trace_extra": {
            "duration_s": trace_duration_s, "num_cpus": num_cpus,
            "cpu_freq": freq_summary, "gpu_freq": gpu_freq_summary,
            "battery_current": {
                "sample_count": 0,
                "avg_ma": 0.0,
                "min_ma": 0.0,
                "max_ma": 0.0,
                "span_ma": 0.0,
                "fixed": False,
            },
            "quality_signals": {},
            "suspend_count": suspend_count, "resume_count": suspend_count,
            "total_suspend_ms": total_suspend_ms,
            "parsed_by": "text_fallback",
        },
    }


def parse_trace(file_bytes: bytes) -> dict:
    """
    主入口：优先用 trace_processor_shell（二进制 Perfetto proto），
    失败或为文本格式时降级到文本正则解析。
    """
    is_binary = _is_binary_perfetto(file_bytes)

    if is_binary and _TP_SHELL.exists():
        result = _parse_with_tp(file_bytes)
        if result is not None:
            return result

    # 降级：文本格式或 tp 失败
    return _parse_text_fallback(file_bytes)


def _uid_to_pkg_hint(lock_name: str) -> str:
    known = {
        "PowerManagerService": "android",
        "WifiSuspend": "android.wifi",
        "alarm": "android.alarm",
        "nfc": "android.nfc",
        "bluetooth": "android.bluetooth",
        "ril": "android.telephony",
        "RILJ": "android.telephony",
        "GnssNavigationMessageProvider": "android.location",
        "LocationManagerService": "android.location",
    }
    for key, pkg in known.items():
        if key.lower() in lock_name.lower():
            return pkg
    m = re.search(r'(com\.[a-z][a-z0-9.]+)', lock_name, re.I)
    return m.group(1) if m else ""
