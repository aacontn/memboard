  function heaIssueCard(title, items, badgeCls, emptyText) {
    var card = el("div", "card");
    var head = el("div", "part-head");
    var list;
    var i;
    head.appendChild(el("strong", "", title));
    head.appendChild(chip(String(items.length), items.length ? badgeCls : "chip-info"));
    card.appendChild(head);
    if (!items.length) {
      card.appendChild(el("div", "muted", emptyText));
      return card;
    }
    list = el("ul", "health-list");
    for (i = 0; i < items.length; i++) {
      list.appendChild(el("li", "mono", items[i]));
    }
    card.appendChild(list);
    return card;
  }

  function heaRender() {
    var root = document.getElementById("view-health");
    var h = D.health || {};
    var src = D.sources;
    var grid = el("div", "health-grid");
    var machine = D.machine || {};
    var impr = machine.improvements || [];
    var i;
    clear(root);
    root.appendChild(viewHead(
      "Health check",
      h.ok ? "All structural checks passed across " + (h.pages || 0) + " pages." : "Issues detected that need attention."
    ));

    grid.appendChild(heaIssueCard("Broken wiki-links", h.broken_links || [], "chip-accent", "No broken links."));
    grid.appendChild(heaIssueCard("Unindexed pages", h.unindexed || [], "chip-accent", "Every page is indexed."));
    grid.appendChild(heaIssueCard("Missing pages referenced in index", h.missing_pages || [], "chip-accent", "No missing index entries."));
    grid.appendChild(heaIssueCard("Incomplete frontmatter headers", h.headers || [], "chip-accent", "All headers valid."));
    grid.appendChild(heaIssueCard("Secret-like strings", h.secrets || [], "chip-accent", "No secret patterns detected."));
    grid.appendChild(heaIssueCard("Advisory warnings", h.warnings || [], "", "No warnings."));
    root.appendChild(grid);

    if (src) {
      var srcCard = el("div", "card mt-2");
      srcCard.appendChild(el("div", "card-title", "Source registry"));
      var sRow = el("div", "row");
      sRow.appendChild(chip("Up to date: " + (src.up_to_date || 0), "chip-info"));
      sRow.appendChild(chip("Unread: " + (src.unread || []).length, (src.unread || []).length ? "chip-accent" : ""));
      sRow.appendChild(chip("Changed: " + (src.changed || []).length, (src.changed || []).length ? "chip-accent" : ""));
      sRow.appendChild(chip("Missing target: " + (src.no_target || []).length));
      srcCard.appendChild(sRow);
      root.appendChild(srcCard);
    }

    if (impr.length) {
      var impCard = el("div", "card mt-2");
      impCard.appendChild(el("div", "card-title", "Agent setup suggestions (" + impr.length + ")"));
      for (i = 0; i < impr.length; i++) {
        var row = el("div", "act-row");
        var left = el("div");
        left.appendChild(el("strong", "", impr[i].issue));
        left.appendChild(el("div", "muted", impr[i].suggestion));
        row.appendChild(left);
        impCard.appendChild(row);
      }
      root.appendChild(impCard);
    }
  }

  STATE.renderers.health = heaRender;
