import { dom, formatSize, postJSON, state } from "./state.js";

let uploadMsgTimer = null;

export function syncSourceModeUI(mode) {
  state.sourceMode = mode === "file" ? "file" : mode === "sim" ? "sim" : "live";
  dom.sourceModeSel.value = state.sourceMode;
  dom.wrapFile.style.display = state.sourceMode === "file" ? "flex" : "none";
  const canRec = state.sourceMode === "live" || state.sourceMode === "sim";
  dom.btnRec.disabled = !canRec && !state.isRecording;
  if (!state.isRecording) {
    dom.recStatus.textContent = canRec ? "idle" : "file mode";
  }
}

function populateSelect(sel, items, preferred, emptyLabel) {
  const keep = preferred || sel.value;
  sel.innerHTML = "";
  if (!Array.isArray(items) || items.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = emptyLabel;
    sel.appendChild(opt);
    return "";
  }
  let found = false;
  for (const item of items) {
    const opt = document.createElement("option");
    opt.value = item.name;
    opt.textContent = item.name + " (" + formatSize(item.size_bytes) + ")";
    if (item.name === keep) {
      opt.selected = true;
      found = true;
    }
    sel.appendChild(opt);
  }
  if (!found) sel.selectedIndex = 0;
  return sel.value;
}

function triggerDownload(kind, name) {
  if (!name) return;
  const a = document.createElement("a");
  a.href = "/api/videos/download?kind=" + encodeURIComponent(kind) + "&name=" + encodeURIComponent(name);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function setUploadMsg(msg, timeoutMs) {
  dom.uploadStatus.textContent = msg;
  if (uploadMsgTimer) clearTimeout(uploadMsgTimer);
  if (timeoutMs > 0) {
    uploadMsgTimer = setTimeout(() => {
      dom.uploadStatus.textContent = "";
    }, timeoutMs);
  }
}

export async function loadVideos(preferSource, preferResult) {
  try {
    const res = await fetch("/api/videos", { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    if (data.source_mode) syncSourceModeUI(data.source_mode);
    const srcPick = populateSelect(
      dom.videoSelect,
      data.sources,
      preferSource || data.selected_video,
      "(no videos)"
    );
    populateSelect(
      dom.resultSelect,
      data.results,
      preferResult || state.lastResultFile,
      "(no results)"
    );
    const hasSrc = Boolean(srcPick);
    dom.btnAnalyze.disabled = !hasSrc && !state.isAnalyzing;
    dom.btnSrcDl.disabled = !hasSrc;
    dom.btnSrcDel.disabled = !hasSrc;
    const hasRes = Boolean(dom.resultSelect.value);
    dom.btnResDl.disabled = !hasRes;
    dom.btnResDel.disabled = !hasRes;
  } catch {
    // ignore transient offline error
  }
}

export function initFiles() {
  const {
    sourceModeSel,
    videoSelect,
    resultSelect,
    btnRec,
    recStatus,
    btnAnalyze,
    analyzeStatus,
    btnUpload,
    fileUpload,
    btnSrcDl,
    btnResDl,
    btnSrcDel,
    btnResDel,
  } = dom;

  sourceModeSel.addEventListener("change", async () => {
    const mode = sourceModeSel.value;
    syncSourceModeUI(mode);
    const body = mode === "file" ? { mode, name: videoSelect.value || null } : { mode };
    await postJSON("/api/source", body);
    loadVideos();
  });

  videoSelect.addEventListener("change", async () => {
    const name = videoSelect.value;
    btnAnalyze.disabled = !name && !state.isAnalyzing;
    btnSrcDl.disabled = !name;
    btnSrcDel.disabled = !name;
    if (state.sourceMode === "file" && name) {
      await postJSON("/api/source", { mode: "file", name });
    }
  });

  resultSelect.addEventListener("change", () => {
    const hasRes = Boolean(resultSelect.value);
    btnResDl.disabled = !hasRes;
    btnResDel.disabled = !hasRes;
  });

  btnRec.addEventListener("click", async () => {
    if (!state.isRecording) {
      const res = await postJSON("/api/record/start");
      if (res && res.ok) {
        state.isRecording = true;
        state.lastRecFile = res.name || res.rec_file || null;
        btnRec.textContent = "Stop Rec";
        btnRec.classList.add("is-recording");
        btnRec.setAttribute("aria-pressed", "true");
        recStatus.textContent = "REC 0f";
        recStatus.classList.add("is-recording");
        btnRec.disabled = false;
      } else {
        recStatus.textContent = "rec err";
        recStatus.classList.remove("is-recording");
      }
    } else {
      const res = await postJSON("/api/record/stop");
      state.isRecording = false;
      btnRec.textContent = "Record";
      btnRec.classList.remove("is-recording");
      btnRec.setAttribute("aria-pressed", "false");
      recStatus.classList.remove("is-recording");
      const canRec = state.sourceMode === "live" || state.sourceMode === "sim";
      btnRec.disabled = !canRec;
      const savedName = res && res.saved && res.saved.name ? res.saved.name : state.lastRecFile;
      recStatus.textContent = savedName ? "saved" : (canRec ? "idle" : "file mode");
      loadVideos(savedName, null);
    }
  });

  btnAnalyze.addEventListener("click", async () => {
    if (!state.isAnalyzing) {
      const name = videoSelect.value;
      if (!name) return;
      analyzeStatus.textContent = "starting";
      const res = await postJSON("/api/analyze/start", { name });
      if (res && res.ok) {
        state.isAnalyzing = true;
        btnAnalyze.textContent = "Stop";
      } else {
        analyzeStatus.textContent = "error";
      }
    } else {
      analyzeStatus.textContent = "stopping";
      await postJSON("/api/analyze/stop");
      state.isAnalyzing = false;
      btnAnalyze.textContent = "Run";
      loadVideos();
    }
  });

  btnUpload.addEventListener("click", () => {
    fileUpload.value = "";
    fileUpload.click();
  });

  fileUpload.addEventListener("change", async () => {
    const file = fileUpload.files && fileUpload.files[0];
    if (!file) return;
    setUploadMsg("uploading...", 0);
    try {
      const res = await fetch("/api/videos/upload?name=" + encodeURIComponent(file.name), {
        method: "POST",
        headers: { "Content-Type": file.type || "application/octet-stream" },
        body: file,
      });
      if (!res.ok) {
        setUploadMsg("upload err", 2500);
        return;
      }
      const data = await res.json();
      const uploadedName = data && data.file ? data.file.name : "";
      setUploadMsg("uploaded", 2000);
      await loadVideos(uploadedName, null);
      if (state.sourceMode === "file" && uploadedName) {
        await postJSON("/api/source", { mode: "file", name: uploadedName });
      }
    } catch {
      setUploadMsg("upload err", 2500);
    }
  });

  btnSrcDl.addEventListener("click", () => triggerDownload("source", videoSelect.value));
  btnResDl.addEventListener("click", () => triggerDownload("result", resultSelect.value));

  btnSrcDel.addEventListener("click", async () => {
    const name = videoSelect.value;
    if (!name) return;
    await postJSON("/api/videos/delete", { name, kind: "source" });
    loadVideos();
  });

  btnResDel.addEventListener("click", async () => {
    const name = resultSelect.value;
    if (!name) return;
    await postJSON("/api/videos/delete", { name, kind: "result" });
    loadVideos();
  });
}
