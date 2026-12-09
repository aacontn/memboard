  function conRenderExtensions(root) {
    var ext = D.extensions || {};
    var items = ext.items || [];
    var card = el("div", "conn-group");
    var i;
    card.appendChild(el("h2", "sec-heading", "Agent extensions, MCP servers & skills (" + items.length + ")"));
    if (!items.length) {
      card.appendChild(el("div", "empty-box", "No MCP servers, plugins, or skills found in agent configs."));
      root.appendChild(card);
      return;
    }
    for (i = 0; i < items.length; i++) {
      (function (item) {
        var box = el("div", "conn-card");
        var head = el("div", "conn-head");
        var info = el("div");
        info.appendChild(el("strong", "", item.title || item.name));
        info.appendChild(document.createTextNode(" "));
        info.appendChild(chip(item.agent));
        info.appendChild(document.createTextNode(" "));
        info.appendChild(chip(item.kind));
        if (item.scope === "project" && item.project) {
          info.appendChild(document.createTextNode(" "));
          info.appendChild(chip("project"));
        }
        head.appendChild(info);

        var btn = el("button", "toggle-btn" + (item.enabled ? " is-on" : ""), item.enabled ? "Enabled" : "Disabled");
        btn.type = "button";
        btn.disabled = !isLive() || !item.toggleable;
        if (item.why_not) {
          btn.title = item.why_not;
        }
        btn.addEventListener("click", function () {
          apiPost("/extension", { id: item.id, enable: !item.enabled });
        });
        head.appendChild(btn);
        box.appendChild(head);

        if (item.description) {
          box.appendChild(el("p", "muted mt-1", item.description));
        }
        if (item.detail || (item.env_vars && item.env_vars.length)) {
          var row = el("div", "row mt-1");
          if (item.detail) {
            row.appendChild(el("span", "mono muted", item.detail));
          }
          if (item.env_vars && item.env_vars.length) {
            row.appendChild(chip("Env keys: " + item.env_vars.join(", ")));
          }
          box.appendChild(row);
        }
        card.appendChild(box);
      })(items[i]);
    }
    root.appendChild(card);
  }

  function conRenderOrigins(root) {
    var list = D.cloud_imports || [];
    var group = el("div", "conn-group");
    var i;
    group.appendChild(el("h2", "sec-heading", "Cloud assistant memory imports"));
    for (i = 0; i < list.length; i++) {
      (function (item) {
        var box = el("div", "origin-box");
        var head = el("div", "conn-head");
        var left = el("div");
        left.appendChild(el("strong", "", item.name));
        if (item.unread) {
          left.appendChild(document.createTextNode(" "));
          left.appendChild(chip(item.unread + " unread", "chip-accent"));
        }
        head.appendChild(left);
        var copyBtn = el("button", "btn btn-sm", "Copy extraction prompt");
        copyBtn.type = "button";
        copyBtn.addEventListener("click", function () {
          copyText(item.prompt || "", "Prompt copied for " + item.name + ".");
        });
        head.appendChild(copyBtn);
        box.appendChild(head);
        if (item.where) {
          box.appendChild(el("div", "muted mt-1", item.where));
        }
        if (isLive()) {
          var area = el("textarea", "textarea mt-2");
          area.placeholder = "Paste what " + item.name + " exported or listed here…";
          var saveBtn = el("button", "btn-primary btn-sm mt-1", "Save to origins/" + item.id);
          saveBtn.type = "button";
          saveBtn.addEventListener("click", function () {
            apiPost("/origin", { origin: item.id, text: area.value }, function (ok) {
              if (ok) {
                area.value = "";
              }
            });
          });
          box.appendChild(area);
          box.appendChild(saveBtn);
        }
        group.appendChild(box);
      })(list[i]);
    }
    root.appendChild(group);
  }

  function conRenderSources(root) {
    var orig = D.origins || {};
    var locs = orig.locations || [];
    var group = el("div", "conn-group");
    var i;
    group.appendChild(el("h2", "sec-heading", "Tracked source locations"));
    if (!locs.length) {
      group.appendChild(el("div", "empty-box", "No sources tracked in sources.md yet."));
      root.appendChild(group);
      return;
    }
    for (i = 0; i < locs.length; i++) {
      var loc = locs[i];
      var card = el("div", "conn-card");
      card.appendChild(el("div", "mono", loc.location));
      var meta = el("div", "row mt-1");
      meta.appendChild(chip(loc.sources + " read", "chip-info"));
      meta.appendChild(chip(loc.skipped + " skipped"));
      meta.appendChild(chip((loc.pages || []).length + " linked pages"));
      card.appendChild(meta);
      group.appendChild(card);
    }
    root.appendChild(group);
  }

  function conRender() {
    var root = document.getElementById("view-connectors");
    clear(root);
    root.appendChild(viewHead("Connectors & sources", "MCP servers, skills, cloud imports, and tracked folders."));
    conRenderExtensions(root);
    conRenderOrigins(root);
    conRenderSources(root);
  }

  STATE.renderers.connectors = conRender;
