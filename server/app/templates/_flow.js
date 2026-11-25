// Activity flow (docs/prd/activity-flow.md P2-P6, A3): people -> agents -> models -> tickets on a canvas, replayed
// over the filter range from the embedded flow-data. Plain JavaScript (no template syntax), included by
// dashboard.html. Labels are user-controlled: the DOM is built with textContent only.
(function () {
  "use strict";
  var source = document.getElementById("flow-data"), cv = document.getElementById("flowChart");
  if (!source || !cv) return;
  var ctx = cv.getContext("2d");
  if (!ctx) return;
  var data;
  try { data = JSON.parse(source.textContent); } catch (e) { return; }
  var scroller = cv.parentElement;
  var playBtn = document.getElementById("flow-play"), speedSel = document.getElementById("flow-speed"),
      scrub = document.getElementById("flow-scrub"), clockEl = document.getElementById("flow-clock"),
      topInput = document.getElementById("flow-top"), openLink = document.getElementById("flow-open"),
      peopleRows = document.getElementById("flow-people-rows");
  if (!playBtn || !speedSel || !scrub || !clockEl || !topInput || !openLink || !peopleRows) return;

  var B = data.buckets, PEOPLE = data.people.length;
  var REPLAY_SECONDS = 60, PULSE_MS = 2000, PULSES_PER_SECOND = 40, FLASH_MS = 600, MIN_SLOT = 14;
  var KNOWN_AGENTS = new Set(["claude", "codex", "opencode"]);
  var TOP_KEY = "flow-top";
  var motion = matchMedia("(prefers-reduced-motion: reduce)");

  // ---------- format (as the server's `tokens` and `usd` filters) ----------
  function fmtTok(n) {
    n = Math.trunc(n || 0);
    return n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "K" : String(n);
  }
  function fmtUsd(n) {
    return "$" + (n || 0).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  var startMs = Date.parse(data.start + "T00:00:00Z"), endMs = Date.parse(data.end + "T00:00:00Z") + 86400000;
  function clockText(t) {
    // The end of the range reads as its last minute, not as midnight of the next day.
    var d = new Date(Math.min(endMs - 60000, startMs + t * (endMs - startMs) / B)), iso = d.toISOString();
    return iso.slice(0, 10) + " " + iso.slice(11, 16) + " UTC";
  }

  // ---------- state ----------
  var st = { now: B, playing: false, speed: 1, top: Math.min(10, PEOPLE), hover: null, pin: null,
             w: 0, h: 0, mx: -1, my: -1 };
  var pulses = [], flash = new Map(), allowance = PULSES_PER_SECOND;

  // Events in time order, spread inside their bucket so a bucket's pulses don't all start at once.
  var events = [];
  (function () {
    var i = 0, raw = data.events;
    while (i < raw.length) {
      var j = i;
      while (j < raw.length && raw[j][0] === raw[i][0]) j++;
      for (var k = i; k < j; k++) {
        var e = raw[k];
        events.push({ t: e[0] + (k - i + 0.5) / (j - i), p: e[1], a: e[2], m: e[3], k: e[4], tokens: e[5],
                      cost: e[6], calls: e[7], nodes: null, links: null });
      }
      i = j;
    }
  })();

  // The model column is coloured by the agent that spent the most tokens on each model.
  var modelAgent = (function () {
    var best = data.models.map(function () { return new Map(); });
    events.forEach(function (e) { best[e.m].set(e.a, (best[e.m].get(e.a) || 0) + e.tokens); });
    return best.map(function (m) {
      var top = -1, max = -1;
      m.forEach(function (v, a) { if (v > max) { max = v; top = a; } });
      return top;
    });
  })();

  // ---------- folding (P2): the people outside the top N become one "other" node ----------
  var cols = [];   // per column: [{label, kind, ...}] after folding
  var reach = new Map();
  function fold() {
    var n = st.top, people = data.people.slice(0, n).map(function (p, i) {
      return { label: p.label, tokens: p.tokens, cost: p.cost, calls: p.calls, index: i };
    });
    if (PEOPLE > n) {
      var rest = data.people.slice(n), other = { label: "other (" + rest.length + ")", tokens: 0, cost: 0, calls: 0,
                                                  index: n, other: true };
      rest.forEach(function (p) { other.tokens += p.tokens; other.cost += p.cost; other.calls += p.calls; });
      people.push(other);
    }
    cols = [people, data.agents, data.models, data.tickets];
    reach = new Map();
    events.forEach(function (e) {
      var p = Math.min(e.p, n);
      e.nodes = ["0:" + p, "1:" + e.a, "2:" + e.m, "3:" + e.k];
      e.links = [e.nodes[0] + "|" + e.nodes[1], e.nodes[1] + "|" + e.nodes[2], e.nodes[2] + "|" + e.nodes[3]];
      e.nodes.forEach(function (nk) {
        var s = reach.get(nk);
        if (!s) reach.set(nk, s = new Set());
        e.links.forEach(function (lk) { s.add(lk); });
      });
    });
    agg = null;
  }
  function nodeData(key) { var c = +key[0], i = +key.slice(2); return cols[c][i]; }

  // ---------- running totals up to the playhead (incremental while playing forward) ----------
  var agg = null;
  function emptyAgg() { return { upTo: 0, t: 0, node: new Map(), link: new Map() }; }
  // Nodes (mix) also keep their tokens per agent and per model, for the tooltip's top agent and top model.
  function bump(map, key, e, mix) {
    var v = map.get(key);
    if (!v) map.set(key, v = { tokens: 0, cost: 0, calls: 0, agents: mix ? new Map() : null,
                               models: mix ? new Map() : null });
    v.tokens += e.tokens; v.cost += e.cost; v.calls += e.calls;
    if (mix) {
      v.agents.set(e.a, (v.agents.get(e.a) || 0) + e.tokens);
      v.models.set(e.m, (v.models.get(e.m) || 0) + e.tokens);
    }
  }
  function aggregate() {
    if (!agg || st.now < agg.t) agg = emptyAgg();
    while (agg.upTo < events.length && events[agg.upTo].t <= st.now) {
      var e = events[agg.upTo++];
      e.nodes.forEach(function (k) { bump(agg.node, k, e, true); });
      e.links.forEach(function (k) { bump(agg.link, k, e); });
    }
    agg.t = st.now;
    return agg;
  }

  // ---------- colours ----------
  var C = {};
  function readColors() {
    var cs = getComputedStyle(document.documentElement);
    ["bg", "panel", "line", "line-strong", "text", "muted", "dim", "accent", "neutral", "mono",
     "agent-claude", "agent-codex", "agent-opencode"].forEach(function (k) {
      C[k] = cs.getPropertyValue("--" + k).trim();
    });
    if (!C.mono) C.mono = "monospace";
  }
  function agentColor(index) {
    var a = data.agents[index];
    return a && KNOWN_AGENTS.has(a.id) ? C["agent-" + a.id] : C.neutral;
  }
  function nodeColor(key) {
    var c = key[0], i = +key.slice(2);
    return c === "1" ? agentColor(i) : c === "2" ? agentColor(modelAgent[i]) : c === "3" ? C.accent : C.text;
  }

  // ---------- layout (P3, P6) ----------
  var flow = { nodes: new Map(), links: [], byKey: new Map(), scale: 1, narrow: false, nw: 8 };
  // VOLUME_ROOM: past the minimum slots, room for the bands to show volume to scale even in the longest column.
  var PAD_T = 30, PAD_B = 16, VOLUME_ROOM = 200;
  function canvasHeight() {
    var longest = Math.max.apply(null, cols.map(function (c) { return c.length; }));
    return Math.max(380, MIN_SLOT * longest + PAD_T + PAD_B + VOLUME_ROOM);
  }
  // Each node takes its height to scale plus a gap, but at least MIN_SLOT px, so labels never overlap.
  function columnSpace(col, scale, gap) {
    return col.reduce(function (s, n) { return s + Math.max(MIN_SLOT, Math.max(2, n.tokens * scale) + gap); }, 0);
  }
  function layout() {
    var W = st.w, H = st.h, narrow = W < 600, nw = 8, gap = narrow ? 6 : 10, avail = H - PAD_T - PAD_B;
    var padL = narrow ? 74 : W < 1000 ? 150 : 170, padR = narrow ? 80 : W < 1000 ? 190 : 240;
    var xs = [0, 1, 2, 3].map(function (i) { return padL + i * (W - padL - padR - nw) / 3; });
    // The largest scale at which every column fits (the space a column needs grows with the scale).
    var maxTotal = Math.max.apply(null, cols.map(function (c) {
      return c.reduce(function (s, n) { return s + n.tokens; }, 0);
    })) || 1;
    var lo = 0, hi = avail / maxTotal;
    for (var it = 0; it < 40; it++) {
      var mid = (lo + hi) / 2;
      if (cols.every(function (c) { return columnSpace(c, mid, gap) <= avail; })) lo = mid; else hi = mid;
    }
    // On narrow screens the columns are close together: bands no thicker in all than the canvas is wide.
    var scale = Math.min(lo, 0.9 * W / maxTotal);
    flow = { nodes: new Map(), links: [], byKey: new Map(), scale: scale, narrow: narrow, nw: nw, xs: xs,
             padL: padL, padR: padR };
    cols.forEach(function (col, c) {
      var y = PAD_T + (avail - columnSpace(col, scale, gap)) / 2;
      col.forEach(function (n, i) {
        var h = Math.max(2, n.tokens * scale), slot = Math.max(MIN_SLOT, h + gap);
        flow.nodes.set(c + ":" + i, { k: c + ":" + i, col: c, x: xs[c], y: y + (slot - h) / 2, h: h, slot: slot,
                                      top: y, out: 0, in: 0 });
        y += slot;
      });
    });
    // Links and their slots inside each node, from the full-period totals.
    var full = new Map();
    events.forEach(function (e) {
      e.links.forEach(function (k, g) {
        var v = full.get(k);
        if (!v) full.set(k, v = { tokens: 0, agent: g === 2 ? modelAgent[e.m] : e.a });
        v.tokens += e.tokens;
      });
    });
    full.forEach(function (v, k) {
      var ends = k.split("|"), src = flow.nodes.get(ends[0]), dst = flow.nodes.get(ends[1]);
      if (src && dst) flow.links.push({ k: k, src: src, dst: dst, full: v.tokens * scale, agent: v.agent });
    });
    flow.links.slice().sort(function (p, q) { return p.dst.y - q.dst.y; })
      .forEach(function (l) { l.sy = l.src.y + l.src.out + l.full / 2; l.src.out += l.full; });
    flow.links.slice().sort(function (p, q) { return p.src.y - q.src.y; })
      .forEach(function (l) { l.ty = l.dst.y + l.dst.in + l.full / 2; l.dst.in += l.full; });
    flow.links.forEach(function (l) { flow.byKey.set(l.k, l); });
  }

  // ---------- drawing ----------
  function setFont(size, weight) { ctx.font = (weight || 400) + " " + size + "px " + C.mono; }
  function text(s, x, y, color, size, align, weight, halo) {
    setFont(size, weight);
    ctx.textAlign = align || "left"; ctx.textBaseline = "middle";
    if (halo) {   // keeps a label readable where it crosses the bands
      ctx.strokeStyle = C.panel; ctx.lineWidth = 3; ctx.lineJoin = "round"; ctx.strokeText(s, x, y);
    }
    ctx.fillStyle = color; ctx.fillText(s, x, y);
  }
  // Fits `s` into `max` px at the current font, with an ellipsis; tickets keep their end (the ticket number).
  function fit(s, max, keepEnd) {
    if (max <= 0) return "";
    if (ctx.measureText(s).width <= max) return s;
    var lo = 0, hi = s.length;
    while (lo < hi) {
      var mid = (lo + hi + 1) >> 1, t = keepEnd ? "…" + s.slice(s.length - mid) : s.slice(0, mid) + "…";
      if (ctx.measureText(t).width <= max) lo = mid; else hi = mid - 1;
    }
    return lo ? (keepEnd ? "…" + s.slice(s.length - lo) : s.slice(0, lo) + "…") : "";
  }
  function shortLabel(key) {
    var n = nodeData(key), label = n.label;
    if (!flow.narrow) return label;
    if (key[0] === "0" && !n.other) { var at = label.lastIndexOf("@"); return at > 0 ? label.slice(0, at) : label; }
    if (key[0] === "2") return label.replace(/^claude-/, "");
    return label;
  }
  function bez(x0, y0, x1, y1, s) {
    var xm = (x0 + x1) / 2, u = 1 - s;
    return [u * u * u * x0 + 3 * u * u * s * xm + 3 * u * s * s * xm + s * s * s * x1,
            u * u * u * y0 + 3 * u * u * s * y0 + 3 * u * s * s * y1 + s * s * s * y1];
  }
  function ease(s) { return s < 0.5 ? 2 * s * s : 1 - Math.pow(-2 * s + 2, 2) / 2; }
  function focus() { return st.pin || st.hover; }
  function lit(linkKey) { var f = focus(); return !f || (reach.get(f) || new Set()).has(linkKey); }
  function eventLit(e) { var f = focus(); return !f || e.nodes.indexOf(f) >= 0; }
  function sharesPath(k) {
    var f = focus();
    if (!f) return true;
    var a = reach.get(f), b = reach.get(k);
    if (!a || !b) return false;
    var hit = false;
    b.forEach(function (x) { if (a.has(x)) hit = true; });
    return hit;
  }
  function band(l, x0, x1, width) {
    ctx.lineWidth = Math.max(1, width);
    ctx.beginPath(); ctx.moveTo(x0, l.sy); ctx.bezierCurveTo((x0 + x1) / 2, l.sy, (x0 + x1) / 2, l.ty, x1, l.ty);
    ctx.stroke();
  }
  function draw(now, a) {
    var nw = flow.nw, narrow = flow.narrow, f = focus();
    ctx.clearRect(0, 0, st.w, st.h);
    var heads = narrow ? ["person", "agent", "model", "ticket"] : ["people", "agents", "models", "tickets"];
    heads.forEach(function (h, c) {
      var align = c === 0 ? "right" : "left", x = c === 0 ? flow.xs[0] + nw : flow.xs[c];
      text(h.toUpperCase(), x, 14, C.muted, 10, align, 600);
    });
    ctx.lineCap = "butt";
    flow.links.forEach(function (l) {
      var x0 = l.src.x + nw, x1 = l.dst.x, on = lit(l.k);
      ctx.strokeStyle = agentColor(l.agent);
      ctx.globalAlpha = on ? 0.1 : 0.04;           // ghost: the whole period through this link
      band(l, x0, x1, l.full);
      var cum = a.link.get(l.k);
      if (cum) {                                    // solid: what the replay has reached
        ctx.globalAlpha = on ? (f ? 0.6 : 0.38) : 0.06;
        band(l, x0, x1, cum.tokens * flow.scale);
      }
    });
    ctx.globalAlpha = 1;
    var midRoom = (flow.xs[1] - flow.xs[0]) - nw - 14;
    flow.nodes.forEach(function (n) {
      var cum = a.node.get(n.k), fl = flash.get(n.k), dimmed = f && f !== n.k && !sharesPath(n.k);
      var color = nodeColor(n.k), emph = f === n.k;
      ctx.globalAlpha = dimmed ? 0.3 : 1;
      ctx.fillStyle = C.line; ctx.fillRect(n.x, n.y, nw, n.h);
      ctx.fillStyle = color; ctx.fillRect(n.x, n.y, nw, Math.min(n.h, (cum ? cum.tokens : 0) * flow.scale));
      if (fl !== undefined && now >= fl && now - fl < FLASH_MS) {
        ctx.globalAlpha = (1 - (now - fl) / FLASH_MS) * 0.8;
        ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.strokeRect(n.x - 3, n.y - 3, nw + 6, n.h + 6);
      }
      // Text stays at full alpha (4.5:1 on --panel): a dimmed node's label is shown in --muted instead.
      ctx.globalAlpha = 1;
      var label = shortLabel(n.k), cy = n.y + n.h / 2, size = narrow ? 10 : 11, weight = emph ? 700 : 400;
      var labelColor = emph ? C.accent : dimmed ? C.muted : C.text, two = !narrow && n.slot >= 26;
      if (n.col === 0 || n.col === 3) {
        var left = n.col === 0, room = (left ? flow.padL : flow.padR) - 12;
        var x = left ? n.x - 8 : n.x + nw + 8, align = left ? "right" : "left";
        var run = cum ? fmtTok(cum.tokens) + (left ? "" : " · " + fmtUsd(cum.cost)) : "—";
        if (two) {
          setFont(size, weight);
          text(fit(label, room, !left), x, cy - 6, labelColor, size, align, weight, true);
          setFont(10);
          text(fit(run, room), x, cy + 7, C.muted, 10, align, weight, true);
        } else {
          // One line: the running total first (it is the moving part), the label in what is left.
          setFont(10);
          var r = narrow ? "" : fit(run, room / 2), rw = r ? ctx.measureText(r + " ").width : 0;
          setFont(size, weight);
          var l2 = fit(label, room - rw, !left);
          if (left) {
            text(l2, x - rw, cy, labelColor, size, "right", weight, true);
            if (r) text(r, x, cy, C.muted, 10, "right", weight, true);
          } else {
            text(l2, x, cy, labelColor, size, "left", weight, true);
            setFont(size, weight);
            if (r) text(r, x + ctx.measureText(l2 + " ").width, cy, C.muted, 10, "left", weight, true);
          }
        }
      } else {
        setFont(narrow ? 9 : 10, weight);
        var shown = fit(label, midRoom);
        n.labelRight = n.x + nw + 5 + ctx.measureText(shown).width;
        text(shown, n.x + nw + 5, cy, labelColor, narrow ? 9 : 10, "left", weight, true);
      }
    });
    ctx.globalAlpha = 1;
    // Pulses ride person -> agent -> model -> ticket in their agent's colour.
    pulses.forEach(function (p) {
      var age = (now - p.born) / PULSE_MS;
      if (age >= 1 || age < 0) return;
      var ls = p.e.links.map(function (k) { return flow.byKey.get(k); });
      if (ls.some(function (l) { return !l; })) return;
      var pos = function (s) {
        var g = Math.min(2, Math.floor(s * 3)), l = ls[g];
        return bez(l.src.x + nw, l.sy, l.dst.x, l.ty, s * 3 - g);
      };
      var r = Math.min(7, 1.8 + Math.sqrt(p.e.tokens) / 90), on = eventLit(p.e);
      ctx.fillStyle = agentColor(p.e.a);
      for (var i = 5; i >= 0; i--) {
        var xy = pos(Math.min(0.999, ease(Math.max(0, age - i * 0.018))));
        ctx.globalAlpha = (on ? 1 : 0.15) * (i ? 0.18 * (6 - i) / 6 : 1);
        ctx.beginPath(); ctx.arc(xy[0], xy[1], i ? r * 0.8 : r, 0, 7); ctx.fill();
      }
    });
    ctx.globalAlpha = 1;
  }

  // ---------- tooltip (P5) ----------
  var tip = document.createElement("div");
  tip.className = "flow-tip"; tip.hidden = true;
  scroller.appendChild(tip);
  var KINDS = ["person", "agent", "model", "ticket"];
  function tipRow(name, value) {
    var row = document.createElement("div"), b = document.createElement("b");
    row.className = "flow-tip-row"; row.textContent = name + " "; b.textContent = value; row.appendChild(b);
    return row;
  }
  function showTip(a) {
    var k = focus();
    if (!k) { tip.hidden = true; return; }
    var n = nodeData(k), c = +k[0];
    var cum = a.node.get(k) || { tokens: 0, cost: 0, calls: 0, agents: new Map(), models: new Map() };
    var top = function (m, list) {
      var best = null, max = -1;
      m.forEach(function (v, key) { if (v > max) { max = v; best = key; } });
      return best === null ? "—" : list[best].label;
    };
    var head = document.createElement("div"), kind = document.createElement("div");
    head.className = "flow-tip-head"; head.textContent = n.label;
    kind.className = "flow-tip-row"; kind.textContent = KINDS[c] + (st.pin === k ? " · pinned" : "");
    var rows = [head, kind, tipRow("tokens", fmtTok(cum.tokens)), tipRow("est. cost", fmtUsd(cum.cost)),
                tipRow("calls", String(cum.calls))];
    if (c !== 1) rows.push(tipRow("top agent", top(cum.agents, data.agents)));
    if (c !== 2) rows.push(tipRow("top model", top(cum.models, data.models)));
    tip.replaceChildren.apply(tip, rows);
    tip.hidden = false;
    var node = flow.nodes.get(k), hovering = st.hover === k;
    var x = hovering ? st.mx : node.x, y = hovering ? st.my : node.y + node.h;
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    tip.style.left = Math.max(4, Math.min(st.w - tw - 4, x + 14)) + "px";
    tip.style.top = Math.max(4, Math.min(st.h - th - 4, y + 14)) + "px";
  }
  function syncOpen() {
    var k = st.pin, url = k && k[0] === "3" ? nodeData(k).url : null;
    if (url) { openLink.href = url; openLink.hidden = false; }
    else { openLink.hidden = true; openLink.removeAttribute("href"); }
  }

  // ---------- frame loop: runs only while something moves ----------
  var pending = false, last = 0, tipAt = 0, tipDirty = true;
  function schedule() { if (!pending) { pending = true; requestAnimationFrame(frame); } }
  function spawn(e, ts) {
    if (motion.matches) return;
    allowance = Math.min(PULSES_PER_SECOND, allowance);
    if (allowance < 1) return;                    // over 40 a second: the bands still count it
    allowance -= 1;
    pulses.push({ e: e, born: ts });
    flash.set(e.nodes[3], ts + PULSE_MS * 0.85);
  }
  function frame(ts) {
    pending = false;
    var dt = last ? Math.min(0.1, (ts - last) / 1000) : 0;
    last = ts;
    allowance += dt * PULSES_PER_SECOND;
    if (st.playing) {
      var prev = st.now;
      st.now = Math.min(B, st.now + dt * (B / REPLAY_SECONDS) * st.speed);
      var from = agg && agg.t === prev ? agg.upTo : events.length;
      for (var i = from; i < events.length && events[i].t <= st.now; i++) spawn(events[i], ts);
      if (st.now >= B) setPlaying(false);
      tipDirty = true;
    }
    while (pulses.length && ts - pulses[0].born > PULSE_MS) pulses.shift();
    var a = aggregate();
    draw(ts, a);
    updateControls();
    if (focus() && (tipDirty && ts - tipAt > 120 || !st.playing)) { tipAt = ts; tipDirty = false; showTip(a); }
    else if (!focus()) tip.hidden = true;
    var flashing = false;
    flash.forEach(function (t, k) { if (ts - t < FLASH_MS) flashing = true; else if (ts - t >= FLASH_MS) flash.delete(k); });
    if (st.playing || pulses.length || flashing) schedule(); else last = 0;
  }
  function updateControls() {
    if (!scrubbing) scrub.value = st.now;
    clockEl.textContent = clockText(st.now);
  }

  // ---------- controls (P4) ----------
  function setPlaying(on) {
    st.playing = on;
    playBtn.textContent = on ? "pause" : "play";
  }
  function seek(t) {
    st.now = Math.max(0, Math.min(B, t));
    pulses.length = 0; flash.clear(); tipDirty = true;
    schedule();
  }
  playBtn.addEventListener("click", function () {
    if (!st.playing && st.now >= B) seek(0);       // play from the end restarts at the start
    setPlaying(!st.playing);
    last = 0; schedule();
  });
  speedSel.addEventListener("change", function () { st.speed = +speedSel.value || 1; });
  st.speed = +speedSel.value || 1;
  scrub.addEventListener("input", function () { seek(+scrub.value); });
  // While the thumb is held, playback doesn't move it; after the drag it follows playback again.
  var scrubbing = false;
  function stopScrub() { scrubbing = false; }
  scrub.addEventListener("pointerdown", function () { scrubbing = true; });
  scrub.addEventListener("pointerup", stopScrub);
  scrub.addEventListener("pointercancel", stopScrub);
  scrub.addEventListener("change", stopScrub);
  window.addEventListener("pointerup", stopScrub);   // released outside the slider

  // ---------- top N people (P2, A2) ----------
  function clampTop(v) { v = Math.round(+v); return isFinite(v) && v >= 1 ? Math.min(PEOPLE, v) : null; }
  function cell(text, num) {
    var td = document.createElement("td");
    if (num) td.className = "num";
    td.textContent = text;
    return td;
  }
  function renderPeopleRows() {
    var rows = cols[0].map(function (n) {
      var tr = document.createElement("tr");
      [cell("person"), cell(n.label), cell(String(n.calls), true), cell(fmtTok(n.tokens), true),
       cell(fmtUsd(n.cost), true)].forEach(function (td) { tr.appendChild(td); });
      return tr;
    });
    peopleRows.replaceChildren.apply(peopleRows, rows);
  }
  function setTop(n, save) {
    if (n === null || n === st.top) return;
    st.top = n;
    if (save) { try { localStorage.setItem(TOP_KEY, String(n)); } catch (e) {} }
    if (st.pin && st.pin[0] === "0") { st.pin = null; syncOpen(); }
    st.hover = null;
    fold(); resize(); renderPeopleRows();
  }
  topInput.addEventListener("input", function () { setTop(clampTop(topInput.value), true); });
  topInput.addEventListener("change", function () {
    var n = clampTop(topInput.value);
    if (n === null) n = st.top;
    topInput.value = n; setTop(n, true);
  });

  // ---------- pointer (P5) ----------
  // A node answers over its bar (±4 px) and its label: people from the left edge to the bar, tickets from the bar
  // to the right edge, agents and models over the label drawn beside the bar.
  function hit(x, y) {
    var found = null;
    flow.nodes.forEach(function (n) {
      if (found) return;
      var left = n.col === 0 ? 0 : n.x - 4;
      var right = n.col === 3 ? st.w : Math.max(n.x + flow.nw + 4, n.labelRight || 0);
      if (x >= left && x <= right && y >= n.top && y < n.top + n.slot) found = n.k;
    });
    return found;
  }
  function pointer(e) { var r = cv.getBoundingClientRect(); st.mx = e.clientX - r.left; st.my = e.clientY - r.top; }
  cv.addEventListener("pointermove", function (e) {
    if (e.pointerType === "touch") return;
    pointer(e);
    var k = hit(st.mx, st.my);
    cv.style.cursor = k ? "pointer" : "";
    if (k !== st.hover) { st.hover = k; tipDirty = true; schedule(); }
    else if (k) { tipDirty = true; schedule(); }  // follow the pointer
  });
  cv.addEventListener("pointerleave", function () { if (st.hover) { st.hover = null; tipDirty = true; schedule(); } });
  var downAt = null;
  cv.addEventListener("pointerdown", function (e) { pointer(e); downAt = [st.mx, st.my]; });
  cv.addEventListener("pointerup", function (e) {
    pointer(e);
    if (downAt && Math.hypot(st.mx - downAt[0], st.my - downAt[1]) < 6) {
      var k = hit(st.mx, st.my);
      st.pin = k && st.pin !== k ? k : null;
      if (e.pointerType === "touch") st.hover = null;   // touch: tap = pin
      syncOpen(); tipDirty = true; schedule();
    }
    downAt = null;
  });
  cv.addEventListener("pointercancel", function () { downAt = null; });
  // Escape releases a pin; without one the key is left alone.
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && st.pin) { st.pin = null; syncOpen(); tipDirty = true; schedule(); }
  });

  // ---------- size and theme ----------
  function resize() {
    var W = scroller.clientWidth, H = canvasHeight();
    if (!W) return;
    // Browsers refuse canvases past 16384 px a side or about 16M pixels: a tall graph trades sharpness for size.
    var dpr = Math.min(window.devicePixelRatio || 1, 16384 / H, Math.sqrt(16e6 / (W * H)));
    cv.style.height = H + "px";
    cv.width = Math.floor(W * dpr); cv.height = Math.floor(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    st.w = W; st.h = H;
    layout(); tipDirty = true; schedule();
  }
  function retheme() { readColors(); tipDirty = true; schedule(); }
  document.addEventListener("themechange", retheme);
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", retheme);
  motion.addEventListener("change", function () { if (motion.matches) { pulses.length = 0; schedule(); } });
  new ResizeObserver(resize).observe(scroller);
  window.addEventListener("resize", resize);   // zoom changes devicePixelRatio

  // ---------- start: at the end of the range, fully drawn, paused ----------
  readColors();
  var saved = null;
  try { saved = localStorage.getItem(TOP_KEY); } catch (e) {}
  var restored = saved === null ? null : clampTop(saved);
  if (restored !== null) { st.top = restored; topInput.value = restored; }
  fold();
  if (restored !== null) renderPeopleRows();
  setPlaying(false);
  resize();
})();
