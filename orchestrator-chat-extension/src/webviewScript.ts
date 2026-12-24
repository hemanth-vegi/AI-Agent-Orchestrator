import { PROVIDER_NAMES, TOOL_MARKUP } from "./liveTurn";

/**
 * The chat panel's script. String.raw keeps every backslash as written, so escapes reach the
 * browser unchanged. A backtick or a dollar-brace would end the template: write \x60 instead.
 */
const SCRIPT = String.raw`
    function reportWebviewError(kind, detail) {
      const message = kind + ": " + ((detail && (detail.stack || detail.message)) || String(detail));
      console.error("[Webview " + kind + "]", detail);
      try {
        const target = document.getElementById("output");
        if (target) {
          target.textContent += "\n[UI Error] " + message + "\n";
          target.scrollTop = target.scrollHeight;
        }
        const statusEl = document.getElementById("status");
        if (statusEl) statusEl.textContent = "Error: " + message.split("\n")[0].slice(0, 200);
      } catch (ignored) {}
    }
    window.addEventListener("error", function(e) {
      reportWebviewError("Error Boundary", e.error || e.message);
    });
    window.addEventListener("unhandledrejection", function(e) {
      reportWebviewError("Unhandled Rejection", e.reason);
    });

    const vscode = acquireVsCodeApi();
    const messages = document.getElementById("messages");
    const prompt = document.getElementById("prompt");
    const send = document.getElementById("send");
    const status = document.getElementById("status");
    const output = document.getElementById("output");

    // ------------------------------------------------------------ helpers

    function findEl(id) {
      try {
        if (typeof document.querySelector === "function") return document.querySelector("#" + id);
      } catch (e) {}
      return null;
    }

    function on(el, name, handler) {
      if (el) el.addEventListener(name, handler);
    }

    function toggleClass(el, name, enabled) {
      if (!el || !el.classList) return;
      if (enabled) el.classList.add(name);
      else el.classList.remove(name);
    }

    function setAttr(el, name, value) {
      if (el && typeof el.setAttribute === "function") el.setAttribute(name, value);
    }

    function clearChildren(el) {
      if (!el) return;
      if (typeof el.replaceChildren === "function") {
        el.replaceChildren();
      } else {
        while (el.firstChild) el.removeChild(el.firstChild);
      }
    }

    function removeNode(node) {
      if (node && node.parentNode) node.parentNode.removeChild(node);
    }

    function make(tag, className, text) {
      const el = document.createElement(tag);
      if (className) el.className = className;
      if (text !== undefined) el.textContent = text;
      return el;
    }

    function makeButton(className, text, onClick) {
      const btn = make("button", className, text);
      btn.type = "button";
      btn.addEventListener("click", onClick);
      return btn;
    }

    const ICON_PATHS = {
      check: '<path d="M3.5 8.5l3 3 6-7"/>',
      cross: '<path d="M4.5 4.5l7 7M11.5 4.5l-7 7"/>',
      warning: '<path d="M8 2.5l6 10.5H2z"/><path d="M8 6.5v3M8 11.4v.1"/>',
      chevron: '<path d="M6 4l4 4-4 4"/>',
      edit: '<path d="M3 13l.6-2.6 7-7 2 2-7 7z"/>',
      trash: '<path d="M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.5 8.5h6l.5-8.5"/>',
    };

    function makeIcon(name, className) {
      const span = make("span", "icon " + (className || ""));
      span.innerHTML = '<svg viewBox="0 0 16 16" aria-hidden="true">' + ICON_PATHS[name] + "</svg>";
      return span;
    }

    // Follow new content only while the reader is already at the bottom.
    function isAtBottom() {
      const gap = messages.scrollHeight - messages.scrollTop - messages.clientHeight;
      return !(gap > 80);
    }

    function scrollToEnd() {
      messages.scrollTop = messages.scrollHeight;
    }

    // Stay at the end when the composer, the logs, or the review bar takes some of the height.
    // Only the reader scrolling up releases it: a resize also leaves a gap, but moves nothing.
    let pinnedToEnd = true;
    let lastScrollTop = 0;
    on(messages, "scroll", function() {
      if (isAtBottom()) pinnedToEnd = true;
      else if (messages.scrollTop < lastScrollTop) pinnedToEnd = false;
      lastScrollTop = messages.scrollTop;
    });
    if (typeof ResizeObserver === "function") {
      new ResizeObserver(function() { if (pinnedToEnd) scrollToEnd(); }).observe(messages);
    }

    function escapeHtml(str) {
      return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function providerName(provider) {
      const raw = String(provider || "").trim();
      return PROVIDER_NAMES[raw.toLowerCase()] || (raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : "");
    }

    function formatCompactNumber(num) {
      const n = Number(num) || 0;
      if (n >= 999950) return (n / 1000000).toFixed(1).replace(/\.0$/, "") + "M";
      if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
      return String(Math.round(n));
    }

    function formatDuration(ms) {
      const seconds = Math.max(0, Number(ms) || 0) / 1000;
      if (seconds < 60) return seconds.toFixed(1) + "s";
      return Math.floor(seconds / 60) + "m " + String(Math.floor(seconds % 60)).padStart(2, "0") + "s";
    }

    // ------------------------------------------------------------ elements and state

    const emptyState = findEl("empty-state");
    const historyBtn = findEl("history-btn");
    const newChatBtn = findEl("new-chat-btn");
    const settingsBtn = findEl("settings-btn");
    const preferredAgentList = findEl("preferred-agent-list");
    const telemetryBar = findEl("telemetry-bar");
    const telemetryModelPill = findEl("telemetry-model-pill");
    const telemetryTurn = findEl("telemetry-turn");
    const telemetryTurnSplit = findEl("telemetry-turn-split");
    const telemetrySession = findEl("telemetry-session");
    const sessionsDrawer = findEl("sessions-drawer");
    const sessionSearch = findEl("session-search");
    const sessionsList = findEl("sessions-list");
    const exportMdBtn = findEl("export-md-btn");
    const autocompletePopup = findEl("autocomplete-popup");
    const logsToggle = findEl("logs-toggle");
    const logsPanel = findEl("logs-panel");

    const diagnosticBanner = findEl("diagnostic-banner");
    const diagnosticBannerTitle = findEl("diagnostic-banner-title");
    const diagnosticBannerReason = findEl("diagnostic-banner-reason");
    const diagnosticBannerMeta = findEl("diagnostic-banner-meta");
    const diagnosticResetBtn = findEl("diagnostic-reset-btn");
    const targetPathValue = findEl("target-path-value");
    const targetSourceTag = findEl("target-source-tag");

    const contextChipsBar = findEl("context-chips-bar");
    const activeEditorPill = findEl("active-editor-pill");
    const activeEditorPillLabel = findEl("active-editor-pill-label");
    const attachBtn = findEl("attach-btn");

    const modelTrigger = findEl("model-optimizer-trigger");
    const modelLabel = findEl("model-optimizer-label");
    const modelPopover = findEl("model-optimizer-popover");
    const modeTrigger = findEl("mode-policy-trigger");
    const modeLabel = findEl("mode-policy-label");
    const policyLabel = findEl("policy-label");
    const modePopover = findEl("mode-policy-popover");

    const diffReviewPanel = findEl("diff-review-panel");
    const diffFileCount = findEl("diff-file-count");
    const diffLineStats = findEl("diff-line-stats");
    const diffFileList = findEl("diff-file-list");

    let workflow = "agent";
    let executionPolicy = "auto_approve_safe";
    let optimizeTier = "standard";
    let preferredAgent = "";
    let turnWorkflow = "agent";
    let lastSubmittedText = "";
    let isGenerating = false;
    let activeEditorData = null;
    let activeEditorEnabled = false;
    let availableModels = [];
    let activeModel = null;
    let tokenTotals = null;
    let attachedFiles = [];
    let savedSessions = [];
    let activeSessionId = undefined;

    function updateEmptyState() {
      if (emptyState) emptyState.hidden = messages.children.length > 0;
    }

    function appendToChat(node) {
      const follow = isAtBottom();
      messages.appendChild(node);
      updateEmptyState();
      if (follow) scrollToEnd();
    }

    // ------------------------------------------------------------ staged changes bar

    function fillLineStats(el, additions, deletions) {
      clearChildren(el);
      el.append(
        make("span", "diff-stat-add", "+" + (additions || 0)),
        make("span", "diff-stat-del", "-" + (deletions || 0)),
      );
    }

    function renderDiffReviewPanel(summary) {
      if (!diffReviewPanel || !summary) return;
      const count = summary.modifiedCount || 0;
      if (count <= 0) {
        hideDiffReviewPanel();
        return;
      }
      if (diffFileCount) diffFileCount.textContent = count === 1 ? "1 file changed" : count + " files changed";
      if (diffLineStats) fillLineStats(diffLineStats, summary.totalAdditions, summary.totalDeletions);
      if (diffFileList) {
        clearChildren(diffFileList);
        (summary.details || []).forEach(function(item) {
          const row = makeButton("diff-file-row", undefined, function() {
            vscode.postMessage({ type: "openStagedDiff", path: item.filePath });
          });
          row.title = "Open diff for " + item.filePath;
          const stats = make("span", "diff-line-stats");
          fillLineStats(stats, item.additions, item.deletions);
          row.append(make("span", "diff-file-name", item.name || item.filePath), stats);
          diffFileList.appendChild(row);
        });
      }
      toggleClass(diffReviewPanel, "hidden", false);
    }

    function hideDiffReviewPanel() {
      toggleClass(diffReviewPanel, "hidden", true);
      clearChildren(diffFileList);
    }

    on(findEl("btn-reject-all"), "click", function() {
      vscode.postMessage({ type: "REJECT_ALL" });
    });
    on(findEl("btn-accept-all"), "click", function() {
      vscode.postMessage({ type: "ACCEPT_ALL" });
    });

    // ------------------------------------------------------------ header, banner, status

    on(diagnosticResetBtn, "click", function() {
      diagnosticResetBtn.disabled = true;
      diagnosticResetBtn.textContent = "Resetting...";
      vscode.postMessage({ type: "resetState" });
    });

    on(targetPathValue, "click", function() {
      vscode.postMessage({ type: "openTargetFolder" });
    });

    function applyDerivedOrchestratorState(derived) {
      if (!derived || typeof derived !== "object") return;
      status.textContent = derived.footerText || "Ready.";
      toggleClass(status, "status-error", derived.statusBarBg === "error");
      toggleClass(status, "status-warning", derived.statusBarBg === "warning" && derived.kind !== "running");
      const banner = derived.banner;
      const show = Boolean(banner && banner.reason);
      toggleClass(diagnosticBanner, "open", show);
      if (!show) return;
      toggleClass(diagnosticBanner, "error", banner.severity === "error");
      if (diagnosticBannerTitle) diagnosticBannerTitle.textContent = banner.title || "Orchestrator notice";
      if (diagnosticBannerReason) diagnosticBannerReason.textContent = banner.reason;
      if (diagnosticBannerMeta) {
        diagnosticBannerMeta.textContent = [banner.runId ? "Run " + banner.runId : "", banner.detail, banner.timestamp]
          .filter(Boolean).join(" · ");
      }
      if (diagnosticResetBtn) {
        diagnosticResetBtn.disabled = false;
        diagnosticResetBtn.textContent = "Reset State";
        diagnosticResetBtn.hidden = banner.canReset === false;
      }
    }

    const TARGET_SOURCES = {
      dynamic_target: "From prompt",
      active_file: "File folder",
      configured_default: "Default",
    };

    function applyWorkspaceInfo(info) {
      if (!targetPathValue) return;
      const targetPath = info.targetPath || "";
      const parts = targetPath.split(/[\\/]/).filter(Boolean);
      targetPathValue.textContent = parts[parts.length - 1] || "No workspace open";
      targetPathValue.title = targetPath ? "Files are saved in " + targetPath + ". Click to show the folder." : "No workspace folder is open";
      if (targetSourceTag) {
        targetSourceTag.textContent = TARGET_SOURCES[info.source] || "";
        targetSourceTag.hidden = !TARGET_SOURCES[info.source];
      }
    }

    on(newChatBtn, "click", function() {
      if (!isGenerating) vscode.postMessage({ type: "newSession" });
    });
    on(settingsBtn, "click", function() {
      vscode.postMessage({ type: "openSettings" });
    });
    on(exportMdBtn, "click", function() {
      vscode.postMessage({ type: "exportMarkdown" });
    });
    on(logsToggle, "click", function() {
      if (!logsPanel) return;
      const open = logsPanel.classList.contains("hidden");
      toggleClass(logsPanel, "hidden", !open);
      setAttr(logsToggle, "aria-expanded", String(open));
      if (open) output.scrollTop = output.scrollHeight;
    });

    // Send turns into Stop while a run is active, so there is only one button to look for.
    function setGeneratingState(value) {
      isGenerating = Boolean(value);
      toggleClass(send, "is-running", isGenerating);
      send.title = isGenerating ? "Stop" : "Send (Enter)";
      setAttr(send, "aria-label", isGenerating ? "Stop" : "Send");
      toggleClass(telemetryBar, "live", isGenerating);
      if (newChatBtn) newChatBtn.disabled = isGenerating;
      setAttr(messages, "aria-busy", String(isGenerating));
      toggleClass(messages, "generating", isGenerating);
    }

    // ------------------------------------------------------------ telemetry strip

    function updateModelPill() {
      if (!telemetryModelPill) return;
      const hasModel = activeModel && (activeModel.provider || activeModel.model);
      if (!hasModel) {
        telemetryModelPill.textContent = "Auto";
        telemetryModelPill.title = "The model is chosen when you send a message";
        return;
      }
      const model = String(activeModel.model || "");
      telemetryModelPill.textContent = [providerName(activeModel.provider), model === "openrouter/free" ? model : model.split("/").pop()].filter(Boolean).join(" · ");
      telemetryModelPill.title = [activeModel.label, activeModel.provider, model].filter(Boolean).join(" / ");
    }

    function formatTokens(count) {
      return (count && count.estimated ? "~" : "") + formatCompactNumber(count && count.total);
    }

    function updateTokenCounters() {
      const turn = tokenTotals && tokenTotals.turn;
      const session = tokenTotals && tokenTotals.session;
      if (telemetryTurn) {
        telemetryTurn.textContent = "Turn: " + formatTokens(turn);
        telemetryTurn.title = turn ? turn.input + " in / " + turn.output + " out" + (turn.estimated ? " (estimated)" : "") : "";
      }
      if (telemetryTurnSplit) {
        telemetryTurnSplit.textContent = turn && turn.output > 0
          ? "(" + formatCompactNumber(turn.input) + " in / " + formatCompactNumber(turn.output) + " out)"
          : "";
      }
      if (telemetrySession) {
        telemetrySession.textContent = "Session: " + formatTokens(session);
        telemetrySession.title = session ? session.input + " in / " + session.output + " out" + (session.estimated ? " (partly estimated)" : "") : "";
      }
    }

    // ------------------------------------------------------------ popovers

    const popovers = [[modelTrigger, modelPopover], [modeTrigger, modePopover]];

    function closeAllPopovers() {
      popovers.forEach(function(pair) {
        toggleClass(pair[1], "open", false);
        setAttr(pair[0], "aria-expanded", "false");
      });
      toggleClass(autocompletePopup, "open", false);
    }

    popovers.forEach(function(pair) {
      on(pair[0], "click", function(e) {
        if (e && e.stopPropagation) e.stopPropagation();
        const wasOpen = pair[1] && pair[1].classList.contains("open");
        closeAllPopovers();
        if (wasOpen) return;
        toggleClass(pair[1], "open", true);
        setAttr(pair[0], "aria-expanded", "true");
        // config.json may have changed since the list was last read.
        if (pair[1] === modelPopover) vscode.postMessage({ type: "getModels" });
      });
    });

    window.addEventListener("click", closeAllPopovers);
    window.addEventListener("keydown", function(e) {
      if (!e || e.key !== "Escape") return;
      closeAllPopovers();
      toggleClass(sessionsDrawer, "open", false);
    });

    on(modelPopover, "click", function(e) {
      if (e && e.stopPropagation) e.stopPropagation();
      const item = e && e.target && e.target.closest ? e.target.closest(".popover-item") : null;
      if (!item) return;
      if (item.dataset.tier) optimizeTier = item.dataset.tier;
      else if (item.dataset.agent !== undefined) preferredAgent = item.dataset.agent;
      updateUiStateDisplays();
      closeAllPopovers();
    });

    on(modePopover, "click", function(e) {
      if (e && e.stopPropagation) e.stopPropagation();
      const item = e && e.target && e.target.closest ? e.target.closest(".popover-item") : null;
      if (!item) return;
      if (item.dataset.workflow) {
        workflow = item.dataset.workflow;
      } else if (item.dataset.policy) {
        executionPolicy = item.dataset.policy;
        vscode.postMessage({ type: "setAutoApprove", value: executionPolicy === "auto_approve_safe" });
      }
      updateUiStateDisplays();
      closeAllPopovers();
    });

    function updateAutoApproveDisplay(enabled) {
      executionPolicy = enabled ? "auto_approve_safe" : "ask_before_edits";
      updateUiStateDisplays();
    }

    function modelOptionRow(id, label, detail) {
      const item = make("button", "popover-item");
      item.type = "button";
      item.dataset.agent = id;
      item.appendChild(make("span", "popover-item-title", label));
      if (detail) item.appendChild(make("span", "popover-item-desc", detail));
      return item;
    }

    function renderAvailableModels(models) {
      availableModels = Array.isArray(models) ? models.filter(function(m) { return m && m.id; }) : [];
      if (preferredAgent && !availableModels.some(function(m) { return m.id === preferredAgent; })) {
        preferredAgent = "";
      }
      if (preferredAgentList) {
        clearChildren(preferredAgentList);
        preferredAgentList.appendChild(modelOptionRow("", "Auto", "Picks the best available free route"));
        availableModels.forEach(function(m) {
          const detail = [providerName(m.provider), m.model].filter(Boolean).join(" · ");
          preferredAgentList.appendChild(modelOptionRow(m.id, m.label || m.id, detail));
        });
      }
      updateUiStateDisplays();
    }

    function markSelected(container, key, value) {
      if (!container || !container.querySelectorAll) return;
      container.querySelectorAll("[data-" + key + "]").forEach(function(item) {
        toggleClass(item, "active", item.dataset[key] === value);
        setAttr(item, "aria-pressed", String(item.dataset[key] === value));
      });
    }

    function updateUiStateDisplays() {
      if (modelLabel) {
        const chosen = availableModels.find(function(m) { return m.id === preferredAgent; });
        const tier = optimizeTier === "standard" ? "" : " · " + optimizeTier.charAt(0).toUpperCase() + optimizeTier.slice(1);
        modelLabel.textContent = (chosen ? chosen.label || chosen.id : "Auto") + tier;
      }
      if (modeLabel) modeLabel.textContent = workflow === "plan" ? "Plan" : workflow === "ask" ? "Ask" : "Agent";
      if (policyLabel) policyLabel.textContent = executionPolicy === "auto_approve_safe" ? "Auto-Approve Safe" : "Ask First";
      markSelected(modelPopover, "tier", optimizeTier);
      markSelected(modelPopover, "agent", preferredAgent);
      markSelected(modePopover, "workflow", workflow);
      markSelected(modePopover, "policy", executionPolicy);
    }

    // ------------------------------------------------------------ history drawer

    on(historyBtn, "click", function(e) {
      if (e && e.stopPropagation) e.stopPropagation();
      if (!sessionsDrawer) return;
      const open = !sessionsDrawer.classList.contains("open");
      toggleClass(sessionsDrawer, "open", open);
      setAttr(historyBtn, "aria-expanded", String(open));
      if (open) {
        vscode.postMessage({ type: "getSessions" });
        if (sessionSearch && sessionSearch.focus) sessionSearch.focus();
      }
    });

    on(sessionSearch, "input", renderSessionsList);

    function renderSessionsList() {
      if (!sessionsList) return;
      const filter = sessionSearch ? String(sessionSearch.value || "").trim().toLowerCase() : "";
      clearChildren(sessionsList);
      const shown = savedSessions.filter(function(s) {
        return !filter || String(s.title || "").toLowerCase().includes(filter);
      });
      if (shown.length === 0) {
        sessionsList.appendChild(make("div", "sessions-empty", filter ? "No matching chats." : "No saved chats yet."));
        return;
      }
      shown.forEach(function(s) {
        const item = make("div", "session-item" + (s.id === activeSessionId ? " active" : ""));
        const title = makeButton("session-title", s.title || "Untitled chat", function() {
          vscode.postMessage({ type: "switchSession", sessionId: s.id });
          toggleClass(sessionsDrawer, "open", false);
        });
        const actions = make("div", "session-actions");
        const rename = makeButton("session-action-btn", undefined, function(e) {
          if (e && e.stopPropagation) e.stopPropagation();
          vscode.postMessage({ type: "requestRenameSession", sessionId: s.id, currentTitle: s.title || "" });
        });
        rename.title = "Rename chat";
        rename.appendChild(makeIcon("edit"));

        // The first click asks, the second one deletes.
        let armed = false;
        const del = makeButton("session-action-btn", undefined, function(e) {
          if (e && e.stopPropagation) e.stopPropagation();
          if (armed) {
            vscode.postMessage({ type: "deleteSession", sessionId: s.id });
            return;
          }
          armed = true;
          clearChildren(del);
          del.textContent = "Delete?";
          toggleClass(del, "confirm", true);
        });
        del.title = "Delete chat";
        del.appendChild(makeIcon("trash"));
        del.addEventListener("blur", function() {
          armed = false;
          del.textContent = "";
          toggleClass(del, "confirm", false);
          del.appendChild(makeIcon("trash"));
        });

        actions.append(rename, del);
        item.append(title, actions);
        sessionsList.appendChild(item);
      });
    }

    // ------------------------------------------------------------ composer

    function resizePrompt() {
      if (!prompt.style) return;
      prompt.style.height = "auto";
      prompt.style.height = Math.min(prompt.scrollHeight, 200) + "px";
    }

    on(prompt, "paste", function(e) {
      const items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      for (let i = 0; i < items.length; i++) {
        if (!items[i].type || items[i].type.indexOf("image") === -1) continue;
        const file = items[i].getAsFile();
        if (!file) continue;
        const reader = new FileReader();
        reader.onload = function(evt) {
          attachedFiles.push({
            name: "Pasted image " + (attachedFiles.length + 1),
            relativePath: "clipboard:image",
            fsPath: "clipboard:image",
            type: "image",
            data: evt.target && evt.target.result,
          });
          updateAttachedPills();
        };
        reader.readAsDataURL(file);
      }
    });

    const COMMAND_ITEMS = [
      { tag: "/explain", desc: "Explain active file or selected code (Ask mode)" },
      { tag: "/fix", desc: "Investigate and fix bugs or terminal errors" },
      { tag: "/tests", desc: "Generate comprehensive unit tests" },
      { tag: "/plan", desc: "Produce step-by-step plan before editing" },
      { tag: "/refactor", desc: "Refactor selected code for quality" },
      { tag: "/clear", desc: "Start a new session / clear chat" },
      { tag: "@workspace", desc: "Include full workspace structure" },
      { tag: "@terminal", desc: "Include output from the last command run with Orchestrator Chat" },
    ];

    on(prompt, "input", function() {
      resizePrompt();
      const val = prompt.value;
      const start = Math.max(val.lastIndexOf("/"), val.lastIndexOf("@"));
      if (start !== -1 && (start === 0 || /\s/.test(val[start - 1]))) {
        const query = val.slice(start).toLowerCase();
        const matches = COMMAND_ITEMS.filter(function(item) { return item.tag.startsWith(query); });
        if (matches.length > 0) {
          renderAutocomplete(matches, start);
          return;
        }
      }
      toggleClass(autocompletePopup, "open", false);
    });

    function renderAutocomplete(items, replaceStart) {
      if (!autocompletePopup) return;
      clearChildren(autocompletePopup);
      items.forEach(function(item) {
        const row = makeButton("popover-item", undefined, function() {
          prompt.value = prompt.value.slice(0, replaceStart) + item.tag + " ";
          toggleClass(autocompletePopup, "open", false);
          prompt.focus();
        });
        row.append(make("span", "popover-item-title", item.tag), make("span", "popover-item-desc", item.desc));
        autocompletePopup.appendChild(row);
      });
      toggleClass(autocompletePopup, "open", true);
    }

    function renderActiveEditorPill() {
      if (!activeEditorPill || !activeEditorPillLabel) return;
      activeEditorPill.hidden = !activeEditorData;
      if (!activeEditorData) return;
      const name = activeEditorData.name + (activeEditorData.selection ? ":" + activeEditorData.selection : "");
      activeEditorPillLabel.textContent = (activeEditorEnabled ? "✓ " : "+ ") + "Active file: " + name;
      toggleClass(activeEditorPill, "active-pill", activeEditorEnabled);
      setAttr(activeEditorPill, "aria-pressed", String(activeEditorEnabled));
    }

    on(activeEditorPill, "click", function() {
      activeEditorEnabled = !activeEditorEnabled;
      renderActiveEditorPill();
    });
    on(attachBtn, "click", function() {
      vscode.postMessage({ type: "pickFiles" });
    });

    function updateAttachedPills() {
      if (!contextChipsBar) return;
      contextChipsBar.querySelectorAll(".user-attached-pill").forEach(removeNode);
      attachedFiles.forEach(function(file) {
        const pill = make("span", "context-pill user-attached-pill");
        pill.title = file.fsPath;
        const remove = makeButton("pill-remove", undefined, function(e) {
          if (e && e.stopPropagation) e.stopPropagation();
          attachedFiles.splice(attachedFiles.indexOf(file), 1);
          updateAttachedPills();
        });
        remove.title = "Remove " + file.name;
        remove.appendChild(makeIcon("cross"));
        pill.append(make("span", "context-pill-name", file.name), remove);
        contextChipsBar.appendChild(pill);
      });
    }

    function submit(override) {
      if (isGenerating) return;
      const text = (override && override.text) || prompt.value.trim();
      if (!text) return;
      if (!override || !override.text) prompt.value = "";
      resizePrompt();
      toggleClass(autocompletePopup, "open", false);
      lastSubmittedText = text;
      turnWorkflow = (override && override.workflow) || workflow;
      vscode.postMessage({
        type: "send",
        text: text,
        workflow: turnWorkflow,
        executionPolicy: executionPolicy,
        chatMode: turnWorkflow === "ask" ? "ask" : "agent",
        executionMode: turnWorkflow === "plan" ? "plan" : "interactive",
        optimizeTier: optimizeTier,
        preferredAgent: preferredAgent,
        permissions: executionPolicy === "auto_approve_safe" ? "safe_auto" : "manual",
        includeActiveEditor: activeEditorEnabled && Boolean(activeEditorData),
        attachedFiles: attachedFiles.map(function(f) {
          return {
            name: f.name,
            relativePath: f.relativePath,
            fsPath: f.fsPath,
            content: f.content,
            selection: f.selection,
            type: f.type,
            data: f.data,
          };
        }),
      });
      if (/^\/plan\b/i.test(text)) turnWorkflow = "plan";
      attachedFiles = [];
      updateAttachedPills();
    }

    on(send, "click", function() {
      if (isGenerating) vscode.postMessage({ type: "stop" });
      else submit();
    });
    on(prompt, "keydown", function(e) {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submit();
      }
    });

    // Starter chips run in a mode that cannot change files.
    on(findEl("starter-explain"), "click", function() {
      if (!activeEditorData) {
        prompt.value = "Explain this file";
        vscode.postMessage({ type: "pickFiles" });
        return;
      }
      activeEditorEnabled = true;
      renderActiveEditorPill();
      submit({ text: "Explain the active file.", workflow: "ask" });
    });
    on(findEl("starter-bugs"), "click", function() {
      submit({ text: "@workspace Find bugs in this workspace and list them by severity.", workflow: "ask" });
    });
    on(findEl("starter-refactor"), "click", function() {
      submit({ text: "@workspace Plan a refactor that makes this project easier to read and maintain.", workflow: "plan" });
    });

    // ------------------------------------------------------------ markdown

    const FENCE = /^( {0,3})(\x60{3,}|~{3,})\s*([\w+#.-]*)[^\x60]*$/;
    const LIST_ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
    const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
    const SHELL_LANGS = ["bash", "sh", "shell", "zsh", "powershell", "ps1", "pwsh", "cmd", "bat", "console"];

    function isFenceEnd(line, marker) {
      const trimmed = line.trim();
      return trimmed.length >= marker.length && trimmed.split(marker.charAt(0)).join("") === "";
    }

    function renderInline(text) {
      const kept = [];
      function keep(html) {
        kept.push(html);
        return "\u0000" + (kept.length - 1) + "\u0000";
      }
      let out = text.replace(/\u0000/g, "");
      out = out.replace(/(\x60+)([^\x60]|[^\x60][\s\S]*?[^\x60])\1(?!\x60)/g, function(_, ticks, code) {
        return keep('<code class="inline-code">' + escapeHtml(code.trim() || code) + "</code>");
      });
      out = escapeHtml(out);
      out = out.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, function(_, label, url) {
        return keep('<a href="' + url + '" title="' + url + '">') + label + keep("</a>");
      });
      out = out.replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>");
      out = out.replace(/(^|[^*\w])\*(?=[^\s*])([^*\n]*[^\s*])\*(?![*\w])/g, "$1<em>$2</em>");
      out = out.replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>");
      return out.replace(/\u0000(\d+)\u0000/g, function(_, id) { return kept[Number(id)]; });
    }

    function codeBlockHtml(lang, code) {
      const label = escapeHtml(lang || "text");
      const run = SHELL_LANGS.indexOf(String(lang).toLowerCase()) !== -1
        ? '<button type="button" class="code-action-btn" data-code-action="run" title="Run in terminal">Run</button>'
        : "";
      return '<div class="code-container" data-lang="' + label + '">'
        + '<div class="code-header"><span class="code-lang">' + label + "</span>"
        + '<div class="code-actions">'
        + '<button type="button" class="code-action-btn" data-code-action="copy" title="Copy code">Copy</button>'
        + '<button type="button" class="code-action-btn" data-code-action="insert" title="Insert at cursor">Insert</button>'
        + '<button type="button" class="code-action-btn" data-code-action="apply" title="Apply to file">Apply</button>'
        + run + "</div></div><pre><code>" + escapeHtml(code) + "</code></pre></div>";
    }

    function splitTableRow(line) {
      return line.trim().replace(/^\||\|$/g, "").split("|").map(function(cell) { return cell.trim(); });
    }

    function renderList(lines) {
      const first = LIST_ITEM.exec(lines[0]);
      const indent = first[1].length;
      const ordered = /\d/.test(first[2]);
      const items = [];
      lines.forEach(function(line) {
        const match = LIST_ITEM.exec(line);
        if (match && match[1].length <= indent) items.push([match[3]]);
        else items[items.length - 1].push(line);
      });
      const start = ordered && parseInt(first[2], 10) !== 1 ? ' start="' + parseInt(first[2], 10) + '"' : "";
      return "<" + (ordered ? "ol" + start : "ul") + ">" + items.map(function(item) {
        const rest = item.slice(1);
        const margins = rest.filter(function(l) { return l.trim(); }).map(function(l) { return l.search(/\S/); });
        const cut = margins.length ? Math.min.apply(null, margins) : 0;
        const nested = rest.map(function(l) { return l.slice(cut); }).join("\n");
        return "<li>" + renderInline(item[0]) + (nested.trim() ? renderMarkdown(nested) : "") + "</li>";
      }).join("") + (ordered ? "</ol>" : "</ul>");
    }

    function startsBlock(line, next) {
      return FENCE.test(line) || /^#{1,6}\s/.test(line) || /^\s*>/.test(line) || LIST_ITEM.test(line)
        || /^\s*([-*_])(\s*\1){2,}\s*$/.test(line)
        || (line.indexOf("|") !== -1 && next !== undefined && next.indexOf("-") !== -1 && TABLE_RULE.test(next));
    }

    function renderMarkdown(raw) {
      if (!raw) return "";
      const lines = String(raw).split(/\r?\n/);
      const html = [];
      let i = 0;
      while (i < lines.length) {
        const line = lines[i];
        if (!line.trim()) {
          i += 1;
          continue;
        }
        const fence = FENCE.exec(line);
        if (fence) {
          const code = [];
          i += 1;
          while (i < lines.length && !isFenceEnd(lines[i], fence[2])) {
            code.push(lines[i]);
            i += 1;
          }
          i += 1;
          html.push(codeBlockHtml(fence[3], code.join("\n")));
          continue;
        }
        const heading = /^(#{1,6})\s+(.*?)\s*#*$/.exec(line);
        if (heading) {
          const level = Math.min(heading[1].length, 4);
          html.push("<h" + level + ">" + renderInline(heading[2]) + "</h" + level + ">");
          i += 1;
          continue;
        }
        if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
          html.push("<hr>");
          i += 1;
          continue;
        }
        if (/^\s*>/.test(line)) {
          const quote = [];
          while (i < lines.length && /^\s*>/.test(lines[i])) {
            quote.push(lines[i].replace(/^\s*>\s?/, ""));
            i += 1;
          }
          html.push("<blockquote>" + renderMarkdown(quote.join("\n")) + "</blockquote>");
          continue;
        }
        if (LIST_ITEM.test(line)) {
          const first = LIST_ITEM.exec(line);
          const ordered = /\d/.test(first[2]);
          const block = [line];
          i += 1;
          while (i < lines.length) {
            const item = LIST_ITEM.exec(lines[i]);
            if (item && item[1].length <= first[1].length && /\d/.test(item[2]) !== ordered) break;
            if (!lines[i].trim()) {
              // A blank line ends the list unless another item or an indented line follows.
              const next = lines[i + 1];
              if (next === undefined || !(LIST_ITEM.test(next) || /^\s{2,}\S/.test(next))) break;
            } else if (!item && !/^\s/.test(lines[i]) && startsBlock(lines[i], lines[i + 1])) {
              break;
            }
            block.push(lines[i]);
            i += 1;
          }
          html.push(renderList(block));
          continue;
        }
        if (startsBlock(line, lines[i + 1])) {
          const head = splitTableRow(line);
          const rows = [];
          i += 2;
          while (i < lines.length && lines[i].trim() && lines[i].indexOf("|") !== -1) {
            rows.push(splitTableRow(lines[i]));
            i += 1;
          }
          html.push('<div class="table-wrap"><table><thead><tr>'
            + head.map(function(c) { return "<th>" + renderInline(c) + "</th>"; }).join("")
            + "</tr></thead><tbody>"
            + rows.map(function(r) {
              return "<tr>" + head.map(function(_, n) { return "<td>" + renderInline(r[n] || "") + "</td>"; }).join("") + "</tr>";
            }).join("")
            + "</tbody></table></div>");
          continue;
        }
        const paragraph = [line];
        i += 1;
        while (i < lines.length && lines[i].trim() && !startsBlock(lines[i], lines[i + 1])) {
          paragraph.push(lines[i]);
          i += 1;
        }
        html.push("<p>" + renderInline(paragraph.join("\n")).replace(/\n/g, "<br>") + "</p>");
      }
      return html.join("");
    }

    // One listener covers every code block, including those added while streaming.
    on(messages, "click", function(e) {
      const btn = e && e.target && e.target.closest ? e.target.closest("[data-code-action]") : null;
      if (!btn) return;
      const box = btn.closest(".code-container");
      const code = box.querySelector("code").textContent;
      const action = btn.dataset.codeAction;
      if (action === "insert") {
        vscode.postMessage({ type: "insertAtCursor", code: code });
      } else if (action === "apply") {
        vscode.postMessage({ type: "applyToFile", code: code, language: box.dataset.lang === "text" ? "" : box.dataset.lang });
      } else if (action === "run") {
        vscode.postMessage({ type: "runInTerminal", command: code });
      } else if (navigator.clipboard) {
        navigator.clipboard.writeText(code).then(function() {
          btn.textContent = "Copied";
          setTimeout(function() { btn.textContent = "Copy"; }, 1500);
        }).catch(function() {});
      }
    });

    /* __ORCHESTRATOR_PROSE_DEDUP_START__ */
    function collapseDuplicateProseLines(text) {
      if (!text) return text || "";
      const out = [];
      let fenceMarker = "";
      for (const line of String(text).split(/\r?\n/)) {
        const fence = line.match(/^\s*([\x60~]{3,})/);
        if (fence) {
          const marker = fence[1].charAt(0);
          if (!fenceMarker) fenceMarker = marker;
          else if (marker === fenceMarker) fenceMarker = "";
          out.push(line);
          continue;
        }
        if (!fenceMarker && line.trim() && !/^(?:\s{4,}|\t)/.test(line)) {
          let last = out.length - 1;
          while (last >= 0 && !out[last].trim()) last -= 1;
          if (last >= 0 && out[last].trim() === line.trim()) continue;
        }
        out.push(line);
      }
      return out.join("\n");
    }
    /* __ORCHESTRATOR_PROSE_DEDUP_END__ */

    function shouldSkipStreamChunk(streamedText, chunk) {
      if (!streamedText || !chunk) return false;
      const chunkTrim = chunk.trim();
      if (chunkTrim.length < 2) return false;
      const tail = streamedText.replace(/\s+$/, "");
      if (tail.length < chunkTrim.length || !tail.endsWith(chunkTrim)) return false;
      const start = tail.length - chunkTrim.length;
      return start === 0 || /\s/.test(tail.charAt(start - 1));
    }

    // ------------------------------------------------------------ incremental rendering

    // Length of the leading text whose rendering can no longer change, and where an open fence starts.
    function findStableEnd(text) {
      let offset = 0;
      let stable = 0;
      let marker = "";
      let afterBlank = true;
      let inList = false;
      const lines = text.split("\n");
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const complete = i < lines.length - 1;
        if (marker) {
          if (complete && isFenceEnd(line, marker)) {
            marker = "";
            stable = offset + line.length + 1;
            afterBlank = true;
          }
        } else {
          const fence = FENCE.exec(line);
          if (fence && complete && !(inList && fence[1])) {
            stable = offset;
            marker = fence[2];
            inList = false;
          } else if (!line.trim()) {
            afterBlank = true;
          } else {
            const continues = LIST_ITEM.test(line) || /^\s/.test(line) || (inList && !complete);
            if (afterBlank && !continues) {
              stable = offset;
              inList = false;
            }
            if (LIST_ITEM.test(line)) inList = true;
            afterBlank = false;
          }
        }
        offset += line.length + 1;
      }
      return { end: Math.min(stable, text.length), openFence: Boolean(marker) };
    }

    // Finished blocks are added once and left alone. Only the block being written is redrawn.
    function createStreamView(container) {
      let doneSource = "";
      let openCode = null;
      const done = make("div", "stream-done");
      const tail = make("div", "stream-tail");
      container.append(done, tail);
      return function render(text) {
        if (!text.startsWith(doneSource)) {
          clearChildren(done);
          doneSource = "";
          openCode = null;
        }
        const pending = text.slice(doneSource.length);
        const stable = findStableEnd(pending);
        if (stable.end > 0) {
          const block = make("div", "stream-block");
          block.innerHTML = renderMarkdown(pending.slice(0, stable.end));
          done.appendChild(block);
          doneSource += pending.slice(0, stable.end);
          openCode = null;
        }
        const rest = pending.slice(stable.end);
        if (stable.openFence && openCode) {
          openCode.textContent = rest.slice(rest.indexOf("\n") + 1);
          return;
        }
        tail.innerHTML = renderMarkdown(rest) + '<span class="cursor"></span>';
        openCode = stable.openFence && tail.querySelector ? tail.querySelector("code") || null : null;
      };
    }

    // ------------------------------------------------------------ activity card

    function stepIcon(state) {
      if (state === "running") return make("span", "pulse-dot");
      if (state === "warning") return makeIcon("warning", "step-warning");
      if (state === "error") return makeIcon("cross", "step-error");
      return makeIcon("check", "step-done");
    }

    function fillStepRow(row, step) {
      clearChildren(row);
      row.className = "activity-step-row " + (step.status || "done");
      const main = make("div", "activity-step-main");
      main.append(
        stepIcon(step.status),
        make("span", "activity-step-label", step.label || step.command || step.path || step.kind),
      );
      if (step.detail) {
        const detail = make("span", "activity-step-detail", step.detail);
        detail.title = step.detail;
        main.appendChild(detail);
      }
      if (step.outsideWorkspace) main.appendChild(make("span", "outside-workspace-tag", "Outside workspace"));
      if (typeof step.exitCode === "number") {
        main.appendChild(make("span", "activity-step-time" + (step.exitCode !== 0 ? " nonzero" : ""), "exit " + step.exitCode));
      } else if (step.elapsedMs >= 100) {
        main.appendChild(make("span", "activity-step-time", formatDuration(step.elapsedMs)));
      }
      row.appendChild(main);
      if (step.outputPreview) {
        const preview = make("details", "activity-step-output");
        preview.append(make("summary", "", step.kind === "thinking" ? "Draft" : "Output"), make("pre", "", step.outputPreview));
        row.appendChild(preview);
      }
    }

    function createActivityCard(article) {
      const root = make("details", "activity-timeline");
      const summary = make("summary", "activity-summary");
      const pulse = make("span", "pulse-dot");
      const headline = make("span", "activity-headline");
      summary.append(pulse, headline, makeIcon("chevron", "activity-chevron"));
      const list = make("div", "activity-steps-list");
      root.append(summary, list);
      article.appendChild(root);
      return { root: root, pulse: pulse, headline: headline, list: list, rows: new Map() };
    }

    // Only the rows that changed are touched, so an open output preview stays open.
    function updateActivityRows(card, steps) {
      const ids = new Set();
      steps.forEach(function(step, index) {
        const id = step.id || "step-" + index;
        ids.add(id);
        const key = JSON.stringify(step);
        let entry = card.rows.get(id);
        if (!entry) {
          entry = { row: make("div"), key: "" };
          card.rows.set(id, entry);
          card.list.appendChild(entry.row);
        }
        if (entry.key !== key) {
          entry.key = key;
          fillStepRow(entry.row, step);
        }
      });
      card.rows.forEach(function(entry, id) {
        if (ids.has(id)) return;
        removeNode(entry.row);
        card.rows.delete(id);
      });
    }

    const OUTCOME_LABELS = { completed: "Completed in ", failed: "Failed after ", stopped: "Stopped after " };

    function finishActivityCard(card, steps, turn) {
      updateActivityRows(card, steps);
      const parts = [];
      if (turn) parts.push((OUTCOME_LABELS[turn.outcome] || "Finished in ") + formatDuration(turn.durationMs));
      if (steps.length) parts.push(steps.length + (steps.length === 1 ? " step" : " steps"));
      if (turn && turn.tokens && turn.tokens.total > 0) parts.push(formatTokens(turn.tokens) + " tok");
      card.headline.textContent = parts.join(" · ");
      card.pulse.hidden = true;
      card.root.open = false;
      toggleClass(card.root, "live", false);
    }

    // ------------------------------------------------------------ the running turn

    let live = null;
    let frame = 0;

    function updateLiveHeadline() {
      if (!live) return;
      const turn = tokenTotals && tokenTotals.turn;
      const parts = [live.waiting ? "Waiting for your approval" : "Working", formatDuration(Date.now() - live.startedAt)];
      if (activeModel && activeModel.provider) parts.push(providerName(activeModel.provider));
      if (turn && turn.total > 0) parts.push(formatTokens(turn) + " tok");
      live.card.headline.textContent = parts.join(" · ");
    }

    function updateLiveSteps(steps) {
      if (!live) return;
      const follow = isAtBottom();
      live.steps = steps;
      const writing = live.text || live.preview;
      updateActivityRows(live.card, writing
        ? steps.concat([{ id: "writing", kind: "progress", label: "Writing response...", status: "running" }])
        : steps);
      if (live.card.rows.has("writing")) live.card.list.appendChild(live.card.rows.get("writing").row);
      if (follow) scrollToEnd();
    }

    function handleStreamStart(startedAt) {
      retireUndoButtons();
      const article = make("article", "message assistant streaming");
      const content = make("div", "content markdown-body");
      article.append(make("div", "label", "Vega"));
      const card = createActivityCard(article);
      card.root.open = true;
      toggleClass(card.root, "live", true);
      article.appendChild(content);
      messages.appendChild(article);
      live = {
        article: article,
        content: content,
        card: card,
        render: createStreamView(content),
        startedAt: startedAt || Date.now(),
        text: "",
        preview: "",
        steps: [],
        waiting: false,
        timer: typeof setInterval === "function" ? setInterval(updateLiveHeadline, 100) : 0,
      };
      setGeneratingState(true);
      updateEmptyState();
      updateLiveHeadline();
      scrollToEnd();
    }

    // Raw model text can still carry the markers that the backend later removes.
    function cleanPreview(text) {
      return text
        .replace(TOOL_MARKUP, function(match, quoted) { return quoted || ""; })
        .replace(/<\/?[a-z_]{0,14}(?:=[^>\n]*)?$/i, "")
        .replace(/^\s*ORCHESTRATOR_STATUS:.*$/gim, "")
        .replace(/@@(?:READ|LIST):[^@\r\n]*(?:@@|$)/gm, "");
    }

    function renderLive() {
      frame = 0;
      if (!live) return;
      const follow = isAtBottom();
      live.render(cleanPreview(live.text + live.preview));
      if (follow) scrollToEnd();
    }

    // Chunks can arrive faster than the screen refreshes, so draw at most once per frame.
    function scheduleRender() {
      if (typeof requestAnimationFrame !== "function") renderLive();
      else if (!frame) frame = requestAnimationFrame(renderLive);
      if (live && !live.card.rows.has("writing")) updateLiveSteps(live.steps);
    }

    function handleStreamPreview(delta) {
      if (!live) handleStreamStart();
      live.preview += delta;
      scheduleRender();
    }

    function handleStreamChunk(chunk) {
      if (!live) handleStreamStart();
      live.preview = "";
      // The final text can repeat a sentence that was already streamed.
      if (!shouldSkipStreamChunk(live.text, chunk)) live.text += chunk;
      scheduleRender();
    }

    function handleStreamEnd(message) {
      const turn = live;
      if (!turn) {
        if (message.text) renderMessage(Object.assign({}, message, { role: "assistant" }), true);
        return;
      }
      const follow = isAtBottom();
      if (frame && typeof cancelAnimationFrame === "function") cancelAnimationFrame(frame);
      frame = 0;
      if (turn.timer) clearInterval(turn.timer);
      live = null;
      toggleClass(turn.article, "streaming", false);
      toggleClass(turn.article, "error", Boolean(message.error));
      finishActivityCard(turn.card, message.activitySteps || turn.steps, message.turn);
      clearChildren(turn.content);
      renderAnswer(turn.article, turn.content, message.text === undefined ? turn.text : message.text);
      renderAnswerExtras(turn.article, message, true);
      if (follow) scrollToEnd();
    }

    // ------------------------------------------------------------ Files Changed card

    // At most one card per assistant turn.
    const fileCards = new Map();

    function changedPathKey(p) {
      return String(p || "").trim().replace(/[\\/]+/g, "/").toLowerCase();
    }

    function dedupeChangedFiles(files) {
      const byPath = new Map();
      (Array.isArray(files) ? files : []).forEach(function(file) {
        if (!file || typeof file.path !== "string" || !file.path.trim()) return;
        const key = changedPathKey(file.path);
        const merged = Object.assign({}, byPath.get(key));
        Object.keys(file).forEach(function(name) {
          if (file[name] !== undefined) merged[name] = file[name];
        });
        byPath.set(key, merged);
      });
      return Array.from(byPath.values());
    }

    function normalizeStatusBadge(value) {
      const s = String(value || "modified").toLowerCase();
      if (s === "added" || s === "created" || s === "new") return "created";
      if (s === "deleted" || s === "removed") return "deleted";
      if (s === "missing" || s === "not_found") return "missing";
      return "modified";
    }

    function fileActionButton(kind, label, type, file) {
      return makeButton("file-chip-btn " + kind, label, function() {
        vscode.postMessage({ type: type, path: file.path });
      });
    }

    function renderFileRow(file) {
      const row = make("div", "file-chip-row");
      const info = make("div", "file-chip-info");
      const badge = normalizeStatusBadge(file.status);
      const name = fileActionButton("file-chip-name", file.outsideWorkspace ? file.path : (file.displayPath || file.path), "openFile", file);
      name.className = "file-chip-name";
      name.title = file.path;
      info.append(make("span", "file-chip-status " + badge, badge.toUpperCase()), name);
      if (file.outsideWorkspace) {
        const tag = fileActionButton("", "Outside workspace", "revealInExplorer", file);
        tag.className = "outside-workspace-tag";
        tag.title = "Show in folder";
        info.appendChild(tag);
      }
      if (typeof file.additions === "number" || typeof file.deletions === "number") {
        const stats = make("span", "file-chip-stats");
        fillLineStats(stats, file.additions, file.deletions);
        info.appendChild(stats);
      }
      const actions = make("div", "file-chip-actions");
      actions.append(
        fileActionButton("", "Open", "openFile", file),
        fileActionButton("", "Diff", "openDiff", file),
      );
      if (file.review === "pending") actions.appendChild(fileActionButton("accept", "Accept", "acceptFile", file));
      if (file.review === "pending" || file.undoable) actions.appendChild(fileActionButton("revert", "Revert", "revertFile", file));
      if (file.review === "accepted" || file.review === "reverted") {
        actions.appendChild(make("span", "file-review-state", file.review === "accepted" ? "Accepted" : "Reverted"));
      }
      row.append(info, actions);
      return row;
    }

    function renderChangedFiles(container, files) {
      const shown = dedupeChangedFiles(files);
      if (!container || !shown.length) return;
      let card = fileCards.get(container);
      if (!card) {
        card = { box: make("div", "changed-files-box"), files: shown };
        fileCards.set(container, card);
        container.appendChild(card.box);
      }
      card.files = shown;
      while (card.box.firstChild) card.box.removeChild(card.box.firstChild);
      const title = make("div", "changed-files-title", "Files Changed (" + shown.length + ")");
      if (shown.length > 1 && shown.some(function(f) { return typeof f.additions === "number"; })) {
        const sum = function(key) { return shown.reduce(function(total, f) { return total + (f[key] || 0); }, 0); };
        const stats = make("span", "file-chip-stats");
        fillLineStats(stats, sum("additions"), sum("deletions"));
        title.appendChild(stats);
      }
      card.box.appendChild(title);
      shown.forEach(function(file) { card.box.appendChild(renderFileRow(file)); });
    }

    function updateFileCards(change) {
      Array.from(fileCards.entries()).forEach(function(entry) {
        let changed = false;
        const files = entry[1].files.map(function(file) {
          const next = change(file);
          if (next !== file) changed = true;
          return next;
        });
        if (changed) renderChangedFiles(entry[0], files);
      });
    }

    function applyFileReview(message) {
      const key = changedPathKey(message.path);
      updateFileCards(function(file) {
        if (changedPathKey(file.path) !== key || !(file.review === "pending" || file.undoable)) return file;
        return Object.assign({}, file, { review: message.review, undoable: Boolean(message.undoable) });
      });
    }

    // The earlier version of an accepted file is only kept until the next turn starts.
    function retireUndoButtons() {
      updateFileCards(function(file) {
        return file.undoable ? Object.assign({}, file, { undoable: false }) : file;
      });
    }

    // ------------------------------------------------------------ finished messages

    function renderAnswer(article, content, text) {
      const clean = collapseDuplicateProseLines(text);
      content.textContent = clean;
      if ("innerHTML" in content) content.innerHTML = renderMarkdown(clean);
    }

    function renderActionCard(container, text, label, onClick) {
      const card = make("div", "action-card");
      const btn = makeButton("primary-btn", label, function() {
        btn.disabled = true;
        onClick();
      });
      card.append(make("div", "action-card-text", text), btn);
      container.appendChild(card);
    }

    function renderAnswerExtras(article, message, isLatest) {
      renderChangedFiles(article, message.filesChanged);
      if (message.error && /Another orchestrator run is active/i.test(message.text || "")) {
        renderActionCard(article, "Another run holds the lock. Reset it only if nothing is running.", "Reset State", function() {
          vscode.postMessage({ type: "resetState" });
        });
      } else if (isLatest && !message.error && turnWorkflow === "plan" && !(message.turn && message.turn.outcome === "stopped")) {
        renderActionCard(article, "The plan is ready.", "Execute Plan", function() {
          workflow = "agent";
          updateUiStateDisplays();
          submit({ text: "Proceed with executing the plan according to the outline above." });
        });
      }
    }

    function renderMessage(message, isLatest) {
      const isUser = message.role === "user";
      const article = make("article", "message " + message.role + (message.error ? " error" : ""));
      article.appendChild(make("div", "label", isUser ? "You" : "Vega"));
      const steps = Array.isArray(message.activitySteps) ? message.activitySteps : [];
      if (!isUser && (steps.length || message.turn)) {
        finishActivityCard(createActivityCard(article), steps, message.turn);
      }
      const content = make("div", "content" + (isUser ? "" : " markdown-body"), message.text);
      article.appendChild(content);
      if (!isUser) {
        renderAnswer(article, content, message.text);
        renderAnswerExtras(article, message, isLatest === true);
      }
      messages.appendChild(article);
      updateEmptyState();
      scrollToEnd();
    }

    // ------------------------------------------------------------ notices and approvals

    // During a run these are rows in the activity card. This is for events outside of one.
    function renderInlineNotice(kind, headline, detail, providerKey) {
      const key = String(providerKey || "").toLowerCase();
      let box = messages.lastElementChild;
      const upgrade = kind === "failover" && box && box.classList
        && box.classList.contains("inline-notice-error") && box.dataset.providerKey === key;
      if (upgrade) {
        clearChildren(box);
      } else {
        box = make("div");
        box.dataset.providerKey = key;
      }
      box.className = "inline-notice inline-notice-" + kind;
      box.appendChild(make("div", "inline-notice-headline", headline));
      if (detail) box.appendChild(make("div", "inline-notice-detail", detail));
      if (!upgrade) appendToChat(box);
    }

    function setWaiting(waiting) {
      if (!live) return;
      live.waiting = waiting;
      updateLiveHeadline();
    }

    function renderToolPrompt(message) {
      const article = make("article", "message tool-card");
      article.dataset.toolPromptId = message.id;
      const title = make("div", "tool-card-title", "Allow this action?");
      if (message.outsideWorkspace) title.appendChild(make("span", "outside-workspace-tag", "Outside workspace"));
      const cmdBox = make("div", "tool-command-box");
      cmdBox.appendChild(make("code", "", message.command));

      const actions = make("div", "tool-actions");
      const note = make("div", "tool-decision-note");
      note.hidden = true;
      const decide = function(approved) {
        approve.disabled = true;
        reject.disabled = true;
        note.hidden = false;
        note.textContent = approved ? "Approved" : "Rejected";
        vscode.postMessage({ type: "toolDecision", id: message.id, approved: approved });
      };
      const approve = makeButton("btn-approve", "Approve", function() { decide(true); });
      const reject = makeButton("btn-reject", "Reject", function() { decide(false); });
      actions.append(approve, reject, note);

      if (message.reason) article.append(title, make("div", "tool-card-reason", message.reason), cmdBox, actions);
      else article.append(title, cmdBox, actions);
      messages.appendChild(article);
      setWaiting(true);
      updateEmptyState();
      scrollToEnd();
    }

    function renderApproval(requestId, request) {
      const article = make("article", "message approval");
      article.dataset.requestId = requestId;
      const actions = make("div", "approval-actions");
      const choices = request.choices && request.choices.length > 0
        ? request.choices
        : [{ index: 1, label: "Approve" }, { index: null, label: "Cancel" }];
      choices.forEach(function(choice) {
        actions.appendChild(makeButton(choice.index === 1 ? "btn-approve" : "btn-reject", choice.label, function() {
          actions.querySelectorAll("button").forEach(function(b) { b.disabled = true; });
          vscode.postMessage({ type: "approvalResponse", requestId: requestId, choice: choice.index });
        }));
      });
      const title = request.kind === "start" ? "Start this task?" : (request.title || "Allow this action?");
      article.append(make("div", "tool-card-title", title), make("div", "content", request.detail || request.title), actions);
      messages.appendChild(article);
      setWaiting(true);
      updateEmptyState();
      scrollToEnd();
    }

    function closePromptCard(key, id, noteText) {
      setWaiting(false);
      const card = Array.from(messages.children).find(function(item) {
        return item.dataset && item.dataset[key] === id;
      });
      if (!card) return;
      card.querySelectorAll("button").forEach(function(btn) { btn.disabled = true; });
      const note = noteText && card.querySelector(".tool-decision-note");
      if (note) {
        note.hidden = false;
        note.textContent = noteText;
      }
    }

    // ------------------------------------------------------------ messages from the extension

    function restore(message) {
      if (live && live.timer) clearInterval(live.timer);
      live = null;
      fileCards.clear();
      clearChildren(messages);
      messages.innerHTML = "";
      (message.messages || []).forEach(function(item) { renderMessage(item, false); });
      output.textContent = message.output || "";
      if (message.orchestratorState) applyDerivedOrchestratorState(message.orchestratorState);
      else status.textContent = message.status || "Ready.";
      if (typeof message.autoApprove === "boolean") updateAutoApproveDisplay(message.autoApprove);
      activeModel = message.activeModel || null;
      tokenTotals = message.tokenUsage || null;
      updateModelPill();
      updateTokenCounters();
      if (message.live) {
        handleStreamStart(message.live.startedAt);
        live.text = message.live.text || "";
        live.preview = message.live.preview || "";
        updateLiveSteps(message.live.steps || []);
        if (live.text || live.preview) renderLive();
      }
      setGeneratingState(Boolean(message.busy));
      if (message.approval) renderApproval(message.approval.requestId, message.approval.request);
      if (message.toolPrompt) renderToolPrompt(message.toolPrompt);
      updateEmptyState();
    }

    const handlers = {
      restore: restore,
      orchestratorState: function(m) { applyDerivedOrchestratorState(m.state); },
      workspaceInfo: applyWorkspaceInfo,
      autoApproveChanged: function(m) { updateAutoApproveDisplay(Boolean(m.value)); },
      sessionsList: function(m) {
        savedSessions = m.sessions || [];
        activeSessionId = m.activeSessionId;
        renderSessionsList();
      },
      backendInfo: function(m) {
        if (m.info) output.textContent += "[Backend] " + m.info.backendPath + " (SHA256: " + m.info.sha256 + ")\n";
      },
      availableModels: function(m) { renderAvailableModels(m.models); },
      activeModel: function(m) {
        activeModel = m.info || null;
        updateModelPill();
        updateLiveHeadline();
      },
      tokenUsage: function(m) {
        tokenTotals = m.totals;
        updateTokenCounters();
        updateLiveHeadline();
      },
      activityStep: function(m) { updateLiveSteps(m.steps || []); },
      failoverEvent: function(m) {
        if (live) return;
        const e = m.event;
        const from = providerName(e.fromProvider || e.fromAgent) + (e.statusCode ? " " + e.statusCode : "");
        renderInlineNotice("failover", from + " → " + providerName(e.toProvider || e.toAgent), e.reason, e.fromProvider || e.fromAgent);
      },
      providerError: function(m) {
        if (live) return;
        const e = m.error;
        const prov = e.provider || e.agent;
        renderInlineNotice("error", providerName(prov) + " " + (e.statusCode || "failed"), e.reason || e.category, prov);
      },
      busy: function(m) { setGeneratingState(m.value); },
      append: function(m) { renderMessage(m.message, false); },
      streamStart: function(m) { handleStreamStart(m.startedAt); },
      streamChunk: function(m) { handleStreamChunk(m.text); },
      streamPreview: function(m) { handleStreamPreview(m.text); },
      streamPreviewReset: function() { if (live) live.preview = ""; },
      streamReset: function() {
        if (!live) return;
        live.text = "";
        live.preview = "";
        renderLive();
        updateLiveSteps(live.steps);
      },
      streamEnd: handleStreamEnd,
      filesChanged: function(m) {
        const last = live ? live.article : messages.lastElementChild;
        if (last && last.classList.contains("assistant")) renderChangedFiles(last, m.files);
      },
      fileReview: applyFileReview,
      activeEditor: function(m) {
        activeEditorData = m.editor;
        renderActiveEditorPill();
      },
      filesAttached: function(m) {
        (m.files || []).forEach(function(f) {
          if (!attachedFiles.some(function(item) { return item.relativePath === f.relativePath; })) attachedFiles.push(f);
        });
        updateAttachedPills();
      },
      toolPrompt: renderToolPrompt,
      toolPromptResolved: function(m) { closePromptCard("toolPromptId", m.id, m.approved ? "Approved" : "Rejected"); },
      approval: function(m) { renderApproval(m.requestId, m.request); },
      approvalResolved: function(m) { closePromptCard("requestId", m.requestId); },
      status: function(m) { status.textContent = m.text; },
      SHOW_DIFF_REVIEW: function(m) { renderDiffReviewPanel(m.summary); },
      HIDE_DIFF_REVIEW: hideDiffReviewPanel,
      output: function(m) {
        output.textContent = (output.textContent + m.text).slice(-100000);
        output.scrollTop = output.scrollHeight;
      },
      clearOutput: function() { output.textContent = ""; },
      error: function(m) {
        renderMessage({ role: "assistant", text: m.text, error: true }, false);
        if (!prompt.value) prompt.value = lastSubmittedText;
        status.textContent = "Message was not sent.";
      },
    };

    window.addEventListener("message", function(event) {
      const message = event.data;
      if (!message || !Object.prototype.hasOwnProperty.call(handlers, message.type)) return;
      try {
        handlers[message.type](message);
      } catch (err) {
        reportWebviewError("Message Error", err);
      }
    });

    updateUiStateDisplays();
    updateModelPill();
    updateTokenCounters();
    vscode.postMessage({ type: "ready" });
`;

export const WEBVIEW_SCRIPT = `
    const PROVIDER_NAMES = ${JSON.stringify(PROVIDER_NAMES)};
    const TOOL_MARKUP = new RegExp(${JSON.stringify(TOOL_MARKUP.source)}, "gi");${SCRIPT}`;
