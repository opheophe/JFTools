"use strict";

// ---- audio fallback (converted track / browser copy) -------------------------

// A file whose audio the browser cannot decode (a DTS or TrueHD rip) plays with
// picture and no sound, and fires no error at all. The server probes the first
// audio stream, so act on that here rather than leaving the viewer to wonder
// where the sound went.
function plIsAc3(audio) {
  const codec = ((audio || {}).codec || "").toLowerCase();
  return codec === "ac3" || codec === "eac3";
}

// AC-3 and E-AC-3 are decoded by the operating system on some browsers and not
// at all on others. When the browser says it cannot take either in MP4, make the
// copy up front instead of waiting for the four-second silence check, which some
// browsers cannot perform at all (they have no decoded-byte counter).
function plUnsupportedAc3(audio) {
  if (!plIsAc3(audio)) return false;
  const probe = document.createElement("video");
  return !probe.canPlayType('video/mp4; codecs="ac-3"')
    && !probe.canPlayType('video/mp4; codecs="ec-3"');
}

function plHandleAudio(data) {
  // HLS carries its own AAC audio, and a prepared copy is already complete.
  if (plDead || plPrepared || plCompanion || plHlsToken) return;
  const current = plAudioTracks[plAudioCurrent] || data.audio || {};
  if (current && current.codec) plHasAudio = true;
  else if (data.audio) plHasAudio = Boolean(data.audio.codec);
  if (data.audio && !data.audio.codec && !plAudioTracks.length) {
    plSetStatus("This file has no audio track.", "warn");
    return;
  }
  plCopyWhy = current.copy_reason || data.copy_reason || "";
  if (plAudioCurrent === 0 && (plCopyWhy || plUnsupportedAc3(current))) {
    plAudioFirstBroken = true;
  }
  // A browser copy only exists because one was needed for this exact file, so
  // prefer it even when the codec looks decodable: whoever made it found that
  // it wasn't.
  if (data.copy_ready) {
    plSwitchToPrepared();
    return;
  }
  // A converted audio track exists for the first stream: play the original
  // (muted) video alongside it right away.
  if (data.audio_ready && plAudioCurrent === 0) {
    plStartCompanion(0);
    return;
  }
  // Keep the button reachable for surround audio even when the browser claims
  // it can decode it: a silent chrome/firefox is not obvious until it happens,
  // and converting the audio is the way out.
  if (plIsAc3(current)) plPrepare.hidden = false;
  // Another stream can only be played through the companion path.
  if (plAudioCurrent !== 0) {
    plPrepare.hidden = false;
    plPrepareAudio(plAudioCurrent);
    return;
  }
  if (plUnsupportedAc3(current)) {
    plCopyWhy = "AC-3 audio";
    plPrepareAudio(plAudioCurrent);
    return;
  }
  if (!plCopyWhy) return;
  plPrepare.hidden = false;
  plPrepareAudio(plAudioCurrent);
}

// Why the audio was converted, as a lead-in for the status line; empty when
// the viewer asked for it themselves.
function plCopyNote() {
  return plCopyWhy ? plCopyWhy + " won't play in this browser. " : "";
}

function plPlayingCopy() {
  return plCopyNote() + "Playing the browser copy.";
}

function plPlayingCompanion() {
  return plCopyNote() + "Playing with converted audio.";
}

function plCopyProgress(message) {
  const tail = message || "Converting audio…";
  return plCopyNote() + tail;
}

// ---- companion audio --------------------------------------------------------
//
// The file's own audio cannot be decoded, so the server converted it to a
// small AAC track. The original video plays muted, and the converted track
// plays next to it; play/pause, seek, speed and drift correction keep the two
// aligned. This avoids the slow full remux (and its movie-sized copy).

function plStopCompanion() {
  if (!plCompanion) return;
  plCompanion = false;
  clearInterval(plSyncTimer);
  plSyncTimer = null;
  if (!plHlsToken) plVideo.muted = false;
  try { plAudio.pause(); } catch (err) { /* ignore */ }
  plAudio.removeAttribute("src");
}

function plAudioUrl(stream) {
  return "/api/player/audio?path=" + plEnc(PL.path) +
    "&prepared=1&stream=" + encodeURIComponent(stream || 0);
}

function plCompanionSync() {
  if (!plCompanion || !plAudio) return;
  if (plVideo.paused || plVideo.ended) {
    if (!plAudio.paused) plAudio.pause();
    return;
  }
  const attempt = plAudio.play();
  if (attempt && typeof attempt.catch === "function") attempt.catch(() => { /* ignore */ });
}

// The listeners that keep the companion track on the video are installed once;
// switching languages only swaps plAudio.src.
function plWireCompanion() {
  plVideo.addEventListener("play", plCompanionSync);
  plVideo.addEventListener("pause", plCompanionSync);
  plVideo.addEventListener("seeked", () => {
    if (!plCompanion) return;
    try { plAudio.currentTime = plVideo.currentTime; } catch (err) { /* ignore */ }
    plCompanionSync();
  });
  plVideo.addEventListener("ratechange", () => {
    if (!plCompanion) return;
    try { plAudio.playbackRate = plVideo.playbackRate; } catch (err) { /* ignore */ }
  });
  plAudio.addEventListener("loadedmetadata", () => {
    if (!plCompanion) return;
    try {
      if (plVideo.currentTime > 0.1) plAudio.currentTime = plVideo.currentTime;
      plAudio.playbackRate = plVideo.playbackRate;
    } catch (err) { /* ignore */ }
    plCompanionSync();
  });
}

function plStartCompanion(stream) {
  stream = Math.max(0, Number(stream) || 0);
  if (plHlsToken || !plAudio) return;
  if (plCompanion && stream === plAudioCurrent && plAudio.getAttribute("src")) {
    plCompanionSync();
    return;
  }
  if (plCompanion) plStopCompanion();
  plCompanion = true;
  plAudioCurrent = stream;
  if (plAudioSel) plAudioSel.value = String(stream);
  plPrepare.hidden = true;
  plPrepare.disabled = false;
  plVideo.muted = true;
  plAudio.src = plAudioUrl(stream);
  plAudio.load();

  // Two elements never stay sample-perfect; nudge the audio back onto the
  // video whenever they drift apart.
  clearInterval(plSyncTimer);
  plSyncTimer = setInterval(() => {
    if (!plCompanion || plVideo.paused || plAudio.paused) return;
    if (Math.abs(plVideo.currentTime - plAudio.currentTime) > 0.4) {
      try { plAudio.currentTime = plVideo.currentTime; } catch (err) { /* ignore */ }
    }
  }, 4000);

  plSetStatus(plPlayingCompanion(), plCopyWhy ? "warn" : "");
  plCompanionSync();
  plTryPlay();
}

function plSwitchToPrepared() {
  const at = plVideo.currentTime || 0;
  plStopHls();
  plPrepared = true;
  plDead = false;
  plPrepare.hidden = true;
  // The full copy carries its own audio; drop the companion track.
  plStopCompanion();
  plSetStatus(plPlayingCopy(), plCopyWhy ? "warn" : "");
  const restore = () => {
    plVideo.removeEventListener("loadedmetadata", restore);
    if (at > 0) {
      try { plVideo.currentTime = at; } catch (err) { /* ignore */ }
    }
    plApplyModes(plCurrent);
    // The copy carries the first audio stream; another chosen language still
    // comes from the original file through the companion track.
    if (plAudioCurrent > 0) plStartCompanion(plAudioCurrent);
    plTryPlay();
  };
  plVideo.addEventListener("loadedmetadata", restore);
  plVideo.src = plStreamUrl(true);
  plVideo.load();
}

async function plPollPrepare(stream) {
  stream = Math.max(0, Number(stream) || 0);
  clearInterval(plPreparePoll);
  plPreparePoll = setInterval(async () => {
    let data = {};
    try {
      const res = await fetch(
        "/api/player/prepare/status?path=" + plEnc(PL.path) +
        "&stream=" + encodeURIComponent(stream)
      );
      data = await res.json();
    } catch (err) {
      return; // keep polling through a blip
    }
    if (data.status === "running") {
      plSetStatus(plCopyProgress(data.message), "warn");
      return;
    }
    clearInterval(plPreparePoll);
    plPreparePoll = null;
    plPrepare.disabled = false;
    plSetAudioBusy(false);
    if (data.status === "done") {
      if (data.kind === "copy" || plPrepareKind === "copy") plSwitchToPrepared();
      else plStartCompanion(stream);
    } else if (data.status === "error") {
      plSetStatus(data.error || "The audio conversion failed.", "error");
    } else plIdleStatus();
  }, 1500);
}

async function plPrepareAudio(stream) {
  if (plPrepare.disabled) return;
  stream = Math.max(0, Number(stream) || 0);
  plPrepare.disabled = true;
  plPrepareKind = "audio";
  plPrepare.textContent = "Fix audio";
  plSetStatus(plCopyProgress("Starting…"), "warn");
  try {
    const res = await fetch(
      "/api/player/prepare?path=" + plEnc(PL.path) +
      "&kind=audio&stream=" + encodeURIComponent(stream)
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      plSetStatus(data.error || "Could not start the audio conversion.", "error");
      plPrepare.disabled = false;
      plSetAudioBusy(false);
      return;
    }
    if (data.status === "done") {
      plStartCompanion(stream);
      return;
    }
    plSetAudioBusy(true);
    plPollPrepare(stream);
  } catch (err) {
    plSetStatus("Could not start the audio conversion: " + err, "error");
    plPrepare.disabled = false;
    plSetAudioBusy(false);
  }
}

async function plPrepareCopy() {
  if (plPrepare.disabled) return;
  plPrepare.disabled = true;
  plPrepareKind = "copy";
  plPrepare.textContent = "Make browser copy";
  plSetStatus(plCopyProgress("Starting…"), "warn");
  try {
    const res = await fetch("/api/player/prepare?path=" + plEnc(PL.path) + "&kind=copy");
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      plSetStatus(data.error || "Could not start the browser copy.", "error");
      plPrepare.disabled = false;
      return;
    }
    if (data.status === "done") {
      plSwitchToPrepared();
      return;
    }
    plPollPrepare(plAudioCurrent);
  } catch (err) {
    plSetStatus("Could not start the browser copy: " + err, "error");
    plPrepare.disabled = false;
  }
}

function plSuggestCopy(message) {
  // The video itself will not play: only a full remux can fix that.
  plPrepareKind = "copy";
  plPrepare.textContent = "Make browser copy";
  plSetStatus(message, "warn");
  plPrepare.hidden = false;
  plPrepare.disabled = false;
}

// Ask the server why the video element gave up. A file that is not reachable
// (bad Media paths, or gone from disk) is not something a remux can fix, so
// report the server's own message instead of suggesting a browser copy.
async function plStreamError() {
  const controller = new AbortController();
  try {
    const res = await fetch(plStreamUrl(false), {
      signal: controller.signal,
      headers: { Range: "bytes=0-0" },
    });
    if (res.ok) return "";
    const data = await res.json().catch(() => null);
    return (data && data.error) || "";
  } catch (err) {
    return "";
  } finally {
    controller.abort();
  }
}

async function plExplainFailure(message) {
  const serverError = await plStreamError();
  if (serverError) {
    plPrepare.hidden = true;
    plSetStatus(serverError, "error");
    return;
  }
  plSuggestCopy(message);
}

async function plOnVideoError() {
  if (plDead) return;
  if (plPrepared) {
    // The cached copy is unplayable too (a video codec this browser cannot
    // decode, or a damaged file): say so instead of freezing silently.
    plSetStatus(
      "This browser can't play the browser copy either — its video codec may " +
        "not be supported.",
      "error"
    );
    return;
  }
  if (plHlsToken) {
    // hls.js reports its own fatal errors and can recover from some of them;
    // only a native HLS element (Safari) leaves the error to us.
    if (!plHls) plHlsFatal("The Jellyfin stream could not be played.");
    return;
  }
  // A stream is being started; an error from the previous source is expected.
  if (plHlsStarting) return;
  const at = plVideo.currentTime || 0;
  if (plHlsAvailable) {
    plSetStatus(
      "This browser can't play the file directly — switching to the Jellyfin stream…",
      "warn"
    );
    if (await plStartHls(at, plAudioHlsIndex())) return;
  }
  plDead = true;
  plSetOverlay(false);
  await plExplainFailure(
    "This browser can't play the file as it is (usually the container, video " +
      "or audio codec). Make a browser copy to remux it with ffmpeg."
  );
}

// ---- wiring ------------------------------------------------------------------

function plInit() {
  plFile.textContent = PL.file || "Player";
  plFile.title = PL.path || "";
  if (!PL.path) {
    plSetStatus("No file to play.", "error");
    return;
  }

  plSetStatus("Preparing playback…");

  plVideo.addEventListener("timeupdate", plUpdateTime);
  plVideo.addEventListener("loadedmetadata", plUpdateTime);
  plVideo.addEventListener("durationchange", plUpdateTime);
  plVideo.addEventListener("timeupdate", plRenderCues);
  plVideo.addEventListener("seeked", plRenderCues);
  plVideo.addEventListener("pause", plRenderCues);
  plVideo.textTracks.addEventListener("change", plOnTracksChange);
  // Files can carry in-band subtitle tracks that appear with the metadata;
  // keep them off so the "Off" choice really means no subtitles.
  plVideo.addEventListener("loadedmetadata", () => {
    plDisableForeignTracks();
    plApplyModes(plCurrent);
  });
  plWireCompanion();
  plVideo.addEventListener("canplay", plTryPlay);
  plVideo.addEventListener("play", () => plSetOverlay(false));
  plVideo.addEventListener("error", plOnVideoError);

  // The click that opened the window is often the only user gesture we get, so
  // the first one anywhere in here is a chance to start playback for real.
  document.addEventListener("pointerdown", () => plTryPlay(), { once: true });
  if (plOverlay) plOverlay.addEventListener("click", plTryPlay);

  // A container the browser can open but whose audio it cannot decode plays
  // silently, with no error at all. Chrome counts decoded audio bytes, so a
  // file with an audio track and nothing decoded is a silent one: convert the
  // audio without being asked. The server has already done this for the codecs
  // no browser can handle (DTS, TrueHD); this catches the rest — AC-3 and
  // E-AC-3 play on some platforms and are silent on others.
  plVideo.addEventListener("timeupdate", () => {
    if (plDead || plPrepared || plCompanion || plHlsToken || plAudioChecked || plCopyWhy) return;
    if (plHasAudio === false) return;
    if (plVideo.currentTime < 4) return;
    if (typeof plVideo.webkitAudioDecodedByteCount !== "number") return;
    if (plVideo.webkitAudioDecodedByteCount > 0) return;
    // Firefox can say whether the file has audio at all; Chrome cannot, and a
    // muted-by-missing-codec file is the case worth flagging.
    if (typeof plVideo.mozHasAudio === "boolean" && !plVideo.mozHasAudio) return;
    if (plVideo.audioTracks && plVideo.audioTracks.length === 0) return;
    plAudioChecked = true;
    plAudioFirstBroken = true;
    plCopyWhy = "This file's audio";
    plPrepare.hidden = false;
    plPrepareAudio(plAudioCurrent);
  });

  plVideo.addEventListener("stalled", () => {
    if (!plVideo.duration && !plHlsToken && !plSourceStarting) {
      plSuggestCopy("The browser stopped loading this file. Make a browser copy if it won't play.");
    }
  });

  // A file the browser silently refuses to decode never fires "error" on every
  // platform, so offer the copy after a while too.
  setTimeout(() => {
    if (!plDead && !plVideo.duration && !plHlsToken && !plSourceStarting) {
      plExplainFailure("Still loading… if this file won't play, make a browser copy.");
    }
  }, 12000);

  // Stop the Jellyfin transcode when the window closes or navigates elsewhere.
  window.addEventListener("pagehide", plStopHls);
  window.addEventListener("beforeunload", plStopHls);

  document.querySelectorAll("[data-skip]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const delta = Number(btn.dataset.skip) || 0;
      const duration = plDuration();
      let next = plVideo.currentTime + delta;
      if (duration) next = Math.min(next, duration);
      plVideo.currentTime = Math.max(0, next);
    });
  });

  plGoto.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      plJump();
    }
  });
  document.getElementById("pl-goto-go").addEventListener("click", plJump);

  plRate.addEventListener("change", () => {
    plVideo.playbackRate = Number(plRate.value) || 1;
  });
  plVideo.addEventListener("ratechange", () => {
    plRate.value = String(plVideo.playbackRate);
  });

  plSubs.addEventListener("change", () => plChooseTrack(plSubs.value));
  if (plAudioSel) {
    plAudioSel.addEventListener("change", () => plSwitchAudio(plAudioSel.value));
  }
  plPrepare.addEventListener("click", () => {
    if (plPrepareKind === "copy") plPrepareCopy();
    else plPrepareAudio(plAudioCurrent);
  });

  // The Subfind dialog drives this page from its iframe: select a track (a
  // freshly downloaded subtitle) or re-list the tracks (a sync/delete changed
  // the files on disk). "hello" lets the dialog re-sync its Now playing state.
  window.addEventListener("message", (ev) => {
    if (ev.source !== window.parent) return;
    const msg = (ev.data && typeof ev.data === "object") ? ev.data : {};
    if (!msg.jftools) return;
    if (msg.action === "hello") {
      const t = plCurrent >= 0 ? plTracks[plCurrent] : null;
      plPostParent({
        action: "ready",
        spec: t ? t.spec : "",
        label: t ? t.label : "",
        kind: t ? t.kind : "",
        file: t ? (t.file || "") : "",
      });
    } else if (msg.action === "select" && msg.spec) {
      plSelectBySpec(String(msg.spec));
    } else if (msg.action === "reload") {
      plReloadTracks();
    }
  });

  plUpdateTime();
  plLoadTracks().then((data) => {
    if (!data) {
      // The track list failed, but the file may still play: fall back to the
      // direct stream rather than leaving the player empty.
      plVideo.src = plStreamUrl(false);
      plVideo.load();
      plTryPlay();
      return;
    }
    // Pick direct play or Jellyfin HLS before touching the video element, so an
    // MKV never reaches a browser that would only download it.
    plStartSource(data);
    // A track named in the link wins; otherwise show the best one so subtitles
    // are visible without hunting through the selector.
    let index = PL.track ? plTracks.findIndex((t) => t.spec === PL.track) : -1;
    if (index < 0) index = plTracks.findIndex((t) => t.default && t.playable);
    if (index >= 0) plChooseTrack(String(index));
  });
}

function plJump() {
  const seconds = plParseTime(plGoto.value);
  if (!isFinite(seconds)) {
    plSetStatus("Enter a time like 1:23 or 0:12:45.", "error");
    return;
  }
  const duration = plDuration();
  plVideo.currentTime = duration ? Math.min(seconds, duration) : seconds;
  plIdleStatus();
}

plInit();
