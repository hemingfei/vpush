"""CDPExecutor：行为器的浏览器执行器抽象（票 #17 交付物 ①）。

主路径（spec #14 Implementation Decisions）：connect-over-CDP 连「干净启动」
的专用 Chrome——独立 user-data-dir + 独立调试端口，**不带 --enable-automation**
（ADR-0001 否决纯 CDP agent 方案的理由正是 Playwright/ChromeDriver 的自动化
痕迹常驻；干净启动的 branded Chrome 对平台呈现的就是日常浏览器）。

切房点击用 CDP Input 域（Playwright click 即 CDP Input.dispatchMouseEvent，
isTrusted=true 已由 spike Phase A 实证）。浏览器先起进程、看门狗轮询调试
端口，再 connect_over_cdp 附着——启动协议复用 spike Phase B 先例
（spike_dual_debugger.py:281-316）。

seed 免登：登录 token 写 localStorage 五键 + reload + 等首页（
scripts/mx_room_switch_capture.py:88-100 抓包实测键集）。

宿主形态统一（2026-12-08，12-02 缺陷③第二次实锤后的裁定）：agent 侧开窗
与 MXCollectorGuard 共用同一宿主配方——Playwright CfT + --load-extension。
agent 开的浏览器**带采集扩展**（它同时是采集宿主，adopt 语义下两者本就
同一实例），守护探到 sw.js 目标即判 healthy，不再出现「agent branded 占
9223 → 守护判 foreign 让位 → 断流到看门狗杀宿主」的 14min 死锁窗口。
本模块只做「可单测的纯部分」（参数/URL/脚本构造）——真浏览器链路不进
CI（48h 挂机验收覆盖），异步运行时挂在 executor.runtime 之外按需导入，
避免纯逻辑测试背上 playwright 导入面。
"""
from __future__ import annotations

from pathlib import Path


def cdp_endpoint_url(port: int) -> str:
    """connect_over_cdp 的端点 URL（本机环回；spike 先例 http://127.0.0.1:<port>）。"""
    return f"http://127.0.0.1:{port}"


def default_host_chrome_exe() -> str:
    """宿主 Chrome 探测（agent/守护共用，mx_collector_guard._default_chrome_exe 同款）。

    Playwright CfT 优先——branded Chrome 137+ 已删 --load-extension，而统一
    宿主形态要求带采集扩展（守护 spawn 与 agent 开窗落在同一形态）。
    环境变量 MX_AGENT_CHROME_EXE 可覆盖（旧行为兼容；钉 branded 正式版会
    退回「agent 宿主无扩展」的裂脑形态，不推荐）。
    """
    import glob
    import os

    override = (os.environ.get("MX_AGENT_CHROME_EXE") or "").strip()
    if override:
        return override
    cands = sorted(glob.glob(os.path.expanduser(
        "~/AppData/Local/ms-playwright/chromium-*/chrome-win64/chrome.exe")),
        reverse=True)
    if cands:
        return cands[0]
    return "chrome"  # PATH 兜底（POSIX 形态；Windows 一般走前两者）


def chrome_launch_args(
    *,
    exe: str,
    user_data_dir: Path,
    cdp_port: int,
    origin: str,
    extension_dir: Path | None = None,
) -> list[str]:
    """干净启动参数：专用 profile + CDP 端口 + MX 首页，零自动化痕迹。

    extension_dir 非空时追加 --load-extension（宿主形态统一：agent 开窗
    即采集宿主，与 MXCollectorGuard.spawn_collector 配方一致——launcher
    形态对平台仍是普通桌面 Chrome，无自动化痕迹，扩展是产品自己的）。

    红线（锁在 tests/test_agent_executor.py）：不加 --enable-automation、
    --headless、--remote-allow-origins、--disable-blink-features=AutomationControlled
    ——这些正是「云端伪装成浏览器」时代被风控盯上的指纹（ADR-0001）。
    """
    args = [
        exe,
        f"--user-data-dir={user_data_dir}",
        f"--remote-debugging-port={cdp_port}",
        "--no-first-run",
        "--no-default-browser-check",
        # 全屏启动：站点在 CSS 宽 <~1100px 时隐藏房间列表且恢复尺寸后
        # 不自动回来（2026-11-15 实测粘滞态），小窗口直接废掉切房
        "--start-maximized",
        origin,
    ]
    if extension_dir is not None:
        args.insert(-1, f"--load-extension={extension_dir}")
    return args


def seed_storage_script() -> str:
    """profile seed 免登的 page.evaluate 脚本（可单测的字符串构造）。

    键集来自 scripts/mx_room_switch_capture.py:88-100 抓包实测——官方
    「关窗重开自动登录」读取的 localStorage 最小集；写完由调用方 reload
    并等待首页（"text=直播间"）。
    """
    return """([token, user]) => {
      localStorage.setItem('mx_web_token', JSON.stringify(token));
      localStorage.setItem('mx_web_hosturl', JSON.stringify('/business-api/5'));
      localStorage.setItem('mx_web_raw_hosturl', JSON.stringify('/5'));
      localStorage.setItem('mx_web_login_account', JSON.stringify({ user }));
      localStorage.setItem('mx_web_dark_mode', 'false');
    }"""


def probe_storage_script() -> str:
    """会话中段失效检测的只读探针脚本（S6；与 seed 键集互为镜像）。

    判定「官方自动登录会认账」的最小条件：mx_web_token 键存在且非空串
    （seed 写入的是 JSON.stringify(token)，页面读出解析出 token 才算
    已登录；键被平台侧登出清除 → False）。返回布尔——presence-only，
    绝不把 token 值带回（凭据红线：探针结果不携带凭据）。
    """
    return """() => {
      const raw = localStorage.getItem('mx_web_token');
      if (!raw) return false;
      try { return Boolean(JSON.parse(raw)); } catch { return Boolean(raw); }
    }"""


def wait_cdp_port_open(*, port: int, timeout_seconds: float,
                       sleep, connect, process_poll,
                       host: str = "127.0.0.1") -> bool:
    """启动看门狗：轮询调试端口直至监听（spike_dual_debugger.py:294-316 先例）。

    参数全部注入（sleep/connect/poll），可纯单测/复现脚本复用：
    - sleep(seconds)；connect(port) → 成功返回、失败抛 OSError 的回调；
    - process_poll() → 浏览器进程退出码（None=存活）。
    进程退出先探端口再判死（2026-11-15 事故二次修复）：「转发 URL 给既有
    实例后退出」时新进程会退，但端口上仍有活的既有 Chrome——先 connect
    成功就按「可用」返回；探不到端口才按「启动即退」判失败。
    """
    deadline = timeout_seconds
    waited = 0.0
    while waited < deadline:
        sleep(0.5)
        waited += 0.5
        try:
            connect(port)
            return True
        except OSError:
            pass
        if process_poll() is not None:
            return False  # 端口也探不到 + 进程已退：启动即退
    return False


class CDPExecutor:
    """一个账号一个执行器实例：进程 + connect_over_cdp 会话 + 页面动作。

    真浏览器链路（launch/watchdog/connect/seed/click）不进 CI——本类的
    异步方法按需导入 playwright（agent 运行时才引入，纯逻辑测试不触发）。
    """

    # 真点击选择器先例（scripts/mx_room_switch_capture.py:126-143 open_room）：
    # 点房间条目内部的 <strong>（房间名文本），避开列表中部的 AI 按钮；
    # 无 strong 回落点条目左上头像区
    ROOM_STRONG_SELECTOR = "strong"
    FALLBACK_CLICK_OFFSET = {"x": 40, "y": 20}

    def __init__(self, *, exe: str, user_data_dir: Path, cdp_port: int, origin: str,
                 extension_dir: Path | None = None):
        self.exe = exe
        self.user_data_dir = Path(user_data_dir)
        self.cdp_port = cdp_port
        self.origin = origin.rstrip("/")
        self.extension_dir = Path(extension_dir) if extension_dir else None

    # ---- 纯构造面（可单测） ----

    def launch_args(self) -> list[str]:
        return chrome_launch_args(
            exe=self.exe,
            user_data_dir=self.user_data_dir,
            cdp_port=self.cdp_port,
            origin=self.origin,
            extension_dir=self.extension_dir,
        )

    def endpoint_url(self) -> str:
        return cdp_endpoint_url(self.cdp_port)
