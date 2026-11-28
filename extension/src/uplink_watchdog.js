// 上行冻结看门狗（第四道防线；11-26/11-28 断流 41h 根治面）。
//
// 背景（两次实锤同族死法）：MV3 SW 事件分发整体冻结——alarm 在响、storage
// 读写正常、退避门全开、手工 new WebSocket 能通，但模块内 connectGateway
// 永不执行（11-19 靠 CDP 热补丁救回、11-26/28 靠整浏览器重启救回）。已有
// 三道防线全不覆盖：
//   ① agent 周期 reload（页面 WS 死亡面）
//   ② wsWatchdog 页面静默 reload（页面↔MX 段）
//   ③ connecting 挂死自检 + openWatchdog（CONNECTING 黑洞面——但前提是
//      connectGateway 这段代码本身还在跑）
// 本模块看护「扩展↔vpush」段的事件分发活性：网关 WS 建立后（onopen 落账）
// 若长时间没有任何网关帧/状态翻转（断线必触发 onclose 账目，账目不动 =
// 分发已死），唯一自愈手段是 chrome.runtime.restart() 重启整个 SW——
// 模块作用域全部复位，下次 alarm 唤醒即重连。runtime.restart 有每 30s
// 一次的频率上限（平台口径），超限调用会抛错——由调用方 catch 静默，
// 下一 tick 重试即可（tick 30s 一响，restart 失败不会比断流更糟）。
//
// 纯逻辑（阈值判定）：Chrome API 接线在 sw.js——
//   - 网关 sock.onmessage / onopen / onclose / rawSend 成功都刷 lastBeat；
//   - keepalive tick（30s）判定「已落账在线但静默超阈值」→ 要求 restart。
// 状态写穿 chrome.storage.session（SW 被杀/重启后账目存活；重启清零 =
// 新 SW 天然重新握手，旧账目清空是正确语义）。

// 在线静默阈值（毫秒）：网关下行只有 ping（~1min 节奏）+ 上行 rawSend
// 成功也刷账，正常在线时账目不会静默超过 2 分钟；阈值放宽到 10-20 分钟
// （网关侧抖动/长 GC 留裕量），防误杀。
export const UPTIME_SILENCE_RANGE_MS = [10 * 60 * 1000, 20 * 60 * 1000];

const ONLINE_SINCE_FIELD = "mx_uplink_online_since";
const LAST_BEAT_FIELD = "mx_uplink_last_beat";
const THRESHOLD_FIELD = "mx_uplink_silence_threshold";

export function createUplinkWatchdog({ store, now = () => Date.now(), random = Math.random }) {
  // 账目操作串行化（ws_watchdog 同款惯用法）：读-改-写并发交错防护
  let chain = Promise.resolve();
  const serialized = (job) => {
    const p = chain.then(job);
    chain = p.catch(() => {});
    return p;
  };

  const sampleThreshold = () =>
    random() * (UPTIME_SILENCE_RANGE_MS[1] - UPTIME_SILENCE_RANGE_MS[0]) +
    UPTIME_SILENCE_RANGE_MS[0];

  return {
    /** 网关 onopen 落账：在线起点 + 静默阈值采样（每次上线重新随机）。 */
    noteOnline() {
      return serialized(async () => {
        const t = now();
        await store.set({
          [ONLINE_SINCE_FIELD]: t,
          [LAST_BEAT_FIELD]: t,
          [THRESHOLD_FIELD]: sampleThreshold(),
        });
      });
    },

    /** 心跳刷账：任何网关活动（下行帧/上行 rawSend 成功/onclose 断线）
     * 都刷 lastBeat。onclose 刷账后 offline 账目仍在——由 noteOnline 覆盖
     * （重连成功即全新账目），断线期间判定不会触发（online_since 还在但
     * lastBeat 持续刷新，静默判定永远不满足；重连成功 noteOnline 重置）。 */
    noteBeat() {
      return serialized(async () => {
        await store.set({ [LAST_BEAT_FIELD]: now() });
      });
    },

    /** 离线清账：onclose/连接失败时清掉在线账目——离线期间（重连中）
     * 冻结判定不适用（重连有自己的退避+快路径兜底）。 */
    noteOffline() {
      return serialized(() => store.set({ [ONLINE_SINCE_FIELD]: 0 }));
    },

    /** keepalive tick 判定：在线账目存在 且 静默超阈值 = SW 分发冻结，
     * 需要重启自愈。返回 {frozen, silenceMs, thresholdMs} 供日志。 */
    async check() {
      const got = await store.get([
        ONLINE_SINCE_FIELD, LAST_BEAT_FIELD, THRESHOLD_FIELD,
      ]);
      const since = got[ONLINE_SINCE_FIELD] || 0;
      if (!since) return { frozen: false, silenceMs: 0, thresholdMs: 0 };
      const lastBeat = got[LAST_BEAT_FIELD] || since;
      const threshold = got[THRESHOLD_FIELD] || UPTIME_SILENCE_RANGE_MS[0];
      const silenceMs = now() - lastBeat;
      return { frozen: silenceMs > threshold, silenceMs, thresholdMs: threshold };
    },

    /** 观测面（status 消息/排障）。 */
    async snapshot() {
      const got = await store.get([
        ONLINE_SINCE_FIELD, LAST_BEAT_FIELD, THRESHOLD_FIELD,
      ]);
      const since = got[ONLINE_SINCE_FIELD] || 0;
      return {
        online: Boolean(since),
        onlineSince: since,
        lastBeat: got[LAST_BEAT_FIELD] || 0,
        thresholdMs: got[THRESHOLD_FIELD] || 0,
      };
    },
  };
}
