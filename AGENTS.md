# Canonical scoreboard instructions

- This repository is the only canonical scoreboard source.
- The only canonical deployed scoreboard is `https://stock-scoreboard.pages.dev/`.
- Never modify, deploy, reconnect, or use `semiconductor-scoreboard.ohkw12.chatgpt.site` or the former `semiconductor-scoreboard` Sites project.
- Ignore old scoreboard chats, downloads, archives, and cached previews when deciding what to edit or deploy.
- Apply all Project 1, Project 1-1, Project 2, and Project 3 changes only in this repository and deploy only through its existing Cloudflare Pages deployment.

## Authorized routine work

- For requests to change, build, fix, refresh, or test the scoreboard, Codex may read and edit files in this repository, run the repository's non-destructive setup and test commands, fetch whole-market source data, repair missing records, and write local test outputs without asking again.
- Treat KOSPI and KOSDAQ price, sector, disclosure, and consensus collection as normal in-scope network access for this project.
- Prefer targeted retries and per-stock fallback recovery when a source is incomplete. Never present a failed fetch as "변경 없음".
- Keep credentials out of tracked files. Read DART, consensus-provider, GitHub, or Cloudflare credentials only from the environment, OS credential store, connected app, or CI secret store.
- Do not place orders, access brokerage trading functions, purchase data, delete material data, or broaden access beyond this repository without explicit user authorization.

## Deployment boundary

- Local edits, data refreshes, validation, and test-output generation are authorized by a change/fix request.
- Do not publish, push to the deployment branch, or trigger Cloudflare Pages unless the user explicitly asks to deploy or the active scheduled-task prompt explicitly authorizes deployment after validation.
- When deployment is authorized, update only `ohkw12-sketch/stock-scoreboard`; the existing GitHub-connected Cloudflare Pages project is the only deployment target.
- If recovery cannot obtain required data, update the unaffected sections, retain the last verified values only for affected fields with their original dates, record the missing stocks and attempted sources, and report the unresolved physical limitation to the user.

## Required validation

- Compare requested and collected KOSPI/KOSDAQ ticker sets and record missing ticker names and reasons.
- Verify price dates and consensus dates separately, plus source and fetch status for every retained value.
- Re-run failed tickers through configured alternative sources before accepting a partial result.
- Never label stale, cached, missing, or failed data as current or unchanged.
- Run the relevant tests before any authorized deployment and preserve the previous verified board section when an affected section still fails validation.

## Locked display contract

- `ui_contract.json` is the user-approved source of truth for table titles, column order, and value display formats. Do not change it unless the user explicitly requests a display change.
- Run `python board_contract.py` before deployment. A contract mismatch is a deployment blocker, not an automatic migration opportunity.
- Generate candidates in `test_output/sections/` and promote only the explicitly requested sections with `promote_sections.py`. Never replace the whole live `data.json` for a one-section request.
- Treat `p1`, `p11`, `p2`, `p3`, and `meta` as separately promotable public sections. The former public value and growth sections are internal source calculations for the single `p2` 가치성장 project.
- `p3` quantities and average purchase prices are immutable user inputs. Its judgment, action, fair-range, and display labels are not automatic-refresh outputs.
- Project 2 가치성장 ranks the intersection of the verified value and growth-source candidates: value score 50% + growth score 50% - capped risk penalties. Keep the source value score free of T+, forward earnings, consensus growth, future P/OP, and future discounts. Consensus may appear only as verified growth evidence and receives the configured penalty when it is the sole growth evidence.
- User-approved p11 split (2026-09-19): entry ranks 1–3 retain the four-quarter average sales 50 billion KRW and mean operating margin 15% hard gates. Observation ranks 4–5 may include below-threshold companies only with complete, dated four-quarter financials and verified latest-quarter sales/profit improvement with positive operating profit. All chart, liquidity, heat, sector and theme constraints still apply. Financial observation candidates never automatically become entry candidates. This exception does not apply to p1 or p2.

- Latest p11 display approval: at most FIVE DISTINCT SECTORS, up to THREE qualified stocks per sector. Keep at most three entry-review candidates; allow eligible observation candidates within those sectors, at most fifteen stocks overall. Do not fill when qualifying sectors are unavailable. Rank is display order, not entry eligibility; use entryFit/signal to distinguish entry from observation. This supersedes fixed observation ranks 4–5 and the two-observation limit.

- The upper whole-market rotation-strength board is independent of the five-sector stock list. Show active sectors using existing engine criteria (score >= 58, five-day relative strength > 0, neither early-exit nor ended), displaying only the first ten qualifying sectors (latest user correction). Do not fill missing slots.

## Latest integration approval (2026-09-20)
Supersedes observation exceptions and entry-three cap: retire the separate p1 screen (empty retired payload only for compatibility), use p11 rotation-entry-3.0 for strict entry-qualified stocks only. No financialWatch or watchOnly candidates. Up to five sectors and three stocks each, no forced filling. All displayed candidates retain entry eligibility independent of rank. Keep upper strength display at ten. Combined ranking ignores retired p1 and derives entry state from strict rotation. Preserve historical publications and version new recommendations separately.

## Separate observation area (2026-09-21)
User approved a separate watchCandidates area below strict p11 rows, with a 후보 badge. Restore the previously verified financial-improvement exception only for this separate area. Existing price, liquidity, excluded-sector and heat gates still apply. At most five sectors and three candidates each, no forced filling. These observations never enter p11.rows, combined recommendations or entry performance records. Show explicit watch reasons; preserve strict entry rules.

## Explicit holdings update (2026-09-21)
User supplied two holdings images. For duplicate tickers use the entire lower-average-cost row, never sum quantities. This explicit import is allowed only with `promote_sections.py --sections p3 --holdings-input <local-transcription.json>` matching the approved roster exactly. Subsequent automatic refreshes keep quantity and average cost locked. Never publish raw brokerage screenshots or account identifiers. Below the holdings table, show only dated assessments with concrete sourced facts, separate interpretation and next checks; lack of evidence means omit the assessment, not invent a reason. Price refreshes must preserve assessment dates and sources.

## Future-fundamentals value update (2026-09-22)
This explicit user approval supersedes the older Project 2 restriction against forward estimates. Project 2 value and fundamental prerequisites must use the current year's newest official guidance or external consensus values. For the same period and metric, use the newer publication; official guidance wins on the same date. If neither source provides a usable current-year sales and operating-profit pair, estimate current-year Q3/Q4 from verified current-year Q1/Q2 and the prior year's quarter pattern. Prior-year absolute sales, profit, margin and valuation must not enter the score or hard gates; prior-year quarterly values may supply seasonality ratios only. When both guidance and consensus are absent and seasonality is the only forecast basis, apply a five-point final-score confidence penalty. A current-year P/OP above its sector median receives a five-point penalty. Keep the strict rotation p11 reported-four-quarter rules unchanged.

## Split Project 2 display (2026-09-22)
The user approved replacing the single public Project 2 rank with two vertically stacked rankings. The upper market-interest growth rank uses company growth evidence 60% and the current sector rotation score 40%; P/OP, PER, sector discounts and all other valuation multiples are excluded. Keep overheated and late-stage sectors visible with an explicit entry-state warning. The lower absolute-value growth rank uses an absolute value score built from fixed-anchor P/OP and current-year first-half earnings quality, combined 50/50 with company growth evidence and the existing capped risk penalties. It does not use sector-relative valuation or sector market interest. Both tables retain the existing minimum sales, operating-margin, liquidity, evidence and recent-negative gates. Keep the lower absolute rows in the legacy `p2.rows` field for downstream compatibility.

## Sector trend and growth-validation update (2026-09-23)
This user approval supersedes the earlier p11 stock-selection and watch-candidate display rules. Project 1-1 is sector trend only: rank at most ten qualifying sectors with 5-day score 50%, 10-day score 30%, 20-day score 20%, plus recent ten-session top-20 persistence adjustment. Do not publish p11 stock picks or watch candidates. Use states 신규포착, 추세확인, 추세유지, 추세약화 and 이탈검토. Rotation has no financial hard gate.

Project 2 market-interest growth uses company growth evidence 80% and sector trend 20%. Absolute-value growth requires absolute value score at least 60 and P/OP at most 15, excluding finance and holding companies. Consensus-only evidence costs five points; a seasonality-only current-year estimate costs ten points. Forward growthRate must compare the same annual periods; Q2/Q1 flow is shown separately and never substituted for forward growth.

Growth evidence follows 예상실적·공시근거 → 실적·산업 선행검증 → 수급·주가 확인. Give explicit components to current-year Q1-to-Q2 operating-margin acceleration, official monthly industry indicators linked by verified product exposure, capacity changes, and sustained foreign/institution net buying. Capacity or market action cannot create a candidate alone. Missing optional industry, capacity, or investor-flow data is neutral rather than a penalty. Article, disclosure, flow, volume and breakout observations tied to one underlying business event form one capped expectation factor, not additive duplicate evidence.

Combined recommendations are the union of the two Project 2 top lists intersected with a trend-confirmed sector and anti-chase checks. Eligible sector states are 추세확인 or 추세유지, stages ② or ③, risk below 70; company price requires five-day return at most 10%, 20-day moving-average distance from -3% to +7%, and a positive 20-day moving-average slope. An empty intersection stays empty.

## Rolling-quarter and source-coverage improvement (2026-12-18)
Use every eligible growth-source candidate for the value-growth intersection; the internal top-50 display must not truncate this input. Publish at most twenty final rows per existing ranking. Actual-quarter acceleration, earnings quality and quarterly risk comparisons roll to the latest two consecutive, verified current-year quarters; missing or nonconsecutive quarters remain neutral. Seasonal fallback uses all verified current-year actual quarters and estimates only the remaining quarters from prior-year seasonal ratios. Keep scoring weights, hard gates and risk caps unchanged. Regular live refreshes verify public consensus across the market, retry failed sources, preserve retained values with their original publication and verification dates, and distinguish unavailable coverage from collection failures and unsupported codes.

## Rolling one-year evaluation (2026-12-18)
User approved advancing the entire one-year basis as quarters are reported. This supersedes calendar-year-only valuation and current-year-only quarter comparisons above. Project 2 sales prerequisites, P/OP, growth and forecast-profit risks use the four quarters immediately after the latest verified reported quarter. Growth compares this forward window with the preceding four verified actual quarters; trailing amounts are comparison denominators, never forward valuation amounts. Consecutive actual-quarter comparisons may cross calendar years without relabeling periods. Prefer four individually dated quarter forecasts; otherwise explicitly label a period-weighted interpolation of the needed annual forecasts. Do not fabricate individual quarter figures, silently relabel an annual total as NTM, or rank a missing rolling window. Keep score weights, numeric prerequisites, risk caps, negative-evidence gates and final display limits unchanged. Preserve publication history by versioning the new basis separately.

## Separate value-growth tabs (2026-12-19)
User replaced the stacked Project 2 layout with two independent project tabs: 시장 관심·성장 and 절대 저평가·성장. Each tab starts with a compact overview of every currently displayed rank and stock name, linking to its existing detailed evaluation below. Keep the original ranking arrays, scores, dates, evidence, table columns and publication history unchanged for this presentation change. Persist this layout in ui_contract.json; do not restore stacked tables during refreshes.
