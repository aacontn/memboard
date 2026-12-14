  var _pagFilter = "";
  var _pagProvCache = {};

  function pagRenderBody(container, text) {
    var lines = String(text || "").split("\n");
    var re = /\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]/g;
    var i;
    for (i = 0; i < lines.length; i++) {
      var line = lines[i];
      var last = 0;
      var match;
      var block;
      if (line.indexOf("### ") === 0) {
        block = el("h3", "", line.slice(4));
      } else if (line.indexOf("## ") === 0) {
        block = el("h2", "", line.slice(3));
      } else if (line.indexOf("# ") === 0) {
        block = el("h1", "", line.slice(2));
      } else {
        block = el("div", "");
      }
      re.lastIndex = 0;
      if (block.tagName === "DIV") {
        while ((match = re.exec(line)) !== null) {
          if (match.index > last) {
            block.appendChild(document.createTextNode(line.slice(last, match.index)));
          }
          (function (target, label) {
            var linkBtn = el("button", "wikilink", label);
            linkBtn.type = "button";
            linkBtn.addEventListener("click", function () {
              openPage(target);
            });
            block.appendChild(linkBtn);
          })(match[1].trim(), (match[2] || match[1]).trim());
          last = re.lastIndex;
        }
        if (last < line.length) {
          block.appendChild(document.createTextNode(line.slice(last)));
        }
        if (!line.length) {
          block.appendChild(document.createTextNode("\u00a0"));
        }
      }
      container.appendChild(block);
    }
  }

  function pagLoadProvenance(name, holder) {
    if (!isLive()) {
      return;
    }
    if (_pagProvCache[name]) {
      pagDrawProvenance(holder, _pagProvCache[name]);
      return;
    }
    apiGet("/provenance?page=" + encodeURIComponent(name), function (err, res) {
      if (err || !res || !res.ok) {
        return;
      }
      _pagProvCache[name] = res;
      pagDrawProvenance(holder, res);
    });
  }

  function pagDrawProvenance(holder, info) {
    var bar = el("div", "prov-bar");
    var authors = info.by_author || {};
    var k;
    clear(holder);
    bar.appendChild(el("strong", "", "Provenance:"));
    for (k in authors) {
      if (Object.prototype.hasOwnProperty.call(authors, k)) {
        bar.appendChild(chip(k + ": " + authors[k] + " lines", "chip-info"));
      }
    }
    if (info.manual) {
      bar.appendChild(chip("manual: " + info.manual, "chip-accent"));
    }
    if (info.unknown_origin) {
      bar.appendChild(chip("pre-history: " + info.unknown_origin));
    }
    holder.appendChild(bar);
  }

  function pagRenderDetail(detail, page) {
    var header = el("div", "row");
    var meta = el("div", "page-meta");
    var provHolder = el("div");
    var bodyBox;
    var linksGrid = el("div", "links-grid");
    var outBox = el("div");
    var inBox = el("div");
    var i;
    clear(detail);
    if (!page) {
      detail.appendChild(el("div", "empty-box", "Select a page on the left to inspect it."));
      return;
    }

    header.appendChild(el("h2", "view-title", page.title || page.name));
    if (isLive()) {
      (function (pg) {
        var btn = el("button", "btn btn-sm", STATE.editPage === pg.name ? "Cancel" : "Edit page");
        btn.type = "button";
        btn.addEventListener("click", function () {
          STATE.editPage = STATE.editPage === pg.name ? null : pg.name;
          pagRender();
        });
        header.appendChild(btn);
      })(page);
    }
    detail.appendChild(header);

    if (page.summary) {
      detail.appendChild(el("p", "view-sub", page.summary));
    }
    meta.appendChild(chip(page.section || "Unindexed", page.always_read ? "chip-accent" : ""));
    if (page.updated) {
      meta.appendChild(chip("Updated " + page.updated));
    }
    if (page.authors && page.authors.length) {
      meta.appendChild(chip("Authors: " + page.authors.join(", ")));
    }
    meta.appendChild(chip(fmtBytes(page.bytes)));
    if (page.superseded_by) {
      meta.appendChild(chip("Superseded by: " + page.superseded_by, "chip-accent"));
    }
    detail.appendChild(meta);

    if (STATE.editPage === page.name && isLive()) {
      var sumInput = el("input", "field mb-2");
      var area = el("textarea", "textarea");
      var whyInput = el("input", "field mt-1");
      var saveRow = el("div", "row mt-2");
      var saveBtn = el("button", "btn-primary", "Save changes");
      sumInput.type = "text";
      sumInput.placeholder = "One-line summary";
      sumInput.value = page.summary || "";
      area.value = page.body || "";
      whyInput.type = "text";
      whyInput.placeholder = "Reason for edit (recorded in history)";
      saveBtn.type = "button";
      saveBtn.addEventListener("click", function () {
        delete _pagProvCache[page.name];
        apiPost("/note", {
          page: page.name,
          summary: sumInput.value,
          body: area.value,
          why: whyInput.value || "Edited in web UI"
        }, function (ok) {
          if (ok) {
            STATE.editPage = null;
          }
        });
      });
      saveRow.appendChild(saveBtn);
      detail.appendChild(sumInput);
      detail.appendChild(area);
      detail.appendChild(whyInput);
      detail.appendChild(saveRow);
      return;
    }

    detail.appendChild(provHolder);
    pagLoadProvenance(page.name, provHolder);

    bodyBox = el("div", "page-body");
    pagRenderBody(bodyBox, page.body || "");
    detail.appendChild(bodyBox);

    outBox.appendChild(el("div", "sec-heading", "Links to (" + (page.outgoing || []).length + ")"));
    for (i = 0; i < (page.outgoing || []).length; i++) {
      (function (t) {
        var b = el("button", "wikilink", t);
        b.type = "button";
        b.addEventListener("click", function () {
          openPage(t);
        });
        outBox.appendChild(b);
        outBox.appendChild(document.createTextNode(" "));
      })(page.outgoing[i]);
    }
    inBox.appendChild(el("div", "sec-heading", "Referenced by (" + (page.incoming || []).length + ")"));
    for (i = 0; i < (page.incoming || []).length; i++) {
      (function (s) {
        var b = el("button", "wikilink", s);
        b.type = "button";
        b.addEventListener("click", function () {
          openPage(s);
        });
        inBox.appendChild(b);
        inBox.appendChild(document.createTextNode(" "));
      })(page.incoming[i]);
    }
    linksGrid.appendChild(outBox);
    linksGrid.appendChild(inBox);
    detail.appendChild(linksGrid);
  }

  function pagRender() {
    var root = document.getElementById("view-pages");
    var layout = el("div", "pages-layout");
    var sidebar = el("div", "pages-sidebar");
    var detail = el("div", "page-detail");
    var filterInput = el("input", "field pages-filter");
    var listBox = el("div");
    var pages = D.pages || [];
    var current;
    clear(root);

    function drawList() {
      var q = _pagFilter.trim().toLowerCase();
      var sections = D.sections || [];
      var s;
      var i;
      clear(listBox);
      for (s = 0; s < sections.length; s++) {
        var sec = sections[s];
        var matched = [];
        for (i = 0; i < (sec.pages || []).length; i++) {
          var pg = pageByName(sec.pages[i]);
          if (!pg) {
            continue;
          }
          if (!q || pg.name.toLowerCase().indexOf(q) >= 0 || (pg.title || "").toLowerCase().indexOf(q) >= 0) {
            matched.push(pg);
          }
        }
        if (!matched.length) {
          continue;
        }
        listBox.appendChild(el("div", "sec-heading", sec.title));
        for (i = 0; i < matched.length; i++) {
          (function (pg) {
            var btn = el("button", "page-item" + (STATE.page === pg.name ? " is-selected" : ""));
            btn.type = "button";
            btn.appendChild(el("span", "", pg.title || pg.name));
            btn.appendChild(el("span", "muted mono", String(pg.incoming.length)));
            btn.addEventListener("click", function () {
              STATE.page = pg.name;
              STATE.editPage = null;
              pagRender();
            });
            listBox.appendChild(btn);
          })(matched[i]);
        }
      }
    }

    filterInput.type = "search";
    filterInput.placeholder = "Filter pages…";
    filterInput.value = _pagFilter;
    filterInput.addEventListener("input", function () {
      _pagFilter = filterInput.value;
      drawList();
    });

    if (!STATE.page && pages.length) {
      STATE.page = pages[0].name;
    }
    current = STATE.page ? pageByName(STATE.page) : null;

    root.appendChild(viewHead("Pages", (D.pages || []).length + " Markdown pages in memory."));
    sidebar.appendChild(filterInput);
    sidebar.appendChild(listBox);
    drawList();
    pagRenderDetail(detail, current);
    layout.appendChild(sidebar);
    layout.appendChild(detail);
    root.appendChild(layout);
  }

  STATE.renderers.pages = pagRender;
