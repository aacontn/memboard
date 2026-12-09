  function mapPositions(pages, width, height) {
    var coords = {};
    var cx = width / 2;
    var cy = height / 2;
    var always = [];
    var linked = [];
    var orphans = [];
    var i;

    for (i = 0; i < pages.length; i++) {
      var p = pages[i];
      if (p.always_read) {
        always.push(p);
      } else if ((p.outgoing && p.outgoing.length) || (p.incoming && p.incoming.length)) {
        linked.push(p);
      } else {
        orphans.push(p);
      }
    }

    function placeRing(list, rx, ry, offset) {
      var k;
      var step = list.length ? (Math.PI * 2) / list.length : 1;
      for (k = 0; k < list.length; k++) {
        var ang = offset + k * step;
        coords[list[k].name] = {
          x: cx + Math.cos(ang) * rx,
          y: cy + Math.sin(ang) * ry
        };
      }
    }

    placeRing(always, Math.min(95, cx * 0.3), Math.min(80, cy * 0.3), -Math.PI / 2);
    placeRing(linked, Math.min(240, cx * 0.65), Math.min(165, cy * 0.62), 0.2);
    placeRing(orphans, Math.min(360, cx * 0.88), Math.min(215, cy * 0.86), 0.7);
    return coords;
  }

  function mapRender() {
    var root = document.getElementById("view-map");
    var pages = D.pages || [];
    var wrap = el("div", "map-wrap");
    var width = 880;
    var height = 500;
    var svg = svgEl("svg", { class: "map-svg", viewBox: "0 0 " + width + " " + height });
    var pos = mapPositions(pages, width, height);
    var edges = [];
    var nodes = [];
    var i;
    var j;
    clear(root);
    root.appendChild(viewHead("Knowledge map", "Click any node to open its page. Dashed nodes have no links yet."));

    if (!pages.length) {
      root.appendChild(el("div", "empty-box", "No pages to visualize yet."));
      return;
    }

    for (i = 0; i < pages.length; i++) {
      var src = pages[i];
      var a = pos[src.name];
      if (!a) {
        continue;
      }
      for (j = 0; j < (src.outgoing || []).length; j++) {
        var target = src.outgoing[j];
        var b = pos[target];
        if (!b) {
          continue;
        }
        var line = svgEl("line", {
          class: "map-edge",
          x1: a.x.toFixed(1),
          y1: a.y.toFixed(1),
          x2: b.x.toFixed(1),
          y2: b.y.toFixed(1)
        });
        edges.push({ el: line, from: src.name, to: target });
        svg.appendChild(line);
      }
    }

    function highlight(name) {
      var k;
      for (k = 0; k < edges.length; k++) {
        var e = edges[k];
        var hot = name && (e.from === name || e.to === name);
        e.el.classList.toggle("is-hot", Boolean(hot));
        e.el.classList.toggle("is-dim", Boolean(name && !hot));
      }
    }

    for (i = 0; i < pages.length; i++) {
      (function (pg) {
        var p = pos[pg.name];
        var deg = (pg.outgoing || []).length + (pg.incoming || []).length;
        var r = Math.max(7, Math.min(18, 7 + deg * 1.4));
        var cls = "map-node" + (pg.always_read ? " is-always" : "") + (deg === 0 ? " is-orphan" : "");
        var g = svgEl("g", { class: cls, transform: "translate(" + p.x.toFixed(1) + "," + p.y.toFixed(1) + ")" });
        var circle = svgEl("circle", { r: r.toFixed(1) });
        var label = svgEl("text", { x: (r + 5).toFixed(1), y: "4" });
        label.textContent = pg.title || pg.name;
        g.appendChild(circle);
        g.appendChild(label);
        g.addEventListener("mouseenter", function () {
          highlight(pg.name);
        });
        g.addEventListener("mouseleave", function () {
          highlight(null);
        });
        g.addEventListener("click", function () {
          openPage(pg.name);
        });
        nodes.push(g);
        svg.appendChild(g);
      })(pages[i]);
    }

    wrap.appendChild(svg);
    var legend = el("div", "map-legend");
    legend.appendChild(chip("Inner ring: Always read", "chip-accent"));
    legend.appendChild(chip("Middle ring: Linked pages", "chip-info"));
    legend.appendChild(chip("Outer dashed: Unlinked"));
    wrap.appendChild(legend);
    root.appendChild(wrap);
  }

  STATE.renderers.map = mapRender;
