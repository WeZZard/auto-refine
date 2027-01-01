"""Exercise navigation and comparison in a running, offline report."""

from __future__ import annotations

import os
import subprocess
import unittest

from _autorefine.report import ReportBuilder, render_offline_html
from tests.support.files import make_temp_dir, write_text
from tests.support.media import make_png
from tests.support.processes import command_env


class OfflineReportViewerTests(unittest.TestCase):
    def test_search_keeps_the_issue_card_navigation_and_steps_in_sync(self) -> None:
        tmp = make_temp_dir(self)
        make_png(os.path.join(tmp, "before.png"), "red")
        make_png(os.path.join(tmp, "after.png"), "green")
        toolbar = {
            "defect_id": "toolbar", "category": "static", "status": "fixed",
            "before": {"frame_rel": "before.png"}, "after": {"frame_rel": "after.png"},
        }
        launch = {"action": "Open mail", "from_screen": "entry", "to_screen": "inbox"}
        paths, rounds = ReportBuilder.build_rounds_and_enrich([
            {
                "path_id": "inbox", "title": "Read mail", "steps": [launch],
                "defects": [
                    {**toolbar, "path_id": "inbox", "title": "Inbox toolbar", "step_index": 1},
                    {"defect_id": "date", "path_id": "inbox", "title": "Date label",
                     "category": "static", "status": "open", "before": {}, "after": {}},
                ],
            },
            {
                "path_id": "compose", "title": "Write mail",
                "steps": [launch, {"action": "New message", "from_screen": "inbox", "to_screen": "editor"}],
                "defects": [{**toolbar, "path_id": "compose", "title": "Compose toolbar", "step_index": 2}],
            },
        ])
        report = write_text(os.path.join(tmp, "index.html"), render_offline_html({
            "paths": paths, "rounds": rounds,
            "stats": {"paths_total": 2, "paths_passed": 1, "screens_total": 3, "defects_total": 3, "defects_fixed": 2},
        }))
        script = r"""
        const assert = require("node:assert/strict");
        const {pathToFileURL} = require("node:url");
        const {chromium} = require("playwright");
        (async () => {
          const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH});
          try {
            const page = await browser.newPage({offline: true, viewport: {width: 1150, height: 850}});
            page.setDefaultTimeout(3000);
            await page.goto(pathToFileURL(process.argv[1]).href);
            const main = page.getByRole("main");
            const button = name => main.getByRole("button", {name});
            const tab = name => page.getByRole("tab", {name}).click();
            const search = page.getByPlaceholder("Search issues...");
            const issues = page.getByRole("button", {name: /toolbar|Date label/});
            const steps = page.getByRole("complementary", {name: "Exploration Steps"});
            async function checkIssue(title, position, count, action) {
              assert.equal(await main.getByRole("article").getByRole("heading").innerText(), title);
              assert(await main.getByText(position, {exact: true}).isVisible());
              await page.getByRole("button", {name: "Show right panel"}).click();
              assert.equal(await steps.getByRole("listitem").count(), count);
              const highlighted = steps.getByRole("listitem").filter({hasText: "Issue Step"});
              assert((await highlighted.innerText()).includes(action));
              await page.getByRole("button", {name: "Hide right panel"}).click();
            }

            await tab("All Issues");
            await issues.filter({hasText: "Compose toolbar"}).click();

            // Observe intermediate results and clearing through the real keyboard path.
            await search.click();
            async function checkSearch(query, matches) {
              assert.equal(await search.inputValue(), query);
              assert(await search.evaluate(el => el === document.activeElement));
              assert.equal(await issues.count(), matches);
              assert.equal(await main.getByRole("article").getByRole("heading").innerText(), "Compose toolbar");
              assert(await main.getByText(matches + " of " + matches, {exact: true}).isVisible());
              assert(await button("Next").isDisabled());
            }
            await page.keyboard.type("  T");
            await checkSearch("  T", 3);
            await page.keyboard.press("Shift+KeyO");
            await checkSearch("  TO", 2);
            assert.equal(await issues.filter({hasText: "Date label"}).count(), 0);
            await page.keyboard.type("OLBAR  ");
            await checkSearch("  TOOLBAR  ", 2);
            await page.keyboard.press("Escape");
            await checkSearch("", 3);

            // Count reads during one event without depending on the viewer's internal functions.
            const reads = await search.evaluate(input => {
              input.value = "  TOOLBAR  ";
              const value = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
              let reads = 0;
              Object.defineProperty(input, "value", {...value, get() { reads++; return value.get.call(this); }});
              input.dispatchEvent(new Event("input", {bubbles: true}));
              delete input.value;
              return reads;
            });
            await checkIssue("Compose toolbar", "2 of 2", 2, "New message");
            assert.equal(await issues.count(), 2);
            assert(await button("Next").isDisabled());
            await button("Side-by-Side").click();
            assert.equal(await main.getByRole("slider").count(), 0);
            await checkIssue("Compose toolbar", "2 of 2", 2, "New message");
            await search.fill("inbox");
            await checkIssue("Inbox toolbar", "1 of 1", 1, "Open mail");
            assert(await main.getByRole("slider").isVisible());

            await page.getByRole("combobox", {name: "Filter by status"}).selectOption("open");
            assert(await main.getByText("No issues match the current filters.").isVisible());
            assert.equal(await issues.count(), 0);
            await page.getByRole("button", {name: "Show right panel"}).click();
            assert(await steps.getByText("No active path").isVisible());
            await page.getByRole("button", {name: "Hide right panel"}).click();
            await button("Reset Filters").click();
            assert.equal(await search.inputValue(), "");
            assert.equal(await issues.count(), 3);
            await checkIssue("Inbox toolbar", "1 of 3", 1, "Open mail");
            await tab("By Round");
            await button("Next").click();
            await checkIssue("Compose toolbar", "2 of 2", 2, "New message");
            await tab("By Path");
            await button("Prev").click();
            assert(await main.getByRole("heading", {name: "Read mail"}).isVisible());
            assert.equal(reads, 1, "A single search input should read the query once");
          } finally { await browser.close(); }
        })();
        """
        self.run_viewer(script, report)

    def test_map_selection_and_session_quality_leave_review_unchanged_until_open(self) -> None:
        tmp = make_temp_dir(self)
        make_png(os.path.join(tmp, "inbox.png"), "green")
        paths, rounds = ReportBuilder.build_rounds_and_enrich([
            {
                "path_id": pid, "title": title, "entry_screen": start, "focus_screen": end,
                "steps": [{"action": title, "from_screen": start, "to_screen": end}], "defects": [],
            }
            for pid, title, start, end in [
                ("compose", "New message", "inbox", "editor"),
                ("reply", "Reply to sender", "inbox", "editor"),
                ("back", "Close editor", "editor", "inbox"),
                ("draft", "Save a draft", "editor", "editor"),
            ]
        ])
        model = {
            "root_screen": "inbox", "paths": paths, "rounds": rounds,
            "screens": [
                {"screen_id": "inbox", "title": "Inbox", "entrance_frame_rel": "inbox.png"},
                {"screen_id": "editor", "title": "Editor"},
            ],
            "stats": {"paths_total": 4, "paths_passed": 3, "screens_total": 2, "defects_total": 0, "defects_fixed": 0},
            "source_context": {
                "completion_status": "incomplete",
                "quality": {
                    "total": 2, "passed": 0, "items": [
                        {"edge_id": "reply", "status": "FAIL", "note": "The subject is clipped."},
                        {"edge_id": "draft", "status": "pending"},
                    ],
                    "judge_agreement": {"initial_agreements": 1, "judged_with_two_judges": 1},
                },
                "behavior_summary": {"total": 1, "implemented_count": 0},
                "behaviors": [{"edge_id": "reply", "title": "Recipient filled", "status": "missing"}],
            },
        }
        html = ReportBuilder._add_source_ui(render_offline_html(model), model["source_context"], embedded=True)
        report = write_text(os.path.join(tmp, "index.html"), html)
        script = r"""
        const assert = require("node:assert/strict");
        const {pathToFileURL} = require("node:url");
        const {chromium} = require("playwright");
        (async () => {
          const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH});
          try {
            const errors = [];
            for (const mobile of [false, true]) {
              const page = await browser.newPage({
                offline: true, viewport: {width: mobile ? 390 : 1450, height: 840}, isMobile: mobile, hasTouch: mobile,
              });
              page.on("pageerror", error => errors.push(error.message));
              page.setDefaultTimeout(3000);
              await page.goto(pathToFileURL(process.argv[1]).href);
              const byId = id => page.locator("#" + id);
              const review = byId("stage-review-content");
              const before = await review.innerText();
              const inspector = page.getByRole("complementary", {name: "Map inspector"});
              const summary = byId("inspector-summary");
              const vp = byId("map-viewport");
              assert(!before.includes("Build Quality"));
              assert.equal(await byId("stage-topbar").getByRole("button", {includeHidden: true}).count(), 2);
              if (mobile) await byId("dock-picker").click();
              await byId("session-quality").click();
              const dialog = page.getByRole("dialog", {name: "Build Quality and Source Fidelity"});
              assert.match(await dialog.innerText(), /1 failed · 1 pending/);
              assert.match(await dialog.innerText(), /1 of 1 quality checks/);
              await dialog.getByText("Failed checks (1)").click();
              await dialog.getByText("Reply to sender", {exact: false}).first().click();
              assert(await dialog.getByText("The subject is clipped.").isVisible());
              await page.keyboard.press("Escape");
              if (mobile) await byId("sheet-close-btn").click();
              assert.equal(await review.innerText(), before);

              if (mobile) {
                await byId("dock-map").tap();
              } else {
                await byId("map-expand-btn").click();
                await byId("right-panel-toggle").click();
                assert(!await inspector.isVisible());
              }
              const inbox = vp.getByRole("button", {name: "Inbox", exact: true});
              if (mobile) await inbox.tap(); else await inbox.click();
              assert.equal(await summary.getByRole("heading").innerText(), "Inbox");
              await summary.locator("img").evaluate(el => el.decode());
              const panel = await inspector.boundingBox();
              const map = await vp.boundingBox();
              if (mobile) {
                assert(panel.width === 390 && panel.y > map.height / 2);
                const grip = await byId("inspector-grip").boundingBox();
                await page.mouse.move(190, grip.y + 10);
                await page.mouse.down();
                await page.mouse.move(190, grip.y + 70);
                await page.mouse.up();
                assert(!await inspector.isVisible());
              } else {
                assert(panel.x >= map.x + map.width - 1);
                assert.equal(await inbox.getAttribute("aria-pressed"), "true");
                await byId("right-panel-toggle").click();
                await byId("right-panel-toggle").click();
                assert(await summary.locator("img").isVisible());
                // Wait for the resized canvas to fit before starting a wheel gesture.
                await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
                const matrix = () => byId("map-stage-transform").evaluate(el => {
                  const m = el.getScreenCTM();
                  return [m.a, m.e, m.f];
                });
                const [s, x, y] = await matrix();
                const px = Math.round(map.x + 200), py = Math.round(map.y + 200);
                const wheel = opts => vp.dispatchEvent("wheel", {clientX: px, clientY: py, ...opts});
                await wheel({deltaX: 22, deltaY: 30});
                const [s1, x1, y1] = await matrix();
                assert.equal(s1, s);
                assert(Math.abs(x1 - x + 22) < .01 && Math.abs(y1 - y + 30) < .01, JSON.stringify({x,y,x1,y1}));
                await wheel({deltaY: -60, shiftKey: true});
                const [s2, x2, y2] = await matrix();
                assert(s2 > s1);
                assert(Math.abs((px-x1)/s1 - (px-x2)/s2) < .01 && Math.abs((py-y1)/s1 - (py-y2)/s2) < .01);
                await wheel({deltaX: 60, shiftKey: true});
                assert(Math.abs((await matrix())[0] - s1) < .01);
              }
              for (const path of await vp.locator(".map-edge-hit").all()) {
                const {x,y,d} = await path.evaluate(el => {
                  const p = el.getPointAtLength(el.getTotalLength()/2).matrixTransform(el.getScreenCTM());
                  return {x:p.x, y:p.y, d:el.getAttribute("d")};
                });
                assert.match(d, / C /);
                if (mobile) await page.touchscreen.tap(x, y);
                else await page.mouse.click(x, y);
                assert.equal(await path.locator("..").getAttribute("aria-pressed"), "true");
                assert(await summary.getByText("Open Path", {exact: false}).isVisible());
              }
              const search = page.getByRole("searchbox", {name: "Find a scene or path"});
              await search.fill("reply");
              await search.press("Enter");
              assert.match(await summary.innerText(), /Reply to sender/);
              await summary.getByRole("button", {name: "Previous path"}).click();
              assert.match(await summary.innerText(), /New message/);
              await summary.getByRole("button", {name: "Next path"}).click();
              await byId(mobile ? "dock-map-back" : "nav-map-btn").click();
              assert.equal(await review.innerText(), before);
              await byId(mobile ? "dock-map" : "nav-map-btn").click();
              await byId("open-inspected-path").click();
              assert(await review.getByRole("heading", {name: "Reply to sender"}).isVisible());
              assert(!await vp.isVisible());
              assert(!await inspector.isVisible());
              await page.close();
            }
            assert.deepEqual(errors, []);
          } finally { await browser.close(); }
        })();
        """
        self.run_viewer(script, report)

    def test_journey_round_opens_all_paths_and_distinguishes_repeated_steps(self) -> None:
        tmp = make_temp_dir(self)
        paths = [
            {"path_id": "open", "title": "Open once", "steps": [{"step_index": 1, "edge_id": "open", "action": "Open"}]},
            {"path_id": "repeat", "title": "Open twice", "steps": [
                {"step_index": 1, "edge_id": "open", "action": "Open"},
                {"step_index": 2, "edge_id": "close", "action": "Close"},
                {"step_index": 3, "edge_id": "open", "action": "Open"},
            ]},
        ]
        journeys = [{**p, "implementation_iterations": 2} for p in paths]
        paths, rounds = ReportBuilder.build_rounds_and_enrich(
            [{**path, "defects": []} for path in paths],
            state_data={"rounds": [{
                "round_id": "r1", "status": "fail", "journeys": journeys, "step_count": 4,
                "path_ids": ["open", "repeat"],
                "builds": [{"id": "b2", "status": "failed", "passed": 1, "failed": 1, "total": 2}],
                "step_results": {
                    "open:1": {"status": "passed"}, "repeat:1": {"status": "passed"},
                    "repeat:2": {"status": "passed"}, "repeat:3": {"status": "failed", "attempts": 2},
                },
            }]},
        )
        report = write_text(os.path.join(tmp, "index.html"), render_offline_html({
            "paths": paths, "rounds": rounds,
            "stats": {"paths_total": 2, "paths_passed": 1, "screens_total": 2, "defects_total": 0, "defects_fixed": 0},
        }))
        script = r"""
        const assert = require("node:assert/strict");
        const {pathToFileURL} = require("node:url");
        const {chromium} = require("playwright");
        (async () => {
          const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH});
          try {
            const page = await browser.newPage({offline: true, viewport: {width: 1150, height: 850}});
            const errors = [];
            page.on("pageerror", e => errors.push(e.message));
            page.setDefaultTimeout(3000);
            await page.goto(pathToFileURL(process.argv[1]).href);
            const main = page.getByRole("main");
            assert(await main.getByRole("heading", {name: "Round 1 · 2 paths · 4 steps"}).isVisible());
            assert(await main.getByText("Build b2", {exact: true}).isVisible());
            await page.getByRole("button", {name: "Show right panel"}).click();
            const steps = page.getByRole("complementary", {name: "Exploration Steps"});
            assert.equal(await steps.locator("summary").count(), 2);
            const repeat = steps.locator("details").filter({hasText: "Open twice"});
            assert.match(await repeat.locator("summary").innerText(), /2\/3 steps passed/);
            await repeat.locator("summary").click();
            const rows = repeat.getByRole("listitem");
            await rows.nth(2).waitFor();
            assert.match(await rows.nth(0).innerText(), /Open[\s\S]*Passed/);
            assert.match(await rows.nth(2).innerText(), /Open[\s\S]*failed · 2 attempts/i);
            assert.deepEqual(errors, []);
          } finally { await browser.close(); }
        })();
        """
        self.run_viewer(script, report)

    def run_viewer(self, script: str, report: str) -> None:
        env = command_env()
        proc = subprocess.run(["node", "-e", script, report], env=env, capture_output=True, text=True, timeout=30)
        if not env.get("PLAYWRIGHT_EXECUTABLE_PATH") and "Executable doesn't exist" in proc.stderr:
            self.skipTest("Playwright Chromium is unavailable")
        self.assertEqual(proc.returncode, 0, proc.stderr)
