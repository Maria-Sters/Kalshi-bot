// Generates SPRINT_PLAN.docx for the PHANTOM COPY Kalshi build.
// Run: node docs/generate_sprint_plan.js
// Requires: npm install -g docx

const fs = require('fs');
const path = require('path');
const {
  Document, Packer, Paragraph, TextRun, Table, TableRow, TableCell,
  Header, Footer, AlignmentType, LevelFormat, HeadingLevel,
  BorderStyle, WidthType, ShadingType, PageNumber, PageBreak,
  TableOfContents, Bookmark, InternalHyperlink, ExternalHyperlink,
  TabStopType, TabStopPosition,
} = require('docx');

// ---------- helpers ----------

const FONT = 'Arial';
const PAGE_W = 12240;
const PAGE_H = 15840;
const MARGIN = 1080;            // 0.75"
const CONTENT_W = PAGE_W - 2 * MARGIN; // 10080 DXA

const border = { style: BorderStyle.SINGLE, size: 4, color: 'BFBFBF' };
const borders = { top: border, bottom: border, left: border, right: border };
const cellMargins = { top: 100, bottom: 100, left: 140, right: 140 };

function P(text, opts = {}) {
  return new Paragraph({
    spacing: { after: 120, line: 300 },
    ...opts,
    children: opts.children || [new TextRun({ text, font: FONT, size: 22, ...opts.run })],
  });
}

function H1(text, anchor) {
  const children = [new TextRun({ text, font: FONT, size: 36, bold: true, color: '1F3864' })];
  return new Paragraph({
    heading: HeadingLevel.HEADING_1,
    pageBreakBefore: true,
    spacing: { before: 240, after: 200 },
    children: anchor ? [new Bookmark({ id: anchor, children })] : children,
  });
}

function H2(text) {
  return new Paragraph({
    heading: HeadingLevel.HEADING_2,
    spacing: { before: 240, after: 120 },
    children: [new TextRun({ text, font: FONT, size: 28, bold: true, color: '2E5395' })],
  });
}

function H3(text) {
  return new Paragraph({
    heading: HeadingLevel.HEADING_3,
    spacing: { before: 180, after: 80 },
    children: [new TextRun({ text, font: FONT, size: 24, bold: true, color: '404040' })],
  });
}

function bullet(text, run = {}) {
  return new Paragraph({
    numbering: { reference: 'bullets', level: 0 },
    spacing: { after: 60 },
    children: [new TextRun({ text, font: FONT, size: 22, ...run })],
  });
}

function bulletRich(runs) {
  return new Paragraph({
    numbering: { reference: 'bullets', level: 0 },
    spacing: { after: 60 },
    children: runs.map(r => new TextRun({ font: FONT, size: 22, ...r })),
  });
}

function numbered(text, ref = 'numbers') {
  return new Paragraph({
    numbering: { reference: ref, level: 0 },
    spacing: { after: 60 },
    children: [new TextRun({ text, font: FONT, size: 22 })],
  });
}

function code(text) {
  return new Paragraph({
    spacing: { after: 80 },
    shading: { fill: 'F2F2F2', type: ShadingType.CLEAR },
    children: [new TextRun({ text, font: 'Consolas', size: 20 })],
  });
}

function callout(label, text, fill) {
  return new Table({
    width: { size: CONTENT_W, type: WidthType.DXA },
    columnWidths: [CONTENT_W],
    rows: [new TableRow({
      children: [new TableCell({
        borders: { top: { style: BorderStyle.SINGLE, size: 12, color: fill === 'FFF4CE' ? 'D4A017' : fill === 'FCE4E4' ? 'C0392B' : '2E5395' },
                   bottom: border, left: border, right: border },
        width: { size: CONTENT_W, type: WidthType.DXA },
        shading: { fill, type: ShadingType.CLEAR },
        margins: cellMargins,
        children: [
          new Paragraph({ spacing: { after: 60 }, children: [new TextRun({ text: label, font: FONT, size: 22, bold: true })] }),
          new Paragraph({ children: [new TextRun({ text, font: FONT, size: 22 })] }),
        ],
      })],
    })],
  });
}

function tableHeaderCell(text, w) {
  return new TableCell({
    borders, width: { size: w, type: WidthType.DXA },
    shading: { fill: '1F3864', type: ShadingType.CLEAR },
    margins: cellMargins,
    children: [new Paragraph({ children: [new TextRun({ text, font: FONT, size: 20, bold: true, color: 'FFFFFF' })] })],
  });
}

function tableCell(text, w, opts = {}) {
  return new TableCell({
    borders, width: { size: w, type: WidthType.DXA },
    shading: opts.fill ? { fill: opts.fill, type: ShadingType.CLEAR } : undefined,
    margins: cellMargins,
    children: [new Paragraph({ children: [new TextRun({ text, font: FONT, size: 20, ...opts.run })] })],
  });
}

function dataTable(headers, rows, widths) {
  const total = widths.reduce((a, b) => a + b, 0);
  if (total !== CONTENT_W) {
    throw new Error(`Column widths ${total} do not sum to ${CONTENT_W}`);
  }
  return new Table({
    width: { size: CONTENT_W, type: WidthType.DXA },
    columnWidths: widths,
    rows: [
      new TableRow({ tableHeader: true, children: headers.map((h, i) => tableHeaderCell(h, widths[i])) }),
      ...rows.map((r, ri) => new TableRow({
        children: r.map((c, i) => tableCell(String(c), widths[i], { fill: ri % 2 === 1 ? 'F7F9FC' : undefined })),
      })),
    ],
  });
}

function spacer() { return new Paragraph({ spacing: { after: 100 }, children: [new TextRun('')] }); }

// ---------- content ----------

const sections = [];

// ---- COVER ----
sections.push(
  new Paragraph({ spacing: { before: 2400, after: 200 }, alignment: AlignmentType.CENTER,
    children: [new TextRun({ text: 'PHANTOM COPY', font: FONT, size: 72, bold: true, color: '1F3864' })] }),
  new Paragraph({ alignment: AlignmentType.CENTER, spacing: { after: 200 },
    children: [new TextRun({ text: 'Kalshi Trading Bot — Sprint Plan', font: FONT, size: 40, color: '404040' })] }),
  new Paragraph({ alignment: AlignmentType.CENTER, spacing: { after: 600 },
    children: [new TextRun({ text: 'Version 1.0 — 2026-05-14', font: FONT, size: 28, italics: true, color: '7F7F7F' })] }),
  new Paragraph({ alignment: AlignmentType.CENTER, spacing: { after: 100 },
    children: [new TextRun({ text: 'Owner: pbot-6  •  Author: Claude  •  Status: Draft for review', font: FONT, size: 22, color: '404040' })] }),
  new Paragraph({ alignment: AlignmentType.CENTER, spacing: { after: 100 },
    children: [new TextRun({ text: 'Repo: C:\\Users\\Tulu\\projects\\phantom-copy', font: 'Consolas', size: 20, color: '404040' })] }),
  new Paragraph({ alignment: AlignmentType.CENTER,
    children: [new TextRun({ text: 'Deploy target: Hetzner Ashburn VPS (US-East)', font: FONT, size: 22, color: '404040' })] }),
);

// ---- TOC ----
sections.push(
  H1('Table of Contents'),
  new TableOfContents('TOC', { hyperlink: true, headingStyleRange: '1-2' }),
);

// ---- 1. EXEC SUMMARY ----
sections.push(
  H1('1. Executive Summary', 'exec'),
  P('This document is the execution plan for building PHANTOM COPY, an autonomous Kalshi trading bot. It converts the architectural decisions in BUILD_PLAN.md into a sprint-based delivery schedule with deliverables, acceptance criteria, and daily breakdowns.'),
  P('The bot adapts the proven Polymarket playbook of the project owner (~$100k PnL on @pbot-6) for the regulated Kalshi exchange. The Polymarket whale-tracking layer cannot exist on Kalshi (no on-chain visibility), so the architecture replaces it with order-book microstructure signals plus external reference prices from Binance and Coinbase.'),
  H2('Project north star'),
  bullet('Place a first $50 live limit order on Kalshi BTC hourly markets within 6 sprints (Sprint 0 + Sprints 1-5), gated by a backtest-to-live PnL match within 3%.'),
  bullet('Survive the first 30 days of live operation without an unplanned halt, with a daily journal entry capturing PnL, win-rate, and anomalies.'),
  bullet('Operate at under $30/month total infrastructure cost.'),
  H2('Sprint cadence at a glance'),
  dataTable(
    ['Sprint', 'Name', 'Duration', 'Primary outcome'],
    [
      ['0', 'Foundation', '3 days', 'Demo auth works; smoke test prints first WS ticks'],
      ['1', 'Data Layer', '2 weeks', '6-layer hardened WS + tick recorder running'],
      ['2', 'Strategy & Backtest', '2 weeks', 'Type 1 BTC strategy backtested with fees, sweep, CV'],
      ['3', 'Intelligence & Execution', '2 weeks', 'Two-agent consensus + risk-controlled execution engine'],
      ['4', 'Dry-run & TUI', '2 weeks', 'Zero-balance live; backtest matches live within 3%'],
      ['5', 'Live Launch', '1 week', 'First $50 live order; daily monitoring routine'],
    ],
    [800, 2200, 1600, 5480]
  ),
);

// ---- 2. METHODOLOGY ----
sections.push(
  H1('2. Sprint Methodology', 'methodology'),
  H2('Sprint length and structure'),
  P('Sprints are two weeks (Sprint 0 is a 3-day setup spike; Sprint 5 is a 1-week launch window). Each sprint contains four phases:'),
  numbered('Planning (Day 1, ~2 hours): refine backlog, lock sprint goal, write acceptance criteria.'),
  numbered('Execution (Days 2-9): focused build, daily 15-minute self-standup recorded in journal.'),
  numbered('Verification (Day 10): run sprint acceptance tests against live demo or backtest harness.'),
  numbered('Review & Retro (end of Day 10): mark backlog items done, write retro note, schedule the next sprint.'),
  H2('Definition of Done (global)'),
  P('No backlog item is "done" unless every condition below holds. This applies to every story in every sprint.'),
  bullet('Code merged to main branch with at least one passing test that exercises the new behaviour.'),
  bullet('Configuration is read from .env or pydantic-settings — no hardcoded values, no secrets in code.'),
  bullet('Failure modes logged through structlog with a JSON event name, not bare print() calls.'),
  bullet('A short note in docs/JOURNAL/YYYY-MM-DD.md describes what was built, what surprised, and what to revisit.'),
  bullet('If the change affects risk (positions, sizing, order types, exits), the new path is exercised in a dedicated risk unit test.'),
  H2('Sprint ceremonies'),
  dataTable(
    ['Ceremony', 'When', 'Duration', 'Output'],
    [
      ['Planning', 'Day 1 morning', '90-120 min', 'Sprint goal, locked backlog, acceptance criteria'],
      ['Daily standup', 'Each working day', '15 min', 'Single-line journal entry: yesterday / today / blocker'],
      ['Mid-sprint check', 'Day 5', '30 min', 'Burn-down assessment; re-scope if behind'],
      ['Verification', 'Day 10 morning', 'Half day', 'Run sprint acceptance suite; pass or fail'],
      ['Review & Retro', 'Day 10 afternoon', '60 min', 'Retro note in docs/RETROS/sprint-N.md'],
    ],
    [2100, 1900, 1600, 4480]
  ),
  H2('Backlog management'),
  P('Backlog lives in docs/BACKLOG.md as a flat checklist grouped by sprint. Items added mid-sprint go in an "Unplanned" section and are scored at the next planning meeting — not pulled into the active sprint unless they block the sprint goal.'),
  H2('Working in solo mode'),
  P('This is a one-person build. "Standups" are journal entries; "reviews" are self-conducted with a written checklist. The discipline is structural: every sprint must produce a tangible deliverable that can be run, not just code that compiles. If a sprint goal is not met, do not slide it silently into the next sprint — write it in the retro, decide whether to extend the sprint or descope.'),
);

// ---- 3. SPRINT 0 ----
sections.push(
  H1('3. Sprint 0 — Foundation', 'sprint0'),
  callout('Sprint goal',
    'Authenticate against Kalshi demo, place and cancel a 1-cent test order via REST, receive at least 10 ticks via WebSocket, and have all of this reproducible via a single smoke script.',
    'EAF1F8'),
  H2('3.1 Stories'),
  dataTable(
    ['ID', 'Story', 'Estimate'],
    [
      ['S0-1', 'Initialize Python 3.12 project with uv; add httpx, websockets, cryptography, pydantic-settings, structlog', '1h'],
      ['S0-2', 'Implement RSA-PSS-256 signer in src/phantom/auth.py with a known-answer unit test', '1.5h'],
      ['S0-3', 'Build src/phantom/config.py — pydantic Settings reading .env (API_KEY_ID, KEY_PATH, ENV, ANTHROPIC_KEY)', '1h'],
      ['S0-4', 'Implement minimal REST client (get_balance, place_order, cancel_order) against demo endpoint', '3h'],
      ['S0-5', 'Implement minimal WS client subscribing to orderbook_delta and ticker_v2; print first 10 messages', '3h'],
      ['S0-6', 'Write scripts/smoke.py running stories S0-2 through S0-5 end to end', '1h'],
      ['S0-7', 'Initialize private git repo; add .gitignore, README.md, .env.example, LICENSE choice', '0.5h'],
    ],
    [800, 7280, 2000]
  ),
  H2('3.2 Daily breakdown'),
  H3('Day 1 — Project skeleton and authentication'),
  bullet('Run uv init phantom-copy; create directory structure exactly as defined in BUILD_PLAN.md §4.'),
  bullet('Write pyproject.toml with Python 3.12 requirement and the five core dependencies.'),
  bullet('Create .env.example listing every required variable with placeholder values (no real keys).'),
  bullet('Implement auth.py: load PEM private key, build canonical signing string (timestamp_ms + METHOD + path), sign with RSA-PSS SHA-256, base64-encode.'),
  bullet('Write tests/test_auth.py with a known-answer test using a fixed timestamp and a test PEM.'),
  bullet('Commit: "feat: project scaffold and RSA-PSS signer".'),
  H3('Day 2 — REST and WebSocket clients'),
  bullet('Implement src/phantom/kalshi/rest.py — httpx AsyncClient with auth middleware that injects the three headers on every request.'),
  bullet('Implement three methods: get_balance(), place_order(ticker, side, count, price_cents), cancel_order(order_id).'),
  bullet('Implement src/phantom/kalshi/ws.py — websockets.connect with auth headers, subscribe to orderbook_delta on KXBTC markets, log received frames.'),
  bullet('Both clients should expose an async context-manager interface so the smoke script can use "async with".'),
  H3('Day 3 — Smoke script and lockdown'),
  bullet('Write scripts/smoke.py that prints, in order: auth banner, balance, placed-order id, cancellation confirmation, 10 ticker frames.'),
  bullet('Run against demo-api.kalshi.co. If anything fails, fix before moving on. No silent skips.'),
  bullet('Write docs/JOURNAL/2026-05-XX.md noting any auth gotchas (clock skew, signing-string bytes, etc.).'),
  bullet('Push to private GitHub repo. Tag the commit "sprint-0-complete".'),
  H2('3.3 Acceptance criteria'),
  numbered('python -m scripts.smoke against demo prints all five expected lines with no exceptions.'),
  numbered('tests/ passes 100% via pytest, including a tampered-signature negative test.'),
  numbered('No real API key is present anywhere in git history; .env is in .gitignore and verified absent.'),
  numbered('Repo pushes to private GitHub with the sprint-0-complete tag visible.'),
  H2('3.4 Risks and mitigations'),
  dataTable(
    ['Risk', 'Likelihood', 'Mitigation'],
    [
      ['RSA signing string byte-order wrong', 'Medium', 'Use Kalshi documentation example as known-answer test; verify byte-for-byte'],
      ['Clock skew between local machine and Kalshi', 'Low', 'Use NTP-synced timestamp; tolerance is ±5 seconds per Kalshi docs'],
      ['Hetzner Ashburn IP blocked by Kalshi', 'Low', 'Test from local first; only move to VPS after Sprint 0 passes locally'],
      ['Demo API rate limits during testing', 'Low', 'Cap smoke test to one balance + one order + one cancel per run'],
    ],
    [4000, 1800, 4280]
  ),
);

// ---- 4. SPRINT 1 ----
sections.push(
  H1('4. Sprint 1 — Data Layer', 'sprint1'),
  callout('Sprint goal',
    'Ship the production-grade 6-layer WebSocket pool from the Polymarket playbook, hardened for Kalshi. Run a parallel tick recorder writing Parquet for future Type 2 backtests. Implement historical-routing logic that switches between live and cutoff endpoints transparently.',
    'EAF1F8'),
  H2('4.1 Why this sprint matters most'),
  P('Your Polymarket playbook is explicit: "This single upgrade can massively boost profitability on any strategy." Sprint 1 is where the bot earns or loses its informational edge. If layer hygiene is poor, every later sprint compounds garbage data into bad backtests and bad live decisions.'),
  H2('4.2 Stories'),
  dataTable(
    ['ID', 'Story', 'Estimate'],
    [
      ['S1-1', 'Layer 1: Warmup & Quality Gate — 15s pre-window connect, 5s gate, skip window if <3 ticks or >5c jump', '0.5d'],
      ['S1-2', 'Layer 2: Dynamic Spawning — 100 parallel WS, kill+respawn slowest 10% every 4s, first unique tick wins', '1.5d'],
      ['S1-3', 'Layer 3: Stale Tick Guard — reject ticks with >15c delta from warmup baseline, log STALE_REJECT', '0.5d'],
      ['S1-4', 'Layer 4: First-Tick Skip — drop the first tick from any new connection', '0.25d'],
      ['S1-5', 'Layer 5: Staggered Startup — spread N connections evenly over 1000ms', '0.25d'],
      ['S1-6', 'Layer 6: Anti-Jitter Reaper — per-connection jitter EMA, cull worst first, 8s grace, max 20/min', '1d'],
      ['S1-7', 'Parquet tick recorder — partitioned by date/market, append-only, runs alongside the pool', '1d'],
      ['S1-8', 'Historical routing — auto-switch to /historical/trades when start < cutoff', '0.5d'],
      ['S1-9', 'Backfill script — pull 18 months of KXBTC hourly window data into DuckDB', '1d'],
      ['S1-10', 'Pool dashboard CLI — text output of accept rate, respawns/min, jitter distribution', '0.5d'],
    ],
    [800, 7280, 2000]
  ),
  H2('4.3 Daily breakdown'),
  H3('Days 1-2 — Layers 1, 4, 5 (the cheap ones)'),
  bullet('Layer 1 (Warmup Gate): connect 15s before window open, count ticks in last 5s, compute max-delta, skip if fail.'),
  bullet('Layer 4 (First-Tick Skip): trivial wrapper around per-connection state.'),
  bullet('Layer 5 (Staggered Startup): asyncio.gather with sleep offsets across 1000ms.'),
  bullet('Unit tests with mocked WS streams: synthetic stale, synthetic burst, synthetic dropout.'),
  H3('Days 3-4 — Layer 2 (Dynamic Spawning)'),
  bullet('Spawn N connections (configurable, default 100); maintain per-connection metrics (latency, last-tick-ts).'),
  bullet('Every 4s, identify slowest 10% by EMA latency; kill them and spawn replacements.'),
  bullet('Deduplicator: track set of seen (market, sequence) tuples; first to deliver wins.'),
  bullet('Backpressure: bounded asyncio.Queue per connection; warn if queue depth exceeds 50.'),
  H3('Day 5 — Mid-sprint check + Layer 3'),
  bullet('Review burn-down. Re-scope if Layer 2 took longer than 1.5 days.'),
  bullet('Layer 3 (Stale Tick Guard): compare each accepted tick to warmup baseline; reject if delta > 15c.'),
  bullet('Track stale-reject rate per connection — a connection with >5% stale rejects is itself stale; flag for early reaping.'),
  H3('Days 6-7 — Layer 6 (Anti-Jitter Reaper)'),
  bullet('Per-connection EMA of inter-tick interval variance.'),
  bullet('Every cycle (4s): rank connections by jitter EMA; mark worst as candidates.'),
  bullet('Apply grace period (8s) — new connections cannot be culled until they have history.'),
  bullet('Respect budget: max 20 respawns/min, max 2 per cycle. Culled replicas reset their tracking state.'),
  H3('Days 8-9 — Recorder + historical routing + backfill'),
  bullet('Recorder: every accepted tick → row in pandas-buffered DataFrame; flush to Parquet every 30s or 10k rows.'),
  bullet('Partitioning: data/ticks/date=YYYY-MM-DD/market=KXBTC.../part-NNN.parquet.'),
  bullet('Historical routing: src/phantom/kalshi/historical.py wraps a single get_trades(market, start, end) function.'),
  bullet('Backfill: iterate KXBTC events for last 18 months; chunk by week; insert into DuckDB.'),
  H3('Day 10 — Verification'),
  bullet('Run for 1 hour against demo; record accept count, dedupe count, stale-reject count, respawn count.'),
  bullet('Verify Parquet integrity: pyarrow row count matches in-memory accept counter.'),
  bullet('Run backfill smoke: count rows for one known event, compare to Kalshi market stats page.'),
  bullet('Write sprint-1 retro.'),
  H2('4.4 Acceptance criteria'),
  numbered('Each of the six layers has at least one unit test that fails if the layer is disabled.'),
  numbered('One-hour live run shows: zero crashes, zero duplicate accepted ticks, jitter reaper culls at least 5 connections, respawn budget never exceeded.'),
  numbered('Parquet files for the run are readable and row count matches the live counter.'),
  numbered('Backfill produces a DuckDB table with ≥1M rows of historical BTC trade data.'),
  numbered('Historical routing test: a request straddling the cutoff returns merged data with no duplicates.'),
  H2('4.5 Risks and mitigations'),
  dataTable(
    ['Risk', 'Likelihood', 'Mitigation'],
    [
      ['Kalshi rate-limits N=100 connections from one IP', 'High', 'Start with N=20, ramp to 100 incrementally; document IP-per-connection plan if needed'],
      ['Kalshi WS auth expires mid-session', 'Medium', 'Detect 401 frames, reconnect with fresh signature, do not lose the dedupe set'],
      ['Tick recorder I/O blocks the event loop', 'Medium', 'Buffer in memory, flush via asyncio.to_thread, never await on disk'],
      ['Historical endpoint schema differs from live', 'Medium', 'Normalize both into one internal trade dataclass; unit-test both paths'],
    ],
    [4000, 1800, 4280]
  ),
);

// ---- 5. SPRINT 2 ----
sections.push(
  H1('5. Sprint 2 — Strategy & Backtest', 'sprint2'),
  callout('Sprint goal',
    'Implement the Type 1 BTC window-open strategy with a proper backtest harness, Kalshi fee model, parameter sweep, three-fold time-series cross-validation, and an overfitting guard. Tune the strategy on real historical data until it produces a candidate config with sane WR and ROI.',
    'EAF1F8'),
  H2('5.1 Stories'),
  dataTable(
    ['ID', 'Story', 'Estimate'],
    [
      ['S2-1', 'Strategy interface src/phantom/strategy/base.py: should_enter, should_exit, sizing hooks', '0.5d'],
      ['S2-2', 'External signal feed: Binance + Coinbase BTC-USD WS reference price, normalized', '1d'],
      ['S2-3', 'Type 1 entry logic: window-open based on 1m/5m/15m Binance direction + mean reversion', '1.5d'],
      ['S2-4', 'Win-rate vs entry-price math: compute required WR from entry price, fees, target exit', '0.5d'],
      ['S2-5', 'Backtest harness: event-driven replay over DuckDB ticks, supports multiple strategies', '1.5d'],
      ['S2-6', 'Fee model: Kalshi per-contract fees as function of fill price', '0.5d'],
      ['S2-7', 'Parameter sweep with 3-fold time-series CV and in-sample/out-of-sample reporting', '1d'],
      ['S2-8', 'Cohort analysis: split by US/Asian hours, weekday/weekend, work-hour effects', '0.5d'],
      ['S2-9', 'Overfitting guard: reject configs where OOS degrades >20% from IS', '0.5d'],
      ['S2-10', 'Strategy notebook in docs/strategies/type1_btc_open.md with sweep results and chosen config', '0.5d'],
    ],
    [800, 7280, 2000]
  ),
  H2('5.2 Daily breakdown'),
  H3('Days 1-2 — Strategy scaffolding and external signals'),
  bullet('Define the Strategy ABC: enter / exit / size methods; events drive the call signatures.'),
  bullet('Binance WS: subscribe to btcusdt@kline_1m, store latest closes in a rolling deque.'),
  bullet('Coinbase WS: subscribe to BTC-USD ticker; cross-check with Binance for sanity.'),
  bullet('External-feed health: if either WS lags >2s, mark feed degraded; strategies must check.'),
  H3('Days 3-4 — Type 1 entry logic'),
  bullet('Read window-open signal: at T-0 of the Kalshi window, compute Binance 1m/5m/15m direction.'),
  bullet('Entry math: required WR = (price + fees) / (1 + fees adjustments); reject entries above 85¢ (your hard rule).'),
  bullet('Mean reversion: if Kalshi mid drifted >X¢ from external fair value, take the reversion side.'),
  H3('Day 5 — Mid-sprint check'),
  bullet('At this point you must have a strategy that PRODUCES decisions on historical data. If not, descope cohort analysis.'),
  H3('Days 6-7 — Backtest harness and fee model'),
  bullet('Replay loop: stream DuckDB rows in time order, feed strategy, simulate fills against order book if available.'),
  bullet('Fee model: research Kalshi fee schedule and encode as fees(price_cents, size) -> usd.'),
  bullet('Fills: limit orders fill when opposing side crosses; partial fills allowed; cancel logic via timeout.'),
  H3('Days 8-9 — Sweep, CV, cohorts'),
  bullet('Parameter sweep: grid over entry thresholds, mean-reversion sensitivity, exit fractions.'),
  bullet('Three-fold time-series CV: train on first 12 months, validate on next 3, hold out last 3.'),
  bullet('Cohort split by hour-of-day (UTC), weekday vs weekend; report PnL per cohort.'),
  bullet('Reject any config where OOS Sharpe degrades >20% vs IS.'),
  H3('Day 10 — Verification'),
  bullet('Document the chosen config and its OOS performance in docs/strategies/type1_btc_open.md.'),
  bullet('Sanity check: re-run the backtest on a held-out month never touched during sweep.'),
  bullet('Write sprint-2 retro; flag any cohorts where the strategy is unprofitable.'),
  H2('5.3 Acceptance criteria'),
  numbered('Backtest harness can replay a full month of KXBTC events in under 5 minutes.'),
  numbered('Fee model unit-tested against at least 5 known Kalshi fee scenarios.'),
  numbered('Chosen config has positive PnL on a fully held-out month with statistical significance (binomial p<0.05).'),
  numbered('Cohort report shows hour-of-day and weekday/weekend breakdowns.'),
  numbered('Overfitting guard rejected at least one candidate during the sweep — proving it works.'),
  H2('5.4 Risks and mitigations'),
  dataTable(
    ['Risk', 'Likelihood', 'Mitigation'],
    [
      ['Strategy is unprofitable after fees', 'High', 'This is the playbook reality. If no Type 1 config survives, extend sprint by 1 week and try mean-reversion variants before declaring failure'],
      ['Historical data has gaps or pricing artifacts', 'Medium', 'Validate against Kalshi market resolution page for 10 sample events; reject the source if mismatched'],
      ['Sweep produces an overfit "winner"', 'High', 'The OOS guard is the defense. Trust it; do not fall in love with high IS Sharpe'],
      ['Binance WS rate limits', 'Low', 'Public WS is generous; one connection is enough'],
    ],
    [4000, 1800, 4280]
  ),
);

// ---- 6. SPRINT 3 ----
sections.push(
  H1('6. Sprint 3 — Intelligence & Execution', 'sprint3'),
  callout('Sprint goal',
    'Wrap the strategy in a two-agent Claude consensus filter (Arbitrage + Convergence) and build the execution engine that places limit orders with strict spread tolerance, NSF handling, kill-switch, and the hard risk controls from the playbook.',
    'EAF1F8'),
  H2('6.1 Stories'),
  dataTable(
    ['ID', 'Story', 'Estimate'],
    [
      ['S3-1', 'Arbitrage Agent: prompt + structured-output schema, focuses on math and order-book mispricing', '1d'],
      ['S3-2', 'Convergence Agent: prompt + structured-output schema, focuses on Binance delta + macro calendar', '1d'],
      ['S3-3', 'Consensus voter: unanimous (2/2) only; 1/2 or 0/2 rejects the trade', '0.5d'],
      ['S3-4', 'CLAUDE.md master operating manual: global risk limits, forbidden actions, circuit breakers', '0.5d'],
      ['S3-5', 'Token-budget enforcement: cap input/output tokens per agent per decision', '0.25d'],
      ['S3-6', 'Order lifecycle: place, partial fills, cancel, replace, idempotency keys', '1d'],
      ['S3-7', 'Spread tolerance check: refuse to submit if spread exceeds configured cents', '0.25d'],
      ['S3-8', 'Stale-quote rejection: refuse to submit if last WS tick older than 2s', '0.25d'],
      ['S3-9', 'Risk module: max daily loss, max position size, max concurrent positions, max entry price', '1d'],
      ['S3-10', 'NSF handling: catch, log as data, feed back into backtest dataset', '0.5d'],
      ['S3-11', 'Kill switch script kill.py: cancels every open order in under 2 seconds from any SSH session', '0.5d'],
      ['S3-12', 'Staged exit orders: scale out at 60% of modeled probability shift, then 80%, then 100%', '1d'],
      ['S3-13', 'Integration test: synthetic agent decisions drive execution path end to end', '0.5d'],
    ],
    [800, 7280, 2000]
  ),
  H2('6.2 Daily breakdown'),
  H3('Days 1-2 — Agents'),
  bullet('Write src/phantom/agents/prompts/arbitrage.md and convergence.md as Markdown source-of-truth for prompts.'),
  bullet('Define JSON schema for agent output: market_id, signal, direction, confidence, reasoning, flags.'),
  bullet('Use Anthropic SDK with response_format=json_schema; reject responses that fail validation.'),
  bullet('Synthetic test: feed each agent 20 historical setups with known outcomes; record agreement rate.'),
  H3('Day 3 — Consensus and CLAUDE.md'),
  bullet('Voter: simple unanimous-yes gate; log every rejection with reasoning for later analysis.'),
  bullet('Write CLAUDE.md at repo root: max daily loss in USD, max position in USD, never-trade-above price.'),
  bullet('Inject CLAUDE.md as a system prefix on every agent call so limits are visible to the model.'),
  H3('Days 4-5 — Order lifecycle'),
  bullet('Order state machine: PENDING → SUBMITTED → PARTIAL → FILLED | CANCELLED | REJECTED.'),
  bullet('Idempotency keys derived from (strategy_id, market_id, window_id) so retries are safe.'),
  bullet('Mid-sprint check on Day 5: have at least one synthetic order survive a kill-and-replace cycle.'),
  H3('Days 6-7 — Risk module'),
  bullet('Risk gate runs before every order submission; returns ALLOW or DENY with reason code.'),
  bullet('Max daily loss: equity-based, resets at UTC midnight; on breach, cancel-all + page operator.'),
  bullet('Max entry price: configurable per series; for BTC start at 85¢ matching your Polymarket rule.'),
  bullet('Stale-quote rejection: timestamp check inline with submission.'),
  H3('Day 8 — NSF and kill switch'),
  bullet('NSF / "insufficient funds" / "rate limited" errors: classify, log as structlog events, optionally retry.'),
  bullet('Capture NSF events into the backtest dataset — your playbook treats every failure as signal.'),
  bullet('Kill switch: standalone Python script, reads order list from SQLite, fires cancel_order in parallel.'),
  bullet('Verify kill.py works from a fresh SSH session with only PATH and .env available.'),
  H3('Day 9 — Staged exits'),
  bullet('Exit planner: given entry price P and target T, place limit sells at P + 0.4*(T-P), 0.7*(T-P), T.'),
  bullet('Cancel-and-replace on quote shift > configurable threshold.'),
  bullet('Optional stop loss; default off for short windows per playbook guidance.'),
  H3('Day 10 — Verification'),
  bullet('Integration test: synthetic 2/2 agent decision → order placed in demo → fill simulation → staged exits placed.'),
  bullet('Run risk-violation suite: 8 forbidden actions attempted, all blocked.'),
  bullet('Write sprint-3 retro.'),
  H2('6.3 Acceptance criteria'),
  numbered('Every risk limit has a passing negative test (the limit blocks the action).'),
  numbered('Kill switch cancels every open demo order in under 2 seconds from an unrelated terminal session.'),
  numbered('Agent consensus correctly rejects on 1/2 vote; logged decision JSON includes both agent reasoning.'),
  numbered('NSF errors appear in the backtest dataset as labeled rows.'),
  numbered('CLAUDE.md is read on startup and its rules appear in the bot startup banner.'),
  H2('6.4 Risks and mitigations'),
  dataTable(
    ['Risk', 'Likelihood', 'Mitigation'],
    [
      ['Agents hallucinate market_ids', 'Medium', 'Strict schema validation; reject + log; never auto-trade on unparseable output'],
      ['Anthropic API latency exceeds window time', 'Medium', 'Pre-fetch agent decisions at T-30s; cache for 60s; fall back to skip if late'],
      ['Risk module false positives blocking valid trades', 'Medium', 'Every block logged with reason code; review weekly during retro'],
      ['Kill switch races with active order flow', 'High', 'Kill switch sets a halt flag in SQLite that the main loop checks before every submit'],
    ],
    [4000, 1800, 4280]
  ),
);

// ---- 7. SPRINT 4 ----
sections.push(
  H1('7. Sprint 4 — Dry-Run & TUI', 'sprint4'),
  callout('Sprint goal',
    'Run the full stack against the prod Kalshi API with a real account holding zero balance. Capture every "would-have-traded" decision, replay through backtest, and tune until backtest PnL matches the dry-run "would-have" PnL within 3% — your playbook gate for live capital.',
    'EAF1F8'),
  H2('7.1 Stories'),
  dataTable(
    ['ID', 'Story', 'Estimate'],
    [
      ['S4-1', 'Switch config to prod endpoint with $0 funded account; verify auth and read-only endpoints', '0.5d'],
      ['S4-2', 'Dry-run mode: order submission attempts logged but NSF returns are expected; capture as would-fill', '1d'],
      ['S4-3', 'Live-vs-backtest reconciliation script: replay live decision log through backtest, compute delta', '1d'],
      ['S4-4', 'Tune until live-vs-backtest delta ≤3% over 48h', '3d (variable)'],
      ['S4-5', 'TUI: live equity curve widget (USDC + open-position mark-to-market)', '0.5d'],
      ['S4-6', 'TUI: consensus log widget (last 50 agent decisions, JSON-parsed)', '0.5d'],
      ['S4-7', 'TUI: pool health matrix (jitter EMA, respawns/min, accept rate per connection)', '0.5d'],
      ['S4-8', 'TUI: order book panel for currently focused market', '0.5d'],
      ['S4-9', 'TUI: hotkeys — q quit, K kill switch with double-confirm, p pause new entries', '0.5d'],
      ['S4-10', 'Systemd units for phantom, phantom-recorder, phantom-tui on VPS', '0.5d'],
      ['S4-11', 'Hetzner VPS provisioning and first deploy', '1d'],
    ],
    [800, 7280, 2000]
  ),
  H2('7.2 Daily breakdown'),
  H3('Day 1 — Prod auth and dry-run mode'),
  bullet('Provision prod API key with read+write scope; fund account with $0.'),
  bullet('Switch env=prod in .env; verify get_balance returns $0 and market list matches docs.'),
  bullet('Dry-run mode flag: when set, every order submission is wrapped — log, attempt, expect NSF, record as virtual fill at submitted price.'),
  H3('Days 2-3 — Reconciliation harness'),
  bullet('Persist every decision (agent verdicts, intended order, virtual fill price) to SQLite during dry-run.'),
  bullet('Replay script: pulls decisions for a date range, runs the same strategy through backtest harness, compares PnL.'),
  bullet('Delta report: per-market delta in cents, divergence reason codes, suspect timestamps.'),
  H3('Days 4-6 — Tune the gap'),
  bullet('Sources of live-vs-backtest gap typically are: timing skew, missing order-book depth in backtest, fee model error, fill assumption error.'),
  bullet('Hunt each one. Document the cause and fix in JOURNAL daily.'),
  bullet('Goal: 3% delta over 48 continuous hours of dry-run.'),
  H3('Days 7-8 — TUI build'),
  bullet('Textual app with grid layout: top-left equity curve, top-right pool health, bottom-left consensus log, bottom-right order book.'),
  bullet('Refresh rate: equity 1Hz, pool health 5Hz, consensus log on event, order book on event.'),
  bullet('Hotkeys with confirmation dialog for kill switch.'),
  H3('Day 9 — VPS deploy'),
  bullet('Provision Hetzner CCX13 in Ashburn (US-East), Debian stable.'),
  bullet('Harden SSH (key-only, fail2ban), enable unattended-upgrades, set timezone UTC.'),
  bullet('Deploy code via git, install Python 3.12 via pyenv, run smoke against demo from VPS.'),
  bullet('Install three systemd units; verify they restart on failure.'),
  H3('Day 10 — Verification'),
  bullet('Run TUI over SSH against VPS; verify all widgets populate within 10 seconds.'),
  bullet('Trigger a synthetic kill switch from a second SSH session — verify orders cancelled and TUI reflects it.'),
  bullet('Confirm 48h reconciliation hit ≤3% delta. If not, do not advance to Sprint 5.'),
  bullet('Write sprint-4 retro.'),
  H2('7.3 Acceptance criteria'),
  numbered('48 consecutive hours of dry-run with live-vs-backtest PnL delta ≤3%.'),
  numbered('TUI loads in <2 seconds on the VPS; all widgets update without exceptions for 1 hour.'),
  numbered('Systemd units restart phantom within 10 seconds of a SIGKILL.'),
  numbered('Kill switch hotkey in TUI fires a real cancel-all in demo and is visible in TUI within 2 seconds.'),
  H2('7.4 Risks and mitigations'),
  dataTable(
    ['Risk', 'Likelihood', 'Mitigation'],
    [
      ['3% gap is unachievable on first attempt', 'High', 'Budget the full 3 days for tuning; if still failing, extend by one sprint — do not skip the gate'],
      ['Hetzner IP triggers Kalshi geofence', 'Low', 'Verify via dry-run from VPS on Day 9; if blocked, move to alternate US-East VPS provider'],
      ['TUI flicker under high tick rates', 'Medium', 'Batch updates; throttle order-book panel to 5Hz max'],
      ['Systemd unit fails silently after deploy', 'Medium', 'journalctl health check in deploy script; alert if no logs in 60s'],
    ],
    [4000, 1800, 4280]
  ),
);

// ---- 8. SPRINT 5 ----
sections.push(
  H1('8. Sprint 5 — Live Launch', 'sprint5'),
  callout('Sprint goal',
    'Fund the production account with the minimum viable bankroll ($500), constrain per-position size to $50, run for one week with daily monitoring, and demonstrate stable operation without an unplanned halt. This is a deliberately short sprint — survive Week 1 first, then scale.',
    'EAF1F8'),
  H2('8.1 Stories'),
  dataTable(
    ['ID', 'Story', 'Estimate'],
    [
      ['S5-1', 'Fund prod account with $500 USD; verify deposit settled', '0.5d'],
      ['S5-2', 'Set risk limits: max position $50, max daily loss $50, max entry price 85¢ on BTC', '0.5d'],
      ['S5-3', 'Live deploy with strategy fully enabled; supervise first 4 hours manually', '0.5d'],
      ['S5-4', 'Daily review routine: PnL, WR, anomalies, fishy resolutions vs Binance/Coinbase', '7d (ongoing)'],
      ['S5-5', 'Resolution audit: cross-verify every winning resolution against Binance + Coinbase', '7d (ongoing)'],
      ['S5-6', 'Halt criteria document: when to manually pause the bot', '0.5d'],
      ['S5-7', 'Week-1 retro: did expected PnL match? Any unexpected halts?', '0.5d'],
    ],
    [800, 7280, 2000]
  ),
  H2('8.2 Daily monitoring routine'),
  P('Every day during Sprint 5 — 15 minutes morning, 15 minutes evening:'),
  bullet('Morning: check journalctl overnight, equity curve, pool health, any halt-flag set.'),
  bullet('Evening: open docs/JOURNAL/YYYY-MM-DD.md; record PnL, WR, list of trades, any anomalies.'),
  bullet('Cross-verify resolutions: for each settled trade, pull the Binance close price at resolution time; flag any market where Kalshi resolved >1¢ off the external reference.'),
  H2('8.3 Halt criteria (any one triggers manual pause)'),
  numbered('Equity drops >5% in a single day.'),
  numbered('Three consecutive losing trades on the same configuration.'),
  numbered('Pool health: accept rate <70% or jitter EMA >2x baseline for 30 minutes.'),
  numbered('Two or more fishy resolutions (>1¢ vs Binance) in any 24h window.'),
  numbered('Anthropic API error rate >5% on agent decisions over any 1h window.'),
  numbered('Kalshi WebSocket reconnect rate exceeds 2x baseline.'),
  H2('8.4 Acceptance criteria'),
  numbered('Bot runs unattended for 7 days with no manual halt.'),
  numbered('At least 30 trades executed across the week.'),
  numbered('Daily journal complete for all 7 days.'),
  numbered('Live PnL within ±10% of backtest projection for the week (looser than the 3% dry-run gate because real fills introduce variance).'),
  numbered('Zero security incidents: no API key in git, no unauthorized SSH access, no exposed ports beyond 22.'),
  H2('8.5 Risks and mitigations'),
  dataTable(
    ['Risk', 'Likelihood', 'Mitigation'],
    [
      ['First-day catastrophic loss', 'Medium', 'Manual supervision of first 4 hours; max daily loss $50 hard cap; kill switch ready'],
      ['Kalshi pulls a fishy resolution', 'Low', 'Daily cross-verification; pause series on detection; request review per Kalshi support'],
      ['VPS reboot during active window', 'Low', 'systemd restart=always; on boot, fetch open orders and resume state'],
      ['Strategy decay due to copycat bots', 'Medium', 'Monitor cohort PnL weekly; pause if any cohort flips negative for 3+ days'],
    ],
    [4000, 1800, 4280]
  ),
);

// ---- 9. CROSS-SPRINT ----
sections.push(
  H1('9. Cross-Sprint Activities', 'cross'),
  H2('9.1 Tick recorder (parallel to all sprints from Sprint 1)'),
  P('Once Sprint 1 ships the recorder, it runs continuously on the VPS regardless of strategy state. This builds the dataset for future Type 2 strategies (market making, ladders). By end of Sprint 5 you have 6+ weeks of tick data ready for a Type 2 research phase post-launch.'),
  H2('9.2 Daily journal'),
  P('Non-negotiable per playbook §6 rule 8. Every working day, one file: docs/JOURNAL/YYYY-MM-DD.md, with:'),
  bullet('PnL (realized + unrealized).'),
  bullet('Trades taken; trades skipped and why.'),
  bullet('Surprises (anything you did not expect — log it, even if benign).'),
  bullet('Decisions made (config changes, halted markets, etc.).'),
  bullet('Open questions (for next-day work).'),
  H2('9.3 Continuous backtest discipline'),
  P('Per playbook §6 rule 2, backtest must match live within 3%. After Sprint 5, this is not a one-time gate — re-run the reconciliation every week. If the gap widens, halt size increases and investigate.'),
  H2('9.4 Cost monitoring'),
  P('Anthropic spend can balloon if agent calls fire excessively. Weekly check: total tokens, cost per decision, cost per trade. Alert in TUI if monthly burn rate projects > $40.'),
  H2('9.5 Security hygiene'),
  bullet('Rotate Kalshi API key every 90 days.'),
  bullet('Rotate Anthropic API key every 90 days.'),
  bullet('Confirm .env is chmod 600 monthly.'),
  bullet('Confirm git history has no leaked secrets — run trufflehog quarterly.'),
);

// ---- 10. RISK REGISTER ----
sections.push(
  H1('10. Risk Register', 'risks'),
  P('Consolidated cross-sprint risks. Severity = Likelihood × Impact (Low/Med/High).'),
  dataTable(
    ['Risk', 'Severity', 'Owner', 'Mitigation summary'],
    [
      ['Kalshi changes API or signing scheme', 'High', 'You', 'Monitor changelog; tests fail loud; rebuild auth quickly'],
      ['Strategy alpha decays from competition', 'High', 'You', 'Weekly cohort review; tick recorder enables Type 2 pivot'],
      ['Anthropic outage or rate limit change', 'Medium', 'You', 'Decision pre-fetch + cache; degrade to no-trade rather than no-filter'],
      ['VPS provider issue (network, billing, region)', 'Medium', 'You', 'Backup deployment script ready; can spin up alternate VPS in <30 min'],
      ['Single-developer bus factor (you are sole owner)', 'High', 'You', 'Maintain BUILD_PLAN, SPRINT_PLAN, KILL_RUNBOOK docs; consider notarized backup'],
      ['Regulatory change affecting Kalshi access', 'Low', 'External', 'Out of scope; monitor news; have an export-and-shutdown plan'],
      ['Wallet/account compromise', 'Medium', 'You', 'Hardware-key SSH, .env chmod 600, no keys in git, 2FA on Kalshi'],
      ['Backtest overfit despite OOS guard', 'Medium', 'You', 'Weekly live-vs-backtest reconciliation; if gap >5%, halt and re-fit'],
    ],
    [3000, 1200, 1200, 4680]
  ),
);

// ---- 11. APPENDIX ----
sections.push(
  H1('11. Appendix', 'appendix'),
  H2('A. Tool stack summary'),
  dataTable(
    ['Layer', 'Tool', 'Why'],
    [
      ['Language', 'Python 3.12', 'Async native, mature ecosystem, your existing skillset'],
      ['HTTP', 'httpx with HTTP/2', 'Connection pooling, async, multiplexing'],
      ['WebSocket', 'websockets 12+', 'Battle-tested, ping/pong'],
      ['Crypto', 'cryptography', 'RSA-PSS-256 signing'],
      ['Tick storage', 'DuckDB + Parquet', 'Columnar, zero-config, query-friendly'],
      ['State', 'SQLite', 'Single-writer, crash-safe, easy to inspect'],
      ['Config', 'pydantic-settings', 'Typed, .env-driven'],
      ['Logging', 'structlog JSON', 'Machine-parseable for post-mortem'],
      ['TUI', 'Textual', 'Python-native, rich widgets'],
      ['LLM', 'Anthropic SDK', 'Structured outputs via json_schema'],
      ['Process', 'systemd', 'Restart on failure, journald integration'],
      ['Backtest', 'numpy + numba (hot loops)', 'Vectorized; JIT where measurement proves need'],
    ],
    [1800, 2400, 5880]
  ),
  H2('B. Monthly cost target'),
  dataTable(
    ['Item', 'Monthly USD'],
    [
      ['Hetzner CCX13 Ashburn', '13.00'],
      ['Anthropic Sonnet 4.6 (10 decisions/day × 2 agents)', '10.00'],
      ['Binance/Coinbase public WS', '0.00'],
      ['Domain / secrets', '0-5'],
      ['Total target', '~25-30'],
    ],
    [7080, 3000]
  ),
  H2('C. Glossary'),
  bullet('CLOB — Central Limit Order Book; Kalshi uses one for binary YES/NO markets.'),
  bullet('NSF — Non-Sufficient Funds; order rejection used as signal data in this build.'),
  bullet('WR — Win Rate; fraction of trades that resolve in our favor.'),
  bullet('OOS / IS — Out-of-Sample / In-Sample; backtest splits for overfitting detection.'),
  bullet('TUI — Terminal User Interface; we use Textual instead of a web dashboard.'),
  bullet('Cohort — A slice of trades grouped by hour-of-day, weekday, etc., for PnL attribution.'),
  bullet('Type 1 / Type 2 — Your playbook strategy taxonomy. Type 1: window-open entry on external signals. Type 2: mid-window market making, ladders, GTC bids.'),
  H2('D. References'),
  bullet('BUILD_PLAN.md — Architecture decisions and phase breakdown (companion doc to this sprint plan).'),
  bullet('Polymarket playbook (in-conversation) — Source of the 6-layer WS hygiene and backtest discipline rules.'),
  bullet('PHANTOM COPY research PDF — Source of the multi-agent consensus pattern and Kalshi API context.'),
  bullet('Kalshi API docs — https://docs.kalshi.com for endpoints and historical-data cutoff details.'),
);

// ---------- document ----------

const doc = new Document({
  creator: 'Claude',
  title: 'PHANTOM COPY — Kalshi Sprint Plan',
  description: 'Sprint-by-sprint execution plan for building the PHANTOM COPY Kalshi trading bot.',
  styles: {
    default: {
      document: { run: { font: FONT, size: 22 } },
    },
    paragraphStyles: [
      { id: 'Heading1', name: 'Heading 1', basedOn: 'Normal', next: 'Normal', quickFormat: true,
        run: { size: 36, bold: true, font: FONT, color: '1F3864' },
        paragraph: { spacing: { before: 240, after: 200 }, outlineLevel: 0 } },
      { id: 'Heading2', name: 'Heading 2', basedOn: 'Normal', next: 'Normal', quickFormat: true,
        run: { size: 28, bold: true, font: FONT, color: '2E5395' },
        paragraph: { spacing: { before: 240, after: 120 }, outlineLevel: 1 } },
      { id: 'Heading3', name: 'Heading 3', basedOn: 'Normal', next: 'Normal', quickFormat: true,
        run: { size: 24, bold: true, font: FONT, color: '404040' },
        paragraph: { spacing: { before: 180, after: 80 }, outlineLevel: 2 } },
    ],
  },
  numbering: {
    config: [
      { reference: 'bullets', levels: [
        { level: 0, format: LevelFormat.BULLET, text: '•', alignment: AlignmentType.LEFT,
          style: { paragraph: { indent: { left: 540, hanging: 270 } } } },
      ] },
      { reference: 'numbers', levels: [
        { level: 0, format: LevelFormat.DECIMAL, text: '%1.', alignment: AlignmentType.LEFT,
          style: { paragraph: { indent: { left: 540, hanging: 270 } } } },
      ] },
    ],
  },
  sections: [{
    properties: {
      page: {
        size: { width: PAGE_W, height: PAGE_H },
        margin: { top: MARGIN, right: MARGIN, bottom: MARGIN, left: MARGIN },
      },
    },
    headers: {
      default: new Header({ children: [new Paragraph({
        alignment: AlignmentType.RIGHT,
        children: [new TextRun({ text: 'PHANTOM COPY — Kalshi Sprint Plan', font: FONT, size: 18, color: '7F7F7F' })],
      })] }),
    },
    footers: {
      default: new Footer({ children: [new Paragraph({
        alignment: AlignmentType.CENTER,
        children: [
          new TextRun({ text: 'Page ', font: FONT, size: 18, color: '7F7F7F' }),
          new TextRun({ children: [PageNumber.CURRENT], font: FONT, size: 18, color: '7F7F7F' }),
          new TextRun({ text: '  •  v1.0 — 2026-05-14  •  Draft', font: FONT, size: 18, color: '7F7F7F' }),
        ],
      })] }),
    },
    children: sections,
  }],
});

const outPath = path.join(__dirname, 'SPRINT_PLAN.docx');
Packer.toBuffer(doc).then(buf => {
  fs.writeFileSync(outPath, buf);
  console.log('Wrote ' + outPath + ' (' + buf.length + ' bytes)');
}).catch(err => { console.error(err); process.exit(1); });
