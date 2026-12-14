(function () {
  "use strict";

  var REFRESH_MS = 3000;
  var API = {
    queue: "/api/queue",
    decisions: "/api/decisions",
    checks: "/api/checks",
    since: "/api/since",
    answer: "/api/answer",
    approve: "/api/approve",
    cancel: "/api/cancel",
    dismiss: "/api/checks/dismiss",
    restore: "/api/checks/restore",
    snooze: "/api/inspection/snooze"
  };

  var key = "";
  (function readKey() {
    var hash = location.hash || "";
    if (hash.indexOf("#key=") === 0) {
      key = decodeURIComponent(hash.slice(5));
    }
    if (hash !== "") {
      history.replaceState(null, document.title, location.pathname + location.search);
    }
  })();

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) { node.className = cls; }
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    return node;
  }

  function clear(node) {
    while (node.firstChild) { node.removeChild(node.firstChild); }
  }

  function textOf(value) {
    if (value === undefined || value === null) { return ""; }
    if (typeof value === "string") { return value; }
    if (typeof value === "number" || typeof value === "boolean") { return String(value); }
    try { return JSON.stringify(value, null, 2); } catch (err) { return String(value); }
  }

  function list(value) {
    return Array.isArray(value) ? value : [];
  }

  function showError(message) {
    var banner = document.getElementById("error-banner");
    banner.textContent = "Server error: " + message;
    banner.hidden = false;
  }

  function clearError() {
    var banner = document.getElementById("error-banner");
    banner.hidden = true;
    banner.textContent = "";
  }

  function api(path, payload) {
    var options = { headers: { "X-Board-Key": key }, cache: "no-store" };
    if (payload !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(payload);
    }
    return fetch(path, options).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok) {
          throw new Error((data && data.error) || ("request failed with status " + response.status));
        }
        if (data && data.error) { throw new Error(data.error); }
        return data;
      });
    });
  }

  function post(path, payload, button) {
    if (button) { button.disabled = true; }
    api(path, payload)
      .then(function () { clearError(); return fetchAll(); })
      .catch(function (err) { showError(err.message || String(err)); })
      .then(function () { if (button) { button.disabled = false; } });
  }

  var COLUMNS = [
    { key: "ready", label: "Ready", states: ["pending", "ready"] },
    { key: "running", label: "Running", states: ["running"] },
    { key: "delivered", label: "Delivered and gated", states: ["delivered", "gated"] },
    { key: "merged", label: "Merged", states: ["merged", "succeeded"] },
    { key: "parked", label: "Parked, held and waiting on you", states: ["proposed", "waiting_for_answer", "parked", "held", "failed", "cancelled"] }
  ];

  function columnFor(state) {
    var name = String(state || "").toLowerCase();
    for (var i = 0; i < COLUMNS.length; i += 1) {
      if (COLUMNS[i].states.indexOf(name) !== -1) { return COLUMNS[i].key; }
    }
    return "parked";
  }

  function renderTask(task) {
    var group = columnFor(task.state);
    var card = el("div", "card state-" + group);
    card.appendChild(el("span", "id", "Task " + (textOf(task.id) || "(no id)")));
    card.appendChild(el("span", "title", textOf(task.title) || "(untitled)"));
    var route = textOf(task.route) || "none";
    var round = (task.round === undefined || task.round === null) ? "—" : textOf(task.round);
    card.appendChild(el("span", "meta", "Route: " + route + " · Round: " + round));
    card.appendChild(el("span", "state-text", "State: " + (textOf(task.state) || "unknown")));
    if (task.decision) { card.appendChild(el("span", "meta", "Decision: " + textOf(task.decision))); }
    if (task.routingDecision && typeof task.routingDecision === "object") {
      var rd = task.routingDecision;
      var routeLabel = rd.chosen
        ? textOf(rd.chosen.route || rd.chosen.harness)
        : (rd.abstained ? "abstained (" + textOf(rd.abstained.code) + ")" : "none");
      var parts = ["Routing: " + routeLabel];
      if (Array.isArray(rd.skipped) && rd.skipped.length) {
        parts.push("skipped " + rd.skipped.map(function (item) {
          return textOf(item.route) + " (" + list(item.skipReasons).join(",") + ")";
        }).join(", "));
      }
      if (rd.groupId) { parts.push("group " + textOf(rd.groupId).slice(0, 8)); }
      card.appendChild(el("span", "meta", parts.join(" · ")));
    }
    var deps = list(task.dependsOn).map(textOf).filter(function (dep) { return dep !== ""; });
    card.appendChild(el("span", "deps", "Depends on: " + (deps.length ? deps.join(", ") : "nothing")));
    if (task.reason) { card.appendChild(el("span", "deps", "Reason: " + textOf(task.reason))); }
    return card;
  }

  function renderBoard(data) {
    var holder = document.getElementById("board-columns");
    clear(holder);
    var tasks = list(data && data.tasks);
    var meta = document.getElementById("board-meta");
    var parts = [];
    if (data && data.queueId) { parts.push("Queue " + textOf(data.queueId)); }
    if (data && data.base) { parts.push("Base " + textOf(data.base)); }
    parts.push(tasks.length + (tasks.length === 1 ? " task" : " tasks"));
    meta.textContent = parts.join(" · ");

    COLUMNS.forEach(function (column) {
      var card = el("div", "column");
      var count = tasks.filter(function (task) { return columnFor(task.state) === column.key; }).length;
      var heading = el("h2", null, column.label + " ");
      heading.appendChild(el("span", "count", "(" + count + ")"));
      card.appendChild(heading);
      tasks.forEach(function (task) {
        if (columnFor(task.state) === column.key) { card.appendChild(renderTask(task)); }
      });
      if (count === 0) { card.appendChild(el("p", "empty", "Nothing here.")); }
      holder.appendChild(card);
    });
  }

  function truncate(value, limit) {
    var text = textOf(value);
    if (text.length <= limit) { return text; }
    return text.slice(0, limit - 1) + "…";
  }

  function renderGraph(data) {
    var holder = document.getElementById("graph-holder");
    clear(holder);
    var tasks = list(data && data.tasks);
    var drawable = tasks.filter(function (task) { return task && task.id; });
    if (drawable.length === 0) {
      holder.appendChild(el("p", "empty", "No tasks to draw."));
      return;
    }
    var byId = {};
    drawable.forEach(function (task) { byId[textOf(task.id)] = task; });
    var depth = {};
    function depthOf(id, seen) {
      if (Object.prototype.hasOwnProperty.call(depth, id)) { return depth[id]; }
      if (seen[id]) { return 0; }
      seen[id] = true;
      var deps = list((byId[id] || {}).dependsOn);
      var best = -1;
      deps.forEach(function (dep) {
        var name = textOf(dep);
        if (name !== "") { best = Math.max(best, depthOf(name, seen)); }
      });
      depth[id] = best + 1;
      delete seen[id];
      return depth[id];
    }
    drawable.forEach(function (task) { depthOf(textOf(task.id), {}); });

    var byDepth = {};
    var maxDepth = 0;
    drawable.forEach(function (task) {
      var level = depth[textOf(task.id)] || 0;
      maxDepth = Math.max(maxDepth, level);
      if (!byDepth[level]) { byDepth[level] = []; }
      byDepth[level].push(task);
    });

    var cellW = 190;
    var cellH = 76;
    var width = 40 + (maxDepth + 1) * cellW;
    var height = 40;
    Object.keys(byDepth).forEach(function (level) {
      height = Math.max(height, 40 + byDepth[level].length * cellH);
    });

    var ns = "http" + ":" + "//www.w3.org/2000/svg";
    function svg(tag, attrs) {
      var node = document.createElementNS(ns, tag);
      Object.keys(attrs || {}).forEach(function (name) { node.setAttribute(name, String(attrs[name])); });
      return node;
    }

    var root = svg("svg", { viewBox: "0 0 " + width + " " + height, width: width, height: height, role: "img" });
    root.appendChild(svg("title", {})).textContent = "Task dependency graph";
    var caption = svg("text", { x: 12, y: 18, class: "graph-caption" });
    caption.textContent = "Arrows point at each dependency";
    root.appendChild(caption);

    var defs = svg("defs", {});
    var marker = svg("marker", {
      id: "graph-arrow", viewBox: "0 0 10 10", refX: "9", refY: "5",
      markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse"
    });
    marker.appendChild(svg("path", { d: "M 0 0 L 10 5 L 0 10 z", class: "graph-arrow" }));
    defs.appendChild(marker);
    root.appendChild(defs);

    var NODE_H = 56;
    var pos = {};
    var layerTop = {};
    Object.keys(byDepth).forEach(function (level) {
      byDepth[level].forEach(function (task, index) {
        var x = 30 + Number(level) * cellW;
        var y = 34 + index * cellH;
        pos[textOf(task.id)] = { x: x, y: y, level: Number(level) };
        if (layerTop[level] === undefined || y < layerTop[level]) { layerTop[level] = y; }
      });
    });

    function edgePath(from, to) {
      var x1 = from.x;
      var y1 = from.y + NODE_H / 2;
      var x2 = to.x + 150;
      var y2 = to.y + NODE_H / 2;
      var mid = (x1 + x2) / 2;
      if (from.level - to.level > 1) {
        /* The edge skips a layer: a straight line would cut through the nodes
           in between, so route it up through the gap beside the column and
           bow a quadratic curve clear above every node in between. */
        var top = Math.min(y1, y2);
        for (var level = to.level + 1; level < from.level; level += 1) {
          if (layerTop[level] !== undefined) { top = Math.min(top, layerTop[level]); }
        }
        var lift = top - 26;
        var gap = 10;
        return "M " + x1 + " " + y1 +
          " L " + (x1 - gap) + " " + y1 +
          " L " + (x1 - gap) + " " + lift +
          " Q " + mid + " " + (lift - 10) + " " + (x2 + gap) + " " + lift +
          " L " + (x2 + gap) + " " + y2 +
          " L " + x2 + " " + y2;
      }
      return "M " + x1 + " " + y1 + " C " + mid + " " + y1 + ", " + mid + " " + y2 + ", " + x2 + " " + y2;
    }

    drawable.forEach(function (task) {
      var from = pos[textOf(task.id)];
      list(task.dependsOn).forEach(function (dep) {
        var to = pos[textOf(dep)];
        if (!from || !to) { return; }
        var path = svg("path", {
          class: "graph-edge",
          d: edgePath(from, to),
          "marker-end": "url(#graph-arrow)"
        });
        root.appendChild(path);
      });
    });

    drawable.forEach(function (task) {
      var point = pos[textOf(task.id)];
      if (!point) { return; }
      var group = columnFor(task.state);
      var rect = svg("rect", {
        x: point.x, y: point.y, width: 150, height: NODE_H, rx: 6,
        class: "graph-node state-" + group
      });
      root.appendChild(rect);
      var first = svg("text", { x: point.x + 7, y: point.y + 16, class: "graph-label" });
      first.textContent = truncate(task.id, 22);
      root.appendChild(first);
      var second = svg("text", { x: point.x + 7, y: point.y + 31, class: "graph-label" });
      second.textContent = truncate(task.title || "", 26);
      root.appendChild(second);
      var third = svg("text", { x: point.x + 7, y: point.y + 47, class: "graph-label graph-state" });
      third.textContent = truncate(task.state || "unknown", 24);
      root.appendChild(third);
    });

    holder.appendChild(root);
  }

  function renderDecisions(data) {
    var holder = document.getElementById("decisions-list");
    clear(holder);
    var decisions = list(data && data.decisions);
    if (decisions.length === 0) {
      holder.appendChild(el("p", "empty", "No open decisions."));
      return;
    }
    decisions.forEach(function (decision) {
      var panel = el("section", "panel");
      panel.appendChild(el("h2", null, textOf(decision.title) || textOf(decision.taskId) || "Decision"));
      if (decision.taskId) { panel.appendChild(el("p", "muted", "Task: " + textOf(decision.taskId))); }
      if (decision.reason) { panel.appendChild(el("p", null, textOf(decision.reason))); }
      if (decision.evidence !== undefined && decision.evidence !== null && textOf(decision.evidence) !== "") {
        panel.appendChild(el("h3", null, "Evidence"));
        panel.appendChild(el("pre", "evidence", textOf(decision.evidence)));
      }
      if (decision.recommendation) {
        panel.appendChild(el("h3", null, "Recommendation"));
        panel.appendChild(el("p", "recommendation", textOf(decision.recommendation)));
      }
      var options = list(decision.options);
      if (options.length) {
        var actions = el("div", "actions");
        options.forEach(function (option) {
          var button = el("button", null, textOf(option));
          button.type = "button";
          button.addEventListener("click", function () {
            post(API.answer, { taskId: decision.taskId, choice: option }, button);
          });
          actions.appendChild(button);
        });
        panel.appendChild(actions);
      }
      if (typeof decision.unblocks === "number") {
        panel.appendChild(el("p", "muted", "Unblocks " + decision.unblocks + " task(s)."));
      }
      holder.appendChild(panel);
    });
  }

  function actionButton(label, path, payload, primary) {
    var button = el("button", primary ? "primary" : null, label);
    button.type = "button";
    button.addEventListener("click", function () { post(path, payload, button); });
    return button;
  }

  function existingCheckLine(item) {
    if (!item || typeof item !== "object") { return textOf(item); }
    var tool = textOf(item.tool) || textOf(item.key) || "check";
    var kind = textOf(item.kind);
    var source = textOf(item.source);
    var line = tool;
    if (kind) { line += " (" + kind + ")"; }
    if (source) { line += " - from " + source; }
    return line;
  }

  function renderChecks(data) {
    var holder = document.getElementById("checks-body");
    clear(holder);
    var report = (data && data.report) || {};

    var suggestions = el("section", "panel");
    suggestions.appendChild(el("h2", null, "Suggestions"));
    var suggestionItems = list(report.suggestions);
    if (suggestionItems.length === 0) {
      suggestions.appendChild(el("p", "empty", "No suggestions."));
    }
    suggestionItems.forEach(function (item) {
      var row = el("div", "card");
      row.appendChild(el("span", "badge " + String(item.priority || "").toLowerCase(), textOf(item.priority) || "normal"));
      row.appendChild(el("span", "title", textOf(item.title) || textOf(item.key)));
      if (item.why) { row.appendChild(el("p", "muted", textOf(item.why))); }
      if (item.next) { row.appendChild(el("p", "muted", "Next: " + textOf(item.next))); }
      if (item.dismissed) { row.appendChild(el("span", "badge", "dismissed")); }
      var actions = el("div", "actions");
      var target = item.dismissed ? API.restore : API.dismiss;
      actions.appendChild(actionButton(item.dismissed ? "Restore" : "Dismiss", target, { key: item.key }));
      row.appendChild(actions);
      suggestions.appendChild(row);
    });
    if (report.hidden) {
      suggestions.appendChild(el("p", "muted", "More suggestions are hidden until the queue changes."));
    }
    holder.appendChild(suggestions);

    var existing = el("section", "panel");
    existing.appendChild(el("h2", null, "Existing checks"));
    var existingItems = list(report.existing);
    if (existingItems.length === 0) {
      existing.appendChild(el("p", "empty", "No checks recorded."));
    }
    existingItems.forEach(function (item) {
      existing.appendChild(el("p", null, existingCheckLine(item)));
    });
    holder.appendChild(existing);

    var guards = el("section", "panel");
    guards.appendChild(el("h2", null, "Guards"));
    var guardItems = list(data && data.guards);
    if (guardItems.length === 0) {
      guards.appendChild(el("p", "empty", "No guards registered."));
    }
    guardItems.forEach(function (guard) {
      var row = el("div", "card");
      row.appendChild(el("span", "title", textOf(guard.title) || textOf(guard.id)));
      row.appendChild(el("span", "state-text", textOf(guard.kind) + " · " + textOf(guard.state)));
      if (guard.explanation) { row.appendChild(el("p", "muted", textOf(guard.explanation))); }
      var measures = guard.measures && typeof guard.measures === "object" ? guard.measures : {};
      var measureKeys = Object.keys(measures);
      if (measureKeys.length) {
        var measureLine = measureKeys.map(function (name) {
          return name + ": " + textOf(measures[name]);
        }).join(" · ");
        row.appendChild(el("p", "guard-measures", measureLine));
      }
      guards.appendChild(row);
    });
    holder.appendChild(guards);

    var repeated = el("section", "panel");
    repeated.appendChild(el("h2", null, "Open repeated failures"));
    var repeatedItems = list(data && data.repeated);
    if (repeatedItems.length === 0) {
      repeated.appendChild(el("p", "empty", "No repeated failures are open."));
    }
    repeatedItems.forEach(function (item) {
      var row = el("div", "card");
      row.appendChild(el("span", "id", "Task " + textOf(item.taskId)));
      row.appendChild(el("span", "title", textOf(item.title) || "(untitled)"));
      row.appendChild(el("span", "meta", "State: " + (textOf(item.state) || "unknown") + " · Source: " + (textOf(item.source) || "unknown")));
      var actions = el("div", "actions");
      actions.appendChild(actionButton("Approve", API.approve, { taskId: item.taskId }, true));
      actions.appendChild(actionButton("Cancel", API.cancel, { taskId: item.taskId }));
      actions.appendChild(actionButton("Snooze", API.snooze, { taskId: item.taskId, days: 14 }));
      row.appendChild(actions);
      repeated.appendChild(row);
    });
    holder.appendChild(repeated);

    var didNotHold = el("section", "panel");
    didNotHold.appendChild(el("h2", null, "Guards that did not hold"));
    var didNotHoldItems = list(data && data.didNotHold);
    if (didNotHoldItems.length === 0) {
      didNotHold.appendChild(el("p", "empty", "Every guard held."));
    }
    didNotHoldItems.forEach(function (item) {
      var row = el("div", "card");
      row.appendChild(el("span", "title", textOf(item.title) || textOf(item.guardId)));
      if (item.matched) { row.appendChild(el("p", "muted", "Matched: " + textOf(item.matched))); }
      if (item.incidents !== undefined && item.incidents !== null) {
        row.appendChild(el("p", "muted", "Incidents: " + textOf(item.incidents)));
      }
      didNotHold.appendChild(row);
    });
    holder.appendChild(didNotHold);
  }

  function renderSince(data) {
    var holder = document.getElementById("since-body");
    var body = (data && typeof data.text === "string") ? data.text : "";
    if (body === "") { body = textOf(data && data.report); }
    holder.textContent = body || "Nothing has happened since you left.";
  }

  function fetchAll() {
    if (document.hidden) { return Promise.resolve(); }
    var failures = 0;
    function fail(err) {
      failures += 1;
      showError((err && err.message) || String(err));
    }
    var jobs = [
      api(API.queue).then(function (data) { renderBoard(data); renderGraph(data); }),
      api(API.decisions).then(renderDecisions),
      api(API.checks).then(renderChecks),
      api(API.since).then(renderSince)
    ];
    return Promise.all(jobs.map(function (job) { return job.catch(fail); })).then(function () {
      if (failures === 0) { clearError(); }
    });
  }

  var VIEWS = ["board", "graph", "decisions", "checks", "since"];
  function showView(name) {
    VIEWS.forEach(function (view) {
      var selected = view === name;
      document.getElementById("tab-" + view).setAttribute("aria-selected", selected ? "true" : "false");
      document.getElementById("view-" + view).hidden = !selected;
    });
  }

  VIEWS.forEach(function (view) {
    document.getElementById("tab-" + view).addEventListener("click", function () { showView(view); });
  });

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) { fetchAll(); }
  });

  setInterval(function () {
    if (!document.hidden) { fetchAll(); }
  }, REFRESH_MS);

  fetchAll();
})();
