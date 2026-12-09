  function rulDrawParts(holder, parts) {
    var i;
    var j;
    for (i = 0; i < parts.length; i++) {
      var part = parts[i];
      var card = el("div", "part-card");
      var head = el("div", "part-head");
      head.appendChild(el("strong", "", part.name || "Section"));
      var right = el("div", "row");
      if (part.bytes !== null && part.bytes !== undefined) {
        right.appendChild(chip(fmtBytes(part.bytes), "chip-info"));
      }
      if (part.where) {
        right.appendChild(chip(part.where));
      }
      if (part.note) {
        right.appendChild(chip(part.note));
      }
      head.appendChild(right);
      card.appendChild(head);

      if (part.description) {
        card.appendChild(el("p", "muted mt-1", part.description));
      }
      if (part.items && part.items.length) {
        var itemRow = el("div", "row mt-1");
        for (j = 0; j < part.items.length; j++) {
          var it = part.items[j];
          itemRow.appendChild(chip(it.name + (it.bytes ? " (" + fmtBytes(it.bytes) + ")" : "")));
        }
        card.appendChild(itemRow);
      }
      if (part.text) {
        card.appendChild(el("pre", "code-block mt-2", part.text));
      }
      holder.appendChild(card);
    }
  }

  function rulRender() {
    var root = document.getElementById("view-rules");
    var rules = D.rules || {};
    var agents = rules.agents || [];
    var files = rules.files || {};
    var tabs = el("div", "rules-tabs");
    var tabList = [
      { id: "agents", label: "Agents (" + agents.length + ")" },
      { id: "files", label: "Instruction files (" + Object.keys(files).length + ")" },
      { id: "memory", label: "Memory rules & index" }
    ];
    var i;
    var k;
    clear(root);
    root.appendChild(viewHead("Rules & startup context", "What coding agents load at session start."));

    for (i = 0; i < tabList.length; i++) {
      (function (tab) {
        var btn = el("button", "tab-btn" + (STATE.rulesTab === tab.id ? " is-active" : ""), tab.label);
        btn.type = "button";
        btn.addEventListener("click", function () {
          STATE.rulesTab = tab.id;
          rulRender();
        });
        tabs.appendChild(btn);
      })(tabList[i]);
    }
    root.appendChild(tabs);

    if (STATE.rulesTab === "agents") {
      if (!agents.length) {
        root.appendChild(el("div", "empty-box", "No installed coding agents detected on this machine."));
        return;
      }
      for (i = 0; i < agents.length; i++) {
        var ag = agents[i];
        var card = el("div", "card");
        var head = el("div", "part-head");
        head.appendChild(el("strong", "", ag.name));
        var meta = el("div", "row");
        meta.appendChild(chip(ag.plugged ? "Plugged to Memboard" : "Not plugged", ag.plugged ? "chip-info" : "chip-accent"));
        meta.appendChild(chip(fmtBytes(ag.bytes)));
        head.appendChild(meta);
        card.appendChild(head);
        if (ag.reads && ag.reads.length) {
          var paths = [];
          for (k = 0; k < ag.reads.length; k++) {
            var info = files[ag.reads[k]];
            paths.push(info ? info.path : ag.reads[k]);
          }
          card.appendChild(el("div", "mono muted", "Reads: " + paths.join(", ")));
        }
        if (ag.parts && ag.parts.length) {
          var holder = el("div", "mt-2");
          rulDrawParts(holder, ag.parts);
          card.appendChild(holder);
        }
        root.appendChild(card);
      }
      return;
    }

    if (STATE.rulesTab === "files") {
      var keys = Object.keys(files);
      if (!keys.length) {
        root.appendChild(el("div", "empty-box", "No instruction files found."));
        return;
      }
      for (i = 0; i < keys.length; i++) {
        var f = files[keys[i]];
        var fCard = el("div", "card");
        var fHead = el("div", "part-head");
        fHead.appendChild(el("span", "mono", f.path));
        var fMeta = el("div", "row");
        fMeta.appendChild(chip(f.lines + " lines"));
        fMeta.appendChild(chip(fmtBytes(f.bytes)));
        if (f.plugged) {
          fMeta.appendChild(chip("Plugged", "chip-info"));
        }
        fHead.appendChild(fMeta);
        fCard.appendChild(fHead);
        if (f.text) {
          fCard.appendChild(el("pre", "code-block", f.text));
        }
        root.appendChild(fCard);
      }
      return;
    }

    var memCard = el("div", "card");
    memCard.appendChild(el("div", "card-title", "MEMORY.md (" + fmtBytes((rules.memory || {}).bytes) + ")"));
    memCard.appendChild(el("pre", "code-block", (rules.memory || {}).text || "(empty)"));
    root.appendChild(memCard);

    var idxCard = el("div", "card");
    idxCard.appendChild(el("div", "card-title", "index.md (" + fmtBytes((rules.index || {}).bytes) + ")"));
    idxCard.appendChild(el("pre", "code-block", (rules.index || {}).text || "(empty)"));
    root.appendChild(idxCard);
  }

  STATE.renderers.rules = rulRender;
