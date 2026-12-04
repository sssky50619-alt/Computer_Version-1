import assert from "node:assert/strict";
import test from "node:test";
import { createVisionPanel } from "../web/avatar-preview/vision-panel.mjs";

class Element extends EventTarget {
  children = [];
  dataset = {};
  style = {};
  textContent = "";

  append(...nodes) {
    for (const node of nodes) node.parent = this;
    this.children.push(...nodes);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  get firstElementChild() { return this.children[0]; }
  remove() {
    this.parent.children = this.parent.children.filter((node) => node !== this);
  }
}

function mount(t) {
  const nodes = new Map();
  function get(selector) {
    if (!nodes.has(selector)) nodes.set(selector, new Element());
    return nodes.get(selector);
  }
  globalThis.document = { querySelector: get, createElement: () => new Element() };
  globalThis.requestAnimationFrame = (callback) => callback();
  t.after(() => {
    delete globalThis.document;
    delete globalThis.requestAnimationFrame;
  });
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1000 });
  t.mock.method(performance, "now", () => Date.now());
  const panel = createVisionPanel();
  function cell(selector, label) {
    const rows = get(selector).children;
    const index = rows.findIndex((node, i) => i % 2 === 0 && node.textContent === label);
    assert.ok(index >= 0, label);
    const dd = rows[index + 1];
    return dd.children.at(-1)?.textContent ?? dd.textContent;
  }
  panel.setCamera("on");
  return { panel, get, cell, emotion: () => cell("#vision-metrics", "表情分类") };
}

const goodFace = { face: true, quality: "good", faceRatio: 0.2, smoothed: 0.2, yaw: 0 };
function result(labels, extra = {}) {
  return {
    event: "model_result", t_ms: 20, quality: "good", confidence: labels[0]?.[1] ?? 0,
    model_version: "test-face-model",
    labels: labels.map(([label_id, score]) => ({ label_id, score })), ...extra,
  };
}

test("主面板使用原始最高分，CV 详情保留有效结果的候选标签", (t) => {
  const { panel, get, cell, emotion } = mount(t);
  panel.updateDebug(goodFace);
  let tMs = 20;
  for (const entry of [
    result([["sadness", 0.45]]), result([["sadness", 0.4999]]),
    result([["anger", 0.5], ["neutral", 0.5]]), result([]),
    result([["sadness", 0.89]], { classification_status: "unknown" }),
    result([["unknown", 0.8]]), result([["fear", 0.8]], { model_version: "" }),
  ]) {
    panel.updateObservation({ ...entry, t_ms: ++tMs });
    assert.equal(emotion(), "未判定");
    assert.equal(cell("#vision-cv", "分类标签"), "—");
    assert.equal(cell("#vision-metrics", "置信度"), "—");
    assert.doesNotMatch(get("#vision-summary").textContent, /%|悲伤|愤怒|中性|恐惧/);
    assert.doesNotMatch(get("#vision-events").children.at(-1).textContent, /%|悲伤|愤怒|中性|恐惧/);
  }
  panel.updateObservation(result([["surprise", 0.35], ["neutral", 0.5]], { t_ms: ++tMs }));
  assert.equal(emotion(), "中性 · 50%");
  assert.equal(cell("#vision-cv", "分类标签"), "惊讶 35% · 中性 50%");
  panel.updateObservation(result([["happiness", 0.62]], { classification_status: "ok", t_ms: ++tMs }));
  assert.equal(emotion(), "高兴 · 62%");
});

test("行为事件不能延长分类时效，静置后自动清除", (t) => {
  const { panel, cell, emotion } = mount(t);
  // 支持只发送模型事件、未启用调试快照的宿主。
  panel.updateObservation(result([["fear", 0.8]]));
  assert.equal(emotion(), "恐惧 · 80%");
  t.mock.timers.tick(1100);
  panel.updateObservation({ event: "mouth_motion", quality: "good", t_ms: 1120, confidence: 0.9 });
  t.mock.timers.tick(399);
  assert.equal(emotion(), "恐惧 · 80%");
  t.mock.timers.tick(1);
  assert.equal(emotion(), "未判定");
  assert.equal(cell("#vision-cv", "分类标签"), "—");
});

test("跟踪质量下降、无脸、关闭和重开均撤回旧分类", (t) => {
  const { panel, get, emotion } = mount(t);
  const sample = result([["surprise", 0.8]]);
  let tMs = 20;
  const nextSample = () => panel.updateObservation({ ...sample, t_ms: ++tMs });
  panel.updateDebug(goodFace);
  nextSample();
  panel.updateObservation({ event: "head_turn", quality: "low", confidence: 0.8, t_ms: ++tMs });
  assert.equal(emotion(), "未判定");
  nextSample();
  panel.updateObservation({ event: "unavailable", quality: "unavailable", confidence: 0, t_ms: ++tMs });
  assert.equal(emotion(), "未判定");
  for (const badFace of [{ ...goodFace, quality: "low" }, { ...goodFace, face: false }]) {
    panel.updateDebug(goodFace);
    nextSample();
    assert.equal(emotion(), "惊讶 · 80%");
    panel.updateDebug(badFace);
    nextSample();
    assert.equal(emotion(), "未判定");
    panel.updateDebug(goodFace);
    assert.equal(emotion(), "未判定");
  }
  nextSample();
  get("#observation-video").dispatchEvent(new CustomEvent("camera-state", { detail: { state: "off" } }));
  panel.updateObservation(sample);
  assert.equal(emotion(), "—");
  assert.equal(get("#vision-events").children.length, 0);
  panel.setCamera("on");
  assert.equal(emotion(), "未判定");
});

test("迟到的分类或丢脸事件不能替换较新的采集结果，同帧撤回优先", (t) => {
  const { panel, emotion } = mount(t);
  const model = (label, t_ms) => panel.updateObservation(result([[label, 0.8]], { t_ms }));
  const lost = (t_ms) => panel.updateObservation({
    event: "unavailable", quality: "unavailable", confidence: 0, t_ms,
  });
  panel.updateDebug({ ...goodFace, t_ms: 100 });
  model("fear", 300);
  model("sadness", 250);
  model("anger", 300);
  lost(280);
  panel.updateDebug({ ...goodFace, face: false, t_ms: 285 });
  assert.equal(emotion(), "恐惧 · 80%");
  model("happiness", 305);
  assert.equal(emotion(), "高兴 · 80%");

  lost(305);
  model("anger", 305);
  assert.equal(emotion(), "未判定");
  model("anger", 310);
  assert.equal(emotion(), "愤怒 · 80%");
  panel.updateDebug({ ...goodFace, face: false, t_ms: 320 });
  panel.updateDebug({ ...goodFace, t_ms: 330 });
  model("happiness", 319);
  model("happiness", 320);
  assert.equal(emotion(), "未判定");
  model("surprise", 335);
  assert.equal(emotion(), "惊讶 · 80%");
});
