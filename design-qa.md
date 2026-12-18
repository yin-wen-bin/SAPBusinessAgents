# Agent draft workspace — design QA, option 3 (2026-12-15)

final result: passed

Scope: the fixed Agent draft editor, six steps and existing Work Assistant. Visual and interaction QA used synthetic data only, not a real save. This is not a business validation or publication result.

## Evidence and comparison

- Selected design: [option 3](<C:/Users/wenbi/.codex/generated_images/019ff104-0dad-76c2-8ddb-e05352c72760/exec-edd07859-315a-4a86-bfef-d96291b44969.png>) (1289 × 1221). The selected design is a composition reference, not an image in the application.
- State: Chinese, purpose / incomplete, draft revision 2 saved, MM, target 0.1.0, at scroll origin, draft info expanded. Edge, device scale 1, fonts ready. [First comparison](.local-data/draft-rail-20261215/br/comparison.png) → [final side by side](.local-data/draft-rail-20261215/verified/comparison.png). Left is the reference fitted without cropping or stretching to 724 × 686; right is the 724 × 686 capture. The 8 px separator is outside both frames.
- [Saved workspace](.local-data/draft-rail-20261215/verified/zh-724.png), [assistant and pending note](.local-data/draft-rail-20261215/verified/zh-724-composer.png), [English compact](.local-data/draft-rail-20261215/verified/en-694.png), [single column](.local-data/draft-rail-20261215/verified/zh-390.png), [desktop](.local-data/draft-rail-20261215/verified/zh-1440.png). The rail, button states and title are legible at 1:1 in the paired frames; no extra crop needed.
- Full view: title and status together, muted vertical step navigation, one open form, sticky footer confined to the editor. Light blue current step with blue rule, yellow incomplete badge, green saved state. Existing product fonts, CJK fallbacks and vector icons; no new imagery. Chinese and English title, status and navigation copy reviewed.

## Findings and recheck

- P0 / P1: none. All form fields and explicit actions remain available. No redundant header assistant or static history button.
- P2 resolved: the initial 154 px rail and taller rows pushed the metadata too far down. The final 160 px compact rail, 38 px steps and 25 px editor inset align the heading to x=185 at 724 px. The unchanged module save control now appears disabled rather than competing with Continue. The selected step, chevrons and footer were checked again in the final pair.
- P3 intentional differences: retained the real global nav (about 58 px instead of 50), system font rendering, circle-check and actual fields beyond the illustration. Technical ID and the scope notice remain available under draft info. Scrolling reaches the extra fields; no hidden form actions. No blocking refinements outstanding.
- Verified Chinese and English at 1440 × 900 and 724 / 694 / 642 / 390 × 686. No horizontal overflow, unexpected test requests or page exceptions. Tested long unsaved titles, save on Continue, Back and field readback. Compact two columns from 680 px, single column below with step selector and collapsed info.
- Verified global assistant, focus return on Escape, keyboard field selection, Ctrl+Enter, multiple annotations, editing, removing, returning to the preserved message, no send before explicit submission, single mock receipt and revision binding. In-app browser verified the sole global entry, page annotation control and focus return. Legacy pending-question recovery exercised separately.
- Astro check: 78 files, no errors/warnings/hints. Independent root and subpath builds. 119 targeted Node tests passed. Final frozen browser matrix: 10/10.

# Fixed Agent detail — design QA, option 2 (2026-12-08)

final result: passed

This is a front-end layout and interaction result using a local, simulated catalog. It is not a new Agent acceptance result or a deployment. The existing acceptance-overview QA remains below.

## Reference and reproduction

- [Selected reference, option 2](C:/Users/wenbi/.codex/generated_images/019ff104-0dad-76c2-8ddb-e05352c72760/exec-ac42dc30-2cee-4398-8dfe-a770567874e0.png): 1269 × 1239. [Reference and implementation at 694 × 678](.local-data/agent-detail-option2-preview/final-comparison.png), [focused comparison](.local-data/agent-detail-option2-preview/focus-comparison.png), [390px implementation](.local-data/agent-detail-option2-preview/zh-390.jpg). The full comparison places the reference on the left and browser capture on the right at the same scale; the focused view compares the same region without stretching it.
- [Local, isolated example](http://127.0.0.1:56787/zh/agent-management/?agent=fi-ap-supplier-open-items-key-date). The bilingual mock example shows active `0.1.0` and a recorded PASS. Its description is fixture text; the actual page uses each Agent’s saved description and recorded facts. No invented headings, default invoice types, or PASS values are inserted into real data.
- Build based on the active front-end inputs (`1b176b32054f…`), overlaying only the four detail presentation files. The local fixture serves this build with same-origin simulated endpoints. The interactive regression is [agent-detail-layout.mjs](site/tests/browser/agent-detail-layout.mjs); its standalone runner accepts an isolated `/fixture` build, not a production URL.

## Visual and interaction checks

- In both Chinese and English, 1280/694/642/640px show the business text on the left and version/actions on a pale right rail. At 639/550/390px the order is title, version/actions, then body. All 14 combinations have no horizontal overflow and the ordinary fixture's primary action is in the first viewport. Long titles and a different-version verdict were checked separately. The product navigation, fonts, blue action color and Lucide icons were reused; no external assets were added.
- [P2, fixed] The first pass left the version rail too short and added an unnecessary scrollbar at 694px. Compared the full viewport, corrected the height and tuned heading spacing. Explicit labels in the author's text are visually distinct; long or unlabelled prose remains available in full. Minor differences from the reference are intentional: the existing chevron/check outline and a textual status instead of a decorative filled icon.
- [P2, fixed] The filtered directory could move by one line on return when its temporary loading message disappeared. The originating row's viewport position and button focus are now restored after list loading; the browser check compares the actual position to within 2 CSS pixels and confirms that the module filter remains selected.
- Enter, Escape and Cancel were tested in both languages. Closing returns focus to the invoking button. Changing choices, opening either dialog, reading descriptions, or backing out creates no write requests. Full-ID confirmation and server-supplied delete blockers remain effective; deletion was not submitted. Unknown or interrupted activation is not displayed as running, and a legacy runnable example is not labelled as passed.
- Explicitly confirming a minor version issued exactly one simulated create POST with the expected version and hash. The real draft editor opened on the simulated `0.2.0` draft; its existing single PUT saved its UI step to the fixture only. No real draft, status or acceptance record was written.
- 16 targeted Node tests passed; the isolated Astro build produced 86 pages. Browser console had no warnings or errors on the final preview. Full-site `astro check` is not green: baseline and candidate have the identical pre-existing `TS2353` at `src/generated/agents.ts:22644:9` (`AgentAcceptance.sourceSemantics`). See [baseline](.local-data/agent-detail-option2-preview/active-baseline-astro-check.log) and [candidate](.local-data/agent-detail-option2-preview/candidate-astro-check.log). No unrelated schema change or production switch was made.

---

# Formal acceptance overview — design QA

final result: passed

## Visual truth and evidence

- Selected source: `C:/Users/wenbi/.codex/generated_images/019ff104-0dad-76c2-8ddb-e05352c72760/exec-82366a26-0e70-4554-9b7b-e54cabd1ed4a.png` (1400 × 1122).
- Source artboard crops: 810 × 1025 and 449 × 1025; normalized independently to 642 × 812 and 390 × 890. The generated board is a responsive concept, not an exact CSS measurement specification.
- Browser captures: `.local-data/acceptance-overview-20261022/overview-zh-642.png` (642 × 847), `overview-zh-390.png` (390 × 1007); CSS viewports 642 × 668 and 390 × 844, device scale 1. Captures include below-fold content.
- Same state: simulated preparation failure, one case, NOT_TESTED, prerequisites ready, WorkBuddy frozen model, publication blocked. No real model/SAP execution.
- Full comparisons inspected together: `design-comparison-642.png`, `design-comparison-390.png` in the same artifact directory.
- Focused typography/header comparison: `design-focus-642.png`; also inspected both full-resolution implementation screenshots directly.

## Findings and iteration history

1. [P2, fixed] Generic definition-list CSS overrode the three-column strip. Scoped selectors now produce three columns at 642px and wrapping at 390px. Post-fix browser geometry assertions and screenshots pass.
2. [P2, fixed] Sticky wizard footer covered the publication notice. The acceptance-only footer is now in normal document flow; the last notice and keyboard targets remain accessible. Post-fix screenshots show separate, nonoverlapping section and navigation.
3. [P2, fixed] Library icon preview background became colored by filtering. Official Lucide icon shapes are preserved; preview canvas backgrounds are transparent. Post-fix screenshots have clean blue strokes without colored squares.
4. [P3, intentional] Existing product fonts and 15px body/14px metadata are retained rather than scaling the raster's typography. Header is 1.35rem; result is 1.2rem. No new fonts or remote font requests.
5. [Intentional product constraint] Explicit frozen-binding labeling, offline-readiness disclaimer and specific dependency reason add text compared with the sketch. These prevent ambiguous status/authority claims. Primary action remains above the fold in both required viewport tests; auxiliary details can scroll.
6. [Intentional] The sketch's illustrative green checks are not hardcoded. INCONCLUSIVE, unknown, cancelled, historic revisions, cleanup and publication authority have separate fixture coverage. Source and latest attempt remain independent.

## Required fidelity surfaces

- Typography: existing Inter/Segoe UI/CJK fallback, normal line height, readable metadata, no critical truncation; both languages and long model names tested.
- Layout/spacing: flat overview, 12px gaps, 16px/12px padding, compact result area, one primary action, collapsed details and independent footer. No horizontal overflow at 1440/690/642/550/390.
- Colors/tokens: existing navy text, primary blue and border tokens; amber failure treatment and pale-blue publication reminder. Status conveyed with text, not color alone.
- Images/icons: official installed Lucide assets, no raster illustrations or invented icons; no dependency upgrades.
- Copy: no duplicate verdict cards; latest preparation failure is not business failure; unknown binding stays unknown; publication requires authoritative existing eligibility and separate confirmation.

## Functional and accessibility checks

30 overview scenarios plus 8 setup and 12 preparation-result scenarios passed with simulated callbacks. Covered keyboard Enter on details, focusable controls, retained expansion during refresh, configuration gate changes, active-task progress rather than duplicate creation, cleanup blocking, both Providers and zero automatic analysis calls. Browser page errors and external requests were checked; no production execution endpoint was used. This is targeted UI verification, not a claim of full accessibility compliance or live business acceptance.

## Implementation checklist

- [x] Match selected structure and responsive behavior.
- [x] Preserve original request handlers, idempotency, formal acceptance and publication conditions.
- [x] Preserve annotation source/revision/digest attributes and locate-through-details behavior.
- [x] Compare both required widths and resolve actionable P0/P1/P2 findings.
- [x] Preserve original diagnostics and historical records.
- [x] Guarded front-end-only rollout completed; API PID 20892 unchanged. Deployed HTML/JS/CSS verified using GET only; live draft hydration was intentionally avoided because its existing mount effect saves UI state. See `.local-data/acceptance-overview-20261022/REPORT.md` and `final.json`.

No remaining actionable P0/P1/P2 visual findings. Below-fold auxiliary content and use of existing product typography are intentional, not hidden verification gaps.
