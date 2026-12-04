import {bindMemories} from "./memories.js";

const chat = document.querySelector("#chat");
const text = document.querySelector("#text");
const status = document.querySelector("#status");
const safetyNotice = document.querySelector("#safety-notice");
const support = document.querySelector("#safety-support");
const messages = document.querySelector("#messages");
const submit = document.querySelector("#submit");
const cancel = document.querySelector("#cancel");
const reconnect = document.querySelector("#reconnect");
const microphone = document.querySelector("#microphone");
const voice = document.querySelector("#voice");
const endButton = document.querySelector("#end-conversation");
const archiveOption = document.querySelector("#archive-enabled");
const archiveStatus = document.querySelector("#archive-status");
const memory = bindMemories(document.querySelector("#memory-manager"));
const archivePath = "/api/conversation-archive";

const started = performance.now();
let pageId = crypto.randomUUID();
let socket;
let connectAttempt;
let sessionId;
let activeTurn;
let pending;
let audioModule;
let player;
let stopCapture;
let microphoneRequest = 0;
let audioOutput = false;
let audioSeq = 0;
let archiveEnabled;
let archiveLoading = false;
let endState = "active";
const audioReplies = new Map();
const notices = {early: null, final: null};

function displayNotices() {
  const supportText = notices.final?.text ?? "";
  const earlyText = supportText ? "" : notices.early?.text ?? "";
  if (safetyNotice.textContent !== earlyText) safetyNotice.textContent = earlyText;
  if (support.textContent !== supportText) support.textContent = supportText;
  support.hidden = !supportText;
}

function addMessage(label, words) {
  const item = document.createElement("li");
  item.textContent = label + "：" + words;
  messages.append(item);
}

function send(type, fields) {
  socket.send(JSON.stringify({v: 1, type, session_id: sessionId, ...fields}));
}

function setTurn(turnId) {
  activeTurn = turnId;
  cancel.disabled = !turnId;
}

function receipt(turn_id, sentence_id, state, t_ms = Math.floor(performance.now() - started)) {
  if (socket?.readyState === WebSocket.OPEN) {
    send("reply.playback", {turn_id, sentence_id, state, t_ms});
  }
}

function clearAudio(turnId, show = false) {
  for (const [key, reply] of audioReplies) {
    if (turnId && reply.turn_id !== turnId) continue;
    clearTimeout(reply.timeout);
    audioReplies.delete(key);
    if (show) receipt(reply.turn_id, key, "shown");
  }
  if (turnId) player?.stopTurn(turnId);
  else player?.stopAll();
}

function playHead() {
  const reply = audioReplies.values().next().value;
  if (!reply) return;
  clearTimeout(reply.timeout);
  if (reply.fallback) {
    player.stopTurn(reply.turn_id);
    audioReplies.delete(reply.sentence_id);
    receipt(reply.turn_id, reply.sentence_id, "shown");
    playHead();
    return;
  }
  try {
    for (const frame of reply.frames.splice(0)) player.queueAudio(frame);
  } catch {
    reply.fallback = true;
    playHead();
    return;
  }
  if (!reply.last) {
    reply.timeout = setTimeout(() => {
      reply.fallback = true;
      playHead();
    }, 3250);
  }
}

function interrupt(reason) {
  if (!activeTurn || socket?.readyState !== WebSocket.OPEN) return;
  clearAudio(activeTurn);
  send("turn.cancel", {turn_id: activeTurn, reason});
  setTurn(null);
}

async function archivePreference(options) {
  const response = await fetch(archivePath, options);
  if (!response.ok) throw new Error("archive preference unavailable");
  const data = await response.json();
  if (typeof data.enabled !== "boolean") throw new Error("invalid archive preference");
  archiveEnabled = data.enabled;
  archiveOption.checked = archiveEnabled;
}

async function loadArchivePreference() {
  if (archiveEnabled !== undefined || archiveLoading) return;
  archiveLoading = true;
  try {
    await archivePreference();
    archiveStatus.textContent = "";
    archiveOption.disabled = false;
  } catch {
    archiveStatus.textContent = "暂时无法读取摘要设置，刷新页面后可重试。";
  } finally {
    archiveLoading = false;
  }
}

function stopConnection() {
  connectAttempt = undefined;
  const connection = socket;
  socket = undefined;
  microphoneRequest++;
  stopCapture?.();
  stopCapture = undefined;
  microphone.textContent = "开启麦克风";
  audioOutput = false;
  voice.textContent = "开启语音";
  clearAudio();
  player?.dispose();
  player = undefined;
  setTurn(null);
  submit.disabled = true;
  connection?.close();
}

function sessionEndPath() {
  return `${archivePath}/${encodeURIComponent(sessionId)}/end`;
}

async function connect() {
  if (endState !== "active" || connectAttempt || (socket && socket.readyState !== WebSocket.CLOSED)) return;
  const attempt = {};
  connectAttempt = attempt;
  reconnect.hidden = true;
  status.textContent = "正在连接";
  try {
    const response = await fetch("/api/session/bootstrap", {headers: {"X-Page-ID": pageId}});
    if (!response.ok) throw new Error("bootstrap failed");
    const info = await response.json();
    if (connectAttempt !== attempt) return;
    sessionId = info.session_id;
    microphone.hidden = !info.features.asr;
    voice.hidden = !info.features.tts;
    if (info.features.asr || info.features.tts) {
      try {
        audioModule ??= await import("/wanghao/web/audio/index.js");
      } catch {
        microphone.hidden = voice.hidden = true;
      }
    }
    if (connectAttempt !== attempt) return;
    const url = new URL(info.ws_path, location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const connection = new WebSocket(url);
    socket = connection;
    connection.addEventListener("open", () => {
      if (socket !== connection) return;
      send("session.ready", {audio_output: audioOutput});
      endButton.disabled = false;
      loadArchivePreference();
      memory.refresh();
    });
    connection.addEventListener("message", ({data}) => {
      if (socket !== connection) return;
      const event = JSON.parse(data);
      if (event.session_id !== sessionId) return;
      if (event.type === "safety.notice") {
        const phase = event.phase ?? "early";
        if (!["early", "final"].includes(phase) || typeof event.input_id !== "string" || !event.input_id.trim()) return;
        if (event.active === true && typeof event.text === "string" && event.text.trim()) {
          notices[phase] = {inputId: event.input_id, text: event.text};
        } else if (event.active === false && notices[phase]?.inputId === event.input_id) {
          notices[phase] = null;
        }
        displayNotices();
      } else if (event.type === "turn.state") {
        if (event.state === "preparing") setTurn(event.turn_id);
        if (event.state === "ready") {
          setTurn(null);
          if (pending && event.reason === "reconnected") send("input.text", pending);
        }
        submit.disabled = Boolean(pending);
        status.textContent = event.state === "preparing" ? "正在准备回复" : "已连接";
      } else if (event.type === "reply.text" && event.turn_id === activeTurn) {
        addMessage("普绪喀", event.text);
        if (audioOutput) {
          audioReplies.set(event.sentence_id, {...event, frames: []});
          if (audioReplies.size === 1) playHead();
        } else {
          receipt(activeTurn, event.sentence_id, "shown");
        }
      } else if (event.type === "reply.audio" && audioReplies.has(event.sentence_id)) {
        const reply = audioReplies.get(event.sentence_id);
        reply.frames.push(event);
        reply.last = event.is_last;
        if (reply === audioReplies.values().next().value) playHead();
      } else if (event.type === "transcript" && pending?.input_id === event.input_id) {
        addMessage("你", event.text);
        pending = null;
        submit.disabled = false;
      } else if (event.type === "transcript" && event.is_final) {
        addMessage("你", event.text);
      } else if (event.type === "turn.cancel" && event.turn_id === activeTurn) {
        clearAudio(event.turn_id);
        setTurn(null);
      } else if (event.type.startsWith("memory.")) {
        memory.apply(event);
      } else if (event.type === "session.error") {
        status.textContent = event.message;
        if (event.code === "TTS_UNAVAILABLE" && audioReplies.has(event.sentence_id)) {
          const reply = audioReplies.get(event.sentence_id);
          reply.fallback = true;
          if (reply === audioReplies.values().next().value) playHead();
        }
        if (event.code === "SESSION_EXPIRED") {
          pageId = crypto.randomUUID();
          audioSeq = 0;
          endButton.disabled = true;
          sessionId = undefined;
          if (pending && !text.value) text.value = pending.text;
          pending = null;
          socket.close();
        } else if (pending && !event.turn_id) {
          if (!text.value) text.value = pending.text;
          pending = null;
          submit.disabled = false;
        }
      }
    });
    connection.addEventListener("close", () => {
      if (socket !== connection) return;
      socket = undefined;
      notices.early = notices.final = null;
      displayNotices();
      clearAudio();
      microphoneRequest++;
      stopCapture?.();
      stopCapture = undefined;
      microphone.textContent = "开启麦克风";
      setTurn(null);
      submit.disabled = true;
      reconnect.hidden = false;
      status.textContent = "连接已断开";
    });
  } catch {
    if (connectAttempt !== attempt) return;
    status.textContent = "连接失败，请重试";
    reconnect.hidden = false;
  } finally {
    if (connectAttempt === attempt) connectAttempt = undefined;
  }
}

chat.addEventListener("submit", (event) => {
  event.preventDefault();
  const words = text.value.trim();
  if (!words || pending || socket?.readyState !== WebSocket.OPEN) return;
  pending = {input_id: "text-" + crypto.randomUUID(), text: words};
  send("input.text", pending);
  text.value = "";
  submit.disabled = true;
});

cancel.addEventListener("click", () => interrupt("barge_in"));

microphone.addEventListener("click", async () => {
  const request = ++microphoneRequest;
  microphone.disabled = true;
  try {
    if (stopCapture) {
      const stop = stopCapture;
      stopCapture = undefined;
      if (socket?.readyState === WebSocket.OPEN) send("input.audio.stop", {});
      await stop();
    } else {
      const connection = socket;
      const stop = await audioModule.startCapture({
        onAudio(frame) {
          if (request === microphoneRequest && connection === socket && connection?.readyState === WebSocket.OPEN) {
            const seq = audioSeq++;
            if (socket.bufferedAmount < 90000) send("input.audio", {...frame, seq});
          }
        },
      });
      if (request !== microphoneRequest || connection !== socket || connection?.readyState !== WebSocket.OPEN) await stop();
      else stopCapture = stop;
    }
    microphone.textContent = stopCapture ? "关闭麦克风" : "开启麦克风";
  } catch {
    if (request === microphoneRequest) status.textContent = "麦克风暂不可用，请使用文字。";
  } finally {
    microphone.disabled = endState !== "active";
  }
});

voice.addEventListener("click", async () => {
  const connection = socket;
  voice.disabled = true;
  try {
    if (!audioOutput) {
      player ??= audioModule.createPlayer({
        onPlayback(turnId, sentenceId, state, time) {
          const reply = audioReplies.get(sentenceId);
          if (state === "ended") {
            clearTimeout(reply?.timeout);
            audioReplies.delete(sentenceId);
          }
          receipt(turnId, sentenceId, state, time);
          if (state === "ended") playHead();
        },
      });
      await player.unlock();
      if (endState !== "active" || connection !== socket) return;
    }
    audioOutput = !audioOutput;
    if (!audioOutput) clearAudio(undefined, true);
    if (socket?.readyState === WebSocket.OPEN) send("session.ready", {audio_output: audioOutput});
    voice.textContent = audioOutput ? "静音" : "开启语音";
  } catch {
    if (endState === "active") status.textContent = "语音播放暂不可用，请阅读字幕。";
  } finally {
    voice.disabled = endState !== "active";
  }
});

archiveOption.addEventListener("change", async () => {
  if (archiveEnabled === undefined || archiveOption.disabled) return;
  const enabled = archiveOption.checked;
  archiveOption.disabled = true;
  try {
    await archivePreference({method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({enabled})});
    archiveStatus.textContent = archiveEnabled ? "已允许保存会话记录与摘要。" : "已关闭并清除保存的会话记录与摘要。";
  } catch {
    archiveOption.checked = archiveEnabled === true;
    archiveStatus.textContent = "摘要设置更新失败，请重试。";
  } finally {
    archiveOption.disabled = false;
  }
});

endButton.addEventListener("click", async () => {
  if (!sessionId || endState === "ending" || endState === "ended") return;
  endState = "ending";
  endButton.disabled = true;
  microphone.disabled = voice.disabled = text.disabled = true;
  reconnect.hidden = true;
  stopConnection();
  status.textContent = "正在结束会话";
  try {
    const response = await fetch(sessionEndPath(), {method: "POST", keepalive: true});
    if (!response.ok) throw new Error("end failed");
    endState = "ended";
    status.textContent = "会话已结束";
  } catch {
    endState = "retry";
    endButton.disabled = false;
    status.textContent = "连接已关闭。会话结束尚未确认，请重试。";
  }
});

window.addEventListener("pagehide", (event) => {
  if (!event.persisted && sessionId && endState !== "ended") {
    const path = sessionEndPath();
    if (!navigator.sendBeacon?.(path)) fetch(path, {method: "POST", keepalive: true}).catch(() => {});
  }
  notices.early = null;
  displayNotices();
  stopConnection();
});

window.addEventListener("pageshow", (event) => {
  if (event.persisted) connect();
});

reconnect.addEventListener("click", connect);
connect();
