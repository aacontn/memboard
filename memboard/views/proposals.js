  function proRenderCard(prop) {
    var card = el("div", "prop-card" + (prop.status !== "pending" ? " is-resolved" : ""));
    var head = el("div", "prop-head");
    var left = el("div");
    var right = el("div", "row");
    var i;
    left.appendChild(el("strong", "", prop.title || prop.id));
    left.appendChild(el("div", "muted mt-1", prop.when + " from " + (prop.from || "agent") + " · " + prop.kind));
    right.appendChild(chip(prop.status, prop.status === "pending" ? "chip-accent" : "chip-info"));
    head.appendChild(left);
    head.appendChild(right);
    card.appendChild(head);

    if (prop.why) {
      card.appendChild(el("p", "mt-1", prop.why));
    }

    if (prop.changes && prop.changes.length) {
      for (i = 0; i < prop.changes.length; i++) {
        var ch = prop.changes[i];
        var box = el("div", "diff-box");
        box.appendChild(el("strong", "", (ch.action || "edit") + " -> " + (ch.page || "")));
        if (ch.replace) {
          box.appendChild(el("div", "diff-del mt-1", "- " + ch.replace));
        }
        if (ch["with"]) {
          box.appendChild(el("div", "diff-add mt-1", "+ " + ch["with"]));
        } else if (ch.append) {
          box.appendChild(el("div", "diff-add mt-1", "+ " + ch.append));
        } else if (ch.body) {
          box.appendChild(el("div", "mt-1", ch.body.slice(0, 260) + (ch.body.length > 260 ? "…" : "")));
        }
        card.appendChild(box);
      }
    }

    if (prop.status === "pending" && isLive()) {
      var btns = el("div", "row mt-2");
      if (prop.options && prop.options.length > 1) {
        for (i = 0; i < prop.options.length; i++) {
          (function (idx, opt) {
            var optBtn = el("button", "btn btn-sm", "Accept: " + (opt.label || "Option " + (idx + 1)));
            optBtn.type = "button";
            optBtn.addEventListener("click", function () {
              apiPost("/proposal", { id: prop.id, action: "accept", option: idx + 1 });
            });
            btns.appendChild(optBtn);
          })(i, prop.options[i]);
        }
      } else {
        var accBtn = el("button", "btn-primary btn-sm", "Accept & apply");
        accBtn.type = "button";
        accBtn.addEventListener("click", function () {
          apiPost("/proposal", { id: prop.id, action: "accept" });
        });
        btns.appendChild(accBtn);
      }
      var rejBtn = el("button", "btn-ghost btn-sm", "Reject");
      rejBtn.type = "button";
      rejBtn.addEventListener("click", function () {
        apiPost("/proposal", { id: prop.id, action: "reject" });
      });
      btns.appendChild(rejBtn);
      card.appendChild(btns);
    }
    return card;
  }

  function proRender() {
    var root = document.getElementById("view-proposals");
    var list = D.proposals || [];
    var i;
    clear(root);
    root.appendChild(viewHead("Proposals", "Protected changes staged for your review before entering memory."));
    if (!list.length) {
      root.appendChild(el("div", "empty-box", "No proposals staged yet."));
      return;
    }
    for (i = 0; i < list.length; i++) {
      root.appendChild(proRenderCard(list[i]));
    }
  }

  STATE.renderers.proposals = proRender;
