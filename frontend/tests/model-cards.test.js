import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import {
  aminoAcidClass,
  analyzeEnsemble,
  averageLinkageClusters,
  bioemuGateSummary,
  bioemuMetrics,
  clusterRepresentative,
  designMetrics,
  designSummary,
  DESIGN_RANDOM_NLL,
  ensembleRmsf,
  foldingMetrics,
  foldingRows,
  foldingScoreSummary,
  histogramBins,
  memberDeviation,
  metricVerdict,
  mutationMatrix,
  parseCaResidueNumbers,
  parseCaTrace,
  parseDesignFasta,
  placerMetrics,
  placerSummary,
  principalCoordinates,
  radiusOfGyration,
  soluprotMetrics,
  soluprotSummary,
  superposeTrace,
  VERDICT_FAIR,
  VERDICT_GOOD,
  VERDICT_POOR,
} from "../lib/model-cards.js";

const readFixture = (name) => readFileSync(new URL(`./fixtures/${name}`, import.meta.url), "utf8");
const fixture = (name) => JSON.parse(readFixture(name));
const readJsonFixture = fixture;
const round = (value, digits) => Number(Number(value).toFixed(digits));

// The fixtures are the files the 2026-12-24 1STP run actually wrote, so the
// bands below are checked against numbers the pipeline produced rather than
// numbers chosen to make the test pass.
const gateFixture = fixture("bioemu_target_gate_summary.json");
const requestFixture = fixture("bioemu_request.json");
const af2Fixture = fixture("af2_scores.json");

test("a verdict reads the band in the direction the band declares", () => {
  const lower = { better: "lower", good: 1.5, fair: 2 };
  assert.equal(metricVerdict(1.01, lower), "good");
  assert.equal(metricVerdict(1.63, lower), "fair");
  assert.equal(metricVerdict(2.37, lower), "poor");

  const higher = { better: "higher", good: 90, fair: 70 };
  assert.equal(metricVerdict(90.33, higher), "good");
  assert.equal(metricVerdict(88.7, higher), "fair");
  assert.equal(metricVerdict(60, higher), "poor");

  // Too close together is as uninformative as too far apart is wrong.
  const range = { better: "range", good: [0.5, 2] };
  assert.equal(metricVerdict(1.81, range), "good");
  assert.equal(metricVerdict(0.2, range), "fair");
  assert.equal(metricVerdict(2.4, range), "poor");

  assert.equal(metricVerdict(Number.NaN, lower), "");
  assert.equal(metricVerdict(1, null), "");
});

test("the BioEmu gate summary keeps the run's own cutoff and counts", () => {
  const summary = bioemuGateSummary(gateFixture, requestFixture);
  assert.equal(summary.cutoff, 2);
  assert.equal(summary.inputCount, 18);
  assert.equal(summary.acceptedCount, 10);
  assert.equal(summary.requestedCount, 10);
  assert.equal(summary.bestRmsd.toFixed(3), "1.009");
  assert.equal(summary.meanAcceptedRmsd.toFixed(3), "1.632");
  // Every accepted structure is at or under the cutoff the run asked for.
  summary.acceptedIds.forEach((id) => {
    assert.ok(summary.rmsdById[id] <= summary.cutoff, id);
  });
});

test("BioEmu bands come off the run's cutoff, not off a constant", () => {
  const summary = bioemuGateSummary(gateFixture, requestFixture);
  const metrics = bioemuMetrics(summary);
  assert.deepEqual(metrics.map((m) => m.key), ["bestRmsd", "meanRmsd", "yield"]);
  assert.equal(metrics[0].band.good, 1.5);
  assert.equal(metrics[0].band.fair, 2);
  assert.equal(metrics[0].verdict, "good");
  assert.equal(metrics[1].verdict, "fair");
  assert.equal(metrics[2].value, 100);
  assert.equal(metrics[2].verdict, "good");

  // A run with a looser gate moves the band with it.
  const loose = bioemuGateSummary({ ...gateFixture, cutoff: 3 }, requestFixture);
  assert.equal(bioemuMetrics(loose)[0].band.good, 2.25);
  assert.equal(bioemuMetrics(loose)[1].verdict, "good");
});

test("the ensemble spread replaces the yield tile once structures are read", () => {
  const summary = bioemuGateSummary(gateFixture, requestFixture);
  const metrics = bioemuMetrics(summary, { meanPairwiseRmsd: 1.81 });
  assert.equal(metrics[2].key, "spread");
  assert.equal(metrics[2].verdict, "good");
  assert.equal(bioemuMetrics(summary, { meanPairwiseRmsd: 0.2 })[2].verdict, "fair");
  assert.equal(bioemuMetrics(summary, { meanPairwiseRmsd: 2.6 })[2].verdict, "poor");
});

test("the predictor summary reports the run's pLDDT, its gate and its selection", () => {
  const summary = foldingScoreSummary(af2Fixture);
  assert.equal(summary.provider, "esmfold");
  assert.equal(summary.count, 80);
  assert.equal(summary.cutoff, 85);
  assert.equal(summary.best.toFixed(2), "90.33");
  assert.equal(summary.median.toFixed(2), "88.70");
  assert.equal(summary.passCount, 77);
  assert.equal(summary.selectedIds.length, 61);
  assert.equal(summary.rmsdCutoff, 2);
  assert.equal(summary.rmsdMedian.toFixed(2), "1.52");
  assert.equal(summary.rmsdPassCount, 64);
});

test("pLDDT keeps the published AlphaFold confidence bands", () => {
  const metrics = foldingMetrics(foldingScoreSummary(af2Fixture));
  assert.deepEqual(metrics.map((m) => m.key), ["best", "median", "passRate"]);
  assert.equal(metrics[0].band.good, 90);
  assert.equal(metrics[0].band.fair, 70);
  assert.equal(metrics[0].verdict, "good");
  assert.equal(metrics[1].verdict, "fair");
  assert.equal(metrics[2].value.toFixed(1), "96.3");
  assert.equal(metrics[2].verdict, "good");
});

test("the table rows run best first and mark what the run selected", () => {
  const summary = foldingScoreSummary(af2Fixture);
  const rows = foldingRows(summary);
  assert.equal(rows.length, 80);
  assert.equal(rows[0].plddt, summary.best);
  for (let i = 1; i < rows.length; i += 1) {
    assert.ok(rows[i - 1].plddt >= rows[i].plddt);
  }
  assert.equal(rows.filter((row) => row.selected).length, 61);
  assert.equal(rows.filter((row) => row.passed).length, 77);
  assert.ok(Number.isFinite(rows[0].rmsd));
});

test("a histogram covers the whole range and loses no value", () => {
  const summary = foldingScoreSummary(af2Fixture);
  const values = summary.ids.map((id) => summary.scoreById[id]);
  const bins = histogramBins(values, 12);
  assert.equal(bins.length, 12);
  assert.equal(bins.reduce((sum, bin) => sum + bin.count, 0), 80);
  assert.ok(bins[0].from <= summary.worst);
  assert.ok(bins[bins.length - 1].to >= summary.best);
  assert.deepEqual(histogramBins([]), []);
});

test("a C-alpha trace stops at the first model and keeps one chain", () => {
  const pdb = [
    "ATOM      1  N   ALA A   1       1.000   0.000   0.000  1.00  0.00           N",
    "ATOM      2  CA  ALA A   1       1.000   2.000   3.000  1.00  0.00           C",
    "ATOM      3  CA  ALA B   1       9.000   9.000   9.000  1.00  0.00           C",
    "ATOM      4  CA  GLY A   2       4.000   5.000   6.000  1.00  0.00           C",
    "ENDMDL",
    "ATOM      5  CA  GLY A   3       7.000   8.000   9.000  1.00  0.00           C",
  ].join("\n");
  assert.deepEqual(parseCaTrace(pdb), [
    [1, 2, 3],
    [4, 5, 6],
  ]);
  assert.deepEqual(parseCaTrace(""), []);
  // The residue numbers line up with the trace, one for one.
  assert.deepEqual(parseCaResidueNumbers(pdb), [1, 2]);
});

test("superposition undoes a rotation and a shift exactly", () => {
  const base = [];
  for (let i = 0; i < 20; i += 1) {
    base.push([Math.cos(i), Math.sin(i), i * 0.5]);
  }
  const angle = 0.7;
  const moved = base.map(([x, y, z]) => [
    x * Math.cos(angle) - y * Math.sin(angle) + 11,
    x * Math.sin(angle) + y * Math.cos(angle) - 4,
    z + 2.5,
  ]);
  const fit = superposeTrace(moved, base);
  assert.ok(fit.rmsd < 1e-6, String(fit.rmsd));
  assert.equal(superposeTrace([[0, 0, 0]], base), null);
});

test("RMSF measures the spread each residue actually has", () => {
  // Two structures that differ only at the last residue, by 2 A along x. Each
  // sits 1 A from their mean, so the RMSF there is exactly 1 A.
  const a = [
    [0, 0, 0],
    [3.8, 0, 0],
    [7.6, 0, 0],
    [11.4, 0, 0],
  ];
  const b = a.map((p, i) => (i === a.length - 1 ? [p[0] + 2, p[1], p[2]] : p.slice()));
  const { rmsf, fitted } = ensembleRmsf([a, b]);
  assert.equal(rmsf.length, 4);
  assert.ok(rmsf[rmsf.length - 1] > rmsf[0]);
  const deviation = memberDeviation(fitted, 0);
  assert.equal(deviation.length, 4);
  assert.ok(deviation[deviation.length - 1] > deviation[0]);
});

test("average linkage stops at the cutoff and picks the middle member", () => {
  // Two tight groups 10 A apart.
  const matrix = [
    [0, 1, 1.2, 10, 10.2],
    [1, 0, 0.9, 10.1, 10.3],
    [1.2, 0.9, 0, 10.2, 10.1],
    [10, 10.1, 10.2, 0, 0.8],
    [10.2, 10.3, 10.1, 0.8, 0],
  ];
  const clusters = averageLinkageClusters(matrix, 2);
  assert.equal(clusters.length, 2);
  assert.deepEqual(clusters[0], [0, 1, 2]);
  assert.deepEqual(clusters[1], [3, 4]);
  assert.equal(clusterRepresentative(clusters[0], matrix), 1);
  // A cutoff wide enough swallows everything.
  assert.equal(averageLinkageClusters(matrix, 20).length, 1);
});

test("principal coordinates keep the larger separation on the first axis", () => {
  const matrix = [
    [0, 1, 8, 8.2],
    [1, 0, 8.1, 8.3],
    [8, 8.1, 0, 1.1],
    [8.2, 8.3, 1.1, 0],
  ];
  const { points, explained } = principalCoordinates(matrix);
  assert.equal(points.length, 4);
  assert.ok(explained[0] >= explained[1]);
  assert.ok(explained[0] > 80);
  // The two groups land on opposite sides of the first axis.
  assert.ok(Math.sign(points[0][0]) === Math.sign(points[1][0]));
  assert.ok(Math.sign(points[2][0]) === Math.sign(points[3][0]));
  assert.notEqual(Math.sign(points[0][0]), Math.sign(points[2][0]));
});

test("the radius of gyration is the spread about the centre", () => {
  const cube = [
    [1, 1, 1],
    [-1, -1, -1],
    [1, -1, 1],
    [-1, 1, -1],
  ];
  assert.equal(radiusOfGyration(cube).toFixed(4), Math.sqrt(3).toFixed(4));
  assert.equal(radiusOfGyration([]), null);
});

test("the whole ensemble analysis holds together on a known pair of groups", () => {
  const build = (shift) => {
    const trace = [];
    for (let i = 0; i < 30; i += 1) {
      trace.push([Math.cos(i) * 8, Math.sin(i) * 8, i * 1.2 + (i > 20 ? shift : 0)]);
    }
    return trace;
  };
  const entries = [
    { id: "a", trace: build(0) },
    { id: "b", trace: build(0.2) },
    { id: "c", trace: build(9) },
    { id: "d", trace: build(9.3) },
  ];
  const result = analyzeEnsemble(entries, 2);
  assert.equal(result.ids.length, 4);
  assert.equal(result.residueCount, 30);
  assert.equal(result.clusters.length, 2);
  assert.equal(result.clusters[0].members.length, 2);
  assert.equal(result.clusterOfMember[0], result.clusterOfMember[1]);
  assert.notEqual(result.clusterOfMember[0], result.clusterOfMember[2]);
  assert.equal(result.clusters[0].share, 50);
  // The tail moves and the head does not.
  assert.ok(result.rmsf[29] > result.rmsf[0]);
  assert.ok(result.meanPairwiseRmsd > 0);
  assert.equal(result.radii.length, 4);
  assert.equal(analyzeEnsemble([{ id: "x", trace: [] }]), null);
});

const designFasta = readFixture("designs.fasta");
const targetFasta = readFixture("target.fasta");
const targetSequence = targetFasta
  .split("\n")
  .filter((line) => line && !line.startsWith(">"))
  .join("")
  .trim();

test("the design FASTA tells the two designers apart by what each header reports", () => {
  const rows = parseDesignFasta(designFasta);
  assert.equal(rows.length, 80);

  // ProteinMPNN reports a likelihood; LigandMPNN the probability it matches.
  const protein = rows.filter((row) => row.designer === "proteinmpnn");
  const ligand = rows.filter((row) => row.designer === "ligandmpnn");
  assert.equal(protein.length, 40);
  assert.equal(ligand.length, 40);
  assert.ok(protein.every((row) => row.score !== null && row.confidence === null));
  assert.ok(ligand.every((row) => row.confidence !== null && row.score === null));

  // Both carry the recovery, under names that differ, and the backbone they came from.
  assert.ok(rows.every((row) => Number.isFinite(row.recovery)));
  assert.ok(rows.every((row) => row.source === "rfd3" || row.source === "bioemu"));
  assert.ok(rows.every((row) => row.sequence.length === 121));
});

test("the design summary keeps each designer's own numbers", () => {
  const rows = parseDesignFasta(designFasta);
  const protein = designSummary(rows, "proteinmpnn");
  assert.equal(protein.count, 40);
  assert.deepEqual(protein.bySource, { rfd3: 20, bioemu: 20 });
  assert.equal(round(protein.score.best, 3), 0.927);
  assert.equal(round(protein.score.median, 3), 1.127);
  assert.equal(round(protein.globalScore.median, 3), 1.561);
  assert.equal(round(protein.recovery.median, 3), 0.345);

  const ligand = designSummary(rows, "ligandmpnn");
  assert.equal(ligand.count, 40);
  assert.equal(round(ligand.confidence.best, 3), 0.45);
  assert.equal(round(ligand.confidence.median, 3), 0.348);
  assert.equal(round(ligand.ligandConfidence.median, 3), 1);

  // A designer that wrote nothing has no summary at all.
  assert.equal(designSummary(rows, "nobody"), null);
});

test("the design bands are the same likelihood written two ways", () => {
  const rows = parseDesignFasta(designFasta);
  const protein = designMetrics(designSummary(rows, "proteinmpnn"));
  const ligand = designMetrics(designSummary(rows, "ligandmpnn"));

  // A sequence drawn at random scores ln(20) per residue, so the good mark is
  // placed well inside that, and the fair mark halfway to it.
  assert.equal(round(DESIGN_RANDOM_NLL, 4), 2.9957);
  const score = protein.find((metric) => metric.key === "score");
  assert.deepEqual(score.band, { better: "lower", good: 1, fair: 2 });
  assert.equal(score.verdict, VERDICT_FAIR);

  // The probability band is exp() of the same two numbers.
  const confidence = ligand.find((metric) => metric.key === "confidence");
  assert.equal(confidence.band.better, "higher");
  assert.equal(round(confidence.band.good, 4), round(Math.exp(-1), 4));
  assert.equal(round(confidence.band.fair, 4), round(Math.exp(-2), 4));
  assert.equal(confidence.verdict, VERDICT_FAIR);

  // Recovery is read against the native-sequence recovery the method reports.
  for (const metrics of [protein, ligand]) {
    const recovery = metrics.find((metric) => metric.key === "recovery");
    assert.deepEqual(recovery.band, { better: "higher", good: 0.5, fair: 0.3 });
    assert.equal(recovery.verdict, VERDICT_FAIR);
  }
});

test("the mutation map counts only the residues a design actually moved", () => {
  const rows = parseDesignFasta(designFasta).filter((row) => row.designer === "proteinmpnn");
  const matrix = mutationMatrix(targetSequence, rows);
  assert.equal(matrix.length, 121);
  assert.equal(matrix.designs.length, 40);
  assert.equal(round(matrix.meanChanged, 1), 36.3);
  assert.equal(matrix.untouched, 66);

  // Every changed index really differs from the target, and no other does.
  const first = matrix.designs[0];
  for (let i = 0; i < matrix.length; i += 1) {
    const differs = first.sequence[i] !== targetSequence[i];
    assert.equal(first.changed.includes(i), differs, `position ${i}`);
  }
  // Each position's count is the number of designs that changed it.
  const index = matrix.perPosition.findIndex((count) => count > 0);
  assert.equal(
    matrix.perPosition[index],
    matrix.designs.filter((design) => design.changed.includes(index)).length
  );
  assert.equal(mutationMatrix("", rows), null);
});

test("residues are grouped by the chemistry the colours stand for", () => {
  assert.equal(aminoAcidClass("L"), "hydrophobic");
  assert.equal(aminoAcidClass("s"), "polar");
  assert.equal(aminoAcidClass("K"), "positive");
  assert.equal(aminoAcidClass("E"), "negative");
  assert.equal(aminoAcidClass("P"), "special");
  assert.equal(aminoAcidClass("X"), "other");
});

test("SoluProt is read against the gate the run recorded, next to the wild type", () => {
  const summary = soluprotSummary(readJsonFixture("soluprot.json"), readJsonFixture("wt_soluprot.json"));
  assert.equal(summary.count, 80);
  assert.equal(summary.cutoff, 0.5);
  assert.equal(round(summary.best, 3), 0.935);
  assert.equal(round(summary.median, 3), 0.812);
  assert.equal(round(summary.worst, 3), 0.579);
  assert.equal(summary.passCount, 80);
  assert.equal(summary.passRate, 100);
  assert.equal(summary.wtScore, 0.969);

  const metrics = soluprotMetrics(summary);
  // The fair mark is the run's own gate, so a stricter run moves it.
  assert.equal(metrics.find((metric) => metric.key === "best").band.fair, 0.5);
  assert.equal(metrics.find((metric) => metric.key === "best").verdict, VERDICT_GOOD);
  assert.equal(metrics.find((metric) => metric.key === "median").verdict, VERDICT_GOOD);
  const strict = soluprotMetrics({ ...summary, cutoff: 0.85 });
  assert.equal(strict.find((metric) => metric.key === "median").verdict, VERDICT_POOR);
  assert.equal(soluprotSummary(null), null);
  assert.equal(soluprotSummary({ scores: {} }), null);
});

test("PLACER reports its numbers with no verdict attached to any of them", () => {
  const summary = placerSummary(readJsonFixture("placer_tier.json"));
  assert.equal(summary.candidateCount, 10);
  assert.equal(summary.cutoff, 2);
  assert.equal(summary.sampleCount, 20);
  assert.equal(summary.allPrmsd.length, 200);
  assert.equal(round(summary.bestOfAll, 2), 3.28);
  assert.equal(round(summary.medianBest, 2), 3.83);
  assert.equal(round(summary.medianAll, 2), 4.95);

  // Best first, so the closest design is the one the reader sees.
  const bests = summary.rows.map((row) => row.best);
  assert.deepEqual(bests, bests.slice().sort((a, b) => a - b));

  // Nothing here carries a band, so nothing can render a pass or a fail --
  // every design in this run sits above the mark, and so does the wild type.
  const metrics = placerMetrics(summary);
  assert.equal(metrics.length, 3);
  assert.ok(metrics.every((metric) => metric.band === null));
  assert.ok(metrics.every((metric) => metric.reference === true));
  assert.ok(metrics.every((metric) => metric.verdict === ""));
  assert.ok(summary.bests.every((value) => value > summary.cutoff));
  assert.equal(placerSummary({ candidates: [] }), null);
});

test("RFD3 reuses the backbone gate, but is judged on making distinct backbones", () => {
  const gate = readJsonFixture("rfd3_target_gate_summary.json");
  const diversity = readJsonFixture("rfd3_diversity_summary.json");
  const summary = bioemuGateSummary(gate, readJsonFixture("rfd3_mode.json"));
  assert.equal(summary.acceptedCount, 10);
  assert.equal(summary.inputCount, 11);
  assert.equal(round(summary.bestRmsd, 3), 1.119);

  // The third headline number counts backbones that are not copies, because a
  // generator told to diversify is supposed to spread out.
  const metrics = bioemuMetrics(summary, null, { stage: "rfd3", diversity });
  const unique = metrics.find((metric) => metric.key === "unique");
  assert.equal(unique.value, 100);
  assert.equal(unique.verdict, VERDICT_GOOD);
  assert.ok(!metrics.some((metric) => metric.key === "spread"));

  // Half the backbones being duplicates is not good work.
  const halved = bioemuMetrics(summary, null, {
    stage: "rfd3",
    diversity: { unique_count: 5, input_count: 11 },
  });
  assert.equal(halved.find((metric) => metric.key === "unique").verdict, VERDICT_POOR);

  // The conformational stage keeps the spread tile it had.
  const bioemu = bioemuMetrics(summary, { meanPairwiseRmsd: 1.81 });
  assert.ok(bioemu.some((metric) => metric.key === "spread"));
});
