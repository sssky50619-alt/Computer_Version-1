import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createConnection } from "../../web/avatar-preview/connection.mjs";
import { applyFrame, createReplay } from "../../web/avatar-preview/replay.mjs";

const catalog = JSON.parse(await readFile(new URL("../../contracts/events.v1.json", import.meta.url), "utf8"));
const endPath = "/api/conversation-archive/test-session/end";

function setup(t, { beaconAccepted = true, successfulEnd = true } = {}) {
  const keys = ["navigator", "location", "WebSocket"];
  const saved = Object.fromEntries(keys.map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  t.after(() => {
    for (const [key, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });
  const sockets = [], requests = [], beacons = [], lifecycle = [];
  Object.defineProperty(globalThis, "navigator", { configurable: true, value: {
    sendBeacon(path) { beacons.push(path); return beaconAccepted; },
  }});
  globalThis.location = new URL("https://example.test/avatar-preview");
  globalThis.WebSocket = class extends EventTarget {
    static OPEN = 1;
    static CLOSED = 3;
    readyState = 0;
    constructor() { super(); sockets.push(this); }
    close() {
      this.readyState = 3;
      this.dispatchEvent(new Event("close"));
    }
  };
  t.mock.method(globalThis, "fetch", async (path, options) => {
    requests.push([path, options]);
    if (path === "/api/session/bootstrap") {
      return { ok: true, json: async () => ({
        v: 1, session_id: "test-session", scene_id: "default", ws_path: "/ws/session", features: {},
      }) };
    }
    assert.equal(path, endPath);
    return { ok: successfulEnd };
  });
  const connection = createConnection({
    catalog,
    mount() {
      lifecycle.push("mount");
      return {
        ready: () => lifecycle.push("ready"),
        disconnect: () => lifecycle.push("disconnect"),
        dispose: () => lifecycle.push("dispose"),
      };
    },
    onStatus() {}, onSend() {}, onUnconfirmed() {},
  });
  t.after(() => connection.dispose());
  return {
    connection, sockets, requests, beacons, lifecycle,
    allowEnd() { successfulEnd = true; },
  };
}

test("cached page suspends the socket and resumes the same server session", async (t) => {
  const { connection, sockets, requests, beacons, lifecycle } = setup(t);
  await connection.open();
  sockets[0].dispatchEvent(new Event("open"));
  connection.suspend();
  assert.equal(sockets[0].readyState, WebSocket.CLOSED);
  assert.deepEqual(lifecycle, ["mount", "ready", "disconnect"]);
  assert.deepEqual(beacons, []);
  await connection.resume();
  sockets[1].dispatchEvent(new Event("open"));
  assert.deepEqual(lifecycle, ["mount", "ready", "disconnect", "ready"]);
  assert.deepEqual(requests.map(([path]) => path), ["/api/session/bootstrap"]);
});

test("end failure can retry, and end success cannot start a new socket", async (t) => {
  const { connection, sockets, requests, lifecycle, allowEnd } = setup(t, { successfulEnd: false });
  await connection.open();
  await assert.rejects(connection.end(), /尚未确认/);
  assert.equal(connection.canEnd(), true);
  assert.deepEqual(lifecycle, ["mount", "disconnect", "dispose"]);
  allowEnd();
  await Promise.all([connection.end(), connection.end()]);
  await connection.resume();
  assert.equal(connection.canEnd(), false);
  assert.equal(sockets.length, 1);
  assert.deepEqual(requests.slice(1), [
    [endPath, { method: "POST", keepalive: true }],
    [endPath, { method: "POST", keepalive: true }],
  ]);
});

test("background end uses a beacon and falls back to keepalive POST when unavailable", async (t) => {
  for (const beaconAccepted of [true, false]) {
    await t.test(`beacon acceptance ${beaconAccepted}`, async (t) => {
      const { connection, requests, beacons } = setup(t, { beaconAccepted });
      await connection.open();
      await connection.end({ background: true });
      await connection.end({ background: true });
      assert.deepEqual(beacons, [endPath]);
      const post = [endPath, { method: "POST", keepalive: true }];
      assert.deepEqual(requests.slice(1), beaconAccepted ? [] : [post]);
    });
  }
});

test("all replay fixtures match their avatar preview expectations", async () => {
  const cases = JSON.parse(await readFile(new URL("../../contracts/examples.v1.json", import.meta.url), "utf8"));
  for (const scenario of cases) {
    const view = createReplay();
    scenario.frames.forEach((frame, index) => assert.equal(
      applyFrame(view, frame), frame.expect, `${scenario.id} frame ${index + 1}`,
    ));
  }
});
