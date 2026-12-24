import { WEBVIEW_SCRIPT } from "./webviewScript";

const STYLES = `
    :root {
      color-scheme: dark;
      --bg: #0b0b0e;
      --surface: #121217;
      --raised: #1a1a21;
      --border: rgba(255, 255, 255, 0.08);
      --border-strong: rgba(255, 255, 255, 0.16);
      --text: #ededf0;
      --muted: #a0a0ab;
      --faint: #82828e;
      --accent: #e11d48;
      --accent-text: #f43f5e;
      --accent-soft: rgba(225, 29, 72, 0.14);
      --add: #4ade80;
      --del: #f87171;
      --warn: #fbbf24;
      --radius: 10px;
      --mono: var(--vscode-editor-font-family, Consolas, monospace);
    }
    * { box-sizing: border-box; }
    [hidden], .hidden { display: none !important; }
    html, body { height: 100%; }
    body {
      position: relative;
      display: flex;
      flex-direction: column;
      margin: 0;
      padding: 0;
      overflow: hidden;
      background: var(--bg);
      color: var(--text);
      font: 13px/1.55 var(--vscode-font-family, "Segoe UI", system-ui, sans-serif);
      container-type: inline-size;
    }
    button, input, textarea { font: inherit; color: inherit; }
    button { background: none; border: 0; padding: 0; cursor: pointer; }
    button:disabled { cursor: default; opacity: 0.45; }
    :focus-visible { outline: 1px solid var(--accent-text); outline-offset: 1px; }
    svg {
      display: block;
      width: 16px;
      height: 16px;
      fill: none;
      stroke: currentColor;
      stroke-width: 1.4;
      stroke-linecap: round;
      stroke-linejoin: round;
    }
    .icon { display: inline-flex; flex: none; }
    .icon svg { width: 14px; height: 14px; }
    ::-webkit-scrollbar { width: 8px; height: 8px; }
    ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.12); border-radius: 4px; }
    ::-webkit-scrollbar-thumb:hover { background: rgba(255, 255, 255, 0.2); }

    /* Header */
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex: none;
      padding: 8px 10px 8px 12px;
      border-bottom: 1px solid var(--border);
    }
    .target-pill {
      display: flex;
      align-items: center;
      gap: 6px;
      min-width: 0;
      padding: 3px 9px;
      border: 1px solid var(--border);
      border-radius: 999px;
      background: var(--surface);
      color: var(--muted);
      font-size: 12px;
    }
    .target-pill svg { flex: none; width: 13px; height: 13px; }
    .target-path-value { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); }
    .target-source-tag { flex: none; color: var(--faint); font-size: 11px; }
    .header-actions { display: flex; flex: none; gap: 2px; }
    .icon-btn {
      display: grid;
      place-items: center;
      width: 28px;
      height: 28px;
      border-radius: 6px;
      color: var(--muted);
    }
    .icon-btn:hover:not(:disabled) { background: var(--raised); color: var(--text); }

    /* Diagnostic banner */
    .diagnostic-banner {
      display: none;
      flex: none;
      margin: 10px 12px 0;
      padding: 10px 12px;
      border: 1px solid var(--border);
      border-left: 2px solid var(--warn);
      border-radius: 8px;
      background: var(--surface);
      font-size: 12px;
    }
    .diagnostic-banner.open { display: block; }
    .diagnostic-banner.error { border-left-color: var(--accent); }
    .diagnostic-banner-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .diagnostic-banner-title { font-weight: 600; }
    .diagnostic-banner-reason { margin-top: 2px; color: var(--muted); overflow-wrap: anywhere; }
    .diagnostic-banner-meta { margin-top: 2px; color: var(--faint); font-size: 11px; overflow-wrap: anywhere; }

    /* History drawer */
    .sessions-drawer {
      position: absolute;
      top: 45px;
      right: 0;
      bottom: 0;
      z-index: 30;
      display: none;
      flex-direction: column;
      width: min(300px, 100%);
      border-left: 1px solid var(--border);
      background: var(--surface);
      box-shadow: -12px 0 32px rgba(0, 0, 0, 0.5);
    }
    .sessions-drawer.open { display: flex; }
    .sessions-header { display: flex; align-items: center; justify-content: space-between; padding: 12px 12px 8px; font-weight: 600; }
    #session-search {
      margin: 0 12px 8px;
      padding: 6px 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--bg);
    }
    #session-search:focus { outline: none; border-color: var(--border-strong); }
    .sessions-list { flex: 1; overflow-y: auto; padding: 0 6px 8px; }
    .sessions-empty { padding: 16px 8px; color: var(--faint); text-align: center; }
    .session-item { display: flex; align-items: center; gap: 4px; padding-right: 4px; border-radius: 6px; }
    .session-item:hover, .session-item:focus-within { background: var(--raised); }
    .session-item.active .session-title { color: var(--accent-text); }
    .session-title { flex: 1; min-width: 0; padding: 7px 8px; overflow: hidden; text-align: left; text-overflow: ellipsis; white-space: nowrap; }
    .session-actions { display: flex; flex: none; opacity: 0; }
    .session-item:hover .session-actions, .session-item:focus-within .session-actions { opacity: 1; }
    .session-action-btn { padding: 5px; border-radius: 5px; color: var(--muted); font-size: 11px; }
    .session-action-btn:hover { color: var(--text); background: var(--border); }
    .session-action-btn.confirm { color: var(--accent-text); }

    /* Conversation */
    #conversation { position: relative; flex: 1; min-height: 0; }
    #messages { height: 100%; overflow-y: auto; padding: 16px 14px 20px; }
    #empty-state {
      position: absolute;
      inset: 0;
      z-index: 1;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 24px;
      text-align: center;
    }
    .vega-mark { width: 40px; height: 40px; margin-bottom: 8px; color: var(--accent-text); stroke-width: 2; }
    .empty-title { font-size: 16px; font-weight: 600; }
    .empty-subtitle { color: var(--muted); }
    .starter-chips { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; margin-top: 16px; }
    .starter-chip {
      padding: 6px 12px;
      border: 1px solid var(--border);
      border-radius: 999px;
      background: var(--surface);
      color: var(--muted);
      font-size: 12px;
    }
    .starter-chip:hover { border-color: var(--border-strong); color: var(--text); }

    .message { margin-bottom: 20px; }
    .message > .label { margin-bottom: 4px; color: var(--faint); font-size: 11px; font-weight: 600; }
    .message.user .content {
      padding: 8px 12px;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .message.error > .content { padding-left: 10px; border-left: 2px solid var(--accent); color: var(--muted); }

    /* Activity card */
    .activity-timeline { margin: 0 0 10px; font-size: 12px; }
    .activity-timeline.live { padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); }
    .activity-summary { display: flex; align-items: center; gap: 8px; color: var(--muted); cursor: pointer; list-style: none; }
    .activity-summary::-webkit-details-marker { display: none; }
    .activity-summary:hover { color: var(--text); }
    .live .activity-summary { color: var(--text); }
    .activity-headline { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-variant-numeric: tabular-nums; }
    .activity-chevron { color: var(--faint); transition: transform 0.12s; }
    .activity-timeline[open] > .activity-summary .activity-chevron { transform: rotate(90deg); }
    .activity-steps-list { display: flex; flex-direction: column; gap: 4px; margin-top: 8px; }
    .activity-step-main { display: flex; align-items: center; gap: 8px; min-width: 0; }
    .activity-step-main > .icon, .activity-step-main > .pulse-dot { flex: none; }
    .activity-step-label { flex: 0 0 auto; max-width: 100%; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); }
    .activity-step-row.running .activity-step-label { color: var(--text); }
    .activity-step-detail { flex: 1 1 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--faint); font-size: 11px; }
    .activity-step-time { flex: none; margin-left: auto; color: var(--faint); font-size: 11px; font-variant-numeric: tabular-nums; }
    .activity-step-time.nonzero { color: var(--del); }
    .step-done { color: var(--faint); }
    .step-warning { color: var(--warn); }
    .step-error { color: var(--accent-text); }
    .activity-step-output { margin: 2px 0 2px 22px; color: var(--faint); }
    .activity-step-output summary { cursor: pointer; }
    .activity-step-output pre { max-height: 160px; margin: 4px 0; padding: 8px; overflow: auto; border-radius: 6px; background: var(--bg); font: 11px/1.5 var(--mono); }
    .pulse-dot { display: inline-block; flex: none; width: 6px; height: 6px; margin: 0 4px; border-radius: 50%; background: var(--accent-text); animation: pulse 1.4s ease-in-out infinite; }
    @keyframes pulse { 50% { opacity: 0.3; } }

    /* Markdown */
    .markdown-body { overflow-wrap: anywhere; }
    .stream-done, .stream-block, .stream-tail { display: contents; }
    .markdown-body p, .markdown-body ul, .markdown-body ol, .markdown-body blockquote, .markdown-body .table-wrap { margin: 0 0 10px; }
    .markdown-body h1, .markdown-body h2, .markdown-body h3, .markdown-body h4 { margin: 16px 0 6px; font-weight: 600; line-height: 1.35; }
    .markdown-body h1 { font-size: 17px; }
    .markdown-body h2 { font-size: 15px; }
    .markdown-body h3, .markdown-body h4 { font-size: 13px; }
    .markdown-body ul, .markdown-body ol { padding-left: 20px; }
    .markdown-body li { margin: 3px 0; }
    .markdown-body li > ul, .markdown-body li > ol { margin: 3px 0 0; }
    .markdown-body blockquote { padding-left: 12px; border-left: 2px solid var(--border-strong); color: var(--muted); }
    .markdown-body hr { margin: 14px 0; border: 0; border-top: 1px solid var(--border); }
    .markdown-body a { color: var(--text); text-decoration-color: var(--faint); }
    .table-wrap { overflow-x: auto; }
    .markdown-body table { border-collapse: collapse; font-size: 12px; overflow-wrap: normal; }
    .markdown-body th, .markdown-body td { padding: 5px 10px; border: 1px solid var(--border); text-align: left; }
    .markdown-body th { background: var(--surface); font-weight: 600; }
    .inline-code { padding: 1px 5px; border-radius: 4px; background: var(--raised); font: 12px var(--mono); }
    .code-container { margin: 0 0 12px; overflow: hidden; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); }
    .code-header { display: flex; align-items: center; justify-content: space-between; padding: 4px 6px 4px 12px; border-bottom: 1px solid var(--border); }
    .code-lang { color: var(--faint); font: 11px var(--mono); }
    .code-actions { display: flex; gap: 2px; }
    .code-action-btn { padding: 2px 7px; border-radius: 5px; color: var(--muted); font-size: 11px; }
    .code-action-btn:hover { background: var(--raised); color: var(--text); }
    .code-container pre { margin: 0; padding: 10px 12px; overflow-x: auto; overflow-wrap: normal; font: 12px/1.55 var(--mono); }
    .cursor { display: inline-block; width: 6px; height: 13px; vertical-align: -2px; background: var(--accent-text); animation: pulse 1s steps(2) infinite; }

    /* Files and approvals */
    .changed-files-box, .tool-card, .approval, .action-card, .inline-notice {
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--surface);
    }
    .changed-files-box { margin-top: 12px; overflow: hidden; font-size: 12px; }
    .changed-files-title { display: flex; justify-content: space-between; gap: 8px; padding: 8px 12px; font-weight: 600; }
    .file-chip-row { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; padding: 6px 8px 6px 12px; border-top: 1px solid var(--border); }
    .file-chip-info { display: flex; flex: 1 1 auto; flex-wrap: wrap; max-width: 100%; align-items: center; gap: 8px; min-width: 0; }
    .file-chip-status { flex: none; color: var(--faint); font-size: 10px; font-weight: 600; letter-spacing: 0.04em; }
    .file-chip-status.created { color: var(--add); }
    .file-chip-status.deleted, .file-chip-status.missing { color: var(--del); }
    .file-chip-name { min-width: 0; overflow-wrap: anywhere; text-align: left; font: 12px var(--mono); }
    .file-chip-name:hover { text-decoration: underline; }
    .file-chip-stats, .diff-line-stats { display: inline-flex; flex: none; gap: 6px; font: 11px var(--mono); }
    .diff-stat-add { color: var(--add); }
    .diff-stat-del { color: var(--del); }
    .file-chip-actions { display: flex; flex: none; align-items: center; gap: 2px; margin-left: auto; }
    .file-chip-btn { padding: 2px 7px; border-radius: 5px; color: var(--muted); font-size: 11px; }
    .file-chip-btn:hover { background: var(--raised); color: var(--text); }
    .file-chip-btn.accept { color: var(--accent-text); }
    .generating .file-chip-btn.accept, .generating .file-chip-btn.revert { opacity: 0.4; pointer-events: none; }
    .file-review-state { padding: 0 6px; color: var(--faint); font-size: 11px; }
    .outside-workspace-tag { flex: none; padding: 1px 6px; border: 1px solid var(--border); border-radius: 999px; color: var(--warn); font-size: 10px; font-weight: 400; }
    .tool-card, .approval, .inline-notice, .action-card { padding: 10px 12px; }
    .tool-card-title { display: flex; align-items: center; gap: 8px; font-weight: 600; }
    .tool-card-reason, .inline-notice-detail { color: var(--muted); font-size: 12px; overflow-wrap: anywhere; }
    .tool-command-box, .approval > .content {
      max-height: 180px;
      margin: 8px 0;
      padding: 8px 10px;
      overflow: auto;
      border-radius: 6px;
      background: var(--bg);
      font: 12px/1.5 var(--mono);
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .tool-actions, .approval-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
    .tool-decision-note { color: var(--muted); font-size: 12px; }
    .btn-approve, .primary-btn { padding: 4px 12px; border-radius: 6px; background: var(--accent); color: #fff; font-size: 12px; font-weight: 600; }
    .btn-approve:hover:not(:disabled), .primary-btn:hover:not(:disabled) { background: #be123c; }
    .btn-reject, .secondary-btn { padding: 3px 11px; border: 1px solid var(--border-strong); border-radius: 6px; font-size: 12px; }
    .btn-reject:hover:not(:disabled), .secondary-btn:hover:not(:disabled) { background: var(--raised); }
    .action-card { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-top: 12px; }
    .action-card-text { color: var(--muted); }
    .inline-notice { margin-bottom: 16px; border-left: 2px solid var(--accent); font-size: 12px; }
    .inline-notice-failover { border-left-color: var(--warn); }

    /* Footer */
    footer { position: relative; flex: none; padding: 0 12px 8px; }
    .diff-panel-container { margin-bottom: 8px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); font-size: 12px; }
    .diff-panel-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 8px; padding: 6px 8px 6px 12px; }
    .diff-summary { display: flex; align-items: center; gap: 8px; cursor: pointer; }
    .diff-actions { display: flex; gap: 6px; }
    .diff-panel-container details > summary { list-style: none; }
    .diff-file-list { max-height: 132px; overflow-y: auto; border-top: 1px solid var(--border); padding: 4px; }
    .diff-file-row { display: flex; justify-content: space-between; gap: 8px; width: 100%; padding: 3px 8px; border-radius: 5px; }
    .diff-file-row:hover { background: var(--raised); }
    .diff-file-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font: 12px var(--mono); }

    .telemetry-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 6px 2px; color: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }
    .telemetry-model { display: flex; align-items: center; gap: 6px; min-width: 0; }
    .telemetry-model::before { content: ""; flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--faint); }
    .telemetry-bar.live .telemetry-model::before { background: var(--accent-text); animation: pulse 1.4s ease-in-out infinite; }
    #telemetry-model-pill { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .telemetry-tokens { display: flex; flex: none; gap: 6px; white-space: nowrap; }
    #telemetry-turn { color: var(--text); }
    #telemetry-session { margin-left: 4px; }

    .input-card { position: relative; border: 1px solid var(--border-strong); border-radius: 12px; background: var(--surface); transition: border-color 0.12s, box-shadow 0.12s; }
    .input-card:focus-within { border-color: rgba(244, 63, 94, 0.55); box-shadow: 0 0 0 3px var(--accent-soft); }
    #context-chips-bar { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 10px 0; }
    #context-chips-bar:not(:has(> :not([hidden]))) { display: none; }
    .context-pill { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; padding: 1px 8px; border: 1px dashed var(--border-strong); border-radius: 6px; color: var(--muted); font-size: 11px; }
    .context-pill > span:first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .context-pill.active-pill, .user-attached-pill { border-style: solid; background: var(--raised); color: var(--text); }
    .pill-remove { color: var(--faint); }
    .pill-remove:hover { color: var(--text); }
    .pill-remove svg { width: 11px; height: 11px; }
    #prompt { display: block; width: 100%; min-height: 44px; max-height: 200px; padding: 10px 12px 4px; border: 0; outline: 0; resize: none; background: transparent; line-height: 1.5; }
    #prompt::placeholder { color: var(--faint); }
    .input-toolbar { display: flex; align-items: center; gap: 2px; padding: 4px 6px 6px; }
    .toolbar-btn { display: flex; align-items: center; gap: 4px; min-width: 0; height: 26px; padding: 0 7px; border-radius: 6px; color: var(--muted); font-size: 12px; }
    .toolbar-btn:hover, .toolbar-btn[aria-expanded="true"] { background: var(--raised); color: var(--text); }
    .toolbar-btn > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    #attach-btn { flex: none; padding: 0 5px; }
    #model-optimizer-trigger { flex: 0 1 auto; }
    #mode-policy-trigger { flex: 0 1 auto; }
    #mode-policy-label { flex: none; }
    #policy-label { color: var(--faint); }
    .toolbar-btn .caret { flex: none; width: 10px; height: 10px; }
    #send { position: relative; display: grid; place-items: center; flex: none; width: 28px; height: 28px; margin-left: auto; border-radius: 8px; background: var(--accent); color: #fff; }
    #send:hover { background: #be123c; }
    #send svg { grid-area: 1 / 1; transition: opacity 0.12s, transform 0.12s; }
    #send .stop-icon { fill: currentColor; stroke: none; opacity: 0; transform: scale(0.5); }
    #send.is-running { background: var(--raised); color: var(--accent-text); box-shadow: inset 0 0 0 1px var(--border-strong); }
    #send.is-running .send-icon { opacity: 0; transform: scale(0.5); }
    #send.is-running .stop-icon { opacity: 1; transform: none; }

    .copilot-popover, .autocomplete-popup {
      position: absolute;
      left: 6px;
      right: 6px;
      bottom: 40px;
      z-index: 20;
      display: none;
      max-width: 320px;
      max-height: min(420px, 60vh);
      padding: 6px;
      overflow-y: auto;
      border: 1px solid var(--border-strong);
      border-radius: 10px;
      background: var(--raised);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.5);
    }
    .autocomplete-popup { bottom: calc(100% + 6px); }
    .copilot-popover.open, .autocomplete-popup.open { display: block; }
    .popover-header { padding: 6px 8px 4px; color: var(--faint); font-size: 11px; font-weight: 600; }
    .popover-divider { margin: 6px 0; border-top: 1px solid var(--border); }
    .popover-item { position: relative; display: block; width: 100%; padding: 5px 8px 5px 18px; border-radius: 6px; text-align: left; }
    .popover-item:hover, .popover-item:focus-visible { background: rgba(255, 255, 255, 0.06); }
    .popover-item.active::before { content: ""; position: absolute; top: 12px; left: 7px; width: 5px; height: 5px; border-radius: 50%; background: var(--accent-text); }
    .popover-item-title { display: block; }
    .popover-item-desc { display: block; color: var(--faint); font-size: 11px; line-height: 1.4; overflow-wrap: anywhere; }

    .status-footer-bar { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 6px 2px 0; color: var(--faint); font-size: 11px; }
    #status { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    #status.status-error { color: var(--accent-text); }
    #status.status-warning { color: var(--warn); }
    #logs-toggle { flex: none; }
    #logs-toggle:hover, #logs-toggle[aria-expanded="true"] { color: var(--text); }
    #output { max-height: 180px; margin: 6px 0 0; padding: 8px 10px; overflow: auto; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--muted); font: 11px/1.5 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }

    @container (max-width: 400px) {
      #telemetry-turn-split, #policy-label { display: none; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before { animation: none !important; transition: none !important; }
    }
`;

const CARET = '<svg class="caret" viewBox="0 0 16 16" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>';

export function createWebviewHtml(cspSource: string, nonce: string): string {
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${cspSource} 'nonce-${nonce}'; script-src 'nonce-${nonce}'; img-src ${cspSource} data:;">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Orchestrator Chat</title>
  <style nonce="${nonce}">${STYLES}</style>
</head>
<body>
  <header>
    <div id="target-path-bar" class="target-pill">
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 4.5V12a1 1 0 0 0 1 1h10a1 1 0 0 0 1-1V6a1 1 0 0 0-1-1H8L6.5 3.5H3a1 1 0 0 0-1 1z"/></svg>
      <button id="target-path-value" type="button" class="target-path-value">Finding workspace...</button>
      <span id="target-source-tag" class="target-source-tag" hidden></span>
    </div>
    <div class="header-actions">
      <button id="new-chat-btn" type="button" class="icon-btn" title="New Chat" aria-label="New Chat">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>
      </button>
      <button id="history-btn" type="button" class="icon-btn" title="History" aria-label="History" aria-expanded="false">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 8a5.5 5.5 0 1 0 1.8-4.1L2.5 5.5M2.5 2.5v3h3M8 5v3.2l2 1.3"/></svg>
      </button>
      <button id="settings-btn" type="button" class="icon-btn" title="Settings" aria-label="Settings">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 5h7M12 5h2M2 11h2M7 11h7"/><circle cx="10.5" cy="5" r="1.5"/><circle cx="5.5" cy="11" r="1.5"/></svg>
      </button>
    </div>
  </header>

  <aside id="sessions-drawer" class="sessions-drawer" aria-label="Chat history">
    <div class="sessions-header">
      <span>History</span>
      <button id="export-md-btn" type="button" class="session-action-btn" title="Export this chat as Markdown">Export</button>
    </div>
    <input id="session-search" type="text" placeholder="Search chats" aria-label="Search chats">
    <div id="sessions-list" class="sessions-list"></div>
  </aside>

  <div id="diagnostic-banner" class="diagnostic-banner" role="alert">
    <div class="diagnostic-banner-top">
      <span id="diagnostic-banner-title" class="diagnostic-banner-title"></span>
      <button id="diagnostic-reset-btn" type="button" class="secondary-btn">Reset State</button>
    </div>
    <div id="diagnostic-banner-reason" class="diagnostic-banner-reason"></div>
    <div id="diagnostic-banner-meta" class="diagnostic-banner-meta"></div>
  </div>

  <div id="conversation">
    <div id="empty-state">
      <svg class="vega-mark" viewBox="0 0 40 40" aria-hidden="true"><path d="M8 9l12 23L32 9M15 9l5 10 5-10"/></svg>
      <div class="empty-title">What are we building?</div>
      <div class="empty-subtitle">Ask a question, plan a change, or let Vega edit your code.</div>
      <div class="starter-chips">
        <button id="starter-explain" type="button" class="starter-chip">Explain active file</button>
        <button id="starter-bugs" type="button" class="starter-chip">Find bugs in workspace</button>
        <button id="starter-refactor" type="button" class="starter-chip">Plan a refactor</button>
      </div>
    </div>
    <main id="messages" role="log" aria-live="polite"></main>
  </div>

  <footer>
    <div id="diff-review-panel" class="hidden diff-panel-container" aria-live="polite">
      <div class="diff-panel-top">
        <div class="diff-summary">
          <span id="diff-file-count">0 files changed</span>
          <span id="diff-line-stats" class="diff-line-stats"></span>
        </div>
        <div class="diff-actions">
          <button id="btn-reject-all" type="button" class="secondary-btn">Revert all</button>
          <button id="btn-accept-all" type="button" class="primary-btn">Accept all</button>
        </div>
      </div>
      <div id="diff-file-list" class="diff-file-list"></div>
    </div>

    <div id="telemetry-bar" class="telemetry-bar">
      <div class="telemetry-model"><span id="telemetry-model-pill">Auto</span></div>
      <div id="telemetry-tokens-pill" class="telemetry-tokens">
        <span id="telemetry-turn">Turn: 0</span>
        <span id="telemetry-turn-split"></span>
        <span id="telemetry-session">Session: 0</span>
      </div>
    </div>

    <div class="input-card">
    <div id="model-optimizer-popover" class="copilot-popover">
      <div class="popover-header">Model</div>
      <div id="preferred-agent-list"></div>
      <div class="popover-divider"></div>
      <div class="popover-header">Routing</div>
      <button type="button" class="popover-item active" data-tier="standard">
        <span class="popover-item-title">Standard</span>
        <span class="popover-item-desc">Free cloud models first, then local Ollama</span>
      </button>
      <button type="button" class="popover-item" data-tier="high">
        <span class="popover-item-title">High</span>
        <span class="popover-item-desc">Prefers 70B-class models within each group</span>
      </button>
      <button type="button" class="popover-item" data-tier="max">
        <span class="popover-item-title">Max</span>
        <span class="popover-item-desc">Prefers the very largest models within each group</span>
      </button>
    </div>

    <div id="mode-policy-popover" class="copilot-popover">
      <div class="popover-header">Mode</div>
      <button type="button" class="popover-item active" data-workflow="agent">
        <span class="popover-item-title">Agent</span>
        <span class="popover-item-desc">Edits files and runs tools in the workspace</span>
      </button>
      <button type="button" class="popover-item" data-workflow="ask">
        <span class="popover-item-title">Ask</span>
        <span class="popover-item-desc">Answers questions without changing files</span>
      </button>
      <button type="button" class="popover-item" data-workflow="plan">
        <span class="popover-item-title">Plan</span>
        <span class="popover-item-desc">Proposes the steps before any edit</span>
      </button>
      <div class="popover-divider"></div>
      <div class="popover-header">Approvals</div>
      <button type="button" class="popover-item active" data-policy="auto_approve_safe">
        <span class="popover-item-title">Auto-Approve Safe</span>
        <span class="popover-item-desc">Still asks before destructive commands and writes outside the workspace</span>
      </button>
      <button type="button" class="popover-item" data-policy="ask_before_edits">
        <span class="popover-item-title">Ask First</span>
        <span class="popover-item-desc">Asks before every file write or command</span>
      </button>
    </div>

    <div id="autocomplete-popup" class="autocomplete-popup"></div>

      <div id="context-chips-bar">
        <button id="active-editor-pill" type="button" class="context-pill" aria-pressed="false" hidden title="Send the active file with your message. Secrets are redacted.">
          <span id="active-editor-pill-label">+ Active file</span>
        </button>
      </div>
      <textarea id="prompt" rows="1" aria-label="Message" placeholder="Chat with Orchestrator"></textarea>
      <div class="input-toolbar">
        <button id="attach-btn" type="button" class="toolbar-btn" title="Attach files" aria-label="Attach files">
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>
        </button>
        <button id="model-optimizer-trigger" type="button" class="toolbar-btn" title="Choose a model" aria-expanded="false">
          <span id="model-optimizer-label">Auto</span>${CARET}
        </button>
        <button id="mode-policy-trigger" type="button" class="toolbar-btn" title="Choose the mode and approvals" aria-expanded="false">
          <span id="mode-policy-label">Agent</span><span id="policy-label">Auto-Approve Safe</span>${CARET}
        </button>
        <button id="send" type="button" title="Send (Enter)" aria-label="Send">
          <svg class="send-icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 13V3.5M4 7.5l4-4 4 4"/></svg>
          <svg class="stop-icon" viewBox="0 0 16 16" aria-hidden="true"><rect x="4" y="4" width="8" height="8" rx="1.5"/></svg>
        </button>
      </div>
    </div>

    <div class="status-footer-bar">
      <button id="logs-toggle" type="button" aria-expanded="false" aria-controls="logs-panel">Logs</button>
      <div id="status" role="status">Ready.</div>
    </div>
    <div id="logs-panel" class="hidden"><div id="output"></div></div>
  </footer>

  <script nonce="${nonce}">${WEBVIEW_SCRIPT}</script>
</body>
</html>`;
}
