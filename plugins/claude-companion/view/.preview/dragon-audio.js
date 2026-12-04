"use strict";

function touchAudio(character, canPlay) {
  const clips = ["press", "release"].map(name => {
    const clip = new Audio("../audio/" + name + ".wav");
    clip.preload = "auto";
    clip.volume = 0.35;
    return clip;
  });
  let clock = null;
  let timer;
  let owner = null;
  let origin;
  function stopPlayback() {
    clearTimeout(timer);
    clock = null;
    for (const clip of clips) { clip.pause(); if (clip.readyState) clip.currentTime = 0; }
  }
  function cancel() {
    owner = null;
    stopPlayback();
  }
  function start(id) {
    if (owner !== null) return false;
    stopPlayback();
    owner = id;
    if (canPlay()) {
      clock = performance.now();
      void clips[0].play().catch(() => {});
    }
    return true;
  }
  function end(id) {
    if (id !== owner) return;
    owner = null;
    if (clock === null) return;
    // Leave 40 ms of overlap for short taps, matching the native companion.
    const delay = Math.max(0, 10497 / 44100 * 1000 - 40 - (performance.now() - clock));
    clock = null;
    timer = setTimeout(() => { if (canPlay()) void clips[1].play().catch(() => {}); }, delay);
  }
  character.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0 || !start(event.pointerId)) return;
    origin = [event.clientX, event.clientY];
    character.setPointerCapture(event.pointerId);
  });
  character.addEventListener("pointermove", event => {
    if (event.pointerId === owner && clock !== null &&
        Math.abs(event.clientX - origin[0]) + Math.abs(event.clientY - origin[1]) >= 5) stopPlayback();
  });
  character.addEventListener("pointerup", event => {
    if (event.button === 0) end(event.pointerId);
  });
  function cancelPointer(event) {
    if (event.pointerId === owner) cancel();
  }
  character.addEventListener("pointercancel", cancelPointer);
  character.addEventListener("lostpointercapture", cancelPointer);
  character.addEventListener("keydown", event => {
    if (!event.repeat && (event.key === "Enter" || event.code === "Space")) start(event.code || event.key);
  });
  character.addEventListener("keyup", event => { if (event.key === "Enter" || event.code === "Space") end(event.code || event.key); });
  character.addEventListener("blur", () => { if (typeof owner === "string") cancel(); });
  window.addEventListener("blur", cancel);
  return cancel;
}
