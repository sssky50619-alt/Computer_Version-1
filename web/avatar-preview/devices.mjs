// 与 input.audio、startVision 共用同一个页面时钟，unavailable 的 t_ms 才能和
// 其它事件直接相减（clock.js 只在模块加载时取一次原点）。
import { nowMs } from "/wanghao/web/audio/clock.js";

export function bindDevices(bootstrap, session, { startCapture, startVision, onVisionObservation }) {
  const microphone = document.querySelector("#microphone");
  const camera = document.querySelector("#camera");
  const status = document.querySelector("#device-status");
  const video = document.querySelector("#observation-video");
  const listeners = new AbortController();
  const canCapture = bootstrap.features.asr && Boolean(startCapture);
  const canObserve = bootstrap.features.vision && Boolean(startVision) && Boolean(navigator.mediaDevices);
  let microphoneRequest = 0;
  let cameraRequest = 0;
  let stopCapture;
  let stopVision;
  let cameraStream;
  let unavailable = false;
  let audioSeq = 0;
  let visionSeq = 0;
  let reason;

  function updateStatus() {
    status.textContent = reason ?? [
      stopCapture ? "麦克风已开启" : "可用键盘输入",
      stopVision ? "摄像头已开启" : canObserve ? "摄像头已关闭" : "摄像头不可用",
    ].join(" · ");
  }

  function observe(event) {
    // 关掉摄像头后仍可能有一条排队中的观察回调到达；除了撤回信号本身，
    // 一律不再上报，否则服务端会把 vision_at 重新置为可用、面板也会被回填。
    if (event.event !== "unavailable" && !camera.checked) return;
    if (event.event === "unavailable" && unavailable) return;
    if (session.emit("vision.event", { ...event, seq: visionSeq++ })) {
      unavailable = event.event === "unavailable";
    }
  }

  function cameraUnavailable(force = false) {
    if (force) unavailable = false;
    observe({ t_ms: nowMs(), event: "unavailable", quality: "unavailable", confidence: 0 });
  }

  function announce(state, message = "") {
    video.dispatchEvent(new CustomEvent("camera-state", { detail: { state, message } }));
  }

  // 权限/硬件问题与模型、CDN 问题要分开说，否则离线演示时会被误导去重装驱动。
  function cameraFailure(error) {
    if (error?.name === "NotAllowedError" || error?.name === "SecurityError") {
      return "摄像头权限被拒绝，可在地址栏重新允许，仍可继续对话。";
    }
    if (error?.name === "NotFoundError") return "没有找到可用摄像头，仍可继续对话。";
    if (error?.name === "NotReadableError") return "摄像头被其他程序占用，仍可继续对话。";
    return "视觉模块未能启动（模型或网络），仍可继续对话。";
  }

  function stopCamera() {
    stopVision?.();
    stopVision = undefined;
    cameraStream?.getTracks().forEach((track) => track.stop());
    cameraStream = undefined;
    video.srcObject = null;
  }

  document.querySelector("#microphone-option").hidden = !canCapture;
  document.querySelector("#camera-option").hidden = !canObserve;
  microphone.disabled = !canCapture;
  camera.disabled = !canObserve;
  microphone.checked = camera.checked = false;
  updateStatus();
  microphone.addEventListener("change", async () => {
    const request = ++microphoneRequest;
    if (!microphone.checked) session.emit("input.audio.stop", {});
    stopCapture?.();
    stopCapture = undefined;
    reason = undefined;
    if (microphone.checked) {
      try {
        // Send microphone frames and let the server confirm an interruption
        // from the transcript. A brief sound can be echo or hesitation.
        const stop = await startCapture({
          onAudio: (frame) => {
            if (request === microphoneRequest) session.emit("input.audio", { ...frame, seq: audioSeq++ });
          },
        });
        if (request !== microphoneRequest) return stop();
        stopCapture = stop;
      } catch {
        if (request !== microphoneRequest) return;
        microphone.checked = false;
        reason = "麦克风不可用，可继续键盘输入。";
      }
    }
    updateStatus();
  }, { signal: listeners.signal });
  camera.addEventListener("change", async () => {
    const request = ++cameraRequest;
    stopCamera();
    reason = undefined;
    if (!camera.checked) {
      cameraUnavailable(true);
      announce("off");
      updateStatus();
      return;
    }
    announce("starting");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ video: true });
      if (request !== cameraRequest) return stream.getTracks().forEach((track) => track.stop());
      cameraStream = stream;
      video.srcObject = stream;
      await video.play();
      if (request !== cameraRequest) return;
      const isCurrent = () => request === cameraRequest && camera.checked;
      const stop = await startVision(video, (event) => {
        if (!isCurrent()) return;
        const observation = { ...event, t_ms: Math.round(event.t_ms) };
        onVisionObservation?.(observation);
        observe(observation);
      }, isCurrent);
      if (request !== cameraRequest) return stop();
      stopVision = stop;
      announce("on");
      for (const track of stream.getVideoTracks()) {
        track.addEventListener("ended", () => {
          if (request !== cameraRequest) return;
          cameraRequest += 1;
          camera.checked = false;
          stopCamera();
          cameraUnavailable(true);
          announce("off", "摄像头已断开，可重新勾选。");
          updateStatus();
        }, { signal: listeners.signal });
      }
    } catch (error) {
      if (request !== cameraRequest) return;
      camera.checked = false;
      stopCamera();
      cameraUnavailable(true);
      reason = cameraFailure(error);
      announce("error", reason);
    }
    updateStatus();
  }, { signal: listeners.signal });
  function suspend() {
    microphoneRequest += 1;
    cameraRequest += 1;
    if (microphone.checked) session.emit("input.audio.stop", {});
    stopCapture?.();
    stopCapture = undefined;
    stopCamera();
    if (camera.checked) cameraUnavailable(true);
    microphone.checked = camera.checked = false;
    announce("off");
    updateStatus();
  }

  return {
    ready() {
      if (!camera.checked) cameraUnavailable();
    },
    suspend,
    dispose() {
      listeners.abort();
      suspend();
      microphone.disabled = camera.disabled = true;
      status.textContent = "设备采集已停止。";
    },
  };
}
