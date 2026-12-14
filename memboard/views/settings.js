  function setRenderSync(root) {
    var sync = D.sync || {};
    var card = el("div", "card");
    var row = el("div", "row mt-2");
    var input = el("input", "field");
    var connectBtn = el("button", "btn btn-sm", sync.remote ? "Change target" : "Connect shared folder / Git");
    card.appendChild(el("div", "card-title", "Shared replica sync"));
    if (sync.remote) {
      card.appendChild(el("div", "mono", "Remote (" + (sync.kind || "git") + "): " + sync.remote));
      if (sync.last_sync) {
        card.appendChild(el("div", "muted mt-1", "Last sync: " + sync.last_sync));
      }
      if (isLive()) {
        var actions = el("div", "row mt-2");
        var syncBtn = el("button", "btn-primary btn-sm", "Sync now");
        var discBtn = el("button", "btn-ghost btn-sm", "Disconnect");
        syncBtn.type = "button";
        discBtn.type = "button";
        syncBtn.addEventListener("click", function () {
          apiPost("/sync", { action: "now" });
        });
        discBtn.addEventListener("click", function () {
          apiPost("/sync", { action: "disconnect" });
        });
        actions.appendChild(syncBtn);
        actions.appendChild(discBtn);
        card.appendChild(actions);
      }
    } else {
      card.appendChild(el("div", "muted", "Local-only until you connect a shared folder or Git remote."));
    }
    if (isLive()) {
      input.type = "text";
      input.placeholder = "/path/to/memboard-sync or git@host:org/memboard.git";
      connectBtn.type = "button";
      connectBtn.addEventListener("click", function () {
        if (!input.value.trim()) {
          showToast("Enter a folder path or Git remote URL.");
          return;
        }
        apiPost("/sync", { action: "connect", remote: input.value.trim() });
      });
      row.appendChild(input);
      row.appendChild(connectBtn);
      card.appendChild(row);
    }
    root.appendChild(card);
  }

  function setRender() {
    var root = document.getElementById("view-settings");
    var list = D.settings || [];
    var card = el("div", "card");
    var i;
    clear(root);
    root.appendChild(viewHead("Settings", "Memory-scoped settings travel across machines; host settings stay local."));
    setRenderSync(root);

    card.appendChild(el("div", "card-title", "Configuration (" + list.length + ")"));
    for (i = 0; i < list.length; i++) {
      (function (s) {
        var row = el("div", "setting-row");
        var left = el("div");
        var right = el("div", "row");
        left.appendChild(el("span", "setting-key", s.key));
        left.appendChild(document.createTextNode(" "));
        left.appendChild(chip(s.scope));
        left.appendChild(el("div", "setting-desc", s.description || ""));
        row.appendChild(left);

        if (s.cli_only || !isLive()) {
          right.appendChild(el("span", "mono", String(s.value === "" ? "(empty)" : s.value)));
          if (s.cli_only) {
            right.appendChild(chip("CLI only"));
          }
        } else if (s.type === "boolean") {
          var toggle = el("button", "toggle-btn" + (s.value ? " is-on" : ""), s.value ? "Yes" : "No");
          toggle.type = "button";
          toggle.addEventListener("click", function () {
            apiPost("/setting", { key: s.key, value: !s.value });
          });
          right.appendChild(toggle);
        } else {
          var inp = el("input", "field");
          inp.type = s.type === "number" ? "number" : "text";
          inp.value = String(s.value);
          var save = el("button", "btn btn-sm", "Save");
          save.type = "button";
          save.addEventListener("click", function () {
            apiPost("/setting", { key: s.key, value: inp.value });
          });
          right.appendChild(inp);
          right.appendChild(save);
        }
        row.appendChild(right);
        card.appendChild(row);
      })(list[i]);
    }
    root.appendChild(card);
  }

  STATE.renderers.settings = setRender;
