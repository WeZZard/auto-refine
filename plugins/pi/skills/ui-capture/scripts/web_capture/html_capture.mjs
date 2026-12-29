#!/usr/bin/env node
/** Browser helper for ui-capture. */

import fs from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const SAFE_SLUG_RE = /^[a-zA-Z0-9][a-zA-Z0-9_-]*$/;

function assertSafeSlug(raw, fieldName) {
  const val = String(raw ?? '').trim();
  if (!val || !SAFE_SLUG_RE.test(val)) {
    throw new Error(`Invalid ${fieldName} '${raw}': must match /^[a-zA-Z0-9][a-zA-Z0-9_-]*$/ without path separators.`);
  }
  return val;
}

function assertContainedPath(rootDir, targetPath) {
  const rel = path.relative(rootDir, targetPath);
  if (rel.startsWith('..') || path.isAbsolute(rel)) {
    throw new Error(`Resolved output path '${targetPath}' escapes output root '${rootDir}'.`);
  }
}

async function loadPlaywright() {
  try {
    return await import('playwright');
  } catch (_err) {
    const searchDirs = [process.cwd()];
    if (process.env.NODE_PATH) {
      for (const p of process.env.NODE_PATH.split(path.delimiter)) {
        if (p) searchDirs.push(p);
      }
    }
    const candidates = [];
    for (const dir of searchDirs) {
      candidates.push(path.join(dir, 'playwright', 'package.json'));
      candidates.push(path.join(dir, 'node_modules', 'playwright', 'package.json'));
      candidates.push(path.join(dir, 'package.json'));
    }
    for (const anchor of candidates) {
      if (fs.existsSync(anchor)) {
        try {
          const req = createRequire(anchor);
          return req('playwright');
        } catch (_inner) {
          // try next candidate
        }
      }
    }
    throw new Error(
      `Cannot resolve 'playwright' from ${process.cwd()}. Install Playwright in the target workspace (npm install -D playwright) or set NODE_PATH.`
    );
  }
}

async function launchChromiumBrowser(chromium) {
  if (process.env.PLAYWRIGHT_EXECUTABLE_PATH) {
    return chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH });
  }
  try {
    return await chromium.launch({ headless: true });
  } catch (err) {
    const msg = String(err && err.message ? err.message : err);
    if (!msg.includes("Executable doesn't exist")) throw err;
    const systemCandidates = [
      '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
      '/Applications/Chromium.app/Contents/MacOS/Chromium',
      '/usr/bin/google-chrome',
      '/usr/bin/chromium',
      '/usr/bin/chromium-browser',
    ];
    for (const exe of systemCandidates) {
      if (fs.existsSync(exe)) {
        return chromium.launch({ headless: true, executablePath: exe });
      }
    }
    throw err;
  }
}

const USAGE = `Usage: node html_capture.mjs --spec FILE --out DIR [options]
       node html_capture.mjs --print-locked-url --session-dir DIR [--html PATH]`;
const HELP = `${USAGE}

Capture a page with Playwright and Chromium and print JSON, or print a
locked file URL for live interaction. Capture and configuration errors exit 1.

Options:
  --spec FILE        Read a JSON capture spec. FILE and DIR may also be
                     supplied as the first two positional arguments.
  --out DIR          Write captures here. Use a dedicated output directory.
  --mode MODE        Select inventory, static or interaction. Overrides
                     spec.mode. The default is interaction with a cases array
                     and static otherwise.
  --session-dir DIR  Restrict the page to the locked local snapshot from
                     source/lock_manifest.json. Omit html to use its entry_path.
  --print-locked-url Print the validated file URL for a live browser session
                     and exit without opening a browser. Requires --session-dir.
                     Resolve relative --html paths from the working directory.
  --html PATH        Override spec.html. Resolve relative paths from the spec.
                     HTTP(S) URLs are allowed only outside locked sessions.
  --scenario ID      Select a static scenario or match a case ID or scenario
                     in interaction mode (default: all). Inventory covers all.
  --max-ms MS        Override input.max_ms for automatic animation sampling.
                     A positive cap can truncate motion. Omit for full timing.
  -h, --help         Show this help without opening files or starting a browser.

Spec and outputs:
  Use html or --html unless the session supplies the page. The viewport
  object defaults to {"width":1440,"height":900} at device_scale_factor 1.
  Use window_selector to capture a visible element. Use scenario_selectors
  for per-scenario overrides in static mode. Each entry in scenarios maps a
  name to an array of setup steps (click, key, eval or wait_ms) run after
  init_steps. The page waits initial_wait_ms (default 300) before setup.
  Use letters, digits, underscores and hyphens for IDs. Start with a letter
  or digit.

  inventory     Write inventory.json with text, controls and component hints.
  static        Write <scenario>.png and <scenario>.txt for each scenario.
  interaction   Give each case an id, optional scenario and inputs array.
                Give each input an id and a click selector or key. Sample
                finite animations at input.fps (default 30) or set steps_ms
                to an array of offsets. Replace PNGs, motion.json and
                input_events.jsonl in each <case>/<input>/ directory.

Example spec:
  {"html":"page.html","cases":[{"id":"panel","inputs":[{"id":"open","click":"#open"}]}]}

Example:
  node html_capture.mjs --spec spec.json --out captures --mode interaction`;

function parseArgs(argv) {
  const out = {
    specPath: null,
    outDir: null,
    mode: null,
    scenario: 'all',
    htmlOverride: null,
    sessionDir: null,
    printLockedUrl: argv.includes('--print-locked-url'),
    maxMs: null,
  };
  const positional = [];
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--print-locked-url') continue;
    if (out.printLockedUrl && arg !== '--html' && arg !== '--session-dir') {
      throw new Error('--print-locked-url accepts only --session-dir DIR and an optional --html PATH.');
    }
    if ((arg === '--session-dir' || arg === '--html') && (!argv[i + 1] || argv[i + 1].startsWith('--'))) {
      throw new Error(`${arg} requires a path.`);
    }
    if (arg === '--spec') out.specPath = argv[++i];
    else if (arg === '--out') out.outDir = argv[++i];
    else if (arg === '--mode') out.mode = argv[++i];
    else if (arg === '--scenario') out.scenario = argv[++i];
    else if (arg === '--html') out.htmlOverride = argv[++i];
    else if (arg === '--session-dir') out.sessionDir = argv[++i];
    else if (arg === '--max-ms') out.maxMs = Number(argv[++i]);
    else positional.push(arg);
  }
  if (out.printLockedUrl) {
    if (!out.sessionDir) throw new Error('--print-locked-url requires --session-dir DIR.');
    return out;
  }
  if (!out.specPath && positional[0]) out.specPath = positional[0];
  if (!out.outDir && positional[1]) out.outDir = positional[1];
  if (!out.specPath || !out.outDir) {
    throw new Error(`${USAGE}\nRun with --help for modes and a sample spec.`);
  }
  return out;
}

function resolveValidatedHtmlUrl(rawHtml, specDir, sessionDir) {
  if (sessionDir) {
    const lockManifestPath = path.join(path.resolve(sessionDir), 'source', 'lock_manifest.json');
    if (!fs.existsSync(lockManifestPath)) {
      throw new Error(`Locked source manifest not found at '${lockManifestPath}'. Run autorefine.py session lock-source first.`);
    }
    const lockMeta = JSON.parse(fs.readFileSync(lockManifestPath, 'utf8'));
    if (lockMeta.invalidated || !lockMeta.locked_path) {
      throw new Error('The source lock is invalid. Run autorefine.py session lock-source before capturing.');
    }
    const lockedRoot = fs.realpathSync(lockMeta.locked_path);
    const chosen = rawHtml || lockMeta.entry_path;
    if (!chosen) {
      throw new Error('No HTML entry path specified in spec or lock_manifest.json.');
    }
    if (/^https?:\/\//i.test(chosen)) {
      throw new Error(`Refusing external HTTP(S) HTML source '${chosen}' when --session-dir lock enforcement is active.`);
    }
    const fsPath = /^file:\/\//i.test(chosen)
      ? fileURLToPath(chosen)
      : (path.isAbsolute(chosen) ? chosen : path.resolve(specDir, chosen));
    if (!fs.existsSync(fsPath)) {
      throw new Error(`HTML target '${fsPath}' does not exist.`);
    }
    const realTarget = fs.realpathSync(fsPath);
    const rel = path.relative(lockedRoot, realTarget);
    if (rel !== '' && (rel.startsWith('..') || path.isAbsolute(rel))) {
      throw new Error(
        `Refusing unlocked HTML path '${realTarget}' outside locked session snapshot '${lockedRoot}'.`
      );
    }
    return pathToFileURL(realTarget).href;
  }

  if (!rawHtml) {
    throw new Error("Spec is missing 'html' path (or pass --html / --session-dir).");
  }
  if (/^(https?:|file:)\/\//i.test(rawHtml)) return rawHtml;
  const abs = path.isAbsolute(rawHtml) ? rawHtml : path.resolve(specDir, rawHtml);
  return pathToFileURL(abs).href;
}

async function runSetupStep(page, step, waitDefaultMs = 200) {
  if (typeof step === 'string') {
    await page.evaluate(step);
    if (waitDefaultMs > 0) await page.waitForTimeout(waitDefaultMs);
    return;
  }
  if (!step || typeof step !== 'object') return;
  if (step.eval) await page.evaluate(step.eval);
  if (step.click) await page.click(step.click);
  if (step.key) await page.keyboard.press(step.key);
  const waitMs = typeof step.wait_ms === 'number' ? step.wait_ms : waitDefaultMs;
  if (waitMs > 0) await page.waitForTimeout(waitMs);
}

async function openPreparedPage(browser, spec, specDir, scenarioId, htmlOverride, sessionDir) {
  const vp = spec.viewport || { width: 1440, height: 900 };
  const dsf = typeof spec.device_scale_factor === 'number' ? spec.device_scale_factor : 1;
  const page = await browser.newPage({
    viewport: { width: vp.width || 1440, height: vp.height || 900 },
    deviceScaleFactor: dsf,
  });
  const targetUrl = resolveValidatedHtmlUrl(htmlOverride || spec.html, specDir, sessionDir);
  await page.goto(targetUrl, { waitUntil: 'load' });
  const initialWait = typeof spec.initial_wait_ms === 'number' ? spec.initial_wait_ms : 300;
  if (initialWait > 0) await page.waitForTimeout(initialWait);

  for (const step of spec.init_steps || []) {
    await runSetupStep(page, step, 120);
  }
  const scenarios = spec.scenarios || {};
  const scSteps =
    scenarioId && Object.prototype.hasOwnProperty.call(scenarios, scenarioId) && Array.isArray(scenarios[scenarioId])
      ? scenarios[scenarioId]
      : [];
  const stepWait = typeof spec.step_wait_ms === 'number' ? spec.step_wait_ms : 180;
  for (const step of scSteps) {
    await runSetupStep(page, step, stepWait);
  }
  const settleWait = typeof spec.settle_wait_ms === 'number' ? spec.settle_wait_ms : 300;
  if (settleWait > 0) await page.waitForTimeout(settleWait);
  return page;
}

async function resolveCaptureTarget(page, selector) {
  if (!selector) return { handle: page, isElement: false };
  const el = await page.$(selector);
  if (!el || !(await el.isVisible())) {
    throw new Error(`Requested capture window_selector '${selector}' was not found or is not visible on the page.`);
  }
  return { handle: el, isElement: true };
}

function buildStepGridMs(maxEndMs, fps = 30, maxCapMs = null) {
  const naturalEnd = Math.max(0, Number.isFinite(maxEndMs) ? maxEndMs : 0);
  const hasCap = typeof maxCapMs === 'number' && Number.isFinite(maxCapMs) && maxCapMs > 0;
  const effectiveEnd = hasCap ? Math.min(maxCapMs, naturalEnd) : naturalEnd;
  const stepMs = 1000 / Math.max(1, fps);
  if (effectiveEnd <= 0) {
    return {
      stepsMs: [0, Math.round(stepMs), Math.round(2 * stepMs), Math.round(3 * stepMs)],
      truncated: false,
    };
  }
  const grid = [];
  for (let t = 0; t <= effectiveEnd + 0.5; t += stepMs) {
    grid.push(Math.round(t));
  }
  const last = Math.round(effectiveEnd);
  if (grid[grid.length - 1] !== last) grid.push(last);
  return {
    stepsMs: Array.from(new Set(grid)).sort((a, b) => a - b),
    truncated: effectiveEnd < naturalEnd,
  };
}

function resetInteractionOutputDir(outDir) {
  if (fs.existsSync(outDir)) {
    for (const entry of fs.readdirSync(outDir)) {
      if (entry.endsWith('.png') || entry === 'motion.json' || entry === 'input_events.jsonl') {
        fs.rmSync(path.join(outDir, entry), { force: true });
      }
    }
  } else {
    fs.mkdirSync(outDir, { recursive: true });
  }
}

async function captureInteractionInput(page, input, outDir, windowSelector, cliMaxMs = null) {
  resetInteractionOutputDir(outDir);
  const fps = typeof input.fps === 'number' ? input.fps : 30;
  const maxCapMs = typeof cliMaxMs === 'number' && Number.isFinite(cliMaxMs)
    ? cliMaxMs
    : (typeof input.max_ms === 'number' ? input.max_ms : null);

  const beforeTarget = await resolveCaptureTarget(page, input.window_selector || windowSelector);
  await beforeTarget.handle.screenshot({ path: path.join(outDir, 'before.png') });

  const tInputSec = Number(process.hrtime.bigint()) / 1e9;
  let inputClass = 'pointer';
  let targetDesc = '';
  if (input.key) {
    inputClass = 'keys';
    targetDesc = `key:${input.key}`;
    await page.keyboard.press(input.key);
  } else if (input.click) {
    inputClass = 'pointer';
    targetDesc = `click:${input.click}`;
    await page.click(input.click);
  } else {
    throw new Error(`Interaction input '${input.id}' requires either 'click' or 'key'.`);
  }

  const eventLine = JSON.stringify({
    t: Number(tInputSec.toFixed(6)),
    phase: input.phase || 'test',
    class: inputClass,
    path: 'browser',
    target: targetDesc,
    result: 'ok',
  });
  fs.writeFileSync(path.join(outDir, 'input_events.jsonl'), `${eventLine}\n`, 'utf8');

  const animInfo = await page.evaluate(() => {
    void document.documentElement.getBoundingClientRect();
    const finite = document.getAnimations().filter((a) => {
      const timing = a.effect && a.effect.getComputedTiming ? a.effect.getComputedTiming() : null;
      return timing && Number.isFinite(timing.endTime) && Number(timing.endTime) > 0;
    });
    finite.forEach((a) => a.pause());
    window.__autoRefineFiniteAnims = finite;
    const animations = finite.map((a) => {
      const timing = a.effect.getComputedTiming();
      const el = a.effect && a.effect.target ? a.effect.target : null;
      const tag = el && el.tagName ? el.tagName.toLowerCase() : 'element';
      const label = el ? (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 48) : '';
      return {
        type: a.constructor && a.constructor.name ? a.constructor.name : 'Animation',
        property: a.transitionProperty || a.animationName || null,
        target_tag: tag,
        target_label: label,
        duration_ms: Number(timing.duration) || 0,
        delay_ms: Number(timing.delay) || 0,
        end_time_ms: Number(timing.endTime) || 0,
        easing: timing.easing || 'linear',
      };
    });
    const maxEndMs = animations.reduce((acc, item) => Math.max(acc, item.end_time_ms), 0);
    return { animations, maxEndMs };
  });

  const gridObj = Array.isArray(input.steps_ms) && input.steps_ms.length > 0
    ? { stepsMs: input.steps_ms, truncated: false }
    : buildStepGridMs(animInfo.maxEndMs, fps, maxCapMs);
  const stepsMs = gridObj.stepsMs;

  const frameFiles = ['before.png'];
  for (const ms of stepsMs) {
    await page.evaluate(async (targetMs) => {
      (window.__autoRefineFiniteAnims || []).forEach((a) => {
        a.currentTime = targetMs;
      });
      void document.documentElement.getBoundingClientRect();
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }, ms);
    const stepTarget = await resolveCaptureTarget(page, input.window_selector || windowSelector);
    const fname = `t_${String(ms).padStart(4, '0')}ms.png`;
    await stepTarget.handle.screenshot({ path: path.join(outDir, fname) });
    frameFiles.push(fname);
  }

  await page.evaluate(() => {
    (window.__autoRefineFiniteAnims || []).forEach((a) => {
      try {
        a.finish();
      } catch (_e) {
        // ignore already finished animation
      }
    });
  });
  await page.waitForTimeout(150);
  const settledTarget = await resolveCaptureTarget(page, input.window_selector || windowSelector);
  await settledTarget.handle.screenshot({ path: path.join(outDir, 'settled.png') });
  frameFiles.push('settled.png');

  const motionPayload = {
    input_id: input.id,
    input: { click: input.click || null, key: input.key || null },
    fps,
    max_end_time_ms: animInfo.maxEndMs,
    truncated: gridObj.truncated,
    steps_ms: stepsMs,
    frames: frameFiles,
    animations: animInfo.animations,
  };
  fs.writeFileSync(path.join(outDir, 'motion.json'), `${JSON.stringify(motionPayload, null, 2)}\n`, 'utf8');
  return motionPayload;
}

async function collectPageInventory(page) {
  return page.evaluate(() => {
    const headings = Array.from(document.querySelectorAll('h1, h2, h3, [role="heading"]'))
      .map((el) => (el.innerText || el.textContent || '').trim())
      .filter(Boolean);

    const allVisibleControls = Array.from(
      document.querySelectorAll('button, a[href], input, select, textarea, [role="button"], [role="tab"], [role="menuitem"], [role="switch"], [role="checkbox"]')
    ).filter((el) => {
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return false;
      const st = window.getComputedStyle(el);
      if (st.visibility === 'hidden' || st.visibility === 'collapse' || Number(st.opacity) === 0) return false;
      return true;
    });

    const controlsTotal = allVisibleControls.length;
    const controls = allVisibleControls.slice(0, 200).map((el) => ({
      tag: el.tagName.toLowerCase(),
      role: el.getAttribute('role') || el.tagName.toLowerCase(),
      label: (
        el.getAttribute('aria-label') ||
        el.getAttribute('placeholder') ||
        el.innerText ||
        el.getAttribute('value') ||
        ''
      )
        .trim()
        .replace(/\s+/g, ' ')
        .slice(0, 80),
    }));

    const nativeHints = [];
    const hintAttrs = ['data-appkit', 'data-uikit', 'data-swiftui', 'data-native', 'data-component'];
    for (const attr of hintAttrs) {
      for (const el of document.querySelectorAll(`[${attr}]`)) {
        nativeHints.push({
          attribute: attr,
          value: el.getAttribute(attr),
          text_preview: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80),
        });
      }
    }
    return {
      title: document.title || '',
      headings,
      controls_total: controlsTotal,
      controls_truncated: controlsTotal > 200,
      controls,
      native_hints: nativeHints,
    };
  });
}

async function main() {
  const argv = process.argv.slice(2);
  if (argv.includes('-h') || argv.includes('--help')) {
    console.log(HELP);
    return;
  }
  const args = parseArgs(argv);
  if (args.printLockedUrl) {
    console.log(resolveValidatedHtmlUrl(args.htmlOverride, process.cwd(), args.sessionDir));
    return;
  }
  const specAbs = path.resolve(args.specPath);
  const specDir = path.dirname(specAbs);
  const spec = JSON.parse(fs.readFileSync(specAbs, 'utf8'));
  const outRoot = path.resolve(args.outDir);

  resolveValidatedHtmlUrl(args.htmlOverride || spec.html, specDir, args.sessionDir);
  for (const sid of Object.keys(spec.scenarios || {})) {
    assertSafeSlug(sid, 'scenario_id');
  }
  if (args.scenario !== 'all') {
    assertSafeSlug(args.scenario, '--scenario');
  }
  for (const c of spec.cases || []) {
    assertSafeSlug(c.id, 'case.id');
    if (c.scenario) assertSafeSlug(c.scenario, 'case.scenario');
    for (const inp of c.inputs || []) {
      assertSafeSlug(inp.id, 'input.id');
    }
  }

  fs.mkdirSync(outRoot, { recursive: true });
  const mode = (args.mode || spec.mode || (Array.isArray(spec.cases) ? 'interaction' : 'static')).toLowerCase();
  const { chromium } = await loadPlaywright();
  const browser = await launchChromiumBrowser(chromium);

  try {
    if (mode === 'inventory') {
      const scenarioIds = Object.keys(spec.scenarios || {});
      const targets = scenarioIds.length > 0 ? scenarioIds : ['default'];
      const perScenario = {};
      for (const sid of targets) {
        const cleanSid = assertSafeSlug(sid, 'scenario_id');
        const page = await openPreparedPage(
          browser, spec, specDir, cleanSid, args.htmlOverride, args.sessionDir
        );
        if (spec.window_selector) {
          await resolveCaptureTarget(page, spec.window_selector);
        }
        perScenario[cleanSid] = await collectPageInventory(page);
        await page.close();
      }
      const invPath = path.join(outRoot, 'inventory.json');
      assertContainedPath(outRoot, invPath);
      fs.writeFileSync(invPath, `${JSON.stringify({ scenarios: perScenario }, null, 2)}\n`, 'utf8');
      console.log(JSON.stringify({ mode: 'inventory', inventory: invPath, scenario_count: targets.length }));
    } else if (mode === 'static') {
      const allIds = Object.keys(spec.scenarios || {});
      const ids = args.scenario === 'all' ? (allIds.length > 0 ? allIds : ['default']) : [args.scenario];
      const captured = [];
      for (const sid of ids) {
        const cleanSid = assertSafeSlug(sid, 'scenario_id');
        const page = await openPreparedPage(
          browser, spec, specDir, cleanSid, args.htmlOverride, args.sessionDir
        );
        const sel = (spec.scenario_selectors && spec.scenario_selectors[cleanSid]) || spec.window_selector || null;
        const target = await resolveCaptureTarget(page, sel);
        const pngPath = path.join(outRoot, `${cleanSid}.png`);
        const txtPath = path.join(outRoot, `${cleanSid}.txt`);
        assertContainedPath(outRoot, pngPath);
        assertContainedPath(outRoot, txtPath);
        await target.handle.screenshot({ path: pngPath });
        const visibleText = target.isElement
          ? await target.handle.evaluate((n) => n.innerText || '')
          : await page.evaluate(() => (document.body ? document.body.innerText : ''));
        fs.writeFileSync(txtPath, visibleText, 'utf8');
        captured.push({ scenario_id: cleanSid, png: pngPath, txt: txtPath, scoped_to_window: target.isElement });
        await page.close();
      }
      console.log(JSON.stringify({ mode: 'static', out_dir: outRoot, captured }));
    } else if (mode === 'interaction') {
      const cases = spec.cases || [];
      const summary = [];
      for (const c of cases) {
        if (args.scenario !== 'all' && c.id !== args.scenario && c.scenario !== args.scenario) continue;
        const page = await openPreparedPage(browser, spec, specDir, c.scenario, args.htmlOverride, args.sessionDir);
        for (const input of c.inputs || []) {
          const caseOut = path.join(outRoot, c.id, input.id);
          assertContainedPath(outRoot, caseOut);
          const motion = await captureInteractionInput(
            page, input, caseOut, c.window_selector || spec.window_selector, args.maxMs
          );
          summary.push({
            case_id: c.id,
            input_id: input.id,
            out_dir: caseOut,
            animation_count: motion.animations.length,
            max_end_time_ms: motion.max_end_time_ms,
            truncated: motion.truncated,
            frame_count: motion.frames.length,
          });
        }
        await page.close();
      }
      console.log(JSON.stringify({ mode: 'interaction', out_dir: outRoot, results: summary }));
    } else {
      throw new Error(`Unsupported mode '${mode}'; expected static, interaction, or inventory.`);
    }
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
