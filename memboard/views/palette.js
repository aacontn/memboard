  function palLocalSearch(query) {
    var q = query.toLowerCase();
    var pages = D.pages || [];
    var hits = [];
    var i;
    for (i = 0; i < pages.length; i++) {
      var p = pages[i];
      var text = (p.name + " " + (p.title || "") + " " + (p.summary || "") + " " + (p.body || "")).toLowerCase();
      if (text.indexOf(q) >= 0) {
        hits.push({ page: p.name, title: p.title || p.name, summary: p.summary || "" });
      }
      if (hits.length >= 12) {
        break;
      }
    }
    return hits;
  }

  function palDraw(items) {
    var list = document.getElementById("palette-list");
    var i;
    clear(list);
    if (!items.length) {
      list.appendChild(el("div", "empty-box", "No matching pages or views."));
      return;
    }
    for (i = 0; i < items.length; i++) {
      (function (item) {
        var btn = el("button", "palette-item");
        var left = el("div");
        btn.type = "button";
        left.appendChild(el("strong", "", item.title));
        if (item.summary) {
          left.appendChild(el("div", "muted", item.summary));
        }
        btn.appendChild(left);
        btn.appendChild(chip(item.kind || "page"));
        btn.addEventListener("click", function () {
          palClose();
          if (item.view) {
            switchView(item.view);
          } else if (item.page) {
            openPage(item.page);
          }
        });
        list.appendChild(btn);
      })(items[i]);
    }
  }

  function palRefresh(query) {
    var q = String(query || "").trim();
    var views = [
      { view: "home", title: "Home", kind: "view" },
      { view: "pages", title: "Pages", kind: "view" },
      { view: "map", title: "Knowledge map", kind: "view" },
      { view: "rules", title: "Rules & agents", kind: "view" },
      { view: "connectors", title: "Connectors & sources", kind: "view" },
      { view: "proposals", title: "Proposals", kind: "view" },
      { view: "health", title: "Health", kind: "view" },
      { view: "activity", title: "Activity & history", kind: "view" },
      { view: "settings", title: "Settings", kind: "view" }
    ];
    if (!q) {
      palDraw(views);
      return;
    }
    if (isLive()) {
      apiGet("/search?q=" + encodeURIComponent(q), function (err, res) {
        if (err || !res || !res.ok) {
          palDraw(palLocalSearch(q));
          return;
        }
        palDraw(res.results || []);
      });
      return;
    }
    palDraw(palLocalSearch(q));
  }

  function palOpen() {
    var box = document.getElementById("palette");
    var inp = document.getElementById("palette-input");
    STATE.paletteOpen = true;
    box.classList.remove("is-hidden");
    inp.value = "";
    palRefresh("");
    inp.focus();
  }

  function palClose() {
    var box = document.getElementById("palette");
    STATE.paletteOpen = false;
    box.classList.add("is-hidden");
  }

  function palBind() {
    var box = document.getElementById("palette");
    var inp = document.getElementById("palette-input");
    var btn = document.getElementById("btn-palette");
    if (btn) {
      btn.addEventListener("click", palOpen);
    }
    if (box) {
      box.addEventListener("click", function (ev) {
        if (ev.target === box) {
          palClose();
        }
      });
    }
    if (inp) {
      inp.addEventListener("input", function () {
        palRefresh(inp.value);
      });
    }
    document.addEventListener("keydown", function (ev) {
      if ((ev.metaKey || ev.ctrlKey) && (ev.key === "k" || ev.key === "K")) {
        ev.preventDefault();
        if (STATE.paletteOpen) {
          palClose();
        } else {
          palOpen();
        }
      } else if (ev.key === "Escape" && STATE.paletteOpen) {
        palClose();
      }
    });
  }
