# System settings navigation / 系统配置导航

Updated 2026-12-12

## Scope

The settings page keeps its URL and uses `section=runtime|history` and `provider=<id>` for view state. Changing the system default requires a separate confirmed action.

系统配置分为 AI Runtime 和查询历史。列表显示默认环境、启停、站点、认证、已保存模型和版本。展开一行后，可以在原位调整账号、站点和模型。尚未保存的选择会保留在编辑区，列表摘要始终显示已保存的值。

- The current default appears first on initial load. Remaining supported environments follow API order, including disabled ones. Other environments appear in a separate disclosure. An unknown status preserves prior grouping.
- Use the environment name to expand or collapse one row. Arrow keys, Home and End move focus between names. Select an environment with Enter or Space. The same controls work on narrow screens.
- Account and model sections sit side by side above 775px of available content width. Advanced maintenance and authentication details start collapsed. Pending authentication and action blockers stay visible.
- Only an expanded, supported environment loads its model catalog. Codex shows its saved model's reasoning effort once that information has been read. The refresh control in the row requests display data. Authentication, model checks, catalog refresh, saves and SDK updates require explicit actions.
- Collapsing a row preserves draft values. Cancel restores the selection without saving. Changed bindings block stale inputs until the user discards and reloads them. The existing backend remains responsible for admission and mutation checks.
- Query history retains its form and API.

## Implementation boundaries

`settingsNavigation.ts` owns view navigation only. `SystemSettingsPanel.astro` continues to own existing request and operation-recovery handlers. `settings-layout.css` is settings-scoped; other pages retain their business-module sidebar.

SDK configuration, authentication, model compatibility, SDK integration and business evaluation remain separate facts. Quality records do not grant execution rights. The frontend must not infer `enabled=false` or unauthenticated from unknown status.

Advanced maintenance uses compact versions, diagnostics and risk-action groups.
See [Runtime maintenance](runtime-maintenance.md) for version-only reads, pinned
WorkBuddy repair limitations and unknown update outcomes.

## Verification and deployment

Use the existing frontend tests plus `settings-navigation.browser.mjs`, `runtime-status.browser.mjs`, `runtime-authentication.browser.mjs`, `workbuddy-service-site.browser.mjs` and `workbuddy-qualification.browser.mjs`. Browser suites serve the real built UI with synthetic APIs; they must not reach SDKs or SAP. Set `SAPBA_BROWSER_DIST`, `SAPBA_BROWSER_REPORT` and an installed `SAPBA_PLAYWRIGHT_MODULE` as needed.

The qualification fixture supplies `business_evaluation.required_operation_count`, as the existing UI already reads the API's dynamic denominator. This does not change production qualification rules.

Use the controlled site release process for a newly built frontend and retain the previous build. The launcher option `-RestartSiteOnly` restarts the active frontend. See [startup and activation](startup-and-activation.md). Verify API process identity and protected-state digests before and after the switch. Inspect the live page through GET-only actions without running authentication or model checks.
