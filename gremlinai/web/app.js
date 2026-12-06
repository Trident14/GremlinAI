// GremlinAI front end — talks to the FastAPI routes in gremlinai/api/routes.py
// and consumes the event stream defined in gremlinai/events.py.
(() => {
  const $ = (id) => document.getElementById(id);
  let runId = null, ws = null, targetTimer = null;

  function el(tag, props = {}, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v);
    }
    kids.flat().forEach((k) => k != null && e.append(k.nodeType ? k : document.createTextNode(k)));
    return e;
  }
  function logLine(text, cls = "") {
    const box = $("log");
    box.append(el("div", { class: cls }, text));
    box.scrollTop = box.scrollHeight;
  }
  function showErr(msg) { const e = $("err"); e.textContent = msg; e.classList.toggle("show", !!msg); }

  // ── settings drawer ──────────────────────────────────────────────────────
  $("openSettings").onclick = () => { $("drawer").classList.add("open"); $("drawerBackdrop").classList.add("open"); loadInfo(); };
  $("closeSettings").onclick = $("drawerBackdrop").onclick = () => { $("drawer").classList.remove("open"); $("drawerBackdrop").classList.remove("open"); };

  async function loadInfo() {
    try {
      const info = await (await fetch("/api/info")).json();
      $("badge").classList.toggle("bad", !info.has_api_key && info.provider !== "mock");
      $("badge").innerHTML = `<span class="dot"></span> ${info.fast_provider} · ${info.fast_model}`;
      $("providerSelect").value = info.provider;
      $("keyStatus").textContent = info.has_api_key ? "A key is already set for this provider." : "No key set yet for this provider.";
    } catch {
      $("badge").textContent = "Server unreachable";
      $("badge").classList.add("bad");
    }
  }

  $("saveKey").onclick = async () => {
    const provider = $("providerSelect").value, key = $("apiKey").value.trim();
    try {
      const r = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ llm_provider: provider, api_key: key || null }),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "Could not save settings");
      $("apiKey").value = "";
      $("keyStatus").textContent = "Saved.";
      loadInfo();
    } catch (e) { $("keyStatus").textContent = e.message; }
  };

  // ── demo fill ────────────────────────────────────────────────────────────
  $("demoBtn").onclick = async () => {
    try {
      const info = await (await fetch("/api/info")).json();
      $("url").value = info.demo_url || "http://localhost:5001/";
      $("story").value =
        "As a shopper, I can log in, add two items to my cart, and check out so that I receive an order confirmation.\n" +
        "AC1: Valid login takes me to the product page.\n" +
        "AC2: The cart total equals the sum of item prices.\n" +
        "AC3: Invalid email shows a validation error.\n" +
        "AC4: Successful checkout shows an order confirmation.";
      $("user").value = "demo@test.com"; $("pass").value = "pass123";
      const firstRow = $("loadTargets").querySelector(".load-url");
      if (firstRow && !firstRow.value) firstRow.value = $("url").value;
    } catch { showErr("Could not load the demo config."); }
  };

  // ── start a run ──────────────────────────────────────────────────────────
  $("start").onclick = async () => {
    showErr("");
    const username = $("user").value.trim(), password = $("pass").value;
    const auth = (username || password) ? {
      mode: "form", username, login_url: $("loginurl").value.trim() || null, pre_login: $("prelogin").checked,
    } : { mode: "none" };

    $("start").disabled = true;
    try {
      const r = await fetch("/api/runs", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: $("url").value.trim(), story: $("story").value, auth, password, run_mode: "story" }),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Could not start the run");
      $("pass").value = ""; // never kept in the page after sending
      begin(data.run_id);
    } catch (e) { showErr(e.message); $("start").disabled = false; }
  };

  function begin(id) {
    runId = id;
    document.getElementById("setupView").style.display = "none";
    document.getElementById("runView").style.display = "block";
    $("runbar").style.display = "flex";
    $("stage").style.display = "grid";
    $("runurl").textContent = $("url").value;
    $("banner").style.display = "none";
    $("stop").style.display = ""; $("again").style.display = "none";
    $("pauseBtn").style.display = ""; $("resumeBtn").style.display = "none";
    $("liveCard").style.boxShadow = "";
    $("finalCard").style.display = "none";
    $("log").innerHTML = ""; $("steps").innerHTML = "";
    $("frame").style.display = "none"; $("emptyScreen").style.display = "grid"; $("caption").style.display = "none";
    setStatus("planning");
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/runs/${id}`);
    ws.onmessage = (m) => handle(JSON.parse(m.data));
  }

  $("stop").onclick = () => fetch(`/api/runs/${runId}/stop`, { method: "POST" });
  $("pauseBtn").onclick = () => fetch(`/api/runs/${runId}/pause`, { method: "POST" });
  $("resumeBtn").onclick = () => fetch(`/api/runs/${runId}/resume`, { method: "POST" });
  $("again").onclick = () => {
    document.getElementById("setupView").style.display = "block";
    document.getElementById("runView").style.display = "none";
    $("start").disabled = false;
    if (ws) ws.close();
  };

  function setStatus(s) {
    const p = $("status");
    p.className = "pill " + String(s).replace(/ /g, "-");
    p.innerHTML = `<span class="dot"></span>${String(s).replace(/_/g, " ")}`;
  }
  function banner(text, bad) {
    const b = $("banner"); b.textContent = text; b.className = "banner" + (bad ? " bad" : ""); b.style.display = "block";
  }
  const stepEl = (id) => document.querySelector(`[data-step="${id}"]`);

  function showTarget(b) {
    if (!b) return;
    const t = $("target");
    t.style.left = (b[0] / 1280 * 100) + "%"; t.style.top = (b[1] / 800 * 100) + "%";
    t.style.width = (b[2] / 1280 * 100) + "%"; t.style.height = (b[3] / 800 * 100) + "%";
    t.classList.add("on"); clearTimeout(targetTimer); targetTimer = setTimeout(() => t.classList.remove("on"), 1400);
  }

  // ── event handling — matches EventType in gremlinai/events.py exactly ───
  function handle(ev) {
    const d = ev.data || {};
    switch (ev.type) {
      case "plan_created": {
        setStatus("running");
        const ol = $("steps"); ol.innerHTML = "";
        (d.steps || []).forEach((s) => ol.append(el("li", { class: "step", "data-step": s.id },
          el("div", { class: "mark", "aria-hidden": "true" }),
          el("div", {}, el("div", { class: "ins" }, s.instruction), el("div", { class: "exp" }, "Expect: " + s.expected),
            el("div", { class: "ev" }), el("div", { class: "bugs" })))));
        logLine(`Plan ready: ${(d.steps || []).length} steps`, "t");
        break;
      }
      case "step_started": {
        // data is the TestStep itself: {id, criterion_id, instruction, expected}
        let s = stepEl(d.id);
        if (!s) {
          // A live instruction (/instruct) arrives with an id not in the original
          // plan (L1, L2…) — append a row for it on the fly.
          s = el("li", { class: "step", "data-step": d.id },
            el("div", { class: "mark", "aria-hidden": "true" }),
            el("div", {}, el("div", { class: "ins" }, d.instruction || ""), el("div", { class: "exp" }, "Expect: " + (d.expected || "")),
              el("div", { class: "ev" }), el("div", { class: "bugs" })));
          $("steps").append(s);
        }
        s.className = "step running"; s.scrollIntoView({ block: "nearest" });
        logLine(`${d.id}  ${d.instruction || ""}`);
        break;
      }
      case "action_executed": {
        const a = d.action || {};
        const desc = a.type === "type" ? `Type into element ${a.element_idx}` :
                     a.type === "click" ? `Click element ${a.element_idx}` :
                     a.type === "goto" ? `Go to ${a.text}` : (a.type || "Action");
        $("caption").style.display = "block";
        $("caption").replaceChildren(document.createTextNode(desc), a.reasoning ? el("small", {}, a.reasoning) : "");
        showTarget(d.bbox); logLine("   " + desc, "t");
        break;
      }
      case "frame":
        if (d.jpeg_b64) {
          $("frame").src = "data:image/jpeg;base64," + d.jpeg_b64;
          $("frame").style.display = "block"; $("emptyScreen").style.display = "none";
        }
        if (d.url) $("addr").textContent = d.url;
        break;
      case "verdict": {
        const s = stepEl(d.step_id), v = d.verdict || {};
        if (s) {
          s.className = "step " + v.status;
          s.querySelector(".mark").textContent = { pass: "✓", fail: "✕", blocked: "–", unsure: "?" }[v.status] || "";
          s.querySelector(".ev").textContent = v.evidence || "";
        }
        logLine(`${(v.status || "").toUpperCase()}  ${v.evidence || ""}`, { pass: "ok", fail: "no" }[v.status] || "wr");
        break;
      }
      case "bug_logged": {
        const b = d, s = stepEl(b.step_id); if (!s) break;
        const card = el("div", { class: "bug" }, el("strong", {}, `${b.title}`),
          el("div", { class: "meta" }, `${b.severity} severity · ${b.criterion_id || "no criterion"}`));
        if (b.screenshot_annotated) {
          const src = `/runs/${runId}/${b.screenshot_annotated.split("/").pop()}`;
          card.append(el("a", { href: src, target: "_blank", rel: "noopener" }, el("img", { src, alt: `Annotated screenshot for ${b.id}` })));
        }
        const gh = el("button", { class: "btn sm", type: "button" }, "Create GitHub issue");
        gh.onclick = async () => {
          gh.disabled = true;
          const r = await fetch(`/api/bugs/${b.id}/github`, { method: "POST" });
          const rd = await r.json();
          if (r.ok) gh.replaceWith(el("a", { href: rd.issue_url, target: "_blank", rel: "noopener" }, "Issue created"));
          else gh.textContent = rd.detail || "Failed";
        };
        card.append(gh); s.querySelector(".bugs").append(card); logLine(`   Logged bug: ${b.title}`, "no");
        break;
      }
      case "step_finished": {
        // Task-mode live instructions only ever send this event (no separate
        // "verdict" event) — apply it here so "blocked" / the AI's own ask
        // actually shows up instead of being silently ignored.
        if (d.verdict && d.step_id) {
          const s = stepEl(d.step_id), v = d.verdict;
          if (s) {
            s.className = "step " + v.status;
            s.querySelector(".mark").textContent = { pass: "✓", fail: "✕", blocked: "–", unsure: "?", completed: "✓" }[v.status] || "";
            s.querySelector(".ev").textContent = v.evidence || "";
          }
          if (v.status === "blocked") logLine(`BLOCKED  ${v.evidence || ""}`, "wr");
        }
        break;
      }
      case "metrics": {
        const m = d;
        $("metrics").textContent = `${m.fast_calls ?? 0} fast calls, ${m.vision_calls ?? 0} vision calls, avg ${Math.round(m.avg_latency_ms || 0)} ms · cost ${m.total_cost_usd ?? "unknown"} · ${m.provider || ""} ${m.fast_model || ""}`;
        break;
      }
      case "awaiting_user": {
        $("pauseBtn").style.display = "none"; $("resumeBtn").style.display = "";
        banner(`The AI got stuck on step ${d.step_id}: ${d.reason || "it couldn't make progress"}. ` +
               `Use the live controls below to fix it by hand, then click Resume.`, true);
        $("liveCard").style.boxShadow = "0 0 0 2px var(--accent)";
        logLine(`PAUSED (stuck on ${d.step_id}) — fix it manually, then Resume`, "wr");
        break;
      }
      case "run_paused":
        $("pauseBtn").style.display = "none"; $("resumeBtn").style.display = "";
        if (d.reason === "manual") banner("Paused. Use the live controls below, then click Resume.", false);
        logLine("Run paused", "wr");
        break;
      case "run_resumed":
        $("pauseBtn").style.display = ""; $("resumeBtn").style.display = "none";
        $("banner").style.display = "none"; $("liveCard").style.boxShadow = "";
        logLine("Run resumed", "t");
        break;
      case "task_started": logLine("Task started", "t"); break;
      case "task_finished": logLine("Task finished", "t"); break;
      case "run_finished": {
        setStatus(d.status === "cancelled" ? "stopped" : (d.status || "finished"));
        $("stop").style.display = "none"; $("again").style.display = "";
        if (d.status && d.report_path) {
          $("finalCard").style.display = "block";
          const o = $("overall"); o.innerHTML = `<span class="dot"></span>${d.status}`; o.className = "pill " + String(d.status).replace(/ /g, "-");
          $("reportBtn").href = `/api/runs/${runId}/report`;
          $("pdfBtn").href = `/api/runs/${runId}/download/pdf`;
        }
        logLine("Run " + (d.status || "finished"), "t");
        break;
      }
      case "run_error":
        // The server closes the socket right after a run_error, so this is always terminal.
        banner(d.message || d.error || "Something went wrong.", true);
        logLine("ERROR " + (d.message || d.error || ""), "no");
        setStatus("error"); $("stop").style.display = "none"; $("again").style.display = "";
        break;
      case "ping": break;
    }
  }

  // ── security panel ───────────────────────────────────────────────────────
  function secCard(title, bodyNode) {
    return el("div", { class: "sec-card" }, el("h4", {}, title), bodyNode);
  }

  $("runTamper").onclick = async () => {
    const url = $("url").value.trim();
    if (!url) return showErr("Enter a URL first.");
    if (!$("authorized").checked) return showErr("Tick the authorization box before running a security check.");
    showErr("");
    $("runTamper").disabled = true;
    const box = $("secResults"); box.innerHTML = "";
    box.append(el("p", { class: "field-hint" }, "Running tamper check…"));
    try {
      const r = await fetch("/api/security/tamper", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url, confirmed_authorized: true, username: $("user").value.trim(), password: $("pass").value, login_url: $("loginurl").value.trim() || null }),
      });
      const d = await r.json();
      box.innerHTML = "";
      if (!r.ok) { box.append(el("p", { class: "field-hint" }, d.detail || "Scan failed.")); return; }
      const t = d.tamper || {}, ex = d.exposure || {}, rf = d.reflection || {};
      box.append(el("p", { class: "field-hint" }, `${d.flagged} potential issue(s) flagged across 3 checks.`));

      function section(title, findings, note, renderOne) {
        box.append(el("div", { style: "margin-top:12px" }, el("div", { style: "font-weight:650;font-size:13px" }, title)));
        if (!findings.length) box.append(el("p", { class: "field-hint" }, "No findings."));
        findings.forEach((f) => box.append(renderOne(f)));
        if (note) box.append(el("p", { class: "field-hint", style: "margin-top:6px" }, note));
      }
      section(`Request tampering (${t.requests_seen ?? 0} seen, ${t.requests_tampered ?? 0} tampered)`,
        t.findings || [], t.note, (f) => el("div", { class: "finding " + f.verdict },
          el("strong", {}, `${f.verdict === "flag" ? "⚠ " : "✓ "}${f.check.replace(/_/g, " ")}`), " — ",
          el("code", {}, `${f.field}: ${f.original} → ${f.sent}`), el("div", { class: "field-hint", style: "margin-top:4px" }, f.evidence)));
      section("Exposed debug/admin surfaces (detection only, nothing executed)", ex.findings || [], ex.note,
        (f) => el("div", { class: "finding " + f.verdict },
          el("strong", {}, `${f.verdict === "flag" ? "⚠ " : "✓ "}${f.severity}`), " — ", f.evidence));
      section("Unescaped reflection / XSS-shaped probe", rf.findings || [], rf.note,
        (f) => el("div", { class: "finding " + f.verdict }, f.verdict === "flag" ? "⚠ " : "✓ ", f.evidence));
    } catch (e) { box.innerHTML = ""; box.append(el("p", { class: "field-hint" }, e.message)); }
    $("runTamper").disabled = false;
  };

  // ── load-test target rows (one or more endpoints) ───────────────────────
  function addLoadTargetRow(method = "GET", url = "") {
    const row = el("div", { class: "row", style: "margin-bottom:8px" },
      el("select", { class: "load-method", style: "width:80px" },
        el("option", { value: "GET", ...(method === "GET" ? { selected: "selected" } : {}) }, "GET"),
        el("option", { value: "POST", ...(method === "POST" ? { selected: "selected" } : {}) }, "POST")),
      el("input", { type: "url", class: "load-url", placeholder: "https://…/endpoint", value: url, style: "flex:1;min-width:0" }),
      el("button", { class: "btn sm ghost", type: "button", onclick: () => row.remove() }, "✕"));
    $("loadTargets").append(row);
  }
  addLoadTargetRow();   // start with one empty row

  $("addLoadTarget").onclick = () => addLoadTargetRow();

  $("runLoad").onclick = async () => {
    if (!$("authorized").checked) return showErr("Tick the authorization box before running a load check.");
    const rows = [...$("loadTargets").querySelectorAll(".row")];
    const targets = rows.map((r) => ({
      method: r.querySelector(".load-method").value,
      url: r.querySelector(".load-url").value.trim(),
    })).filter((t) => t.url);
    if (!targets.length) {
      const u = $("url").value.trim();
      if (!u) return showErr("Add at least one endpoint, or fill in the website URL above.");
      targets.push({ method: "GET", url: u });
    }
    showErr("");
    $("runLoad").disabled = true;
    const box = $("secResults"); box.innerHTML = "";
    box.append(el("p", { class: "field-hint" }, `Running a capped load check across ${targets.length} endpoint(s)…`));
    try {
      const r = await fetch("/api/security/loadtest", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          targets, confirmed_authorized: true,
          concurrency: parseInt($("loadConcurrency").value, 10) || 10,
          duration_s: parseInt($("loadDuration").value, 10) || 10,
        }),
      });
      const d = await r.json();
      box.innerHTML = "";
      if (!r.ok) { box.append(el("p", { class: "field-hint" }, d.detail || "Load check failed.")); return; }
      const stats = el("div", { class: "loadstats" },
        el("div", {}, el("div", { class: "num" }, d.total_requests), el("div", { class: "lbl" }, "requests")),
        el("div", {}, el("div", { class: "num" }, Math.round(d.error_rate * 100) + "%"), el("div", { class: "lbl" }, "error rate")),
        el("div", {}, el("div", { class: "num" }, d.p50_ms + "ms"), el("div", { class: "lbl" }, "p50")),
        el("div", {}, el("div", { class: "num" }, d.p95_ms + "ms"), el("div", { class: "lbl" }, "p95")));
      box.append(stats);
      if (d.per_endpoint && Object.keys(d.per_endpoint).length > 1) {
        const list = el("div", { style: "margin-top:10px" }, el("div", { style: "font-weight:650;font-size:13px" }, "Per endpoint"));
        for (const [k, v] of Object.entries(d.per_endpoint)) list.append(el("div", { class: "field-hint" }, `${k}: ${v} requests`));
        box.append(list);
      }
      box.append(el("p", { class: "field-hint", style: "margin-top:10px" }, d.note));
    } catch (e) { box.innerHTML = ""; box.append(el("p", { class: "field-hint" }, e.message)); }
    $("runLoad").disabled = false;
  };

  // ── live control: click/type/scroll directly on the browser, or free-form
  //    instructions via /instruct. Both stay available after the run
  //    finishes — the browser session is kept open for exactly this.
  const VIEWPORT_W = 1280, VIEWPORT_H = 800;

  async function sendInteraction(body) {
    if (!runId) return;
    $("liveStatus").textContent = "";
    try {
      const r = await fetch(`/api/runs/${runId}/interact`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const d = await r.json();
      if (!r.ok) { $("liveStatus").textContent = d.detail || "That didn't work."; return; }
      logLine(`   [live] ${body.action}` + (body.text ? ` "${body.text}"` : body.url ? ` ${body.url}` : ""), "t");
    } catch (e) { $("liveStatus").textContent = e.message; }
  }

  $("frame").addEventListener("click", (e) => {
    if (!runId || $("frame").style.display === "none") return;
    const r = $("frame").getBoundingClientRect();
    const x = (e.clientX - r.left) / r.width * VIEWPORT_W;
    const y = (e.clientY - r.top) / r.height * VIEWPORT_H;
    sendInteraction({ action: "click", x, y });
  });
  $("liveScrollUp").onclick = () => sendInteraction({ action: "scroll", delta_x: 0, delta_y: -400 });
  $("liveScrollDown").onclick = () => sendInteraction({ action: "scroll", delta_x: 0, delta_y: 400 });
  $("livePressEnter").onclick = () => sendInteraction({ action: "press", key: "Enter" });
  $("liveTypeBtn").onclick = () => {
    const t = $("liveTypeText").value;
    if (!t) return;
    sendInteraction({ action: "type", text: t });
    $("liveTypeText").value = "";
  };
  $("liveGotoBtn").onclick = () => {
    const u = $("liveGotoUrl").value.trim();
    if (!u) return;
    sendInteraction({ action: "goto", url: u });
    $("liveGotoUrl").value = "";
  };

  $("liveInstructBtn").onclick = async () => {
    const instruction = $("liveInstruction").value.trim();
    if (!instruction || !runId) return;
    const mode = document.querySelector('input[name="liveMode"]:checked').value;
    $("liveInstructBtn").disabled = true;
    $("liveStatus").textContent = "Running…";
    try {
      const r = await fetch(`/api/runs/${runId}/instruct`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ instruction, mode }),
      });
      const d = await r.json();
      $("liveStatus").textContent = r.ok ? "" : (d.detail || "That instruction failed.");
      if (r.ok) $("liveInstruction").value = "";
    } catch (e) { $("liveStatus").textContent = e.message; }
    $("liveInstructBtn").disabled = false;
  };

  loadInfo();
})();
