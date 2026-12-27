"use strict";
const endpoint = "/api/expression";
const lipSyncEndpoint = "/api/lip-sync";
const catalogs = __CATALOGS__;
const initial = __INITIAL__;
const padCatalog = __PAD_CATALOG__;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const neutralPad = [0, 0, 0];
const padFor = emotion => typeof emotion === "string" && Object.hasOwn(padCatalog, emotion)
  ? padCatalog[emotion] : neutralPad;
const padEase = t => 1 - (1 - Math.max(0, Math.min(1, t))) ** 3;
const interpolatePad = (current, target, t) => {
  if (t <= 0) return current.slice();
  if (t >= 1) return target.slice();
  const eased = padEase(t);
  return current.map((value, i) => value + (target[i] - value) * eased);
};
const emotionNames = catalogs.emotion;
// Eye parameters: width, height, vertical offset, slant, corner radius,
// upper and lower curve (positive shifts down). Each has a left/right value.
const poses = {
  neutral:   [[44,44],[50,50],[0,0],[0,0],[15,15],[0,0],[0,0]],
  happy:     [[56,56],[25,25],[1,1],[0,0],[11,11],[-10,-10],[-18,-18]],
  excited:   [[51,51],[67,67],[-8,-8],[-.13,.13],[21,21],[-8,-8],[-15,-15]],
  curious:   [[49,35],[69,34],[-11,8],[-.16,.16],[16,13],[0,6],[-3,0]],
  thinking:  [[47,43],[31,41],[-3,5],[.18,-.05],[11,15],[10,1],[0,-3]],
  focused:   [[57,57],[31,31],[2,2],[.18,-.18],[6,6],[6,6],[0,0]],
  surprised: [[55,55],[82,82],[-4,-4],[0,0],[26,26],[-14,-14],[8,8]],
  concerned: [[43,43],[47,47],[6,6],[-.27,.27],[12,12],[4,4],[5,5]],
  empathetic:[[51,51],[39,39],[2,2],[-.11,.11],[18,18],[-5,-5],[-10,-10]],
  sad:       [[39,39],[31,31],[15,15],[-.28,.28],[9,9],[8,8],[9,9]],
  wink:      [[48,54],[48,3],[0,7],[-.08,.04],[16,2],[0,-9],[-4,-9]],
  confused:  [[36,48],[32,58],[9,-7],[.27,.22],[7,15],[12,-3],[0,5]],
  serious:   [[53,53],[40,40],[3,3],[0,0],[4,4],[0,0],[0,0]],
  sleepy:    [[48,48],[15,15],[10,10],[-.06,.06],[6,6],[7,7],[-1,-1]],
  alert:     [[37,37],[72,72],[-7,-7],[.03,-.03],[7,7],[-4,-4],[0,0]]
};
const $ = id => document.getElementById(id);
const canvas = document.querySelector("canvas:not(#layer-preview)");
const dockMode = typeof location !== "undefined" && location.pathname === "/companion";
const faceContext = canvas.getContext("2d");
let ctx = faceContext;
let style = __DEFAULT_STYLE__;
let availablePacks = [];
let packManifest, packGeneration = 0;
let packGalleryKey = "", packCards = new Map();
const mix = (a, b, t) => a + (b - a) * t;
const ease = value => {
  const t = Math.max(0, Math.min(1, value));
  return t * t * (3 - 2 * t);
};
const states = catalogs.operational_state;
let contract, started, duration, from, target;
let currentPad = neutralPad;
let currentEmotions = Object.fromEntries(emotionNames.map(name => [name, 0]));
let currentVariants = currentEmotions;
const emotionWeight = name => currentEmotions[name] || 0;
const pupilScale = () => 1 + .15 * currentPad[1] - .08 * currentPad[2];
let emotionSince = -Infinity, shadesSince = -Infinity;
const lowerShades = data => data.emotion === "wink" || data.operational_state === "completed";
const layerPolicy = __LAYER_RENDER_POLICY__;
const profile = () => Object.hasOwn(layerPolicy.profiles, style.performance_profile)
  ? style.performance_profile : "desktop";
const layerBudget = () => layerPolicy.profiles[profile()];
const targetFrameRate = () => reducedMotion.matches ? layerPolicy.profiles.lite.fps : layerBudget().fps;
const visualGlow = () => profile() === "desktop" ? style.glow : 0;
const pointer = {x: 0, y: 0, targetX: 0, targetY: 0};
let nextFrame = null, frameRate = 0, frameRequest = null, previousDraw = null;
let fpsStart = null, fpsFrames = 0, fpsSmoothed = null;
let lipTrack = null, lipRest = false, lipPolling = false;
let audioLipTrack = null, retiredAudioId = null;
let lipRequest = null, lipTimer = null;
let lipPreviewId = null, lipPreviewActive = false;
const mouthVisible = () => style.show_mouth || lipPreviewActive;

function lipSamples(data, previous = null) {
  if (!data || typeof data.playback_id !== "string" || !/^[a-f0-9]{32}$/.test(data.playback_id) ||
      !Number.isInteger(data.duration_ms) || data.duration_ms <= 0 || data.duration_ms > 120000 ||
      data.frame_ms !== 25) {
    throw new Error("Invalid mouth track");
  }
  const amplitudes = data.amplitudes ?? previous?.amplitudes;
  if (amplitudes !== previous?.amplitudes || !previous) {
    if (!Array.isArray(amplitudes) || amplitudes.length !== Math.ceil(data.duration_ms / data.frame_ms) ||
        amplitudes.some(value => !Number.isFinite(value) || value < 0 || value > 1)) {
      throw new Error("Invalid mouth amplitudes");
    }
  } else if (previous.duration_ms !== data.duration_ms) {
    throw new Error("Invalid mouth duration");
  }
  return amplitudes;
}

function acceptLipTrack(data, requestedAt, receivedAt, preview = false) {
  if (data === null) {
    lipTrack = null;
    return;
  }
  if (!Number.isFinite(data?.elapsed_ms) || data.elapsed_ms < 0 || data.elapsed_ms > data.duration_ms) {
    throw new Error("Invalid mouth offset");
  }
  const previous = lipTrack?.playback_id === data.playback_id ? lipTrack : null;
  const amplitudes = lipSamples(data, previous);
  const anchor = (requestedAt + receivedAt) / 2 - data.elapsed_ms;
  lipTrack = {...data, amplitudes, anchor, cursor: previous?.cursor ?? 0};
  if (preview) lipPreviewId = data.playback_id;
  if (data.playback_id !== lipPreviewId) lipRest = true;
}

function startAudioLipSync(data, audioCtx, startTime, onRetired) {
  const amplitudes = lipSamples(data);
  audioLipTrack = {...data, amplitudes, audioCtx, startTime, onRetired, confirmed: false};
  lipRest = true;
}

function confirmAudioLipSync(playbackId) {
  if (audioLipTrack?.playback_id === playbackId) audioLipTrack.confirmed = true;
}

function stopAudioLipSync(playbackId) {
  if (audioLipTrack?.playback_id !== playbackId) return;
  audioLipTrack = null;
  retiredAudioId = playbackId;
  if (lipTrack?.playback_id === playbackId) lipTrack = null;
  stopLipRequest();
  pollLipSync();
}

function mouthOpening(now) {
  if (audioLipTrack) {
    const {audioCtx, startTime, duration_ms, frame_ms, amplitudes} = audioLipTrack;
    const elapsed = (audioCtx.currentTime - startTime) * 1000;
    return elapsed < 0 || elapsed >= duration_ms
      ? 0 : amplitudes[Math.floor(elapsed / frame_ms)];
  }
  if (!lipTrack) return lipRest ? 0 : null;
  lipTrack.cursor = Math.max(lipTrack.cursor, now - lipTrack.anchor);
  if (lipTrack.cursor >= lipTrack.duration_ms) {
    return lipTrack.playback_id === lipPreviewId && !lipRest ? null : 0;
  }
  return lipTrack.amplitudes[Math.floor(lipTrack.cursor / lipTrack.frame_ms)];
}

async function pollLipSync() {
  if (!lipPolling || lipRequest || document.visibilityState === "hidden") return;
  clearTimeout(lipTimer);
  const request = new AbortController();
  lipRequest = request;
  const timeout = setTimeout(() => request.abort(), 500);
  const query = lipTrack ? "?playback_id=" + lipTrack.playback_id : "";
  const confirmedAudio = audioLipTrack?.confirmed ? audioLipTrack : null;
  const requestedAt = performance.now();
  try {
    const response = await fetch(lipSyncEndpoint + query, {cache: "no-store", signal: request.signal});
    if (!response.ok) throw new Error("Mouth track unavailable");
    const {track} = await response.json();
    if (lipRequest === request) {
      acceptLipTrack(track?.playback_id === retiredAudioId ? null : track, requestedAt, performance.now());
      if (confirmedAudio && audioLipTrack === confirmedAudio && track?.playback_id !== confirmedAudio.playback_id) {
        confirmedAudio.onRetired();
      }
    }
  } catch {
    if (lipRequest === request) lipTrack = null;
  } finally {
    clearTimeout(timeout);
    if (lipRequest === request) {
      lipRequest = null;
      lipTimer = setTimeout(pollLipSync, 100);
    }
  }
}

function startLipSync() {
  lipPolling = true;
  pollLipSync();
}

function stopLipRequest() {
  clearTimeout(lipTimer);
  lipRequest?.abort();
  lipRequest = null;
}

function showLipPreview(active) {
  if (lipPreviewActive === active) return;
  lipPreviewActive = active;
  reflectExpression();
  $("lip-sync-demo-status").textContent = !active ? "Vista previa finalizada."
    : "Vista previa de pulsos y silencios.";
}

function resetFpsMonitor() {
  fpsStart = fpsSmoothed = null;
  fpsFrames = 0;
}

function measureFps(now) {
  if (!style.show_fps) return;
  if (fpsStart === null || now - fpsStart > 2000) {
    fpsStart = now;
    fpsFrames = 0;
    fpsSmoothed = null;
    return;
  }
  fpsFrames++;
  const elapsed = now - fpsStart;
  if (elapsed < 500) return;
  const actual = 1000 * fpsFrames / elapsed;
  fpsSmoothed = fpsSmoothed === null ? actual : .65 * fpsSmoothed + .35 * actual;
  const target = targetFrameRate();
  $("fps-monitor").textContent = Math.round(fpsSmoothed) + "/" + target +
    " FPS · " + profile() + " · caché: " + (packManifest?.tints?.size || 0) + "/24";
  fpsStart = now;
  fpsFrames = 0;
}

function frameDue(now) {
  if (document.visibilityState === "hidden") return false;
  const rate = targetFrameRate();
  const interval = 1000 / rate;
  if (frameRate !== rate || nextFrame === null) {
    frameRate = rate;
    nextFrame = now;
  }
  if (now + .01 < nextFrame) return false;
  // Keep the cadence at high refresh rates without rendering catch-up frames.
  nextFrame += interval * (1 + Math.max(0, Math.floor((now - nextFrame) / interval)));
  return true;
}

function startFaceRender() {
  if (frameRequest === null && document.visibilityState !== "hidden") {
    frameRequest = requestAnimationFrame(render);
  }
}

function resetPointer() {
  pointer.targetX = pointer.targetY = 0;
}

function updatePointer(event) {
  if (profile() !== "desktop" || reducedMotion.matches) return;
  const bounds = (event.currentTarget || canvas).getBoundingClientRect();
  if (!bounds.width || !bounds.height) return;
  pointer.targetX = Math.max(-1, Math.min(1, 2 * (event.clientX - bounds.left) / bounds.width - 1));
  pointer.targetY = Math.max(-1, Math.min(1, 2 * (event.clientY - bounds.top) / bounds.height - 1));
}

function advancePointer(dt) {
  if (profile() !== "desktop" || reducedMotion.matches) {
    pointer.x = pointer.y = 0;
    resetPointer();
  } else {
    const follow = 1 - Math.exp(-dt / 95);
    pointer.x = mix(pointer.x, pointer.targetX, follow);
    pointer.y = mix(pointer.y, pointer.targetY, follow);
  }
}
const behaviorProfiles = {
  desktop: {breath: 1.4, reflection: 1, blinkWait: [2800, 5500], blinkTiming: [65, 115]},
  embedded: {breath: .65, reflection: .7, blinkWait: [3600, 6500], blinkTiming: [75, 130]},
  lite: {breath: 0, reflection: .45, blinkWait: [4800, 7600], blinkTiming: [90, 150]}
};
const stillBehavior = {x: 0, y: 0, bob: 0, blink: [0, 0], attention: 0};
let breathStarted = null, nextBlink = null, nextGlance = null;

function resetBehavior() {
  breathStarted = nextBlink = nextGlance = null;
}

function autonomousBlink(now, settings, desktop, strength) {
  if (strength <= .001) {
    nextBlink = null;
    return stillBehavior.blink;
  }
  const [close, reopen] = settings.blinkTiming;
  const gap = 220;
  const stagger = desktop ? 11 : 0;
  if (!nextBlink || now >= nextBlink.at + close + reopen + stagger + nextBlink.repeat) {
    nextBlink = {at: now + mix(...settings.blinkWait, Math.random()),
      repeat: desktop && Math.random() < .14 ? gap : 0};
  }
  if (now < nextBlink.at) return stillBehavior.blink;
  const age = now - nextBlink.at;
  const pulse = elapsed => ease(elapsed / close) * (1 - ease((elapsed - close) / reopen));
  const blinkFor = elapsed => strength * (pulse(elapsed) + (nextBlink.repeat ? pulse(elapsed - gap) : 0));
  return [blinkFor(age), blinkFor(age - stagger)];
}

function idleGlance(now, idle) {
  if (idle <= .001) {
    nextGlance = null;
    return stillBehavior;
  }
  if (!nextGlance || now >= nextGlance.at + 560) {
    nextGlance = {
      at: now + mix(2300, 5700, Math.random()),
      x: (Math.random() < .5 ? -1 : 1) * mix(.13, .24, Math.random()),
      y: mix(-.13, .08, Math.random())
    };
  }
  if (now < nextGlance.at) return stillBehavior;
  const age = now - nextGlance.at;
  const blend = idle * ease(age / 110) * (1 - ease((age - 285) / 275));
  return {x: nextGlance.x * blend, y: nextGlance.y * blend};
}

function avatarBehavior(now, state) {
  const closed = Math.max(ease((emotionWeight("sleepy") - .15) / .5),
    ease((emotionWeight("wink") - .1) / .5), ease((emotionWeight("happy") - .55) / .28));
  const idle = state.idle || 0;
  const attention = (state.listening || 0) * (1 - closed);
  if (reducedMotion.matches) return {...stillBehavior, attention};

  const name = profile();
  const desktop = name === "desktop";
  const settings = behaviorProfiles[name];
  const awake = 1 - (state.suspended || 0) - (state.offline || 0);
  const glance = desktop ? idleGlance(now, idle * (1 - closed)) : stillBehavior;
  const reflection = settings.reflection * (1 - closed) *
    (.34 * (state.thinking || 0) + .24 * (state.generating || 0) + .28 * (state.executing || 0));
  const rest = idle + (state.completed || 0);
  let bob = 0;
  if (settings.breath && rest > 0) {
    breathStarted ??= now;
    const phase = (now - breathStarted) * Math.PI / 2000;
    bob = settings.breath * rest * Math.sin(phase + (desktop ? .16 * Math.sin(.53 * phase) : 0));
  }
  return {
    x: reflection + glance.x, y: -.75 * reflection + glance.y, bob, attention,
    blink: autonomousBlink(now, settings, desktop, awake * (1 - closed))
  };
}

// Shift the eye line while keeping both ends of its artboard inside the canvas.
function shiftEyeLayers(context, bob) {
  if (!bob) return;
  const inset = Math.abs(bob);
  context.translate(0, bob + inset);
  context.scale(1, 1 - inset / 120);
}

let pending = 0, revision = 0, writes = Promise.resolve();

function visual(data) {
  const emotion = Object.hasOwn(poses, data.emotion) ? data.emotion : "neutral";
  const strength = emotion === "wink"
    ? 1 - (1 - data.intensity) ** 3 : data.intensity;
  const eyes = poses[emotion].map((pair, i) =>
    pair.map((value, side) => mix(poses.neutral[i][side], value, strength)));
  const pad = padFor(emotion).map(value => value * data.intensity);
  return {
    eyes,
    pad,
    emotions: emotionNames.map(name => name === emotion ? data.intensity : 0),
    variants: emotionNames.map(name => name === emotion ? data.intensity : 0),
    weights: states.map(state => Number(state === data.operational_state)),
    rhythm: Number(data.speaking || data.operational_state === "speaking")
  };
}

function sample(now) {
  const progress = reducedMotion.matches || duration === 0 ? 1 : (now - started) / duration;
  if (progress <= 0) return from;
  if (progress >= 1) return target;
  const t = padEase(progress);
  return {
    pad: interpolatePad(from.pad, target.pad, progress),
    emotions: from.emotions.map((v, i) => mix(v, target.emotions[i], t)),
    variants: from.variants.map((v, i) => mix(v, target.variants[i], t)),
    eyes: from.eyes.map((pair, i) => pair.map((v, side) => mix(v, target.eyes[i][side], t))),
    weights: from.weights.map((v, i) => mix(v, target.weights[i], t)),
    rhythm: mix(from.rhythm, target.rhythm, t)
  };
}

function apply(data) {
  const json = JSON.stringify(data, null, 2);
  if (contract && json === JSON.stringify(contract, null, 2)) return;
  const now = performance.now();
  const next = visual(data);
  from = contract ? sample(now) : next;
  target = next;
  started = now;
  duration = reducedMotion.matches ? 0 : Math.max(350, Math.min(450, data.transition_ms));
  if (contract && data.emotion !== contract.emotion) emotionSince = now;
  if (contract && lowerShades(data) !== lowerShades(contract)) shadesSince = now;
  contract = data;
  if (!data.speaking && data.operational_state !== "speaking") lipRest = false;
  if (dockMode) { $("dock-state").textContent = data.operational_state; return; }
  reflectExpression();
}

function reflectExpression() {
  const data = lipPreviewActive
    ? {...contract, operational_state: "speaking", speaking: true} : contract;
  $("contract").textContent = JSON.stringify(data, null, 2);
  $("pad-vector").textContent = target.pad.map(value => value.toFixed(2)).join(" / ");
  for (const [field, values] of Object.entries(catalogs)) {
    for (const value of values) {
      $(field + "-" + value).setAttribute("aria-pressed", String(data[field] === value));
    }
  }
  for (const field of ["intensity", "transition_ms"]) {
    $(field).value = data[field];
    $(field + "-value").value = $(field).value;
  }
  $("speaking").checked = data.speaking;
}

canvas.addEventListener("pointermove", updatePointer);
canvas.addEventListener("pointerleave", resetPointer);
document.addEventListener("visibilitychange", () => {
  nextFrame = previousDraw = null;
  resetFpsMonitor();
  resetPointer();
  if (document.visibilityState === "hidden") {
    stopLipRequest();
    lipTrack = null;
    if (frameRequest !== null) cancelAnimationFrame(frameRequest);
    frameRequest = null;
  } else {
    resetBehavior();
    pollLipSync();
    startFaceRender();
  }
});
reducedMotion.addEventListener("change", () => {
  resetBehavior();
  resetPointer();
  nextFrame = null;
  if (contract) {
    from = target;
    duration = 0;
    started = performance.now();
  }
});

async function expressionRequest(options) {
  const response = await fetch(endpoint, {cache: "no-store", ...options});
  if (!response.ok) throw new Error("Expression request failed");
  return response.json();
}

async function poll() {
  const version = revision;
  try {
    if (!pending) {
      const data = await expressionRequest();
      if (version === revision) {
        apply(data);
        $("status").textContent = "";
      }
    }
  } catch {
    if (version === revision) $("status").textContent = "Connection unavailable";
  } finally {
    setTimeout(poll, 150);
  }
}

function update(change) {
  pending++;
  revision++;
  writes = writes.then(async () => {
    const {fallback_applied, ...current} = contract;
    try {
      apply(await expressionRequest({
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({...current, ...change})
      }));
      $("status").textContent = "";
    } catch {
      $("status").textContent = "Expression update failed";
    } finally {
      pending--;
    }
  });
}

if (!dockMode) {
for (const [field, values] of Object.entries(catalogs)) {
  for (const value of values) {
    const button = document.createElement("button");
    button.id = field + "-" + value;
    button.textContent = value;
    button.onclick = () => update({[field]: value});
    $(field).append(button);
  }
}
for (const field of ["intensity", "transition_ms"]) {
  $(field).oninput = event => { $(field + "-value").value = event.target.value; };
  $(field).onchange = event => update({[field]: Number(event.target.value)});
}
$("speaking").onchange = event => update({speaking: event.target.checked});
$("fallback").onclick = () => update({emotion: "invalid-emotion"});
const lipDemo = $("lip-sync-demo");
if (lipDemo) lipDemo.onclick = async () => {
  lipDemo.disabled = true;
  const requestedAt = performance.now();
  try {
    const response = await fetch(lipSyncEndpoint + "/demo", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: "{}",
    });
    if (response.status === 409) {
      if (!lipPreviewActive) $("lip-sync-demo-status").textContent = "Hay una reproducción activa.";
      return;
    }
    if (!response.ok) throw new Error("Mouth demo unavailable");
    const {track} = await response.json();
    if (!track) throw new Error("Mouth demo unavailable");
    stopLipRequest();
    acceptLipTrack(track, requestedAt, performance.now(), true);
    pollLipSync();
  } catch {
    $("lip-sync-demo-status").textContent = "No se pudo iniciar la vista previa.";
  } finally {
    lipDemo.disabled = false;
  }
};
$("zoom").onclick = event => {
  event.currentTarget.setAttribute("aria-pressed", String(canvas.classList.toggle("zoom")));
};

}

const styleEndpoint = "/api/style";
const styleSliders = __STYLE_RANGES__;
const styleLabels = {
  glow: "Brillo", eye_scale: "Tamaño", eye_spacing: "Separación", corner_radius: "Redondez"
};
const styleFields = [
  "shape", "eyewear", "headwear", "left_color", "right_color", "alert_color",
  "background_color", "accessory_color", "show_blush", "show_mouth", "performance_profile",
  "pack_tint_enabled", "show_fps", ...Object.keys(styleSliders)
];
let styleWrites = Promise.resolve();
let confirmedLayers = {}, renderedLayers = {}, layerDraft = null;
const pendingLayers = [];
let layerView = null, editorPack = null, editorOrder = "", layerRows = new Map();
let frameLayerLimits = new Map();
const layerPreview = !dockMode && $("layer-preview");
const layerPreviewContext = layerPreview?.getContext?.("2d");
let previewOnscreen = true;
layerPreview?.addEventListener?.("pointermove", updatePointer);
layerPreview?.addEventListener?.("pointerleave", resetPointer);
if (layerPreviewContext && typeof IntersectionObserver !== "undefined") {
  new IntersectionObserver(([entry]) => { previewOnscreen = entry.isIntersecting; }).observe(layerPreview);
}

function layerPreviewActive() {
  return layerPreviewContext && previewOnscreen && packManifest?.render_mode === "layered";
}

function activePackId() {
  return style.render_mode === "pack" ? style.pack_id : null;
}

function previewLayers() {
  const id = activePackId();
  let values = {...confirmedLayers};
  for (const change of [...pendingLayers, layerDraft]) {
    if (!change || change.pack_id !== id) continue;
    if (change.reset_layers) values = {};
    for (const [key, fields] of Object.entries(change.layer_edits || {})) {
      if (fields === null) delete values[key];
      else values[key] = {...(Object.hasOwn(values, key) ? values[key] : {}), ...fields};
    }
  }
  renderedLayers = values;
}

function effectiveLayers() {
  if (layerView?.pack === packManifest && layerView.overrides === renderedLayers) return layerView;
  const slots = packManifest.layer_contract.layers;
  const edited = slots.map(layer => {
    if (!Object.hasOwn(renderedLayers, layer.layer_id)) return layer;
    const fields = renderedLayers[layer.layer_id];
    return {...layer, base: {...layer.base, ...fields}, auto_pivot: layer.auto_pivot && !Object.hasOwn(fields, "pivot")};
  });
  edited.sort((a, b) => a.base.z_index - b.base.z_index
    || layerPolicy.order.indexOf(a.role) - layerPolicy.order.indexOf(b.role));
  layerView = {pack: packManifest, overrides: renderedLayers, slots: edited,
    byRole: new Map(edited.map(layer => [layer.role, layer]))};
  return layerView;
}

function editLayer(layer, fields, preview = false) {
  if (editorPack !== packManifest || !activePackId()) return;
  const change = {pack_id: activePackId(), layer_edits: {[layer.layer_id]: fields}};
  if (preview) {
    layerDraft = change;
    previewLayers();
  } else {
    updateStyle(change);
  }
}

function moveLayer(layer, direction) {
  const slots = [...effectiveLayers().slots].reverse();
  const index = slots.findIndex(slot => slot.layer_id === layer.layer_id);
  const neighbor = index + direction;
  if (index < 0 || neighbor < 0 || neighbor >= slots.length) return;
  let indices = slots.map(slot => slot.base.z_index);
  if (new Set(indices).size !== indices.length) {
    const top = Math.min(layerPolicy.z_range[1], Math.max(indices[0], layerPolicy.z_range[0] + slots.length - 1));
    indices = indices.map((_, i) => top - i);
  }
  [slots[index], slots[neighbor]] = [slots[neighbor], slots[index]];
  const edits = Object.fromEntries(slots.flatMap((slot, i) => slot.base.z_index === indices[i]
    ? [] : [[slot.layer_id, {z_index: indices[i]}]]));
  updateStyle({pack_id: activePackId(), layer_edits: edits});
}

function layerButton(label, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.onclick = action;
  return button;
}

function createLayerRow(layer) {
  const item = document.createElement("li");
  const fields = document.createElement("fieldset");
  const legend = document.createElement("legend");
  legend.textContent = layer.layer_id === layer.role ? layer.layer_id : `${layer.layer_id} · ${layer.role}`;
  const current = () => effectiveLayers().byRole.get(layer.role).base;
  const visibility = document.createElement("label");
  const visible = document.createElement("input");
  visible.type = "checkbox";
  visible.onchange = () => editLayer(layer, {visible: visible.checked});
  visibility.append(visible, " Visible");
  const controls = document.createElement("div");
  controls.className = "layer-actions";
  const up = layerButton("Subir", () => moveLayer(layer, -1));
  const down = layerButton("Bajar", () => moveLayer(layer, 1));
  const reset = layerButton("Restaurar capa", () => editLayer(layer, null));
  const order = document.createElement("span");
  controls.append(up, down, reset, order);
  const status = document.createElement("p");
  status.className = "layer-status";
  fields.append(legend, visibility, controls, status);
  const geometry = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = "Geometría";
  geometry.append(summary);
  fields.append(geometry);
  const sliders = [];
  for (const [key, axis, name] of [["anchor", 0, "Anclaje X"], ["anchor", 1, "Anclaje Y"],
    ["pivot", 0, "Pivote X"], ["pivot", 1, "Pivote Y"], ["scale", null, "Escala base"]]) {
    const label = document.createElement("label");
    label.className = "slider";
    const input = document.createElement("input");
    const value = document.createElement("span");
    value.setAttribute("aria-hidden", "true");
    const [min, max] = axis === null ? layerPolicy.scale_range : [0, 1];
    Object.assign(input, {type: "range", min, max, step: .01});
    const edited = () => ({[key]: axis === null ? Number(input.value)
      : current()[key].map((coordinate, i) => i === axis ? Number(input.value) : coordinate)});
    input.oninput = () => {
      value.textContent = input.value;
      editLayer(layer, edited(), true);
    };
    input.onchange = () => editLayer(layer, edited());
    label.append(name, value, input);
    geometry.append(label);
    sliders.push({input, value, read: base => axis === null ? base[key] : base[key][axis]});
  }
  item.append(fields);
  return {item, visible, up, down, reset, order, status, sliders};
}

function updateLayerStatus(slots) {
  const budget = layerBudget();
  for (const {layer_id, role, base} of slots) {
    const row = layerRows.get(layer_id);
    if (!row) continue;
    const flags = frameLayerLimits.get(role);
    let message = "";
    if (base.visible) {
      if (budget.omitted.includes(role) || flags?.has("omitted")) message = "Omitida por el presupuesto";
      else if (flags?.has("baked")) message = "Sustituida en la composición precompuesta";
      else if (budget.frozen.includes(role) || flags?.has("frozen")) message = "Animación congelada por el presupuesto";
    }
    row.status.hidden = !message;
    if (row.status.textContent !== message) row.status.textContent = message;
  }
}

function renderLayerEditor() {
  if (dockMode) return;
  const editor = $("layer-editor");
  editor.hidden = packManifest?.render_mode !== "layered";
  if (editorPack !== packManifest || editor.hidden) {
    editorPack = packManifest;
    editorOrder = "";
    layerRows = new Map();
    frameLayerLimits = new Map();
    $("layer-list").replaceChildren();
  }
  if (editor.hidden) return;
  const budget = layerBudget();
  $("layer-budget").textContent = `${profile()} · hasta ${budget.max_active} capas activas / ${budget.max_animated} animadas por composición`;
  const slots = [...effectiveLayers().slots].reverse();
  const order = slots.map(layer => layer.layer_id).join(" ");
  if (order !== editorOrder) {
    const focus = document.activeElement;
    for (const layer of slots) {
      if (!layerRows.has(layer.layer_id)) layerRows.set(layer.layer_id, createLayerRow(layer));
    }
    $("layer-list").replaceChildren(...slots.map(layer => layerRows.get(layer.layer_id).item));
    if (focus && $("layer-list").contains(focus)) focus.focus();
    editorOrder = order;
  }
  slots.forEach(({layer_id, base}, index) => {
    const row = layerRows.get(layer_id);
    row.visible.checked = base.visible;
    row.up.disabled = index === 0;
    row.down.disabled = index === slots.length - 1;
    row.reset.disabled = !Object.hasOwn(renderedLayers, layer_id);
    row.order.textContent = `z ${base.z_index}`;
    for (const {input, value, read} of row.sliders) {
      input.value = read(base);
      value.textContent = input.value;
    }
  });
  $("reset-layers").disabled = !Object.keys(renderedLayers).length;
  updateLayerStatus(slots);
}

function option(value, name = value) {
  const entry = document.createElement("option");
  entry.value = value;
  entry.textContent = name;
  return entry;
}

if (!dockMode) for (const [field, [min, max]] of Object.entries(styleSliders)) {
  const label = document.createElement("label");
  label.className = "slider";
  label.append(styleLabels[field]);
  const output = document.createElement("output");
  output.id = field + "-value";
  const input = document.createElement("input");
  Object.assign(input, {id: field, type: "range", min, max, step: .01});
  output.setAttribute("for", field);
  input.oninput = () => {
    output.value = input.value;
    style = {...style, [field]: Number(input.value)};
  };
  label.append(output, input);
  $("style-sliders").append(label);
}

// Use only URLs in the server's validated manifest and the matching pack namespace.
function renderGallery(packs) {
  const key = JSON.stringify(packs);
  if (key !== packGalleryKey) {
    packGalleryKey = key;
    packCards = new Map();
    $("pack-gallery").replaceChildren(...packs.map(pack => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "pack-card";
      const preview = document.createElement("span");
      preview.className = "pack-preview";
      const layers = pack.layers || {};
      const urls = pack.render_mode === "layered"
        ? ["base", "sclera", "iris", "iris_left", "iris_right", "eyelids",
          "eyelid_upper", "eyelid_lower", "brows", "highlights"].map(name => layers[name])
        : [pack.sprites?.neutral];
      const prefix = "/api/packs/" + encodeURIComponent(pack.pack_id) + "/sprites/";
      for (const url of urls) {
        if (!safePackUrl(url, prefix)) continue;
        const image = document.createElement("img");
        image.alt = "";
        image.loading = "lazy";
        image.onerror = () => { image.hidden = true; };
        image.src = url;
        preview.append(image);
      }
      const title = document.createElement("span");
      title.textContent = pack.name;
      const version = document.createElement("small");
      version.textContent = pack.render_mode === "layered" ? "v2 capas" : "v1 sprite";
      button.append(preview, title, version);
      button.onclick = () => updateStyle({render_mode: "pack", pack_id: pack.pack_id});
      packCards.set(pack.pack_id, button);
      return button;
    }));
  }
  for (const [id, button] of packCards) {
    button.setAttribute("aria-pressed", String(style.render_mode === "pack" && style.pack_id === id));
  }
}

function packNotice(message = "") {
  if (dockMode) return;
  const element = $("pack-render-status");
  if (element.textContent !== message) element.textContent = message;
  element.hidden = !message;
}

function showPackDiagnostics(diagnostics) {
  const element = $("packs-diagnostics");
  const messages = [];
  if (diagnostics?.directory_status === "packs_directory_missing") messages.push("Carpeta de packs no encontrada.");
  if (diagnostics?.directory_status === "packs_directory_unreadable") messages.push("Carpeta de packs no accesible.");
  if (diagnostics?.invalid_count) messages.push(
    diagnostics.invalid_count + " pack(s) inválido(s). " + diagnostics.valid_count + " válido(s)."
    + " (" + (diagnostics.codes || []).join(", ") + ")");
  element.textContent = messages.join(" ");
  element.hidden = !messages.length;
}

function applyStyle(data, refreshPack) {
  const previousId = style.render_mode === "pack" ? style.pack_id : null;
  const previousProfile = profile();
  const previousMonitor = style.show_fps;
  style = data.style;
  confirmedLayers = data.layer_overrides || {};
  if (layerDraft?.pack_id !== activePackId()) layerDraft = null;
  previewLayers();
  if (previousMonitor !== style.show_fps || previousProfile !== profile()) {
    resetFpsMonitor();
    $("fps-monitor").hidden = !style.show_fps;
    $("fps-monitor").textContent = style.show_fps ? "Midiendo FPS…" : "";
  }
  if (previousProfile !== profile()) {
    frameLayerLimits = new Map();
    nextFrame = previousDraw = null;
    resetBehavior();
    resetPointer();
    pointer.x = pointer.y = 0;
  }
  if (!dockMode) {
  const descriptions = {
    desktop: "Hasta 60 FPS · capas completas y seguimiento del puntero.",
    embedded: "Hasta 30 FPS · simulación visual 5 V / ESP32-S3, no certificación de hardware real.",
    lite: "Hasta 15 FPS · fondo negro, alto contraste y efectos reducidos."
  };
  $("profile-note").textContent = descriptions[profile()];
  availablePacks = data.packs;
  renderGallery(availablePacks);
  showPackDiagnostics(data.packs_diagnostics);
  $("presets").replaceChildren(...data.presets.map(preset => {
    const button = document.createElement("button");
    button.textContent = preset;
    button.setAttribute("aria-pressed", String(preset === style.preset));
    button.onclick = () => updateStyle({preset});
    return button;
  }));
  $("shape").replaceChildren(...data.shapes.map(value => option(value)));
  $("eyewear").replaceChildren(...data.eyewear_styles.map(value => option(value)));
  $("headwear").replaceChildren(...data.headwear_styles.map(value => option(value)));
  $("pack_id").replaceChildren(
    option("", "Seleccionar pack"), ...availablePacks.map(pack => option(
      pack.pack_id, pack.name + (pack.render_mode === "layered" ? " · v2 capas" : " · v1 sprite")
    ))
  );
  $("pack_id").options[0].disabled = true;
  $("pack_id").disabled = availablePacks.length === 0;
  $("pack_id").value = style.pack_id || "";
  if ($("pack_id").selectedIndex < 0) $("pack_id").selectedIndex = 0;
  $("render_mode").disabled = false;
  $("render_mode").options[1].disabled = availablePacks.length === 0;
  $("render_mode").value = style.render_mode;
  $("pack-note").hidden = availablePacks.length !== 0;
  $("pack-note").textContent = "Instala un pack válido en .ai-workspace/face/packs/ " +
    "o en la carpeta indicada con --packs-dir.";
  for (const field of styleFields) {
    const input = $(field);
    input.disabled = false;
    if (input.type === "checkbox") input.checked = style[field];
    else input.value = style[field];
    if (field in styleSliders) $(field + "-value").value = input.value;
  }
  renderNamedProfiles(data.named_profiles || []);
  }
  const id = style.render_mode === "pack" ? style.pack_id : null;
  if (id !== previousId || refreshPack) {
    packManifest = null;
    packNotice();
    const generation = ++packGeneration;
    if (id) {
      packNotice("Cargando pack; vista procedural temporal.");
      loadPack(id, generation);
    }
  }
  renderLayerEditor();
}

// History contains confirmed styles only: slider previews never become entries.
class StyleHistory {
  constructor(limit = 30) { this.limit = limit; this.entries = []; this.index = -1; }
  record(value) {
    const snapshot = {...value};
    if (this.index >= 0 && JSON.stringify(this.entries[this.index]) === JSON.stringify(snapshot)) return;
    this.entries.splice(this.index + 1);
    this.entries.push(snapshot);
    if (this.entries.length > this.limit) this.entries.shift();
    this.index = this.entries.length - 1;
  }
  peek(direction) { return this.entries[this.index + direction]; }
  accept(direction) { if (this.peek(direction)) this.index += direction; }
}
const styleHistory = new StyleHistory();
let committedStyle = null;
let namedProfileKey = null;
function historyButtons() {
  $("style-undo").disabled = !styleHistory.peek(-1);
  $("style-redo").disabled = !styleHistory.peek(1);
}
function acceptStyle(data, refreshPack = false, record = true) {
  applyStyle(data, refreshPack);
  committedStyle = styleSnapshot(data);
  if (record) styleHistory.record(committedStyle);
  historyButtons();
}
function styleSnapshot(data) {
  return {...data.style, layer_overrides: data.layer_overrides || {}};
}
async function styleRequest(path, value) {
  const response = await fetch(styleEndpoint + path, {cache: "no-store", ...(value === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(value)
  })});
  if (!response.ok) throw new Error("Style request failed");
  return response.json();
}
function updateStyle(change) {
  const layerChange = change?.layer_edits || change?.reset_layers;
  if (layerChange) {
    layerDraft = null;
    pendingLayers.push(change);
    previewLayers();
    renderLayerEditor();
  }
  styleWrites = styleWrites.then(async () => {
    $("style-status").textContent = "";
    try {
      let data;
      try {
        data = await styleRequest("", change);
      } finally {
        if (layerChange) pendingLayers.shift();
      }
      acceptStyle(data, !change);
      if (change?.render_mode === "pack" && style.render_mode === "eyes") {
        $("style-status").textContent = "Pack no disponible. Se muestran los ojos.";
      }
    } catch {
      if (committedStyle) {
        const {layer_overrides, ...confirmedStyle} = committedStyle;
        style = confirmedStyle;
        confirmedLayers = layer_overrides;
      }
      previewLayers();
      renderLayerEditor();
      $("style-status").textContent = "No se pudo actualizar el estilo.";
    }
  });
}
function moveStyleHistory(direction) {
  styleWrites = styleWrites.then(async () => {
    const next = styleHistory.peek(direction);
    if (!next) return;
    try {
      const data = await styleRequest("", next);
      acceptStyle(data, false, false);
      styleHistory.accept(direction);
      // A pack may have disappeared since the snapshot was recorded.
      if (JSON.stringify(committedStyle) !== JSON.stringify(next)) {
        styleHistory.entries[styleHistory.index] = committedStyle;
      }
      historyButtons();
      $("style-status").textContent = "";
    } catch {
      $("style-status").textContent = "No se pudo restaurar el estilo.";
    }
  });
}
function renderNamedProfiles(names) {
  const select = $("named-profiles");
  const key = style.render_mode === "pack" ? style.pack_id : "__procedural__";
  const previous = key === namedProfileKey ? select.value : "";
  if (namedProfileKey !== key) $("named-name").value = "";
  namedProfileKey = key;
  select.replaceChildren(option("", "Seleccionar perfil"), ...names.map(name => option(name)));
  select.value = names.includes(previous) ? previous : "";
  select.disabled = !names.length;
  $("named-apply").disabled = $("named-delete").disabled = !select.value;
}
if (!dockMode) {
$("style-undo").onclick = () => moveStyleHistory(-1);
$("style-redo").onclick = () => moveStyleHistory(1);
document.addEventListener("keydown", event => {
  if (!event.ctrlKey || event.altKey || event.metaKey || event.defaultPrevented) return;
  const target = event.target;
  if (target?.isContentEditable || target?.tagName === "TEXTAREA" ||
      (target?.tagName === "INPUT" && !["range", "color", "checkbox", "radio", "button"].includes(target.type))) return;
  const key = event.key.toLowerCase();
  const direction = key === "y" || (key === "z" && event.shiftKey) ? 1 : key === "z" ? -1 : 0;
  const section = $("style-title").closest("section");
  if (!direction || section.closest("[hidden]") || !styleHistory.peek(direction)) return;
  event.preventDefault();
  moveStyleHistory(direction);
});
for (const field of styleFields) {
  $(field).disabled = true;
  if (field.endsWith("_color")) {
    $(field).oninput = ({target: input}) => { style = {...style, [field]: input.value}; };
  }
  $(field).onchange = ({target: input}) => {
    let value = input.value;
    if (input.type === "checkbox") value = input.checked;
    if (field in styleSliders) value = Number(value);
    updateStyle({[field]: value});
  };
}
$("pack_id").disabled = true;
$("pack_id").onchange = event => updateStyle({render_mode: "pack", pack_id: event.target.value});
$("render_mode").onchange = event => updateStyle(event.target.value === "pack" ? {
  render_mode: "pack", pack_id: $("pack_id").value || availablePacks[0].pack_id
} : {render_mode: "eyes"});
$("refresh-style").onclick = () => updateStyle();
$("reset-pack-style").onclick = () => updateStyle({reset_pack_style: true});
$("reset-layers").onclick = () => updateStyle({pack_id: activePackId(), reset_layers: true});
const profileLimit = 128 * 1024;
function profileAction(action) {
  styleWrites = styleWrites.then(async () => {
    const status = $("avatar-profile-status");
    status.textContent = "";
    try {
      await action(status);
    } catch {
      status.textContent = "No se pudo procesar el perfil. Comprueba el archivo y los permisos.";
    }
  });
}
$("export-profile").onclick = () => profileAction(async status => {
  const response = await fetch(styleEndpoint + "/profile/export", {cache: "no-store"});
  if (!response.ok) throw new Error("Profile export failed");
  const blob = await response.blob();
  if (blob.size > profileLimit) throw new Error("Profile size");
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "avatar-studio-profile.json";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  status.textContent = "Perfil exportado.";
});
$("named-profiles").onchange = () => {
  const name = $("named-profiles").value;
  $("named-apply").disabled = $("named-delete").disabled = !name;
  if (name) $("named-name").value = name;
};
for (const action of ["save", "apply", "delete"]) {
  $("named-" + action).onclick = () => {
    const name = action === "save" ? $("named-name").value : $("named-profiles").value;
    const pack_id = style.render_mode === "pack" ? style.pack_id : "__procedural__";
    profileAction(async status => {
      const data = await styleRequest("/profile/" + action, {name, pack_id});
      acceptStyle(data, false, action === "apply");
      if (action === "save") {
        $("named-profiles").value = name;
        $("named-profiles").onchange();
      }
      status.textContent = {save: "Perfil guardado.", apply: "Perfil aplicado.", delete: "Perfil eliminado."}[action];
    });
  };
}
let pendingImport = null, previewGeneration = 0;
function clearImportPreview() {
  pendingImport = null;
  $("import-preview").hidden = true;
}
$("import-profile").onclick = () => $("profile-file").click();
$("profile-file").onchange = event => {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  const generation = ++previewGeneration;
  clearImportPreview();
  profileAction(async status => {
    if (!file.size || file.size > profileLimit) throw new Error("Profile size");
    const response = await fetch(styleEndpoint + "/profile/preview", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: file
    });
    if (!response.ok) throw new Error("Profile preview failed");
    const data = await response.json();
    if (generation !== previewGeneration) return;
    pendingImport = file;
    $("import-summary").textContent = "Modo: " + data.render_mode +
      (data.pack_id ? " · Pack: " + data.pack_id : "") + " · " +
      data.pack_overrides + " ajustes de pack · " + data.named_profiles + " perfiles guardados · " +
      data.layer_overrides + " capas ajustadas en packs · " + data.named_layer_overrides + " en perfiles guardados.";
    $("import-present").textContent = "Packs disponibles: " + (data.present_packs.join(", ") || "ninguno");
    $("import-warnings").textContent = data.warnings.length
      ? "Packs no instalados: " + data.warnings.join(", ") : "";
    $("import-preview").hidden = false;
    status.textContent = "Vista previa lista. La configuración no ha cambiado.";
  });
};
$("cancel-import").onclick = () => {
  previewGeneration++;
  clearImportPreview();
  $("avatar-profile-status").textContent = "Importación cancelada.";
};
$("confirm-import").onclick = () => {
  const file = pendingImport;
  if (!file) return;
  clearImportPreview();
  profileAction(async status => {
    const response = await fetch(styleEndpoint + "/profile/import", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: file
    });
    if (!response.ok) throw new Error("Profile import failed");
    const data = await response.json();
    acceptStyle(data, true);
    status.textContent = data.warnings?.length
      ? "Perfil importado. Packs no instalados: " + data.warnings.join(", ")
      : "Perfil importado.";
  });
};
$("open-companion").onclick = () => window.open("/companion", "_blank",
  "popup,width=360,height=390,noopener,noreferrer");
historyButtons();
updateStyle();
}

async function loadPack(id, generation) {
  try {
    const response = await fetch("/api/packs/" + encodeURIComponent(id), {cache: "no-store"});
    if (!response.ok) throw new Error("Pack unavailable");
    const manifest = await response.json();
    if (generation !== packGeneration) return;
    if (manifest.layer_contract?.version !== layerPolicy.version) throw new Error("Unsupported layer contract");
    packManifest = {...manifest, prefix: "/api/packs/" + encodeURIComponent(id) + "/sprites/",
      layerByRole: new Map(manifest.layer_contract.layers.map(layer => [layer.role, layer])),
      images: new Map(), readySince: new Map(), tints: new Map()};
    // Preload the base and every declared override once per active pack.
    for (const map of [manifest.sprites, manifest.speaking_sprites, manifest.layers,
      ...Object.values(manifest.emotion_overrides || {})]) {
      for (const url of Object.values(map || {})) loadedSprite(url);
    }
    renderLayerEditor();
  } catch {
    if (generation === packGeneration) {
      packNotice("Pack no disponible. Se muestran ojos procedurales.");
    }
  }
}

function safePackUrl(url, prefix = packManifest?.prefix) {
  if (!prefix || typeof url !== "string" || !url.startsWith(prefix)) return false;
  const path = url.slice(prefix.length);
  try {
    const segments = path.split("/").map(decodeURIComponent);
    return segments.every(segment => segment && segment !== "." && segment !== ".."
      && !/[\\/:<>|?*\x00-\x1f]/.test(segment))
      && !/[?#]/.test(path) && /\.(png|svg)$/i.test(segments.at(-1));
  } catch { return false; }
}

function loadedSprite(url) {
  if (!url || !safePackUrl(url)) return null;
  const images = packManifest.images;
  if (!images.has(url)) {
    const image = new Image();
    images.set(url, image);
    image.src = url;
  }
  const image = images.get(url);
  return image.complete && image.naturalWidth && image.naturalHeight ? image : null;
}

function drawFlatPack(t, opening = null) {
  const layer = packManifest.layerByRole.get("sprite");
  if (!layer) return false;
  if (!layer.base.visible) return true;
  const {sprites, speaking_sprites: speakingSprites} = packManifest;
  const emotion = contract.emotion;
  const resting = loadedSprite(sprites[emotion]) || loadedSprite(sprites.neutral);
  const mouth = (opening === null ? contract.speaking : opening >= .08)
    ? loadedSprite(speakingSprites[emotion]) ||
      (opening !== null ? loadedSprite(speakingSprites.neutral) : null)
    : null;
  const image = mouth && (opening !== null || !resting || reducedMotion.matches || profile() === "lite"
    || Math.sin(t * 23) > 0) ? mouth : resting;
  if (!image) return false;
  const scale = Math.min(224 / image.naturalWidth, 224 / image.naturalHeight);
  const w = image.naturalWidth * scale, h = image.naturalHeight * scale;
  const bounce = opening === null && !reducedMotion.matches && contract.speaking && !mouth
    && profile() !== "lite" ? Math.abs(Math.sin(t * 14)) * 4 : 0;
  transformLayer(ctx, layer, () => ctx.drawImage(image, (240 - w) / 2, (240 - h) / 2, w, h),
    {dy: -bounce});
  return true;
}

// All v2 artwork is registered to the same transparent 240 × 240 artboard.
// Offscreen surfaces are created lazily and reused, never allocated per frame.
let variantSurface, blendSurface, irisSurface, mouthSurface;
const mouthBounds = new WeakMap();
function surface() {
  const element = document.createElement("canvas");
  element.width = element.height = 240;
  return element.getContext("2d");
}

function layerImage(context, image) {
  if (image) context.drawImage(image, 0, 0, 240, 240);
}

// Bounded LRU, scoped to the active pack. Preserve alpha and Rec.709 luminance.
function tintedLayer(image, color) {
  if (!image || !style.pack_tint_enabled) return image;
  const cache = packManifest.tints ||= new Map();
  const key = image.src + ":" + color;
  if (cache.has(key)) {
    const hit = cache.get(key);
    cache.delete(key); cache.set(key, hit);
    return hit;
  }
  const output = surface();
  try {
    layerImage(output, image);
    const pixels = output.getImageData(0, 0, 240, 240);
    const data = pixels.data;
    const rgb = [1, 3, 5].map(i => parseInt(color.slice(i, i + 2), 16));
    const luminance = (r, g, b) => .2126 * r + .7152 * g + .0722 * b;
    const target = luminance(...rgb);
    for (let i = 0; i < data.length; i += 4) {
      if (!data[i + 3]) continue;
      const light = luminance(data[i], data[i + 1], data[i + 2]);
      for (let channel = 0; channel < 3; channel++) {
        data[i + channel] = light <= target && target > 0
          ? rgb[channel] * light / target
          : target < 255 ? mix(rgb[channel], 255, (light - target) / (255 - target)) : light;
      }
    }
    output.putImageData(pixels, 0, 0);
  } catch {
    // Cache failures as well; never retry pixel reads on every frame.
    cache.set(key, image);
    if (cache.size > 24) cache.delete(cache.keys().next().value);
    return image;
  }
  cache.set(key, output.canvas);
  if (cache.size > 24) cache.delete(cache.keys().next().value);
  return output.canvas;
}

const packSpacing = () => Math.max(-10, Math.min(10, (style.eye_spacing - 1) * 25));

function layerMotion(behavior, inactive, state = {[contract.operational_state]: 1}) {
  const [pleasure, arousal, dominance] = currentPad;
  const {max_iris_shift_px: iris, max_brow_shift_px: brow, max_brow_tilt_deg: tilt} =
    packManifest.motion;
  const thinking = state.thinking || 0;
  const listening = behavior.attention;
  const error = state.error || 0;
  const work = (state.generating || 0) + (state.executing || 0);
  const done = state.completed || 0;
  const surprised = Math.max(emotionWeight("surprised"), emotionWeight("alert"));
  const curious = emotionWeight("curious") - emotionWeight("confused");
  const smile = emotionWeight("happy") + .75 * emotionWeight("empathetic");
  const droop = .78 * emotionWeight("sleepy") + .55 * emotionWeight("sad")
    + .40 * emotionWeight("concerned");
  const focus = .65 * emotionWeight("focused") + .50 * emotionWeight("serious");
  const tension = focus + .50 * error;
  const limit = (value, max) => Math.max(-max, Math.min(max, value));
  const follow = !reducedMotion.matches && profile() === "desktop" ? state.idle || 0 : 0;
  const horizontal = behavior.x + pointer.x * follow;
  const vertical = behavior.y + pointer.y * follow;
  const magnitude = Math.max(1, Math.hypot(horizontal, vertical));
  const dx = iris * horizontal / magnitude;
  const dy = iris * vertical / magnitude;
  const browY = limit(brow * (.50 * dominance - .35 * arousal - .15 * pleasure
    - .45 * surprised - .16 * listening + .4 * tension + .25 * droop - .23 * error), brow);
  const browTilt = limit(tilt * (.65 * dominance - .25 * pleasure - .65 * error + .55 * focus - .45 * droop), tilt);
  const browOffsets = [-.75, .60].map(offset => limit(browY + brow * offset * curious, brow));
  const browAngles = [1, -1].map(sign =>
    limit(sign * browTilt + tilt * .45 * curious, tilt) * Math.PI / 180);
  return {
    // Packs may bake iris and pupil into one asset; scale both together.
    dx, dy, scale: 1 + .08 * arousal - .38 * surprised,
    bob: behavior.bob,
    centerY: 120 + Math.min(10, 12 * droop - 9 * smile) - listening,
    lidAngles: [1, -1].map(sign => limit(sign * (droop * 12 - tension * 8), tilt)
      * Math.PI / 180),
    browY, browTilt: browTilt * Math.PI / 180, browOffsets, browAngles,
    open: behavior.blink.map((value, side) => Math.max(.035, Math.min(1.35,
      (1 - value) * (1 - inactive) * (1 + .22 * arousal + .09 * pleasure
        + .42 * surprised + .12 * listening - .15 * thinking - .26 * error - .12 * work + .10 * done
        - .48 * smile - .72 * droop - .64 * focus
        + (side === 0 ? .36 : -.36) * curious))))
  };
}

function clipHalf(context, side) {
  context.beginPath();
  context.rect(side * 120, 0, 120, 240);
  context.clip();
}

const layerPixels = point => point.map(value => value * layerPolicy.artboard);

function transformLayer(context, layer, draw, offset = {}) {
  if (!layer) { draw(); return; }
  const {base} = layer;
  const [px, py] = layerPixels(base.pivot);
  const [ax, ay] = layerPixels(base.anchor);
  const {dx = 0, dy = 0, scaleX = 1, scaleY = 1, angle = 0} = offset;
  const [motionX, motionY] = (layer.auto_pivot && offset.pivot) || [px, py];
  const cx = ax + (motionX - px) * base.scale;
  const cy = ay + (motionY - py) * base.scale;
  const posed = dx || dy || angle || scaleX !== 1 || scaleY !== 1;
  const edited = ax !== px || ay !== py || base.scale !== 1;
  if (!posed && !edited) { draw(); return; }
  context.save();
  if (posed) {
    context.translate(cx + dx, cy + dy);
    if (angle) context.rotate(angle);
    if (scaleX !== 1 || scaleY !== 1) context.scale(scaleX, scaleY);
    context.translate(-cx, -cy);
  }
  if (edited) {
    context.translate(ax, ay);
    if (base.scale !== 1) context.scale(base.scale, base.scale);
    context.translate(-px, -py);
  }
  draw();
  context.restore();
}

const visibleLayer = role => effectiveLayers().byRole.get(role)?.base.visible;

function variantLayers(override) {
  const layers = Object.fromEntries(Object.entries(packManifest.layers)
    .filter(([role]) => visibleLayer(role)));
  if (!override) return layers;
  const ready = Object.fromEntries(Object.entries(override)
    .filter(([role, url]) => role !== "sprite" && visibleLayer(role) && loadedSprite(url)));
  if (ready.iris) {
    delete layers.iris_left;
    delete layers.iris_right;
  }
  if (ready.eyelids) {
    delete layers.eyelid_upper;
    delete layers.eyelid_lower;
  } else if (ready.eyelid_upper || ready.eyelid_lower) {
    delete layers.eyelids;
  }
  return {...layers, ...ready};
}

function visibleMouthBounds(image) {
  if (!image) return null;
  if (mouthBounds.has(image)) return mouthBounds.get(image);
  let bounds = null;
  try {
    mouthSurface ||= surface();
    mouthSurface.clearRect(0, 0, 240, 240);
    layerImage(mouthSurface, image);
    const {data} = mouthSurface.getImageData(0, 0, 240, 240);
    let left = 240, right = -1, top = 240, bottom = -1;
    for (let i = 3; i < data.length; i += 4) {
      if (data[i] < 32) continue;
      const pixel = (i - 3) / 4;
      const x = pixel % 240, y = Math.floor(pixel / 240);
      left = Math.min(left, x);
      right = Math.max(right, x);
      top = Math.min(top, y);
      bottom = y;
    }
    if (right - left >= 7 && bottom > top) bounds = {height: bottom - top + 1, centerY: (top + bottom) / 2};
  } catch { /* An unreadable layer uses the procedural mouth. */ }
  mouthBounds.set(image, bounds);
  return bounds;
}

function layerMouth(assets, t, amplitude) {
  if (!mouthVisible()) return null;
  const resting = {role: "mouth", image: assets.mouth};
  const speaking = {role: "speaking_mouth", image: assets.speaking_mouth};
  if (amplitude === null) {
    if (!contract.speaking || !speaking.image) return resting.image ? resting : null;
    const scaleY = reducedMotion.matches || profile() === "lite"
      ? 1 : .86 + .14 * Math.abs(Math.sin(t * 14));
    return {...speaking, offset: {scaleY}};
  }
  const selected = amplitude ? speaking : resting;
  if (visibleLayer(selected.role) === false) return resting.image ? resting : null;
  if (!amplitude && resting.image) return resting;
  const bounds = amplitude && speaking.image !== resting.image && visibleMouthBounds(speaking.image);
  if (!bounds) return {role: selected.role, procedural: true};
  // The authored pivot wins; legacy art uses its measured vertical center.
  const peakHeight = Math.max(20, Math.min(36, 1.4 * bounds.height));
  return {...speaking, offset: {
    scaleY: mix(3, peakHeight, amplitude) / bounds.height,
    pivot: [120, bounds.centerY],
  }};
}

function drawEyeLayer(context, layer, image, mask, motion, assets, frozen) {
  const {role} = layer;
  const iris = role === "iris" || role === "iris_left" || role === "iris_right";
  const masked = iris || role === "highlights";
  const brow = role === "brows";
  for (let side = 0; side < 2; side++) {
    const irisRole = side === 0 ? "iris_left" : "iris_right";
    if (iris && (role === "iris" ? assets[irisRole] : role !== irisRole)) continue;
    const x = side === 0 ? 60 : 180;
    const color = side === 0 ? style.left_color : style.right_color;
    const source = iris ? tintedLayer(image, color) : image;
    context.save();
    if (!frozen) shiftEyeLayers(context, motion.bob);
    clipHalf(context, side);
    context.translate((side === 0 ? -1 : 1) * packSpacing(), 0);
    clipHalf(context, side);
    if (!brow && !frozen) {
      // One shared eye-line transform keeps the silhouette, moving art and mask aligned.
      context.translate(x, motion.centerY);
      context.rotate(motion.lidAngles[side]);
      context.scale(1, motion.open[side]);
      context.translate(-x, -120);
    }
    let offset;
    if (masked && !frozen) {
      offset = {dx: motion.dx, dy: motion.dy, scaleX: motion.scale, scaleY: motion.scale, pivot: [x, 120]};
    } else if (brow && !frozen) {
      offset = {dy: motion.browOffsets[side], angle: motion.browAngles[side], pivot: [x, 78]};
    }
    const draw = target => transformLayer(target, layer, () => layerImage(target, source), offset);
    if (masked && mask) {
      irisSurface ||= surface();
      irisSurface.clearRect(0, 0, 240, 240);
      irisSurface.save();
      // Clip the source half before gaze, including when using a combined iris.
      clipHalf(irisSurface, side);
      draw(irisSurface);
      irisSurface.globalCompositeOperation = "destination-in";
      transformLayer(irisSurface, mask.layer, () => layerImage(irisSurface, mask.image));
      irisSurface.restore();
      if (profile() === "desktop") {
        context.shadowColor = emotionWeight("happy") + emotionWeight("empathetic") > .15
          ? "#FFD6A0" : color;
        context.shadowBlur = 7 * visualGlow();
      }
      context.drawImage(irisSurface.canvas, 0, 0);
    } else {
      draw(context);
    }
    context.restore();
  }
}

const budgetPriority = ["base", "sclera", "mouth", "speaking_mouth", "status_indicator", "sprite", "lite_sprite",
  "iris_left", "iris_right", "iris", "eyelids", "eyelid_upper", "eyelid_lower", "brows", "highlights", "effects"];

function markLayerLimit(limits, role, status) {
  if (!limits) return;
  if (!limits.has(role)) limits.set(role, new Set());
  limits.get(role).add(status);
}

function capLayerPlan(plan, budget, limits) {
  const frozen = new Set(budget.frozen);
  const animated = ({role}) => layerPolicy.animated_roles.includes(role) && !frozen.has(role);
  if (plan.length <= budget.max_active && plan.filter(animated).length <= budget.max_animated) {
    return {plan, frozen};
  }
  // Visibility edits can expose extra slots. Preserve essential art independent of z-order.
  const priority = [...plan].sort((a, b) => budgetPriority.indexOf(a.role) - budgetPriority.indexOf(b.role));
  const active = new Set(priority.slice(0, budget.max_active));
  for (const {role} of priority.slice(budget.max_active)) markLayerLimit(limits, role, "omitted");
  for (const {role} of priority.filter(layer => active.has(layer) && animated(layer)).slice(budget.max_animated)) {
    frozen.add(role);
    markLayerLimit(limits, role, "frozen");
  }
  return {plan: plan.filter(layer => active.has(layer)), frozen};
}

function drawLayerVariant(context, override, motion, t, amplitude, limits) {
  const budget = layerBudget();
  const {slots, byRole} = effectiveLayers();
  const layers = variantLayers(override);
  const assets = Object.fromEntries(Object.entries(layers)
    .filter(([role]) => !budget.omitted.includes(role))
    .map(([role, url]) => [role, loadedSprite(url)]));
  // The shared iris only fills the sides that have no loaded split iris.
  if (assets.iris_left && assets.iris_right) delete assets.iris;
  const independent = style.pack_tint_enabled || style.eye_spacing !== 1
    || (!mouthVisible() && Boolean(layers.mouth || layers.speaking_mouth));
  if (!independent && !budget.omitted.includes("sprite") && visibleLayer("sprite")) {
    assets.sprite = loadedSprite(override?.sprite);
  }
  const precomposed = !independent && (assets.lite_sprite ? "lite_sprite" : assets.sprite && "sprite");
  const mouth = layerMouth(assets, t, amplitude);
  const candidates = slots.filter(({role}) => {
    if (role === "mouth" || role === "speaking_mouth") return role === mouth?.role;
    if (precomposed) {
      const included = role === precomposed || (role === "status_indicator" && assets[role]);
      if (!included && assets[role]) markLayerLimit(limits, role, "baked");
      return included;
    }
    return role !== "lite_sprite" && assets[role];
  });
  // A missing mouth role can still use the procedural WAV fallback.
  if (mouth && !byRole.has(mouth.role)) {
    const zIndex = layerPolicy.order.indexOf(mouth.role);
    const next = candidates.findIndex(layer => layer.base.z_index > zIndex
      || (layer.base.z_index === zIndex && layerPolicy.order.indexOf(layer.role) > zIndex));
    candidates.splice(next < 0 ? candidates.length : next, 0, {role: mouth.role});
  }
  const {plan, frozen} = capLayerPlan(candidates, budget, limits);

  const maskRole = assets.sclera ? "sclera" : "base";
  const mask = assets[maskRole] && {layer: byRole.get(maskRole), image: assets[maskRole]};
  const drawMouth = layer => transformLayer(context, layer.base ? layer : null, () => {
    if (mouth.procedural) drawProceduralMouth(context, t, 0, amplitude);
    else layerImage(context, mouth.image);
  }, mouth.offset);
  for (const layer of plan) {
    const {role} = layer;
    if (role === mouth?.role) {
      drawMouth(layer);
    } else if (layerPolicy.blink_roles.includes(role) || role === "brows") {
      drawEyeLayer(context, layer, assets[role], mask, motion, assets, frozen.has(role));
    } else {
      context.save();
      const alert = role === "status_indicator"
        && (contract.operational_state === "error" || contract.emotion === "alert");
      if (alert && profile() === "desktop") {
        context.shadowColor = style.alert_color;
        context.shadowBlur = 8 * visualGlow();
      }
      const image = alert ? tintedLayer(assets[role], style.alert_color) : assets[role];
      transformLayer(context, layer, () => layerImage(context, image));
      context.restore();
    }
  }
  return true;
}
function overrideProgress(emotion, override, now) {
  // Wait for preloaded assets to settle (including failures), then blend in.
  // Assets invisible in this profile must not delay a visible expression.
  const omitted = layerBudget().omitted;
  const visible = Object.entries(override).filter(([role]) => visibleLayer(role) && !omitted.includes(role));
  if (!visible.length || !visible.every(([, url]) => {
    loadedSprite(url);
    return packManifest.images.get(url)?.complete;
  })) return 0;
  if (reducedMotion.matches) return 1;
  if (!packManifest.readySince.has(emotion)) packManifest.readySince.set(emotion, now);
  return ease((now - packManifest.readySince.get(emotion)) / 160);
}

function drawLayeredPack(now, t, behavior, inactive, state, opening, limits) {
  const base = packManifest.layers;
  const required = ["base", "sclera"].filter(visibleLayer).map(role => base[role]).filter(Boolean);
  if (required.some(url => !loadedSprite(url))) {
    const failed = required.some(url => {
      const image = packManifest.images.get(url);
      return image?.complete && !image.naturalWidth;
    });
    packNotice(failed ? "Capa base/sclera no disponible. Se muestran ojos procedurales."
      : "Cargando capas; vista procedural temporal.");
    return false;
  }
  const failed = [...packManifest.images.values()].some(image => image.complete && !image.naturalWidth);
  packNotice(failed ? "Una o más capas no cargaron; se usan las capas disponibles." : "");
  const motion = layerMotion(behavior, inactive, state);
  const overrides = packManifest.emotion_overrides || {};
  let variants = [];
  let baseWeight = 1;
  for (const [emotion, override] of Object.entries(overrides)) {
    const emotionWeight = currentVariants[emotion] || 0;
    if (emotionWeight <= .001) continue;
    const weight = emotionWeight * overrideProgress(emotion, override, now);
    if (weight > .001) { variants.push([override, weight]); baseWeight -= weight; }
  }
  if (baseWeight > .001) variants.unshift([null, baseWeight]);
  variants = variants.sort((a, b) => b[1] - a[1]).slice(0, layerBudget().max_compositions);
  if (!variants.length) return drawLayerVariant(ctx, null, motion, t, opening, limits);
  if (variants.length === 1) return drawLayerVariant(ctx, variants[0][0], motion, t, opening, limits);
  if (!variantSurface) variantSurface = surface();
  if (!blendSurface) blendSurface = surface();
  blendSurface.clearRect(0, 0, 240, 240);
  blendSurface.save();
  // Premultiplied additive mixing avoids darkening opaque artwork mid-fade.
  blendSurface.globalCompositeOperation = "lighter";
  const totalWeight = variants.reduce((sum, [, weight]) => sum + weight, 0);
  let rendered = false;
  for (const [override, weight] of variants) {
    variantSurface.clearRect(0, 0, 240, 240);
    if (!drawLayerVariant(variantSurface, override, motion, t, opening, limits)) continue;
    rendered = true;
    blendSurface.globalAlpha = weight / totalWeight;
    blendSurface.drawImage(variantSurface.canvas, 0, 0);
  }
  blendSurface.restore();
  if (rendered) ctx.drawImage(blendSurface.canvas, 0, 0);
  return rendered;
}

function drawPack(now, t, behavior, inactive, state, opening = null) {
  if (!packManifest) return false;
  if (packManifest.render_mode !== "layered") {
    const ready = drawFlatPack(t, opening);
    packNotice(ready ? "" : "Sprite no disponible. Se muestran ojos procedurales.");
    return ready;
  }
  ctx.save();
  ctx.translate(120, 120);
  ctx.scale(style.eye_scale, style.eye_scale);
  ctx.translate(-120, -120);
  const limits = !dockMode && editorPack === packManifest ? new Map() : null;
  const ready = drawLayeredPack(now, t, behavior, inactive, state, opening, limits);
  if (limits && (limits.size !== frameLayerLimits.size || [...limits].some(([role, flags]) => {
    const previous = frameLayerLimits.get(role);
    return flags.size !== previous?.size || [...flags].some(flag => !previous.has(flag));
  }))) {
    frameLayerLimits = limits;
    updateLayerStatus(effectiveLayers().slots);
  }
  if (ready) {
    const spacing = 39 + packSpacing();
    drawDetails(t, 0, spacing, false, true);
    drawEyewear(now, t, spacing, 0, 0);
    drawHeadwear(now, t, 0, 0, 0);
  }
  ctx.restore();
  if (ready && state) {
    // Explicit operational cues remain readable even on precomposed variants.
    ctx.save();
    ctx.translate(0, 52);
    ctx.lineWidth = 2;
    ctx.lineCap = "round";
    for (const [name, draw] of Object.entries(cues)) {
      if (!(state[name] > .01) || name === "speaking") continue;
      ctx.globalAlpha = state[name] * .8;
      draw(profile() === "lite" || reducedMotion.matches ? 0 : t);
    }
    ctx.restore();
  }
  return ready;
}

function polygon(points) {
  ctx.moveTo(...points[0]);
  for (let i = 1; i < points.length; i++) ctx.lineTo(...points[i]);
  ctx.closePath();
}

function roundedEye(w, h, radius, top, bottom) {
  const r = Math.min(radius, h, w);
  const upper = Math.min(top, bottom + 2 * h - 2);
  ctx.moveTo(-w + r, -h);
  ctx.quadraticCurveTo(0, -h + upper, w - r, -h);
  ctx.quadraticCurveTo(w, -h, w, -h + r);
  ctx.lineTo(w, h - r);
  ctx.quadraticCurveTo(w, h, w - r, h);
  ctx.quadraticCurveTo(0, h + bottom, -w + r, h);
  ctx.quadraticCurveTo(-w, h, -w, h - r);
  ctx.lineTo(-w, -h + r);
  ctx.quadraticCurveTo(-w, -h, -w + r, -h);
  ctx.closePath();
}

const fullTurn = 2 * Math.PI;

function ellipse(x, y, rx, ry, color, context = ctx) {
  context.beginPath();
  context.ellipse(x, y, rx, ry, 0, 0, fullTurn);
  context.fillStyle = color;
  context.fill();
}

function star(x, y, radius, color, points = 4) {
  ctx.beginPath();
  for (let i = 0; i < points * 2; i++) {
    const angle = i * Math.PI / points - Math.PI / 2;
    const length = i % 2 ? radius * (points === 5 ? .46 : .35) : radius;
    const px = x + length * Math.cos(angle), py = y + length * Math.sin(angle);
    if (i === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  }
  ctx.closePath();
  ctx.fillStyle = color;
  ctx.fill();
}

function eyeMark(w, y, peak, color) {
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  stroke([[-w, y], [0, peak], [w, y]], color);
}

// Outer lift, inner lift and arch in eye-local coordinates.
const brows = {
  happy: [-3, -2, 12], excited: [-9, -1, 14], curious: [-5, -2, 13],
  thinking: [3, -4, 5], focused: [-5, 7, 2], surprised: [-10, -10, 18],
  concerned: [3, -10, 8], empathetic: [2, -5, 8], sad: [5, -11, 5],
  wink: [-3, 1, 8], confused: [-5, 0, 12], serious: [-4, 6, 1],
  sleepy: [3, 4, 3], alert: [-8, -4, 12]
};

function drawBrow(w, y, color, direction, width, open) {
  if (open < .35) return;
  let outer = 0, inner = 0, arch = 7;
  for (const [name, [o, i, a]] of Object.entries(brows)) {
    const weight = emotionWeight(name);
    outer += o * weight;
    inner += i * weight;
    arch += (a - 7) * weight;
  }
  const offset = direction * 5 * ["curious", "confused", "thinking", "wink"]
    .reduce((sum, name) => sum + emotionWeight(name), 0);
  ctx.beginPath();
  ctx.moveTo(-direction * w, y + outer + offset);
  ctx.quadraticCurveTo(-direction * w * .12, y - arch + offset,
    direction * w, y + inner + offset);
  ctx.lineWidth = width;
  ctx.lineCap = "round";
  ctx.strokeStyle = color;
  ctx.stroke();
}

function comicEye(w, h, top, bottom, color, direction, open, emotion, intensity) {
  const uneven = ["confused", "curious", "wink", "thinking"].includes(emotion);
  w *= 1 + (uneven ? direction * .12 * intensity : 0);
  ctx.lineCap = ctx.lineJoin = "round";
  ctx.lineWidth = 5;
  if (h < 3 || (emotion === "wink" && direction === -1 && intensity > .3 && open > .35)) {
    eyeMark(w * .83, 0, h < 3 ? 0 : -5, color);
  } else if (intensity > .2 && emotion === "happy") {
    eyeMark(w, h * .45, -h * .58, color);
  } else if (intensity > .2 && emotion === "excited") {
    stroke([[-direction * w, -h * .56], [direction * w * .64, 0],
      [-direction * w, h * .56]], color);
  } else {
    const tilt = ({serious: 12, concerned: -10, sad: -15})[emotion] || 0;
    const outer = -h - tilt * intensity * .5;
    const inner = -h + tilt * intensity * .5;
    ctx.moveTo(-direction * w, outer + 5);
    ctx.quadraticCurveTo(-direction * w * .3, (outer + inner) * .5 + top * .5, direction * w, inner);
    ctx.bezierCurveTo(direction * w, h, -direction * w, h + bottom * .5, -direction * w, outer + 5);
    ctx.strokeStyle = color;
    ctx.stroke();
  }
  drawBrow(w * .7, -h - 8, color, direction, 3.4, open);
}

function verticalGradient(top, bottom, stops) {
  const gradient = ctx.createLinearGradient(0, top, 0, bottom);
  for (const [offset, color] of stops) gradient.addColorStop(offset, color);
  return gradient;
}

function glossyIris(x, y, rx, ry, color, direction) {
  const iris = verticalGradient(y - ry, y + ry, [[0, "#141429"], [.53, "#29233D"], [1, color]]);
  ellipse(x, y, rx, ry, "#18172C");
  ellipse(x, y, rx * .91, ry * .94, iris);
  // The lower arc follows the iris rim and stays clear of the pupil.
  ctx.beginPath();
  ctx.ellipse(x, y, rx * .74, ry * .79, 0, .22 * Math.PI, .78 * Math.PI);
  ctx.strokeStyle = "#FFFFFFA8";
  ctx.lineWidth = Math.min(2.4, ry * .18);
  ctx.stroke();
  const pupil = pupilScale();
  ellipse(x, y - ry * .08, rx * .47 * pupil, ry * .58 * pupil, "#100E1E");
  ellipse(x - direction * rx * .31, y - ry * .32, rx * .28, ry * .24, "#FFFFFF");
  ellipse(x + direction * rx * .37, y + ry * .36, rx * .12, ry * .11, "#FFFFFF");
}

function chibiEye(w, h, color, side, time, gaze, open, emotion, intensity) {
  const direction = side === 0 ? 1 : -1;
  const expressive = intensity > .2;
  h *= 1.12;
  ctx.lineWidth = 5;
  if (h < 3) {
    eyeMark(w * .8, 0, 0, color);
    return;
  }
  if (expressive && (emotion === "happy" || (emotion === "wink" && side === 1))) {
    ctx.beginPath();
    ctx.moveTo(-w * .82, 4);
    ctx.bezierCurveTo(-w * .45, -13, w * .45, -13, w * .82, 4);
    ctx.lineCap = "round";
    ctx.strokeStyle = color;
    ctx.stroke();
    drawBrow(w * .5, -18, color, direction, 3.5, open);
    return;
  }
  ctx.beginPath();
  ctx.moveTo(-w, 0);
  ctx.bezierCurveTo(-w * .92, -h * 1.28, w * .92, -h * 1.28, w, 0);
  ctx.bezierCurveTo(w, h * 1.04, -w, h * 1.04, -w, 0);
  ctx.closePath();
  ctx.fillStyle = "#FFFAFF";
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.save();
  ctx.clip();
  const x = Math.max(-w * .18, Math.min(w * .18, gaze.x));
  const y = gaze.y;
  const radius = Math.min(w * .75, h * .67);
  if (expressive && emotion === "surprised") {
    ellipse(x, y, radius * .2, radius * .24, "#261A38");
    ctx.lineWidth = 1.8;
    for (const sign of [-1, 1]) {
      stroke([[sign * w * .55, -4], [sign * w * .77, -11]], "#815C9C");
      stroke([[sign * w * .58, 2], [sign * w * .82, 0]], "#815C9C");
    }
  } else if (expressive && emotion === "confused") {
    ctx.beginPath();
    for (let i = 0; i <= 32; i++) {
      const angle = i * Math.PI / 8 + time * direction * 2.5;
      const r = radius * i / 32;
      ctx.lineTo(x + r * Math.cos(angle), y + r * Math.sin(angle));
    }
    ctx.strokeStyle = "#543468";
    ctx.lineWidth = 2.6;
    ctx.lineCap = ctx.lineJoin = "round";
    ctx.stroke();
  } else if (expressive && emotion === "excited") {
    star(x, y, radius, "#362347", 5);
    star(x, y, radius * .77, "#FFD87C", 5);
    ellipse(x - 2, y - radius * .22, 1.8, 1.8, "#FFFFFF");
  } else {
    glossyIris(x, y, radius, radius * 1.08, color, 1);
    if (expressive && emotion === "sad") {
      ellipse(direction * w * -.34, h * .53, w * .42, h * .17, "#83DBFEDF");
      ellipse(direction * w * -.49, h * .53, 3, 1.3, "#FFFFFF");
    }
  }
  ctx.restore();
  ctx.beginPath();
  ctx.moveTo(-w, 0);
  ctx.bezierCurveTo(-w * .92, -h * 1.28, w * .92, -h * 1.28, w, 0);
  ctx.lineWidth = 4.8;
  ctx.lineCap = "round";
  ctx.strokeStyle = "#301D43";
  ctx.stroke();
  drawBrow(w * .51, -h * .96 - 5, color, direction, 3.5, open);
}

function mangaEye(w, h, color, direction, open, gaze) {
  ctx.scale(direction, 1);
  if (h < 2.6) {
    ctx.lineWidth = 4;
    eyeMark(w, 0, 0, color);
    return;
  }
  const charged = emotionWeight("excited") + emotionWeight("alert");
  const furrow = charged + emotionWeight("focused") + emotionWeight("serious");
  const outer = -h * (.66 + .15 * furrow);
  const inner = h * (-.45 + .43 * furrow);
  const ridge = -h * .75;
  polygon([[-w, outer], [-w * .38, ridge], [w, inner],
    [w * .7, h * .35], [-w * .37, h * .52]]);
  ctx.fillStyle = "#FCFDFF";
  ctx.fill();
  ctx.shadowBlur = 0;

  ctx.save();
  ctx.clip();
  const x = gaze.x * direction * .5 + w * .12;
  const y = gaze.y - .14 * h;
  const radius = Math.min(w * .32, h * .57);
  ellipse(x, y, radius, radius * 1.17, "#141B2E");
  ellipse(x, y, radius * .82, radius, color);
  const pupil = pupilScale();
  ellipse(x, y + .01 * h, radius * .35 * pupil, radius * .63 * pupil, "#0C1221");
  const glint = radius * mix(.18, .35, charged);
  ellipse(x - radius * .26, y, glint, glint * .75, "#FFFFFF");
  ctx.restore();

  ctx.lineJoin = "round";
  ctx.lineWidth = 5.2;
  stroke([[-w - 1, outer - 1], [-w * .38, ridge], [w, inner]], "#14192B");
  ctx.lineWidth = 1.6;
  stroke([[-w * .44, h * .63], [w * .16, h * .58], [w * .61, h * .45]], "#A9B8CD");
  if (open > .35) {
    ctx.lineWidth = 5.5;
    ctx.lineCap = "round";
    ctx.shadowBlur = 9 * charged * visualGlow();
    stroke([[-w * .91, outer - 7 - furrow * 4], [-w * .35, ridge - 7],
      [w * .83, inner - 6]], color);
  }
}

function animeEye(w, h, top, bottom, color, direction, open, gaze) {
  ctx.scale(direction, 1);
  if (h < 2.6) {
    ctx.lineWidth = 4;
    eyeMark(w, 0, 0, color);
    return;
  }
  h *= 1.17;
  const crown = -h * 1.16 + top * .31;
  const inner = -h * .14;
  const outer = -h * .37;
  ctx.moveTo(-w, outer);
  ctx.bezierCurveTo(-w * .73, crown, w * .6, crown, w, inner);
  ctx.bezierCurveTo(w * .67, h + bottom * .29, -w * .65, h + bottom * .29, -w, outer);
  ctx.closePath();
  ctx.fillStyle = "#F9F7FF";
  ctx.fill();
  ctx.shadowBlur = 0;
  ctx.strokeStyle = "#272036";
  ctx.lineWidth = 1.8;
  ctx.stroke();
  ctx.save();
  ctx.clip();
  const rx = Math.min(w * .69, h * .7);
  glossyIris(gaze.x * direction * .47, gaze.y - h * .08, rx,
    Math.min(h * .78, rx * 1.27), color, direction);
  ctx.restore();

  ctx.beginPath();
  ctx.moveTo(-w - 5, outer - 4);
  ctx.quadraticCurveTo(-w - 2, outer - 2, -w, outer);
  ctx.bezierCurveTo(-w * .73, crown, w * .6, crown, w, inner);
  ctx.lineCap = "round";
  ctx.lineWidth = 4.8;
  ctx.stroke();
  ctx.scale(direction, 1);
  drawBrow(w * .77, Math.min(-h * .84, crown * .73) - 8, color, direction, 2.8, open);
}

// Crossfade special comic/chibi drawings instead of switching their shapes abruptly.
function blendEyeVariants(draw) {
  const alpha = ctx.globalAlpha;
  const entries = Object.entries(currentVariants).filter(([, weight]) => weight > .002);
  const total = entries.reduce((sum, [, weight]) => sum + weight, 0);
  for (const [emotion, weight] of entries) {
    ctx.save();
    ctx.globalAlpha = alpha * weight / total;
    ctx.beginPath();
    draw(emotion, Math.min(1, emotionWeight(emotion) / weight));
    ctx.restore();
  }
}

function eye(x, y, width, height, angle, radius, top, bottom, color, side, open, gaze, t) {
  ctx.save();
  ctx.translate(x, y);
  ctx.rotate(angle);
  const w = width / 2, h = height / 2;
  const direction = side === 0 ? 1 : -1;
  ctx.fillStyle = color;
  ctx.shadowColor = color;
  ctx.shadowBlur = 18 * visualGlow() * (1 + .24 * currentPad[1]);
  ctx.beginPath();
  switch (style.shape) {
    case "circle":
      ctx.ellipse(0, 0, w, h * .88, 0, 0, Math.PI * 2);
      break;
    case "pill":
      roundedEye(w, h, Math.min(w, h), 0, 0);
      break;
    case "visor":
      polygon([[-w, -.62 * h], [w * .65, -h], [w, -.32 * h],
        [w * .79, .66 * h], [-w * .66, h], [-w, .4 * h]].map(([px, py]) => [px * direction, py]));
      break;
    case "pixel":
      polygon([[-w, -.6 * h], [-.72 * w, -.6 * h], [-.72 * w, -h], [.72 * w, -h],
        [.72 * w, -.6 * h], [w, -.6 * h], [w, .6 * h], [.72 * w, .6 * h],
        [.72 * w, h], [-.72 * w, h], [-.72 * w, .6 * h], [-w, .6 * h]]);
      break;
    case "anime_shonen":
      animeEye(w, h, top, bottom, color, direction, open, gaze);
      ctx.restore();
      return;
    case "manga_hero":
      mangaEye(w, h, color, direction, open, gaze);
      ctx.restore();
      return;
    case "comic_eyes":
      blendEyeVariants((emotion, intensity) =>
        comicEye(w, h, top, bottom, color, direction, open, emotion, intensity));
      ctx.restore();
      return;
    case "chibi_meme":
      blendEyeVariants((emotion, intensity) =>
        chibiEye(w, h, color, side, t, gaze, open, emotion, intensity));
      ctx.restore();
      return;
    default:
      roundedEye(w, h, radius, top, bottom);
  }
  ctx.fill();
  ctx.restore();
}

function drawAura(t, inactive, emotion, intensity) {
  ctx.save();
  ctx.globalAlpha = (1 - inactive) * intensity;
  if (emotion === "excited" || emotion === "alert") {
    const color = emotion === "alert" ? style.alert_color : style.right_color;
    ctx.fillStyle = color;
    ctx.shadowColor = color;
    ctx.shadowBlur = 13 * visualGlow();
    for (const [index, x] of [30, 202, 120].entries()) {
      const y = 58 + index * 10 + 4 * Math.sin(t * 5 + index);
      const size = 3 + 3 * Math.abs(Math.sin(t * 4 + index));
      star(x, y, size, color);
      const edge = index === 0 ? -1 : 1;
      ctx.lineWidth = 2;
      stroke([[x + edge * 8, y - 11], [x + edge * 14, y - 20]], color);
    }
  } else if (emotion === "sleepy") {
    ctx.fillStyle = style.right_color;
    ctx.font = "600 14px system-ui";
    for (let i = 0; i < 3; i++) {
      const rise = (t * .8 + i / 3) % 1;
      ctx.globalAlpha = (1 - inactive) * intensity * Math.sin(Math.PI * rise);
      ctx.fillText("Z", 166 + rise * 33, 79 - rise * 32);
    }
  } else if (emotion === "confused" && style.shape === "comic_eyes") {
    ctx.fillStyle = style.right_color;
    ctx.font = "bold 17px system-ui";
    ctx.fillText("?", 203, 71 + 2 * Math.sin(t * 4));
  } else if (emotion === "concerned") {
    const y = 76 + (1 - Math.cos(t * 4)) * 7;
    ctx.fillStyle = "#73D5FF";
    ctx.beginPath();
    ctx.moveTo(207, y - 10);
    ctx.bezierCurveTo(209, y - 5, 216, y + 1, 213, y + 6);
    ctx.bezierCurveTo(208, y + 14, 198, y + 7, 202, y - 1);
    ctx.closePath();
    ctx.fill();
    ellipse(205, y + 2, 1.4, 2.8, "#F3FDFF");
  }
  ctx.restore();
}

function stroke(points, color = style.left_color) {
  ctx.beginPath();
  ctx.moveTo(...points[0]);
  for (const point of points.slice(1)) ctx.lineTo(...point);
  ctx.strokeStyle = color;
  ctx.stroke();
}

// A damped spring returns to zero and briefly overshoots on a transition.
function rebound(age) {
  return age < 1 ? Math.exp(-6 * age) * Math.cos(20 * age) : 0;
}

function drawDetails(t, rhythm, spacing, mouth = true, pack = false, amplitude = null) {
  if (style.show_blush && (pack || profile() === "desktop")) {
    ctx.save();
    ctx.lineCap = "round";
    ctx.lineWidth = 1.9;
    for (const side of [-1, 1]) {
      const x = 120 + side * (spacing + 9);
      const y = 154;
      const halo = ctx.createRadialGradient(x, y, 1, x, y, 17);
      halo.addColorStop(0, "#FF70A942");
      halo.addColorStop(1, "#FF70A900");
      ellipse(x, y, 17, 8, halo);
      for (const offset of [-6, 0, 6]) {
        stroke([[x + offset - 2, y + 3], [x + offset + 2, y - 3]], "#FF87AF");
      }
    }
    ctx.restore();
  }
  if (mouth && mouthVisible()) drawProceduralMouth(ctx, t, rhythm, amplitude);
}

function drawProceduralMouth(context, t, rhythm, amplitude) {
  const color = style.right_color;
  context.save();
  context.lineWidth = 3.5;
  context.lineCap = "round";
  if (amplitude === null ? rhythm > .05 : amplitude > 0) {
    const opening = amplitude === null
      ? 2 + rhythm * (2 + 6 * Math.abs(Math.sin(t * 14) * Math.cos(t * 4)))
      : 2 + 10 * amplitude;
    ellipse(120, 192, 11, opening, color, context);
    ellipse(120, 192, 8, opening * .57, "#221423", context);
  } else {
    const surprise = amplitude === null ? emotionWeight("surprised") + emotionWeight("alert") : 0;
    if (surprise > .002) {
      context.save();
      context.globalAlpha *= surprise;
      context.beginPath();
      context.ellipse(120, 192, 5, 4 + surprise * 4, 0, 0, fullTurn);
      context.strokeStyle = color;
      context.stroke();
      context.restore();
    }
    context.globalAlpha *= 1 - surprise;
    const curve = currentPad[0] * 16;
    context.beginPath();
    context.moveTo(109, 191);
    context.quadraticCurveTo(120, 191 + curve, 131, 191);
    context.strokeStyle = color;
    context.stroke();
  }
  context.restore();
}

function drawEyewear(now, t, spacing, bob, shine) {
  const kind = style.eyewear;
  if (kind === "none") return;
  const tinted = kind === "sunglasses";
  const lone = kind === "monocle";
  const round = lone || kind === "glasses_round";
  const rx = Math.min(round ? 31 : 34, spacing - 5);
  const ry = round ? rx * .91 : rx * .73;
  let y = 110 + bob;
  if (tinted) {
    const lowered = lowerShades(contract);
    const spring = reducedMotion.matches ? 0 : rebound((now - shadesSince) / 1000);
    y += 12 * (lowered ? 1 - spring : spring) - 10;
  }

  const color = style.accessory_color;
  const metal = verticalGradient(y - ry, y + ry, [[0, "#FFF0DF"], [.28, color],
    [.7, "#4D395C"], [1, color]]);
  ctx.save();
  ctx.lineJoin = ctx.lineCap = "round";
  if (lone) {
    const anchor = 120 + spacing + rx * .81;
    ctx.beginPath();
    ctx.moveTo(anchor, y + ry * .57);
    ctx.bezierCurveTo(anchor + 8, y + ry, anchor + 14, y + ry + 21, anchor + 19, y + ry + 27);
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#392843";
    ctx.stroke();
    ctx.setLineDash([2, 2.4]);
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = color;
    ctx.stroke();
    ctx.setLineDash([]);
  } else {
    const bridge = spacing - rx;
    ctx.beginPath();
    ctx.moveTo(120 - bridge - 1, y - 2);
    ctx.quadraticCurveTo(120, y - 13, 120 + bridge + 1, y - 2);
    ctx.lineWidth = 5;
    ctx.strokeStyle = "#21192C";
    ctx.stroke();
    ctx.lineWidth = 2.6;
    ctx.strokeStyle = metal;
    ctx.stroke();
    for (const side of [-1, 1]) {
      const temple = 120 + side * (spacing + rx);
      ctx.lineWidth = 4;
      stroke([[temple - side * 3, y - 6], [temple + side * 9, y - 11],
        [temple + side * 15, y - 7]], metal);
    }
  }

  const tint = verticalGradient(y - ry, y + ry, tinted
    ? [[0, "#202740F2"], [1, "#503653A8"]]
    : [[0, "#C4E7FF2C"], [1, "#A6DBFF04"]]);
  for (const x of lone ? [120 + spacing] : [120 - spacing, 120 + spacing]) {
    ctx.beginPath();
    if (round) ctx.ellipse(x, y, rx, ry, 0, 0, fullTurn);
    else ctx.roundRect(x - rx, y - ry, 2 * rx, 2 * ry, tinted ? 9 : 6);
    ctx.fillStyle = tint;
    ctx.fill();
    ctx.lineWidth = 5.4;
    ctx.strokeStyle = "#22192D";
    ctx.stroke();
    ctx.lineWidth = 2.9;
    ctx.strokeStyle = metal;
    ctx.stroke();

    ctx.save();
    ctx.clip();
    ctx.lineWidth = 2;
    stroke([[x - rx * .73, y + ry * .12], [x - rx * .22, y - ry * .69]], "#FFFFFF65");
    if (shine > .01) {
      const progress = (t % 2.2) / .83;
      if (progress < 1) {
        const streak = x + mix(-rx - 24, rx + 24, progress);
        ctx.globalAlpha *= shine * .75 * Math.sin(Math.PI * progress);
        ctx.lineWidth = 5;
        stroke([[streak - 18, y + ry], [streak + 18, y - ry]], "#FFFFFF");
        ctx.lineWidth = 1.5;
        stroke([[streak - 12, y + ry], [streak + 24, y - ry]], "#FFFFFF");
      }
    }
    ctx.restore();
    if (lone) {
      ctx.beginPath();
      ctx.ellipse(x, y, rx - 3.6, ry - 3.6, 0, 0, fullTurn);
      ctx.lineWidth = 1;
      ctx.strokeStyle = "#FFEED2A6";
      ctx.stroke();
    } else {
      const side = x < 120 ? -1 : 1;
      ellipse(x + side * (rx - 4.5), y - 6, 1.7, 1.25, "#FFF0DF");
    }
  }
  ctx.restore();
}

function drawHeadwear(now, t, bob, listening, rhythm) {
  const kind = style.headwear;
  if (kind === "none") return;
  const droop = emotionWeight("sad") + emotionWeight("sleepy");
  const age = (now - emotionSince) / 1000;
  const bounce = !reducedMotion.matches && age < 1 ? Math.exp(-5 * age) * Math.sin(19 * age) : 0;
  const color = style.accessory_color;
  const edge = "#21182E";
  ctx.save();
  ctx.translate(120, 41 + bob);
  ctx.lineJoin = ctx.lineCap = "round";
  ctx.lineWidth = 2.5;
  ctx.fillStyle = verticalGradient(-34, 28, [[0, "#FFF0F2"], [.31, color],
    [.72, color], [1, "#55405F"]]);
  ctx.strokeStyle = edge;
  ctx.beginPath();
  switch (kind) {
    case "headphones": {
      ctx.moveTo(-96, 62);
      ctx.bezierCurveTo(-107, 9, -65, -29, 0, -29);
      ctx.bezierCurveTo(65, -29, 107, 9, 96, 62);
      ctx.lineWidth = 15;
      ctx.stroke();
      ctx.lineWidth = 10;
      ctx.strokeStyle = color;
      ctx.stroke();
      ctx.lineWidth = 4;
      ctx.strokeStyle = "#FBEDFF83";
      ctx.stroke();
      const active = Math.max(listening, rhythm);
      const pulse = active * (.6 + .4 * Math.sin(t * 8));
      for (const x of [-100, 100]) {
        ellipse(x - Math.sign(x) * 5, 67, 11, 24, "#32273D");
        ellipse(x, 67, 13, 21, color);
        ellipse(x, 67, 9, 17, edge);
        ctx.save();
        ctx.shadowColor = color;
        ctx.shadowBlur = visualGlow() * 12 * pulse;
        ctx.beginPath();
        ctx.ellipse(x, 67, 6, 13.5, 0, 0, fullTurn);
        ctx.strokeStyle = pulse > .1 ? "#FFF0FF" : color;
        ctx.lineWidth = 1.4 + pulse * 1.5;
        ctx.stroke();
        ctx.restore();
      }
      break;
    }
    case "cap":
      ctx.moveTo(-58, 11);
      ctx.bezierCurveTo(-54, -27, -22, -38, 11, -34);
      ctx.bezierCurveTo(42, -35, 57, -17, 58, 11);
      ctx.quadraticCurveTo(4, 25, -58, 11);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(-3, -34);
      ctx.quadraticCurveTo(-21, -14, -13, 10);
      ctx.strokeStyle = "#FCEBFF9E";
      ctx.lineWidth = 1.6;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(-44, 12);
      ctx.bezierCurveTo(3, 2, 60, -2, 82, 13);
      ctx.bezierCurveTo(75, 27, 5, 28, -44, 12);
      ctx.closePath();
      ctx.fillStyle = verticalGradient(3, 25, [[0, color], [1, "#493655"]]);
      ctx.fill();
      ctx.strokeStyle = edge;
      ctx.lineWidth = 2.5;
      ctx.stroke();
      break;
    case "bow":
      ctx.rotate(-.12 + .27 * droop + bounce * .1);
      for (const side of [-1, 1]) {
        ctx.save();
        ctx.scale(side, 1);
        ctx.beginPath();
        ctx.moveTo(3, 4);
        ctx.bezierCurveTo(25, 8, 20, 29, 35, 33 + bounce * 6);
        ctx.lineTo(23, 32 + bounce * 4);
        ctx.lineTo(19, 40 + bounce * 6);
        ctx.quadraticCurveTo(10, 28, 3, 4);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(0, 3);
        ctx.bezierCurveTo(40, -34, 48, -16, 42, 5);
        ctx.bezierCurveTo(43, 27, 23, 23, 0, 9);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(9, 5);
        ctx.quadraticCurveTo(23, -3, 31, -3);
        ctx.quadraticCurveTo(23, 4, 14, 7);
        ctx.fillStyle = "#4B2C5C75";
        ctx.fill();
        ctx.restore();
      }
      ellipse(0, 5, 10, 9, edge);
      ellipse(0, 4, 7, 6.5, color);
      ellipse(-2, 1, 3.5, 1.5, "#FFF0F1B0");
      break;
    case "cat_ears":
      for (const side of [-1, 1]) {
        ctx.save();
        ctx.translate(55 * side, 6);
        ctx.scale(side, 1);
        ctx.rotate(.43 * droop + (1 - droop) * bounce * .19);
        ctx.beginPath();
        ctx.moveTo(-24, 9);
        ctx.bezierCurveTo(-18, -1, -5, -31, 10, -34);
        ctx.bezierCurveTo(20, -33, 27, -3, 23, 9);
        ctx.quadraticCurveTo(4, 19, -24, 9);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.beginPath();
        ctx.moveTo(-13, 7);
        ctx.bezierCurveTo(-7, -5, 3, -23, 10, -25);
        ctx.bezierCurveTo(15, -22, 20, -6, 17, 5);
        ctx.quadraticCurveTo(5, 10, -13, 7);
        ctx.fillStyle = verticalGradient(-25, 10, [[0, "#FFD1EA"], [1, "#A75594"]]);
        ctx.fill();
        ctx.beginPath();
        ctx.moveTo(-8, 8);
        ctx.quadraticCurveTo(-3, 5, -1, -1);
        ctx.quadraticCurveTo(3, 1, 3, 5);
        ctx.quadraticCurveTo(8, 3, 11, 1);
        ctx.quadraticCurveTo(10, 9, -8, 8);
        ctx.fillStyle = "#FFE0ED";
        ctx.fill();
        ctx.beginPath();
        ctx.moveTo(-16, 3);
        ctx.bezierCurveTo(-10, -11, 0, -27, 9, -30);
        ctx.lineWidth = 1.7;
        ctx.strokeStyle = "#FFF6FFD0";
        ctx.stroke();
        ctx.restore();
      }
      break;
    case "crown": {
      const peaks = [[-46, -17], [-25, -25], [0, -32], [25, -25], [46, -17]];
      polygon([[-37, 15], peaks[0], [-34, -5], peaks[1], [-13, -9],
        peaks[2], [13, -9], peaks[3], [34, -5], peaks[4], [37, 15]]);
      ctx.fill();
      ctx.stroke();
      ctx.beginPath();
      ctx.roundRect(-38, 9, 76, 11, 4);
      ctx.fillStyle = verticalGradient(9, 20, [[0, "#FFF3C3"], [.5, color], [1, "#65506A"]]);
      ctx.fill();
      ctx.stroke();
      for (const [x, y] of peaks) ellipse(x, y, 2.7, 2.7, "#FFF1B5");
      for (const x of [-23, 0, 23]) {
        star(x, 3, x === 0 ? 6 : 4, "#623F78");
        star(x - 1, 2, x === 0 ? 4 : 2.6, "#FFF1D0");
      }
      break;
    }
  }
  ctx.restore();
}

const cues = {
  listening: t => {
    const d = 3 + 3 * (1 + Math.sin(t * 5));
    stroke([[39,105],[39-d,111],[39,117]]);
    stroke([[201,105],[201+d,111],[201,117]]);
  },
  thinking: t => {
    for (let i = 0; i < 3; i++) {
      ctx.fillStyle = i === Math.floor(t * 4) % 3 ? style.right_color : "#21535b";
      ctx.beginPath();
      ctx.arc(104 + i * 16, 165, 2.5, 0, 2 * Math.PI);
      ctx.fill();
    }
  },
  generating: t => {
    stroke([[89,165],[151,165]], "#21535b");
    const x = 89 + 46 * ((t % 1.3) / 1.3);
    stroke([[x,165],[x + 16,165]]);
  },
  speaking: (t, amplitude = null) => {
    for (let i = 0; i < 5; i++) {
      const h = amplitude === null ? 2 + 6 * Math.abs(Math.sin(t * 11 + i * .8))
        : amplitude * (3 + 2 * Math.min(i, 4 - i));
      const x = 104 + i * 8;
      stroke([[x,165 - h],[x,165 + h]]);
    }
  },
  executing: t => {
    const x = 89 + 15 * (Math.floor(t * 6) % 5);
    stroke([[x - 3,159],[x + 3,165],[x - 3,171]], style.right_color);
  },
  completed: () => stroke([[111,164],[118,171],[130,157]], style.right_color),
  error: () => {
    stroke([[120,145],[120,157]], style.alert_color);
    stroke([[120,163],[120,164]], style.alert_color);
  }
};

function mixColor(base, accent, amount) {
  const rgb = color => [1, 3, 5].map(i => Number.parseInt(color.slice(i, i + 2), 16));
  const to = rgb(accent);
  return "#" + rgb(base).map((value, i) => Math.round(mix(value, to[i], amount))
    .toString(16).padStart(2, "0")).join("");
}

function reactiveColor(base) {
  const [pleasure, arousal] = currentPad;
  const warmth = Math.abs(pleasure) * .18;
  const tint = pleasure >= 0 ? "#FFDAA0" : "#A8B9FF";
  return mixColor(mixColor(base, tint, warmth), "#FFFFFF", Math.max(0, arousal) * .08);
}

// Cache a tiny repeating tile once; no per-frame dot loops or external assets.
let halftonePattern;
function drawPadBackground(inactive) {
  const [pleasure, arousal] = currentPad;
  const alpha = Math.min(.13, .035 + Math.abs(pleasure) * .05 + Math.max(0, arousal) * .045);
  if (!visualGlow() || inactive >= 1) return;
  ctx.save();
  const glow = ctx.createRadialGradient(120, 112, 8, 120, 112, 112);
  glow.addColorStop(0, reactiveColor(style.right_color));
  glow.addColorStop(1, style.background_color);
  ctx.globalAlpha = alpha * Math.min(1, visualGlow()) * (1 - inactive);
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, 240, 240);
  if (!reducedMotion.matches && (dockMode || $("pad-halftone").checked)) {
    if (!halftonePattern) {
      const tile = document.createElement("canvas");
      tile.width = tile.height = 6;
      const dot = tile.getContext("2d");
      dot.fillStyle = "#FFFFFF";
      dot.fillRect(1, 1, 1, 1);
      halftonePattern = ctx.createPattern(tile, "repeat");
    }
    ctx.globalAlpha = alpha * .4 * (1 - inactive);
    ctx.fillStyle = halftonePattern;
    ctx.fillRect(0, 0, 240, 240);
  }
  ctx.restore();
}

function render(now) {
  frameRequest = null;
  startFaceRender();
  if (!frameDue(now)) return;
  const dt = previousDraw === null ? 0 : Math.min(100, now - previousDraw);
  previousDraw = now;
  let previewOnly = false;
__BEFORE_FACE__
  if (previewOnly && !layerPreviewActive()) return;
  ctx = previewOnly ? layerPreviewContext : faceContext;
  try {
    renderFaceFrame(now, dt);
  } finally {
    ctx = faceContext;
  }
  if (!previewOnly && layerPreviewActive()) layerPreviewContext.drawImage(canvas, 0, 0);
}

function renderFaceFrame(now, dt) {
  if (style.show_fps) measureFps(now);
  const {eyes, weights, rhythm, pad, emotions, variants} = sample(now);
  currentPad = pad;
  currentEmotions = Object.fromEntries(emotionNames.map((name, i) => [name, emotions[i]]));
  currentVariants = Object.fromEntries(emotionNames.map((name, i) => [name, variants[i]]));
  const t = reducedMotion.matches ? 0 : now / 1000;
  const opening = mouthOpening(now);
  showLipPreview(Boolean(lipTrack && lipTrack.playback_id === lipPreviewId
    && lipTrack.cursor < lipTrack.duration_ms));
  const state = Object.fromEntries(states.map((name, i) =>
    [name, lipPreviewActive ? Number(name === "speaking") : weights[i]]));
  advancePointer(dt);
  const behavior = avatarBehavior(now, state);
  const inactive = state.suspended + state.offline;
  const pulse = rhythm * (2 * Math.sin(t * 13) + Math.sin(t * 21));
  const gaze = {x: behavior.x * 11, y: behavior.y * 9};
  const spacing = 39 * style.eye_spacing;
  const faceOpacity = (1 - state.offline) * (1 - .77 * state.suspended);
  ctx.globalAlpha = 1;
  ctx.fillStyle = profile() === "lite" ? "#000000" : style.background_color;
  ctx.fillRect(0, 0, 240, 240);
  if (style.render_mode === "pack" && drawPack(now, t, behavior, inactive, state, opening)) return;
  drawPadBackground(inactive);
  const manga = style.shape === "manga_hero" || style.shape === "anime_shonen";
  if (profile() === "desktop" && (manga || style.shape === "comic_eyes" || style.shape === "chibi_meme")) {
    for (const emotion of ["excited", "alert", "sleepy", "confused", "concerned"]) {
      const intensity = emotion === "alert" ? Math.max(state.error, emotionWeight(emotion))
        : emotionWeight(emotion);
      if (intensity > .002) drawAura(t, inactive, emotion, intensity);
    }
  }
  // The two closed lids give way to a single low-power line when offline.
  ctx.globalAlpha = faceOpacity;
  ctx.save();
  shiftEyeLayers(ctx, behavior.bob);
  const hasIris = manga || style.shape === "chibi_meme";
  for (let i = 0; i < 2; i++) {
    const [w, h, y, slant, r, top, bottom] = eyes.map(pair => pair[i]);
    const open = Math.max(0, (1 - inactive) * (1 - behavior.blink[i]));
    const width = mix(38, w, 1 - inactive) * style.eye_scale;
    const height = Math.max(2, mix(2, h + pulse + 3 * behavior.attention, open) * style.eye_scale);
    const x = 120 + (i === 0 ? -spacing : spacing) + (hasIris ? 0 : gaze.x);
    const center = 110 + y * (1 - inactive) - 1.2 * behavior.attention + (hasIris ? 0 : gaze.y);
    let color = i === 0 ? style.left_color : style.right_color;
    if (manga) color = mixColor(color, i === 0 ? style.right_color : style.left_color,
      emotionWeight("excited"));
    color = reactiveColor(mixColor(color, style.alert_color,
      Math.max(emotionWeight("alert"), state.error)));
    if (profile() === "lite") color = mixColor(color, "#FFFFFF", .55);
    eye(x, center, width, height, slant * (1 - inactive),
      r * style.eye_scale * style.corner_radius / .6, top * open, bottom * open, color, i, open, gaze, t);
  }
  ctx.restore();
  ctx.globalAlpha = faceOpacity * (1 - inactive);
  const mouthRhythm = contract.speaking || contract.operational_state === "speaking" ? rhythm : 0;
  drawDetails(t, mouthRhythm, spacing, true, false, opening);
  const shine = Math.max(state.thinking,
    emotionWeight("thinking") + emotionWeight("focused"));
  drawEyewear(now, t, spacing, behavior.bob, shine);
  drawHeadwear(now, t, behavior.bob, state.listening, rhythm);
  ctx.lineWidth = 2;
  ctx.lineCap = "round";
  ctx.globalAlpha = .26 * state.offline;
  stroke([[105,110],[135,110]]);
  for (const [name, draw] of Object.entries(cues)) {
    if (name === "speaking" && mouthVisible()) continue;
    const opacity = name === "speaking"
      ? (opening === null ? rhythm : Number(opening > 0)) * (1 - inactive) : state[name];
    if (opacity > 0) {
      ctx.globalAlpha = opacity;
      draw(t, opening);
    }
  }
}

// Dedicated dock: read-only same-origin polling, without chat or studio controls.
async function dockPollStyle() {
  try {
    if (document.visibilityState !== "hidden") {
      const data = await styleRequest("");
      if (JSON.stringify({...style, layer_overrides: confirmedLayers}) !== JSON.stringify(styleSnapshot(data))) {
        applyStyle(data, false);
      }
    }
  } catch { $("dock-state").textContent = "sin conexión"; }
  finally { setTimeout(dockPollStyle, 750); }
}
async function dockPollExpression() {
  try {
    if (document.visibilityState !== "hidden") {
      const data = await expressionRequest();
      apply(data);
      $("dock-state").textContent = data.operational_state;
    }
  } catch { $("dock-state").textContent = "sin conexión"; }
  finally { setTimeout(dockPollExpression, 150); }
}
if (dockMode) {
  $("dock-toggle").onclick = () => {
    $("dock-details").hidden = !$("dock-details").hidden;
    $("dock-toggle").setAttribute("aria-pressed", String(!$("dock-details").hidden));
  };
  apply(initial);
  dockPollStyle();
  dockPollExpression();
  startLipSync();
  startFaceRender();
}
