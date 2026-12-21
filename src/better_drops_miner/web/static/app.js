(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = {
    version: "",
    status: "",
    process: null,
    login: null,
    progress: null,
    websockets: [],
    channels: { list: [], selected: null, watching: null, count: 0 },
    inventory: [],
    kick: null,
    settings: null,
    logs: [],
    filterInitialized: false,
    filters: {
      not_linked: true,
      upcoming: true,
      expired: false,
      excluded: false,
      finished: false,
    },
    platformTab: "twitch",
    channelPlatform: "all",
    gameSelected: null,
    nameSelected: { favourite_channels: null, blocked_channels: null },
    eventSource: null,
    shuttingDown: false,
    sseOpenedOnce: false,
    lastFatalError: null,
    lastLogId: 0,
    miningCampaignId: null,
    tabsInitialized: false,
  };

  // ---------------------------------------------------------------- helpers
  function h(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key === "dataset") Object.assign(node.dataset, value);
      else if (key.startsWith("on") && typeof value === "function") {
        node.addEventListener(key.slice(2), value);
      } else if (key === "disabled" || key === "checked") {
        node[key] = Boolean(value);
      } else {
        node.setAttribute(key, String(value));
      }
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function label(...path) {
    let value = state.settings && state.settings.labels;
    for (const part of path) {
      if (value === null || value === undefined) return "";
      value = value[part];
    }
    return typeof value === "string" ? value : "";
  }

  function setText(id, text) {
    const node = $(id);
    if (node && typeof text === "string" && text.length) node.textContent = text;
  }

  function setPlaceholder(id, text) {
    const node = $(id);
    if (node && typeof text === "string" && text.length) node.placeholder = text;
  }

  function formatTs(ts) {
    if (typeof ts !== "number" || !isFinite(ts)) return "—";
    return new Date(ts * 1000).toLocaleString([], {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function formatTemplate(template, values) {
    let out = template || "";
    for (const [key, value] of Object.entries(values || {})) {
      out = out.replaceAll(`{${key}}`, String(value));
    }
    return out;
  }

  function clamp(value, min, max) {
    const n = Number(value);
    if (!isFinite(n)) return min;
    return Math.max(min, Math.min(max, n));
  }

  function showToast(message, kind = "info", title = "", duration = 6000) {
    if (!message) return;
    const container = $("toasts");
    while (container.children.length >= 5) container.firstElementChild.remove();
    const node = h(
      "div",
      { class: `toast is-${kind}` },
      title ? h("div", { class: "toast-title", text: title }) : null,
      h("div", { class: "toast-body", text: message })
    );
    container.append(node);
    window.setTimeout(() => {
      node.style.opacity = "0";
      node.style.transform = "translateY(6px)";
      node.style.transition = "opacity .2s ease, transform .2s ease";
      window.setTimeout(() => node.remove(), 220);
    }, Math.max(1500, duration));
  }

  function setConnection(status, text) {
    const el = $("connection");
    if (!el) return;
    el.classList.remove("is-connecting", "is-connected", "is-error");
    el.classList.add(`is-${status}`);
    setText("connection-text", text);
    $("connection-text").textContent = text;
  }

  async function api(path, body) {
    const options = { method: "POST", headers: {} };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, options);
    } catch (err) {
      return { ok: false, error: "Connection to the server failed." };
    }
    let data = {};
    try {
      const text = await response.text();
      data = text ? JSON.parse(text) : {};
    } catch (err) {
      data = {};
    }
    if (!response.ok) {
      return {
        ok: false,
        error: data.error || data.message || `Request failed (${response.status})`,
      };
    }
    return { ok: true, data };
  }

  // ------------------------------------------------------------- rendering
  function applyLabels() {
    if (!state.settings) return;
    const loginLabels = label("gui", "login", "labels");
    if (loginLabels) {
      const [statusLabel, userIdLabel] = loginLabels.split("\n");
      if (statusLabel) setText("lbl-login-status", statusLabel);
      if (userIdLabel) setText("lbl-login-userid", userIdLabel);
    }
    setText("tab-main-btn", label("gui", "tabs", "main"));
    setText("tab-settings-btn", label("gui", "tabs", "settings"));
    setText("tab-help-btn", label("gui", "tabs", "help"));

    setText("lbl-status-name", label("gui", "status", "name"));
    for (const prefix of ["lbl-progress", "lbl-kick-progress"]) {
      setText(`${prefix}-campaign`, label("gui", "progress", "campaign"));
      setText(`${prefix}-drop`, label("gui", "progress", "drop"));
    }
    setText("lbl-channels-name", label("gui", "channels", "name"));
    setText("switch-channel-btn", label("gui", "channels", "switch"));
    setText("th-channel", label("gui", "channels", "headings", "channel"));
    setText("th-status", label("gui", "channels", "headings", "status"));
    setText("th-game", label("gui", "channels", "headings", "game"));
    setText("th-viewers", label("gui", "channels", "headings", "viewers"));
    setText("lbl-output-name", label("gui", "output"));
    setText("lbl-websockets-name", label("gui", "websocket", "name"));
    setText("lbl-login-username", label("gui", "login", "username"));
    setText("lbl-login-password", label("gui", "login", "password"));
    setText("lbl-login-token", label("gui", "login", "twofa_code"));
    setText("login-submit-btn", label("gui", "login", "button"));

    setText("lbl-filter-not-linked", label("gui", "inventory", "filter", "not_linked"));
    setText("lbl-filter-upcoming", label("gui", "inventory", "filter", "upcoming"));
    setText("lbl-filter-expired", label("gui", "inventory", "filter", "expired"));
    setText("lbl-filter-excluded", label("gui", "inventory", "filter", "excluded"));
    setText("lbl-filter-finished", label("gui", "inventory", "filter", "finished"));
    setText("refresh-campaigns-btn", label("gui", "inventory", "filter", "refresh"));

    setText("lbl-settings-general", label("gui", "settings", "general", "name"));
    setText("lbl-setting-dark-mode", label("gui", "settings", "general", "dark_mode"));
    setText("lbl-setting-proxy", label("gui", "settings", "general", "proxy"));
    setText("lbl-settings-advanced", label("gui", "settings", "advanced", "name"));
    setText("lbl-advanced-warning", label("gui", "settings", "advanced", "warning"));
    setText("lbl-advanced-warning-text", label("gui", "settings", "advanced", "warning_text"));
    setText(
      "lbl-setting-badges",
      label("gui", "settings", "advanced", "enable_badges_emotes")
    );
    setText(
      "lbl-setting-available-drops",
      label("gui", "settings", "advanced", "available_drops_check")
    );
    setPlaceholder("game-input", label("gui", "settings", "game_name"));

    setText("lbl-help-links", label("gui", "help", "links", "name"));
    setText("lbl-help-link-inventory", label("gui", "help", "links", "inventory"));
    setText("lbl-help-link-campaigns", label("gui", "help", "links", "campaigns"));
    setText("lbl-help-how", label("gui", "help", "how_it_works"));
    setText("help-how-text", label("gui", "help", "how_it_works_text"));
    setText("lbl-help-started", label("gui", "help", "getting_started"));
    setText("help-started-text", label("gui", "help", "getting_started_text"));
    setText("lbl-help-invalidate", label("gui", "help", "invalidate", "button"));
    setText("lbl-help-invalidate-text", label("gui", "help", "invalidate", "text"));
    setText("help-invalidate-btn", label("gui", "help", "invalidate", "button"));
  }

  function applyTheme() {
    const dark = Boolean(state.settings && state.settings.dark_mode);
    document.body.classList.toggle("dark", dark);
    const checkbox = $("setting-dark-mode");
    if (checkbox) checkbox.checked = dark;
  }

  function renderStatus() {
    $("status-text").textContent = state.status || "—";
    renderPlatforms();
  }

  function renderProcess() {
    const proc = state.process || {};
    const icons = {
      pickaxe: "⛏️",
      active: "⚡",
      idle: "💤",
      error: "⚠️",
      maint: "🧰",
    };
    const icon = icons[proc.icon] || "⛏️";
    $("process-icon").textContent = icon;
    $("brand-icon").textContent = icon;
    $("process-state-pill").textContent = proc.state || "—";
    $("process-close-pill").textContent = proc.close_requested
      ? "Close requested"
      : "Running";
    const title = (proc.window_title || "Better Drops Miner").split("\n")[0];
    document.title = title;
    if (state.login) {
      const inv = $("invalidate-btn");
      inv.disabled = !state.login.invalidate_enabled;
      $("help-invalidate-btn").disabled = !state.login.invalidate_enabled;
    }
    if (proc.fatal_error && proc.fatal_error !== state.lastFatalError) {
      state.lastFatalError = proc.fatal_error;
      const firstLine = proc.fatal_error.trim().split("\n").pop() || "Fatal error";
      showToast(firstLine, "error", "Fatal error", 10000);
    }
    renderDump(proc.dump);
    const fatalBox = $("fatal-error-box");
    if (fatalBox) {
      if (proc.fatal_error) {
        fatalBox.classList.remove("hidden");
        $("fatal-error-text").textContent = proc.fatal_error;
      } else {
        fatalBox.classList.add("hidden");
      }
    }
    renderPlatforms();
  }

  function renderDump(dump) {
    if (!dump) return;
    setText("dump-path", dump.path);
    $("create-dump-btn").disabled = Boolean(dump.pending);
    $("create-dump-btn").textContent = dump.pending ? "Creating dump…" : "Create dump";
    const exists = dump.size !== null && dump.size !== undefined;
    $("download-dump-link").classList.toggle("hidden", !exists);
    let text = "";
    if (dump.pending) text = "Fetching the Twitch campaigns…";
    else if (dump.written_at) text = `Written ${formatTs(dump.written_at)} (${formatSize(dump.size)}).`;
    else if (exists) text = `An earlier dump exists (${formatSize(dump.size)}).`;
    $("dump-status").textContent = text;
  }

  function formatSize(bytes) {
    if (typeof bytes !== "number") return "?";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
    return `${(bytes / 1024 / 1024).toFixed(1)} MiB`;
  }

  function renderProgress() {
    const p = state.progress;
    // The progress snapshot ticks every second; only rebuild the inventory
    // when the mined campaign (highlighted there) actually changes.
    const miningId = p && p.active ? p.campaign_id : null;
    if (miningId !== state.miningCampaignId) {
      state.miningCampaignId = miningId;
      renderInventory();
    }
    if (!p || !p.active) {
      setNamed("progress-game", p?.campaign?.game || "...");
      setNamed("progress-campaign", p?.campaign?.name || "...");
      $("progress-campaign-pct").textContent = p?.campaign?.percentage || "-%";
      $("progress-campaign-remaining").textContent =
        p?.campaign?.remaining_text || "—";
      $("progress-campaign-bar").style.width = "0%";
      setNamed("progress-drop", p?.drop?.rewards || "...");
      $("progress-drop-pct").textContent = p?.drop?.percentage || "-%";
      $("progress-drop-remaining").textContent = p?.drop?.remaining_text || "—";
      $("progress-drop-bar").style.width = "0%";
      renderPlatforms();
      return;
    }
    setNamed("progress-game", p.campaign.game);
    setNamed("progress-campaign", p.campaign.name);
    $("progress-campaign-pct").textContent =
      p.campaign.percentage_full || p.campaign.percentage;
    $("progress-campaign-remaining").textContent = p.campaign.remaining_text;
    $("progress-campaign-bar").style.width = `${clamp(p.campaign.progress * 100, 0, 100)}%`;
    setNamed("progress-drop", p.drop.rewards);
    $("progress-drop-pct").textContent = String(p.drop.percentage).trim();
    $("progress-drop-remaining").textContent = p.drop.remaining_text;
    $("progress-drop-bar").style.width = `${clamp(p.drop.progress * 100, 0, 100)}%`;
    renderPlatforms();
  }

  function renderLogin() {
    const login = state.login;
    if (!login) return;
    $("login-status").textContent = login.status || "—";
    $("login-userid").textContent =
      login.user_id === null || login.user_id === undefined ? "—" : String(login.user_id);
    const phaseText = {
      logged_in: "Logged in",
      logged_out: "Logged out",
      checking: "Checking…",
      redirect_url: "Login required",
      credentials: "Login required",
      device_code: "Login required",
    };
    $("login-phase-pill").textContent =
      phaseText[login.phase] || String(login.phase || "—").replaceAll("_", " ");

    const errorBox = $("login-error");
    if (login.error) {
      errorBox.textContent = login.error;
      errorBox.classList.remove("hidden");
    } else {
      errorBox.textContent = "";
      errorBox.classList.add("hidden");
    }

    const authBox = $("authorization-box");
    if (login.authorization && login.awaiting) {
      authBox.classList.remove("hidden");
      const link = $("authorize-link");
      if (link.dataset.url !== login.authorization.authorize_url) {
        link.dataset.url = login.authorization.authorize_url || "";
        link.href = login.authorization.authorize_url || "#";
      }
      const requestedAt = String(login.authorization.requested_at || "");
      if (link.dataset.requestedAt !== requestedAt) {
        link.dataset.requestedAt = requestedAt;
        $("redirect-url-input").value = "";
      }
    } else {
      authBox.classList.add("hidden");
      const link = $("authorize-link");
      delete link.dataset.requestedAt;
    }

    const form = $("login-form");
    const showForm = login.phase === "credentials" && Boolean(login.awaiting);
    form.classList.toggle("hidden", !showForm);
    if (showForm) {
      const fields = login.fields || {};
      for (const [key, inputId] of [
        ["username", "login-username"],
        ["password", "login-password"],
        ["token", "login-token"],
      ]) {
        const input = $(inputId);
        if (document.activeElement !== input) input.value = fields[key] || "";
      }
    }

    const invalidateEnabled = Boolean(login.invalidate_enabled);
    $("invalidate-btn").disabled = !invalidateEnabled;
    $("help-invalidate-btn").disabled = !invalidateEnabled;
    renderPlatforms();
    renderInventory();
  }

  function renderWebsockets() {
    const container = $("websockets-list");
    container.replaceChildren();
    const items = (state.websockets || []).filter(Boolean);
    if (!items.length) {
      container.append(h("div", { class: "ws-item" }, h("span", { class: "ws-status", text: "—" })));
      return;
    }
    for (const item of items) {
      const connected = item.status === label("gui", "websocket", "connected");
      container.append(
        h(
          "div",
          { class: "ws-item" },
          h(
            "div",
            {},
            h("div", { class: "ws-name", text: `WebSocket #${item.idx}` }),
            h("div", {
              class: `ws-status${connected ? " is-connected" : ""}`,
              text: item.status,
            })
          ),
          h("span", { class: "pill", text: `${item.topics}/${item.limit}` })
        )
      );
    }
  }

  function renderKickWebsocket() {
    const container = $("kick-websocket");
    if (!container) return;
    const kick = state.kick || {};
    const watcher = kick.watcher;
    let name = "Viewer websocket";
    let status = "Not connected (not watching)";
    let pill = null;
    let connected = false;
    let title = "";
    if (!kick.enabled) {
      status = "Kick is disabled";
    } else if (!kick.has_token) {
      status = "No session token";
    } else if (watcher) {
      name = `Viewer websocket · ${watcher.slug}`;
      connected = Boolean(watcher.connected);
      status = connected
        ? label("gui", "websocket", "connected") || "Connected"
        : watcher.error
          ? `Reconnecting (${watcher.error})`
          : label("gui", "websocket", "connecting") || "Connecting";
      pill = `${watcher.events_sent} watch events`;
      title = [
        watcher.last_event ? `Last watch event: ${formatTs(watcher.last_event)}` : "",
        watcher.interval ? `Interval: ${Math.round(watcher.interval)} s` : "",
      ]
        .filter(Boolean)
        .join("\n");
    }
    container.replaceChildren(
      h(
        "div",
        { class: "ws-item", title: title || null },
        h(
          "div",
          {},
          h("div", { class: "ws-name", text: name }),
          h("div", { class: `ws-status${connected ? " is-connected" : ""}`, text: status })
        ),
        pill ? h("span", { class: "pill", text: pill }) : null
      )
    );
  }

  // Mirrors selection.channel_key: case-insensitive, without @ or the page address.
  function channelKey(name) {
    let text = String(name || "").trim();
    if (text.includes("/")) text = text.replace(/\/+$/, "").split("/").pop();
    return text.replace(/^@+/, "").trim().toLowerCase();
  }

  // Mirrors selection.ChannelRules (the lists are shared by Twitch and Kick).
  function channelRules() {
    const settings = state.settings || {};
    const favourites = (settings.favourite_channels || []).map(channelKey);
    const blocked = new Set((settings.blocked_channels || []).map(channelKey));
    return {
      favourites,
      blocked,
      isFavourite: (...names) => names.some((n) => favourites.includes(channelKey(n))),
      isBlocked: (...names) => names.some((n) => blocked.has(channelKey(n))),
    };
  }

  function channelRows() {
    const settings = state.settings || {};
    const kick = state.kick || {};
    const twitchRows =
      settings.twitch_enabled === false
        ? []
        : ((state.channels && state.channels.list) || []).map((ch) => ({
            ...ch,
            platform: "twitch",
          }));
    const kickRows = kick.enabled
      ? (kick.channels || []).map((ch) => ({ ...ch, platform: "kick", selected: false }))
      : [];
    return { twitch: twitchRows, kick: kickRows };
  }

  async function setChannelLists(favourites, blocked) {
    return updateSettings({ favourite_channels: favourites, blocked_channels: blocked });
  }

  async function toggleFavouriteChannel(ch) {
    const settings = state.settings || {};
    const names = [ch.login, ch.name].map(channelKey);
    const matches = (item) => names.includes(channelKey(item));
    const favourites = [...(settings.favourite_channels || [])];
    const blocked = (settings.blocked_channels || []).filter((item) => !matches(item));
    if (favourites.some(matches)) {
      await setChannelLists(favourites.filter((item) => !matches(item)), blocked);
    } else {
      favourites.push(channelKey(ch.login));
      if (await setChannelLists(favourites, blocked)) {
        showToast(`${ch.name} is a favourite channel now.`, "success");
      }
    }
  }

  async function blockChannel(ch) {
    const settings = state.settings || {};
    const names = [ch.login, ch.name].map(channelKey);
    const matches = (item) => names.includes(channelKey(item));
    const favourites = (settings.favourite_channels || []).filter((item) => !matches(item));
    const blocked = [...(settings.blocked_channels || []), channelKey(ch.login)];
    if (await setChannelLists(favourites, blocked)) {
      showToast(
        `${ch.name} is blocked. Unblock it under Campaigns → Channel selection.`,
        "success"
      );
    }
  }

  function channelRow(ch, rules) {
    const favourite = rules.isFavourite(ch.login, ch.name);
    const isTwitch = ch.platform === "twitch";
    const classes = [
      ch.selected ? "is-selected" : "",
      ch.watching ? "is-watching" : "",
      isTwitch ? "" : "is-static",
    ];
    const row = h(
      "tr",
      {
        dataset: { channelId: ch.id },
        class: classes.filter(Boolean).join(" "),
        title: ch.acl_based ? "ACL-based channel" : "",
      },
      h(
        "td",
        { class: "channel-cell" },
        h("a", {
          href: ch.url,
          target: "_blank",
          rel: "noopener noreferrer",
          text: ch.name,
          onclick: (event) => event.stopPropagation(),
        }),
        favourite ? h("span", { class: "fav-mark", text: "★", title: "Favourite" }) : null,
        ch.watching
          ? h("span", { class: "badge badge-watching", text: "▶", title: "Watching" })
          : null
      ),
      h("td", {}, h("span", { class: "platform-tag", text: isTwitch ? "Twitch" : "Kick" })),
      h("td", {}, h("span", { class: `badge badge-${ch.status}`, text: ch.status_text })),
      h("td", { text: ch.game || "—" }),
      h(
        "td",
        { class: "center" },
        h("span", { class: ch.drops_enabled ? "yes" : "no", text: ch.drops_enabled ? "✔" : "✗" })
      ),
      h(
        "td",
        { class: "center" },
        h("span", { class: ch.acl_based ? "yes" : "no", text: ch.acl_based ? "✔" : "✗" })
      ),
      h("td", {
        class: "right",
        text: ch.viewers === null || ch.viewers === undefined ? "" : String(ch.viewers),
      }),
      h(
        "td",
        { class: "center actions-cell" },
        h("button", {
          class: `icon-btn${favourite ? " is-on" : ""}`,
          type: "button",
          text: favourite ? "★" : "☆",
          title: favourite ? "Remove from favourites" : "Add to favourites",
          onclick: (event) => {
            event.stopPropagation();
            toggleFavouriteChannel(ch);
          },
        }),
        h("button", {
          class: "icon-btn",
          type: "button",
          text: "🚫",
          title: "Block this channel: never watch it",
          onclick: (event) => {
            event.stopPropagation();
            blockChannel(ch);
          },
        })
      )
    );
    if (isTwitch) row.addEventListener("click", () => selectChannel(ch.id));
    return row;
  }

  function renderChannels() {
    const tbody = $("channels-tbody");
    const rows = channelRows();
    const all = [...rows.twitch, ...rows.kick];
    setCount("channels-count-all", all.length);
    setCount("channels-count-twitch", rows.twitch.length);
    setCount("channels-count-kick", rows.kick.length);
    const items = state.channelPlatform === "all" ? all : rows[state.channelPlatform] || [];
    tbody.replaceChildren();
    if (!items.length) {
      tbody.append(
        h("tr", { class: "is-static" }, h("td", { colspan: "8", class: "empty-cell", text: "No channels." }))
      );
    } else {
      const rules = channelRules();
      for (const ch of items) tbody.append(channelRow(ch, rules));
    }
    const data = state.channels || {};
    $("switch-channel-btn").disabled = data.selected === null || data.selected === undefined;
    renderPlatforms();
  }

  function setCount(id, count) {
    const node = $(id);
    if (node) node.textContent = String(count);
  }

  async function selectChannel(channelId) {
    if (state.shuttingDown) return;
    const result = await api("/api/channels/select", { channel_id: String(channelId) });
    if (!result.ok) {
      showToast(result.error, "error");
      return;
    }
    if (result.data.channels) {
      state.channels = result.data.channels;
      renderChannels();
    }
  }

  // ------------------------------------------------- platform helpers
  // Twitch and Kick share one vocabulary for state, one campaign card layout,
  // one set of filters and one game selection, so both lists read the same way.
  function foldName(name) {
    return String(name || "").trim().toLowerCase();
  }

  // Mirrors selection.GameRules: in "selected" mode only listed games are
  // mined; in "all_except_excluded" mode every game but the excluded ones.
  function gameRules() {
    const settings = state.settings || {};
    const whitelist = settings.game_selection !== "all_except_excluded";
    const selected = new Set((settings.priority || []).map(foldName));
    const excluded = new Set((settings.exclude || []).map(foldName));
    return {
      whitelist,
      key: whitelist ? "priority" : "exclude",
      list: whitelist ? [...(settings.priority || [])] : [...(settings.exclude || [])],
      allows(name) {
        const game = foldName(name);
        return whitelist ? selected.has(game) : !excluded.has(game);
      },
      listed(name) {
        return (whitelist ? selected : excluded).has(foldName(name));
      },
    };
  }

  function sortedGameList(rules) {
    // The selection list is ordered (it is the "As listed" order); the
    // exclude list is a set and shown alphabetically.
    return rules.whitelist ? rules.list : rules.list.sort((a, b) => a.localeCompare(b));
  }

  async function toggleGame(name) {
    const rules = gameRules();
    const list = rules.list;
    const index = list.findIndex((item) => foldName(item) === foldName(name));
    if (index >= 0) list.splice(index, 1);
    else list.push(name);
    await updateSettings({ [rules.key]: list });
  }

  function percentText(fraction) {
    return `${(clamp(fraction, 0, 1) * 100).toFixed(1)}%`;
  }

  function approxRemainingText(minutes) {
    const total = Math.max(0, Math.ceil(minutes || 0));
    const hours = Math.floor(total / 60);
    const mins = String(total % 60).padStart(2, "0");
    return formatTemplate(label("gui", "progress", "remaining") || "{time} remaining", {
      time: `~${hours}:${mins}`,
    });
  }

  function truncatedNames(names) {
    // Same rule as the Twitch inventory snapshot: up to 5 names, else 4 + "and N more".
    if (names.length <= 5) return names;
    return [
      ...names.slice(0, 4),
      formatTemplate(label("gui", "inventory", "and_more") || "and {amount} more...", {
        amount: names.length - 4,
      }),
    ];
  }

  function campaignTimeText(campaign) {
    return campaign.upcoming
      ? formatTemplate(label("gui", "inventory", "starts") || "Starts: {time}", {
          time: formatTs(campaign.starts_at),
        })
      : formatTemplate(label("gui", "inventory", "ends") || "Ends: {time}", {
          time: formatTs(campaign.ends_at),
        });
  }

  function campaignStatus(campaign) {
    const code = campaign.active ? "active" : campaign.upcoming ? "upcoming" : "expired";
    const fallback = { active: "Active ✔", upcoming: "Upcoming ⏳", expired: "Expired ❌" }[code];
    return { code, text: label("gui", "inventory", "status", code) || fallback };
  }

  function kickRewardProgress(reward) {
    const progress = clamp(reward.progress || 0, 0, 1);
    const minutes = reward.required_units || 0;
    if (reward.claimed) {
      return { code: "claimed", text: label("gui", "inventory", "status", "claimed") || "Claimed ✔" };
    }
    if (progress >= 1) {
      return {
        code: "ready_to_claim",
        text: label("gui", "inventory", "status", "ready_to_claim") || "Ready to claim ⏳",
      };
    }
    if (progress > 0) {
      return {
        code: "in_progress",
        text: formatTemplate(
          label("gui", "inventory", "percent_progress") || "{percent} of {minutes} minutes",
          { percent: percentText(progress), minutes }
        ),
      };
    }
    return {
      code: "not_started",
      text: formatTemplate(label("gui", "inventory", "minutes_progress") || "{minutes} minutes", {
        minutes,
      }),
    };
  }

  function kickRewardRemaining(reward) {
    if (reward.claimed || (reward.progress || 0) >= 1) return 0;
    return (reward.required_units || 0) * (1 - clamp(reward.progress || 0, 0, 1));
  }

  function kickCurrentCampaign() {
    const kick = state.kick;
    if (!kick || !kick.current_campaign_id) return null;
    return (kick.campaigns || []).find((c) => c.id === kick.current_campaign_id) || null;
  }

  function kickCurrentReward(campaign) {
    // Like Twitch's "first drop": the unfinished reward closest to completion.
    const open = (campaign.rewards || []).filter((r) => kickRewardRemaining(r) > 0);
    open.sort((a, b) => kickRewardRemaining(a) - kickRewardRemaining(b));
    return open[0] || null;
  }

  function twitchPlatform() {
    const settings = state.settings || {};
    const enabled = settings.twitch_enabled !== false;
    const loggedIn = Boolean(state.login && state.login.user_id);
    const watching = (state.channels?.list || []).find((c) => c.watching) || null;
    const progress = state.progress && state.progress.active ? state.progress : null;
    const summary = progress
      ? `${progress.campaign.game}: ${progress.campaign.name} (${String(progress.drop.percentage).trim()})`
      : "";
    return {
      enabled,
      loggedIn,
      watching: watching ? watching.name : null,
      summary,
      status: state.status || "—",
      error: (state.login && state.login.error) || null,
    };
  }

  function kickPlatform() {
    const kick = state.kick || {};
    const campaign = kickCurrentCampaign();
    let summary = "";
    if (campaign) {
      const reward = kickCurrentReward(campaign);
      summary = `${campaign.game?.name || ""}: ${campaign.name}`;
      if (reward) summary += ` (${percentText(reward.progress || 0)})`;
    }
    return {
      enabled: Boolean(kick.enabled),
      loggedIn: Boolean(kick.has_token),
      watching: kick.current_channel || null,
      summary,
      status: kick.status || "—",
      error: kick.error || null,
    };
  }

  function platformPill(p) {
    if (!p.enabled) return "Disabled";
    if (!p.loggedIn) return "Not logged in";
    return p.watching ? "Watching" : "Idle";
  }

  function platformDetail(p) {
    if (!p.enabled) return "Disabled in Settings";
    if (!p.loggedIn) return "Log in under Settings";
    if (!p.watching) return "Not watching";
    return p.summary ? `Watching ${p.watching} — ${p.summary}` : `Watching ${p.watching}`;
  }

  function renderPlatformPanel(prefix, p) {
    setText(`${prefix}-state-pill`, platformPill(p));
    setText(`${prefix}-status`, p.status);
    setText(`${prefix}-channel-line`, platformDetail(p));
    const errorBox = $(`${prefix}-error`);
    if (errorBox) {
      errorBox.textContent = p.error || "";
      errorBox.classList.toggle("hidden", !p.error);
    }
  }

  function renderMiningColumn(prefix, p, active) {
    // Progress while mining; otherwise one line saying why not.
    const mining = p.enabled && p.loggedIn && active;
    setText(`ov-${prefix}-pill`, platformPill(p));
    setText(`ov-${prefix}-status`, p.status);
    setText(`ov-${prefix}-detail`, platformDetail(p));
    $(`ov-${prefix}-detail`).classList.toggle("hidden", mining);
    $(`${prefix}-mining-progress`).classList.toggle("hidden", !mining);
  }

  function setNamed(id, text) {
    // Text that may be cut off with an ellipsis: keep the full text on hover.
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    node.title = text;
    const title = node.closest(".mining-title");
    if (title) title.title = title.textContent.replace(/\s+/g, " ").trim();
  }

  function renderPlatforms() {
    const twitch = twitchPlatform();
    const kick = kickPlatform();
    // "Now mining" columns on the Main tab.
    renderMiningColumn("twitch", twitch, Boolean(state.progress && state.progress.active));
    renderMiningColumn("kick", kick, Boolean(kickCurrentCampaign()));
    // Status cards above the campaign lists.
    renderPlatformPanel("twitch", twitch);
    renderPlatformPanel("kick", kick);
  }

  // Shared campaign card for both platforms.
  function campaignCard(c) {
    const image = h("img", {
      class: "campaign-image",
      src: c.imageUrl || null,
      alt: "",
      loading: "lazy",
      referrerpolicy: "no-referrer",
    });
    if (!c.imageUrl) image.style.visibility = "hidden";
    image.addEventListener("error", () => {
      image.style.visibility = "hidden";
    });

    const info = h(
      "div",
      { class: "campaign-info" },
      h("div", { class: "campaign-name", text: c.name }),
      h("div", { class: "campaign-game" }, c.game || "", c.game ? gameButton(c.game) : null),
      h("div", { class: `campaign-status status-${c.status.code}`, text: c.status.text }),
      c.mining ? h("div", { class: "campaign-mining", text: "▶ Watching" }) : null,
      h("div", { class: "muted small", text: c.timeText })
    );
    if (c.linked !== null && c.linked !== undefined) {
      const linkedText = c.linked
        ? label("gui", "inventory", "status", "linked") || "Linked ✔"
        : label("gui", "inventory", "status", "not_linked") || "Not Linked ❌";
      const style = c.linked ? "color: var(--green)" : "color: var(--red)";
      info.append(
        c.linkUrl
          ? h("a", {
              href: c.linkUrl,
              target: "_blank",
              rel: "noopener noreferrer",
              text: linkedText,
              style,
            })
          : h("span", { class: "small", text: linkedText, style })
      );
    }
    const allowedTitle = label("gui", "inventory", "allowed_channels") || "Allowed Channels:";
    const allowedNames = c.channels.length
      ? c.channels.join("\n")
      : label("gui", "inventory", "all_channels") || "All";
    info.append(h("div", { class: "campaign-allowed", text: `${allowedTitle}\n${allowedNames}` }));

    const dropsRow = h("div", { class: "drops-row" });
    for (const drop of c.drops) {
      const benefits = h("div", { class: "drop-benefits" });
      for (const benefit of drop.benefits) {
        const img = h("img", {
          src: benefit.imageUrl || null,
          alt: "",
          loading: "lazy",
          referrerpolicy: "no-referrer",
        });
        if (!benefit.imageUrl) img.style.visibility = "hidden";
        img.addEventListener("error", () => {
          img.style.visibility = "hidden";
        });
        benefits.append(
          h(
            "div",
            { class: "benefit", title: benefit.title },
            img,
            h("span", { class: "benefit-name", text: benefit.name })
          )
        );
      }
      dropsRow.append(
        h(
          "div",
          { class: "drop-card", title: drop.title || "" },
          benefits,
          h("div", {
            class: `drop-progress progress-${drop.progressCode}`,
            text: drop.progressText || "",
          })
        )
      );
    }
    return h(
      "article",
      { class: `campaign-card${c.mining ? " is-mining" : ""}` },
      image,
      info,
      dropsRow
    );
  }

  function gameButton(game) {
    const rules = gameRules();
    const listed = rules.listed(game);
    const text = rules.whitelist ? (listed ? "Unselect" : "Select") : listed ? "Include" : "Exclude";
    const title = rules.whitelist
      ? listed
        ? "Remove this game from the selected games"
        : "Add this game to the selected games"
      : listed
        ? "Remove this game from the excluded games"
        : "Add this game to the excluded games";
    return h("button", {
      class: `btn btn-tiny game-toggle${rules.allows(game) ? " is-allowed" : ""}`,
      type: "button",
      text,
      title,
      onclick: () => toggleGame(game),
    });
  }

  function renderCampaignList(containerId, cards, emptyText, noMatchText, total) {
    const container = $(containerId);
    if (!container) return;
    const count = $(containerId === "inventory-list" ? "twitch-campaign-count" : "kick-campaign-count");
    if (count) count.textContent = total ? `${cards.length}/${total}` : "";
    container.replaceChildren();
    if (!cards.length) {
      container.append(h("div", { class: "empty-state", text: total ? noMatchText : emptyText }));
      return;
    }
    container.append(...cards);
  }

  function renderInventory() {
    if (!state.settings) return;
    const filters = state.filters;
    const rules = gameRules();
    const miningId = state.progress && state.progress.active ? state.progress.campaign_id : null;
    const inventory = state.inventory || [];

    const cards = inventory
      .filter((campaign) => {
        const gameName = campaign.game && campaign.game.name;
        if (!(campaign.required_minutes > 0)) return false;
        if (!(filters.not_linked || campaign.eligible)) return false;
        if (
          !(
            campaign.active ||
            (filters.upcoming && campaign.upcoming) ||
            (filters.expired && campaign.expired)
          )
        ) {
          return false;
        }
        if (!(filters.excluded || rules.allows(gameName))) return false;
        return filters.finished || !campaign.finished;
      })
      .map((campaign) =>
        campaignCard({
          imageUrl: campaign.image_url,
          name: campaign.name,
          game: campaign.game.name,
          status: { code: campaign.status, text: campaign.status_text },
          mining: campaign.id === miningId,
          timeText: campaignTimeText(campaign),
          linked: Boolean(campaign.eligible),
          linkUrl: campaign.link_url,
          channels: campaign.allowed_channels || [],
          drops: (campaign.drops || []).map((drop) => ({
            title: drop.name,
            benefits: (drop.benefits || []).map((benefit) => ({
              name: benefit.name,
              imageUrl: benefit.image_url,
              title: `${benefit.name} (${benefit.type})`,
            })),
            progressCode: drop.progress_code,
            progressText: drop.progress_text,
          })),
        })
      );

    const twitch = twitchPlatform();
    const emptyText = !twitch.enabled
      ? "Twitch is disabled. Enable it under Settings."
      : !twitch.loggedIn
        ? "No Twitch campaigns loaded yet. Log in under Settings."
        : "No Twitch campaigns loaded yet.";
    renderCampaignList(
      "inventory-list",
      cards,
      emptyText,
      "No Twitch campaigns match the current filters.",
      inventory.length
    );
  }

  function renderKickProgress() {
    const campaign = kickCurrentCampaign();
    if (!campaign) {
      setText("kick-progress-game", "...");
      setText("kick-progress-campaign", "...");
      setText("kick-progress-campaign-pct", "-%");
      setText("kick-progress-campaign-remaining", "—");
      setText("kick-progress-drop", "...");
      setText("kick-progress-drop-pct", "-%");
      setText("kick-progress-drop-remaining", "—");
      $("kick-progress-campaign-bar").style.width = "0%";
      $("kick-progress-drop-bar").style.width = "0%";
      return;
    }
    const rewards = campaign.rewards || [];
    const claimed = rewards.filter((r) => r.claimed).length;
    const campaignProgress = rewards.length
      ? rewards.reduce((sum, r) => sum + (r.claimed ? 1 : clamp(r.progress || 0, 0, 1)), 0) /
        rewards.length
      : 0;
    setNamed("kick-progress-game", campaign.game?.name || "—");
    setNamed("kick-progress-campaign", campaign.name);
    setText(
      "kick-progress-campaign-pct",
      `${percentText(campaignProgress)} (${claimed}/${rewards.length})`
    );
    setText(
      "kick-progress-campaign-remaining",
      approxRemainingText(Math.max(0, ...rewards.map(kickRewardRemaining)))
    );
    $("kick-progress-campaign-bar").style.width = `${clamp(campaignProgress * 100, 0, 100)}%`;
    const reward = kickCurrentReward(campaign);
    setNamed("kick-progress-drop", reward ? reward.name : "...");
    setText("kick-progress-drop-pct", reward ? percentText(reward.progress || 0) : "-%");
    setText("kick-progress-drop-remaining", reward ? approxRemainingText(kickRewardRemaining(reward)) : "—");
    $("kick-progress-drop-bar").style.width = reward
      ? `${clamp((reward.progress || 0) * 100, 0, 100)}%`
      : "0%";
  }

  function renderKick() {
    const kick = state.kick;
    if (!kick) return;
    const tokenState = $("kick-token-state");
    if (tokenState) tokenState.textContent = kick.has_token ? "Token saved" : "Logged out";
    $("kick-clear-btn").disabled = !kick.has_token;
    $("help-kick-clear-btn").disabled = !kick.has_token;
    renderPlatforms();
    renderKickProgress();
    renderKickWebsocket();
    renderChannels();
    renderGameSuggestions();

    // Same filters and game selection as the Twitch inventory.
    const filters = state.filters;
    const rules = gameRules();
    const campaigns = kick.campaigns || [];
    const cards = campaigns
      .filter((campaign) => {
        if (!(filters.not_linked || campaign.linked !== false)) return false;
        if (
          !(
            campaign.active ||
            (filters.upcoming && campaign.upcoming) ||
            (filters.expired && campaign.expired)
          )
        ) {
          return false;
        }
        if (!(filters.excluded || rules.allows(campaign.game && campaign.game.name))) return false;
        return filters.finished || !campaign.finished;
      })
      .map((campaign) =>
        campaignCard({
          imageUrl: campaign.game_image,
          name: campaign.name,
          game: (campaign.game && campaign.game.name) || "",
          status: campaignStatus(campaign),
          mining: kick.current_campaign_id === campaign.id,
          timeText: campaignTimeText(campaign),
          linked: campaign.linked,
          linkUrl: campaign.url,
          channels: truncatedNames((campaign.channels || []).map((ch) => ch.username || ch.slug)),
          drops: (campaign.rewards || []).map((reward) => {
            const progress = kickRewardProgress(reward);
            return {
              title: reward.name,
              benefits: [{ name: reward.name, imageUrl: reward.image_url, title: reward.name }],
              progressCode: progress.code,
              progressText: progress.text,
            };
          }),
        })
      );

    const emptyText = !kick.enabled
      ? "Kick is disabled. Enable it under Settings."
      : !kick.has_token
        ? "No Kick campaigns loaded yet. Save a session token under Settings."
        : "No Kick campaigns loaded yet.";
    renderCampaignList(
      "kick-campaigns-list",
      cards,
      emptyText,
      "No Kick campaigns match the current filters.",
      campaigns.length
    );
  }

  function setInputIfNotFocused(id, value) {
    const input = $(id);
    if (!input) return;
    if (document.activeElement !== input && input.value !== String(value ?? "")) {
      input.value = String(value ?? "");
    }
  }

  function renderSettings() {
    const settings = state.settings;
    if (!settings) return;

    const languageSelect = $("setting-language");
    const languages = settings.languages || [];
    if (languageSelect.dataset.count !== String(languages.length)) {
      languageSelect.replaceChildren(
        ...languages.map((lang) => h("option", { value: lang, text: lang }))
      );
      languageSelect.dataset.count = String(languages.length);
    }
    languageSelect.value = settings.language || "English";

    fillSelect($("setting-game-selection"), settings.game_selections, settings.game_selection);
    fillSelect($("setting-campaign-order"), settings.campaign_orders, settings.campaign_order);
    const asListed = $("setting-campaign-order").querySelector('option[value="as_listed"]');
    if (asListed) asListed.disabled = settings.game_selection === "all_except_excluded";

    $("setting-dark-mode").checked = Boolean(settings.dark_mode);
    setInputIfNotFocused("setting-proxy", settings.proxy || "");
    $("setting-claim-notifications").checked = Boolean(settings.claim_notifications);
    const kickEnabled = $("setting-kick-enabled");
    if (kickEnabled) kickEnabled.checked = Boolean(settings.kick_enabled);
    const twitchEnabled = $("setting-twitch-enabled");
    if (twitchEnabled) twitchEnabled.checked = Boolean(settings.twitch_enabled);
    $("setting-enable-badges-emotes").checked = Boolean(settings.enable_badges_emotes);
    $("setting-available-drops-check").checked = Boolean(settings.available_drops_check);

    fillSelect($("setting-channel-order"), settings.channel_orders, settings.channel_order);
    $("setting-channel-watch").value = settings.favourites_only ? "favourites" : "any";
    // with favourites only, the list order is the whole order
    $("setting-channel-order").disabled = Boolean(settings.favourites_only);

    renderGameSuggestions();
    renderGameList();
    renderChannelSelection();
  }

  // ------------------------------------------------- channel selection lists
  const NAME_LISTS = {
    favourite_channels: {
      id: "favourite-channels-list",
      ordered: true,
      empty: "No favourite channels. Add names here or with ☆ in the channel list.",
    },
    blocked_channels: {
      id: "blocked-channels-list",
      ordered: false,
      empty: "No blocked channels.",
    },
  };
  const OTHER_LIST = { favourite_channels: "blocked_channels", blocked_channels: "favourite_channels" };

  function nameListItems(key) {
    return [...((state.settings && state.settings[key]) || [])];
  }

  function channelSelectionHint() {
    const settings = state.settings || {};
    const rest = settings.channel_order === "fewest_viewers" ? "fewest viewers" : "most viewers";
    const favourites = settings.favourite_channels || [];
    if (settings.favourites_only) {
      return favourites.length
        ? "Only the favourite channels below are watched, top of the list first."
        : "Only favourite channels are watched, but there are none: nothing will be watched.";
    }
    return favourites.length
      ? `For the game being mined, the favourite channels below go first (top of the list first), then the channel with the ${rest}.`
      : `For the game being mined, the channel with the ${rest} is watched. Add favourites to watch them first.`;
  }

  function renderChannelSelection() {
    setText("channel-selection-hint", channelSelectionHint());
    for (const [key, config] of Object.entries(NAME_LISTS)) {
      const list = $(config.id);
      if (!list) continue;
      const items = nameListItems(key);
      list.replaceChildren();
      if (!items.length) {
        list.append(h("li", { class: "empty-hint", text: config.empty }));
        state.nameSelected[key] = null;
        continue;
      }
      if (!items.includes(state.nameSelected[key])) state.nameSelected[key] = null;
      items.forEach((name, index) => {
        const li = h(
          "li",
          { class: state.nameSelected[key] === name ? "is-selected" : "" },
          config.ordered ? h("span", { class: "game-rank", text: `${index + 1}.` }) : null,
          name
        );
        li.addEventListener("click", () => {
          state.nameSelected[key] = name;
          renderChannelSelection();
        });
        list.append(li);
      });
    }
  }

  function fillSelect(select, options, value) {
    const items = options || [];
    const signature = items.map((o) => `${o.value}=${o.label}`).join("|");
    if (select.dataset.signature !== signature) {
      select.replaceChildren(
        ...items.map((o) => h("option", { value: String(o.value), text: o.label }))
      );
      select.dataset.signature = signature;
    }
    select.value = String(value);
  }

  function renderGameSuggestions() {
    // Suggest every game with a Twitch or Kick campaign.
    const names = new Map();
    for (const name of (state.settings && state.settings.games) || []) {
      names.set(foldName(name), name);
    }
    for (const campaign of (state.kick && state.kick.campaigns) || []) {
      const name = campaign.game && campaign.game.name;
      if (name && !names.has(foldName(name))) names.set(foldName(name), name);
    }
    const sorted = [...names.values()].sort((a, b) => a.localeCompare(b));
    const datalist = $("game-names");
    if (datalist.dataset.signature === sorted.join("|")) return;
    datalist.dataset.signature = sorted.join("|");
    datalist.replaceChildren(...sorted.map((name) => h("option", { value: name })));
  }

  function gameSelectionHint(rules) {
    const settings = state.settings || {};
    const order = (settings.campaign_orders || []).find((o) => o.value === settings.campaign_order);
    if (rules.whitelist && settings.campaign_order === "as_listed") {
      return "Twitch and Kick mine only the games below, top to bottom.";
    }
    const scope = rules.whitelist
      ? "Twitch and Kick mine only the games below."
      : "Twitch and Kick mine every game except the ones below.";
    return order ? `${scope} Order: ${order.label}.` : scope;
  }

  function renderGameList() {
    const list = $("game-list");
    if (!list || !state.settings) return;
    const rules = gameRules();
    setText("game-list-title", rules.whitelist ? "Selected games" : "Excluded games");
    setText("game-selection-hint", gameSelectionHint(rules));
    document.querySelectorAll(".reorder-only").forEach((button) => {
      button.classList.toggle("hidden", !rules.whitelist);
    });
    const items = sortedGameList(rules);
    list.replaceChildren();
    if (!items.length) {
      list.append(
        h("li", {
          class: "empty-hint",
          text: rules.whitelist
            ? "No games selected yet: nothing will be mined. Add games here or with Select on a campaign."
            : "No games excluded.",
        })
      );
      state.gameSelected = null;
      return;
    }
    if (state.gameSelected !== null && !items.includes(state.gameSelected)) {
      state.gameSelected = null;
    }
    items.forEach((name, index) => {
      const li = h(
        "li",
        { class: state.gameSelected === name ? "is-selected" : "" },
        rules.whitelist ? h("span", { class: "game-rank", text: `${index + 1}.` }) : null,
        name
      );
      li.addEventListener("click", () => {
        state.gameSelected = name;
        renderGameList();
      });
      list.append(li);
    });
  }

  function applySettingsSnapshot(snapshot, fromFull = false) {
    if (!snapshot) return;
    const oldLanguage = state.settings && state.settings.language;
    state.settings = snapshot;
    applyLabels();
    applyTheme();
    renderSettings();
    renderInventory();
    renderKick();
    renderChannels();
    renderWebsockets();
    renderProgress();
    if (!fromFull && oldLanguage && oldLanguage !== snapshot.language) {
      fetchState().catch(() => undefined);
    }
  }

  // ---------------------------------------------------------------- logs
  function isLogNearBottom() {
    const pre = $("log-output");
    return pre.scrollHeight - pre.scrollTop - pre.clientHeight < 60;
  }

  function rebuildLogs() {
    const pre = $("log-output");
    pre.replaceChildren();
    for (const entry of state.logs) {
      pre.append(document.createTextNode(`${entry.text}\n`));
    }
    pre.scrollTop = pre.scrollHeight;
    state.lastLogId = state.logs.length ? state.logs[state.logs.length - 1].id : 0;
  }

  function appendLog(entry) {
    if (!entry) return;
    if (entry.id <= state.lastLogId) return;
    state.lastLogId = entry.id;
    const pre = $("log-output");
    const follow = isLogNearBottom();
    state.logs.push(entry);
    while (state.logs.length > 2000) state.logs.shift();
    pre.append(document.createTextNode(`${entry.text}\n`));
    while (pre.childNodes.length > 2000) pre.removeChild(pre.firstChild);
    if (follow) pre.scrollTop = pre.scrollHeight;
  }

  // --------------------------------------------------------------- SSE
  function handleEvent(kind, data) {
    switch (kind) {
      case "status":
        state.status = data.text || "";
        renderStatus();
        break;
      case "login":
        state.login = data;
        renderLogin();
        renderProcess();
        break;
      case "progress":
        state.progress = data;
        renderProgress();
        break;
      case "websockets":
        state.websockets = data;
        renderWebsockets();
        break;
      case "channels":
        state.channels = data;
        renderChannels();
        break;
      case "inventory":
        state.inventory = data;
        renderInventory();
        break;
      case "kick":
        state.kick = data;
        renderKick();
        break;
      case "settings":
        applySettingsSnapshot(data);
        break;
      case "process":
        state.process = data;
        renderProcess();
        break;
      case "log":
        appendLog(data);
        break;
      case "notification":
        showToast(
          data.message,
          "success",
          data.title || "",
          Math.max(1500, (data.duration || 10) * 1000)
        );
        break;
      case "attention":
        flashAttention();
        break;
      default:
        break;
    }
  }

  function connectEvents() {
    if (state.shuttingDown) return;
    if (state.eventSource) state.eventSource.close();
    setConnection("connecting", "Connecting…");
    const es = new EventSource("/api/events");
    state.eventSource = es;
    es.onopen = () => {
      setConnection("connected", "Live");
      if (state.sseOpenedOnce) {
        fetchState().catch(() => undefined);
      }
      state.sseOpenedOnce = true;
    };
    es.onerror = () => {
      if (state.shuttingDown) {
        setConnection("error", "Stopped");
      } else {
        setConnection("error", "Reconnecting…");
      }
    };
    const kinds = [
      "status",
      "login",
      "progress",
      "websockets",
      "channels",
      "inventory",
      "kick",
      "settings",
      "process",
      "log",
      "notification",
      "attention",
    ];
    for (const kind of kinds) {
      es.addEventListener(kind, (event) => {
        let data;
        try {
          data = JSON.parse(event.data);
        } catch (err) {
          return;
        }
        handleEvent(kind, data);
      });
    }
  }

  function flashAttention() {
    document.body.classList.remove("attention");
    // force reflow so the animation restarts
    void document.body.offsetWidth;
    document.body.classList.add("attention");
    window.setTimeout(() => document.body.classList.remove("attention"), 1800);
  }

  // ----------------------------------------------------------- full state
  function applyFullState(data) {
    state.version = data.version || "";
    setText("version", state.version);
    state.status = data.status || "";
    state.process = data.process || null;
    state.login = data.login || null;
    state.progress = data.progress || null;
    state.websockets = data.websockets || [];
    state.channels = data.channels || { list: [], selected: null, watching: null, count: 0 };
    state.inventory = data.inventory || [];
    state.kick = data.kick || null;
    state.logs = data.logs || [];

    if (!state.filterInitialized && data.settings) {
      // In "selected games" mode the user picked the games, so show their
      // campaigns even when the account is not linked yet.
      state.filters.not_linked = data.settings.game_selection !== "all_except_excluded";
      state.filters.upcoming = true;
      state.filters.expired = false;
      state.filters.excluded = false;
      state.filters.finished = false;
      syncFilterCheckboxes();
      state.filterInitialized = true;
    }

    if (data.settings) {
      const oldLanguage = state.settings && state.settings.language;
      state.settings = data.settings;
      applyLabels();
      applyTheme();
      renderSettings();
      if (oldLanguage && oldLanguage !== data.settings.language) {
        // Language changed elsewhere; labels are already refreshed above.
      }
    }
    renderStatus();
    renderProcess();
    renderLogin();
    renderProgress();
    renderWebsockets();
    renderChannels();
    renderInventory();
    renderKick();
    rebuildLogs();
    if (data.notifications && data.notifications.length) {
      // Existing notifications on initial load are not re-toasted.
    }
  }

  async function fetchState() {
    const response = await fetch("/api/state", { cache: "no-store" });
    if (!response.ok) throw new Error(`State request failed (${response.status})`);
    const data = await response.json();
    applyFullState(data);
  }

  // ------------------------------------------------------------ settings UI
  async function updateSettings(patch) {
    const result = await api("/api/settings", patch);
    if (!result.ok) {
      showToast(result.error, "error", "Settings");
      renderSettings();
      return null;
    }
    applySettingsSnapshot(result.data);
    return result.data;
  }

  function syncFilterCheckboxes() {
    $("filter-not-linked").checked = Boolean(state.filters.not_linked);
    $("filter-upcoming").checked = Boolean(state.filters.upcoming);
    $("filter-expired").checked = Boolean(state.filters.expired);
    $("filter-excluded").checked = Boolean(state.filters.excluded);
    $("filter-finished").checked = Boolean(state.filters.finished);
  }

  function setupFilters() {
    const mapping = {
      "filter-not-linked": "not_linked",
      "filter-upcoming": "upcoming",
      "filter-expired": "expired",
      "filter-excluded": "excluded",
      "filter-finished": "finished",
    };
    for (const [id, key] of Object.entries(mapping)) {
      $(id).addEventListener("change", (event) => {
        state.filters[key] = event.target.checked;
        renderInventory();
        renderKick();
      });
    }
  }

  function setupPlatformTabs() {
    const buttons = Array.from(document.querySelectorAll(".subtab-btn"));
    for (const button of buttons) {
      button.addEventListener("click", () => {
        state.platformTab = button.dataset.platform;
        buttons.forEach((b) => {
          const active = b === button;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-selected", active ? "true" : "false");
        });
        document.querySelectorAll(".platform-panel").forEach((panel) => {
          panel.classList.toggle("is-active", panel.id === `platform-${state.platformTab}`);
        });
      });
    }
    $("refresh-campaigns-btn").addEventListener("click", async () => {
      const kick = state.platformTab === "kick";
      const result = await api(kick ? "/api/kick/refresh" : "/api/reload");
      const name = kick ? "Kick" : "Twitch";
      if (!result.ok) showToast(result.error, "error", name);
      else showToast(`${name} campaigns refreshing…`, "info");
    });
  }

  function setupSettingsEvents() {
    $("setting-language").addEventListener("change", async (event) => {
      const oldValue = state.settings.language;
      const snapshot = await updateSettings({ language: event.target.value });
      if (!snapshot) event.target.value = oldValue;
    });

    for (const [id, key] of [
      ["setting-game-selection", "game_selection"],
      ["setting-campaign-order", "campaign_order"],
    ]) {
      $(id).addEventListener("change", async (event) => {
        const snapshot = await updateSettings({ [key]: event.target.value });
        if (!snapshot) event.target.value = String(state.settings[key]);
      });
    }

    $("setting-dark-mode").addEventListener("change", async (event) => {
      const value = event.target.checked;
      document.body.classList.toggle("dark", value);
      const snapshot = await updateSettings({ dark_mode: value });
      if (!snapshot) {
        event.target.checked = !value;
        applyTheme();
      }
    });

    async function applyProxy() {
      const input = $("setting-proxy");
      const value = input.value.trim();
      const snapshot = await updateSettings({ proxy: value });
      if (snapshot) {
        input.blur();
        showToast("Proxy updated.", "success");
      } else {
        input.value = (state.settings && state.settings.proxy) || "";
      }
    }
    $("save-proxy-btn").addEventListener("click", applyProxy);
    $("setting-proxy").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        applyProxy();
      }
    });

    const toggleMappings = [
      ["setting-claim-notifications", "claim_notifications"],
      ["setting-enable-badges-emotes", "enable_badges_emotes"],
      ["setting-available-drops-check", "available_drops_check"],
      ["setting-twitch-enabled", "twitch_enabled"],
    ];
    for (const [id, key] of toggleMappings) {
      $(id).addEventListener("change", async (event) => {
        const value = event.target.checked;
        const snapshot = await updateSettings({ [key]: value });
        if (!snapshot) event.target.checked = !value;
      });
    }
  }

  function setupGameListEvents() {
    $("game-add-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("game-input");
      const name = input.value.trim();
      if (!name) return;
      const rules = gameRules();
      const existing = rules.list.find((item) => foldName(item) === foldName(name));
      if (existing) {
        state.gameSelected = existing;
        renderGameList();
        input.value = "";
        return;
      }
      const snapshot = await updateSettings({ [rules.key]: [...rules.list, name] });
      if (snapshot) {
        state.gameSelected = name;
        renderGameList();
        input.value = "";
      }
    });

    document.querySelectorAll("[data-game-action]").forEach((button) => {
      button.addEventListener("click", async () => {
        const rules = gameRules();
        const list = sortedGameList(rules);
        const action = button.dataset.gameAction;
        const index = list.indexOf(state.gameSelected);
        if (index < 0) {
          showToast("Select a game from the list first.", "error");
          return;
        }
        const [item] = list.splice(index, 1);
        if (action === "delete") {
          state.gameSelected = list.length ? list[Math.min(index, list.length - 1)] : null;
        } else if (action === "top") {
          list.unshift(item);
        } else if (action === "up") {
          list.splice(Math.max(0, index - 1), 0, item);
        } else if (action === "down") {
          list.splice(Math.min(list.length, index + 1), 0, item);
        } else if (action === "bottom") {
          list.push(item);
        }
        await updateSettings({ [rules.key]: list });
      });
    });
  }

  function setupChannelSelectionEvents() {
    $("setting-channel-order").addEventListener("change", async (event) => {
      const snapshot = await updateSettings({ channel_order: event.target.value });
      if (!snapshot) event.target.value = String(state.settings.channel_order);
    });
    $("setting-channel-watch").addEventListener("change", async (event) => {
      const value = event.target.value === "favourites";
      const snapshot = await updateSettings({ favourites_only: value });
      if (!snapshot) event.target.value = value ? "any" : "favourites";
    });

    document.querySelectorAll("form[data-name-list]").forEach((form) => {
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const key = form.dataset.nameList;
        const other = OTHER_LIST[key];
        const input = form.querySelector("input");
        const name = channelKey(input.value);
        if (!name) return;
        const items = nameListItems(key);
        if (items.includes(name)) {
          state.nameSelected[key] = name;
          renderChannelSelection();
          input.value = "";
          return;
        }
        // a channel is either a favourite or blocked, not both
        const snapshot = await updateSettings({
          [key]: [...items, name],
          [other]: nameListItems(other).filter((item) => item !== name),
        });
        if (snapshot) {
          state.nameSelected[key] = name;
          renderChannelSelection();
          input.value = "";
        }
      });
    });

    document.querySelectorAll("[data-name-action]").forEach((button) => {
      button.addEventListener("click", async () => {
        const key = button.dataset.list;
        const list = nameListItems(key);
        const index = list.indexOf(state.nameSelected[key]);
        if (index < 0) {
          showToast("Select a channel from the list first.", "error");
          return;
        }
        const [item] = list.splice(index, 1);
        const action = button.dataset.nameAction;
        if (action === "delete") {
          state.nameSelected[key] = list.length ? list[Math.min(index, list.length - 1)] : null;
        } else if (action === "top") {
          list.unshift(item);
        } else if (action === "up") {
          list.splice(Math.max(0, index - 1), 0, item);
        } else if (action === "down") {
          list.splice(Math.min(list.length, index + 1), 0, item);
        } else if (action === "bottom") {
          list.push(item);
        }
        await updateSettings({ [key]: list });
      });
    });
  }

  function setupLoginEvents() {
    $("login-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const payload = {
        username: $("login-username").value.trim(),
        password: $("login-password").value,
        token: $("login-token").value.trim(),
      };
      const result = await api("/api/login", payload);
      if (!result.ok) {
        showToast(result.error, "error", "Login");
      } else {
        $("login-password").value = "";
        $("login-token").value = "";
      }
    });

    $("redirect-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("redirect-url-input");
      const url = input.value.trim();
      if (!url) {
        showToast("Paste the redirect URL first.", "error", "Login");
        return;
      }
      if (!/(?:^|[#&?])access_token=/.test(url)) {
        showToast(
          "That URL does not contain an access_token. Copy the full address you were redirected to.",
          "error",
          "Login"
        );
        return;
      }
      const result = await api("/api/login", { redirect_url: url });
      if (!result.ok) {
        showToast(result.error, "error", "Login");
      } else {
        showToast("Authorization URL submitted; validating login…", "info");
      }
    });

    async function invalidateToken() {
      const result = await api("/api/invalidate");
      if (!result.ok) {
        showToast(result.error, "error", "Invalidate token");
      } else {
        showToast("Token invalidation requested.", "success");
      }
    }
    $("invalidate-btn").addEventListener("click", invalidateToken);
    $("help-invalidate-btn").addEventListener("click", invalidateToken);
  }

  function setupKickEvents() {
    $("kick-token-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("kick-token-input");
      const snapshot = await updateSettings({ kick_session_token: input.value.trim() });
      if (snapshot) {
        input.value = "";
        showToast(
          snapshot.kick_has_token ? "Kick token saved." : "Kick token cleared.",
          "success",
          "Kick"
        );
      }
    });

    async function clearKickToken() {
      const snapshot = await updateSettings({ kick_session_token: "" });
      if (snapshot) showToast("Kick session token cleared.", "success", "Kick");
    }
    $("kick-clear-btn").addEventListener("click", clearKickToken);
    $("help-kick-clear-btn").addEventListener("click", clearKickToken);

    $("kick-import-browser-btn").addEventListener("click", async () => {
      showToast("Looking for a Kick session cookie in your browsers…", "info");
      const result = await api("/api/kick/import-browser");
      if (!result.ok) {
        showToast(result.error, "error", "Kick");
      } else {
        applySettingsSnapshot(result.data);
        showToast("Kick session token imported from browser.", "success", "Kick");
      }
    });

    $("setting-kick-enabled").addEventListener("change", async (event) => {
      const value = event.target.checked;
      const snapshot = await updateSettings({ kick_enabled: value });
      if (!snapshot) event.target.checked = !value;
    });
  }

  function setupChannelsEvents() {
    const segButtons = Array.from(document.querySelectorAll("[data-channel-platform]"));
    for (const button of segButtons) {
      button.addEventListener("click", () => {
        state.channelPlatform = button.dataset.channelPlatform;
        segButtons.forEach((b) => b.classList.toggle("is-active", b === button));
        renderChannels();
      });
    }
    $("switch-channel-btn").addEventListener("click", async () => {
      const result = await api("/api/channels/switch");
      if (!result.ok) {
        showToast(result.error, "error", "Channel switch");
      } else {
        showToast("Switching channel…", "info");
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && state.channels && state.channels.selected !== null) {
        api("/api/channels/clear-selection").then((result) => {
          if (result.ok && result.data.channels) {
            state.channels = result.data.channels;
            renderChannels();
          }
        });
      }
    });
  }

  function setupTabs() {
    const buttons = Array.from(document.querySelectorAll(".tab-btn"));
    const panels = Array.from(document.querySelectorAll(".tab-panel"));
    for (const button of buttons) {
      button.addEventListener("click", () => {
        const tab = button.dataset.tab;
        buttons.forEach((b) => {
          const active = b === button;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-selected", active ? "true" : "false");
        });
        panels.forEach((panel) => {
          panel.classList.toggle("is-active", panel.id === `tab-${tab}`);
        });
        if (tab === "campaigns") {
          renderInventory();
          renderKick();
        }
        // keep the open tab in the address, so it survives a reload
        history.replaceState(null, "", tab === "main" ? location.pathname : `#${tab}`);
      });
    }
    const initial = location.hash.slice(1);
    if (initial && initial !== "main") {
      buttons.find((b) => b.dataset.tab === initial)?.click();
    }
    document.querySelectorAll("[data-goto-tab]").forEach((button) => {
      button.addEventListener("click", () => {
        document.querySelector(`[data-tab="${button.dataset.gotoTab}"]`)?.click();
      });
    });
  }

  function setupDumpEvents() {
    $("create-dump-btn").addEventListener("click", async () => {
      const result = await api("/api/dump");
      if (!result.ok) {
        showToast(result.error, "error", "Debug dump");
        return;
      }
      renderDump(result.data.dump);
      if (!result.data.pending) {
        showToast(
          "Twitch is disabled or logged out: the dump holds Kick's data only.",
          "info",
          "Debug dump"
        );
      }
    });
  }

  function setupMiscEvents() {
    $("scroll-log-btn").addEventListener("click", () => {
      const pre = $("log-output");
      pre.scrollTop = pre.scrollHeight;
    });

    $("close-server-btn").addEventListener("click", async () => {
      if (
        !window.confirm(
          "Stop the Better Drops Miner server? The miner process will exit."
        )
      ) {
        return;
      }
      state.shuttingDown = true;
      try {
        await api("/api/close");
      } catch (err) {
        // ignore - the server may close the connection while shutting down
      }
      if (state.eventSource) state.eventSource.close();
      setConnection("error", "Stopped");
      $("shutdown-overlay").classList.remove("hidden");
    });
  }

  async function init() {
    setupTabs();
    setupFilters();
    setupPlatformTabs();
    setupLoginEvents();
    setupSettingsEvents();
    setupGameListEvents();
    setupChannelSelectionEvents();
    setupKickEvents();
    setupChannelsEvents();
    setupDumpEvents();
    setupMiscEvents();
    connectEvents();
    try {
      await fetchState();
    } catch (err) {
      setConnection("error", "Connecting…");
      showToast("Could not load initial state; retrying via events.", "error");
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
