export function createWebviewHtml(cspSource: string, nonce: string): string {
  return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${cspSource} 'unsafe-inline'; script-src 'nonce-${nonce}'; img-src ${cspSource} data: https:; font-src ${cspSource};">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Orchestrator Chat</title>
  <style>
    :root {
      color-scheme: light dark;
      --orchestrator-radius: 8px;
    }
    * {
      box-sizing: border-box;
    }
    body {
      font-family: var(--vscode-font-family, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
      font-size: var(--vscode-font-size, 13px);
      color: var(--vscode-foreground, #cccccc);
      background: var(--vscode-sideBar-background, #181818);
      margin: 0;
      padding: 0;
      display: flex;
      flex-direction: column;
      height: 100vh;
      overflow: hidden;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      padding: 6px 12px;
      border-bottom: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.15));
      background: var(--vscode-sideBar-background, #181818);
      flex-shrink: 0;
    }
    .header-actions {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .icon-btn {
      background: transparent;
      color: var(--vscode-foreground);
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.3));
      border-radius: 4px;
      padding: 3px 7px;
      font-size: 11px;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 4px;
      transition: background 0.15s ease;
    }
    .icon-btn:hover:not(:disabled) {
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.15));
    }
    .icon-btn:disabled {
      opacity: 0.5;
      cursor: default;
    }
    #mode {
      display: none;
    }

    /* Sessions Drawer */
    .sessions-drawer {
      display: none;
      flex-direction: column;
      background: var(--vscode-sideBarSectionHeader-background, #222);
      border-bottom: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.2));
      padding: 10px 14px;
      max-height: 220px;
      overflow-y: auto;
      flex-shrink: 0;
      animation: slideDown 0.15s ease-out;
    }
    .sessions-drawer.open {
      display: flex;
    }
    @keyframes slideDown {
      from { opacity: 0; transform: translateY(-8px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .sessions-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 11px;
      font-weight: 600;
      margin-bottom: 6px;
      color: var(--vscode-descriptionForeground);
    }
    .sessions-search-box input {
      width: 100%;
      background: var(--vscode-input-background, #252526);
      border: 1px solid var(--vscode-input-border, rgba(128, 128, 128, 0.3));
      border-radius: 4px;
      color: var(--vscode-input-foreground);
      padding: 4px 8px;
      font-size: 11px;
      outline: none;
      margin-bottom: 8px;
    }
    .sessions-search-box input:focus {
      border-color: var(--vscode-focusBorder, #007acc);
    }
    .sessions-list {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .session-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 5px 8px;
      border-radius: 4px;
      background: rgba(128, 128, 128, 0.08);
      cursor: pointer;
      font-size: 12px;
      transition: background 0.15s ease;
    }
    .session-item:hover {
      background: var(--vscode-list-hoverBackground, rgba(128, 128, 128, 0.2));
    }
    .session-item.active {
      border-left: 2px solid var(--vscode-focusBorder, #007acc);
      background: var(--vscode-list-activeSelectionBackground, rgba(0, 122, 204, 0.2));
    }
    .session-title {
      flex: 1;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .session-actions {
      display: flex;
      align-items: center;
      gap: 4px;
      margin-left: 8px;
    }
    .session-action-btn {
      background: transparent;
      border: none;
      color: var(--vscode-descriptionForeground);
      cursor: pointer;
      padding: 2px 4px;
      border-radius: 3px;
      font-size: 11px;
    }
    .session-action-btn:hover {
      color: var(--vscode-foreground);
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.2));
    }
    .sessions-empty {
      font-size: 11px;
      color: var(--vscode-descriptionForeground);
      text-align: center;
      padding: 10px 0;
    }

    #messages {
      flex: 1;
      overflow-y: auto;
      padding: 14px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      scroll-behavior: smooth;
    }
    #messages::-webkit-scrollbar {
      width: 8px;
    }
    #messages::-webkit-scrollbar-thumb {
      background: var(--vscode-scrollbarSlider-background, rgba(128, 128, 128, 0.2));
      border-radius: 4px;
    }
    #messages::-webkit-scrollbar-thumb:hover {
      background: var(--vscode-scrollbarSlider-hoverBackground, rgba(128, 128, 128, 0.4));
    }

    .message {
      display: flex;
      flex-direction: column;
      max-width: 100%;
      word-break: break-word;
      animation: fadeIn 0.15s ease-out;
    }
    @keyframes fadeIn {
      from { opacity: 0; transform: translateY(4px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .label {
      font-size: 11px;
      font-weight: 600;
      color: var(--vscode-descriptionForeground, #888888);
      margin-bottom: 4px;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .message.user .label {
      color: var(--vscode-symbolIcon-keywordForeground, #4fc1ff);
    }
    .message.assistant .label {
      color: var(--vscode-editorGutter-addedBackground, #4ec9b0);
    }
    .content {
      font-size: var(--vscode-font-size, 13px);
      line-height: 1.5;
      padding: 8px 12px;
      border-radius: var(--orchestrator-radius);
    }
    .message.user .content {
      background: var(--vscode-editor-inactiveSelectionBackground, rgba(128, 128, 128, 0.15));
      color: var(--vscode-foreground);
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.2));
    }
    .message.assistant .content {
      background: transparent;
      color: var(--vscode-foreground);
      padding: 0;
    }
    .message.error .content {
      border: 1px solid var(--vscode-inputValidation-errorBorder, #be1100);
      background: var(--vscode-inputValidation-errorBackground, rgba(190, 17, 0, 0.1));
      color: var(--vscode-inputValidation-errorForeground, #ff6b68);
      padding: 8px 12px;
    }

    /* Markdown Styles */
    .markdown-body {
      font-size: 13px;
      line-height: 1.5;
    }
    .markdown-body p {
      margin: 0 0 8px 0;
    }
    .markdown-body p:last-child {
      margin-bottom: 0;
    }
    .markdown-body h1, .markdown-body h2, .markdown-body h3, .markdown-body h4 {
      margin: 12px 0 6px 0;
      font-weight: 600;
      line-height: 1.25;
    }
    .markdown-body h1 { font-size: 16px; border-bottom: 1px solid rgba(128, 128, 128, 0.2); padding-bottom: 4px; }
    .markdown-body h2 { font-size: 14px; }
    .markdown-body h3 { font-size: 13px; }
    .markdown-body ul, .markdown-body ol {
      margin: 4px 0 8px 0;
      padding-left: 20px;
    }
    .markdown-body li {
      margin: 2px 0;
    }
    .markdown-body code.inline-code {
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 11.5px;
      background: var(--vscode-textCodeBlock-background, rgba(128, 128, 128, 0.2));
      padding: 1px 4px;
      border-radius: 3px;
    }

    /* Fenced Code Container & Action Toolbar */
    .code-container {
      margin: 10px 0;
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.25));
      border-radius: 6px;
      overflow: hidden;
      background: var(--vscode-textCodeBlock-background, #1e1e1e);
    }
    .code-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 4px 10px;
      background: rgba(128, 128, 128, 0.12);
      border-bottom: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.15));
      font-size: 11px;
    }
    .code-lang {
      color: var(--vscode-descriptionForeground);
      font-family: var(--vscode-font-family, sans-serif);
      font-weight: 500;
      text-transform: lowercase;
    }
    .code-actions {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .code-action-btn {
      background: transparent;
      border: 1px solid rgba(128, 128, 128, 0.2);
      color: var(--vscode-foreground);
      font-size: 11px;
      border-radius: 3px;
      padding: 2px 6px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 3px;
      transition: background 0.15s ease;
    }
    .code-action-btn:hover {
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.2));
    }
    .code-container pre {
      margin: 0;
      padding: 10px 12px;
      overflow-x: auto;
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 12px;
      line-height: 1.45;
    }

    /* Diagnostic State Banner */
    .diagnostic-banner {
      display: none;
      flex-direction: column;
      gap: 4px;
      padding: 8px 12px;
      font-size: 11.5px;
      line-height: 1.4;
      border-bottom: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.25));
      flex-shrink: 0;
    }
    .diagnostic-banner.open {
      display: flex;
    }
    .diagnostic-banner.error {
      background: rgba(190, 17, 0, 0.14);
      border-left: 3px solid var(--vscode-inputValidation-errorBorder, #f14c4c);
      color: var(--vscode-foreground, #e5e5e5);
    }
    .diagnostic-banner.warning {
      background: rgba(204, 167, 0, 0.14);
      border-left: 3px solid var(--vscode-charts-yellow, #cca700);
      color: var(--vscode-foreground, #e5e5e5);
    }
    .diagnostic-banner-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .diagnostic-banner-title {
      font-weight: 600;
      font-size: 11.5px;
    }
    .diagnostic-banner-reason {
      font-size: 11px;
      color: var(--vscode-descriptionForeground, #cccccc);
      word-break: break-word;
    }
    .diagnostic-banner-meta {
      font-size: 10px;
      color: var(--vscode-descriptionForeground, #999999);
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
    }
    .diagnostic-reset-btn {
      background: var(--vscode-button-background, #007acc);
      color: var(--vscode-button-foreground, #fff);
      border: none;
      border-radius: 3px;
      padding: 3px 9px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      flex-shrink: 0;
    }
    .diagnostic-reset-btn:hover:not(:disabled) {
      background: var(--vscode-button-hoverBackground, #0062a3);
    }
    .diagnostic-reset-btn:disabled {
      opacity: 0.6;
      cursor: default;
    }

    /* Persistent Workspace / Target Path Bar */
    .target-path-bar {
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 4px 12px;
      font-size: 11px;
      background: rgba(128, 128, 128, 0.08);
      border-bottom: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.16));
      color: var(--vscode-descriptionForeground, #aaaaaa);
      flex-shrink: 0;
      min-width: 0;
    }
    .target-path-prefix {
      font-weight: 600;
      white-space: nowrap;
      color: var(--vscode-foreground, #cccccc);
      flex-shrink: 0;
    }
    .target-path-value {
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 11px;
      color: var(--vscode-textLink-foreground, #4fc1ff);
      background: transparent;
      border: none;
      padding: 0;
      cursor: pointer;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      text-align: left;
      min-width: 0;
      flex: 1;
    }
    .target-path-value:hover {
      text-decoration: underline;
    }
    .target-source-tag {
      font-size: 9.5px;
      font-weight: 600;
      padding: 1px 5px;
      border-radius: 3px;
      background: rgba(79, 193, 255, 0.15);
      color: #4fc1ff;
      white-space: nowrap;
      flex-shrink: 0;
    }

    /* Outside Workspace Badge */
    .outside-workspace-tag {
      font-size: 9.5px;
      font-weight: 600;
      padding: 1px 5px;
      border-radius: 3px;
      background: rgba(204, 167, 0, 0.18);
      color: #e2b23e;
      border: 1px solid rgba(204, 167, 0, 0.35);
      white-space: nowrap;
      flex-shrink: 0;
    }

    /* Live Collapsible Activity Timeline inside Assistant Turns */
    .activity-timeline {
      margin: 4px 0 8px 0;
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.2));
      border-radius: 6px;
      background: rgba(128, 128, 128, 0.06);
      overflow: hidden;
    }
    .activity-timeline summary {
      cursor: pointer;
      font-size: 11px;
      font-weight: 600;
      color: var(--vscode-descriptionForeground, #aaaaaa);
      padding: 5px 10px;
      user-select: none;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .activity-timeline summary:hover {
      background: rgba(128, 128, 128, 0.1);
    }
    .activity-steps-list {
      display: flex;
      flex-direction: column;
      gap: 2px;
      padding: 4px 10px 7px 10px;
      border-top: 1px solid rgba(128, 128, 128, 0.12);
    }
    .activity-step-row {
      display: flex;
      flex-direction: column;
      gap: 2px;
      font-size: 11px;
      padding: 2px 0;
    }
    .activity-step-main {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .activity-step-icon {
      flex-shrink: 0;
      width: 14px;
      text-align: center;
    }
    .activity-step-label {
      color: var(--vscode-foreground, #cccccc);
      word-break: break-all;
      flex: 1;
      min-width: 0;
    }
    .activity-step-exit {
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 10px;
      padding: 0 4px;
      border-radius: 3px;
      background: rgba(78, 201, 176, 0.18);
      color: #4ec9b0;
      white-space: nowrap;
    }
    .activity-step-exit.nonzero {
      background: rgba(241, 76, 76, 0.2);
      color: #f14c4c;
    }
    .activity-step-output {
      margin-left: 20px;
    }
    .activity-step-output summary {
      padding: 1px 4px;
      font-size: 10px;
      font-weight: 500;
      color: var(--vscode-descriptionForeground, #999);
    }
    .activity-step-output pre {
      margin: 2px 0 0 0;
      padding: 5px 7px;
      max-height: 110px;
      overflow: auto;
      font-size: 10.5px;
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      background: var(--vscode-textCodeBlock-background, #181818);
      border-radius: 4px;
      white-space: pre-wrap;
      word-break: break-all;
    }

    /* Changed Files Box */
    .changed-files-box {
      margin-top: 10px;
      padding: 8px 10px;
      border-radius: 6px;
      background: rgba(128, 128, 128, 0.08);
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.22));
    }
    .changed-files-title {
      font-size: 11px;
      font-weight: 600;
      color: var(--vscode-foreground, #d4d4d4);
      margin-bottom: 6px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .file-chip-row {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 8px;
      padding: 5px 0;
      font-size: 11.5px;
      border-bottom: 1px solid rgba(128, 128, 128, 0.1);
      flex-wrap: wrap;
    }
    .file-chip-row:last-child {
      border-bottom: none;
    }
    .file-chip-info {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      min-width: 0;
      flex: 1;
    }
    .file-chip-name {
      cursor: pointer;
      text-decoration: underline;
      text-decoration-color: transparent;
      word-break: break-all;
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 11px;
    }
    .file-chip-name:hover {
      text-decoration-color: currentColor;
    }
    .file-chip-status {
      font-size: 9.5px;
      padding: 1px 5px;
      border-radius: 3px;
      text-transform: uppercase;
      font-weight: 700;
      letter-spacing: 0.3px;
      flex-shrink: 0;
    }
    .file-chip-status.modified { background: rgba(226, 178, 62, 0.2); color: #e2b23e; }
    .file-chip-status.added, .file-chip-status.created { background: rgba(78, 201, 176, 0.2); color: #4ec9b0; }
    .file-chip-status.deleted { background: rgba(241, 76, 76, 0.2); color: #f14c4c; }
    .file-chip-status.missing { background: rgba(241, 76, 76, 0.15); color: #ff8a8a; }
    .file-chip-stats {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 10.5px;
      flex-shrink: 0;
    }
    .file-chip-actions {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-wrap: wrap;
      flex-shrink: 0;
    }
    .file-chip-btn {
      background: transparent;
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.3));
      color: var(--vscode-foreground);
      font-size: 10px;
      border-radius: 3px;
      padding: 2px 6px;
      cursor: pointer;
      white-space: nowrap;
    }
    .file-chip-btn:hover {
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.2));
    }

    /* Follow-up Suggestions */
    .follow-up-chips-box {
      margin-top: 10px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .follow-up-label {
      font-size: 10px;
      font-weight: 600;
      color: var(--vscode-descriptionForeground);
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .follow-up-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .follow-up-chip {
      background: var(--vscode-button-secondaryBackground, rgba(128, 128, 128, 0.15));
      color: var(--vscode-button-secondaryForeground, var(--vscode-foreground));
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.25));
      border-radius: 12px;
      padding: 3px 10px;
      font-size: 11px;
      cursor: pointer;
      text-align: left;
      transition: background 0.15s ease, border-color 0.15s ease;
    }
    .follow-up-chip:hover {
      background: var(--vscode-button-secondaryHoverBackground, rgba(128, 128, 128, 0.25));
      border-color: var(--vscode-focusBorder, #007acc);
    }
    .follow-up-chip:disabled {
      opacity: 0.5;
      cursor: not-allowed;
      pointer-events: none;
    }
    .protocol-status-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      margin: 4px 0;
      border-radius: 12px;
      font-size: 11px;
      line-height: 1.4;
      background: var(--vscode-badge-background, rgba(255, 255, 255, 0.06));
      color: var(--vscode-badge-foreground, var(--vscode-foreground));
      border: 1px solid var(--vscode-widget-border, rgba(255, 255, 255, 0.1));
      max-width: 95%;
      word-break: break-word;
    }
    .protocol-status-destination {
      border-left: 3px solid var(--vscode-charts-blue, #3794ff);
    }
    .protocol-status-progress {
      border-left: 3px solid var(--vscode-charts-yellow, #cca700);
    }
    .protocol-status-verified {
      border-left: 3px solid var(--vscode-charts-green, #89d185);
    }

    /* Plan First Action Card */
    .plan-card {
      margin-top: 10px;
      padding: 10px 12px;
      border-radius: 6px;
      background: rgba(0, 122, 204, 0.1);
      border: 1px solid var(--vscode-focusBorder, #007acc);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .plan-card-text {
      font-size: 12px;
      font-weight: 500;
    }
    .btn-execute-plan {
      background: var(--vscode-button-background, #007acc);
      color: var(--vscode-button-foreground, #fff);
      border: none;
      border-radius: 4px;
      padding: 4px 10px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
    }
    .btn-execute-plan:hover {
      background: var(--vscode-button-hoverBackground, #0062a3);
    }

    /* Streaming Cursor */
    .cursor {
      display: inline-block;
      width: 6px;
      height: 14px;
      vertical-align: middle;
      background: var(--vscode-foreground, #ccc);
      animation: blink 0.8s infinite;
      margin-left: 2px;
    }
    @keyframes blink {
      0%, 100% { opacity: 1; }
      50% { opacity: 0; }
    }

    /* Tool & Approval Prompt Cards */
    .message.tool-card, .message.approval {
      background: var(--vscode-editorWidget-background, #252526);
      border: 1px solid var(--vscode-widget-border, #454545);
      border-radius: 6px;
      padding: 10px 12px;
      gap: 8px;
    }
    .tool-card-title, .approval-title {
      font-size: 12px;
      font-weight: 600;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .tool-command-box, .approval-detail {
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 11.5px;
      background: var(--vscode-textCodeBlock-background, #181818);
      padding: 6px 8px;
      border-radius: 4px;
      overflow-x: auto;
      white-space: pre-wrap;
      word-break: break-all;
    }
    .tool-actions, .approval-actions {
      display: flex;
      gap: 8px;
      margin-top: 4px;
    }
    .btn-approve {
      background: var(--vscode-button-background, #007acc);
      color: var(--vscode-button-foreground, #fff);
      border: none;
      border-radius: 4px;
      padding: 4px 12px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
    }
    .btn-approve:hover { background: var(--vscode-button-hoverBackground, #0062a3); }
    .btn-reject {
      background: var(--vscode-button-secondaryBackground, #3a3d41);
      color: var(--vscode-button-secondaryForeground, #fff);
      border: none;
      border-radius: 4px;
      padding: 4px 12px;
      font-size: 11px;
      cursor: pointer;
    }
    .btn-reject:hover { background: var(--vscode-button-secondaryHoverBackground, #45494e); }
    .tool-decision-note {
      font-size: 11px;
      font-style: italic;
      color: var(--vscode-descriptionForeground);
    }

    /* Expandable Activity Drawer */
    #activity {
      padding: 0 14px;
      margin-top: 4px;
      border-top: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.15));
    }
    #activity summary {
      cursor: pointer;
      font-size: 11px;
      color: var(--vscode-descriptionForeground);
      padding: 6px 0;
      user-select: none;
    }
    #output {
      max-height: 120px;
      overflow: auto;
      white-space: pre-wrap;
      word-break: break-all;
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 11px;
      background: var(--vscode-textCodeBlock-background, #181818);
      padding: 6px 8px;
      border-radius: 4px;
      margin: 4px 0;
    }

    /* Input Footer Container */
    footer {
      padding: 10px 14px 10px 14px;
      background: var(--vscode-sideBar-background, #181818);
      border-top: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.15));
      flex-shrink: 0;
      position: relative;
    }
    .input-card {
      display: flex;
      flex-direction: column;
      background: var(--vscode-input-background, #252526);
      border: 1px solid var(--vscode-input-border, rgba(128, 128, 128, 0.3));
      border-radius: var(--orchestrator-radius);
      padding: 6px 8px 6px 8px;
      transition: border-color 0.15s ease;
      position: relative;
    }
    .input-card:focus-within {
      border-color: var(--vscode-focusBorder, #007acc);
    }

    /* Context Chips Bar */
    #context-chips-bar {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-bottom: 4px;
      min-height: 0;
    }
    .context-pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 11px;
      padding: 2px 7px;
      border-radius: 12px;
      background: rgba(128, 128, 128, 0.15);
      border: 1px solid rgba(128, 128, 128, 0.25);
      color: var(--vscode-foreground);
      user-select: none;
    }
    .context-pill.active-pill {
      cursor: pointer;
      border-color: var(--vscode-focusBorder, #007acc);
    }
    .context-pill.active-pill.disabled {
      opacity: 0.5;
      text-decoration: line-through;
    }
    .pill-remove {
      background: transparent;
      border: none;
      color: var(--vscode-descriptionForeground);
      cursor: pointer;
      padding: 0 2px;
      font-size: 12px;
      line-height: 1;
    }
    .pill-remove:hover {
      color: var(--vscode-foreground);
    }

    /* Autocomplete Popup */
    .autocomplete-popup {
      display: none;
      position: absolute;
      bottom: 84px;
      left: 14px;
      right: 14px;
      background: var(--vscode-menu-background, #252526);
      border: 1px solid var(--vscode-menu-border, #454545);
      border-radius: 6px;
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.45);
      z-index: 200;
      max-height: 180px;
      overflow-y: auto;
    }
    .autocomplete-popup.open {
      display: flex;
      flex-direction: column;
    }
    .autocomplete-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 6px 10px;
      cursor: pointer;
      font-size: 12px;
    }
    .autocomplete-item:hover, .autocomplete-item.selected {
      background: var(--vscode-menu-selectionBackground, #094771);
      color: var(--vscode-menu-selectionForeground, #ffffff);
    }
    .autocomplete-tag {
      font-weight: 600;
      color: var(--vscode-symbolIcon-keywordForeground, #4fc1ff);
      margin-right: 8px;
    }
    .autocomplete-desc {
      font-size: 11px;
      color: var(--vscode-descriptionForeground);
    }

    /* Prompt Textarea */
    textarea#prompt {
      width: 100%;
      min-height: 44px;
      max-height: 160px;
      border: none;
      background: transparent;
      color: var(--vscode-input-foreground, #cccccc);
      font-family: inherit;
      font-size: var(--vscode-font-size, 13px);
      resize: none;
      outline: none;
      line-height: 1.45;
      padding: 2px 4px;
    }
    textarea#prompt::placeholder {
      color: var(--vscode-input-placeholderForeground, rgba(255, 255, 255, 0.4));
    }

    /* Toolbar inside Input Box */
    .input-toolbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-top: 4px;
      padding-top: 4px;
      border-top: 1px solid rgba(128, 128, 128, 0.1);
    }
    .input-toolbar-left {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-wrap: wrap;
      min-width: 0;
    }
    .input-toolbar-right {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }
    .generating-badge {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      font-size: 11px;
      font-weight: 500;
      color: #4ec9b0;
      white-space: nowrap;
      margin-left: 4px;
      animation: generatingPulse 1.2s ease-in-out infinite alternate;
      user-select: none;
    }
    @keyframes generatingPulse {
      0% { opacity: 0.55; }
      100% { opacity: 1; }
    }
    .toolbar-btn {
      background: transparent;
      border: 1px solid transparent;
      color: var(--vscode-foreground);
      font-size: 11px;
      padding: 3px 6px;
      border-radius: 4px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      transition: background 0.15s ease, border-color 0.15s ease;
    }
    .toolbar-btn:hover {
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.15));
      border-color: rgba(128, 128, 128, 0.2);
    }
    .toolbar-btn svg {
      width: 13px;
      height: 13px;
      fill: currentColor;
    }
    .dropdown-arrow {
      font-size: 9px;
      opacity: 0.7;
      margin-left: 1px;
    }

    /* Send & Stop Buttons */
    #send {
      background: var(--vscode-button-background, #007acc);
      color: var(--vscode-button-foreground, #ffffff);
      border: none;
      border-radius: 4px;
      width: 26px;
      height: 26px;
      padding: 0;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      transition: background 0.15s ease, opacity 0.15s ease;
    }
    #send:hover:not(:disabled) {
      background: var(--vscode-button-hoverBackground, #0062a3);
    }
    #send:disabled {
      opacity: 0.4;
      cursor: not-allowed;
    }
    #stop-btn {
      background: #e51400;
      color: #ffffff;
      border: none;
      border-radius: 4px;
      width: 26px;
      height: 26px;
      display: none;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      font-size: 12px;
      line-height: 1;
      padding: 0;
      transition: background 0.15s ease;
    }
    #stop-btn:hover {
      background: #f14c4c;
    }

    /* Footer Status Bar Below Input */
    .status-footer-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-top: 6px;
      font-size: 11px;
      color: var(--vscode-descriptionForeground);
      min-width: 0;
    }
    .status-footer-left {
      display: flex;
      align-items: center;
      gap: 6px;
      min-width: 0;
      flex: 1;
    }
    .mode-policy-pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      background: rgba(128, 128, 128, 0.14);
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.28));
      color: var(--vscode-foreground, #cccccc);
      font-size: 10.5px;
      font-weight: 500;
      cursor: pointer;
      padding: 2px 8px;
      border-radius: 10px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      max-width: 100%;
    }
    .mode-policy-pill:hover {
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.24));
      border-color: var(--vscode-focusBorder, #007acc);
    }
    .orchestrator-label-badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-weight: 500;
      flex-shrink: 0;
    }
    .footer-action-btn {
      background: transparent;
      border: none;
      color: var(--vscode-descriptionForeground);
      font-size: 11px;
      cursor: pointer;
      padding: 2px 4px;
      border-radius: 3px;
      display: inline-flex;
      align-items: center;
      gap: 3px;
    }
    .footer-action-btn:hover {
      color: var(--vscode-foreground);
      background: var(--vscode-toolbar-hoverBackground, rgba(128, 128, 128, 0.15));
    }
    #status {
      font-size: 11px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 165px;
      flex-shrink: 0;
    }
    #status.status-error {
      color: var(--vscode-inputValidation-errorForeground, #ff6b68);
      font-weight: 600;
    }
    #status.status-warning {
      color: var(--vscode-charts-yellow, #e2b23e);
      font-weight: 600;
    }

    /* Popovers Base — anchored cleanly above footer without clipping */
    .copilot-popover {
      position: absolute;
      bottom: calc(100% + 6px);
      left: 10px;
      right: auto;
      background: var(--vscode-menu-background, #252526);
      border: 1px solid var(--vscode-menu-border, var(--vscode-widget-border, #454545));
      border-radius: 6px;
      box-shadow: 0 6px 20px rgba(0, 0, 0, 0.5);
      z-index: 300;
      display: none;
      flex-direction: column;
      padding: 6px 0;
      min-width: 210px;
      max-width: calc(100% - 20px);
      max-height: min(360px, 60vh);
      overflow-y: auto;
      user-select: none;
    }
    .copilot-popover.open {
      display: flex;
    }
    .popover-header {
      font-size: 11px;
      font-weight: 600;
      color: var(--vscode-descriptionForeground);
      padding: 4px 12px;
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }
    .popover-item {
      padding: 6px 12px;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      gap: 2px;
      transition: background 0.1s ease;
    }
    .popover-item:hover {
      background: var(--vscode-menu-selectionBackground, #094771);
      color: var(--vscode-menu-selectionForeground, #ffffff);
    }
    .popover-item.active {
      font-weight: 600;
      color: var(--vscode-focusBorder, #007acc);
    }
    .popover-item:hover.active {
      color: #fff;
    }
    .popover-item-title {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 12px;
    }
    .popover-shortcut {
      font-size: 10px;
      opacity: 0.6;
    }
    .popover-item-desc {
      font-size: 11px;
      color: var(--vscode-descriptionForeground);
    }
    .popover-item:hover .popover-item-desc {
      color: var(--vscode-menu-selectionForeground, #ffffff);
      opacity: 0.85;
    }
    .popover-divider {
      height: 1px;
      background: var(--vscode-menu-separatorBackground, rgba(128, 128, 128, 0.2));
      margin: 4px 0;
    }
  
    /* === ZERO-BLUR & RUNNING-STATE OVERLAY REMOVAL === */
    *, *::before, *::after {
      backdrop-filter: none !important;
      -webkit-backdrop-filter: none !important;
    }
    .task-running-overlay,
    .blur-background,
    .running-overlay,
    .overlay,
    .loading-overlay,
    .stream-overlay,
    .modal-overlay,
    .modal-backdrop {
      display: none !important;
      opacity: 0 !important;
      visibility: hidden !important;
      pointer-events: none !important;
      filter: none !important;
      backdrop-filter: none !important;
    }
    #messages {
      filter: none !important;
      opacity: 1 !important;
      visibility: visible !important;
    }
    .message {
      filter: none !important;
      opacity: 1 !important;
    }
    .message.streaming {
      filter: none !important;
      opacity: 1 !important;
    }
    footer {
      position: sticky !important;
      bottom: 0 !important;
      z-index: 50 !important;
    }

    /* Unified Batched Diff Review Panel */
    .hidden {
      display: none !important;
    }
    .diff-panel-container {
      margin-bottom: 8px;
      padding: 8px 10px;
      border: 1px solid var(--vscode-panel-border, rgba(255, 75, 75, 0.35));
      border-radius: 7px;
      background: var(--vscode-editorWidget-background, #1c1c1c);
      display: flex;
      flex-direction: column;
      gap: 7px;
    }
    .diff-panel-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .diff-summary {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 11.5px;
      font-weight: 600;
      color: var(--vscode-foreground, #e5e5e5);
    }
    .diff-line-stats {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-family: var(--vscode-editor-font-family, Consolas, monospace);
      font-size: 11px;
    }
    .diff-stat-add {
      color: #4ec9b0;
    }
    .diff-stat-del {
      color: #f14c4c;
    }
    .diff-actions {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .secondary-btn {
      background: transparent;
      color: var(--vscode-foreground, #d4d4d4);
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.4));
      border-radius: 4px;
      padding: 4px 9px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.15s ease, border-color 0.15s ease;
    }
    .secondary-btn:hover {
      background: rgba(241, 76, 76, 0.14);
      border-color: #f14c4c;
      color: #ff8a8a;
    }
    .primary-btn {
      background: var(--vscode-button-background, #FF4B4B);
      color: var(--vscode-button-foreground, #ffffff);
      border: 1px solid transparent;
      border-radius: 4px;
      padding: 4px 10px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.15s ease;
    }
    .primary-btn:hover {
      background: var(--vscode-button-hoverBackground, #ff6666);
    }
    .diff-file-list {
      display: flex;
      flex-direction: column;
      gap: 3px;
      max-height: 110px;
      overflow-y: auto;
      border-top: 1px solid rgba(128, 128, 128, 0.18);
      padding-top: 6px;
    }
    .diff-file-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 3px 6px;
      border-radius: 4px;
      font-size: 11.5px;
      cursor: pointer;
      color: var(--vscode-foreground, #cccccc);
      background: transparent;
      border: none;
      width: 100%;
      text-align: left;
    }
    .diff-file-row:hover {
      background: var(--vscode-list-hoverBackground, rgba(128, 128, 128, 0.16));
    }
    .diff-file-name {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .diff-file-badge {
      font-size: 10px;
      font-weight: 700;
      padding: 1px 4px;
      border-radius: 3px;
      margin-right: 5px;
    }
    .diff-file-badge.added { background: rgba(78, 201, 176, 0.18); color: #4ec9b0; }
    .diff-file-badge.modified { background: rgba(226, 178, 62, 0.18); color: #e2b23e; }

    /* Live Telemetry Bar above Composer */
    .telemetry-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 3px 8px;
      margin-bottom: 6px;
      border-radius: 5px;
      border: 1px solid var(--vscode-panel-border, rgba(128, 128, 128, 0.22));
      background: var(--vscode-editorWidget-background, rgba(128, 128, 128, 0.08));
      font-size: 11px;
      color: var(--vscode-descriptionForeground, #a0a0a0);
      min-height: 22px;
    }
    .telemetry-pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      white-space: nowrap;
      line-height: 1.2;
    }
    .telemetry-model-pill {
      overflow: hidden;
      text-overflow: ellipsis;
      min-width: 0;
      color: var(--vscode-foreground, #cccccc);
      font-weight: 500;
    }
    .telemetry-tokens-pill {
      flex-shrink: 0;
      font-variant-numeric: tabular-nums;
      opacity: 0.9;
    }

    /* Inline Failover & Provider Error Notices */
    .inline-notice {
      display: flex;
      flex-direction: column;
      gap: 2px;
      padding: 6px 10px;
      margin: 4px 0;
      border-radius: 6px;
      font-size: 11.5px;
      line-height: 1.35;
      border: 1px solid transparent;
    }
    .inline-notice-failover {
      background: var(--vscode-inputValidation-warningBackground, rgba(226, 178, 62, 0.12));
      border-color: var(--vscode-inputValidation-warningBorder, rgba(226, 178, 62, 0.45));
      color: var(--vscode-foreground, #e0e0e0);
    }
    .inline-notice-error {
      background: var(--vscode-inputValidation-errorBackground, rgba(244, 63, 94, 0.12));
      border-color: var(--vscode-inputValidation-errorBorder, rgba(244, 63, 94, 0.45));
      color: var(--vscode-errorForeground, #f87171);
    }
    .inline-notice-headline {
      font-weight: 600;
    }
    .inline-notice-detail {
      font-size: 11px;
      opacity: 0.85;
      word-break: break-word;
    }

    .context-pill.disabled {
      opacity: 0.72;
      border-style: dashed;
      background: transparent;
    }

  </style>
</head>
<body>
  <header>
    <div class="header-actions">
      <button id="new-chat-btn" type="button" class="icon-btn" title="New Chat">+ New Chat</button>
      <button id="history-btn" type="button" class="icon-btn" title="Sessions / History">🕒</button>
      <button id="settings-btn" type="button" class="icon-btn" title="Orchestrator Chat Settings" aria-label="Open Orchestrator Chat settings">⚙</button>
    </div>
  </header>

  <!-- Diagnostic Banner (stale / safety-blocked / approval state) -->
  <div id="diagnostic-banner" class="diagnostic-banner" role="alert" aria-live="polite">
    <div class="diagnostic-banner-top">
      <span id="diagnostic-banner-title" class="diagnostic-banner-title"></span>
      <button id="diagnostic-reset-btn" type="button" class="diagnostic-reset-btn">Reset State</button>
    </div>
    <div id="diagnostic-banner-reason" class="diagnostic-banner-reason"></div>
    <div id="diagnostic-banner-meta" class="diagnostic-banner-meta"></div>
  </div>

  <!-- Persistent Workspace / Target Path Bar -->
  <div id="target-path-bar" class="target-path-bar" title="Resolved save root directory for agent file changes">
    <span class="target-path-prefix">Target:</span>
    <button id="target-path-value" type="button" class="target-path-value" title="Click to reveal target directory">Resolving workspace...</button>
    <span id="target-source-tag" class="target-source-tag" style="display: none;"></span>
  </div>

  <!-- Sessions Drawer -->
  <div id="sessions-drawer" class="sessions-drawer">
    <div class="sessions-header">
      <span>Chat Sessions</span>
      <button id="export-md-btn" type="button" class="session-action-btn" title="Export conversation to Markdown">📥 Export</button>
    </div>
    <div class="sessions-search-box">
      <input id="session-search" type="text" placeholder="Search sessions..." />
    </div>
    <div id="sessions-list" class="sessions-list">
      <div class="sessions-empty">No saved sessions yet.</div>
    </div>
  </div>

  <div id="mode" aria-hidden="true"></div>

  <main id="messages" role="log" aria-live="polite"></main>

  <details id="activity">
    <summary>Orchestrator output</summary>
    <div id="output"></div>
  </details>

  <footer>
    <!-- Popover 1: Model Optimizer & Provider Lineup -->
    <div id="model-optimizer-popover" class="copilot-popover" style="left: 10px; width: 268px;">
      <div class="popover-header">Model Optimizer</div>
      <div class="popover-item active" data-tier="standard">
        <div class="popover-item-title"><span>Standard (Balanced)</span></div>
        <div class="popover-item-desc">Free OpenRouter &rarr; Groq/Gemini/Cohere &rarr; Local Ollama.</div>
      </div>
      <div class="popover-item" data-tier="high">
        <div class="popover-item-title"><span>High (70B / Frontier First)</span></div>
        <div class="popover-item-desc">Prioritizes 70B+ &amp; top frontier free models for tough reasoning.</div>
      </div>
      <div class="popover-item" data-tier="max">
        <div class="popover-item-title"><span>Max (Exhaustive Lineup)</span></div>
        <div class="popover-item-desc">Tries every eligible zero-cost route across all providers.</div>
      </div>
      <div class="popover-divider"></div>
      <div class="popover-header" style="font-size: 10px;">&gt; Preferred Agent Override</div>
      <div id="preferred-agent-list">
        <div class="popover-item active" data-agent="">
          <div class="popover-item-title"><span>Auto (Dynamic Routing)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-nemotron-ultra">
          <div class="popover-item-title"><span>Cline (Nemotron 3 Ultra Free)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-free-router">
          <div class="popover-item-title"><span>Cline (OpenRouter Free Router Auto)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-groq-llama3">
          <div class="popover-item-title"><span>Groq (Llama 3.3 70B)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-gemini-flash">
          <div class="popover-item-title"><span>Google Gemini (Flash Fast)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-cohere-direct">
          <div class="popover-item-title"><span>Cohere API (Command R 2024)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-nvidia-evaluation">
          <div class="popover-item-title"><span>Cline (NVIDIA Nemotron Evaluation)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-cloudflare-glm47-flash">
          <div class="popover-item-title"><span>Cloudflare Workers AI (GLM-4.7-Flash)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-zai-glm">
          <div class="popover-item-title"><span>Z.AI (GLM-4.5-Flash)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-ollama-vega">
          <div class="popover-item-title"><span>Local Ollama (Vega)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-ollama-qwen">
          <div class="popover-item-title"><span>Local Ollama (Qwen 2.5 3B)</span></div>
        </div>
        <div class="popover-item" data-agent="cline-ollama-coder">
          <div class="popover-item-title"><span>Local Ollama (Qwen Coder Backup 3B)</span></div>
        </div>
      </div>
    </div>

    <!-- Popover 2: Unified Workflow & Execution Policy -->
    <div id="mode-policy-popover" class="copilot-popover" style="left: 10px; width: 280px;">
      <div class="popover-header">Workflow</div>
      <div class="popover-item active" data-workflow="agent">
        <div class="popover-item-title"><span>&lt;/&gt; Agent</span></div>
        <div class="popover-item-desc">Edits files &amp; runs tools directly inside the workspace.</div>
      </div>
      <div class="popover-item" data-workflow="plan">
        <div class="popover-item-title"><span>Plan</span></div>
        <div class="popover-item-desc">Plan only, no edits &mdash; proposes a step-by-step plan first.</div>
      </div>
      <div class="popover-item" data-workflow="ask">
        <div class="popover-item-title">
          <span>? Ask</span>
        </div>
        <div class="popover-item-desc">Q&amp;A only &mdash; explanations and guidance with no file changes.</div>
      </div>
      <div class="popover-divider"></div>
      <div class="popover-header">Execution Policy</div>
      <div class="popover-item" data-policy="ask_before_edits" aria-label="Ask Before Edits">
        <div class="popover-item-title"><span>Ask Before Edits</span></div>
        <div class="popover-item-desc">Pauses with Approve/Reject before file writes or commands.</div>
      </div>
      <div class="popover-item active" data-policy="auto_approve_safe" aria-label="Auto-Approve Safe">
        <div class="popover-item-title"><span>Auto-Approve Safe</span></div>
        <div class="popover-item-desc">Auto-runs safe workspace edits/reads; still pauses for destructive commands or outside-workspace writes.</div>
      </div>
    </div>

    <!-- Autocomplete Popup -->
    <div id="autocomplete-popup" class="autocomplete-popup"></div>

    <!-- Unified Batched Diff Review Panel -->
    <div id="diff-review-panel" class="hidden diff-panel-container" aria-live="polite">
      <div class="diff-panel-top">
        <div class="diff-summary">
          <span id="diff-file-count">0 files changed</span>
          <span id="diff-line-stats" class="diff-line-stats"></span>
        </div>
        <div class="diff-actions">
          <button id="btn-reject-all" type="button" class="secondary-btn">Reject all</button>
          <button id="btn-accept-all" type="button" class="primary-btn">Accept all</button>
        </div>
      </div>
      <div id="diff-file-list" class="diff-file-list"></div>
    </div>

    <!-- Compact Always-Visible Telemetry Bar -->
    <div id="telemetry-bar" class="telemetry-bar" aria-live="polite">
      <span id="telemetry-model-pill" class="telemetry-pill telemetry-model-pill" title="Active model">Model: Auto</span>
      <span id="telemetry-tokens-pill" class="telemetry-pill telemetry-tokens-pill" title="Session token usage">Tokens: 0</span>
    </div>

    <!-- Copilot Input Card -->
    <div class="input-card">
      <!-- Top Row: Context Chips Bar -->
      <div id="context-chips-bar">
        <button id="active-editor-pill" type="button" class="context-pill disabled" aria-pressed="false" style="display: none;" title="Toggle including the active file contents with your message (opt-in; secrets are redacted)">
          <span id="active-editor-pill-label">+ Include active file</span>
        </button>
      </div>

      <!-- Middle Row: Textarea -->
      <textarea id="prompt" aria-label="Coding task" placeholder="Chat with Orchestrator"></textarea>

      <!-- Bottom Toolbar inside Input Box -->
      <div class="input-toolbar">
        <div class="input-toolbar-left">
          <button id="attach-btn" type="button" class="toolbar-btn" title="Attach context from workspace (+)">
            <svg viewBox="0 0 16 16"><path d="M8 2a.75.75 0 0 1 .75.75v4.5h4.5a.75.75 0 0 1 0 1.5h-4.5v4.5a.75.75 0 0 1-1.5 0v-4.5h-4.5a.75.75 0 0 1 0-1.5h4.5v-4.5A.75.75 0 0 1 8 2z"/></svg>
          </button>
          <button id="model-optimizer-trigger" type="button" class="toolbar-btn" title="Select model routing and optimizer">
            <span id="model-optimizer-label">Auto | Standard</span>
            <span class="dropdown-arrow">&#9662;</span>
          </button>
          <span id="model-generating-badge" class="generating-badge" style="display: none;">&bull; Generating...</span>
        </div>
        <div class="input-toolbar-right">
          <button id="stop-btn" type="button" title="Stop task">&#9632;</button>
          <button id="send" type="button" title="Send (Enter)">&#8593;</button>
        </div>
      </div>
    </div>

    <!-- Footer Status Bar -->
    <div class="status-footer-bar">
      <div class="status-footer-left">
        <button id="mode-policy-trigger" type="button" class="mode-policy-pill" title="Configure Workflow &amp; Execution Policy">
          <span id="mode-policy-label">Agent &bull; Auto-Approve Safe</span>
          <span class="dropdown-arrow">&#9662;</span>
        </button>
      </div>
      <div id="status" role="status" aria-live="polite">Ready.</div>
    </div>
  </footer>

  <script nonce="${nonce}">
    function reportWebviewError(kind, detail) {
      const message = kind + ": " + ((detail && (detail.stack || detail.message)) || String(detail));
      console.error("[Webview " + kind + "]", detail);
      try {
        const target = document.getElementById("output");
        if (target) {
          target.textContent += "\\n[UI Error] " + message + "\\n";
          target.scrollTop = target.scrollHeight;
        }
        const statusEl = document.getElementById("status");
        if (statusEl) statusEl.textContent = "Error: " + message.split("\\n")[0].slice(0, 200);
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

    function findEl(id) {
      try {
        if (typeof document.querySelector === "function") {
          return document.querySelector("#" + id);
        }
      } catch (e) {}
      return null;
    }

    const stopBtn = findEl("stop-btn");
    const historyBtn = findEl("history-btn");
    const newChatBtn = findEl("new-chat-btn");
    const settingsBtn = findEl("settings-btn");
    const preferredAgentList = findEl("preferred-agent-list");
    const telemetryModelPill = findEl("telemetry-model-pill");
    const telemetryTokensPill = findEl("telemetry-tokens-pill");
    const sessionsDrawer = findEl("sessions-drawer");
    const sessionSearch = findEl("session-search");
    const sessionsList = findEl("sessions-list");
    const exportMdBtn = findEl("export-md-btn");
    const autocompletePopup = findEl("autocomplete-popup");

    // Diagnostic banner & target path bar
    const diagnosticBanner = findEl("diagnostic-banner");
    const diagnosticBannerTitle = findEl("diagnostic-banner-title");
    const diagnosticBannerReason = findEl("diagnostic-banner-reason");
    const diagnosticBannerMeta = findEl("diagnostic-banner-meta");
    const diagnosticResetBtn = findEl("diagnostic-reset-btn");
    const targetPathValue = findEl("target-path-value");
    const targetSourceTag = findEl("target-source-tag");

    // UI state (single non-overlapping Workflow + Execution Policy)
    let workflow = "agent";
    let executionPolicy = "auto_approve_safe";
    let chatMode = "agent";
    let executionMode = "interactive";
    let optimizeTier = "standard";
    let preferredAgent = "";
    let permissions = "safe_auto";
    let autoApproveEnabled = true;
    let isCurrentlyGenerating = false;
    let latestOrchestratorState = null;

    let activeEditorData = null;
    let activeEditorEnabled = false;
    let availableModels = [];
    let currentActiveModel = null;
    let currentTokenTotals = { promptTokens: 0, completionTokens: 0, totalTokens: 0 };
    let attachedFiles = [];
    let savedSessions = [];
    let activeSessionId = undefined;

    // Context pills elements
    const contextChipsBar = findEl("context-chips-bar");
    const activeEditorPill = findEl("active-editor-pill");
    const activeEditorPillLabel = findEl("active-editor-pill-label");
    const attachBtn = findEl("attach-btn");

    // Triggers & popovers
    const modelOptimizerTrigger = findEl("model-optimizer-trigger");
    const modelOptimizerLabel = findEl("model-optimizer-label");
    const modelOptimizerPopover = findEl("model-optimizer-popover");
    const modelGeneratingBadge = findEl("model-generating-badge");

    const modePolicyTrigger = findEl("mode-policy-trigger");
    const modePolicyLabel = findEl("mode-policy-label");
    const modePolicyPopover = findEl("mode-policy-popover");

    // Batched Diff Review Panel elements
    const diffReviewPanel = findEl("diff-review-panel");
    const diffFileCount = findEl("diff-file-count");
    const diffLineStats = findEl("diff-line-stats");
    const diffFileList = findEl("diff-file-list");
    const btnRejectAll = findEl("btn-reject-all");
    const btnAcceptAll = findEl("btn-accept-all");

    function renderDiffReviewPanel(summary) {
      if (!diffReviewPanel || !summary) return;
      const count = typeof summary.modifiedCount === "number"
        ? summary.modifiedCount
        : (Array.isArray(summary.files) ? summary.files.length : 0);
      if (count <= 0) {
        hideDiffReviewPanel();
        return;
      }
      if (diffFileCount) {
        diffFileCount.textContent = count === 1 ? "1 file changed" : count + " files changed";
      }
      if (diffLineStats) {
        const adds = typeof summary.totalAdditions === "number" ? summary.totalAdditions : 0;
        const dels = typeof summary.totalDeletions === "number" ? summary.totalDeletions : 0;
        if ("innerHTML" in diffLineStats) {
          diffLineStats.innerHTML =
            '<span class="diff-stat-add">+' + adds + '</span>' +
            '<span class="diff-stat-del">-' + dels + '</span>';
        } else {
          diffLineStats.textContent = "+" + adds + " -" + dels;
        }
      }
      if (diffFileList) {
        if (typeof diffFileList.replaceChildren === "function") {
          diffFileList.replaceChildren();
        } else {
          diffFileList.innerHTML = "";
        }
        const details = Array.isArray(summary.details) && summary.details.length > 0
          ? summary.details
          : (Array.isArray(summary.files) ? summary.files.map(function(fp) {
              const parts = String(fp).split(/[\\\\/]/);
              return { filePath: fp, name: parts[parts.length - 1] || fp, status: "modified", additions: 0, deletions: 0 };
            }) : []);
        details.forEach(function(item) {
          const row = document.createElement("button");
          row.type = "button";
          row.className = "diff-file-row";
          row.title = "Open diff for " + item.filePath;

          const left = document.createElement("span");
          left.className = "diff-file-name";
          const badge = document.createElement("span");
          badge.className = "diff-file-badge " + (item.status === "added" ? "added" : "modified");
          badge.textContent = item.status === "added" ? "A" : "M";
          const nameTxt = document.createElement("span");
          nameTxt.textContent = item.name || item.filePath;
          left.append(badge, nameTxt);

          const right = document.createElement("span");
          right.className = "diff-line-stats";
          if ("innerHTML" in right) {
            right.innerHTML =
              '<span class="diff-stat-add">+' + (item.additions || 0) + '</span>' +
              '<span class="diff-stat-del">-' + (item.deletions || 0) + '</span>';
          } else {
            right.textContent = "+" + (item.additions || 0) + " -" + (item.deletions || 0);
          }

          row.append(left, right);
          row.addEventListener("click", function() {
            vscode.postMessage({ type: "openStagedDiff", path: item.filePath });
          });
          diffFileList.appendChild(row);
        });
      }
      if (diffReviewPanel.classList) {
        diffReviewPanel.classList.remove("hidden");
      }
    }

    function hideDiffReviewPanel() {
      if (!diffReviewPanel) return;
      if (diffReviewPanel.classList) {
        diffReviewPanel.classList.add("hidden");
      }
      if (diffFileList) {
        if (typeof diffFileList.replaceChildren === "function") {
          diffFileList.replaceChildren();
        } else {
          diffFileList.innerHTML = "";
        }
      }
    }

    if (btnRejectAll) {
      btnRejectAll.addEventListener("click", function() {
        vscode.postMessage({ type: "REJECT_ALL" });
      });
    }

    if (btnAcceptAll) {
      btnAcceptAll.addEventListener("click", function() {
        vscode.postMessage({ type: "ACCEPT_ALL" });
      });
    }

    if (diagnosticResetBtn) {
      diagnosticResetBtn.addEventListener("click", function() {
        diagnosticResetBtn.disabled = true;
        diagnosticResetBtn.textContent = "Resetting...";
        vscode.postMessage({ type: "resetState" });
      });
    }

    if (targetPathValue) {
      targetPathValue.addEventListener("click", function() {
        vscode.postMessage({ type: "openTargetFolder" });
      });
    }

    function applyDerivedOrchestratorState(derived) {
      if (!derived || typeof derived !== "object") return;
      latestOrchestratorState = derived;
      if (status) {
        status.textContent = derived.footerText || "Ready.";
        if (status.classList && status.classList.toggle) {
          status.classList.toggle("status-error", derived.statusBarBg === "error");
          status.classList.toggle("status-warning", derived.statusBarBg === "warning");
        }
      }
      if (!diagnosticBanner) return;
      const banner = derived.banner;
      if (banner && banner.reason) {
        if (diagnosticBanner.classList) {
          diagnosticBanner.classList.add("open");
          if (diagnosticBanner.classList.toggle) {
            diagnosticBanner.classList.toggle("error", banner.severity === "error");
            diagnosticBanner.classList.toggle("warning", banner.severity !== "error");
          }
        }
        if (diagnosticBannerTitle) diagnosticBannerTitle.textContent = banner.title || "Orchestrator Notice";
        if (diagnosticBannerReason) diagnosticBannerReason.textContent = banner.reason;
        if (diagnosticBannerMeta) {
          const parts = [];
          if (banner.runId) parts.push("Run: " + banner.runId);
          if (banner.detail) parts.push(banner.detail);
          if (banner.timestamp) parts.push(banner.timestamp);
          diagnosticBannerMeta.textContent = parts.join(" • ");
        }
        if (diagnosticResetBtn) {
          diagnosticResetBtn.disabled = false;
          diagnosticResetBtn.textContent = "Reset State";
          diagnosticResetBtn.style.display = banner.canReset === false ? "none" : "inline-block";
        }
      } else if (diagnosticBanner.classList) {
        diagnosticBanner.classList.remove("open");
        diagnosticBanner.classList.remove("error");
        diagnosticBanner.classList.remove("warning");
      }
    }

    function applyWorkspaceInfo(info) {
      if (!info || !targetPathValue) return;
      const targetPath = info.targetPath || "";
      targetPathValue.textContent = targetPath || "No workspace open";
      targetPathValue.title = targetPath ? "Save root: " + targetPath + " (click to reveal)" : "No workspace folder open";
      if (targetSourceTag) {
        if (info.source === "dynamic_target") {
          targetSourceTag.textContent = "Dynamic Target";
          targetSourceTag.style.display = "inline-block";
        } else if (info.source === "active_file") {
          targetSourceTag.textContent = "Active File Dir";
          targetSourceTag.style.display = "inline-block";
        } else if (info.source === "configured_default") {
          targetSourceTag.textContent = "Default";
          targetSourceTag.style.display = "inline-block";
        } else {
          targetSourceTag.style.display = "none";
        }
      }
    }

    function setGeneratingState(isGenerating) {
      isCurrentlyGenerating = Boolean(isGenerating);
      if (modelGeneratingBadge) {
        modelGeneratingBadge.style.display = isCurrentlyGenerating ? "inline-flex" : "none";
      }
      if (stopBtn) {
        stopBtn.style.display = isCurrentlyGenerating ? "flex" : "none";
      }
      if (send) {
        send.disabled = isCurrentlyGenerating;
        send.style.display = isCurrentlyGenerating ? "none" : "flex";
        send.textContent = "↑";
      }
      if (newChatBtn) {
        newChatBtn.disabled = isCurrentlyGenerating;
      }
      if (messages && typeof messages.querySelectorAll === "function") {
        messages.querySelectorAll(".follow-up-chip").forEach(function(chip) {
          chip.disabled = isCurrentlyGenerating;
        });
      }
      if (!isCurrentlyGenerating && messages && typeof messages.querySelectorAll === "function") {
        messages.querySelectorAll(".stream-generating-badge").forEach(function(badge) {
          if (badge && badge.parentNode) {
            badge.parentNode.removeChild(badge);
          }
        });
      }
    }

    function closeAllPopovers() {
      if (modelOptimizerPopover && modelOptimizerPopover.classList) modelOptimizerPopover.classList.remove("open");
      if (modePolicyPopover && modePolicyPopover.classList) modePolicyPopover.classList.remove("open");
      if (autocompletePopup && autocompletePopup.classList) autocompletePopup.classList.remove("open");
    }

    if (modelOptimizerTrigger) {
      modelOptimizerTrigger.addEventListener("click", function(e) {
        if (e && e.stopPropagation) e.stopPropagation();
        const isOpen = modelOptimizerPopover && modelOptimizerPopover.classList && modelOptimizerPopover.classList.contains("open");
        closeAllPopovers();
        if (!isOpen && modelOptimizerPopover && modelOptimizerPopover.classList) modelOptimizerPopover.classList.add("open");
      });
    }

    if (modePolicyTrigger) {
      modePolicyTrigger.addEventListener("click", function(e) {
        if (e && e.stopPropagation) e.stopPropagation();
        const isOpen = modePolicyPopover && modePolicyPopover.classList && modePolicyPopover.classList.contains("open");
        closeAllPopovers();
        if (!isOpen && modePolicyPopover && modePolicyPopover.classList) modePolicyPopover.classList.add("open");
      });
    }

    function syncDerivedModeFlags() {
      if (workflow === "ask") {
        chatMode = "ask";
        executionMode = "interactive";
      } else if (workflow === "plan") {
        chatMode = "agent";
        executionMode = "plan";
      } else {
        chatMode = "agent";
        executionMode = "interactive";
      }
      autoApproveEnabled = executionPolicy === "auto_approve_safe";
      permissions = autoApproveEnabled ? "safe_auto" : "manual";
    }

    function updateAutoApproveDisplay(enabled) {
      autoApproveEnabled = Boolean(enabled);
      executionPolicy = autoApproveEnabled ? "auto_approve_safe" : "ask_before_edits";
      permissions = autoApproveEnabled ? "safe_auto" : "manual";
      updateUiStateDisplays();
    }

    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("click", function() {
        closeAllPopovers();
      });
    }

    if (modelOptimizerPopover) {
      modelOptimizerPopover.addEventListener("click", function(e) {
        if (e && e.stopPropagation) e.stopPropagation();
        const item = e && e.target && e.target.closest ? e.target.closest(".popover-item") : null;
        if (item && item.dataset) {
          if (item.dataset.tier) {
            optimizeTier = item.dataset.tier;
          } else if (item.dataset.agent !== undefined) {
            preferredAgent = item.dataset.agent;
          }
          updateUiStateDisplays();
          closeAllPopovers();
        }
      });
    }

    if (modePolicyPopover) {
      modePolicyPopover.addEventListener("click", function(e) {
        if (e && e.stopPropagation) e.stopPropagation();
        const wfItem = e && e.target && e.target.closest ? e.target.closest("[data-workflow]") : null;
        if (wfItem && wfItem.dataset && wfItem.dataset.workflow) {
          workflow = wfItem.dataset.workflow;
          syncDerivedModeFlags();
          updateUiStateDisplays();
          closeAllPopovers();
          return;
        }
        const polItem = e && e.target && e.target.closest ? e.target.closest("[data-policy]") : null;
        if (polItem && polItem.dataset && polItem.dataset.policy) {
          executionPolicy = polItem.dataset.policy;
          syncDerivedModeFlags();
          updateUiStateDisplays();
          vscode.postMessage({ type: "setAutoApprove", value: autoApproveEnabled });
          closeAllPopovers();
        }
      });
    }

    function formatCompactNumber(num) {
      const n = Number(num) || 0;
      if (n >= 1000000) return (n / 1000000).toFixed(1).replace(/\\.0$/, "") + "M";
      if (n >= 1000) return (n / 1000).toFixed(1).replace(/\\.0$/, "") + "k";
      return String(Math.round(n));
    }

    function updateTelemetryBar(modelInfo, tokenTotals) {
      if (modelInfo !== undefined && modelInfo !== null) {
        currentActiveModel = modelInfo;
      } else if (modelInfo === null && tokenTotals && (tokenTotals.totalTokens === 0 && !tokenTotals.promptTokens && !tokenTotals.completionTokens)) {
        // Explicit reset via restore when no activeModel is passed
        currentActiveModel = null;
      }
      if (tokenTotals && typeof tokenTotals === "object") {
        currentTokenTotals = {
          promptTokens: Number(tokenTotals.promptTokens || 0) || 0,
          completionTokens: Number(tokenTotals.completionTokens || 0) || 0,
          totalTokens: Number(tokenTotals.totalTokens || 0) || 0,
        };
      }
      if (telemetryModelPill) {
        if (currentActiveModel && (currentActiveModel.provider || currentActiveModel.model)) {
          const prov = currentActiveModel.provider ? String(currentActiveModel.provider) : "";
          const mod = currentActiveModel.model ? String(currentActiveModel.model) : "";
          const display = prov && mod ? (prov + " / " + mod) : (mod || prov || currentActiveModel.label || "Auto");
          telemetryModelPill.textContent = "Model: " + display;
          telemetryModelPill.title = currentActiveModel.label ? (currentActiveModel.label + " (" + display + ")") : display;
        } else {
          telemetryModelPill.textContent = "Model: Auto";
          telemetryModelPill.title = "Active model (auto routing)";
        }
      }
      if (telemetryTokensPill) {
        const total = currentTokenTotals.totalTokens || (currentTokenTotals.promptTokens + currentTokenTotals.completionTokens);
        if (total > 0) {
          const p = currentTokenTotals.promptTokens;
          const c = currentTokenTotals.completionTokens;
          if (p > 0 || c > 0) {
            telemetryTokensPill.textContent = "Tokens: " + formatCompactNumber(total) + " (" + formatCompactNumber(p) + " in / " + formatCompactNumber(c) + " out)";
          } else {
            telemetryTokensPill.textContent = "Tokens: " + formatCompactNumber(total);
          }
          telemetryTokensPill.title = "Total: " + total + " (prompt: " + p + ", completion: " + c + ")";
        } else {
          telemetryTokensPill.textContent = "Tokens: 0";
          telemetryTokensPill.title = "Session token usage";
        }
      }
    }

    function renderInlineNotice(kind, headline, detail, providerKey) {
      if (!messages) return;
      const key = String(providerKey || "").toLowerCase();
      // Upgrade an immediately preceding error notice for the same provider into one combined failover notice
      if (kind === "failover" && key) {
        const prev = currentStreamingArticle && messages.children
          ? (messages.children.length >= 2 ? messages.children[messages.children.length - 2] : null)
          : messages.lastElementChild;
        if (
          prev
          && prev.classList
          && prev.classList.contains("inline-notice-error")
          && prev.dataset
          && prev.dataset.providerKey === key
        ) {
          prev.classList.remove("inline-notice-error");
          prev.classList.add("inline-notice-failover");
          if (typeof prev.replaceChildren === "function") {
            prev.replaceChildren();
          } else {
            prev.innerHTML = "";
          }
          const h = document.createElement("div");
          h.className = "inline-notice-headline";
          h.textContent = "⚡ " + headline;
          prev.appendChild(h);
          if (detail) {
            const d = document.createElement("div");
            d.className = "inline-notice-detail";
            d.textContent = detail;
            prev.appendChild(d);
          }
          messages.scrollTop = messages.scrollHeight;
          return;
        }
      }
      const box = document.createElement("div");
      box.className = "inline-notice " + (kind === "failover" ? "inline-notice-failover" : "inline-notice-error");
      if (box.dataset) {
        box.dataset.providerKey = key;
      }
      const h = document.createElement("div");
      h.className = "inline-notice-headline";
      h.textContent = (kind === "failover" ? "⚡ " : "⚠ ") + headline;
      box.appendChild(h);
      if (detail) {
        const d = document.createElement("div");
        d.className = "inline-notice-detail";
        d.textContent = detail;
        box.appendChild(d);
      }
      if (currentStreamingArticle && typeof messages.insertBefore === "function") {
        messages.insertBefore(box, currentStreamingArticle);
      } else {
        messages.appendChild(box);
      }
      messages.scrollTop = messages.scrollHeight;
    }

    function renderAvailableModels(models) {
      availableModels = Array.isArray(models) ? models.filter(function(m) { return m && m.id; }) : [];
      if (preferredAgent && !availableModels.some(function(m) { return m.id === preferredAgent; })) {
        preferredAgent = "";
      }
      if (!preferredAgentList) {
        updateUiStateDisplays();
        return;
      }
      preferredAgentList.innerHTML = "";
      const autoItem = document.createElement("div");
      autoItem.className = "popover-item" + (preferredAgent === "" ? " active" : "");
      if (autoItem.dataset) autoItem.dataset.agent = "";
      const autoTitle = document.createElement("div");
      autoTitle.className = "popover-item-title";
      const autoSpan = document.createElement("span");
      autoSpan.textContent = "Auto (Dynamic Routing)";
      autoTitle.appendChild(autoSpan);
      autoItem.appendChild(autoTitle);
      preferredAgentList.appendChild(autoItem);

      availableModels.forEach(function(m) {
        const item = document.createElement("div");
        item.className = "popover-item" + (preferredAgent === m.id ? " active" : "");
        if (item.dataset) item.dataset.agent = m.id;
        const title = document.createElement("div");
        title.className = "popover-item-title";
        const span = document.createElement("span");
        span.textContent = m.label || m.id;
        title.appendChild(span);
        item.appendChild(title);
        if (m.provider || m.model) {
          const desc = document.createElement("div");
          desc.className = "popover-item-desc";
          desc.textContent = (m.provider && m.model) ? (m.provider + " / " + m.model) : (m.model || m.provider);
          item.appendChild(desc);
        }
        preferredAgentList.appendChild(item);
      });
      updateUiStateDisplays();
    }

    function renderActiveEditorPill() {
      if (!activeEditorPill || !activeEditorPillLabel) return;
      if (!activeEditorData) {
        activeEditorPill.style.display = "none";
        return;
      }
      const rangeStr = activeEditorData.selection ? ":" + activeEditorData.selection : "";
      activeEditorPill.style.display = "inline-flex";
      if (activeEditorEnabled) {
        activeEditorPillLabel.textContent = "✓ Active file: " + activeEditorData.name + rangeStr;
        if (activeEditorPill.classList && activeEditorPill.classList.toggle) {
          activeEditorPill.classList.add("active-pill");
          activeEditorPill.classList.remove("disabled");
        }
        if (typeof activeEditorPill.setAttribute === "function") {
          activeEditorPill.setAttribute("aria-pressed", "true");
        }
      } else {
        activeEditorPillLabel.textContent = "+ Include active file: " + activeEditorData.name + rangeStr;
        if (activeEditorPill.classList && activeEditorPill.classList.toggle) {
          activeEditorPill.classList.remove("active-pill");
          activeEditorPill.classList.add("disabled");
        }
        if (typeof activeEditorPill.setAttribute === "function") {
          activeEditorPill.setAttribute("aria-pressed", "false");
        }
      }
    }

    function updateUiStateDisplays() {
      syncDerivedModeFlags();
      if (modelOptimizerLabel) {
        const tierName = optimizeTier.charAt(0).toUpperCase() + optimizeTier.slice(1);
        let agentName = "Auto";
        if (preferredAgent) {
          const matched = availableModels.find(function(m) { return m.id === preferredAgent; });
          agentName = matched ? (matched.label || matched.id) : preferredAgent.replace(/^cline-ollama-/, "Ollama ");
        }
        modelOptimizerLabel.textContent = agentName + " | " + tierName;
      }
      if (modePolicyLabel) {
        const wfLabel = workflow === "plan" ? "Plan" : (workflow === "ask" ? "Ask" : "Agent");
        const polLabel = executionPolicy === "auto_approve_safe" ? "Auto-Approve Safe" : "Ask Before Edits";
        modePolicyLabel.textContent = wfLabel + " • " + polLabel;
      }

      if (modelOptimizerPopover && modelOptimizerPopover.querySelectorAll) {
        modelOptimizerPopover.querySelectorAll("[data-tier]").forEach(function(item) {
          if (item.classList && item.classList.toggle) item.classList.toggle("active", item.dataset.tier === optimizeTier);
        });
        modelOptimizerPopover.querySelectorAll("[data-agent]").forEach(function(item) {
          if (item.classList && item.classList.toggle) item.classList.toggle("active", item.dataset.agent === preferredAgent);
        });
      }
      if (modePolicyPopover && modePolicyPopover.querySelectorAll) {
        modePolicyPopover.querySelectorAll("[data-workflow]").forEach(function(item) {
          if (item.classList && item.classList.toggle) item.classList.toggle("active", item.dataset.workflow === workflow);
        });
        modePolicyPopover.querySelectorAll("[data-policy]").forEach(function(item) {
          if (item.classList && item.classList.toggle) item.classList.toggle("active", item.dataset.policy === executionPolicy);
        });
      }
    }

    // Sessions Drawer Handlers
    if (historyBtn) {
      historyBtn.addEventListener("click", function(e) {
        e.stopPropagation();
        if (sessionsDrawer) {
          sessionsDrawer.classList.toggle("open");
          if (sessionsDrawer.classList.contains("open")) {
            vscode.postMessage({ type: "getSessions" });
            if (sessionSearch) sessionSearch.focus();
          }
        }
      });
    }

    if (newChatBtn) {
      newChatBtn.addEventListener("click", function() {
        if (!isCurrentlyGenerating) {
          vscode.postMessage({ type: "newSession" });
        }
      });
    }

    if (settingsBtn) {
      settingsBtn.addEventListener("click", function() {
        vscode.postMessage({ type: "openSettings" });
      });
    }

    if (exportMdBtn) {
      exportMdBtn.addEventListener("click", function() {
        vscode.postMessage({ type: "exportMarkdown" });
      });
    }

    if (sessionSearch) {
      sessionSearch.addEventListener("input", function() {
        renderSessionsList(sessionSearch.value.trim().toLowerCase());
      });
    }

    function renderSessionsList(filter) {
      if (!sessionsList) return;
      sessionsList.innerHTML = "";
      const filtered = (savedSessions || []).filter(function(s) {
        return !filter || (s.title && s.title.toLowerCase().includes(filter));
      });
      if (filtered.length === 0) {
        sessionsList.innerHTML = '<div class="sessions-empty">No matching sessions.</div>';
        return;
      }
      for (const s of filtered) {
        const item = document.createElement("div");
        item.className = "session-item" + (s.id === activeSessionId ? " active" : "");
        const titleSpan = document.createElement("span");
        titleSpan.className = "session-title";
        titleSpan.textContent = s.title || "Untitled Session";
        titleSpan.addEventListener("click", function() {
          vscode.postMessage({ type: "switchSession", sessionId: s.id });
          if (sessionsDrawer) sessionsDrawer.classList.remove("open");
        });

        const actions = document.createElement("div");
        actions.className = "session-actions";

        const renameBtn = document.createElement("button");
        renameBtn.type = "button";
        renameBtn.className = "session-action-btn";
        renameBtn.textContent = "✏️";
        renameBtn.title = "Rename session";
        renameBtn.addEventListener("click", function(e) {
          e.stopPropagation();
          vscode.postMessage({ type: "requestRenameSession", sessionId: s.id, currentTitle: s.title || "" });
        });

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "session-action-btn";
        delBtn.textContent = "🗑️";
        delBtn.title = "Delete session";
        delBtn.addEventListener("click", function(e) {
          e.stopPropagation();
          vscode.postMessage({ type: "deleteSession", sessionId: s.id });
        });

        actions.append(renameBtn, delBtn);
        item.append(titleSpan, actions);
        sessionsList.appendChild(item);
      }
    }

    // Clipboard image pasting
    if (prompt) {
      prompt.addEventListener("paste", function(e) {
        const clipboardData = e.clipboardData || (window && window.clipboardData);
        if (!clipboardData || !clipboardData.items) return;
        for (let i = 0; i < clipboardData.items.length; i++) {
          const item = clipboardData.items[i];
          if (item.type && item.type.indexOf("image") !== -1) {
            const file = item.getAsFile();
            if (!file) continue;
            const reader = new FileReader();
            reader.onload = function(evt) {
              const base64Data = evt.target && evt.target.result;
              attachedFiles.push({
                name: "Pasted Image " + (attachedFiles.length + 1),
                relativePath: "clipboard:image",
                fsPath: "clipboard:image",
                type: "image",
                data: base64Data,
              });
              updateAttachedPills();
            };
            reader.readAsDataURL(file);
          }
        }
      });
    }

    // Slash commands & mentions autocomplete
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

    if (prompt) {
      prompt.addEventListener("input", function() {
        const val = prompt.value;
        const lastSlash = val.lastIndexOf("/");
        const lastAt = val.lastIndexOf("@");
        const activeIdx = Math.max(lastSlash, lastAt);
        if (activeIdx !== -1 && (activeIdx === 0 || /\\s/.test(val[activeIdx - 1]))) {
          const query = val.slice(activeIdx).toLowerCase();
          const matches = COMMAND_ITEMS.filter(function(item) {
            return item.tag.toLowerCase().startsWith(query);
          });
          if (matches.length > 0) {
            renderAutocomplete(matches, activeIdx);
            return;
          }
        }
        if (autocompletePopup) autocompletePopup.classList.remove("open");
      });
    }

    function renderAutocomplete(items, replaceStart) {
      if (!autocompletePopup) return;
      autocompletePopup.innerHTML = "";
      for (let i = 0; i < items.length; i++) {
        const item = items[i];
        const row = document.createElement("div");
        row.className = "autocomplete-item" + (i === 0 ? " selected" : "");
        row.innerHTML = '<span class="autocomplete-tag">' + item.tag + '</span><span class="autocomplete-desc">' + item.desc + '</span>';
        row.addEventListener("click", function() {
          const before = prompt.value.slice(0, replaceStart);
          prompt.value = before + item.tag + " ";
          autocompletePopup.classList.remove("open");
          prompt.focus();
        });
        autocompletePopup.appendChild(row);
      }
      autocompletePopup.classList.add("open");
    }

    // Active editor pill toggle (explicit opt-in)
    if (activeEditorPill) {
      activeEditorPill.addEventListener("click", function() {
        activeEditorEnabled = !activeEditorEnabled;
        renderActiveEditorPill();
      });
    }

    if (attachBtn) {
      attachBtn.addEventListener("click", function() {
        vscode.postMessage({ type: "pickFiles" });
      });
    }

    function updateAttachedPills() {
      if (!contextChipsBar) return;
      contextChipsBar.querySelectorAll(".user-attached-pill").forEach(function(p) { if (typeof p.remove === "function") { p.remove(); } else if (p.parentNode) { p.parentNode.removeChild(p); } });
      attachedFiles.forEach(function(f, idx) {
        const pill = document.createElement("span");
        pill.className = "context-pill user-attached-pill";
        const icon = f.type === "image" ? "🖼️ " : "📎 ";
        pill.textContent = icon + f.name;

        const removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "pill-remove";
        removeBtn.textContent = "✕";
        removeBtn.addEventListener("click", function(e) {
          e.stopPropagation();
          attachedFiles.splice(idx, 1);
          updateAttachedPills();
        });
        pill.appendChild(removeBtn);
        contextChipsBar.appendChild(pill);
      });
    }

    function escapeHtml(str) {
      if (typeof str !== "string") return "";
      return str
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function renderMarkdown(raw) {
      if (!raw) return "";
      let text = raw;

      const codeBlocks = [];
      const codeBlockRegex = new RegExp("\\x60\\x60\\x60([\\\\w-]*)\\r?\\n([\\\\s\\\\S]*?)\\r?\\n\\x60\\x60\\x60", "g");
      text = text.replace(codeBlockRegex, function(_, lang, code) {
        codeBlocks.push({ lang: lang || "plaintext", code: code });
        return "___CODE_BLOCK_" + (codeBlocks.length - 1) + "___";
      });

      const inlineCodes = [];
      const inlineCodeRegex = new RegExp("\\x60([^\\x60\\r\\n]+)\\x60", "g");
      text = text.replace(inlineCodeRegex, function(_, code) {
        inlineCodes.push(code);
        return "___INLINE_CODE_" + (inlineCodes.length - 1) + "___";
      });

      text = escapeHtml(text);

      text = text.replace(/^###[ \\t]+(.*)$/gm, "<h3>$1</h3>");
      text = text.replace(/^##[ \\t]+(.*)$/gm, "<h2>$1</h2>");
      text = text.replace(/^#[ \\t]+(.*)$/gm, "<h1>$1</h1>");

      text = text.replace(/\\*\\*\\*([^*]+)\\*\\*\\*/g, "<strong><em>$1</em></strong>");
      text = text.replace(/\\*\\*([^*]+)\\*\\*/g, "<strong>$1</strong>");
      text = text.replace(/\\*([^*]+)\\*/g, "<em>$1</em>");

      text = text.replace(/^(?:[ \\t]*[-*])[ \\t]+(.*)$/gm, "<li>$1</li>");
      text = text.replace(/(<li>.*<\\/li>(\\r?\\n)?)+/g, function(match) { return "<ul>" + match + "</ul>"; });

      text = text.replace(/^(?:[ \\t]*\\d+\\.)[ \\t]+(.*)$/gm, "<oli>$1</oli>");
      text = text.replace(/(<oli>.*<\\/oli>(\\r?\\n)?)+/g, function(match) {
        return "<ol>" + match.replace(/<\\/?oli>/g, function(m) { return m === "<oli>" ? "<li>" : "</li>"; }) + "</ol>";
      });

      const paragraphs = text.split(/\\r?\\n\\r?\\n+/);
      text = paragraphs.map(function(p) {
        const trimmed = p.trim();
        if (!trimmed) return "";
        if (
          trimmed.startsWith("<h1>") ||
          trimmed.startsWith("<h2>") ||
          trimmed.startsWith("<h3>") ||
          trimmed.startsWith("<h4>") ||
          trimmed.startsWith("<ul>") ||
          trimmed.startsWith("<ol>") ||
          trimmed.startsWith("<blockquote>") ||
          trimmed.startsWith("___CODE_BLOCK_")
        ) {
          return trimmed;
        }
        return "<p>" + trimmed.replace(/\\r?\\n/g, "<br>") + "</p>";
      }).join("\\n");

      text = text.replace(/___INLINE_CODE_(\\d+)___/g, function(_, id) {
        const code = inlineCodes[Number(id)] || "";
        return '<code class="inline-code">' + escapeHtml(code) + "</code>";
      });

      text = text.replace(/___CODE_BLOCK_(\\d+)___/g, function(_, id) {
        const block = codeBlocks[Number(id)];
        if (!block) return "";
        const lang = escapeHtml(block.lang);
        const code = escapeHtml(block.code);
        return (
          '<div class="code-container" data-code="' + escapeHtml(block.code) + '" data-lang="' + lang + '">' +
            '<div class="code-header">' +
              '<span class="code-lang">' + lang + '</span>' +
              '<div class="code-actions">' +
                '<button type="button" class="code-action-btn copy-code-btn" title="Copy code">Copy</button>' +
                '<button type="button" class="code-action-btn insert-cursor-btn" title="Insert at cursor">Insert</button>' +
                '<button type="button" class="code-action-btn apply-file-btn" title="Apply to file">Apply</button>' +
                '<button type="button" class="code-action-btn run-terminal-btn" title="Run in terminal">Run</button>' +
              '</div>' +
            '</div>' +
            '<pre><code>' + code + '</code></pre>' +
          '</div>'
        );
      });

      return text;
    }

    function setupCodeActions(container) {
      if (!container || !container.querySelectorAll) return;

      container.querySelectorAll(".copy-code-btn").forEach(function(btn) {
        if (btn.dataset && btn.dataset.hasListener) return;
        btn.dataset.hasListener = "true";
        btn.addEventListener("click", function() {
          const code = btn.closest(".code-container")?.dataset.code || "";
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(code).then(function() {
              const old = btn.textContent;
              btn.textContent = "✓ Copied";
              setTimeout(function() { btn.textContent = old; }, 2000);
            }).catch(function() {});
          }
        });
      });

      container.querySelectorAll(".insert-cursor-btn").forEach(function(btn) {
        if (btn.dataset && btn.dataset.hasListener) return;
        btn.dataset.hasListener = "true";
        btn.addEventListener("click", function() {
          const code = btn.closest(".code-container")?.dataset.code || "";
          vscode.postMessage({ type: "insertAtCursor", code: code });
        });
      });

      container.querySelectorAll(".apply-file-btn").forEach(function(btn) {
        if (btn.dataset && btn.dataset.hasListener) return;
        btn.dataset.hasListener = "true";
        btn.addEventListener("click", function() {
          const containerEl = btn.closest(".code-container");
          const code = containerEl?.dataset.code || "";
          const lang = containerEl?.dataset.lang || "";
          vscode.postMessage({ type: "applyToFile", code: code, language: lang });
        });
      });

      container.querySelectorAll(".run-terminal-btn").forEach(function(btn) {
        if (btn.dataset && btn.dataset.hasListener) return;
        btn.dataset.hasListener = "true";
        btn.addEventListener("click", function() {
          const code = btn.closest(".code-container")?.dataset.code || "";
          vscode.postMessage({ type: "runInTerminal", command: code });
        });
      });
    }

    function changedPathKey(p) {
      const bs = String.fromCharCode(92);
      const unified = String(p || "").trim().split(bs).join("/");
      let flat = unified;
      while (flat.indexOf("//") >= 0) {
        flat = flat.split("//").join("/");
      }
      return flat.toLowerCase();
    }

    function dedupeChangedFiles(files) {
      const out = [];
      const seen = new Map();
      (Array.isArray(files) ? files : []).forEach(function(file) {
        if (!file || typeof file.path !== "string" || !file.path.trim()) return;
        const key = changedPathKey(file.path);
        const entry = {
          path: file.path,
          status: file.status || "modified",
          additions: typeof file.additions === "number" ? file.additions : undefined,
          deletions: typeof file.deletions === "number" ? file.deletions : undefined,
          outsideWorkspace: Boolean(file.outsideWorkspace),
          displayPath: typeof file.displayPath === "string" ? file.displayPath : file.path,
        };
        const idx = seen.get(key);
        if (idx !== undefined) {
          const prev = out[idx];
          out[idx] = {
            path: entry.path,
            status: entry.status,
            additions: entry.additions !== undefined ? entry.additions : prev.additions,
            deletions: entry.deletions !== undefined ? entry.deletions : prev.deletions,
            outsideWorkspace: entry.outsideWorkspace || prev.outsideWorkspace,
            displayPath: entry.displayPath || prev.displayPath,
          };
          return;
        }
        seen.set(key, out.length);
        out.push(entry);
      });
      return out;
    }

    /* __ORCHESTRATOR_PROSE_DEDUP_START__ */
    function collapseDuplicateProseLines(text) {
      if (!text) return text || "";
      const lines = String(text).split(/\\r?\\n/);
      const out = [];
      const fenceRe = new RegExp("^\\\\s*([" + String.fromCharCode(96) + "~]{3,})");
      let inFence = false;
      let fenceMarker = "";
      for (const line of lines) {
        const fence = line.match(fenceRe);
        if (fence) {
          const marker = fence[1].charAt(0);
          if (!inFence) {
            inFence = true;
            fenceMarker = marker;
          } else if (marker === fenceMarker) {
            inFence = false;
            fenceMarker = "";
          }
          out.push(line);
          continue;
        }
        if (!inFence && !/^(?:\\s{4,}|\\t)/.test(line)) {
          const trimmed = line.trim();
          if (trimmed) {
            let lastIdx = out.length - 1;
            while (lastIdx >= 0 && !out[lastIdx].trim()) {
              lastIdx -= 1;
            }
            if (lastIdx >= 0 && out[lastIdx].trim() === trimmed) {
              continue;
            }
          }
        }
        out.push(line);
      }
      return out.join("\\n");
    }
    /* __ORCHESTRATOR_PROSE_DEDUP_END__ */

    function shouldSkipStreamChunk(streamedText, chunk) {
      if (!streamedText || !chunk) return false;
      const chunkTrim = chunk.trim();
      if (chunkTrim.length < 2) return false;
      const tail = streamedText.replace(/\\s+$/, "");
      if (tail.length < chunkTrim.length || !tail.endsWith(chunkTrim)) return false;
      const start = tail.length - chunkTrim.length;
      if (start > 0 && !/\\s/.test(tail.charAt(start - 1))) return false;
      return true;
    }

    // At most ONE Files Changed summary card & Activity Timeline per assistant turn.
    const changedFilesBoxByContainer = new WeakMap();
    const activityTimelineByContainer = new WeakMap();

    function activityIconForKind(kind) {
      if (kind === "thinking") return "🧠";
      if (kind === "read") return "📖";
      if (kind === "create") return "✨";
      if (kind === "edit") return "✏️";
      if (kind === "delete") return "🗑️";
      if (kind === "run") return "▶️";
      if (kind === "info") return "📍";
      return "⚙️";
    }

    function renderActivityTimeline(container, steps, isLive) {
      if (!container || !Array.isArray(steps) || !steps.length) return;
      let detailsEl = activityTimelineByContainer.get(container);
      if (detailsEl && !detailsEl.parentNode) {
        detailsEl = undefined;
      }
      const reuse = Boolean(detailsEl);
      if (detailsEl) {
        while (detailsEl.firstChild) detailsEl.removeChild(detailsEl.firstChild);
      } else {
        detailsEl = document.createElement("details");
        detailsEl.className = "activity-timeline";
        if (isLive) detailsEl.open = true;
        activityTimelineByContainer.set(container, detailsEl);
      }

      const summaryEl = document.createElement("summary");
      const activeStep = isLive ? steps[steps.length - 1] : null;
      summaryEl.textContent = activeStep && activeStep.status === "running"
        ? "Activity (" + steps.length + " steps) — " + activeStep.label
        : "Activity (" + steps.length + (steps.length === 1 ? " step)" : " steps)");
      detailsEl.appendChild(summaryEl);

      const listEl = document.createElement("div");
      listEl.className = "activity-steps-list";

      for (const step of steps) {
        const row = document.createElement("div");
        row.className = "activity-step-row";

        const main = document.createElement("div");
        main.className = "activity-step-main";

        const iconSpan = document.createElement("span");
        iconSpan.className = "activity-step-icon";
        iconSpan.textContent = activityIconForKind(step.kind);

        const labelSpan = document.createElement("span");
        labelSpan.className = "activity-step-label";
        labelSpan.textContent = step.label || step.command || step.path || step.kind;

        main.append(iconSpan, labelSpan);

        if (step.outsideWorkspace) {
          const outTag = document.createElement("span");
          outTag.className = "outside-workspace-tag";
          outTag.textContent = "Outside workspace";
          main.appendChild(outTag);
        }

        if (step.kind === "run" && typeof step.exitCode === "number") {
          const exitSpan = document.createElement("span");
          exitSpan.className = "activity-step-exit" + (step.exitCode !== 0 ? " nonzero" : "");
          exitSpan.textContent = "exit " + step.exitCode;
          main.appendChild(exitSpan);
        }

        row.appendChild(main);

        if (step.outputPreview) {
          const previewDetails = document.createElement("details");
          previewDetails.className = "activity-step-output";
          const previewSummary = document.createElement("summary");
          previewSummary.textContent = "Output preview";
          const pre = document.createElement("pre");
          pre.textContent = step.outputPreview;
          previewDetails.append(previewSummary, pre);
          row.appendChild(previewDetails);
        }

        listEl.appendChild(row);
      }

      detailsEl.appendChild(listEl);
      if (!isLive && reuse) {
        detailsEl.open = false;
      }
      if (!reuse) {
        const contentNode = container.querySelector ? container.querySelector(".content") : null;
        if (contentNode && typeof container.insertBefore === "function") {
          container.insertBefore(detailsEl, contentNode);
        } else {
          container.appendChild(detailsEl);
        }
      }
    }

    function normalizeStatusBadge(status) {
      const s = String(status || "modified").toLowerCase();
      if (s === "added" || s === "created" || s === "new") return "created";
      if (s === "deleted" || s === "removed") return "deleted";
      if (s === "missing" || s === "not_found") return "missing";
      return "modified";
    }

    function renderChangedFiles(container, files) {
      if (!files || !files.length || !container) return;
      const deduped = dedupeChangedFiles(files);
      if (!deduped.length) return;

      let box = changedFilesBoxByContainer.get(container);
      if (box && !box.parentNode) {
        box = undefined;
      }
      const reuseExistingBox = Boolean(box);
      if (box) {
        while (box.firstChild) box.removeChild(box.firstChild);
      } else {
        box = document.createElement("div");
        box.className = "changed-files-box";
        changedFilesBoxByContainer.set(container, box);
      }
      const boxEl = box;

      const title = document.createElement("div");
      title.className = "changed-files-title";
      title.textContent = "Files Changed (" + deduped.length + ")";
      boxEl.appendChild(title);

      for (const file of deduped) {
        const row = document.createElement("div");
        row.className = "file-chip-row";
        const info = document.createElement("div");
        info.className = "file-chip-info";

        const badgeKind = normalizeStatusBadge(file.status);
        const statusSpan = document.createElement("span");
        statusSpan.className = "file-chip-status " + badgeKind;
        statusSpan.textContent = badgeKind.toUpperCase();

        const nameSpan = document.createElement("span");
        nameSpan.className = "file-chip-name";
        nameSpan.textContent = file.outsideWorkspace ? file.path : (file.displayPath || file.path);
        nameSpan.title = "Open " + file.path;
        nameSpan.addEventListener("click", function() {
          vscode.postMessage({ type: "openFile", path: file.path });
        });

        info.append(statusSpan, nameSpan);

        if (file.outsideWorkspace) {
          const outTag = document.createElement("span");
          outTag.className = "outside-workspace-tag";
          outTag.textContent = "Outside workspace";
          info.appendChild(outTag);
        }

        if (typeof file.additions === "number" || typeof file.deletions === "number") {
          const statsSpan = document.createElement("span");
          statsSpan.className = "file-chip-stats";
          const addSpan = document.createElement("span");
          addSpan.className = "diff-stat-add";
          addSpan.textContent = "+" + (file.additions || 0);
          const delSpan = document.createElement("span");
          delSpan.className = "diff-stat-del";
          delSpan.textContent = "-" + (file.deletions || 0);
          statsSpan.append(addSpan, delSpan);
          info.appendChild(statsSpan);
        }

        const actions = document.createElement("div");
        actions.className = "file-chip-actions";

        const openBtn = document.createElement("button");
        openBtn.type = "button";
        openBtn.className = "file-chip-btn open-file-btn";
        openBtn.textContent = "Open File";
        openBtn.addEventListener("click", function() {
          vscode.postMessage({ type: "openFile", path: file.path });
        });

        const diffBtn = document.createElement("button");
        diffBtn.type = "button";
        diffBtn.className = "file-chip-btn open-diff-btn";
        diffBtn.textContent = "View Diff";
        diffBtn.addEventListener("click", function() {
          vscode.postMessage({ type: "openDiff", path: file.path });
        });

        const revealBtn = document.createElement("button");
        revealBtn.type = "button";
        revealBtn.className = "file-chip-btn reveal-file-btn";
        revealBtn.textContent = "Reveal in Explorer";
        revealBtn.addEventListener("click", function() {
          vscode.postMessage({ type: "revealInExplorer", path: file.path });
        });

        actions.append(openBtn, diffBtn, revealBtn);
        row.append(info, actions);
        boxEl.appendChild(row);
      }
      if (!reuseExistingBox) {
        container.appendChild(boxEl);
      }
    }

    function renderFollowUpSuggestions(container, lastText) {
      if (!container || !lastText) return;
      const lower = lastText.toLowerCase();
      const suggestions = [];
      if (lower.includes("test") || lower.includes("assert") || lower.includes("spec")) {
        suggestions.push("Run tests to verify changes");
      } else {
        suggestions.push("Run tests for these changes");
      }
      suggestions.push("Explain this implementation");
      suggestions.push("Review git diff and status");

      const chipsBox = document.createElement("div");
      chipsBox.className = "follow-up-chips-box";
      const label = document.createElement("div");
      label.className = "follow-up-label";
      label.textContent = "Suggestions:";
      chipsBox.appendChild(label);

      const chipsList = document.createElement("div");
      chipsList.className = "follow-up-chips";
      for (const s of suggestions.slice(0, 3)) {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "follow-up-chip";
        chip.textContent = s;
        chip.disabled = isCurrentlyGenerating;
        chip.addEventListener("click", function() {
          if (isCurrentlyGenerating) return;
          prompt.value = s;
          submit();
        });
        chipsList.appendChild(chip);
      }
      chipsBox.appendChild(chipsList);
      container.appendChild(chipsBox);
    }

    function renderPlanAction(container) {
      if (!container || executionMode !== "plan") return;
      const card = document.createElement("div");
      card.className = "plan-card";
      const text = document.createElement("div");
      text.className = "plan-card-text";
      text.textContent = "Step-by-step plan proposed. Ready to apply changes?";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-execute-plan";
      btn.textContent = "⚡ Execute Plan";
      btn.addEventListener("click", function() {
        btn.disabled = true;
        workflow = "agent";
        syncDerivedModeFlags();
        updateUiStateDisplays();
        prompt.value = "Proceed with executing the plan according to the outline above.";
        submit();
      });
      card.append(text, btn);
      container.appendChild(card);
    }

    let currentStreamingArticle = null;
    let currentStreamingContent = null;
    let currentStreamingText = "";
    let currentStreamingSteps = [];

    function handleStreamStart() {
      currentStreamingText = "";
      currentStreamingSteps = [];
      const article = document.createElement("article");
      article.className = "message assistant streaming";

      const label = document.createElement("div");
      label.className = "label";

      const nameSpan = document.createElement("span");
      nameSpan.className = "label-name";
      nameSpan.textContent = "Orchestrator";

      const streamGenBadge = document.createElement("span");
      streamGenBadge.className = "generating-badge stream-generating-badge";
      streamGenBadge.textContent = "• Generating...";

      label.append(nameSpan, streamGenBadge);

      const content = document.createElement("div");
      content.className = "content markdown-body";
      content.textContent = "";

      article.append(label, content);
      messages.appendChild(article);
      currentStreamingArticle = article;
      currentStreamingContent = content;
      setGeneratingState(true);
      messages.scrollTop = messages.scrollHeight;
    }

    function handleStreamChunk(chunk) {
      if (!currentStreamingContent) {
        handleStreamStart();
      }
      // The final-text payload can re-send sentences that were already
      // streamed; dropping the duplicated tail prevents double rendering.
      if (shouldSkipStreamChunk(currentStreamingText, chunk)) {
        return;
      }
      currentStreamingText += chunk;
      currentStreamingContent.textContent = currentStreamingText;
      const routeMatch = currentStreamingText.match(/Routing task to \\*\\*([^*]+)\\*\\*/i) || currentStreamingText.match(/===== TRYING (.+?) =====/i);
      if (routeMatch && currentStreamingArticle) {
        const nameSpan = currentStreamingArticle.querySelector(".label-name");
        if (nameSpan) {
          nameSpan.textContent = "Orchestrator (" + routeMatch[1].trim() + ")";
        }
        if (modelOptimizerLabel) {
          modelOptimizerLabel.textContent = routeMatch[1].trim();
        }
      }
      if ("innerHTML" in currentStreamingContent) {
        currentStreamingContent.innerHTML = renderMarkdown(currentStreamingText) + '<span class="cursor"></span>';
        setupCodeActions(currentStreamingContent);
      }
      messages.scrollTop = messages.scrollHeight;
    }

    function handleStreamEnd(text, error, filesChanged, activitySteps) {
      const finalText = collapseDuplicateProseLines(text !== undefined ? text : currentStreamingText);
      const finalSteps = Array.isArray(activitySteps) && activitySteps.length > 0
        ? activitySteps
        : currentStreamingSteps;
      if (currentStreamingArticle) {
        const streamBadge = currentStreamingArticle.querySelector(".stream-generating-badge");
        if (streamBadge && streamBadge.parentNode) {
          streamBadge.parentNode.removeChild(streamBadge);
        }
      }
      if (!currentStreamingContent) {
        if (finalText) {
          renderMessage({ role: "assistant", text: finalText, error: error, filesChanged: filesChanged, activitySteps: finalSteps });
        }
        currentStreamingSteps = [];
        return;
      }
      if (currentStreamingArticle && currentStreamingArticle.classList) {
        currentStreamingArticle.classList.remove("streaming");
        if (error) {
          currentStreamingArticle.classList.add("error");
        }
      }
      if (finalSteps && finalSteps.length > 0) {
        renderActivityTimeline(currentStreamingArticle, finalSteps, false);
      }
      currentStreamingContent.textContent = finalText;
      if ("innerHTML" in currentStreamingContent) {
        currentStreamingContent.innerHTML = renderMarkdown(finalText);
        setupCodeActions(currentStreamingContent);
        if (filesChanged && filesChanged.length) {
          renderChangedFiles(currentStreamingArticle, filesChanged);
        }
        if (!error && executionMode === "plan") {
          renderPlanAction(currentStreamingArticle);
        }
        if (!error) {
          renderFollowUpSuggestions(currentStreamingArticle, finalText);
        } else if (/Another orchestrator run is active/i.test(finalText)) {
          renderResetStateAction(currentStreamingArticle);
        }
      }
      currentStreamingArticle = null;
      currentStreamingContent = null;
      currentStreamingText = "";
      currentStreamingSteps = [];
      messages.scrollTop = messages.scrollHeight;
    }

    function renderResetStateAction(container) {
      if (!container) return;
      const actionRow = document.createElement("div");
      actionRow.className = "follow-up-suggestions";
      actionRow.style.marginTop = "8px";
      const btn = document.createElement("button");
      btn.className = "follow-up-pill";
      btn.style.borderColor = "var(--vscode-button-border, #f43f5e)";
      btn.style.color = "var(--vscode-errorForeground, #f43f5e)";
      btn.innerHTML = '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="vertical-align:-2px;margin-right:4px;"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9L13.5 5.5"/><path d="M13.5 2.5v3h-3"/></svg>Reset State &amp; Clear Run Lock';
      btn.onclick = function() {
        btn.disabled = true;
        btn.textContent = "Resetting State...";
        vscode.postMessage({ type: "resetState" });
      };
      actionRow.appendChild(btn);
      container.appendChild(actionRow);
    }

    function renderMessage(message) {
      const article = document.createElement("article");
      article.className = "message " + message.role + (message.error ? " error" : "");
      const label = document.createElement("div");
      label.className = "label";
      label.textContent = message.role === "user" ? "You" : "Orchestrator";
      const content = document.createElement("div");
      content.className = "content" + (message.role === "assistant" ? " markdown-body" : "");
      content.textContent = message.text;
      if (message.role === "assistant" && Array.isArray(message.activitySteps) && message.activitySteps.length) {
        renderActivityTimeline(article, message.activitySteps, false);
      }
      if (message.role === "assistant" && "innerHTML" in content) {
        content.innerHTML = renderMarkdown(collapseDuplicateProseLines(message.text));
        setupCodeActions(content);
        if (message.filesChanged && message.filesChanged.length) {
          renderChangedFiles(article, message.filesChanged);
        }
        if (!message.error && executionMode === "plan") {
          renderPlanAction(article);
        }
        if (!message.error) {
          renderFollowUpSuggestions(article, message.text);
        } else if (/Another orchestrator run is active/i.test(message.text)) {
          renderResetStateAction(article);
        }
      }
      article.append(label, content);
      messages.appendChild(article);
      messages.scrollTop = messages.scrollHeight;
    }

    function renderToolPrompt(id, command, reason, outsideWorkspace) {
      const article = document.createElement("article");
      article.className = "message tool-card";
      article.dataset.toolPromptId = id;

      const title = document.createElement("div");
      title.className = "tool-card-title";
      title.textContent = "⚡ Tool Execution Request";
      if (outsideWorkspace) {
        const outTag = document.createElement("span");
        outTag.className = "outside-workspace-tag";
        outTag.textContent = "Outside workspace";
        title.appendChild(outTag);
      }

      const cmdBox = document.createElement("div");
      cmdBox.className = "tool-command-box";
      const code = document.createElement("code");
      code.textContent = command;
      cmdBox.appendChild(code);

      let reasonEl = null;
      if (reason) {
        reasonEl = document.createElement("div");
        reasonEl.className = "diagnostic-banner-reason";
        reasonEl.textContent = reason;
      }

      const actions = document.createElement("div");
      actions.className = "tool-actions";

      const approveBtn = document.createElement("button");
      approveBtn.type = "button";
      approveBtn.className = "btn-approve";
      approveBtn.textContent = "Approve";

      const rejectBtn = document.createElement("button");
      rejectBtn.type = "button";
      rejectBtn.className = "btn-reject";
      rejectBtn.textContent = "Reject";

      const note = document.createElement("div");
      note.className = "tool-decision-note";
      note.style.display = "none";

      approveBtn.addEventListener("click", function() {
        approveBtn.disabled = true;
        rejectBtn.disabled = true;
        note.style.display = "block";
        note.textContent = "✓ Decision Submitted: Approved";
        vscode.postMessage({ type: "toolDecision", id: id, approved: true });
      });

      rejectBtn.addEventListener("click", function() {
        approveBtn.disabled = true;
        rejectBtn.disabled = true;
        note.style.display = "block";
        note.textContent = "✗ Decision Submitted: Rejected";
        vscode.postMessage({ type: "toolDecision", id: id, approved: false });
      });

      actions.append(approveBtn, rejectBtn, note);
      if (reasonEl) {
        article.append(title, reasonEl, cmdBox, actions);
      } else {
        article.append(title, cmdBox, actions);
      }
      messages.appendChild(article);
      messages.scrollTop = messages.scrollHeight;
    }

    function renderApproval(requestId, request) {
      const article = document.createElement("article");
      article.className = "message approval";
      article.dataset.requestId = requestId;
      const title = document.createElement("div");
      title.className = "label";
      title.textContent = request.kind === "start" ? "Task Start Approval" : "Tool Approval";
      const detail = document.createElement("div");
      detail.className = "content";
      detail.textContent = request.detail || request.title;
      const actions = document.createElement("div");
      actions.className = "approval-actions";

      const choices = request.choices && request.choices.length > 0
        ? request.choices
        : [
            { index: 1, label: "Approve", kind: "allow" },
            { index: null, label: "Cancel", kind: "cancel" },
          ];

      choices.forEach(function(choice) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = choice.index === 1 ? "btn-approve" : "btn-reject";
        button.textContent = choice.label;
        button.addEventListener("click", function() {
          actions.querySelectorAll("button").forEach(function(b) { b.disabled = true; });
          vscode.postMessage({
            type: "approvalResponse",
            requestId: requestId,
            choice: choice.index,
          });
        });
        actions.appendChild(button);
      });

      article.append(title, detail, actions);
      messages.appendChild(article);
      messages.scrollTop = messages.scrollHeight;
    }

    function submit() {
      if (isCurrentlyGenerating) return;
      const text = prompt ? prompt.value.trim() : "";
      if (!text) return;
      if (prompt) prompt.value = "";
      if (autocompletePopup) autocompletePopup.classList.remove("open");

      const payloadFiles = attachedFiles.map(function(f) {
        return {
          name: f.name,
          relativePath: f.relativePath,
          fsPath: f.fsPath,
          content: f.content,
          selection: f.selection,
          type: f.type,
          data: f.data,
        };
      });

      syncDerivedModeFlags();
      vscode.postMessage({
        type: "send",
        text: text,
        workflow: workflow,
        executionPolicy: executionPolicy,
        chatMode: chatMode,
        executionMode: executionMode,
        optimizeTier: optimizeTier,
        preferredAgent: preferredAgent,
        permissions: permissions,
        includeActiveEditor: activeEditorEnabled && Boolean(activeEditorData),
        attachedFiles: payloadFiles,
      });

      attachedFiles = [];
      updateAttachedPills();
    }

    function renderProtocolChip(type, text) {
      if (!text) return;
      const cleanLine = String(text).replace(/^\[[\w\s]+\]:\s*/, "").trim();
      if (!cleanLine) return;
      let icon = "⚡";
      if (type === "destination") icon = "📍";
      else if (type === "verified") icon = "✅";
      else if (type === "progress") icon = "🔄";
      if (output) {
        output.textContent += (output.textContent && !output.textContent.endsWith("\\n") ? "\\n" : "") + icon + " " + cleanLine + "\\n";
        output.scrollTop = output.scrollHeight;
      }
    }

    if (send) send.addEventListener("click", submit);
    if (prompt) {
      prompt.addEventListener("keydown", function(e) {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          submit();
        }
      });
    }

    if (stopBtn) {
      stopBtn.addEventListener("click", function() {
        vscode.postMessage({ type: "stop" });
      });
    }

    window.addEventListener("message", function(event) {
      try {
        const message = event.data;
        if (!message || typeof message !== "object") return;
        if (message.type === "restore") {
          messages.innerHTML = "";
          (message.messages || []).forEach(renderMessage);
          output.textContent = message.output || "";
          if (message.orchestratorState) {
            applyDerivedOrchestratorState(message.orchestratorState);
          } else if (message.status && !message.status.startsWith("Thinking") && !message.status.startsWith("Running")) {
            status.textContent = message.status;
          } else {
            status.textContent = "Ready.";
          }
          if (typeof message.autoApprove === "boolean") {
            updateAutoApproveDisplay(message.autoApprove);
          }
          updateTelemetryBar(
            message.activeModel || null,
            message.tokenUsage || { promptTokens: 0, completionTokens: 0, totalTokens: 0 },
          );
          setGeneratingState(Boolean(message.busy));
          prompt.disabled = false;
          if (message.approval) {
            renderApproval(message.approval.requestId, message.approval.request);
          }
          if (message.toolPrompt) {
            renderToolPrompt(message.toolPrompt.id, message.toolPrompt.command);
          }
        } else if (message.type === "orchestratorState") {
          applyDerivedOrchestratorState(message.state);
        } else if (message.type === "workspaceInfo") {
          applyWorkspaceInfo(message);
        } else if (message.type === "activityStep") {
          if (Array.isArray(message.steps)) {
            currentStreamingSteps = message.steps;
          } else if (message.step) {
            currentStreamingSteps.push(message.step);
          }
          const targetArticle = currentStreamingArticle || messages.lastElementChild;
          if (targetArticle && targetArticle.classList && targetArticle.classList.contains("assistant")) {
            renderActivityTimeline(targetArticle, currentStreamingSteps, isCurrentlyGenerating);
          }
        } else if (message.type === "autoApproveChanged") {
          updateAutoApproveDisplay(Boolean(message.value));
        } else if (message.type === "sessionsList") {
        savedSessions = message.sessions || [];
        activeSessionId = message.activeSessionId;
        renderSessionsList(sessionSearch ? sessionSearch.value.trim().toLowerCase() : "");
      } else if (message.type === "backendInfo") {
        if (message.info && output) {
          output.textContent = "[Resolved Backend] " + message.info.backendPath + " (SHA256: " + message.info.sha256 + ")\\n" + output.textContent;
        }
      } else if (message.type === "availableModels") {
        renderAvailableModels(message.models || []);
      } else if (message.type === "activeModel") {
        if (message.info) {
          updateTelemetryBar(message.info, undefined);
        }
      } else if (message.type === "tokenUsage") {
        updateTelemetryBar(undefined, message.totals || message.usage);
      } else if (message.type === "failoverEvent") {
        const ev = message.event;
        if (ev) {
          const fromProv = ev.fromProvider || ev.fromAgent || "Provider";
          const toProv = ev.toProvider || ev.toAgent || "fallback";
          const toModel = ev.toModel ? (" " + ev.toModel) : "";
          const statusStr = ev.statusCode ? (ev.statusCode + " ") : "";
          const headline = fromProv + " " + statusStr + "→ switched to " + toProv + toModel;
          renderInlineNotice("failover", headline, ev.reason || "", fromProv);
        }
      } else if (message.type === "providerError") {
        const errInfo = message.error;
        if (errInfo) {
          const prov = errInfo.provider || errInfo.agent || "Provider";
          const statusStr = errInfo.statusCode ? (" " + errInfo.statusCode) : "";
          const reason = errInfo.reason || errInfo.category || "Request failed";
          const headline = prov + statusStr + ": " + reason;
          renderInlineNotice("error", headline, "", prov);
        }
      } else if (message.type === "busy") {
        setGeneratingState(Boolean(message.value));
        prompt.disabled = false;
        if (!message.value) {
          updateUiStateDisplays();
        }
      } else if (message.type === "append") {
        renderMessage(message.message);
      } else if (message.type === "streamStart") {
        handleStreamStart();
      } else if (message.type === "streamChunk") {
        handleStreamChunk(message.text);
      } else if (message.type === "streamEnd") {
        handleStreamEnd(message.text, message.error, message.filesChanged, message.activitySteps);
      } else if (message.type === "filesChanged") {
        const lastMsg = messages.lastElementChild;
        if (lastMsg && lastMsg.classList.contains("assistant")) {
          renderChangedFiles(lastMsg, message.files);
        }
      } else if (message.type === "targetDestination") {
        renderProtocolChip("destination", message.summary);
      } else if (message.type === "agentProgress") {
        renderProtocolChip("progress", message.summary);
      } else if (message.type === "targetVerified") {
        renderProtocolChip("verified", message.summary);
      } else if (message.type === "activeEditor") {
        activeEditorData = message.editor;
        renderActiveEditorPill();
      } else if (message.type === "filesAttached") {
        if (Array.isArray(message.files)) {
          for (const f of message.files) {
            if (!attachedFiles.some(function(item) { return item.relativePath === f.relativePath; })) {
              attachedFiles.push(f);
            }
          }
          updateAttachedPills();
        }
      } else if (message.type === "toolPrompt") {
        renderToolPrompt(message.id, message.command, message.reason, message.outsideWorkspace);
      } else if (message.type === "toolPromptResolved") {
        const card = Array.from(messages.children).find(function(item) {
          return item.dataset && item.dataset.toolPromptId === message.id;
        });
        if (card) {
          for (const btn of card.querySelectorAll("button")) {
            btn.disabled = true;
            btn.style.display = "none";
          }
          const note = card.querySelector(".tool-decision-note");
          if (note) {
            note.style.display = "block";
            note.textContent = message.approved ? "✓ Decision Submitted: Approved" : "✗ Decision Submitted: Rejected";
          }
        }
      } else if (message.type === "approval") {
        renderApproval(message.requestId, message.request);
      } else if (message.type === "approvalResolved") {
        const card = Array.from(messages.children).find(function(item) {
          return item.dataset && item.dataset.requestId === message.requestId;
        });
        if (card) {
          for (const button of card.querySelectorAll("button")) button.disabled = true;
        }
      } else if (message.type === "status") {
        if (message.text && (message.text.startsWith("Thinking") || message.text.startsWith("Running"))) {
          if (message.text.startsWith("Running ")) {
            const agentName = message.text.replace("Running ", "").trim();
            if (modelOptimizerLabel && agentName) {
              modelOptimizerLabel.textContent = agentName;
            }
          }
          status.textContent = "";
        } else {
          status.textContent = message.text;
        }
      } else if (message.type === "SHOW_DIFF_REVIEW") {
        renderDiffReviewPanel(message.summary);
      } else if (message.type === "HIDE_DIFF_REVIEW") {
        hideDiffReviewPanel();
      } else if (message.type === "output") {
        output.textContent = (output.textContent + message.text).slice(-100000);
        output.scrollTop = output.scrollHeight;
      } else if (message.type === "clearOutput") {
        output.textContent = "";
      } else if (message.type === "error") {
        renderMessage({ role: "assistant", text: message.text, error: true });
        status.textContent = "Message was not sent.";
      }
    } catch (err) {
      console.error("[Webview Message Error]", err);
    }
  });

    vscode.postMessage({ type: "ready" });
  </script>
</body>
</html>`;
}
