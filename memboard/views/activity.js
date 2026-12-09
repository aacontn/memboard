  function actRenderPulse(card) {
    var pulse = D.pulse || [];
    var chart = el("div", "pulse-chart");
    var max = 1;
    var i;
    for (i = 0; i < pulse.length; i++) {
      if (pulse[i].total > max) {
        max = pulse[i].total;
      }
    }
    for (i = 0; i < pulse.length; i++) {
      var item = pulse[i];
      var pct = item.total ? Math.max(8, Math.round((item.total / max) * 100)) : 4;
      var bar = el("div", "pulse-bar" + (item.total ? "" : " is-zero"));
      bar.style.height = pct + "%";
      bar.title = item.day + ": " + item.total + " edits";
      chart.appendChild(bar);
    }
    card.appendChild(el("div", "card-title", "30-day activity pulse"));
    card.appendChild(chart);
  }

  function actRender() {
    var root = document.getElementById("view-activity");
    var tabs = el("div", "rules-tabs");
    var pulseCard = el("div", "card");
    var listCard = el("div", "card");
    var tabDefs = [
      { id: "history", label: "Undo history (" + (D.history || []).length + ")" },
      { id: "log", label: "Log (" + (D.log || []).length + ")" },
      { id: "sessions", label: "Sessions (" + (D.sessions || []).length + ")" },
      { id: "plugs", label: "Agent plugs (" + (D.plugs || []).length + ")" }
    ];
    var i;
    clear(root);
    root.appendChild(viewHead("Activity & history", "Every edit is recorded locally with undo support."));

    actRenderPulse(pulseCard);
    root.appendChild(pulseCard);

    for (i = 0; i < tabDefs.length; i++) {
      (function (tab) {
        var btn = el("button", "tab-btn" + (STATE.actTab === tab.id ? " is-active" : ""), tab.label);
        btn.type = "button";
        btn.addEventListener("click", function () {
          STATE.actTab = tab.id;
          actRender();
        });
        tabs.appendChild(btn);
      })(tabDefs[i]);
    }
    root.appendChild(tabs);

    if (STATE.actTab === "history") {
      var hist = D.history || [];
      if (!hist.length) {
        listCard.appendChild(el("div", "empty-box", "No history entries recorded yet."));
      }
      for (i = 0; i < hist.length; i++) {
        (function (h) {
          var row = el("div", "act-row");
          var left = el("div");
          left.appendChild(el("strong", "", h.title || h.page));
          left.appendChild(document.createTextNode(" "));
          left.appendChild(chip(h.action || "edit"));
          left.appendChild(el("div", "muted", (h.when || "") + " by " + (h.author || "unknown") + (h.why ? " — " + h.why : "")));
          row.appendChild(left);
          if (isLive() && h.action !== "undo") {
            var undoBtn = el("button", "btn btn-sm", "Undo");
            undoBtn.type = "button";
            undoBtn.addEventListener("click", function () {
              apiPost("/undo", { id: h.id });
            });
            row.appendChild(undoBtn);
          }
          listCard.appendChild(row);
        })(hist[i]);
      }
      root.appendChild(listCard);
      return;
    }

    if (STATE.actTab === "log") {
      var logs = D.log || [];
      if (!logs.length) {
        listCard.appendChild(el("div", "empty-box", "log.md has no entries yet."));
      }
      for (i = 0; i < logs.length; i++) {
        var lg = logs[i];
        var lRow = el("div", "act-row");
        var lLeft = el("div");
        lLeft.appendChild(el("strong", "", lg.title));
        lLeft.appendChild(document.createTextNode(" "));
        lLeft.appendChild(chip(lg.action));
        lLeft.appendChild(el("div", "muted", lg.when + (lg.text ? " — " + lg.text : "")));
        lRow.appendChild(lLeft);
        listCard.appendChild(lRow);
      }
      root.appendChild(listCard);
      return;
    }

    if (STATE.actTab === "sessions") {
      var sess = D.sessions || [];
      if (!sess.length) {
        listCard.appendChild(el("div", "empty-box", "No session activity grouped yet."));
      }
      for (i = 0; i < sess.length; i++) {
        var s = sess[i];
        var sRow = el("div", "act-row");
        var sLeft = el("div");
        sLeft.appendChild(el("strong", "", s.who + " (" + s.count + " actions)"));
        sLeft.appendChild(el("div", "muted", s.start + " to " + s.end));
        if (s.note) {
          sLeft.appendChild(el("div", "", s.note));
        }
        sRow.appendChild(sLeft);
        listCard.appendChild(sRow);
      }
      root.appendChild(listCard);
      return;
    }

    var plugs = D.plugs || [];
    if (!plugs.length) {
      listCard.appendChild(el("div", "empty-box", "No agent plug history recorded yet."));
    }
    for (i = 0; i < plugs.length; i++) {
      var pl = plugs[i];
      var pRow = el("div", "act-row");
      var pLeft = el("div");
      pLeft.appendChild(el("span", "mono", pl.file || ""));
      pLeft.appendChild(document.createTextNode(" "));
      pLeft.appendChild(chip(pl.action || "plug"));
      pLeft.appendChild(el("div", "muted", (pl.when || "") + (pl.author ? " by " + pl.author : "")));
      pRow.appendChild(pLeft);
      listCard.appendChild(pRow);
    }
    root.appendChild(listCard);
  }

  STATE.renderers.activity = actRender;
