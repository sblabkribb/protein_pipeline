import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// The Workflow Review Gate only draws when the run has a workflow plan, and a
// plan is only built when a run is adopted. Picking a run from the list adopts
// it, but a run you have just launched becomes the current run without ever
// being picked, so its gate stayed hidden until the page was reloaded and the
// run was adopted on load. These tests pin the poll cycle doing that adoption,
// because the fault is invisible in the markup: the panel is simply absent.
const source = readFileSync(new URL("../app.js", import.meta.url), "utf8");

function body(name) {
  const start = source.indexOf(`async function ${name}(`);
  assert.ok(start >= 0, `${name} must exist`);
  const next = source.indexOf("\nasync function ", start + 10);
  const plain = source.indexOf("\nfunction ", start + 10);
  const end = Math.min(next < 0 ? source.length : next, plain < 0 ? source.length : plain);
  return source.slice(start, end);
}

test("the poll cycle makes sure the run has a plan before reading its status", () => {
  const cycle = body("pollCurrentRun");
  assert.match(cycle, /ensureWorkflowPlanLoadedForRun\(runId\)/);
  assert.ok(
    cycle.indexOf("ensureWorkflowPlanLoadedForRun") < cycle.indexOf("pollStatus(runId)"),
    "the plan has to be there before the status render reads it, or the gate waits a whole cycle"
  );
});

test("a run that already has a plan costs nothing", () => {
  const fn = body("ensureWorkflowPlanLoadedForRun");
  assert.match(fn, /if \(workflowPlanForRunId\(key\)\) return;/);
});

test("a run with nothing to adopt is only asked about once", () => {
  // Without this the poll would hit the server every five seconds for every
  // run that has no workflow session.
  const fn = body("ensureWorkflowPlanLoadedForRun");
  assert.match(fn, /workflowPlanAdoptionByRunId/);
  assert.ok(
    fn.indexOf("state.workflowPlanAdoptionByRunId[key] = true") <
      fn.indexOf("adoptWorkflowStudioSessionFromRun"),
    "the attempt must be recorded before the call, or two polls race into two calls"
  );
});

test("adopting in the background never switches the session the user is on", () => {
  const fn = body("ensureWorkflowPlanLoadedForRun");
  assert.match(fn, /adoptWorkflowStudioSessionFromRun\(key, \{ activate: false \}\)/);
});

test("the gate is redrawn once the plan arrives", () => {
  const fn = body("ensureWorkflowPlanLoadedForRun");
  assert.match(fn, /renderWorkflowReviewPanel\(state\.lastRunStatus\)/);
  assert.match(
    fn,
    /String\(state\.currentRunId \|\| ""\)\.trim\(\) === key/,
    "a late answer for a run the user has left must not redraw the panel"
  );
});

test("the gate still hides itself when there is no plan", () => {
  const start = source.indexOf("function renderWorkflowReviewPanel(");
  const fn = source.slice(start, start + 1200);
  assert.match(fn, /const plan = workflowPlanForRunId\(runId\);/);
  assert.match(fn, /if \(!plan\) \{[\s\S]*?classList\.add\("hidden"\)/);
});
