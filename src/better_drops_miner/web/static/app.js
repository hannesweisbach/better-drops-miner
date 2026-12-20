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
    kickFilters: {
      upcoming: true,
      expired: false,
      excluded: false,
      finished: false,
    },
    prioritySelected: null,
    excludeSelected: null,
    eventSource: null,
    shuttingDown: false,
    sseOpenedOnce: false,
    lastFatalError: null,
    lastLogId: 0,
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
    // Tab buttons for the platforms are proper nouns ("Twitch", "Kick").
    setText("tab-settings-btn", label("gui", "tabs", "settings"));
    setText("tab-help-btn", label("gui", "tabs", "help"));

    setText("lbl-status-name", label("gui", "status", "name"));
    setText("lbl-progress-name", label("gui", "progress", "name"));
    setText("lbl-progress-game", label("gui", "progress", "game"));
    setText("lbl-progress-campaign", label("gui", "progress", "campaign"));
    setText("lbl-progress-campaign-progress", label("gui", "progress", "campaign_progress"));
    setText("lbl-progress-drop", label("gui", "progress", "drop"));
    setText("lbl-progress-drop-progress", label("gui", "progress", "drop_progress"));
    setText("lbl-channels-name", label("gui", "channels", "name"));
    setText("switch-channel-btn", label("gui", "channels", "switch"));
    setText("th-channel", label("gui", "channels", "headings", "channel"));
    setText("th-status", label("gui", "channels", "headings", "status"));
    setText("th-game", label("gui", "channels", "headings", "game"));
    setText("th-viewers", label("gui", "channels", "headings", "viewers"));
    setText("lbl-output-name", label("gui", "output"));
    setText("lbl-websockets-name", label("gui", "websocket", "name"));
    // The Twitch login heading mirrors "Kick login" and stays untranslated.
    setText("lbl-login-username", label("gui", "login", "username"));
    setText("lbl-login-password", label("gui", "login", "password"));
    setText("lbl-login-token", label("gui", "login", "twofa_code"));
    setText("login-submit-btn", label("gui", "login", "button"));

    setText("lbl-inv-filter-name", label("gui", "inventory", "filter", "name"));
    setText("lbl-filter-not-linked", label("gui", "inventory", "filter", "not_linked"));
    setText("lbl-filter-upcoming", label("gui", "inventory", "filter", "upcoming"));
    setText("lbl-filter-expired", label("gui", "inventory", "filter", "expired"));
    setText("lbl-filter-excluded", label("gui", "inventory", "filter", "excluded"));
    setText("lbl-filter-finished", label("gui", "inventory", "filter", "finished"));
    setText("refresh-inventory-btn", label("gui", "inventory", "filter", "refresh"));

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
    setText("lbl-settings-priority", label("gui", "settings", "priority"));
    setText("lbl-settings-exclude", label("gui", "settings", "exclude"));
    setPlaceholder("priority-input", label("gui", "settings", "game_name"));
    setPlaceholder("exclude-input", label("gui", "settings", "game_name"));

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
    const fatalBox = $("fatal-error-box");
    if (fatalBox) {
      if (proc.fatal_error) {
        fatalBox.classList.remove("hidden");
        $("fatal-error-text").textContent = proc.fatal_error;
      } else {
        fatalBox.classList.add("hidden");
      }
    }
    renderOverview();
  }

  function renderProgress() {
    const p = state.progress;
    if (!p || !p.active) {
      $("progress-game").textContent = p?.campaign?.game || "...";
      $("progress-campaign").textContent = p?.campaign?.name || "...";
      $("progress-campaign-pct").textContent = p?.campaign?.percentage || "-%";
      $("progress-campaign-remaining").textContent =
        p?.campaign?.remaining_text || "—";
      $("progress-campaign-bar").style.width = "0%";
      $("progress-drop").textContent = p?.drop?.rewards || "...";
      $("progress-drop-pct").textContent = p?.drop?.percentage || "-%";
      $("progress-drop-remaining").textContent = p?.drop?.remaining_text || "—";
      $("progress-drop-bar").style.width = "0%";
      renderOverview();
      return;
    }
    $("progress-game").textContent = p.campaign.game;
    $("progress-campaign").textContent = p.campaign.name;
    $("progress-campaign-pct").textContent =
      p.campaign.percentage_full || p.campaign.percentage;
    $("progress-campaign-remaining").textContent = p.campaign.remaining_text;
    $("progress-campaign-bar").style.width = `${clamp(p.campaign.progress * 100, 0, 100)}%`;
    $("progress-drop").textContent = p.drop.rewards;
    $("progress-drop-pct").textContent = p.drop.percentage;
    $("progress-drop-remaining").textContent = p.drop.remaining_text;
    $("progress-drop-bar").style.width = `${clamp(p.drop.progress * 100, 0, 100)}%`;
    renderOverview();
  }

  function renderLogin() {
    const login = state.login;
    if (!login) return;
    $("login-status").textContent = login.status || "—";
    $("login-userid").textContent =
      login.user_id === null || login.user_id === undefined ? "—" : String(login.user_id);
    $("login-phase-pill").textContent = String(login.phase || "—").replaceAll("_", " ");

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

  function renderChannels() {
    const tbody = $("channels-tbody");
    const data = state.channels || { list: [] };
    tbody.replaceChildren();
    const items = data.list || [];
    $("channels-count").textContent = `${data.count ?? items.length}`;
    if (!items.length) {
      tbody.append(
        h("tr", {}, h("td", { colspan: "6", class: "empty-cell", text: "No channels." }))
      );
    } else {
      for (const ch of items) {
        const row = h(
          "tr",
          {
            dataset: { channelId: ch.id },
            class: `${ch.selected ? "is-selected" : ""} ${ch.watching ? "is-watching" : ""}`.trim(),
            title: ch.acl_based ? "ACL-based channel" : "",
          },
          h(
            "td",
            { class: "channel-cell" },
            h(
              "a",
              {
                href: ch.url,
                target: "_blank",
                rel: "noopener noreferrer",
                text: ch.name,
                onclick: (event) => event.stopPropagation(),
              }
            ),
            ch.watching
              ? h("span", { class: "badge badge-watching", text: "▶", title: "Watching" })
              : null
          ),
          h(
            "td",
            {},
            h("span", {
              class: `badge badge-${ch.status}`,
              text: ch.status_text,
            })
          ),
          h("td", { text: ch.game || "—" }),
          h(
            "td",
            { class: "center" },
            h("span", {
              class: ch.drops_enabled ? "yes" : "no",
              text: ch.drops_enabled ? "✔" : "✗",
            })
          ),
          h(
            "td",
            { class: "center" },
            h("span", {
              class: ch.acl_based ? "yes" : "no",
              text: ch.acl_based ? "✔" : "✗",
            })
          ),
          h("td", {
            class: "right",
            text: ch.viewers === null || ch.viewers === undefined ? "" : String(ch.viewers),
          })
        );
        row.addEventListener("click", () => selectChannel(ch.id));
        tbody.append(row);
      }
    }
    $("switch-channel-btn").disabled = data.selected === null || data.selected === undefined;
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

  function foldName(name) {
    return String(name || "").trim().toLowerCase();
  }

  // Mirrors selection.GameRules: in "selected" mode only the games on the
  // Priority list are mined; in "all_except_excluded" mode every game but
  // the ones on the Exclude list.
  function gameRules() {
    const settings = state.settings || {};
    const whitelist = settings.game_selection !== "all_except_excluded";
    const selected = new Set((settings.priority || []).map(foldName));
    const excluded = new Set((settings.exclude || []).map(foldName));
    return {
      whitelist,
      allows(name) {
        const game = foldName(name);
        return whitelist ? selected.has(game) : !excluded.has(game);
      },
    };
  }

  function renderInventory() {
    const container = $("inventory-list");
    container.replaceChildren();
    if (!state.settings) return;

    const filters = state.filters;
    const rules = gameRules();

    const visible = (state.inventory || []).filter((campaign) => {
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
      if (!(filters.finished || !campaign.finished)) return false;
      return true;
    });

    if (!visible.length) {
      const text =
        (state.inventory || []).length === 0
          ? "No campaigns loaded yet. Log in to fetch your inventory."
          : "No campaigns match the current filters.";
      container.append(h("div", { class: "empty-state", text }));
      return;
    }

    for (const campaign of visible) {
      const image = h("img", {
        class: "campaign-image",
        src: campaign.image_url,
        alt: "",
        loading: "lazy",
        referrerpolicy: "no-referrer",
      });
      image.addEventListener("error", () => {
        image.style.visibility = "hidden";
      });

      const info = h("div", { class: "campaign-info" });
      info.append(
        h("div", { class: "campaign-name", text: campaign.name }),
        h("div", { class: "campaign-game", text: campaign.game.name }),
        h("div", {
          class: `campaign-status status-${campaign.status}`,
          text: campaign.status_text,
        })
      );

      const timeLabel = campaign.upcoming
        ? formatTemplate(label("gui", "inventory", "starts") || "Starts: {time}", {
            time: formatTs(campaign.starts_at),
          })
        : formatTemplate(label("gui", "inventory", "ends") || "Ends: {time}", {
            time: formatTs(campaign.ends_at),
          });
      info.append(h("div", { class: "muted small", text: timeLabel }));

      const linkedText = campaign.eligible
        ? label("gui", "inventory", "status", "linked") || "Linked ✔"
        : label("gui", "inventory", "status", "not_linked") || "Not Linked ❌";
      info.append(
        h("a", {
          href: campaign.link_url || "#",
          target: "_blank",
          rel: "noopener noreferrer",
          text: linkedText,
          style: campaign.eligible ? "color: var(--green)" : "color: var(--red)",
        })
      );

      const allowedTitle = label("gui", "inventory", "allowed_channels") || "Allowed Channels:";
      const allowedNames =
        campaign.allowed_channels && campaign.allowed_channels.length
          ? campaign.allowed_channels.join("\n")
          : label("gui", "inventory", "all_channels") || "All";
      info.append(
        h("div", {
          class: "campaign-allowed",
          text: `${allowedTitle}\n${allowedNames}`,
        })
      );

      const dropsRow = h("div", { class: "drops-row" });
      for (const drop of campaign.drops || []) {
        const benefits = h("div", { class: "drop-benefits" });
        for (const benefit of drop.benefits || []) {
          const img = h("img", {
            src: benefit.image_url,
            alt: "",
            loading: "lazy",
            referrerpolicy: "no-referrer",
          });
          img.addEventListener("error", () => {
            img.style.visibility = "hidden";
          });
          benefits.append(
            h(
              "div",
              { class: "benefit", title: `${benefit.name} (${benefit.type})` },
              img,
              h("span", { class: "benefit-name", text: benefit.name })
            )
          );
        }
        const dropCard = h(
          "div",
          { class: "drop-card", title: drop.name || "" },
          benefits,
          h("div", {
            class: `drop-progress progress-${drop.progress_code}`,
            text: drop.progress_text || "",
          })
        );
        dropsRow.append(dropCard);
      }

      const card = h("article", { class: "campaign-card" }, image, info, dropsRow);
      container.append(card);
    }
  }

  function renderOverview() {
    // Twitch tile (Main-page platform overview).
    const twitchEnabled = !state.settings || state.settings.twitch_enabled !== false;
    const twPill = $("ov-twitch-pill");
    if (twPill) twPill.textContent = twitchEnabled ? (state.process?.state || "—") : "Disabled";
    setText("ov-twitch-status", state.status || "—");
    const twDetail = $("ov-twitch-detail");
    if (twDetail) {
      let detail = "Not watching";
      const watching = (state.channels?.list || []).find((c) => c.watching);
      if (!twitchEnabled) detail = "Disabled in Settings";
      else if (watching) detail = `Watching ${watching.name}`;
      else if (state.progress?.active) detail = `${state.progress.campaign.game}: ${state.progress.campaign.name}`;
      else if (state.login?.user_id) detail = `Logged in (user ${state.login.user_id})`;
      else if (state.login?.status) detail = state.login.status;
      twDetail.textContent = detail;
    }
    // Kick tile.
    const kick = state.kick;
    if (!kick) return;
    const pillText = kick.current_channel
      ? "Watching"
      : kick.enabled
        ? kick.has_token
          ? "Enabled"
          : "No token"
        : "Disabled";
    const kPill = $("ov-kick-pill");
    if (kPill) kPill.textContent = pillText;
    setText("ov-kick-status", kick.status || "—");
    const kDetail = $("ov-kick-detail");
    if (kDetail) {
      let detail = kick.current_channel ? `Watching kick.com/${kick.current_channel}` : "Not watching";
      const current = (kick.campaigns || []).find((c) => c.id === kick.current_campaign_id);
      if (current) {
        const reward = (current.rewards || []).find((r) => !r.claimed);
        detail += ` — ${current.name}`;
        if (reward) detail += ` (${Math.round((reward.progress || 0) * 100)}% of ${reward.required_units} min)`;
      }
      kDetail.textContent = detail;
    }
  }

  function renderKick() {
    const kick = state.kick;
    if (!kick) return;
    setText("kick-status", kick.status || "—");
    const pillText = kick.current_channel
      ? "Watching"
      : kick.enabled
        ? kick.has_token
          ? "Enabled"
          : "No token"
        : "Disabled";
    const statePill = $("kick-state-pill");
    if (statePill) statePill.textContent = pillText;
    const helpKickClear = $("help-kick-clear-btn");
    if (helpKickClear) helpKickClear.disabled = !kick.has_token;
    renderOverview();
    const channelPill = $("kick-channel-pill");
    if (channelPill) {
      channelPill.textContent = kick.current_channel
        ? `Watching kick.com/${kick.current_channel}`
        : "Not watching";
    }
    const tokenState = $("kick-token-state");
    if (tokenState) tokenState.textContent = kick.has_token ? "Token saved" : "No token";
    const errorBox = $("kick-error");
    if (errorBox) {
      if (kick.error) {
        errorBox.textContent = kick.error;
        errorBox.classList.remove("hidden");
      } else {
        errorBox.classList.add("hidden");
      }
    }

    const container = $("kick-campaigns-list");
    if (!container) return;
    container.replaceChildren();
    const campaigns = kick.campaigns || [];
    if (!campaigns.length) {
      container.append(
        h("div", { class: "empty-state", text: "No Kick campaigns loaded yet. Enable Kick and save a session token." })
      );
      return;
    }
    // Mirror the Twitch inventory filters (no "not linked" here: Kick
    // campaigns carry no per-campaign link state in their API payload).
    const nowMs = Date.now();
    const rules = gameRules();
    const visibleCampaigns = campaigns.filter((campaign) => {
      const upcoming = !!campaign.starts_at && campaign.starts_at * 1000 > nowMs;
      const expired = !!campaign.ends_at && campaign.ends_at * 1000 < nowMs;
      if (
        !(
          campaign.active ||
          (state.kickFilters.upcoming && upcoming) ||
          (state.kickFilters.expired && expired)
        )
      ) {
        return false;
      }
      const gameName = campaign.game && campaign.game.name;
      if (!(state.kickFilters.excluded || rules.allows(gameName))) return false;
      if (!(state.kickFilters.finished || !campaign.finished)) return false;
      return true;
    });
    if (!visibleCampaigns.length) {
      container.append(
        h("div", { class: "empty-state", text: "No Kick campaigns match the current filters." })
      );
      return;
    }
    for (const campaign of visibleCampaigns) {
      const info = h("div", { class: "campaign-info" });
      const watching = kick.current_campaign_id === campaign.id;
      info.append(
        h("div", { class: "campaign-name", text: campaign.name }),
        h("div", { class: "campaign-game", text: (campaign.game && campaign.game.name) || "" }),
        h("div", {
          class: `campaign-status status-${campaign.finished ? "claimed" : campaign.active ? "active" : "expired"}`,
          text: watching ? "Watching" : campaign.finished ? "Finished" : campaign.progress_status || campaign.status || "",
        })
      );
      if (campaign.ends_at) {
        info.append(h("div", { class: "muted small", text: `Ends: ${formatTs(campaign.ends_at)}` }));
      }
      const channelNames = (campaign.channels || []).map((ch) => ch.username || ch.slug);
      info.append(
        h("div", {
          class: "campaign-allowed",
          text: `Channels: ${channelNames.length ? channelNames.join(", ") : "All live channels in this category"}`,
        })
      );
      const rewardsRow = h("div", { class: "drops-row" });
      for (const reward of campaign.rewards || []) {
        const pct = Math.round((reward.progress || 0) * 100);
        const rewardText = reward.claimed
          ? `${reward.name} — claimed`
          : `${reward.name} — ${pct}% of ${reward.required_units} min`;
        rewardsRow.append(
          h(
            "div",
            { class: "drop-card", title: reward.name || "" },
            h("div", { class: `drop-progress progress-${reward.claimed ? "claimed" : pct > 0 ? "in_progress" : "not_started"}`, text: rewardText })
          )
        );
      }
      const cardChildren = [];
      if (campaign.game_image) {
        const image = h("img", {
          class: "campaign-image",
          src: campaign.game_image,
          alt: "",
          loading: "lazy",
          referrerpolicy: "no-referrer",
        });
        image.addEventListener("error", () => {
          image.style.visibility = "hidden";
        });
        cardChildren.push(image);
      }
      cardChildren.push(info, rewardsRow);
      container.append(h("article", { class: "campaign-card" }, ...cardChildren));
    }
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

    // Datalist suggestions
    const games = settings.games || [];
    const datalist = $("game-names");
    datalist.replaceChildren(
      ...games.map((name) => h("option", { value: name }))
    );

    // Priority list
    renderPriorityList();
    renderExcludeList();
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

  function renderPriorityList() {
    const list = $("priority-list");
    if (!list || !state.settings) return;
    const items = state.settings.priority || [];
    list.replaceChildren();
    if (!items.length) {
      list.append(
        h("li", { class: "empty-hint", text: "No priority games yet." })
      );
      state.prioritySelected = null;
      return;
    }
    if (
      state.prioritySelected === null ||
      state.prioritySelected < 0 ||
      state.prioritySelected >= items.length
    ) {
      state.prioritySelected = null;
    }
    items.forEach((name, index) => {
      const li = h("li", {
        text: name,
        class: state.prioritySelected === index ? "is-selected" : "",
      });
      li.addEventListener("click", () => {
        state.prioritySelected = index;
        renderPriorityList();
      });
      list.append(li);
    });
  }

  function renderExcludeList() {
    const list = $("exclude-list");
    if (!list || !state.settings) return;
    const items = [...(state.settings.exclude || [])].sort((a, b) =>
      a.localeCompare(b)
    );
    list.replaceChildren();
    if (!items.length) {
      list.append(h("li", { class: "empty-hint", text: "No excluded games yet." }));
      state.excludeSelected = null;
      return;
    }
    if (
      state.excludeSelected === null ||
      state.excludeSelected < 0 ||
      state.excludeSelected >= items.length
    ) {
      state.excludeSelected = null;
    }
    items.forEach((name, index) => {
      const li = h("li", {
        text: name,
        class: state.excludeSelected === index ? "is-selected" : "",
      });
      li.addEventListener("click", () => {
        state.excludeSelected = index;
        renderExcludeList();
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
      });
    }
    const kickMapping = {
      "kick-filter-upcoming": "upcoming",
      "kick-filter-expired": "expired",
      "kick-filter-excluded": "excluded",
      "kick-filter-finished": "finished",
    };
    for (const [id, key] of Object.entries(kickMapping)) {
      $(id).addEventListener("change", (event) => {
        state.kickFilters[key] = event.target.checked;
        renderKick();
      });
    }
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

  function setupPriorityEvents() {
    $("priority-add-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("priority-input");
      const name = input.value.trim();
      if (!name) return;
      const list = [...((state.settings && state.settings.priority) || [])];
      if (list.includes(name)) {
        state.prioritySelected = list.indexOf(name);
        renderPriorityList();
        input.value = "";
        return;
      }
      list.push(name);
      const snapshot = await updateSettings({ priority: list });
      if (snapshot) {
        state.prioritySelected = list.length - 1;
        renderPriorityList();
        input.value = "";
      }
    });

    document.querySelectorAll("[data-priority-action]").forEach((button) => {
      button.addEventListener("click", async () => {
        const list = [...((state.settings && state.settings.priority) || [])];
        const action = button.dataset.priorityAction;
        const index = state.prioritySelected;
        if (index === null || index < 0 || index >= list.length) {
          showToast("Select a game from the priority list first.", "error");
          return;
        }
        const previousIndex = index;
        let nextIndex = index;
        if (action === "delete") {
          list.splice(index, 1);
          nextIndex = list.length ? Math.min(index, list.length - 1) : null;
        } else if (action === "top") {
          const [item] = list.splice(index, 1);
          list.unshift(item);
          nextIndex = 0;
        } else if (action === "up") {
          if (index === 0) return;
          const [item] = list.splice(index, 1);
          list.splice(index - 1, 0, item);
          nextIndex = index - 1;
        } else if (action === "down") {
          if (index === list.length - 1) return;
          const [item] = list.splice(index, 1);
          list.splice(index + 1, 0, item);
          nextIndex = index + 1;
        } else if (action === "bottom") {
          const [item] = list.splice(index, 1);
          list.push(item);
          nextIndex = list.length - 1;
        }
        state.prioritySelected = nextIndex;
        renderPriorityList();
        const snapshot = await updateSettings({ priority: list });
        if (!snapshot) {
          state.prioritySelected = previousIndex;
          renderPriorityList();
        }
      });
    });
  }

  function setupExcludeEvents() {
    $("exclude-add-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("exclude-input");
      const name = input.value.trim();
      if (!name) return;
      const list = [...((state.settings && state.settings.exclude) || [])];
      if (list.includes(name)) {
        input.value = "";
        return;
      }
      list.push(name);
      const snapshot = await updateSettings({ exclude: list });
      if (snapshot) input.value = "";
    });

    $("exclude-delete-btn").addEventListener("click", async () => {
      const items = [...((state.settings && state.settings.exclude) || [])].sort((a, b) =>
        a.localeCompare(b)
      );
      const index = state.excludeSelected;
      if (index === null || index < 0 || index >= items.length) {
        showToast("Select a game from the exclude list first.", "error");
        return;
      }
      const previousIndex = index;
      items.splice(index, 1);
      state.excludeSelected = items.length ? Math.min(index, items.length - 1) : null;
      renderExcludeList();
      const snapshot = await updateSettings({ exclude: items });
      if (!snapshot) {
        state.excludeSelected = previousIndex;
        renderExcludeList();
      }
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

    $("help-kick-clear-btn").addEventListener("click", async () => {
      const snapshot = await updateSettings({ kick_session_token: "" });
      if (snapshot) showToast("Kick session token cleared.", "success", "Kick");
    });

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

    $("kick-refresh-btn").addEventListener("click", async () => {
      const result = await api("/api/kick/refresh");
      if (!result.ok) {
        showToast(result.error, "error", "Kick");
      } else {
        showToast("Kick campaigns refreshing…", "info");
      }
    });
  }

  function setupChannelsEvents() {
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
        if (tab === "inventory") renderInventory();
      });
    }
    document.querySelectorAll("[data-goto-tab]").forEach((button) => {
      button.addEventListener("click", () => {
        document.querySelector(`[data-tab="${button.dataset.gotoTab}"]`)?.click();
      });
    });
  }

  function setupMiscEvents() {
    $("scroll-log-btn").addEventListener("click", () => {
      const pre = $("log-output");
      pre.scrollTop = pre.scrollHeight;
    });

    $("refresh-inventory-btn").addEventListener("click", async () => {
      try {
        await fetchState();
        showToast("Inventory view refreshed.", "info");
      } catch (err) {
        showToast("Could not refresh state.", "error");
      }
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
    setupLoginEvents();
    setupSettingsEvents();
    setupPriorityEvents();
    setupExcludeEvents();
    setupKickEvents();
    setupChannelsEvents();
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
