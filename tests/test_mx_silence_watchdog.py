"""采集停更看门狗测试（票 #25 防线①②的判定/节奏/防误杀）。

判定纯逻辑（mx_silence）是服务端告警与 agent 看门狗共用的单一口径，
测试集中此处；watchdog 类只测节奏与防误杀门（网络/杀进程注入）。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from app.services.mx_silence import (
    SILENCE_ALERT_SECONDS,
    _silence_alert_seconds_from_env,
    should_rebuild_host,
    silence_breached,
    silence_seconds,
)


# ---- 判定纯逻辑 ----


def test_silence_seconds_none_baseline():
    """表空（last_seen_at=None）= 无基线：返回 None，不判定不告警。"""
    assert silence_seconds(now=1000.0, last_seen_at=None) is None
    assert not silence_breached(now=1000.0, last_seen_at=None)


def test_silence_breached_threshold():
    """静默 > 阈值即真；等于阈值不算（严格大于，避免边界抖动误报）。"""
    now = 1_000_000.0
    assert silence_breached(now=now, last_seen_at=now - 601,
                            threshold_seconds=600)
    assert not silence_breached(now=now, last_seen_at=now - 599,
                                threshold_seconds=600)
    assert not silence_breached(now=now, last_seen_at=now - 600,
                                threshold_seconds=600)


def test_silence_never_negative():
    """时钟回拨（last_seen_at > now）按 0 静默处理，不产生负值怪相。"""
    assert silence_seconds(now=100.0, last_seen_at=200.0) == 0.0
    assert not silence_breached(now=100.0, last_seen_at=200.0)


def test_silence_env_parsing(monkeypatch):
    """MX_INGEST_SILENCE_ALERT_SECONDS：缺省 600 / 0=禁用 / 坏值回落。"""
    monkeypatch.delenv("MX_INGEST_SILENCE_ALERT_SECONDS", raising=False)
    assert _silence_alert_seconds_from_env() == SILENCE_ALERT_SECONDS == 600
    monkeypatch.setenv("MX_INGEST_SILENCE_ALERT_SECONDS", "900")
    assert _silence_alert_seconds_from_env() == 900
    monkeypatch.setenv("MX_INGEST_SILENCE_ALERT_SECONDS", "0")
    assert _silence_alert_seconds_from_env() == 0
    monkeypatch.setenv("MX_INGEST_SILENCE_ALERT_SECONDS", "不合法")
    assert _silence_alert_seconds_from_env() == SILENCE_ALERT_SECONDS


# ---- agent 侧防误杀三道门 ----


NOW = 1_000_000.0
STALE = NOW - 700  # 已停更 700s > 600s 阈值


def test_rebuild_requires_window_open():
    """窗口关着：没帧是正常态，绝不杀（哪怕停更超阈值）。"""
    assert not should_rebuild_host(
        now=NOW, last_seen_at=STALE, window_open=False, host_pid=123,
        rebuild_cooldown_until=0.0,
    )


def test_rebuild_requires_host_pid():
    """无宿主可杀（None）：不动作，让位守护拉起。"""
    assert not should_rebuild_host(
        now=NOW, last_seen_at=STALE, window_open=True, host_pid=None,
        rebuild_cooldown_until=0.0,
    )


def test_rebuild_cooldown_blocks_repeat():
    """宽限期内不重复杀（冷启动+补传需要时间，连续杀打断恢复）。"""
    assert not should_rebuild_host(
        now=NOW, last_seen_at=STALE, window_open=True, host_pid=123,
        rebuild_cooldown_until=NOW + 60,  # 宽限还有 60s
    )
    # 宽限过后恢复判定
    assert should_rebuild_host(
        now=NOW + 61, last_seen_at=STALE - 60, window_open=True, host_pid=123,
        rebuild_cooldown_until=NOW + 60,
    )


def test_rebuild_fires_when_all_gates_open():
    """窗口开+有宿主+出宽限+停更超阈值 → 判定成立。"""
    assert should_rebuild_host(
        now=NOW, last_seen_at=STALE, window_open=True, host_pid=123,
        rebuild_cooldown_until=0.0,
    )


# ---- watchdog 节奏与动作（网络/杀进程注入） ----


class _FakeWatchdog:
    """agent.ingest_watchdog.IngestWatchdog 的注入替身版：网络与杀进程可断言。"""

    def __init__(self, *, heartbeat, pid, threshold=600.0,
                 query_interval=300.0):
        from agent.ingest_watchdog import IngestWatchdog

        self._real = IngestWatchdog(
            cdp_port=9223, base_url="https://example.test",
            threshold_seconds=threshold, query_interval=query_interval,
        )
        self.heartbeat = heartbeat  # dict | None（None=网络失败）
        self.pid = pid
        self.killed: list[int] = []
        self.queries = 0

    def tick(self, *, now: float, window_open: bool) -> bool:
        # 覆盖网络与杀进程两个真实实现，其余逻辑走真身
        orig_fetch = _fetch_ref[0]
        orig_pid = _pid_ref[0]
        orig_kill = _kill_ref[0]
        _fetch_ref[0] = lambda base, timeout=8.0: self.heartbeat
        _pid_ref[0] = lambda port: self.pid
        _kill_ref[0] = lambda p: (self.killed.append(p), True)[1]
        try:
            return self._real.tick(now=now, window_open=window_open)
        finally:
            _fetch_ref[0], _pid_ref[0], _kill_ref[0] = orig_fetch, orig_pid, orig_kill


# monkeypatch 目标（模块级函数引用）
_fetch_ref = [None]
_pid_ref = [None]
_kill_ref = [None]


@pytest.fixture()
def patched_watchdog(monkeypatch):
    """把 watchdog 模块的网络/枚举/杀进程函数替换成可断言的记录器。"""
    import agent.ingest_watchdog as iw

    fetch_log, pid_log, kill_log = [], [], []
    monkeypatch.setattr(iw, "fetch_heartbeat",
                        lambda base, timeout=8.0: (fetch_log.append(base), _hb[0])[1])
    monkeypatch.setattr(iw, "collector_host_pid",
                        lambda port: (pid_log.append(port), _pid[0])[1])
    monkeypatch.setattr(iw, "kill_host",
                        lambda p: (kill_log.append(p), True)[1])
    box = {"hb": None, "pid": None, "fetch": fetch_log, "kill": kill_log,
           "pid_calls": pid_log}
    yield box
    _hb[0] = None
    _pid[0] = None


_hb: list = [None]
_pid: list = [None]


def test_watchdog_no_action_when_window_closed(patched_watchdog):
    """窗口关着：一次 tick 连查询都不发（省流量），零动作。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    assert wd.tick(now=1000.0, window_open=False) is False
    assert patched_watchdog["fetch"] == []


def test_watchdog_query_interval_gating(patched_watchdog):
    """查询节奏：5min 间隔内的重复 tick 不重复查询。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test",
                        query_interval=300.0)
    now = 1_000_000.0
    _hb[0] = {"last_frame_at": now - 60, "server_now": now}  # 帧新鲜，不触发杀
    _pid[0] = 777
    assert wd.tick(now=now, window_open=True) is False
    assert len(patched_watchdog["fetch"]) == 1
    # 100s 后的 tick：不到查询节奏，不查
    _hb[0] = {"last_frame_at": now - 160, "server_now": now + 100}
    assert wd.tick(now=now + 100, window_open=True) is False
    assert len(patched_watchdog["fetch"]) == 1
    # 300s 后：再查（帧仍新鲜）
    _hb[0] = {"last_frame_at": now + 300 - 60, "server_now": now + 300}
    assert wd.tick(now=now + 300, window_open=True) is False
    assert len(patched_watchdog["fetch"]) == 2


def test_watchdog_kills_on_silence_breach(patched_watchdog):
    """停更超阈值+窗口开+有宿主 → 杀宿主返回 True。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    now = 1_000_000.0
    _hb[0] = {"last_frame_at": now - 700, "server_now": now}  # 停更 700s
    _pid[0] = 4242
    assert wd.tick(now=now, window_open=True) is True
    assert patched_watchdog["kill"] == [4242]


def test_watchdog_cooldown_prevents_second_kill(patched_watchdog):
    """宽限期内即使停更依旧也不重复杀（240s 冷启动窗）。"""
    from agent.ingest_watchdog import REBUILD_COOLDOWN_SECONDS, IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    now = 1_000_000.0
    _hb[0] = {"last_frame_at": now - 700, "server_now": now}
    _pid[0] = 4242
    assert wd.tick(now=now, window_open=True) is True
    # 查询间隔后（300s > 冷却 240s）再查：帧仍停更（心跳没变）但冷却已过，
    # 会再杀——本用例验证冷却期内（比如立即第二次调用拿到新账目）
    wd2 = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    wd2._rebuild_cooldown_until = now + 100  # 手动布冷却
    assert wd2.tick(now=now, window_open=True) is False
    assert patched_watchdog["kill"] == [4242]  # 仍是第一次的记录


def test_watchdog_no_kill_on_fresh_frames(patched_watchdog):
    """帧新鲜（<10min）：零动作。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    now = 1_000_000.0
    _hb[0] = {"last_frame_at": now - 60, "server_now": now}
    _pid[0] = 4242
    assert wd.tick(now=now, window_open=True) is False
    assert patched_watchdog["kill"] == []


def test_watchdog_no_kill_on_network_failure(patched_watchdog):
    """心跳查询失败（None）：不判定不杀——误杀健康会话毫无收益。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    now = 1_000_000.0
    _hb[0] = None
    _pid[0] = 4242
    assert wd.tick(now=now, window_open=True) is False
    assert patched_watchdog["kill"] == []


def test_watchdog_no_kill_without_baseline(patched_watchdog):
    """服务端从未收过帧（last_frame_at=None）：无基线不判定。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    now = 1_000_000.0
    _hb[0] = {"last_frame_at": None, "server_now": now}
    _pid[0] = 4242
    assert wd.tick(now=now, window_open=True) is False
    assert patched_watchdog["kill"] == []


def test_watchdog_no_kill_without_host(patched_watchdog):
    """9223 无宿主（None）：不动作，让位守护拉起。"""
    from agent.ingest_watchdog import IngestWatchdog

    wd = IngestWatchdog(cdp_port=9223, base_url="https://example.test")
    now = 1_000_000.0
    _hb[0] = {"last_frame_at": now - 700, "server_now": now}
    _pid[0] = None
    assert wd.tick(now=now, window_open=True) is False
    assert patched_watchdog["kill"] == []


# ---- 心跳端点（防线②的数据源，集成面） ----


def test_heartbeat_endpoint_shape():
    """/api/mx-ingest/heartbeat 公开可读：last_frame_at + server_now，无敏感面。"""
    from tests.test_mx_gateway import make_gateway, start_server

    async def scenario():
        app, db, _ = make_gateway()
        port, stop = start_server(app)
        try:
            import urllib.request

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/mx-ingest/heartbeat", timeout=5
            ) as resp:
                data = json.loads(resp.read().decode())
            assert set(data.keys()) == {"last_frame_at", "server_now"}
            assert data["last_frame_at"] is None  # 空库无基线
            assert abs(data["server_now"] - time.time()) < 30
            # 写一条帧账目后端点应反映
            import time as _t

            db.seen_mx_ingest_seq("acc", 1)
            now2 = _t.time()
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/mx-ingest/heartbeat", timeout=5
            ) as resp:
                data = json.loads(resp.read().decode())
            assert data["last_frame_at"] is not None
            assert abs(data["last_frame_at"] - now2) < 60
        finally:
            stop()

    asyncio.run(asyncio.wait_for(scenario(), timeout=20))
