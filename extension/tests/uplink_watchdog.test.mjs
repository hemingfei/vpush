// 上行冻结看门狗测试（第四道防线；11-26/11-28 断流 41h 根治面）。
// 语义契约：网关 onopen 落在线账目 + 阈值采样（10-20min 随机）；任何网关
// 活动（下行帧/上行 rawSend/onclose）刷心跳；onclose 清在线账目（重连期
// 不判冻结）；keepalive tick 判定「在线但静默超阈值」= SW 分发冻结需重启。
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  createUplinkWatchdog,
  UPTIME_SILENCE_RANGE_MS,
} from "../src/uplink_watchdog.js";

function fakeStore() {
  const mem = new Map();
  return {
    async get(keys) {
      const out = {};
      for (const k of keys) if (mem.has(k)) out[k] = mem.get(k);
      return out;
    },
    async set(obj) {
      for (const [k, v] of Object.entries(obj)) mem.set(k, v);
    },
    dump() {
      return Object.fromEntries(mem.entries());
    },
  };
}

const [LO, HI] = UPTIME_SILENCE_RANGE_MS;

test("阈值区间常量 = 10-20 分钟（网关 ping ~1min 节奏留裕量）", () => {
  assert.equal(LO, 10 * 60 * 1000);
  assert.equal(HI, 20 * 60 * 1000);
});

test("无在线账目（从未连上/已离线清账）永不触发", async () => {
  let t = 1000000;
  const store = fakeStore();
  const wd = createUplinkWatchdog({ store, now: () => t, random: () => 0.5 });
  assert.equal((await wd.check()).frozen, false, "无账目不触发");
  await wd.noteOnline();
  await wd.noteOffline();
  t += HI + 60 * 1000; // 离线后时间随便流
  assert.equal((await wd.check()).frozen, false, "离线清账后不触发");
});

test("在线且心跳活跃（下行 ping/rawSend）永不触发", async () => {
  let t = 1000000;
  const store = fakeStore();
  const wd = createUplinkWatchdog({ store, now: () => t, random: () => 0.5 });
  await wd.noteOnline();
  for (let i = 0; i < 30; i++) {
    t += 60 * 1000; // 每分钟一个心跳（网关 ping 节奏）
    await wd.noteBeat();
    assert.equal((await wd.check()).frozen, false, `第 ${i + 1} 分钟心跳后不触发`);
  }
});

test("在线但心跳冻结超采样阈值触发；noteBeat 新心跳解除", async () => {
  let t = 1000000;
  const store = fakeStore();
  const wd = createUplinkWatchdog({ store, now: () => t, random: () => 0.5 });
  await wd.noteOnline(); // 阈值采样 random=0.5 → 区间中点 15min
  t += 11 * 60 * 1000; // 11min：未超 15min
  assert.equal((await wd.check()).frozen, false, "11min < 采样阈值 15min 不触发");
  await wd.noteBeat(); // 心跳来了：账目刷新
  t += 10 * 60 * 1000; // 心跳后 10min：又未超
  assert.equal((await wd.check()).frozen, false, "新心跳重置静默后不触发");
  t += 6 * 60 * 1000; // 心跳后 16min：超 15min
  const verdict = await wd.check();
  assert.equal(verdict.frozen, true, "静默 16min 超采样阈值触发");
  assert.ok(verdict.silenceMs > verdict.thresholdMs, "静默量报告一致");
});

test("静默超采样阈值（非区间下界）才触发——random=0.5 时为 15min", async () => {
  let t = 1000000;
  const store = fakeStore();
  const wd = createUplinkWatchdog({ store, now: () => t, random: () => 0.5 });
  await wd.noteOnline(); // 阈值 = 中点 15min
  t += 11 * 60 * 1000;
  assert.equal((await wd.check()).frozen, false, "11min < 15min 不触发");
  t += 5 * 60 * 1000; // 16min
  const verdict = await wd.check();
  assert.equal(verdict.frozen, true, "16min > 15min 触发");
  assert.equal(Math.round(verdict.thresholdMs / 60000), 15, "阈值为采样中点");
  assert.ok(verdict.silenceMs > verdict.thresholdMs, "静默量报告一致");
});

test("阈值随机采样覆盖区间两端（random=0 与 random=1）", async () => {
  let t = 1000000;
  const loStore = fakeStore();
  const loWd = createUplinkWatchdog({ store: loStore, now: () => t, random: () => 0 });
  await loWd.noteOnline();
  t += LO + 1000;
  assert.equal((await loWd.check()).frozen, true, "下界采样：超下界即触发");

  const hiStore = fakeStore();
  const hiWd = createUplinkWatchdog({ store: hiStore, now: () => t, random: () => 1 });
  await hiWd.noteOnline();
  t += LO + 1000; // 同样的静默时长
  assert.equal((await hiWd.check()).frozen, false, "上界采样：同静默不触发");
  t += HI;
  assert.equal((await hiWd.check()).frozen, true, "超上界后触发");
});

test("重连成功 noteOnline 重置账目：旧静默不再累计", async () => {
  let t = 1000000;
  const store = fakeStore();
  const wd = createUplinkWatchdog({ store, now: () => t, random: () => 0.5 });
  await wd.noteOnline();
  t += 14 * 60 * 1000; // 接近阈值但重连先到
  await wd.noteOffline();
  await wd.noteOnline(); // 全新账目
  t += 10 * 60 * 1000; // 新账目下 10min < 15min
  assert.equal((await wd.check()).frozen, false, "重连重置后旧静默不累计");
  t += 6 * 60 * 1000; // 16min 超阈值
  assert.equal((await wd.check()).frozen, true, "新账目静默超阈值仍会触发");
});

test("snapshot 观测面字段完整", async () => {
  let t = 1000000;
  const store = fakeStore();
  const wd = createUplinkWatchdog({ store, now: () => t, random: () => 0.25 });
  let snap = await wd.snapshot();
  assert.equal(snap.online, false, "未上线 online=false");
  await wd.noteOnline();
  t += 5000;
  await wd.noteBeat();
  snap = await wd.snapshot();
  assert.equal(snap.online, true);
  assert.equal(snap.onlineSince, 1000000);
  assert.equal(snap.lastBeat, 1005000);
  assert.equal(snap.thresholdMs, LO + 0.25 * (HI - LO));
});
