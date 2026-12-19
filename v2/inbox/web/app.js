"use strict";

const $ = id => document.getElementById(id);
const MiB = 1024 * 1024;
const chunkSize = 4 * MiB;
const root = "/api/inbox";
const urlPattern = /https?:\/\/[^\s<>"'，。！？、；）】》]+/i;
const key = "inbox.token";
const statusText = {
  link: "仅存链接", uploading: "待续传", received: "已收 · 待归档",
  processing: "归档中", archived: "已归档", failed: "处理失败"
};
const ext = {
  file: /\.(mp4|m4v|mov|webm|mkv|avi|heic|heif|jpg|jpeg|png|webp|gif)$/i,
  voice: /\.(webm|ogg|wav|m4a|mp3|mp4|aac)$/i
};
let token = sessionStorage.getItem(key) || "";
let previewURL = "", previewGeneration = 0;
let limit = 512 * MiB;
let media = {}, request = null, busy = false, recording = false, recorder = null;
let generation = 0, refreshTimer, query = "", receipt = "";
const sendText = $("send").querySelector("span");

function show(id, message = "", error = false) {
  if (id === "notice") receipt = "";
  $(id).textContent = message;
  $(id).classList.toggle("error", error);
}

function uuid() {
  if (window.crypto?.randomUUID) return crypto.randomUUID();
  return "10000000-1000-4000-8000-100000000000".replace(/[018]/g, c =>
    (Number(c) ^ crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4))).toString(16));
}

function formatBytes(n) {
  return n >= MiB ? (n / MiB).toFixed(1) + " MB" : Math.ceil(n / 1024) + " KB";
}

async function api(path, data, method = data ? "POST" : "GET", uploadId) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 90000);
  const binary = data instanceof Blob;
  const headers = { Authorization: "Bearer " + token };
  if (uploadId) headers["X-Upload-Id"] = uploadId;
  if (data) headers["Content-Type"] = binary ? "application/octet-stream" : "application/json";
  try {
    const response = await fetch(root + path, {
      method, headers, body: binary ? data : JSON.stringify(data),
      cache: "no-store", redirect: "error", signal: controller.signal
    });
    const result = await response.json().catch(() => null);
    if (!response.ok || !result) {
      const error = new Error(result?.error || "服务暂时不可用，请稍后重试。");
      error.status = response.status;
      throw error;
    }
    return result;
  } catch (error) {
    if (error.status) throw error;
    throw new Error("连接中断，暂时无法确认收件结果。");
  } finally {
    clearTimeout(timeout);
  }
}

function auth(connected) {
  $("login").hidden = connected;
  $("connected").hidden = !connected;
  $("refresh").disabled = $("find").disabled = !connected;
  if (!connected) {
    clearTimeout(refreshTimer);
    lookup(false);
    token = "";
    sessionStorage.removeItem(key);
    closePreview();
    $("list").replaceChildren();
    empty("连接后查看收件记录");
  }
}

function empty(text) {
  $("empty").hidden = !text;
  $("empty").querySelector("p").textContent = text;
}

function report(item) {
  show("notice", (statusText[item.status] || "待确认") + " · " + item.id.slice(0,8), item.status === "failed");
  receipt = item.id;
}

function updateList(items) {
  const list = $("list");
  const previous = new Map(Array.from(list.children, el => [el.dataset.id, el]));
  let next = list.firstElementChild;
  for (const item of items) {
    const card = previous.get(item.id) || node("article", "");
    previous.delete(item.id);
    card.dataset.id = item.id;
    const version = JSON.stringify(item);
    if (card.version !== version) {
      const body = renderItem(item, card);
      const old = card.firstElementChild;
      if (old) {
        body.querySelector("details").open = old.querySelector("details").open;
        old.replaceWith(body);  // Keep the active media element attached and playing.
      } else card.append(body);
      card.version = version;
    }
    if (card !== next) list.insertBefore(card, next);
    next = card.nextElementSibling;
    if (item.id === receipt) report(item);
  }
  for (const card of previous.values()) {
    if (card.querySelector("#remotePreview")) closePreview();
    card.remove();
  }
}

function scheduleRefresh(delay) {
  if (!document.hidden && token) refreshTimer = setTimeout(() => refresh(), delay);
}

async function refresh(signIn = false) {
  if (!token) return;
  clearTimeout(refreshTimer);
  const current = ++generation;
  $("refresh").disabled = true;
  if (signIn) show("authNotice", "正在连接…");
  try {
    const result = query ? {items: [await api("/" + query)]} : await api("");
    if (generation !== current) return;
    sessionStorage.setItem(key, token);
    $("token").value = "";
    auth(true);
    limit = result.limit_bytes || limit;
    if (!media.file) hint();
    show("authNotice");
    show("listNotice");
    updateList(result.items);
    empty(result.items.length ? "" : "还没有收藏，先收一段喜欢的画面吧。");
    if (result.items.some(item => ["received", "processing"].includes(item.status))) scheduleRefresh(3000);
  } catch (error) {
    if (generation !== current) return;
    if (signIn || error.status === 401) auth(false);
    else if (!error.status || error.status >= 500) scheduleRefresh(15000);
    show(token ? "listNotice" : "authNotice", error.message, true);
  } finally {
    if (generation === current) $("refresh").disabled = !token;
  }
}

$("login").onsubmit = event => {
  event.preventDefault();
  token = $("token").value.trim();
  if (token) refresh(true);
};
$("logout").onclick = () => {
  if (busy || recording) return;
  generation++;
  clear();
  auth(false);
  show("authNotice");
  show("listNotice");
};
$("refresh").onclick = () => refresh();
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(refreshTimer);
  else if (token && $("login").hidden) refresh();
});

function lookup(open) {
  query = "";
  $("receiptId").value = "";
  $("lookup").hidden = !open;
  $("find").textContent = open ? "返回最近" : "按编号查找";
  $("find").setAttribute("aria-expanded", String(open));
  $("recentTitle").textContent = "最近收件";
  if (open) $("receiptId").focus();
}
$("find").onclick = () => {
  const open = $("lookup").hidden;
  lookup(open);
  if (!open) refresh();
};
$("lookup").onsubmit = event => {
  event.preventDefault();
  const id = $("receiptId").value.trim().toLowerCase();
  if (!/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(id)) {
    return show("listNotice", "请展开收件记录，复制完整的 36 位编号。", true);
  }
  query = id;
  $("recentTitle").textContent = "查询结果";
  updateList([]);
  empty("");
  refresh();
};

function node(tag, text, cls = "") {
  const el = document.createElement(tag);
  el.textContent = text;
  el.className = cls;
  return el;
}

function closePreview() {
  previewGeneration++;
  if (previewURL) URL.revokeObjectURL(previewURL);
  previewURL = "";
  $("remotePreview")?.remove();
}

async function preview(item, slot, parent) {
  closePreview();
  const opened = previewGeneration;
  const panel = node("div","");
  panel.id = "remotePreview";
  const close = node("button","关闭预览");
  close.onclick = closePreview;
  const info = node("small","正在读取…");
  panel.append(close, info);
  parent.append(panel);
  const mediaInfo = item[slot];
  const suffix = mediaInfo.name.split(".").pop().toLowerCase();
  const kind = slot === "voice" ? "audio" :
    /^(heic|heif|jpe?g|png|webp|gif)$/.test(suffix) ? "image" : "video";
  const subtype = {jpg:"jpeg", mov:"quicktime", m4a:"mp4", m4v:"mp4",
    mkv:"x-matroska",avi:"x-msvideo",mp3:"mpeg"}[suffix] || suffix;
  const element = document.createElement(kind === "image" ? "img" : kind);
  element.controls = true;
  element.playsInline = true;
  element.alt = "收件预览";
  element.onerror = () => {info.textContent = "浏览器无法播放此格式，请在归档电脑上查看。";};
  try {
    const response = await fetch(root + "/" + item.id + "/" + slot, {
      headers:{Authorization:"Bearer " + token}, cache:"no-store", redirect:"error"
    });
    if (!response.ok) throw new Error();
    const bytes = await response.arrayBuffer();
    if (bytes.byteLength !== mediaInfo.size || !window.crypto?.subtle ||
        await sha256(bytes) !== mediaInfo.sha256) {
      info.textContent = "无法通过文件校验，请在归档电脑上核对原件。";
      return;
    }
    if (opened !== previewGeneration) return;
    previewURL = URL.createObjectURL(new Blob([bytes], {type: kind + "/" + subtype}));
    element.src = previewURL;
    info.textContent = "";
    panel.append(element);
  } catch {
    info.textContent = "预览读取失败，请刷新收件记录后重试。";
  }
}

function copyButton(label, value) {
  const button = node("button", label);
  button.type = "button";
  button.onclick = async () => {
    button.disabled = true;
    try {
      await navigator.clipboard.writeText(value);
      button.textContent = "已复制";
    } catch {
      button.textContent = "请选中文字复制";
    }
    setTimeout(() => {
      button.textContent = label;
      button.disabled = false;
    }, 2000);
  };
  return button;
}

function renderItem(item, card) {
  const el = node("div", "");
  const bar = node("div", "", "bar");
  const title = item.file?.name || item.url || "收藏";
  const short = title.length > 70 ? title.slice(0, 68) + "…" : title;
  bar.append(node("strong", short),
    node("span", statusText[item.status] || "待核实", "state " + (item.status === "link" ? "link-only" : item.status)));
  const stats = [new Date(item.created_at * 1000).toLocaleString("zh-CN", {hour12: false})];
  if (item.file) stats.push(formatBytes(item.file.size));
  if (item.voice) stats.push("含语音");
  el.append(bar, node("small", stats.join(" · ")));
  if (item.note) el.append(node("p", item.note.slice(0, 90) + (item.note.length > 90 ? "…" : "")));
  const details = node("details", "");
  details.append(node("summary", "收件编号 " + item.id.slice(0, 8)),
    node("small", item.id, "identifier"), copyButton("复制完整编号", item.id));
  // Before upload finishes, sha256 may only be the sender's expectation.
  if (item.file && !remaining(item.file) && item.file.sha256) {
    details.append(node("small", "原片 SHA-256"), node("small", item.file.sha256, "identifier"),
      copyButton("复制校验值", item.file.sha256));
  }
  if (item.url) details.append(node("p", item.url));
  if (item.status === "link") el.append(node("small", "尚未收到原片，可沿用此编号补交。"));
  if (item.note?.length > 90) details.append(node("p", item.note));
  if (item.status === "archived") el.append(node("small", "本地归档完成，独立备份待验证。"));
  if (item.status === "failed" || (item.status === "received" && item.reason)) {
    const reason = {
      network: "归档电脑与收件服务的连接中断。", io: "请检查归档目录权限和剩余空间。",
      checksum: "文件校验失败，请保留原件并检查存储。", timeout: "归档任务多次超时，请检查归档程序。"
    }[item.reason] || "请在归档电脑上检查任务。";
    el.append(node("small", reason + (item.status === "received" ? "稍后自动重试。" : "排查后可重新处理。")));
  }
  el.append(details);
  const actions = node("div", "", "actions");
  for (const slot of ["file","voice"]) {
    const f = item[slot];
    if (!f || remaining(f)) continue;
    if (f.size > 32 * MiB) {
      details.append(node("small","文件超过 32 MB，请在归档电脑上查看。"));
      continue;
    }
    const play = node("button", (slot === "file" ? "预览" : "听语音") + " · " + formatBytes(f.size));
    play.onclick = () => preview(item,slot,card);
    actions.append(play);
  }
  if (item.status === "link" || item.status === "uploading") {
    const append = node("button", item.status === "link" ? "补交原片" : "继续上传");
    append.onclick = () => resume(item);
    actions.append(append);
  }
  if (item.status === "failed") {
    const retry = node("button", "重新处理");
    retry.onclick = async () => {
      retry.disabled = true;
      try {
        await api("/" + item.id + "/retry", {});
        await refresh();
      } catch (error) {
        retry.disabled = false;
        show("listNotice", error.message, true);
      }
    };
    actions.append(retry);
  }
  el.append(actions);
  return el;
}

function hint() {
  $("fileTitle").textContent = "选择视频或图片";
  $("fileDesc").textContent = "可拖放单个文件 · 最大 " + formatBytes(limit);
}

function setMedia(slot, file) {
  if (file && (!ext[slot].test(file.name) || !file.size || file.size > (slot === "file" ? limit : 10 * MiB))) {
    setMedia(slot, null);
    show("notice", slot === "file" ? "请检查文件格式和大小，暂不支持此文件。" : "请使用支持的语音格式，大小不超过 10 MB。", true);
    return;
  }
  media[slot] = file;
  show("notice");
  if (slot === "voice") {
    const audio = $("audio");
    if (audio.src) URL.revokeObjectURL(audio.src);
    audio.removeAttribute("src");
    if (file) audio.src = URL.createObjectURL(file);
    audio.hidden = $("removeVoice").hidden = !file;
    $("addVoice").textContent = file ? "更换语音文件" : "添加语音文件";
    return;
  }
  const preview = $("filePreview");
  if (preview.firstChild) URL.revokeObjectURL(preview.firstChild.src);
  preview.replaceChildren();
  preview.hidden = true;
  if (!file) return hint();
  $("fileTitle").textContent = file.name;
  $("fileDesc").textContent = formatBytes(file.size) + " · 点击更换";
  const isPhoto = /\.(heic|heif|jpe?g|png|webp|gif)$/i.test(file.name);
  const player = document.createElement(isPhoto ? "img" : "video");
  player.controls = true;
  player.playsInline = true;
  player.alt = "所选素材预览";
  player.onerror = () => {
    if (preview.firstChild === player) preview.hidden = true;
  };
  player.src = URL.createObjectURL(file);
  preview.append(player);
  preview.hidden = false;
}

function resume(item) {
  if (busy || recording) return;
  if ((request || media.file || media.voice || $("note").value || $("url").value)
      && !window.confirm("切换任务会清空当前表单，已发出的收件记录将保留。继续吗？")) return;
  clear();
  const attach = item.status === "link";
  request = { id: item.id, item, attach };
  $("composeTitle").textContent = attach ? "补交原片" : "继续上传";
  $("linkField").hidden = true;
  $("note").hidden = $("record").hidden = true;
  $("noteField").querySelector(".bar").hidden = true;
  $("noteField").hidden = !remaining(item.voice);
  $("choose").hidden = !attach && !remaining(item.file);
  $("reset").textContent = "取消";
  sendText.textContent = attach ? "补交原片" : "继续上传";
  const names = [item.file,item.voice].filter(remaining).map(f => f.name);
  const reset = [item.file,item.voice].some(f => remaining(f) && f.offset && f.upload_id);
  show("notice", attach ? "保留原链接和备注 · " + item.id.slice(0, 8) :
    "请重新选择原文件：" + names.join("、") + (reset ? "。未记录校验值，重选文件将从头上传。" : ""));
  $("collect").scrollIntoView({block:"center"});
}

function clear() {
  request = null;
  $("collect").reset();
  $("noteField").hidden = $("note").hidden = $("linkField").hidden = false;
  $("noteField").querySelector(".bar").hidden = false;
  $("record").hidden = !canRecord;
  $("choose").hidden = $("fields").disabled = false;
  $("progress").hidden = true;
  $("composeTitle").textContent = "新收藏";
  $("reset").textContent = "清空";
  sendText.textContent = "收进素材库";
  setMedia("file", null);
  setMedia("voice", null);
}
$("reset").onclick = clear;
$("choose").onclick = () => $("file").click();
$("addVoice").onclick = () => $("voice").click();
$("removeVoice").onclick = () => setMedia("voice", null);
for (const slot of ["file","voice"]) {
  $(slot).onchange = event => {
    if (event.target.files.length) setMedia(slot, event.target.files[0]);
    event.target.value = "";
  };
}
$("choose").ondragover = event => {
  event.preventDefault();
  $("choose").classList.add("over");
};
$("choose").ondragleave = () => $("choose").classList.remove("over");
$("choose").ondrop = event => {
  event.preventDefault();
  $("choose").classList.remove("over");
  if ($("fields").disabled) return;
  if (event.dataTransfer.files.length !== 1) return show("notice","每次请选择一个文件。",true);
  setMedia("file", event.dataTransfer.files[0]);
};

const canRecord = !!(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
$("record").hidden = !canRecord;
function lock() {
  $("send").disabled = $("reset").disabled = $("logout").disabled = busy || recording;
  $("addVoice").disabled = $("removeVoice").disabled = recording;
}
$("record").onclick = async () => {
  if (recorder?.state === "recording") return recorder.stop();
  if (recording) return;
  recording = true;
  lock();
  const button = $("record");
  const label = button.querySelector("span");
  let stream, timer, seconds = 0;
  function finish() {
    clearInterval(timer);
    stream?.getTracks().forEach(track => track.stop());
    recording = false;
    button.classList.remove("active");
    label.textContent = "录音";
    lock();
  }
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio:true });
    recorder = new MediaRecorder(stream);
    const chunks = [];
    recorder.ondataavailable = event => chunks.push(event.data);
    recorder.onstop = () => {
      const mime = recorder.mimeType || chunks[0]?.type || "audio/webm";
      const suffix = mime.includes("mp4") ? "m4a" : mime.includes("ogg") ? "ogg" : "webm";
      finish();
      setMedia("voice", new File(chunks, "memo." + suffix, {type:mime}));
    };
    recorder.start();
    button.classList.add("active");
    label.textContent = "停止录音";
    timer = setInterval(() => {
      label.textContent = "停止 · " + (++seconds) + "s";
      if (seconds >= 120 && recorder.state === "recording") recorder.stop();
    },1000);
  } catch {
    finish();
    show("notice", "暂时不能录音，可改用文字或添加语音文件。",true);
  }
};

async function sha256(bytes) {
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(hash)].map(n => n.toString(16).padStart(2, "0")).join("");
}

async function metadata(file) {
  if (!file) return null;
  const info = {name:file.name,size:file.size};
  if (!window.crypto?.subtle) throw new Error("此环境无法校验文件，请使用本机入口或 HTTPS。");
  if (file.size <= 32 * MiB) {
    info.sha256 = await sha256(await file.arrayBuffer());
  } else {
    // Bound browser memory, and verify reselected files before sending another byte.
    info.chunk_sha256 = [];
    for (let offset = 0; offset < file.size; offset += chunkSize) {
      show("notice", "正在核对文件 " + Math.floor(100 * offset / file.size) + "%");
      const bytes = await file.slice(offset, offset + chunkSize).arrayBuffer();
      info.chunk_sha256.push(await sha256(bytes));
    }
  }
  return info;
}
const remaining = part => !!part && part.offset < part.size;
async function transfer(task) {
  const path = "/" + task.id;
  let item;
  try {
    if (task.attach) item = await api(path + "/attach", task.body);
    else if (task.item) item = await api(path);
    else item = await api("", task.body);
  } catch (error) {
    if ([400, 413].includes(error.status)) task.body = null;
    throw error;
  }
  const total = (item.file?.size || 0) + (item.voice?.size || 0);
  let conflicts = 0;
  for (const slot of ["file","voice"]) {
    while (item.status === "uploading" && remaining(item[slot])) {
      const part = item[slot];
      // Legacy files had no content check. Restart once, never splice two upload generations.
      const prior = task.generations[slot] || task.item?.[slot]?.upload_id;
      if (part.upload_id && prior !== part.upload_id && (prior || part.offset)) {
        throw new Error("上传进度已变化，请刷新页面后重新选择原文件。");
      }
      const reset = part.upload_id && part.offset > 0 && !task.generations[slot];
      const offset = reset ? 0 : part.offset;
      const fraction = ((item.file?.offset || 0) + (item.voice?.offset || 0) - part.offset + offset) / total;
      $("progress").hidden = false;
      $("progress").value = fraction;
      show("notice","上传中 " + Math.floor(100 * fraction) + "% · 请保留当前页面");
      const chunk = media[slot].slice(offset, offset + chunkSize);
      try {
        const param = reset ? "&reset_from=" + part.offset : "";
        item = await api(path + "/" + slot + "?offset=" + offset + param, chunk, "PUT", part.upload_id);
        task.generations[slot] = item[slot].upload_id;
        if (item.status === "uploading" && item[slot].offset <= offset) throw new Error("上传未推进，请重试。");
      } catch (error) {
        if (error.status !== 409 || part.upload_id || ++conflicts > 2) throw error;
        item = await api(path);
      }
    }
  }
  if (item.status === "uploading") throw new Error("上传尚未完成，请继续重试。");
  return item;
}

$("collect").onsubmit = async event => {
  event.preventDefault();
  if (busy || recording) return;
  if (!token || !$("login").hidden) {
    show("authNotice","请先连接收件箱，表单内容会保留。",true);
    $("token").focus();
    return;
  }
  busy = true;
  lock();
  try {
    if (!request?.body) {
      const raw = $("url").value.trim();
      const url = raw.match(urlPattern)?.[0] || "";
      if (!request?.item && raw && !url) throw new Error("请输入包含 http 或 https 的链接。");
      if (url.length > 4096) throw new Error("链接不能超过 4096 字。");
      if (url) {
        let parsed;
        try { parsed = new URL(url); } catch { throw new Error("链接无效，请检查后重试。"); }
        if (parsed.username || parsed.password) throw new Error("请移除网址中的登录信息。");
      }
      if (!request?.item && !url && !media.file) throw new Error("请选择文件或填写分享链接。");
      if (request?.attach && !media.file) throw new Error("请先选择要补交的原片。");
      show("notice","正在核对文件…");
      $("fields").disabled = true;
      const file = await metadata(media.file);
      const voice = await metadata(media.voice);
      if (request?.item && !request.attach) {
        for (const slot of ["file","voice"]) {
          const original = request.item[slot], selected = slot === "file" ? file : voice;
          if (remaining(original) && (original.name !== selected?.name || original.size !== selected?.size ||
              (original.sha256 && original.sha256 !== selected.sha256) ||
              (original.chunk_sha256 && JSON.stringify(original.chunk_sha256) !== JSON.stringify(selected.chunk_sha256)))) {
            throw new Error("请重新选择原文件 " + original.name);
          }
        }
      }
      if (!request) request = {id:uuid()};
      request.generations = {};
      request.body = request.attach ? {file} : {id:request.id, url, note:$("note").value, file, voice};
    }
    sendText.textContent = "发送中…";
    const item = await transfer(request);
    clear();
    if (query !== item.id) lookup(false);
    report(item);
    await refresh();
  } catch (error) {
    const retry = !!request?.body;
    $("fields").disabled = retry;
    sendText.textContent = retry ? "用原编号重试" : "继续提交";
    show("notice",error.message + (retry ? " · " + request.id.slice(0,8) : ""),true);
    if (error.status === 401) auth(false);
  } finally {
    busy = false;
    lock();
  }
};
function readShare() {
  const params = new URLSearchParams(location.search);
  if (!["url", "title", "text"].some(field => params.has(field))) return;
  history.replaceState(null, "", location.pathname);
  const raw = [params.get("url"), params.get("title"), params.get("text")]
    .map(part => (part || "").trim()).filter(Boolean);
  const url = raw.join(" ").match(urlPattern)?.[0] || "";
  const parts = raw.map(part => part.replace(url,"").trim()).filter(Boolean);
  $("url").value = url;
  $("note").value = Array.from(new Set(parts)).join("\n").slice(0,2000);
  show("notice", url ? "分享内容已填入，确认后再收藏。" : "文字已填入备注，请再选择文件或填写链接。");
}
readShare();
if ("serviceWorker" in navigator && window.isSecureContext) {
  navigator.serviceWorker.register("/sw.js").catch(() => {
    // The ordinary upload and pasted-link flows do not require installation.
  });
}
auth(!!token);
if (token) refresh(true);
