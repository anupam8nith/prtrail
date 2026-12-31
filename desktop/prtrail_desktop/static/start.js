"use strict";
(function () {
  const $ = (id) => document.getElementById(id);

  // The launch token arrives in the address once and is kept for this window only.
  function takeToken() {
    const m = location.hash.match(/^#t=([\w-]+)$/);
    if (!m) return;
    sessionStorage.setItem("prtrail.desktop.token", m[1]);
    history.replaceState(null, "", location.pathname);
  }
  takeToken();
  window.addEventListener("hashchange", takeToken);

  async function api(path, body) {
    const headers = { "X-Prtrail-Token": sessionStorage.getItem("prtrail.desktop.token") || "" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let res;
    try {
      res = await fetch("/desktop/api/" + path, { method: body === undefined ? "GET" : "POST", headers, body: body === undefined ? undefined : JSON.stringify(body) });
    } catch (e) {
      throw new Error("prtrail's server did not answer. Quit the app and open it again.");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "That did not work (error " + res.status + ").");
    return data;
  }

  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) if (v !== undefined && v !== false) k === "class" ? (n.className = v) : k.startsWith("on") ? n.addEventListener(k.slice(2), v) : n.setAttribute(k, v === true ? "" : v);
    for (const kid of kids) if (kid != null && kid !== false) n.append(kid);
    return n;
  }
  function say(box, message) {
    box.textContent = message || "";
    box.hidden = !message;
  }

  // ---------------------------------------------------------------- what to review
  let kind = "pr";
  let checked = null;       // the form as it was when the cost was checked
  function setKind(k) {
    kind = k;
    $("kind-pr").setAttribute("aria-pressed", String(k === "pr"));
    $("kind-local").setAttribute("aria-pressed", String(k === "local"));
    $("pr-fields").hidden = k !== "pr";
    $("local-fields").hidden = k !== "local";
    changed();
  }
  $("kind-pr").onclick = () => setKind("pr");
  $("kind-local").onclick = () => setKind("local");

  function form() {
    const budget = parseFloat($("budget").value);
    const common = { kind, backend: $("backend").value, effort: $("effort").value, budget: isNaN(budget) ? null : budget };
    return kind === "pr" ? { ...common, link: $("link").value } : { ...common, folder: $("folder").value, base: $("base").value, head: $("head").value };
  }
  function changed() {
    checked = null;
    $("plan").hidden = true;
    $("start").hidden = true;
    $("check").hidden = false;
    $("hint").hidden = false;
    say($("problem"), "");
  }
  $("form").addEventListener("input", (e) => { if (e.target.id !== "only-new") changed(); });

  async function readFolder() {
    if (!$("folder").value.trim()) return;
    try {
      const info = await api("repo", { folder: $("folder").value });
      $("folder").value = info.folder;
      $("branches").replaceChildren(...info.branches.map((b) => el("option", { value: b })));
      $("base").value = info.base;
      $("head").value = info.head;
      changed();
    } catch (e) {
      changed();
      say($("problem"), e.message);
    }
  }
  $("folder").addEventListener("change", readFolder);
  $("browse").onclick = async () => {
    const native = window.pywebview && window.pywebview.api;
    if (!native) return $("folder").focus();
    const path = await native.pick_folder();
    if (path) {
      $("folder").value = path;
      readFolder();
    }
  };

  const money = (n) => "$" + n.toFixed(2);
  const minutes = (s) => { const [a, b] = s.map((x) => Math.max(1, Math.round(x / 60))); return a === b ? a + " min" : a + " to " + b + " min"; };

  function showPlan(p) {
    const num = (label, value) => el("div", {}, el("span", {}, label), el("b", {}, value));
    const where = p.repo + (p.number ? " #" + p.number : "") + (p.base ? ", " + p.head + " into " + p.base : "");
    $("plan").replaceChildren(...[
      el("div", {}, el("b", { class: "title" }, p.title), el("div", { class: "note" }, where)),
      el("div", { class: "nums" },
        num("Estimated cost", money(p.usd[0]) + " to " + money(p.usd[1])), num("Time", minutes(p.seconds)),
        num("Files", String(p.files)), num("Lines of logic", String(p.logic_lines))),
      el("div", { class: "note" }, "Runs on " + p.backend_label + " with " + p.model + ". " +
        (p.backend === "api" ? "Billed to your API key." : "Counts toward your plan's usage limits, not a separate bill.")),
      p.over_budget && el("div", { class: "note warn" }, "The top of that range is over your " + money(p.budget) + " budget. The review stops when it gets there. What it finished is kept, and you can resume it with a higher budget."),
      p.large && el("div", { class: "note" }, "This is a large change. The review will suggest how to split the reading."),
      p.previous && el("label", {}, el("input", { type: "checkbox", id: "only-new", checked: true }), el("span", {}, "You reviewed this pull request before. Review only the new commits and re-check the earlier findings, which costs less."))].filter(Boolean));
    $("plan").hidden = false;
  }

  function busy(button, text) {
    const old = button.textContent;
    button.disabled = true;
    button.textContent = text;
    return () => { button.disabled = false; button.textContent = old; };
  }

  $("form").onsubmit = async (e) => {
    e.preventDefault();
    if ($("check").disabled) return;
    changed();
    const req = form();
    const done = busy($("check"), "Reading the change");
    try {
      const plan = await api("check", req);
      if (JSON.stringify(req) !== JSON.stringify(form())) return;
      checked = req;
      showPlan(plan);
      $("check").hidden = true;
      $("hint").hidden = true;
      $("start").hidden = false;
      $("start").focus();
    } catch (err) {
      say($("problem"), err.message);
    } finally {
      done();
    }
  };

  $("start").onclick = async () => {
    if (!checked) return;
    const only = $("only-new");
    const done = busy($("start"), "Starting");
    try {
      const r = await api("start", { ...checked, update: !!(only && only.checked) });
      location.href = "/#/s/" + encodeURIComponent(r.id) + "/live";
    } catch (err) {
      say($("problem"), err.message);
      done();
    }
  };

  $("demo").onclick = async () => {
    say($("demo-problem"), "");
    const done = busy($("demo"), "Opening the demo");
    try {
      const r = await api("demo", {});
      location.href = "/#/s/" + encodeURIComponent(r.id);
    } catch (err) {
      say($("demo-problem"), err.message);
      done();
    }
  };

  // ---------------------------------------------------------------- setup
  function tool(t) {
    return el("div", { class: "tool " + t.state, "data-tool": t.key }, el("i", { "aria-hidden": "true" }),
      el("b", {}, t.name), el("div", { class: "d" }, t.detail,
        t.fix && el("div", {}, t.fix + " ", t.link && el("a", { href: t.link, target: "_blank", rel: "noreferrer" }, "Download page")),
        t.command && el("div", { class: "cmd" }, t.command),
        t.key === "api" && t.state !== "ok" && keyBox()));
  }
  function keyBox() {
    const input = el("input", { type: "password", placeholder: "sk-ant-...", "aria-label": "Anthropic API key", autocomplete: "off", spellcheck: "false" });
    const problem = el("div", { class: "problem", hidden: true });
    const use = async () => {
      try {
        await api("key", { key: input.value });
        input.value = "";
        loadSetup();
      } catch (e) {
        say(problem, e.message);
      }
    };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") use(); });
    return el("div", {}, el("div", {}, "Paste one to use until you quit the app. It is not saved."), el("div", { class: "keybox" }, input, el("button", { type: "button", class: "btn", onclick: use }, "Use")), problem);
  }
  async function loadSetup() {
    $("setup").setAttribute("aria-busy", "true");
    $("recheck").disabled = true;
    try {
      const s = await api("setup");
      const gap = el("div", { class: "field-l", style: "margin:16px 0 8px" }, "A model, any one of these");
      $("setup-body").replaceChildren(el("p", { class: "setup-sum" + (s.ready ? "" : " subtle"), id: "setup-summary" }, s.summary), ...s.tools.map(tool), gap, ...s.models.map(tool));
      const ready = s.models.filter((m) => m.state === "ok" && m.key !== "fake");
      const keep = $("backend").value;
      $("backend").replaceChildren(el("option", { value: "" }, "First one ready"), ...ready.map((m) => el("option", { value: m.key }, m.name)));
      $("backend").value = ready.some((m) => m.key === keep) ? keep : "";
    } catch (e) {
      $("setup-body").replaceChildren(el("div", { class: "problem" }, e.message));
    } finally {
      $("setup").removeAttribute("aria-busy");
      $("recheck").disabled = false;
    }
  }
  $("recheck").onclick = loadSetup;

  api("defaults").then((d) => { $("budget").value = d.budget; if ([...$("effort").options].some((o) => o.value === d.effort)) $("effort").value = d.effort; }).catch(() => {});
  loadSetup();
})();
