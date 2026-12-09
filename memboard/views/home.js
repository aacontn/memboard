  function homRenderProfileCard(root) {
    var prof = D.profile || {};
    var guide = prof.guide || [];
    var card;
    var i;
    if (prof.exists && (!prof.missing || !prof.missing.length)) {
      return;
    }
    card = el("div", "card");
    card.appendChild(el("div", "card-title", prof.exists ? "Complete your owner profile" : "Create your owner profile"));
    card.appendChild(el("p", "muted", "A short owner profile helps coding agents adapt to your stack and preferences."));
    if (isLive()) {
      var grid = el("div", "profile-grid");
      var inputs = {};
      var byKey = {};
      for (i = 0; i < (prof.parts || []).length; i++) {
        byKey[prof.parts[i].key] = prof.parts[i].text || "";
      }
      for (i = 0; i < guide.length; i++) {
        var g = guide[i];
        var box = el("div");
        box.appendChild(el("strong", "", g.title));
        box.appendChild(el("div", "muted", g.hint));
        var inp = el("textarea", "textarea mt-1");
        inp.value = byKey[g.key] || "";
        inputs[g.key] = inp;
        box.appendChild(inp);
        grid.appendChild(box);
      }
      var saveBtn = el("button", "btn-primary btn-sm mt-2", "Save profile");
      saveBtn.type = "button";
      saveBtn.addEventListener("click", function () {
        var parts = {};
        var k;
        for (k in inputs) {
          if (Object.prototype.hasOwnProperty.call(inputs, k) && inputs[k].value.trim()) {
            parts[k] = inputs[k].value.trim();
          }
        }
        apiPost("/profile", { parts: parts, always_read: true });
      });
      card.appendChild(grid);
      card.appendChild(saveBtn);
    }
    root.appendChild(card);
  }

  function homRenderUpdates(root) {
    var upd = D.updates || {};
    var items = upd.items || [];
    var card;
    var i;
    if (!items.length) {
      return;
    }
    card = el("div", "banner");
    var head = el("div", "part-head");
    head.appendChild(el("strong", "", upd.total + " recent agent updates since last review"));
    if (isLive()) {
      var seenBtn = el("button", "btn btn-sm", "Mark as reviewed");
      seenBtn.type = "button";
      seenBtn.addEventListener("click", function () {
        apiPost("/seen", {});
      });
      head.appendChild(seenBtn);
    }
    card.appendChild(head);
    for (i = 0; i < Math.min(items.length, 6); i++) {
      (function (u) {
        var row = el("div", "feed-row");
        var link = el("button", "wikilink", u.title || u.page);
        link.type = "button";
        link.addEventListener("click", function () {
          openPage(u.page);
        });
        row.appendChild(link);
        row.appendChild(el("span", "muted", u.when + " by " + u.author + (u.why ? " · " + u.why : "")));
        card.appendChild(row);
      })(items[i]);
    }
    root.appendChild(card);
  }

  function homRenderHandoffs(root) {
    var list = D.handoffs || [];
    var card;
    var i;
    if (!list.length) {
      return;
    }
    card = el("div", "card");
    card.appendChild(el("div", "card-title", "Active work handoffs (" + list.length + ")"));
    for (i = 0; i < list.length; i++) {
      (function (h) {
        var row = el("div", "feed-row");
        var left = el("div");
        left.appendChild(el("strong", "", h.work));
        left.appendChild(el("div", "muted", h.when + " · " + h.text));
        row.appendChild(left);
        if (isLive()) {
          var closeBtn = el("button", "btn btn-sm", "Close handoff");
          closeBtn.type = "button";
          closeBtn.addEventListener("click", function () {
            apiPost("/handoff", { action: "close", work: h.work });
          });
          row.appendChild(closeBtn);
        }
        card.appendChild(row);
      })(list[i]);
    }
    root.appendChild(card);
  }

  function homRender() {
    var root = document.getElementById("view-home");
    var grid = el("div", "home-grid");
    var totalPages = (D.pages || []).length;
    var pending = 0;
    var i;
    var props = D.proposals || [];
    for (i = 0; i < props.length; i++) {
      if (props[i].status === "pending") {
        pending++;
      }
    }
    clear(root);
    root.appendChild(viewHead(D.name || "Memboard", "Generated " + (D.generated || "") + " · owner: " + (D.owner || "owner")));

    var c1 = el("div", "stat-card");
    c1.appendChild(el("div", "stat-num", String(totalPages)));
    c1.appendChild(el("div", "stat-label", "Pages in memory"));
    var c2 = el("div", "stat-card");
    c2.appendChild(el("div", "stat-num", String(pending)));
    c2.appendChild(el("div", "stat-label", "Pending proposals"));
    var c3 = el("div", "stat-card");
    c3.appendChild(el("div", "stat-num", (D.health && D.health.ok) ? "Clean" : "Check"));
    c3.appendChild(el("div", "stat-label", "Health status"));
    grid.appendChild(c1);
    grid.appendChild(c2);
    grid.appendChild(c3);
    root.appendChild(grid);

    homRenderUpdates(root);

    if (D.expiring && D.expiring.length) {
      var expCard = el("div", "banner");
      expCard.appendChild(el("strong", "", D.expiring.length + " facts expiring soon or expired"));
      for (i = 0; i < Math.min(D.expiring.length, 5); i++) {
        (function (ex) {
          var row = el("div", "feed-row");
          var b = el("button", "wikilink", ex.page + " (line " + ex.line + ")");
          b.type = "button";
          b.addEventListener("click", function () {
            openPage(ex.page);
          });
          row.appendChild(b);
          row.appendChild(el("span", "muted", ex.date + " · " + ex.text));
          expCard.appendChild(row);
        })(D.expiring[i]);
      }
      root.appendChild(expCard);
    }

    homRenderProfileCard(root);
    homRenderHandoffs(root);
  }

  STATE.renderers.home = homRender;
