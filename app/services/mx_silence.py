"""MX 采集停更看门狗（票 #25 防线①②的判定核心，纯逻辑可单测）。

2026-11-30 断流 5.7h 的教训：SW 整进程冻结时**不产生任何断连事件**
（wsReady=false 后 .then 链死、alarm/storage 监听器全死——SW 内自愈
路线三次实锤死路）。唯一可靠的「采集活着」信号是服务端视角的帧到达：
`mx_ingest_seq` 表有新行写入。

两道防线共用本模块的判定：
- 服务器侧（scheduler 维护循环）：静默超阈值 → 系统通知告警；
- agent 侧（30s tick 携带）：静默超阈值 → 杀本地采集宿主由守护重拉
  （进程外重建是 SW 冻结唯一可靠自愈——SW 内兜底已证明无效）。

判定口径（防误报三条）：
- 静默时长 = now - 全局 MAX(seen_at)；
- 表空/查不到 = 不告警（未部署过采集的服务端静默是常态，不是事故）；
- 服务器时钟即基准（seen_at 是服务器写的，同源无时钟偏差）。

阈值：10 分钟。MX 平台消息有自然静默（盘中冷清时段 >10min 无帖正常），
但页面 WS 的心跳/业务帧混排下，健康采集的 seq 到达间隔实测 ≤3min；
10min 停更即非健康。MX_INGEST_SILENCE_ALERT_SECONDS 可调（0=禁用）。
"""
from __future__ import annotations

import os
import time

# 停更告警阈值（秒）：实测健康采集 seq 到达间隔 ≤3min，10min 即非健康
SILENCE_ALERT_SECONDS = 600


def _silence_alert_seconds_from_env(
    default: int = SILENCE_ALERT_SECONDS,
) -> int:
    """MX_INGEST_SILENCE_ALERT_SECONDS：缺省 600 / 合法值生效 / 0=禁用 /
    坏值回落默认（mx_gateway 同款解析口径）。"""
    raw = os.environ.get("MX_INGEST_SILENCE_ALERT_SECONDS", "").strip()
    if not raw:
        return default
    try:
        return max(int(float(raw)), 0)
    except ValueError:
        return default


def silence_seconds(now: float, last_seen_at: float | None) -> float | None:
    """静默时长：now - 最后帧到达时刻。

    last_seen_at 为 None（表空/未部署）返回 None——调用方语义：
    None=无基线不判定（不告警不重建），float=静默秒数（可判）。
    """
    if last_seen_at is None:
        return None
    return max(0.0, now - last_seen_at)


def silence_breached(
    *, now: float, last_seen_at: float | None,
    threshold_seconds: float = SILENCE_ALERT_SECONDS,
) -> bool:
    """停更是否超阈值：表空不判（None 不告警），静默 > 阈值即真。"""
    silent = silence_seconds(now, last_seen_at)
    if silent is None:
        return False
    return silent > threshold_seconds


def should_rebuild_host(
    *, now: float, last_seen_at: float | None,
    threshold_seconds: float = SILENCE_ALERT_SECONDS,
    window_open: bool, host_pid: int | None,
    rebuild_cooldown_until: float = 0.0,
) -> bool:
    """agent 侧「杀宿主重建」判定（比告警多两道防误杀）。

    - window_open=False：agent 窗口关着（夜间/未开窗），没帧是正常态，
      绝不杀（真断流等窗口开了再判）；
    - host_pid=None：本地没有采集宿主可杀（不归 agent 管），不动作；
    - rebuild_cooldown_until：上次重建时刻 + 宽限（重建后缓冲补传+冷启动
      需要时间，连续杀会打断恢复进程）；宽限期内不重复杀。
    """
    if not window_open or host_pid is None:
        return False
    if now < rebuild_cooldown_until:
        return False
    return silence_breached(
        now=now, last_seen_at=last_seen_at,
        threshold_seconds=threshold_seconds,
    )
