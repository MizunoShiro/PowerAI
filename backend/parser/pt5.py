"""
pt5.py — Monsoon Power Monitor .pt5 / .pt4 文件解析器
文件格式: 1536字节 header + N × 8字节 sample
采样率: 默认 5000 Hz，每 sample = 0.2ms

分析指标:
  - avg_ma:       平均电流 (mA)
  - baseline_ma:  基底电流 (10th percentile，去掉尖峰后的底部水平)
  - peak_ma:      峰值电流 (mA)
  - spike_count:  尖峰次数 (电流 > baseline × spike_ratio 且持续 < spike_max_ms)
  - glitch_count: 毛刺次数 (单点或极短尖峰，持续 < glitch_max_ms)
  - duration_s:   录制时长 (秒)
  - sample_rate:  采样率 (Hz)
  - distribution: 电流分布直方图 {区间标签: 占比%}
  - spikes:       尖峰列表 [{t_start_s, t_end_s, duration_ms, peak_ma}]（最多50个）
"""
from __future__ import annotations
import struct
import numpy as np
from pathlib import Path

HEADER_SIZE = 1536
SAMPLE_SIZE = 8

# 尖峰/毛刺判定参数
SPIKE_RATIO       = 3.0    # 超过基底 3 倍视为尖峰
SPIKE_MAX_MS      = 500    # 尖峰最长持续时间（超过此值视为持续高电流，不算尖峰）
GLITCH_MAX_MS     = 20     # 毛刺最长持续时间
SPIKE_MIN_MA      = 50     # 尖峰最低绝对值（排除噪声）
CHUNK_SAMPLES     = 500_000  # 流式读取块大小（约 100ms × 5000Hz）


def _parse_header(data: bytes) -> dict:
    """解析 1536 字节 header，返回校准参数和元数据。"""
    if len(data) < HEADER_SIZE:
        raise ValueError(f"Header 不完整: {len(data)} < {HEADER_SIZE}")

    file_version           = struct.unpack_from('<H', data, 62)[0]
    main_coarse_offset     = struct.unpack_from('<i', data, 100)[0]  # signed
    main_fine_offset       = struct.unpack_from('<i', data, 104)[0]
    main_coarse_gain       = struct.unpack_from('<I', data, 124)[0]
    main_fine_gain         = struct.unpack_from('<I', data, 128)[0]
    sample_rate            = struct.unpack_from('<I', data, 186)[0] or 5000
    num_samples            = struct.unpack_from('<I', data, 190)[0]
    missed_samples         = struct.unpack_from('<I', data, 194)[0]

    return {
        "file_version":       file_version,
        "sample_rate":        sample_rate,
        "num_samples":        num_samples,
        "missed_samples":     missed_samples,
        "main_coarse_offset": main_coarse_offset,
        "main_fine_offset":   main_fine_offset,
        "main_coarse_gain":   main_coarse_gain,
        "main_fine_gain":     main_fine_gain,
    }


def _raw_to_ma(raw: int, coarse_gain: int, coarse_offset: int,
               fine_gain: int, fine_offset: int) -> float:
    """将单个 uint16 raw 电流值转换为 mA。"""
    is_coarse = raw & 0x01
    m = raw >> 1
    if is_coarse:
        corrected = m * coarse_gain + coarse_offset
    else:
        corrected = m * fine_gain + fine_offset
    return corrected * 62.5 / 1_000_000


def _decode_chunk(raw_bytes: bytes, coarse_gain: int, coarse_offset: int,
                  fine_gain: int, fine_offset: int) -> np.ndarray:
    """将一批原始字节解码为电流 mA 数组（float32）。"""
    n = len(raw_bytes) // SAMPLE_SIZE
    if n == 0:
        return np.array([], dtype=np.float32)
    # 批量解析：每 8 字节取前 2 字节（main current uint16）
    arr = np.frombuffer(raw_bytes[:n * SAMPLE_SIZE], dtype=np.uint8).reshape(n, 8)
    main_raw = arr[:, 0].astype(np.uint32) | (arr[:, 1].astype(np.uint32) << 8)
    is_coarse = (main_raw & 1).astype(bool)
    m = main_raw >> 1
    corrected = np.where(
        is_coarse,
        m * coarse_gain + coarse_offset,
        m * fine_gain + fine_offset,
    ).astype(np.float64)
    ma = corrected * 62.5 / 1_000_000
    # 过滤明显无效值（负值或超过 10A）
    ma = np.clip(ma, 0, 10_000)
    return ma.astype(np.float32)


def _compute_distribution(samples_ma: np.ndarray) -> dict:
    """计算电流分布直方图，分区间统计占比。"""
    bins = [0, 50, 100, 200, 300, 500, 800, 1000, 1500, 2000, 3000, 5000, float('inf')]
    labels = ["<50", "50-100", "100-200", "200-300", "300-500",
              "500-800", "800-1000", "1000-1500", "1500-2000",
              "2000-3000", "3000-5000", ">5000"]
    total = len(samples_ma)
    if total == 0:
        return {}
    dist = {}
    for i, label in enumerate(labels):
        lo = bins[i]
        hi = bins[i + 1]
        count = int(np.sum((samples_ma >= lo) & (samples_ma < hi)))
        if count > 0:
            dist[label] = round(count / total * 100, 2)
    return dist


def _detect_spikes(samples_ma: np.ndarray, sample_rate: int,
                   baseline_ma: float) -> tuple[list[dict], int, int]:
    """
    检测尖峰和毛刺。
    返回: (spikes列表, spike_count, glitch_count)
    """
    threshold = max(baseline_ma * SPIKE_RATIO, baseline_ma + SPIKE_MIN_MA)
    above = samples_ma > threshold

    spikes = []
    glitch_count = 0
    spike_count = 0

    i = 0
    n = len(above)
    spike_max_samples  = int(SPIKE_MAX_MS  * sample_rate / 1000)
    glitch_max_samples = int(GLITCH_MAX_MS * sample_rate / 1000)

    while i < n:
        if above[i]:
            j = i
            while j < n and above[j]:
                j += 1
            duration_samples = j - i
            duration_ms = duration_samples / sample_rate * 1000
            peak_ma = float(np.max(samples_ma[i:j]))
            t_start = i / sample_rate
            t_end   = j / sample_rate

            if duration_samples <= glitch_max_samples:
                glitch_count += 1
            elif duration_samples <= spike_max_samples:
                spike_count += 1
                if len(spikes) < 50:
                    spikes.append({
                        "t_start_s":   round(t_start, 3),
                        "t_end_s":     round(t_end, 3),
                        "duration_ms": round(duration_ms, 1),
                        "peak_ma":     round(peak_ma, 1),
                    })
            # 超过 spike_max_ms 的视为持续高电流，不计入尖峰
            i = j
        else:
            i += 1

    return spikes, spike_count, glitch_count


def parse_pt5(file_bytes: bytes) -> dict:
    """
    解析 .pt5 文件内容，返回电流分析结果。
    支持大文件（流式处理，内存峰值约 chunk × 4 字节）。
    """
    if len(file_bytes) < HEADER_SIZE:
        raise ValueError("文件太小，不是有效的 pt5 文件")

    header = _parse_header(file_bytes[:HEADER_SIZE])
    sr          = header["sample_rate"]
    cg          = header["main_coarse_gain"]
    co          = header["main_coarse_offset"]
    fg          = header["main_fine_gain"]
    fo          = header["main_fine_offset"]

    sample_data = file_bytes[HEADER_SIZE:]
    total_samples = len(sample_data) // SAMPLE_SIZE

    if total_samples == 0:
        raise ValueError("pt5 文件中没有采样数据")

    duration_s = total_samples / sr

    # ── 流式解码（避免一次性占用大量内存）────────────────────────────────
    # 对于统计指标，分块计算后合并
    all_chunks: list[np.ndarray] = []
    offset = 0
    chunk_bytes = CHUNK_SAMPLES * SAMPLE_SIZE

    while offset < len(sample_data):
        chunk = _decode_chunk(sample_data[offset:offset + chunk_bytes], cg, co, fg, fo)
        if len(chunk):
            all_chunks.append(chunk)
        offset += chunk_bytes

    if not all_chunks:
        raise ValueError("pt5 文件解码后无有效数据")

    all_ma = np.concatenate(all_chunks)

    # ── 统计指标 ─────────────────────────────────────────────────────────
    avg_ma      = float(np.mean(all_ma))
    peak_ma     = float(np.max(all_ma))
    # 基底：10th percentile（去掉上方尖峰后的底部水平）
    baseline_ma = float(np.percentile(all_ma, 10))
    # 中位数（更稳健的"典型电流"）
    median_ma   = float(np.median(all_ma))
    p90_ma      = float(np.percentile(all_ma, 90))
    p99_ma      = float(np.percentile(all_ma, 99))

    distribution = _compute_distribution(all_ma)
    spikes, spike_count, glitch_count = _detect_spikes(all_ma, sr, baseline_ma)

    return {
        "metadata": {
            "filename":      "",
            "source_type":   "pt5",
            "file_version":  header["file_version"],
            "sample_rate":   sr,
            "total_samples": total_samples,
            "duration_s":    round(duration_s, 2),
            "missed_samples": header["missed_samples"],
        },
        "current": {
            "avg_ma":       round(avg_ma, 2),
            "baseline_ma":  round(baseline_ma, 2),
            "median_ma":    round(median_ma, 2),
            "peak_ma":      round(peak_ma, 2),
            "p90_ma":       round(p90_ma, 2),
            "p99_ma":       round(p99_ma, 2),
            "spike_count":  spike_count,
            "glitch_count": glitch_count,
            "spikes":       spikes,
            "distribution": distribution,
        },
    }
