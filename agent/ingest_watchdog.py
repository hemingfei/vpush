"""agent 侧采集停更看门狗（票 #25 防线②：进程外宿主重建兜底）。

2026-11-30 断流 5.7h 的根治面：SW 整进程冻结（11-19/11-26/11-30 三次实锤）
在 SW 内无自愈路径——所有监听器跑在同一冻结的事件循环里。唯一可靠的自愈
是**进程外重建**：agent（常驻、独立进程、30s tick 健康）每 5min 读一次
生产网关心跳端点（GET /api/mx-ingest/heartbeat，公开只读、无凭据），
seq 停更超阈值即杀本地采集宿主（9223 持有进程）——MXCollectorGuard
下一分钟 tick 自动重拉，冷启动即重连。

边界与防误杀（should_rebuild_host 的三道门，判定纯逻辑在
app.services.mx_silence——agent 与服务端共用同一套判定，红线：不重写）：
- 窗口关着不杀（没帧是正常态）；
- 找不到 9223 持有进程不杀（宿主可能已死，守护会拉，不归本模块）；
- 重建宽限期内不重复杀（冷启动+缓冲补传需要时间，连续杀打断恢复进程）。

杀宿主面（2026-12-02 裂脑教训，缺陷①修正）：9223 双栈监听可能同时存在
两个持有进程（agent branded IPv4 + 守护 PW 宿主 IPv6），只杀第一个会杀错
对象——collector_host_pids 返回全量，全部杀光让守护拉起唯一新宿主。

网络面：查心跳失败按「不知道」处理（不判定不杀）——服务器抖动/本机
断网误杀宿主毫无收益（杀错不影响采集：SW 冻结时宿主本来就僵死，
重建的代价只是几分钟页面重载，但连续误杀会打断健康会话）。
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from pathlib import Path

from app.services.mx_silence import (
    SILENCE_ALERT_SECONDS,
    should_rebuild_host,
)

logger = logging.getLogger(__name__)

# 心跳查询间隔（秒）：30s tick 每轮查太频（无增益），5min 足够及时
# （阈值 10min，两次查询间隔内必能发现）。MX_AGENT_HEARTBEAT_SECONDS 可调。
HEARTBEAT_QUERY_SECONDS = 300
# 重建宽限（秒）：杀宿主后守护重拉+冷启动+缓冲补传的时间窗，期间不重复杀
REBUILD_COOLDOWN_SECONDS = 240


def collector_host_pids(cdp_port: int) -> list[int]:
    """9223 端口**全部**持有进程的 PID（零依赖：netstat/proc 双平台）。

    2026-12-02 裂脑实锤修正（缺陷①）：双栈监听时 9223 可同时有 IPv4/IPv6
    两个 LISTENING 行、两个不同 PID（agent branded 抢 IPv4、守护 PW 宿主
    抢 [::1]）——只杀第一个会杀错对象，聋宿主一次杀不到。返回全量，
    调用方全部处理。

    找不到（端口空/解析失败）返回空表——调用方语义：无宿主可杀，让位给
    MXCollectorGuard 拉起（职责不越界：本模块只杀不拉）。
    """
    import subprocess
    import sys

    pids: list[int] = []
    if sys.platform == "win32":
        try:
            # text=True 在中文 Windows 会按 GBK 解码，netstat 输出含本地化
            # 表头时可能 UnicodeDecodeError——按字节读再 replace 解码兜底
            proc = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True,
                timeout=15, check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
            for line in out.splitlines():
                parts = line.split()
                # 形态：TCP  127.0.0.1:9223  0.0.0.0:0  LISTENING  <pid>
                #（netstat -p TCP 已含 IPv6 行，地址形态 [::]:9223 同样命中）
                if (len(parts) >= 5 and parts[3] == "LISTENING"
                        and parts[1].rsplit(":", 1)[-1] == str(cdp_port)):
                    pids.append(int(parts[4]))
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
        return sorted(set(pids))
    # POSIX：/proc/net/tcp + tcp6（st=0A 即 LISTEN，双栈都扫——裂脑教训）
    try:
        port_hex = f"{cdp_port:04X}"
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                for line in Path(path).read_text().splitlines()[1:]:
                    parts = line.split()
                    if (len(parts) >= 10 and parts[3] == "0A"
                            and parts[1].split(":")[1].upper() == port_hex):
                        pids.append(int(parts[9]))
            except OSError:
                continue
    except (ValueError, OSError):
        return []
    return sorted(set(pids))


def collector_host_pid(cdp_port: int) -> int | None:
    """首个 9223 持有进程 PID（兼容旧调用面；判定链路请用复数版）。"""
    pids = collector_host_pids(cdp_port)
    return pids[0] if pids else None


def kill_host(pid: int) -> bool:  # pragma: no cover - 平台分支真实环境覆盖
    """杀宿主进程（尽力而为，失败只记录——守护重拉才是闭环）。"""
    import signal
    import subprocess
    import sys

    try:
        if sys.platform == "win32":
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F", "/T"],
                capture_output=True, timeout=15, check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return r.returncode == 0
        import os

        os.kill(pid, signal.SIGKILL)
        return True
    except (OSError, subprocess.SubprocessError):
        logger.warning("杀采集宿主失败 pid=%s", pid, exc_info=True)
        return False


def fetch_heartbeat(base_url: str, timeout: float = 8.0) -> dict | None:
    """GET {base}/api/mx-ingest/heartbeat；任何网络错误返回 None（不判定）。

    base_url 形如 https://vpush.hegame.tech（无尾斜杠，MX_AGENT_INGEST_BASE）。
    """
    url = base_url.rstrip("/") + "/api/mx-ingest/heartbeat"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, urllib.error.URLError):
        logger.info("采集心跳查询失败（不判定）base=%s", base_url, exc_info=True)
    return None


class IngestWatchdog:
    """agent 30s tick 携带的采集停更看门狗（有状态：宽限账目）。

    判定纯逻辑全部在 app.services.mx_silence（服务端告警共用同一套口径，
    单测集中一处）；本类只管节奏（5min 查询）与动作（杀宿主）。
    """

    def __init__(self, *, cdp_port: int, base_url: str,
                 threshold_seconds: float = SILENCE_ALERT_SECONDS,
                 query_interval: float = HEARTBEAT_QUERY_SECONDS):
        self._cdp_port = cdp_port
        self._base_url = base_url
        self._threshold = threshold_seconds
        self._query_interval = query_interval
        self._last_query = 0.0
        self._rebuild_cooldown_until = 0.0
        self._last_silent_for_log: float | None = None

    def _query_due(self, now: float) -> bool:
        return now - self._last_query >= self._query_interval

    def tick(self, *, now: float, window_open: bool) -> bool:
        """30s tick 入口：到了查询节奏才查心跳；停更超阈值即杀宿主。

        返回 True = 本次 tick 执行了重建（调用方记 lifecycle 事件）。
        双栈裂脑（缺陷①）时 9223 可能同时有多个持有进程——全部杀光，
        守护下一分钟拉起唯一新宿主（杀一个留一个会让聋宿主存活）。
        """
        if not window_open:
            return False  # 窗口关着：无帧正常态，连查询都省
        if not self._query_due(now):
            return False
        self._last_query = now
        beat = fetch_heartbeat(self._base_url)
        if beat is None:
            return False  # 查询失败=不知道，不判定
        last_frame = beat.get("last_frame_at")
        if last_frame is None:
            return False  # 服务端从未收过帧：无基线不判定
        pids = collector_host_pids(self._cdp_port)
        if should_rebuild_host(
            now=now, last_seen_at=float(last_frame),
            threshold_seconds=self._threshold,
            window_open=window_open, host_pid=pids[0] if pids else None,
            rebuild_cooldown_until=self._rebuild_cooldown_until,
        ):
            assert pids  # should_rebuild_host 已保证
            logger.warning(
                "MX 采集停更 %.0fs 超阈值 %.0fs，杀宿主 pids=%s 由守护重拉重建",
                now - float(last_frame), self._threshold, pids,
            )
            # 全部执行（不用 any()——它第一个成功就短路，会漏杀双栈另一方）
            results = [kill_host(pid) for pid in pids]
            self._rebuild_cooldown_until = now + REBUILD_COOLDOWN_SECONDS
            self._last_query = now  # 宽限期后再查，避免立刻又看到停更
            return any(results)
        return False
