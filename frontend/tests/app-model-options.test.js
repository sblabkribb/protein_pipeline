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
      "needs to be a boolean, or its value is never parsed as one"
    );
    // Which control a question gets is decided by these two sets, not by
    // ANSWER_BOOL_KEYS. Out of them, a question falls through to the text
    // bucket and is drawn as a box containing the word "false".
    assert.ok(
      new RegExp(`const choiceQuestionIds = new Set\\(\\[[^\\]]*"${id}"`, "s").test(source),
      "needs to be a choice question, or it renders as a text box"
    );
    assert.ok(
      new RegExp(`const compactChoiceQuestionIds = new Set\\(\\[[^\\]]*"${id}"`, "s").test(source),
      "needs to be compact, or the option board never draws its switch"
    );
    // The board only draws questions belonging to the step on screen, and
    // these switches are declared in the workflow board beside RFD3 and
    // BioEmu. On the expert step the board would never find them.
    assert.ok(
      new RegExp(`const SETUP_WORKFLOW_QUESTION_IDS = new Set\\(\\[[^\\]]*"${id}"`, "s").test(source),
      "needs to be a workflow question, or its switch is never drawn"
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

test("every switch the option board draws has a question to draw", () => {
  // renderBooleanField looks its question up and returns quietly when there is
  // none, so a switch declared for a question that is not a compact choice
  // question on that step simply never appears -- no error, no control. That
  // is exactly how LigandMPNN and BioEmu2 reached users as text boxes reading
  // "false", with every other test passing. This holds for all of them.
  const ids = [...source.matchAll(/renderBooleanField\(\{\n\s*id: "([a-z0-9_]+)"/g)].map((m) => m[1]);
  assert.ok(ids.length >= 7, `expected the board's switches, found ${ids.length}`);
  for (const id of new Set(ids)) {
    assert.ok(
      new RegExp(`const compactChoiceQuestionIds = new Set\\(\\[[^\\]]*"${id}"`, "s").test(source),
      `${id} has a switch in the option board but is not a compact choice question`
    );
  }
});

test("PLACER's rerank is drawn as buttons, not as a text box", () => {
  // Its three buttons were written and never ran, for the same reason: the id
  // was in neither set. It stays out of the compact set on purpose -- three
  // choices read better on their own card, as the stage pickers do.
  assert.ok(
    /const choiceQuestionIds = new Set\(\[[^\]]*"placer_rerank"/s.test(source),
    "placer_rerank needs to be a choice question, or it renders as a text box"
  );
  assert.ok(
    !/const compactChoiceQuestionIds = new Set\(\[[^\]]*"placer_rerank"/s.test(source),
    "placer_rerank is not a boolean switch and does not belong in the option board"
  );
  assert.ok(
    source.includes('if (q.id === "placer_rerank") {'),
    "needs the branch that renders its buttons"
  );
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

test("PLACER's rank-by offers exactly the three scores the tool takes", () => {
  // Note what this does NOT check: that the branch ever runs. It did not, for
  // months, while this passed -- see the test above, which checks that.
  // As free text a typo falls through to the default while the user believes
  // they changed it.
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

test("every structure predictor the server accepts is offered in the UI", () => {
  // A predictor the server takes but the UI never shows is unreachable for
  // anyone who does not call the tool by hand.
  for (const value of ["colabfold", "af2", "esmfold", "boltz2"]) {
    assert.ok(
      source.includes(`value: "${value}" }`) || source.includes(`value="${value}"`),
      `the predictor ${value} is missing from the UI`,
    );
  }
  for (const key of ["choice.af2Provider.esmfold", "choice.af2Provider.boltz2"]) {
    assert.ok(source.includes(`"${key}": "`), `${key} has no label`);
  }
  // Both new predictors fold without an MSA; the parser must know their names.
  assert.match(source, /raw === "esmfold" \|\| raw === "esm" \|\| raw === "esmfold2"/);
  assert.match(source, /raw === "boltz2" \|\| raw === "boltz"/);
});

test("the results table can show the design model and the PLACER score", () => {
  // Both were computed and then dropped before the table, so neither showed.
  assert.match(source, /hitListDesignModelColumnEnabled/);
  assert.match(source, /hitListPlacerColumnEnabled/);
  assert.match(source, /data-sort="design_model"/);
  assert.match(source, /data-sort="placer_prmsd"/);
  for (const key of ["analyze.hitList.designModel", "analyze.hitList.placerPrmsd"]) {
    assert.ok(source.includes(`"${key}": "`), `${key} has no label`);
  }
  // The predictor on 28162 runs ESMFold2, so that is what the picker says.
  assert.ok(!/"ESMFold"/.test(source), "the label must name the version the worker runs");
});

test("a row PLACER never scored shows nothing, not a perfect score", async () => {
  // Number(null) is 0, which would read as the best possible prmsd.
  const mod = await import("../lib/compare.js");
  assert.strictEqual(mod.placerPrmsdValue({ placer_prmsd: null }), null);
  assert.strictEqual(mod.placerPrmsdValue({}), null);
  assert.strictEqual(mod.placerPrmsdValue({ placer_prmsd: 1.25 }), 1.25);
  assert.strictEqual(mod.hitListPlacerCell({ placer_prmsd: null }), "-");
  assert.strictEqual(mod.hitListPlacerCell({ placer_prmsd: 1.25, placer_pass: true }), "1.25 \u2713");
  assert.strictEqual(mod.hitListPlacerCell({ placer_prmsd: 4.5, placer_pass: false }), "4.50 \u2717");
  assert.strictEqual(mod.hitListPlacerColumnEnabled([{ placer_prmsd: null }]), false);
  assert.strictEqual(mod.hitListPlacerColumnEnabled([{ placer_prmsd: 2 }]), true);
  // The wild type is a reference, not a design.
  assert.strictEqual(mod.designModelLabel("proteinmpnn", { source: "wt" }), "-");
  assert.strictEqual(mod.designModelLabel("ligandmpnn", { source: "bioemu" }), "LigandMPNN");
});

test("the Boltz-2 ligand field is offered, and only for Boltz-2", () => {
  // The worker takes SMILES; a PDB chemical code is refused rather than
  // dropped, so a run never looks like it folded a ligand when it did not.
  assert.ok(source.includes('id: "boltz_ligand_smiles"'));
  assert.ok(source.includes('"question.boltzLigandSmiles.label": "Boltz-2 리간드 (SMILES)"'));
  assert.ok(source.includes('if (id === "boltz_ligand_smiles") {'));
  assert.ok(
    source.includes('return normalizeAf2Provider(state.answers.af2_provider) === "boltz2";')
  );
});

test("the BioEmu retry card offers the three choices", () => {
  // t() blanks any placeholder it is not given, so the counts must travel as
  // parameters; a chained replace() would leave the numbers out.
  assert.ok(source.includes('t("bioemuRetry.progress", {'));
  assert.ok(source.includes('"bioemuRetry.stop": "중단하고 진행"'));
  assert.ok(source.includes('"bioemuRetry.relax": "기준값 완화"'));
  assert.ok(source.includes('await sendBioemuRetryDecision(runId, action, cutoff)'));
  assert.ok(source.includes('apiCall("pipeline.retry_decision"'));
  // The buttons are only shown while the loop can still read a decision.
  assert.ok(source.includes('String(status.stage || "") === "bioemu" &&'));
});
