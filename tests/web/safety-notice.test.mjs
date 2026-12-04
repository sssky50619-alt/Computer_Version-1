import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { setImmediate as tick } from "node:timers/promises";
import test from "node:test";
import { createLivePanel } from "../../web/avatar-preview/live-panel.mjs";
import { mount } from "../../web/avatar-preview/live-session.mjs";
import { createConnection } from "../../web/avatar-preview/connection.mjs";

function browserNodes(t) {
  const nodes = new Map();
  function node(selector) {
    if (!nodes.has(selector)) {
      const element = new EventTarget();
      Object.assign(element, {
        textContent: "", dataset: {}, value: "", children: [],
        querySelector: node, replaceChildren(...items) { this.children = items; },
        append(...items) { this.children.push(...items); },
      });
      nodes.set(selector, element);
    }
    return nodes.get(selector);
  }
  const saved = globalThis.document;
  globalThis.document = { querySelector: node };
  t.after(() => { globalThis.document = saved; });
  return node;
}

const info = { v: 1, session_id: "s", ws_path: "/ws/session", scene_id: "default",
  features: { asr: false, tts: false } };
const line = "如果有人正面临危险，请立即联系当地紧急服务。";
const finalText = "可以联系当地紧急服务。";

function checkNotices(node, deliver, disconnect, ordinaryTurn) {
  const banner = node("#safety-notice");
  const support = node("#safety-support");
  const notice = (input_id, active, phase, text = phase === "final" ? finalText : line) => deliver({
    v: 1, type: "safety.notice", session_id: "s", input_id, active, phase, text,
  });
  notice("one", true);
  assert.equal(banner.textContent, line);
  notice("two", true);
  notice("one", false);
  assert.equal(banner.textContent, line);
  notice("two", false);
  assert.equal(banner.textContent, "");
  notice("three", true);
  notice("three", true, "final");
  assert.equal(banner.textContent, "");
  assert.equal(support.textContent, finalText);
  assert.equal(support.hidden, false);
  notice("three", false, "early");
  notice("four", true, "early");
  notice("wrong", false, "final");
  notice("blank", true, "final", "  ");
  notice("three", false, "invalid");
  ordinaryTurn();
  assert.equal(support.textContent, finalText);
  assert.equal(banner.textContent, "");
  notice("three", false, "final");
  assert.equal(support.hidden, true);
  assert.equal(banner.textContent, line);
  notice("last", true, "final");
  disconnect();
  assert.equal(banner.textContent, "");
  assert.equal(support.textContent, "");
  assert.equal(support.hidden, true);
}

test("avatar notice stays separate from transcript, caption, playback and turn", (t) => {
  const node = browserNodes(t);
  const panel = createLivePanel({ submit() {}, interrupt() {}, reconnect() {},
    setVoice() {}, setVoiceId() {}, setSceneLock() {} });
  const sent = [];
  let view;
  const session = mount(info, (event) => sent.push(event.type), {
    createPlayer: () => ({ queueAudio: assert.fail, stopTurn() {}, dispose() {} }),
    onView(next) { view = next; panel.view(next, session.getActiveTurn()); },
  });
  t.after(() => session.dispose());
  session.ready();
  session.applyEvent({ v: 1, type: "transcript", session_id: "s", input_id: "one",
    text: "我还在说", is_final: false });
  checkNotices(node, (event) => {
    session.applyEvent(event);
    assert.equal(view.transcript, "我还在说");
    assert.equal(view.caption, "");
    assert.equal(view.state, "listening");
    assert.equal(session.getActiveTurn(), null);
  }, session.disconnect, () => session.applyEvent({
    v: 1, session_id: "s", type: "turn.state", turn_id: "R2", state: "listening", reason: "shown",
  }));
  session.ready();
  assert.equal(node("#safety-support").hidden, true);
  session.applyEvent({v: 1, session_id: "s", type: "safety.notice", input_id: "last",
    phase: "final", active: true, text: finalText});
  assert.equal(node("#safety-support").textContent, finalText);
  assert.deepEqual(sent, ["session.ready", "session.ready"]);
});

test("integration notice never becomes a log entry or an outgoing action", async (t) => {
  const node = browserNodes(t);
  const saved = { window: globalThis.window, location: globalThis.location, WebSocket: globalThis.WebSocket };
  t.after(() => Object.assign(globalThis, saved));
  globalThis.window = new EventTarget();
  globalThis.location = new URL("http://localhost/integration");
  let opened;
  const waitForSocket = () => new Promise((resolve) => { opened = resolve; });
  const madeSocket = waitForSocket();
  const sent = [];
  globalThis.WebSocket = class extends EventTarget {
    static OPEN = 1;
    static CLOSED = 3;
    readyState = 1;
    bufferedAmount = 0;
    constructor() { super(); opened(this); }
    send(data) { sent.push(JSON.parse(data)); }
  };
  t.mock.method(globalThis, "fetch", async (url) => ({
    ok: true, json: async () => url.startsWith("/api/session")
      ? { ...info, features: { asr: true, tts: false } } : { items: [] },
  }));
  const captures = [];
  globalThis.testPageCapture = ({onAudio}) => {
    captures.push(onAudio);
    return () => onAudio({});
  };
  t.after(() => { delete globalThis.testPageCapture; });
  // The audio adapter uses an HTTP absolute path. Resolve only its import to
  // the same small capture fixture used below; execute the real page handler.
  const entry = new URL("../../app/static/integration.js", import.meta.url);
  const audioStub = "data:text/javascript,export const startCapture = globalThis.testPageCapture";
  const script = (await readFile(entry, "utf8"))
    .replace('"./memories.js"', JSON.stringify(new URL("memories.js", entry).href))
    .replace('"/wanghao/web/audio/index.js"', JSON.stringify(audioStub));
  await import("data:text/javascript," + encodeURIComponent(script));
  const socket = await madeSocket;
  socket.dispatchEvent(new Event("open"));
  node("#text").value = "我还在写";
  checkNotices(node, (message) => {
    socket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(message) }));
    assert.equal(node("#text").value, "我还在写");
    assert.equal(node("#messages").children.length, 0);
  }, () => socket.dispatchEvent(new Event("close")), () => {
    socket.dispatchEvent(new MessageEvent("message", { data: JSON.stringify({
      v: 1, type: "turn.state", session_id: "s", turn_id: "R2", state: "ready", reason: "shown",
    }) }));
  });
  assert.deepEqual(sent.map(m => m.type), ["session.ready"]);
  const nextSocket = waitForSocket();
  node("#reconnect").dispatchEvent(new Event("click"));
  const next = await nextSocket;
  next.dispatchEvent(new Event("open"));
  const support = {v: 1, type: "safety.notice", session_id: "s", input_id: "last",
    active: true, phase: "final", text: finalText};
  const emit = (ws, event) => ws.dispatchEvent(new MessageEvent("message", {data: JSON.stringify(event)}));
  emit(next, support);
  emit(socket, {...support, active: false});
  socket.dispatchEvent(new Event("close"));
  assert.equal(node("#safety-support").textContent, finalText);

  const toggle = async () => { node("#microphone").dispatchEvent(new Event("click")); await tick(); };
  await toggle();
  captures[0]({});
  await toggle();
  captures[0]({});
  await toggle();
  captures[0]({});
  captures[1]({});
  assert.deepEqual(sent.map(m => m.type), [
    "session.ready", "session.ready", "input.audio", "input.audio.stop", "input.audio",
  ]);
  assert.deepEqual(sent.filter(m => m.type === "input.audio").map(m => m.seq), [0, 1]);
  assert.deepEqual(sent.find(m => m.type === "input.audio.stop"), {v: 1, type: "input.audio.stop", session_id: "s"});
});

async function archivePage(t, id, request) {
  const node = browserNodes(t);
  const saved = {window: globalThis.window, location: globalThis.location, WebSocket: globalThis.WebSocket};
  const nav = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  const beacons = [], sockets = [];
  globalThis.window = new EventTarget();
  globalThis.location = new URL("http://localhost/integration");
  Object.defineProperty(globalThis, "navigator", {configurable: true, value: {
    sendBeacon(path) { beacons.push(path); return true; },
  }});
  t.after(() => {
    Object.assign(globalThis, saved);
    if (nav) Object.defineProperty(globalThis, "navigator", nav);
    else delete globalThis.navigator;
  });
  globalThis.WebSocket = class extends EventTarget {
    static OPEN = 1;
    static CLOSED = 3;
    readyState = 1;
    constructor() { super(); sockets.push(this); }
    send() {}
    close() { this.readyState = 3; this.dispatchEvent(new Event("close")); }
  };
  t.mock.method(globalThis, "fetch", async (path, options) => {
    if (path === "/api/session/bootstrap") return {ok: true, json: async () => ({...info, session_id: id})};
    if (path === "/api/memories") return {ok: true, json: async () => ({items: []})};
    return request(path, options);
  });
  const entry = new URL("../../app/static/integration.js", import.meta.url);
  const script = (await readFile(entry, "utf8"))
    .replace('"./memories.js"', JSON.stringify(new URL("memories.js", entry).href));
  await import(`data:text/javascript,${encodeURIComponent(script)}#${id}`);
  await tick();
  sockets[0].dispatchEvent(new Event("open"));
  await tick();
  const lifecycle = (type, persisted) => window.dispatchEvent(Object.assign(new Event(type), {persisted}));
  return {node, beacons, sockets, lifecycle};
}

test("integration turns archive opt-in on and off and leaves BFCache sessions open", async (t) => {
  let enabled = false;
  const writes = [];
  const {node, beacons, sockets, lifecycle} = await archivePage(t, "page-cache", (path, options) => {
    assert.equal(path, "/api/conversation-archive");
    if (options?.method === "POST") {
      enabled = JSON.parse(options.body).enabled;
      writes.push(enabled);
    }
    return {ok: true, json: async () => ({enabled, items: []})};
  });
  const option = node("#archive-enabled");
  assert.equal(option.checked, false);
  assert.deepEqual(writes, []);
  for (const next of [true, false]) {
    option.checked = next;
    option.dispatchEvent(new Event("change"));
    await tick();
    assert.equal(option.checked, next);
  }
  assert.deepEqual(writes, [true, false]);
  lifecycle("pagehide", true);
  assert.deepEqual(beacons, []);
  assert.equal(sockets[0].readyState, WebSocket.CLOSED);
  lifecycle("pageshow", true);
  await tick();
  assert.equal(sockets.length, 2);
  lifecycle("pagehide", false);
  assert.deepEqual(beacons, ["/api/conversation-archive/page-cache/end"]);
});

test("integration closes local session immediately and can retry a failed archive end", async (t) => {
  let attempts = 0;
  const {node, beacons, sockets, lifecycle} = await archivePage(t, "explicit-end", (path, options) => {
    if (path === "/api/conversation-archive") return {ok: true, json: async () => ({enabled: true, items: []})};
    assert.equal(path, "/api/conversation-archive/explicit-end/end");
    assert.deepEqual(options, {method: "POST", keepalive: true});
    return {ok: ++attempts === 2};
  });
  const button = node("#end-conversation");
  button.dispatchEvent(new Event("click"));
  await tick();
  assert.equal(button.disabled, false);
  assert.equal(node("#text").disabled, true);
  assert.equal(sockets[0].readyState, WebSocket.CLOSED);
  node("#reconnect").dispatchEvent(new Event("click"));
  button.dispatchEvent(new Event("click"));
  await tick();
  assert.equal(attempts, 2);
  assert.equal(sockets.length, 1);
  assert.equal(node("#status").textContent, "会话已结束");
  lifecycle("pagehide", false);
  assert.deepEqual(beacons, []);
});

test("avatar retracts only the matching provisional transcript", (t) => {
  let view;
  const session = mount(info, () => true, {
    createPlayer: () => ({stopTurn() {}, dispose() {}}), onView(next) { view = next; },
  });
  t.after(() => session.dispose());
  session.ready();
  const emit = (type, input_id, fields = {}) => session.applyEvent({
    v: 1, session_id: "s", type, input_id, ...fields,
  });
  emit("transcript", "one", {text: "正在补充", is_final: false});
  emit("transcript", "two", {text: "新的临时输入", is_final: false});
  emit("transcript.cancel", "one");
  assert.equal(view.transcript, "新的临时输入");
  emit("transcript.cancel", "two");
  assert.equal(view.transcript, "");
  emit("transcript", "three", {text: "已经说完。", is_final: true});
  emit("transcript.cancel", "three");
  assert.equal(view.transcript, "已经说完。");
  session.disconnect();
  assert.equal(view.transcript, "已经说完。");
  session.ready();
  emit("transcript", "four", {text: "未说完", is_final: false});
  session.disconnect();
  assert.equal(view.transcript, "");
});

test("avatar sends mic stop before reopening and discards retired capture callbacks", async (t) => {
  const node = browserNodes(t);
  const script = (await readFile(new URL("../../web/avatar-preview/devices.mjs", import.meta.url), "utf8"))
    .replace('import { nowMs } from "/wanghao/web/audio/clock.js";', "const nowMs = () => 0;");
  const {bindDevices} = await import("data:text/javascript," + encodeURIComponent(script));
  const sent = [];
  const captures = [];
  const devices = bindDevices({features: {asr: true, vision: false}},
    {emit(type, fields) { sent.push({type, ...fields}); }},
    {startCapture({onAudio}) { captures.push(onAudio); return () => onAudio({}); }});
  t.after(() => devices.dispose());
  const toggle = async (enabled) => {
    node("#microphone").checked = enabled;
    node("#microphone").dispatchEvent(new Event("change"));
    await tick();
  };
  await toggle(true);
  captures[0]({});
  await toggle(false);
  captures[0]({});
  await toggle(true);
  captures[0]({});
  captures[1]({});
  assert.deepEqual(sent, [{type: "input.audio", seq: 0}, {type: "input.audio.stop"}, {type: "input.audio", seq: 1}]);
});

test("avatar ignores notices and close events from a replaced socket", async (t) => {
  const catalog = JSON.parse(await readFile(new URL("../../contracts/events.v1.json", import.meta.url), "utf8"));
  const saved = { location: globalThis.location, WebSocket: globalThis.WebSocket };
  const sockets = [];
  globalThis.location = new URL("http://localhost/web/avatar-preview/index.html");
  globalThis.WebSocket = class extends EventTarget {
    static OPEN = 1;
    static CLOSED = 3;
    readyState = 1;
    constructor() { super(); sockets.push(this); }
    send() {}
    close() { this.readyState = 3; this.dispatchEvent(new Event("close")); }
  };
  t.mock.method(globalThis, "fetch", async () => ({ ok: true, json: async () => info }));
  let view;
  const connection = createConnection({
    catalog, onStatus() {}, onSend() {}, onUnconfirmed() {},
    mount: (bootstrap, send) => mount(bootstrap, send, {
      createPlayer: () => ({stopTurn() {}, dispose() {}}), onView: next => { view = next; },
    }),
  });
  t.after(() => { connection.dispose(); Object.assign(globalThis, saved); });
  const notice = (socket, active) => socket.dispatchEvent(new MessageEvent("message", {
    data: JSON.stringify({v: 1, session_id: "s", input_id: "final-id", type: "safety.notice",
      phase: "final", active, text: finalText}),
  }));
  await connection.open();
  const first = sockets[0];
  first.dispatchEvent(new Event("open"));
  notice(first, true);
  assert.equal(view.supportNotice.text, finalText);
  first.close();
  assert.equal(view.supportNotice, null);
  await connection.open();
  const second = sockets[1];
  second.dispatchEvent(new Event("open"));
  assert.equal(view.supportNotice, null);
  notice(second, true);
  notice(first, false);
  first.dispatchEvent(new Event("close"));
  assert.equal(view.supportNotice.text, finalText);
  assert.equal(view.connected, true);
});
