/* Proposal mock: shared-DNA segments between two people (Chromato-style
 * vertical chromosome chart). Everything here is simulated in the browser:
 * one consistent family pedigree with real crossovers, binned into 100 kb
 * blocks the way Chromato's backend does. No sample data. */
(function () {
  "use strict";

  // GRCh38 lengths, centromeres and sex-averaged cM (Chromato's hg38.csv).
  var CHR = [
    ["1", 248956422, 121742263, 124693670, 281.5], ["2", 242193529, 92233504, 94164809, 263.7],
    ["3", 198295559, 90626801, 93470362, 224.2], ["4", 190214555, 49979855, 50656983, 214.4],
    ["5", 181538259, 46485900, 50059807, 209.3], ["6", 170805979, 58553888, 59829934, 194.1],
    ["7", 159345973, 58169653, 61528020, 187], ["8", 145138636, 44033744, 45877265, 169.2],
    ["9", 138394717, 43389635, 45518558, 167.2], ["10", 133797422, 39686682, 41593521, 174.1],
    ["11", 135086622, 51078348, 54425074, 161.1], ["12", 133275309, 34769407, 37185252, 176],
    ["13", 114364328, 16000000, 18051248, 131.9], ["14", 107043718, 16000000, 18173523, 125.2],
    ["15", 101991189, 17083673, 19725254, 132.4], ["16", 90338345, 36311158, 38280682, 133.8],
    ["17", 83257441, 22813679, 26885980, 137.3], ["18", 80373285, 15460899, 20861206, 129.5],
    ["19", 58617616, 24498980, 27190874, 111.1], ["20", 64444167, 25608145, 30473945, 114.8],
    ["21", 46709983, 10864560, 12915808, 70.1], ["22", 50818468, 12954788, 15054318, 79.1],
    ["X", 156040895, 58605579, 62412542, 196],
  ].map(function (r) { return { chr: r[0], len: r[1], cs: r[2], ce: r[3], cM: r[4] }; });
  var BLOCK = 100000;

  var seed = 11;
  function rnd() { seed |= 0; seed = seed + 0x6D2B79F5 | 0; var t = Math.imul(seed ^ seed >>> 15, 1 | seed); t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; }
  function poisson(l) { if (l > 40) return Math.max(0, Math.round(l + Math.sqrt(l) * Math.sqrt(-2 * Math.log(rnd() + 1e-12)) * Math.cos(6.2832 * rnd()))); var L = Math.exp(-l), k = 0, p = 1; do { k++; p *= rnd(); } while (p > L); return k - 1; }

  var fid = 0;
  // Males carry one X (stored twice, so comparisons read it as hemizygous).
  function founder(male) {
    var p = { male: !!male };
    CHR.forEach(function (c) { var a = [{ s: 0, e: c.len, id: fid++ }]; p[c.chr] = [a, male && c.chr === "X" ? a : [{ s: 0, e: c.len, id: fid++ }]]; });
    return p;
  }
  function gamete(p) {
    var g = {};
    CHR.forEach(function (c) {
      if (c.chr === "X" && p.male) { g.X = p.X[0]; return; }
      var xs = []; for (var n = poisson(c.cM / 100); n > 0; n--) xs.push(rnd() * c.len);
      xs.sort(function (a, b) { return a - b; }); xs.push(c.len);
      var w = rnd() < 0.5 ? 0 : 1, last = 0, out = [];
      xs.forEach(function (x) { p[c.chr][w].forEach(function (s) { var a = Math.max(s.s, last), b = Math.min(s.e, x); if (b > a) out.push({ s: a, e: b, id: s.id }); }); last = x; w = 1 - w; });
      g[c.chr] = out;
    });
    return g;
  }
  // a = father, b = mother. A son gets only his mother's X.
  function child(a, b, male) {
    var ga = gamete(a), gb = gamete(b), p = { male: !!male };
    CHR.forEach(function (c) { p[c.chr] = c.chr === "X" && male ? [gb.X, gb.X] : [ga[c.chr], gb[c.chr]]; });
    return p;
  }
  function idAt(h, x) { for (var i = 0; i < h.length; i++) if (x >= h[i].s && x < h[i].e) return h[i].id; return -1; }

  // One family: Gordon and his sister Moira are children of the same parents;
  // Reginald is Gordon and Helen's son; Fiona is Moira's daughter (Reginald's
  // first cousin); Alex is unrelated.
  var gp1 = founder(true), gp2 = founder(false);
  var gordon = child(gp1, gp2, true), moira = child(gp1, gp2, false);
  var helen = founder(false), alex = founder(false);
  var reginald = child(gordon, helen, true), fiona = child(founder(true), moira, false);
  var P = { reginald: reginald, gordon: gordon, helen: helen, fiona: fiona, alex: alex };

  var PAIRS = {
    "reginald-fiona": { a: "reginald", b: "fiona", title: "Reginald and Fiona", files: ["Reginald · 30× genome (GRCh38)", "Fiona · AncestryDNA kit, added just for this"], dens: 26, truth: "First cousins: Fiona’s mother is Gordon’s sister" },
    "gordon-fiona": { a: "gordon", b: "fiona", title: "Gordon and Fiona", files: ["Gordon · 38× genome (GRCh38 copy)", "Fiona · AncestryDNA kit"], dens: 26, truth: "Uncle and niece" },
    "reginald-gordon": { a: "reginald", b: "gordon", title: "Reginald and Gordon", files: ["Reginald · 30× genome (GRCh38)", "Gordon · 38× genome (GRCh38 copy)"], dens: 240, truth: "Son and father" },
    "gordon-helen": { a: "gordon", b: "helen", title: "Gordon and Helen", files: ["Gordon · 38× genome", "Helen · genome VCF (DeepVariant)"], dens: 240, truth: "Married, not related" },
    "reginald-alex": { a: "reginald", b: "alex", title: "Reginald and Alex", files: ["Reginald · 30× genome", "Alex · 23andMe v5 kit"], dens: 24, truth: "Not related" },
  };

  var RATES = { 2: [0.0004, 0.01], 1: [0.0004, 0.34], 0: [0.11, 0.45] };

  function compare(pair) {
    var a = P[pair.a], b = P[pair.b], out = {};
    CHR.forEach(function (c) {
      var blocks = [];
      for (var s = 0; s < c.len; s += BLOCK) {
        var e = Math.min(c.len, s + BLOCK);
        if (e > c.cs && s < c.ce) continue;
        var x = (s + e) / 2;
        var a0 = idAt(a[c.chr][0], x), a1 = idAt(a[c.chr][1], x), b0 = idAt(b[c.chr][0], x), b1 = idAt(b[c.chr][1], x);
        var st = ((a0 === b0 && a1 === b1) || (a0 === b1 && a1 === b0)) ? 2 : (a0 === b0 || a0 === b1 || a1 === b0 || a1 === b1) ? 1 : 0;
        var n = poisson(pair.dens); if (!n) continue;
        var m = 0, h = 0; for (var i = 0; i < n; i++) { var u = rnd(); if (u < RATES[st][0]) m++; else if (u < RATES[st][0] + RATES[st][1]) h++; }
        blocks.push({ s: s, e: e, n: n, m: m, type: m ? "mis" : h / n > 0.2 ? "half" : "full", st: st });
      }
      // Segment call: runs of shared blocks (Chromato's hard blocks + tolerance), kept when >= 7 cM.
      var segs = [], run = null;
      blocks.forEach(function (bk) {
        var shared = bk.st > 0;
        if (shared && run && bk.s - run.e <= 600000) { run.e = bk.e; run.n += bk.n; if (bk.st === 2) run.full += bk.e - bk.s; }
        else if (shared) { if (run) segs.push(run); run = { s: bk.s, e: bk.e, n: bk.n, full: bk.st === 2 ? bk.e - bk.s : 0 }; }
        else if (run && bk.s - run.e > 600000) { segs.push(run); run = null; }
      });
      if (run) segs.push(run);
      segs.forEach(function (g) { g.cM = (g.e - g.s) / c.len * c.cM; g.fullFrac = g.full / (g.e - g.s); });
      out[c.chr] = { c: c, blocks: blocks, segs: segs.filter(function (g) { return g.cM >= 7; }) };
    });
    return out;
  }

  // Shared cM Project v4 (Bettinger, March 2020, CC BY 4.0): observed ranges.
  var RANGES = [
    ["Parent or child", 2376, 3720], ["Full sibling", 1613, 3488], ["Half sibling", 1160, 2436],
    ["Grandparent or grandchild", 984, 2462], ["Aunt, uncle, niece or nephew", 1201, 2282],
    ["First cousin", 396, 1397], ["First cousin once removed", 102, 980], ["Second cousin", 41, 592],
    ["Second cousin once removed", 0, 316], ["Third cousin", 0, 234],
  ];
  // Full siblings share both copies over about a quarter of the genome; a
  // total in their range with almost no fully identical DNA rules them out.
  function guesses(cM, fullcM) {
    if (cM < 20) return ["Not related, or more distant than a fourth cousin"];
    return RANGES.filter(function (r) {
      if (r[0] === "Full sibling" && fullcM < 200) return false;
      return cM >= r[1] && cM <= r[2];
    }).map(function (r) { return r[0]; });
  }

  var SVGNS = "http://www.w3.org/2000/svg";
  // Text-only DOM builder: children are nodes or strings (set as text).
  function h(tag, attrs, kids) {
    var svg = tag.indexOf("svg:") === 0;
    var e = svg ? document.createElementNS(SVGNS, tag.slice(4)) : document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    (kids || []).forEach(function (k) { if (k != null) e.append(typeof k === "string" ? document.createTextNode(k) : k); });
    return e;
  }
  function fill(node, kids) { node.replaceChildren.apply(node, kids.map(function (k) { return typeof k === "string" ? document.createTextNode(k) : k; })); }
  function fmt(x, d) { return x.toLocaleString(undefined, { maximumFractionDigits: d || 0, minimumFractionDigits: d || 0 }); }
  function small(t) { return h("small", {}, [t]); }

  function chart(res, avail) {
    var colW = Math.min(36, Math.max(16, Math.floor((avail - 10) / CHR.length)));
    var H = 420, maxLen = CHR[0].len, W = CHR.length * colW + 10, top = 74, sc = H / maxLen;
    var maxcM = 0;
    CHR.forEach(function (c) { var t = res[c.chr].segs.reduce(function (a, g) { return a + g.cM; }, 0); res[c.chr].cMsum = t; if (c.chr !== "X") maxcM = Math.max(maxcM, t); });
    var svg = h("svg:svg", { class: "pd-chart", width: W, height: H + 92, viewBox: "0 0 " + W + " " + (H + 92), role: "img", "aria-label": "Shared segments on each chromosome" });
    function rect(a, title) { var r = h("svg:rect", a); if (title) r.append(h("svg:title", {}, [title])); svg.append(r); }
    CHR.forEach(function (c, i) {
      var x = 8 + i * colW + (colW - 30) / 2, r = res[c.chr];
      var barH = maxcM ? 40 * r.cMsum / maxcM : 0;
      rect({ x: x + 8, y: 48 - barH, width: 8, height: barH, class: "pd-cmbar" }, fmt(r.cMsum, 1) + " cM");
      svg.append(h("svg:text", { x: x + 12, y: 60, class: "pd-cm" }, [r.cMsum ? String(Math.round(r.cMsum)) : "·"]));
      svg.append(h("svg:text", { x: x + 12, y: 72, class: "pd-chr" }, [c.chr]));
      rect({ x: x + 4, y: top, width: 10, height: c.len * sc, rx: 5, class: "pd-chrom" });
      r.blocks.forEach(function (b) { rect({ x: x + 4, y: top + b.s * sc, width: 10, height: Math.max(0.6, (b.e - b.s) * sc), class: "pd-" + b.type }); });
      rect({ x: x + 4, y: top + c.cs * sc, width: 10, height: (c.ce - c.cs) * sc, class: "pd-cen" });
      r.segs.forEach(function (g) {
        rect({ x: x + 17, y: top + g.s * sc, width: 6, height: (g.e - g.s) * sc, rx: 2, class: "pd-seg" + (g.fullFrac > 0.5 ? " pd-seg--full" : "") },
          "chr" + c.chr + ": " + fmt(g.s / 1e6, 1) + "–" + fmt(g.e / 1e6, 1) + " Mb · " + fmt(g.cM, 1) + " cM");
      });
    });
    return svg;
  }

  // Horizontal layout: one row per chromosome (GEDmatch / DNA Painter style).
  function chartH(res, avail) {
    var W = Math.max(280, Math.min(980, avail)), left = 24, right = 52, rowH = 22, top = 6, sc = (W - left - right) / CHR[0].len;
    var Hh = top + CHR.length * rowH + 4;
    var svg = h("svg:svg", { class: "pd-chart pd-chart--h", width: W, height: Hh, viewBox: "0 0 " + W + " " + Hh, role: "img", "aria-label": "Shared segments on each chromosome" });
    function rect(a, title) { var r = h("svg:rect", a); if (title) r.append(h("svg:title", {}, [title])); svg.append(r); }
    CHR.forEach(function (c, i) {
      var y = top + i * rowH, r = res[c.chr];
      var sum = r.segs.reduce(function (a, g) { return a + g.cM; }, 0);
      svg.append(h("svg:text", { x: left - 6, y: y + 11, class: "pd-chr pd-chr--h" }, [c.chr]));
      rect({ x: left, y: y + 2, width: c.len * sc, height: 10, rx: 5, class: "pd-chrom" });
      r.blocks.forEach(function (b) { rect({ x: left + b.s * sc, y: y + 2, width: Math.max(0.6, (b.e - b.s) * sc), height: 10, class: "pd-" + b.type }); });
      rect({ x: left + c.cs * sc, y: y + 2, width: (c.ce - c.cs) * sc, height: 10, class: "pd-cen" });
      r.segs.forEach(function (g) {
        rect({ x: left + g.s * sc, y: y + 14, width: (g.e - g.s) * sc, height: 5, rx: 2, class: "pd-seg" + (g.fullFrac > 0.5 ? " pd-seg--full" : "") },
          "chr" + c.chr + ": " + fmt(g.s / 1e6, 1) + "–" + fmt(g.e / 1e6, 1) + " Mb · " + fmt(g.cM, 1) + " cM");
      });
      svg.append(h("svg:text", { x: W - 4, y: y + 12, class: "pd-cm pd-cm--h" }, [sum ? fmt(sum) + " cM" : "·"]));
    });
    return svg;
  }

  var current = null;
  function orientation(root) {
    var on = root.querySelector('[data-seg="orient"] [aria-pressed="true"]');
    return on ? on.value : "v";
  }
  // Both layouts are drawn at the width available, so nothing scrolls
  // sideways. Vertical needs 16 px per chromosome; below that it would be
  // unreadable, so narrow screens get the horizontal layout.
  function drawChart(root) {
    if (!current) return;
    var wrap = root.querySelector("[data-pd=chart]");
    var avail = wrap.clientWidth || 600;
    var vertical = orientation(root) === "v" && avail >= CHR.length * 16 + 10;
    var note = root.querySelector("[data-pd=narrow]");
    if (note) note.hidden = vertical || orientation(root) === "h";
    fill(wrap, [vertical ? chart(current, avail) : chartH(current, avail)]);
  }

  function render(root, key) {
    seed = 11; // same blocks each time a pair is shown
    var pair = PAIRS[key], res = compare(pair);
    var all = [], total = 0, full = 0, xcM = 0, sites = 0;
    CHR.forEach(function (c) {
      res[c.chr].blocks.forEach(function (b) { sites += b.n; });
      res[c.chr].segs.forEach(function (g) { g.chr = c.chr; if (c.chr === "X") xcM += g.cM; else { total += g.cM; full += g.cM * g.fullFrac; all.push(g); } });
    });
    all.sort(function (a, b) { return b.cM - a.cM; });
    var q = function (s) { return root.querySelector("[data-pd=" + s + "]"); };
    fill(q("title"), [pair.title]);
    fill(q("files"), pair.files.map(function (f) { return h("li", {}, [f]); }));
    fill(q("total"), [fmt(total) + " cM ", small(fmt(100 * total / 3540, 1) + "% of the autosomes")]);
    fill(q("segs"), [String(all.length) + " ", small("longest " + (all[0] ? fmt(all[0].cM, 1) + " cM" : "–"))]);
    fill(q("full"), [fmt(full) + " cM ", small("both copies match: high for full siblings, near zero for cousins")]);
    fill(q("x"), [fmt(xcM) + " cM ", small("shown, not in the total")]);
    fill(q("sites"), [fmt(sites) + " ", small(pair.dens > 100 ? "two genomes overlap almost everywhere" : "only the positions the kit tests")]);
    var g = guesses(total, full);
    fill(q("guess"), [h("strong", {}, [g[0]]), g.length > 1 ? h("span", { class: "v2-muted" }, [" · also fits: " + g.slice(1).join(", ")]) : null].filter(Boolean));
    fill(q("truth"), [pair.truth]);
    current = res;
    drawChart(root);
    var rows = all.slice(0, 12).map(function (g) {
      return h("tr", {}, [h("td", { class: "v2-table__main" }, [g.chr]), h("td", { class: "v2-num" }, [fmt(g.s / 1e6, 1)]), h("td", { class: "v2-num" }, [fmt(g.e / 1e6, 1)]),
        h("td", { class: "v2-num" }, [fmt(g.cM, 1)]), h("td", { class: "v2-num pd-col-pos" }, [fmt(g.n)]), h("td", {}, [g.fullFrac > 0.5 ? "Both" : "One"])]);
    });
    fill(q("rows"), rows.length ? rows : [h("tr", {}, [h("td", { colspan: "6", class: "v2-muted" }, ["No segment reaches 7 cM."])])]);
    fill(q("more"), [all.length > 12 ? "and " + (all.length - 12) + " shorter segments in the TSV" : ""]);
  }

  function init() {
    var root = document.querySelector("[data-shared-dna]");
    if (!root) return;
    var start = new URLSearchParams(location.search).get("pair") || root.getAttribute("data-shared-dna");
    root.querySelectorAll("[data-pair]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.pair === start));
      b.addEventListener("click", function () {
        root.querySelectorAll("[data-pair]").forEach(function (o) { o.setAttribute("aria-pressed", String(o === b)); });
        render(root, b.dataset.pair);
      });
    });
    render(root, start);
    // The shared data-seg handler flips aria-pressed on click; redraw after it.
    var seg = root.querySelector('[data-seg="orient"]');
    if (seg) seg.addEventListener("click", function () { setTimeout(function () { drawChart(root); }, 0); });
    var lastW = 0;
    if (window.ResizeObserver) new ResizeObserver(function (entries) {
      var w = Math.round(entries[0].contentRect.width);
      if (w !== lastW) { lastW = w; drawChart(root); }
    }).observe(root.querySelector("[data-pd=chart]"));
  }
  if (document.readyState === "complete") init(); else window.addEventListener("load", init);
})();
