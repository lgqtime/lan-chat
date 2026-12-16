/* 局域网聊天 · 前端逻辑（原生 JavaScript，无第三方依赖） */
(function () {
  "use strict";

  var NICKNAME_KEY = "lanchat.nickname";
  var HISTORY_LIMIT = 200;
  // 0 表示不限制单文件大小（与服务端 /api/config 的 maxFileSize 语义一致）
  var DEFAULT_MAX_FILE_SIZE = 0;
  var MAX_MESSAGE_LENGTH = 2000;

  var ICONS = {
    file:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>' +
      '<path d="M14 2v6h6"/>' +
      "</svg>",
    download:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M12 3v12"/>' +
      '<path d="m7 10 5 5 5-5"/>' +
      '<path d="M5 21h14"/>' +
      "</svg>"
  };

  var state = {
    nickname: "",
    messages: [],
    ids: new Set(),
    lastId: 0,
    hasMore: false,
    initialLoaded: false,
    loadingInitial: false,
    loadingOlder: false,
    online: 0,
    maxFileSize: DEFAULT_MAX_FILE_SIZE,
    maxTextLength: MAX_MESSAGE_LENGTH,
    maxNicknameLength: 24,
    es: null,
    started: false,
    sending: false,
    syncing: false,
    syncingTimer: null,
    uploadQueue: [],
    uploading: false,
    uploadSeq: 0,
    switching: false,
    dragDepth: 0
  };

  var els = {};

  function $(id) {
    return document.getElementById(id);
  }

  function isCoarsePointer() {
    try {
      return window.matchMedia("(pointer: coarse)").matches;
    } catch (err) {
      return false;
    }
  }

  // ---------- 本地昵称 ----------

  function readStoredNickname() {
    try {
      return (window.localStorage.getItem(NICKNAME_KEY) || "").trim();
    } catch (err) {
      return "";
    }
  }

  function storeNickname(name) {
    try {
      window.localStorage.setItem(NICKNAME_KEY, name);
    } catch (err) {
      /* 浏览器禁用 localStorage 时仍然可以在本次会话中使用昵称 */
    }
  }

  function validateNickname(raw) {
    var name = String(raw == null ? "" : raw).trim();
    if (!name) {
      return { error: "请输入昵称" };
    }
    if (Array.from(name).length > state.maxNicknameLength) {
      return { error: "昵称不能超过 " + state.maxNicknameLength + " 个字符" };
    }
    if (/[\u0000-\u001f\u007f]/.test(name)) {
      return { error: "昵称包含不可用的字符" };
    }
    return { name: name };
  }

  // ---------- 格式化 ----------

  function pad2(n) {
    return n < 10 ? "0" + n : String(n);
  }

  function safeDate(ts) {
    var d = new Date(ts);
    return isNaN(d.getTime()) ? null : d;
  }

  function formatTime(ts) {
    var d = safeDate(ts);
    if (!d) {
      return "";
    }
    var now = new Date();
    var hm = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    if (d.toDateString() === now.toDateString()) {
      return hm;
    }
    if (d.getFullYear() === now.getFullYear()) {
      return d.getMonth() + 1 + "月" + d.getDate() + "日 " + hm;
    }
    return d.getFullYear() + "年" + (d.getMonth() + 1) + "月" + d.getDate() + "日 " + hm;
  }

  function formatSize(bytes) {
    var value = Number(bytes);
    if (!isFinite(value) || value < 0) {
      value = 0;
    }
    var units = ["B", "KB", "MB", "GB"];
    var unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit += 1;
    }
    if (unit === 0) {
      return Math.round(value) + " B";
    }
    var text = value >= 100 ? value.toFixed(0) : value.toFixed(1);
    return text.replace(/\.0$/, "") + " " + units[unit];
  }

  // ---------- 轻提示 ----------

  function toast(message, kind) {
    if (!els.toastRegion) {
      return;
    }
    var el = document.createElement("div");
    el.className = "toast" + (kind === "error" ? " toast--error" : kind === "success" ? " toast--success" : "");
    el.textContent = String(message);
    els.toastRegion.appendChild(el);
    while (els.toastRegion.children.length > 3) {
      els.toastRegion.removeChild(els.toastRegion.firstElementChild);
    }
    var life = kind === "error" ? 4800 : 2800;
    window.setTimeout(function () {
      el.classList.add("toast--leaving");
      window.setTimeout(function () {
        if (el.parentNode) {
          el.parentNode.removeChild(el);
        }
      }, 220);
    }, life);
  }

  // ---------- 顶栏状态 ----------

  function setOnline(count) {
    var n = Number(count);
    if (!isFinite(n) || n < 0) {
      return;
    }
    state.online = n;
    els.onlineCount.textContent = String(n);
  }

  function setConnStatus(status) {
    var labels = {
      online: "实时连接",
      connecting: "连接中…",
      reconnecting: "重连中…"
    };
    els.connStatus.className = "conn conn--" + status;
    els.connText.textContent = labels[status] || labels.connecting;
  }

  function setHistoryStatus(mode) {
    var spinner = els.historyStatus.querySelector(".spinner");
    if (mode === "loading") {
      els.historyStatus.hidden = false;
      els.historyStatus.classList.remove("history-status--error");
      if (spinner) {
        spinner.hidden = false;
      }
      els.historyRetry.hidden = true;
      els.historyStatusText.textContent = "正在加载历史消息…";
    } else if (mode === "error") {
      els.historyStatus.hidden = false;
      els.historyStatus.classList.add("history-status--error");
      if (spinner) {
        spinner.hidden = true;
      }
      els.historyRetry.hidden = false;
      els.historyStatusText.textContent = "加载消息失败，请确认服务正在运行";
    } else {
      els.historyStatus.hidden = true;
    }
  }

  // ---------- 消息渲染 ----------

  function isNearBottom() {
    var el = els.messages;
    return el.scrollHeight - el.scrollTop - el.clientHeight < 140;
  }

  function scrollToBottom(smooth) {
    var el = els.messages;
    try {
      el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    } catch (err) {
      el.scrollTop = el.scrollHeight;
    }
  }

  function updateEmptyState() {
    els.emptyState.hidden = !(state.initialLoaded && state.messages.length === 0);
  }

  function updateLoadMore() {
    var show = state.initialLoaded && state.hasMore && state.messages.length > 0;
    els.loadMore.hidden = !show;
    els.loadMore.disabled = state.loadingOlder;
    els.loadMore.textContent = state.loadingOlder ? "加载中…" : "加载更早的消息";
  }

  function insertIntoState(message) {
    if (state.ids.has(message.id)) {
      return false;
    }
    state.ids.add(message.id);
    var lo = 0;
    var hi = state.messages.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (state.messages[mid].id < message.id) {
        lo = mid + 1;
      } else {
        hi = mid;
      }
    }
    state.messages.splice(lo, 0, message);
    if (message.id > state.lastId) {
      state.lastId = message.id;
    }
    return true;
  }

  function renderMessage(message) {
    var own = message.nickname === state.nickname;
    var article = document.createElement("article");
    article.className = "message" + (own ? " message--own" : "");
    article.dataset.id = String(message.id);

    var meta = document.createElement("div");
    meta.className = "message-meta";

    var author = document.createElement("span");
    author.className = "message-author";
    author.textContent = message.nickname || "匿名";
    author.title = message.nickname || "匿名";

    var date = safeDate(message.ts);
    var time = document.createElement("time");
    time.className = "message-time";
    time.textContent = formatTime(message.ts);
    if (date) {
      time.dateTime = date.toISOString();
      try {
        time.title = date.toLocaleString("zh-CN", { hour12: false });
      } catch (err) {
        time.title = "";
      }
    }

    meta.appendChild(author);
    meta.appendChild(time);
    article.appendChild(meta);

    if (message.type === "file" && message.file) {
      article.appendChild(renderFileCard(message.file));
    } else {
      var bubble = document.createElement("div");
      bubble.className = "bubble";
      bubble.textContent = typeof message.text === "string" ? message.text : "";
      article.appendChild(bubble);
    }
    return article;
  }

  function renderFileCard(file) {
    var link = document.createElement("a");
    link.className = "file-card";
    link.href = "/api/files/" + encodeURIComponent(String(file.id || ""));
    link.download = String(file.name || "download");
    link.title = "点击下载 " + (file.name || "文件");
    link.rel = "noopener";

    var icon = document.createElement("span");
    icon.className = "file-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.innerHTML = ICONS.file;

    var info = document.createElement("span");
    info.className = "file-info";
    var name = document.createElement("span");
    name.className = "file-name";
    name.textContent = String(file.name || "未命名文件");
    var sub = document.createElement("span");
    sub.className = "file-sub";
    sub.textContent = formatSize(file.size) + " · 点击下载";
    info.appendChild(name);
    info.appendChild(sub);

    var download = document.createElement("span");
    download.className = "file-download";
    download.setAttribute("aria-hidden", "true");
    download.innerHTML = ICONS.download;

    link.appendChild(icon);
    link.appendChild(info);
    link.appendChild(download);
    return link;
  }

  /**
   * 把一条消息插入页面（按 id 排序、自动去重）。
   * options.forceScroll: 无论用户是否在底部都滚到底部
   * options.autoScroll: false 时完全不自动滚动（初始批量加载、加载更早消息用）
   * options.smooth: 默认 true；批量加载时传 false
   */
  function addMessage(message, options) {
    options = options || {};
    if (!message || typeof message.id !== "number" || !isFinite(message.id)) {
      return false;
    }
    if (state.ids.has(message.id)) {
      return false;
    }
    var nearBottom = isNearBottom();
    if (!insertIntoState(message)) {
      return false;
    }

    var node = renderMessage(message);
    var list = els.messageList;
    var before = null;
    for (var i = 0; i < list.children.length; i += 1) {
      var child = list.children[i];
      if (Number(child.dataset.id) > message.id) {
        before = child;
        break;
      }
    }
    list.insertBefore(node, before);
    updateEmptyState();

    if (options.forceScroll) {
      scrollToBottom(options.smooth !== false);
    } else if (options.autoScroll !== false && nearBottom) {
      scrollToBottom(options.smooth !== false);
    }
    return true;
  }

  // ---------- 历史消息 ----------

  async function loadInitial() {
    if (state.loadingInitial) {
      return;
    }
    state.loadingInitial = true;
    setHistoryStatus("loading");
    updateLoadMore();
    try {
      var res = await fetch("/api/messages?limit=" + HISTORY_LIMIT, { cache: "no-store" });
      if (!res.ok) {
        throw new Error("HTTP " + res.status);
      }
      var data = await res.json();
      if (!data || !Array.isArray(data.messages)) {
        throw new Error("bad payload");
      }
      for (var i = 0; i < data.messages.length; i += 1) {
        addMessage(data.messages[i], { autoScroll: false, smooth: false });
      }
      state.hasMore = Boolean(data.hasMore);
      if (typeof data.online === "number") {
        setOnline(data.online);
      }
      state.initialLoaded = true;
      setHistoryStatus("done");
      updateEmptyState();
      updateLoadMore();
      scrollToBottom(false);
    } catch (err) {
      setHistoryStatus("error");
      updateEmptyState();
    } finally {
      state.loadingInitial = false;
      updateLoadMore();
    }
  }

  async function loadOlder() {
    if (state.loadingOlder || !state.hasMore || state.messages.length === 0) {
      return;
    }
    state.loadingOlder = true;
    updateLoadMore();
    var oldestId = state.messages[0].id;
    var prevHeight = els.messages.scrollHeight;
    var prevTop = els.messages.scrollTop;
    try {
      var res = await fetch(
        "/api/messages?limit=" + HISTORY_LIMIT + "&before=" + encodeURIComponent(String(oldestId)),
        { cache: "no-store" }
      );
      if (!res.ok) {
        throw new Error("HTTP " + res.status);
      }
      var data = await res.json();
      if (!data || !Array.isArray(data.messages)) {
        throw new Error("bad payload");
      }
      for (var i = 0; i < data.messages.length; i += 1) {
        addMessage(data.messages[i], { autoScroll: false, smooth: false });
      }
      state.hasMore = Boolean(data.hasMore);
      if (typeof data.online === "number") {
        setOnline(data.online);
      }
      var delta = els.messages.scrollHeight - prevHeight;
      var targetTop = prevTop + (delta > 0 ? delta : 0);
      window.requestAnimationFrame(function () {
        els.messages.scrollTop = targetTop;
      });
    } catch (err) {
      toast("加载更早的消息失败，请稍后重试", "error");
    } finally {
      state.loadingOlder = false;
      updateLoadMore();
    }
  }

  // ---------- 实时连接 ----------

  function syncSince() {
    if (state.syncing) {
      return;
    }
    state.syncing = true;
    (async function () {
      try {
        for (var round = 0; round < 20; round += 1) {
          var res = await fetch("/api/messages?after=" + encodeURIComponent(String(state.lastId)), {
            cache: "no-store"
          });
          if (!res.ok) {
            throw new Error("HTTP " + res.status);
          }
          var data = await res.json();
          var list = data && Array.isArray(data.messages) ? data.messages : [];
          for (var i = 0; i < list.length; i += 1) {
            addMessage(list[i]);
          }
          if (typeof data.online === "number") {
            setOnline(data.online);
          }
          if (list.length === 0) {
            break;
          }
        }
      } catch (err) {
        /* 连接恢复时 onopen 会再次触发同步 */
      } finally {
        state.syncing = false;
      }
    })();
  }

  function connectSSE() {
    if (typeof window.EventSource !== "function") {
      setConnStatus("reconnecting");
      loadInitial();
      return;
    }
    if (state.es) {
      try {
        state.es.close();
      } catch (err) {
        /* 忽略 */
      }
    }
    setConnStatus("connecting");
    var es = new EventSource("/api/events");
    state.es = es;

    es.onopen = function () {
      setConnStatus("online");
      if (!state.initialLoaded) {
        if (!state.loadingInitial) {
          loadInitial();
        }
      } else {
        syncSince();
      }
    };

    es.onmessage = function (event) {
      var data;
      try {
        data = JSON.parse(event.data);
      } catch (err) {
        return;
      }
      if (!data || typeof data !== "object") {
        return;
      }
      if (data.type === "message" && data.message) {
        addMessage(data.message);
      } else if (data.type === "online" && typeof data.online === "number") {
        setOnline(data.online);
      }
    };

    es.onerror = function () {
      setConnStatus("reconnecting");
    };
  }

  function startChatSession() {
    if (state.started) {
      return;
    }
    state.started = true;
    connectSSE();
    // 极端情况下 SSE 被中间设备拦截，仍让用户能看到历史消息；SSE 恢复后会自动补齐。
    window.setTimeout(function () {
      if (!state.initialLoaded && !state.loadingInitial) {
        loadInitial();
      }
    }, 2500);
  }

  // ---------- 昵称弹层 ----------

  function openGate(isSwitch) {
    state.switching = Boolean(isSwitch);
    els.gateError.hidden = true;
    els.gateError.textContent = "";
    els.gateCancel.hidden = !isSwitch;
    els.nicknameInput.value = state.nickname || readStoredNickname() || "";
    els.gate.hidden = false;
    window.setTimeout(function () {
      try {
        els.nicknameInput.focus();
        els.nicknameInput.select();
      } catch (err) {
        /* 忽略 */
      }
    }, 30);
  }

  function closeGate() {
    els.gate.hidden = true;
  }

  function showGateError(text) {
    els.gateError.textContent = text;
    els.gateError.hidden = false;
  }

  function handleGateSubmit(event) {
    event.preventDefault();
    var result = validateNickname(els.nicknameInput.value);
    if (result.error) {
      showGateError(result.error);
      els.nicknameInput.focus();
      return;
    }
    var wasSwitch = state.switching;
    state.nickname = result.name;
    storeNickname(result.name);
    els.nicknameDisplay.textContent = result.name;
    els.nicknameDisplay.title = "当前昵称：" + result.name;
    closeGate();
    if (!state.started) {
      startChatSession();
    } else if (wasSwitch) {
      toast("昵称已切换为「" + result.name + "」", "success");
    }
    els.nicknameBtn.title = "切换昵称（当前：" + result.name + "）";
    if (!isCoarsePointer()) {
      window.setTimeout(function () {
        try {
          els.messageInput.focus();
        } catch (err) {
          /* 忽略 */
        }
      }, 30);
    }
  }

  // ---------- 发送文字 ----------

  function autoResizeInput() {
    var el = els.messageInput;
    el.style.height = "auto";
    var next = Math.min(el.scrollHeight, 140);
    el.style.height = Math.max(next, 40) + "px";
    el.style.overflowY = el.scrollHeight > 140 ? "auto" : "hidden";
  }

  async function sendMessage() {
    if (state.sending || !state.nickname) {
      return;
    }
    var original = els.messageInput.value;
    var text = original.replace(/\r\n/g, "\n").trim();
    if (!text) {
      return;
    }
    if (Array.from(text).length > state.maxTextLength) {
      toast("消息不能超过 " + state.maxTextLength + " 个字符", "error");
      return;
    }
    state.sending = true;
    els.sendBtn.disabled = true;
    try {
      var res = await fetch("/api/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nickname: state.nickname, text: text })
      });
      var data = null;
      try {
        data = await res.json();
      } catch (err) {
        data = null;
      }
      if (!res.ok) {
        throw new Error((data && data.error) || "发送失败（HTTP " + res.status + "）");
      }
      if (!data || !data.message) {
        throw new Error("服务器返回数据异常");
      }
      if (els.messageInput.value === original) {
        els.messageInput.value = "";
        autoResizeInput();
      }
      addMessage(data.message, { forceScroll: true, smooth: true });
    } catch (err) {
      toast(err && err.message ? err.message : "发送失败，请稍后重试", "error");
    } finally {
      state.sending = false;
      els.sendBtn.disabled = false;
      if (!isCoarsePointer()) {
        try {
          els.messageInput.focus();
        } catch (err) {
          /* 忽略 */
        }
      }
    }
  }

  // ---------- 文件上传 ----------

  function createUploadItem(file) {
    state.uploadSeq += 1;
    var item = document.createElement("div");
    item.className = "upload-item";
    item.dataset.uploadId = String(state.uploadSeq);

    var row = document.createElement("div");
    row.className = "upload-row";
    var name = document.createElement("span");
    name.className = "upload-name";
    name.textContent = file.name;
    name.title = file.name;
    var percent = document.createElement("span");
    percent.className = "upload-percent";
    percent.textContent = "0%";
    row.appendChild(name);
    row.appendChild(percent);

    var progress = document.createElement("progress");
    progress.max = 100;
    progress.value = 0;

    var status = document.createElement("span");
    status.className = "upload-status";
    status.textContent = "准备上传…";

    item.appendChild(row);
    item.appendChild(progress);
    item.appendChild(status);
    els.uploadPanel.appendChild(item);
    els.uploadPanel.hidden = false;

    return {
      el: item,
      percentEl: percent,
      progressEl: progress,
      statusEl: status,
      file: file,
      removed: false,
      timer: null
    };
  }

  function updateUploadItem(item, percent, text) {
    if (typeof percent === "number" && isFinite(percent)) {
      var clamped = Math.max(0, Math.min(100, Math.round(percent)));
      item.progressEl.value = clamped;
      item.percentEl.textContent = clamped + "%";
    }
    if (typeof text === "string") {
      item.statusEl.textContent = text;
    }
  }

  function removeUploadItem(item) {
    if (item.removed) {
      return;
    }
    item.removed = true;
    if (item.timer) {
      window.clearTimeout(item.timer);
      item.timer = null;
    }
    if (item.el.parentNode) {
      item.el.parentNode.removeChild(item.el);
    }
    if (els.uploadPanel.children.length === 0) {
      els.uploadPanel.hidden = true;
    }
  }

  function finishUploadItem(item) {
    item.el.classList.remove("upload-item--error");
    item.el.classList.add("upload-item--done");
    updateUploadItem(item, 100, "已发送");
    item.timer = window.setTimeout(function () {
      removeUploadItem(item);
    }, 2600);
  }

  function failUploadItem(item, message) {
    item.el.classList.add("upload-item--error");
    item.percentEl.textContent = "失败";
    item.statusEl.textContent = "上传失败：" + message;
    item.title = message;
    item.timer = window.setTimeout(function () {
      removeUploadItem(item);
    }, 9000);
    toast("「" + item.file.name + "」上传失败：" + message, "error");
  }

  function uploadOne(file) {
    return new Promise(function (resolve) {
      var item = createUploadItem(file);
      var xhr = new XMLHttpRequest();
      var settled = false;

      function done() {
        if (!settled) {
          settled = true;
          resolve();
        }
      }

      xhr.open("POST", "/api/upload", true);
      xhr.upload.onprogress = function (event) {
        if (event.lengthComputable && event.total > 0) {
          updateUploadItem(item, (event.loaded / event.total) * 100, "上传中…");
        } else {
          updateUploadItem(item, null, "上传中…");
        }
      };
      xhr.onload = function () {
        var data = null;
        try {
          data = JSON.parse(xhr.responseText);
        } catch (err) {
          data = null;
        }
        if (xhr.status >= 200 && xhr.status < 300 && data && data.message) {
          finishUploadItem(item);
          addMessage(data.message, { forceScroll: true, smooth: true });
        } else {
          var message = (data && data.error) || "上传失败（HTTP " + xhr.status + "）";
          failUploadItem(item, message);
        }
        done();
      };
      xhr.onerror = function () {
        failUploadItem(
          item,
          state.maxFileSize > 0
            ? "网络错误，或文件超过大小限制"
            : "网络错误，请检查服务是否正常运行，或磁盘空间是否足够"
        );
        done();
      };
      xhr.onabort = function () {
        failUploadItem(item, "上传已取消");
        done();
      };
      xhr.ontimeout = function () {
        failUploadItem(item, "上传超时，请重试");
        done();
      };

      var form = new FormData();
      form.append("nickname", state.nickname);
      form.append("file", file, file.name);
      try {
        xhr.send(form);
      } catch (err) {
        failUploadItem(item, "无法发送文件，请重试");
        done();
      }
    });
  }

  async function processUploadQueue() {
    if (state.uploading) {
      return;
    }
    state.uploading = true;
    try {
      while (state.uploadQueue.length > 0) {
        var file = state.uploadQueue.shift();
        await uploadOne(file);
      }
    } finally {
      state.uploading = false;
    }
  }

  function enqueueFiles(fileList) {
    if (!state.nickname) {
      return;
    }
    var files = [];
    try {
      files = Array.prototype.slice.call(fileList || []);
    } catch (err) {
      files = [];
    }
    if (files.length === 0) {
      return;
    }
    var accepted = 0;
    for (var i = 0; i < files.length; i += 1) {
      var file = files[i];
      if (!file || typeof file.name !== "string" || !file.name) {
        continue;
      }
      if (state.maxFileSize > 0 && file.size > state.maxFileSize) {
        toast(
          "「" + file.name + "」超过单文件上限 " + formatSize(state.maxFileSize) + "，未上传",
          "error"
        );
        continue;
      }
      state.uploadQueue.push(file);
      accepted += 1;
    }
    if (accepted > 0) {
      processUploadQueue();
    }
  }

  // ---------- 拖拽上传 ----------

  function isFileDrag(event) {
    var dt = event.dataTransfer;
    if (!dt || !dt.types) {
      return false;
    }
    for (var i = 0; i < dt.types.length; i += 1) {
      if (String(dt.types[i]).toLowerCase() === "files") {
        return true;
      }
    }
    return false;
  }

  function dragAllowed() {
    return Boolean(state.nickname) && els.gate.hidden;
  }

  function hideDropOverlay() {
    state.dragDepth = 0;
    els.dropOverlay.hidden = true;
  }

  // ---------- 配置 ----------

  function applyFileLimitHint() {
    var limited = state.maxFileSize > 0;
    var limitText = limited ? formatSize(state.maxFileSize) : "";
    if (els.fileLimitHint) {
      els.fileLimitHint.textContent = limited
        ? "文件格式不限 · 单个文件最大 " + limitText
        : "文件格式不限 · 单个文件大小不限";
    }
    if (els.attachBtn) {
      var label = limited
        ? "选择文件上传（任意格式，单个文件最大 " + limitText + "）"
        : "选择文件上传（任意格式，大小不限）";
      els.attachBtn.title = label;
      els.attachBtn.setAttribute("aria-label", label);
    }
  }

  async function loadConfig() {
    try {
      var res = await fetch("/api/config", { cache: "no-store" });
      if (!res.ok) {
        return;
      }
      var data = await res.json();
      // maxFileSize 为 0 表示不限制；大于 0 时为上限（字节）
      if (data && isFinite(Number(data.maxFileSize)) && Number(data.maxFileSize) >= 0) {
        state.maxFileSize = Number(data.maxFileSize);
      }
      if (data && isFinite(Number(data.maxTextLength)) && Number(data.maxTextLength) > 0) {
        state.maxTextLength = Number(data.maxTextLength);
      }
      if (data && isFinite(Number(data.maxNicknameLength)) && Number(data.maxNicknameLength) > 0) {
        state.maxNicknameLength = Number(data.maxNicknameLength);
      }
      applyFileLimitHint();
    } catch (err) {
      /* 保留默认配置（不限制大小），提示文字保持初始值 */
    }
  }

  // ---------- 初始化 ----------

  function cacheElements() {
    els.connStatus = $("conn-status");
    els.connText = $("conn-text");
    els.onlineCount = $("online-count");
    els.nicknameBtn = $("nickname-btn");
    els.nicknameDisplay = $("nickname-display");
    els.messages = $("messages");
    els.historyStatus = $("history-status");
    els.historyStatusText = $("history-status-text");
    els.historyRetry = $("history-retry");
    els.loadMore = $("load-more");
    els.emptyState = $("empty-state");
    els.messageList = $("message-list");
    els.dropOverlay = $("drop-overlay");
    els.uploadPanel = $("upload-panel");
    els.fileInput = $("file-input");
    els.attachBtn = $("attach-btn");
    els.fileLimitHint = $("file-limit-hint");
    els.messageInput = $("message-input");
    els.sendBtn = $("send-btn");
    els.gate = $("gate");
    els.gateForm = $("gate-form");
    els.gateTitle = $("gate-title");
    els.nicknameInput = $("nickname-input");
    els.gateError = $("gate-error");
    els.gateCancel = $("gate-cancel");
    els.toastRegion = $("toast-region");
  }

  function bindEvents() {
    els.gateForm.addEventListener("submit", handleGateSubmit);
    els.gateCancel.addEventListener("click", function () {
      if (state.switching) {
        closeGate();
      }
    });
    els.gate.addEventListener("click", function (event) {
      if (state.switching && event.target === els.gate) {
        closeGate();
      }
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && !els.gate.hidden && state.switching) {
        closeGate();
      }
    });

    els.nicknameBtn.addEventListener("click", function () {
      openGate(true);
    });
    els.nicknameInput.addEventListener("input", function () {
      els.gateError.hidden = true;
    });

    els.sendBtn.addEventListener("click", sendMessage);
    els.messageInput.addEventListener("input", autoResizeInput);
    els.messageInput.addEventListener("keydown", function (event) {
      if (
        event.key === "Enter" &&
        !event.shiftKey &&
        !event.isComposing &&
        event.keyCode !== 229 &&
        !isCoarsePointer()
      ) {
        event.preventDefault();
        sendMessage();
      }
    });

    els.attachBtn.addEventListener("click", function () {
      if (!state.nickname) {
        return;
      }
      els.fileInput.click();
    });
    els.fileInput.addEventListener("change", function () {
      enqueueFiles(els.fileInput.files);
      els.fileInput.value = "";
    });

    els.loadMore.addEventListener("click", loadOlder);
    els.historyRetry.addEventListener("click", function () {
      loadInitial();
    });

    document.addEventListener("dragenter", function (event) {
      if (!isFileDrag(event)) {
        return;
      }
      event.preventDefault();
      if (!dragAllowed()) {
        return;
      }
      state.dragDepth += 1;
      els.dropOverlay.hidden = false;
    });
    document.addEventListener("dragover", function (event) {
      if (!isFileDrag(event)) {
        return;
      }
      event.preventDefault();
      if (!dragAllowed()) {
        return;
      }
      if (event.dataTransfer) {
        event.dataTransfer.dropEffect = "copy";
      }
      els.dropOverlay.hidden = false;
    });
    document.addEventListener("dragleave", function (event) {
      if (!isFileDrag(event) || !dragAllowed()) {
        return;
      }
      state.dragDepth = Math.max(0, state.dragDepth - 1);
      if (state.dragDepth === 0) {
        els.dropOverlay.hidden = true;
      }
    });
    document.addEventListener("drop", function (event) {
      if (!isFileDrag(event)) {
        return;
      }
      event.preventDefault();
      hideDropOverlay();
      if (!dragAllowed()) {
        return;
      }
      if (event.dataTransfer && event.dataTransfer.files) {
        enqueueFiles(event.dataTransfer.files);
      }
    });
    window.addEventListener("blur", hideDropOverlay);
  }

  function init() {
    cacheElements();
    applyFileLimitHint();
    bindEvents();
    loadConfig();
    if (isCoarsePointer()) {
      els.messageInput.placeholder = "输入消息…";
    }

    var stored = readStoredNickname();
    var checked = validateNickname(stored);
    if (!checked.error) {
      state.nickname = checked.name;
      els.nicknameDisplay.textContent = checked.name;
      els.nicknameDisplay.title = "当前昵称：" + checked.name;
      els.nicknameBtn.title = "切换昵称（当前：" + checked.name + "）";
      closeGate();
      startChatSession();
    } else {
      openGate(false);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
