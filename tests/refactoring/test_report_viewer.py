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
            const search = page.getByRole("searchbox");
            const issues = page.getByRole("button", {name: /toolbar|Date label/});
            const steps = page.getByRole("complementary", {name: "Exploration Steps"});
            async function checkIssue(title, position, count, action) {
              assert.equal(await main.getByRole("article").getByRole("heading").innerText(), title);
              assert(await main.getByText(position, {exact: true}).isVisible());
              await button("Steps (" + count + ")").click();
              const highlighted = steps.getByRole("listitem").filter({hasText: "Issue Step"});
              assert((await highlighted.innerText()).includes(action));
              await steps.getByRole("button", {name: "Toggle exploration steps panel"}).click();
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
            await button(/^Steps$/).click();
            assert(await steps.getByText("No active path").isVisible());
            await steps.getByRole("button", {name: "Toggle exploration steps panel"}).click();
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
        env = command_env()
        proc = subprocess.run(["node", "-e", script, report], env=env, capture_output=True, text=True, timeout=30)
        if not env.get("PLAYWRIGHT_EXECUTABLE_PATH") and "Executable doesn't exist" in proc.stderr:
            self.skipTest("Playwright Chromium is unavailable")
        self.assertEqual(proc.returncode, 0, proc.stderr)
