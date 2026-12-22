import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// app.js exports nothing -- it is one browser script -- so the only way to pin
// its wiring from a test is to read it. That is already how app-syntax.test.js
// treats this file.
//
// Worth pinning because adding a question is not one edit but several, in
// places far apart, and missing any single one fails quietly: the control is
// simply absent, or present and ignored. These two in particular are options
// inside stages that already run, NOT stage gates like bioemu_use, so they must
// stay out of the stage-range and node-scope machinery.
const source = readFileSync(new URL("../app.js", import.meta.url), "utf8");

for (const id of ["ligandmpnn_use", "bioemu_v2"]) {
  test(`${id} is wired into every place a question needs to be`, () => {
    assert.ok(source.includes(`  ${id}: {`), "needs an entry in the question metadata map");
    assert.ok(
      new RegExp(`const ANSWER_BOOL_KEYS = new Set\\(\\[[^\\]]*"${id}"`, "s").test(source),
      "needs to be a boolean, or it renders as a text box"
    );
    assert.ok(
      new RegExp(`const SETUP_EXPERT_QUESTION_IDS = new Set\\(\\[[^\\]]*"${id}"`, "s").test(source),
      "needs to be an expert question, or it never reaches the advanced step"
    );
    assert.ok(source.includes(`id: "${id}",`), "needs to be pushed into at least one question list");
  });
}

test("the advanced step offers BioEmu2 everywhere it offers BioEmu", () => {
  // Question-list entries carry a labelKey; the options card renders its own
  // switches through renderBooleanField. Count the two kinds separately, or a
  // card switch masks a missing question (which is what caught the gap here).
  const listed = (id) => source.match(new RegExp(`id: "${id}",\\n\\s*labelKey:`, "g")) ?? [];
  assert.equal(listed("bioemu_v2").length, listed("bioemu_use").length);

  const carded = (id) => source.match(new RegExp(`renderBooleanField\\(\\{\\n\\s*id: "${id}",`, "g")) ?? [];
  assert.equal(carded("bioemu_v2").length, carded("bioemu_use").length);
  assert.equal(carded("ligandmpnn_use").length, 1);
});

test("neither option is treated as a stage gate", () => {
  // bioemu_use gates whether a stage runs, so it appears in stage-range and
  // workflow-node logic. These two must not: they are options within stages
  // that already run, and copying bioemu_use would miscompute stage ranges.
  for (const id of ["ligandmpnn_use", "bioemu_v2"]) {
    assert.ok(
      !source.includes(`stageRangeIncludes(startFrom, stopAfter, "${id}")`),
      `${id} must not gate a stage range`
    );
    assert.ok(
      !source.includes(`clearWorkflowStudioStageFields(answers, "${id}"`),
      `${id} must not be a workflow-studio stage`
    );
  }
});

test("both options carry Korean and English text", () => {
  for (const key of ["question.ligandmpnnUse", "question.bioemuV2"]) {
    for (const suffix of [".label", ".help"]) {
      const hits = source.match(new RegExp(`"${key.replace(".", "\\.")}${suffix.replace(".", "\\.")}":`, "g")) ?? [];
      assert.equal(hits.length, 2, `${key}${suffix} needs one en and one ko string, found ${hits.length}`);
    }
  }
});

// PLACER is not a stage of pipeline.run: it is a separate tool that needs a
// structure already holding a ligand in its own chain. A design run's outputs
// have no such chain, so a switch inside the pipeline form would have nothing
// to act on. It gets a run mode instead, the way af2 and diffdock do.
test("PLACER is a run mode of its own, wired like the other standalone tools", () => {
  assert.ok(
    source.includes('{ labelKey: "runmode.placer", value: "placer" }'),
    "needs to be offered in the run-mode picker"
  );
  assert.ok(
    /STANDALONE_RUN_MODE_VALUES = new Set\(\[[^\]]*"placer"/.test(source),
    "needs to count as a standalone mode, or the pipeline preflight runs against it"
  );
  assert.ok(
    source.includes('toolName = "pipeline.placer";'),
    "needs to dispatch to its own tool, not pipeline.run"
  );
  assert.ok(
    source.includes('resumeToolName = "pipeline.placer";'),
    "a resumed PLACER run must go back to the same tool"
  );
  assert.ok(
    source.includes('placer: ["placer", "done"]'),
    "needs a progress plan, or the run shows no stages"
  );
});

test("the PLACER form asks for what makes its numbers mean anything", () => {
  const block = source.slice(
    source.indexOf('if (mode === "placer") {'),
    source.indexOf('if (mode === "diffdock") {', source.indexOf('if (mode === "placer") {'))
  );
  for (const id of ["target_input", "placer_ligand", "placer_n_samples", "placer_prmsd_cutoff", "placer_rerank"]) {
    assert.ok(block.includes(`id: "${id}",`), `the PLACER form needs ${id}`);
  }
  // Without a named ligand PLACER picks one at random each iteration, and the
  // scores stop meaning anything -- so it is required, not optional.
  const ligand = block.slice(block.indexOf('id: "placer_ligand",'));
  assert.match(ligand.slice(0, 200), /required: true/);
});

test("PLACER's numeric answers are parsed as numbers", () => {
  // Left as strings, prmsd_cutoff would reach the backend as "2" and the
  // comparison against it would be a string comparison.
  assert.ok(/ANSWER_INT_KEYS = new Set\(\[[^\]]*"placer_n_samples"/s.test(source));
  assert.ok(/ANSWER_FLOAT_KEYS = new Set\(\[[^\]]*"placer_prmsd_cutoff"/s.test(source));
});

test("PLACER's rank-by choice is buttons, not a text box", () => {
  // The form has no select widget. As free text a typo would fall through to
  // the default while the user believed they had changed it.
  assert.ok(source.includes('if (q.id === "placer_rerank")'));
  for (const v of ["prmsd", "plddt", "plddt_pde"]) {
    assert.ok(source.includes(`value: "${v}" }`), `missing the ${v} choice`);
  }
});

test("PLACER carries Korean and English text", () => {
  for (const key of ["runmode.placer", "run.label.placer", "question.placerLigand.label", "question.placerCutoff.label"]) {
    const hits = source.match(new RegExp(`"${key.replace(/\./g, "\\.")}":`, "g")) ?? [];
    assert.equal(hits.length, 2, `${key} needs one en and one ko string, found ${hits.length}`);
  }
});
