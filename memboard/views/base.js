  var D = JSON.parse(document.getElementById("data").textContent || "{}");
  var STATE = {
    view: "home",
    page: null,
    editPage: null,
    rulesTab: "agents",
    actTab: "history",
    paletteOpen: false,
    renderers: {}
  };

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) {
      node.className = cls;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function svgEl(tag, attrs) {
    var node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    var k;
    if (attrs) {
      for (k in attrs) {
        if (Object.prototype.hasOwnProperty.call(attrs, k)) {
          node.setAttribute(k, String(attrs[k]));
        }
      }
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
    return node;
  }

  function chip(text, cls) {
    return el("span", "chip" + (cls ? " " + cls : ""), text);
  }

  function fmtBytes(bytes) {
    var n = Number(bytes) || 0;
    if (n < 1024) {
      return n + " B";
    }
    return (n / 1024).toFixed(1) + " KB";
  }

  function viewHead(title, sub, rightNode) {
    var box = el("div", "view-head");
    var left = el("div");
    left.appendChild(el("h1", "view-title", title));
    if (sub) {
      left.appendChild(el("p", "view-sub", sub));
    }
    box.appendChild(left);
    if (rightNode) {
      box.appendChild(rightNode);
    }
    return box;
  }

  function pageByName(name) {
    var list = D.pages || [];
    var i;
    for (i = 0; i < list.length; i++) {
      if (list[i].name === name) {
        return list[i];
      }
    }
    return null;
  }

  function isLive() {
    return Boolean(D.live && D.live.token);
  }

  var _toastTimer = null;

  function showToast(message) {
    var node = document.getElementById("toast");
    if (!node) {
      return;
    }
    node.textContent = message;
    node.classList.remove("is-hidden");
    if (_toastTimer) {
      clearTimeout(_toastTimer);
    }
    _toastTimer = setTimeout(function () {
      node.classList.add("is-hidden");
    }, 3600);
  }

  function copyText(text, label) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        showToast(label || "Copied to clipboard.");
      }, function () {
        showToast("Clipboard unavailable here.");
      });
      return;
    }
    showToast("Copy unavailable in this browser.");
  }

  function apiGet(url, cb) {
    var xhr = new XMLHttpRequest();
    xhr.open("GET", url, true);
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) {
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          cb(null, JSON.parse(xhr.responseText));
        } catch (err) {
          cb(err, null);
        }
      } else {
        cb(new Error("Request failed (" + xhr.status + ")"), null);
      }
    };
    xhr.send();
  }

  function apiPost(url, payload, cb) {
    if (!isLive()) {
      showToast("Static view: run `memboard open` to edit live.");
      if (cb) {
        cb(false, null);
      }
      return;
    }
    var xhr = new XMLHttpRequest();
    xhr.open("POST", url, true);
    xhr.setRequestHeader("Content-Type", "application/json");
    xhr.setRequestHeader("X-Memboard-Token", D.live.token);
    xhr.onreadystatechange = function () {
      var res;
      if (xhr.readyState !== 4) {
        return;
      }
      try {
        res = JSON.parse(xhr.responseText);
      } catch (err) {
        showToast("Server returned an invalid response.");
        if (cb) {
          cb(false, null);
        }
        return;
      }
      if (res && res.data) {
        D = res.data;
        syncShell();
      }
      if (res && res.message) {
        showToast(res.message);
      }
      renderActiveView();
      if (cb) {
        cb(Boolean(res && res.ok), res);
      }
    };
    xhr.send(JSON.stringify(payload || {}));
  }

  function renderBadges() {
    var pending = 0;
    var i;
    var props = D.proposals || [];
    var healthCount = 0;
    var pagesBadge = document.getElementById("badge-pages");
    var propBadge = document.getElementById("badge-proposals");
    var healthBadge = document.getElementById("badge-health");
    for (i = 0; i < props.length; i++) {
      if (props[i].status === "pending") {
        pending++;
      }
    }
    if (D.health) {
      healthCount += (D.health.broken_links || []).length;
      healthCount += (D.health.unindexed || []).length;
      healthCount += (D.health.missing_pages || []).length;
      healthCount += (D.health.headers || []).length;
      healthCount += (D.health.secrets || []).length;
    }
    if (pagesBadge) {
      pagesBadge.textContent = String((D.pages || []).length);
      pagesBadge.classList.toggle("is-hidden", !(D.pages || []).length);
    }
    if (propBadge) {
      propBadge.textContent = String(pending);
      propBadge.classList.toggle("is-hidden", pending === 0);
    }
    if (healthBadge) {
      healthBadge.textContent = String(healthCount);
      healthBadge.classList.toggle("is-hidden", healthCount === 0);
    }
  }

  function syncShell() {
    var liveDot = document.getElementById("live-dot");
    var liveLabel = document.getElementById("live-label");
    var btnCollect = document.getElementById("btn-collect");
    var btnSync = document.getElementById("btn-sync");
    var manual = (D.manual_edits || []).length;
    var hasRemote = Boolean(D.sync && D.sync.remote);
    if (liveDot) {
      liveDot.classList.toggle("is-live", isLive());
    }
    if (liveLabel) {
      liveLabel.textContent = isLive() ? "Live session" : "Static HTML";
    }
    if (btnCollect) {
      btnCollect.classList.toggle("is-hidden", !isLive() || manual === 0);
      btnCollect.textContent = "Collect edits (" + manual + ")";
    }
    if (btnSync) {
      btnSync.classList.toggle("is-hidden", !isLive() || !hasRemote);
    }
    renderBadges();
  }

  function renderActiveView() {
    var fn = STATE.renderers[STATE.view];
    if (typeof fn === "function") {
      fn();
    }
  }

  function switchView(name) {
    var btns = document.querySelectorAll(".rail-btn[data-view]");
    var views = document.querySelectorAll(".view");
    var i;
    STATE.view = name;
    for (i = 0; i < btns.length; i++) {
      btns[i].classList.toggle("is-active", btns[i].getAttribute("data-view") === name);
    }
    for (i = 0; i < views.length; i++) {
      views[i].classList.toggle("is-active", views[i].id === "view-" + name);
    }
    renderActiveView();
  }

  function openPage(name) {
    STATE.page = name;
    STATE.editPage = null;
    switchView("pages");
  }
