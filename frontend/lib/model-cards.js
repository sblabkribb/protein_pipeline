// Per-model result cards: the arithmetic behind them.
//
// The monitor used to show only a file list, so a reader had no way to tell
// whether a number a model produced was good or bad. These helpers turn the
// files a stage leaves behind into a handful of headline numbers, each with the
// band it is judged against, plus the ensemble geometry the BioEmu2 card draws.
// Everything here is pure, so the thresholds and the geometry can be checked
// against a real run in the tests.

export const VERDICT_GOOD = "good";
export const VERDICT_FAIR = "fair";
export const VERDICT_POOR = "poor";

// A band says which way is better and where the two boundaries sit. "range"
// covers a number that can be both too small and too large, such as how far
// apart an ensemble's structures are: too close means the sampling told us
// nothing, too far means it left the target behind.
export function metricVerdict(value, band) {
  const v = Number(value);
  if (!Number.isFinite(v) || !band || typeof band !== "object") return "";
  if (band.better === "higher") {
    if (v >= Number(band.good)) return VERDICT_GOOD;
    if (v >= Number(band.fair)) return VERDICT_FAIR;
    return VERDICT_POOR;
  }
  if (band.better === "lower") {
    if (v <= Number(band.good)) return VERDICT_GOOD;
    if (v <= Number(band.fair)) return VERDICT_FAIR;
    return VERDICT_POOR;
  }
  if (band.better === "range") {
    const lo = Number(band.good?.[0]);
    const hi = Number(band.good?.[1]);
    if (!Number.isFinite(lo) || !Number.isFinite(hi)) return "";
    if (v > hi) return VERDICT_POOR;
    if (v >= lo) return VERDICT_GOOD;
    return VERDICT_FAIR;
  }
  return "";
}

function finite(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function median(values) {
  const sorted = values.filter((v) => Number.isFinite(v)).slice().sort((a, b) => a - b);
  if (!sorted.length) return null;
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function mean(values) {
  const kept = values.filter((v) => Number.isFinite(v));
  if (!kept.length) return null;
  return kept.reduce((sum, v) => sum + v, 0) / kept.length;
}

// ---------------------------------------------------------------------------
// BioEmu2
// ---------------------------------------------------------------------------

// The stage writes its own cutoff into the gate file, so the bands below are
// read off the run rather than chosen here: a structure is good when it stays
// within three quarters of the cutoff the run itself asked for.
export function bioemuGateSummary(gate, request = null) {
  if (!gate || typeof gate !== "object") return null;
  const rmsdById = gate.rmsd_by_id && typeof gate.rmsd_by_id === "object" ? gate.rmsd_by_id : {};
  const accepted = Array.isArray(gate.accepted_ids) ? gate.accepted_ids : [];
  const rejected = Array.isArray(gate.rejected_ids) ? gate.rejected_ids : [];
  const cutoff = finite(gate.cutoff) ?? finite(request?.target_rmsd_cutoff) ?? 2;
  const acceptedRmsd = accepted.map((id) => finite(rmsdById[id])).filter((v) => v !== null);
  const allRmsd = Object.values(rmsdById).map((v) => finite(v)).filter((v) => v !== null);
  const inputCount = finite(gate.input_count) ?? allRmsd.length;
  const requested =
    finite(request?.max_return_structures) ?? finite(request?.num_samples) ?? accepted.length;

  return {
    cutoff,
    acceptedIds: accepted.slice(),
    rejectedIds: rejected.slice(),
    rmsdById,
    inputCount,
    acceptedCount: accepted.length,
    requestedCount: requested,
    bestRmsd: acceptedRmsd.length ? Math.min(...acceptedRmsd) : null,
    meanAcceptedRmsd: mean(acceptedRmsd),
    meanAllRmsd: mean(allRmsd),
    maskMode: String(gate.mask_mode || ""),
    maskResidueCount: finite(gate.mask_residue_count),
  };
}

// Three headline numbers. The first two are judged against the run's own gate,
// the third against how many structures the run asked for.
export function bioemuMetrics(summary, ensemble = null, options = {}) {
  if (!summary) return [];
  const stage = String(options.stage || "bioemu");
  const cutoff = Number(summary.cutoff) || 2;
  const rmsdBand = { better: "lower", good: cutoff * 0.75, fair: cutoff };
  const metrics = [
    {
      key: "bestRmsd",
      value: summary.bestRmsd,
      digits: 2,
      unit: "\u00c5",
      band: rmsdBand,
      bandKind: "rmsd",
    },
    {
      key: "meanRmsd",
      value: summary.meanAcceptedRmsd,
      digits: 2,
      unit: "\u00c5",
      band: rmsdBand,
      bandKind: "rmsd",
    },
  ];
  if (stage === "rfd3") {
    // A backbone generator is asked for backbones that differ, and the stage
    // counts that itself: how many of the designs it returned are not copies of
    // one another. Spread in angstroms is reported alongside as a plain number,
    // because a generator told to diversify is not wrong for spreading out.
    const unique = Number(options.diversity?.unique_count);
    const total = Number(options.diversity?.input_count);
    metrics.push({
      key: "unique",
      value: total > 0 ? (unique / total) * 100 : null,
      digits: 0,
      unit: "%",
      band: { better: "higher", good: 100, fair: 50 },
      bandKind: "unique",
    });
  } else if (ensemble && Number.isFinite(ensemble.meanPairwiseRmsd)) {
    // Structures that sit on top of each other say nothing about movement, and
    // structures beyond the gate are no longer the target, so the useful window
    // runs from a modest spread up to the cutoff.
    metrics.push({
      key: "spread",
      value: ensemble.meanPairwiseRmsd,
      digits: 2,
      unit: "\u00c5",
      band: { better: "range", good: [0.5, cutoff] },
      bandKind: "spread",
    });
  } else {
    const ratio =
      Number(summary.requestedCount) > 0
        ? (Number(summary.acceptedCount) / Number(summary.requestedCount)) * 100
        : null;
    metrics.push({
      key: "yield",
      value: ratio,
      digits: 0,
      unit: "%",
      band: { better: "higher", good: 100, fair: 50 },
      bandKind: "yield",
    });
  }
  return metrics.map((metric) => ({ ...metric, verdict: metricVerdict(metric.value, metric.band) }));
}

// ---------------------------------------------------------------------------
// Structure predictors (ColabFold / AlphaFold2 / ESMFold2 / Boltz-2)
// ---------------------------------------------------------------------------

// pLDDT bands are the ones AlphaFold itself publishes: at or above 90 the
// backbone is modelled very confidently, at or above 70 it is confident. The
// pass rate is measured against the cutoff the run recorded in the same file.
export function foldingScoreSummary(scores) {
  if (!scores || typeof scores !== "object") return null;
  const byId = scores.scores && typeof scores.scores === "object" ? scores.scores : {};
  const ids = Object.keys(byId);
  if (!ids.length) return null;
  const values = ids.map((id) => finite(byId[id])).filter((v) => v !== null);
  if (!values.length) return null;
  const cutoff = finite(scores.cutoff);
  const rmsdById = scores.rmsd_scores && typeof scores.rmsd_scores === "object" ? scores.rmsd_scores : {};
  const targetRmsdById =
    scores.target_rmsd_scores && typeof scores.target_rmsd_scores === "object"
      ? scores.target_rmsd_scores
      : {};
  const selected = Array.isArray(scores.selected_ids) ? scores.selected_ids : [];
  const failed = Array.isArray(scores.failed_ids) ? scores.failed_ids : [];
  const passCount = cutoff === null ? null : values.filter((v) => v >= cutoff).length;
  const rmsdCutoff = finite(scores.rmsd_cutoff);
  const rmsdValues = Object.values(rmsdById).map((v) => finite(v)).filter((v) => v !== null);

  return {
    provider: String(scores.provider || ""),
    cutoff,
    rmsdCutoff,
    ids,
    scoreById: byId,
    rmsdById,
    targetRmsdById,
    selectedIds: selected.slice(),
    failedIds: failed.slice(),
    count: values.length,
    best: Math.max(...values),
    worst: Math.min(...values),
    median: median(values),
    mean: mean(values),
    passCount,
    passRate: passCount === null ? null : (passCount / values.length) * 100,
    rmsdMedian: median(rmsdValues),
    rmsdPassCount:
      rmsdCutoff === null ? null : rmsdValues.filter((v) => v <= rmsdCutoff).length,
    rmsdCount: rmsdValues.length,
  };
}

export function foldingMetrics(summary) {
  if (!summary) return [];
  const plddtBand = { better: "higher", good: 90, fair: 70 };
  const metrics = [
    { key: "best", value: summary.best, digits: 2, unit: "", band: plddtBand, bandKind: "plddt" },
    { key: "median", value: summary.median, digits: 2, unit: "", band: plddtBand, bandKind: "plddt" },
  ];
  if (summary.passRate !== null && summary.passRate !== undefined) {
    metrics.push({
      key: "passRate",
      value: summary.passRate,
      digits: 1,
      unit: "%",
      band: { better: "higher", good: 80, fair: 50 },
      bandKind: "passRate",
    });
  }
  return metrics.map((metric) => ({ ...metric, verdict: metricVerdict(metric.value, metric.band) }));
}

// Rows for the table side of the table/chart toggle, best first.
export function foldingRows(summary) {
  if (!summary) return [];
  const selected = new Set(summary.selectedIds);
  return summary.ids
    .map((id) => ({
      id,
      plddt: finite(summary.scoreById[id]),
      rmsd: finite(summary.rmsdById[id]),
      targetRmsd: finite(summary.targetRmsdById[id]),
      selected: selected.has(id),
      passed: summary.cutoff === null ? null : finite(summary.scoreById[id]) >= summary.cutoff,
    }))
    .sort((a, b) => (b.plddt ?? -Infinity) - (a.plddt ?? -Infinity));
}

// Equal-width bins across the observed range, for the histogram.
export function histogramBins(values, binCount = 12) {
  const kept = values.filter((v) => Number.isFinite(v));
  if (!kept.length) return [];
  const lo = Math.min(...kept);
  const hi = Math.max(...kept);
  const bins = Math.max(1, Math.floor(binCount));
  const width = hi > lo ? (hi - lo) / bins : 1;
  const out = Array.from({ length: bins }, (_, i) => ({
    from: lo + width * i,
    to: lo + width * (i + 1),
    count: 0,
  }));
  kept.forEach((v) => {
    let index = width > 0 ? Math.floor((v - lo) / width) : 0;
    if (index >= bins) index = bins - 1;
    if (index < 0) index = 0;
    out[index].count += 1;
  });
  return out;
}

// ---------------------------------------------------------------------------
// Ensemble geometry
// ---------------------------------------------------------------------------

// One chain's C-alpha trace from the first model in the file. BioEmu writes one
// model per file, but a file that does carry several must not have its frames
// concatenated into one trace.
export function parseCaTrace(pdbText) {
  const out = [];
  let chain = null;
  for (const line of String(pdbText || "").split("\n")) {
    if (line.startsWith("ENDMDL")) break;
    if (!line.startsWith("ATOM")) continue;
    if (line.slice(12, 16).trim() !== "CA") continue;
    const atomChain = line.slice(21, 22);
    if (chain === null) chain = atomChain;
    if (atomChain !== chain) continue;
    const x = Number(line.slice(30, 38));
    const y = Number(line.slice(38, 46));
    const z = Number(line.slice(46, 54));
    if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) continue;
    out.push([x, y, z]);
  }
  return out;
}

// The residue numbers behind that trace, in the same order, so the viewer can
// paint a per-residue value onto the structure it is showing.
export function parseCaResidueNumbers(pdbText) {
  const out = [];
  let chain = null;
  for (const line of String(pdbText || "").split("\n")) {
    if (line.startsWith("ENDMDL")) break;
    if (!line.startsWith("ATOM")) continue;
    if (line.slice(12, 16).trim() !== "CA") continue;
    const atomChain = line.slice(21, 22);
    if (chain === null) chain = atomChain;
    if (atomChain !== chain) continue;
    const resi = Number(line.slice(22, 26));
    if (!Number.isFinite(resi)) continue;
    out.push(resi);
  }
  return out;
}

function centroid(points) {
  const c = [0, 0, 0];
  points.forEach((p) => {
    c[0] += p[0];
    c[1] += p[1];
    c[2] += p[2];
  });
  const n = points.length || 1;
  return [c[0] / n, c[1] / n, c[2] / n];
}

function centered(points) {
  const c = centroid(points);
  return points.map((p) => [p[0] - c[0], p[1] - c[1], p[2] - c[2]]);
}

// Cyclic Jacobi rotations. The matrices here are symmetric and at most a few
// tens of rows, so the simple sweep is both fast enough and easy to trust.
export function jacobiEigen(matrix, sweeps = 60) {
  const n = matrix.length;
  const a = matrix.map((row) => row.slice());
  let v = Array.from({ length: n }, (_, i) =>
    Array.from({ length: n }, (_, j) => (i === j ? 1 : 0))
  );
  for (let sweep = 0; sweep < sweeps; sweep += 1) {
    let off = 0;
    for (let p = 0; p < n; p += 1) {
      for (let q = p + 1; q < n; q += 1) off += a[p][q] * a[p][q];
    }
    if (off < 1e-20) break;
    for (let p = 0; p < n - 1; p += 1) {
      for (let q = p + 1; q < n; q += 1) {
        if (Math.abs(a[p][q]) < 1e-18) continue;
        const theta = (a[q][q] - a[p][p]) / (2 * a[p][q]);
        const t =
          Math.sign(theta || 1) / (Math.abs(theta) + Math.sqrt(theta * theta + 1));
        const c = 1 / Math.sqrt(t * t + 1);
        const s = t * c;
        for (let k = 0; k < n; k += 1) {
          const akp = a[k][p];
          const akq = a[k][q];
          a[k][p] = c * akp - s * akq;
          a[k][q] = s * akp + c * akq;
        }
        for (let k = 0; k < n; k += 1) {
          const apk = a[p][k];
          const aqk = a[q][k];
          a[p][k] = c * apk - s * aqk;
          a[q][k] = s * apk + c * aqk;
          const vkp = v[k][p];
          const vkq = v[k][q];
          v[k][p] = c * vkp - s * vkq;
          v[k][q] = s * vkp + c * vkq;
        }
      }
    }
  }
  const order = Array.from({ length: n }, (_, i) => i).sort((i, j) => a[j][j] - a[i][i]);
  return {
    values: order.map((i) => a[i][i]),
    vectors: order.map((i) => v.map((row) => row[i])),
  };
}

// Horn's quaternion fit: the eigenvector of the largest eigenvalue of the key
// matrix is the rotation that puts the moving trace on the reference.
export function superposeTrace(moving, reference) {
  if (!Array.isArray(moving) || !Array.isArray(reference)) return null;
  const n = Math.min(moving.length, reference.length);
  if (n < 3) return null;
  const p = centered(moving.slice(0, n));
  const q = centered(reference.slice(0, n));
  const r = [
    [0, 0, 0],
    [0, 0, 0],
    [0, 0, 0],
  ];
  for (let i = 0; i < n; i += 1) {
    for (let a = 0; a < 3; a += 1) {
      for (let b = 0; b < 3; b += 1) r[a][b] += p[i][a] * q[i][b];
    }
  }
  const k = [
    [r[0][0] + r[1][1] + r[2][2], r[1][2] - r[2][1], r[2][0] - r[0][2], r[0][1] - r[1][0]],
    [r[1][2] - r[2][1], r[0][0] - r[1][1] - r[2][2], r[0][1] + r[1][0], r[2][0] + r[0][2]],
    [r[2][0] - r[0][2], r[0][1] + r[1][0], -r[0][0] + r[1][1] - r[2][2], r[1][2] + r[2][1]],
    [r[0][1] - r[1][0], r[2][0] + r[0][2], r[1][2] + r[2][1], -r[0][0] - r[1][1] + r[2][2]],
  ];
  const { vectors } = jacobiEigen(k);
  const [w, x, y, z] = vectors[0];
  const rot = [
    [w * w + x * x - y * y - z * z, 2 * (x * y - w * z), 2 * (x * z + w * y)],
    [2 * (x * y + w * z), w * w - x * x + y * y - z * z, 2 * (y * z - w * x)],
    [2 * (x * z - w * y), 2 * (y * z + w * x), w * w - x * x - y * y + z * z],
  ];
  const fitted = p.map((point) => [
    rot[0][0] * point[0] + rot[0][1] * point[1] + rot[0][2] * point[2],
    rot[1][0] * point[0] + rot[1][1] * point[1] + rot[1][2] * point[2],
    rot[2][0] * point[0] + rot[2][1] * point[1] + rot[2][2] * point[2],
  ]);
  let sum = 0;
  for (let i = 0; i < n; i += 1) {
    sum +=
      (fitted[i][0] - q[i][0]) ** 2 +
      (fitted[i][1] - q[i][1]) ** 2 +
      (fitted[i][2] - q[i][2]) ** 2;
  }
  return { rmsd: Math.sqrt(sum / n), fitted, rotation: rot };
}

export function pairwiseRmsdMatrix(traces) {
  const n = traces.length;
  const m = Array.from({ length: n }, () => new Array(n).fill(0));
  for (let i = 0; i < n; i += 1) {
    for (let j = i + 1; j < n; j += 1) {
      const fit = superposeTrace(traces[i], traces[j]);
      const value = fit ? fit.rmsd : 0;
      m[i][j] = value;
      m[j][i] = value;
    }
  }
  return m;
}

// Average linkage, stopped once the closest pair of clusters sits beyond the
// cutoff. The run's own gate supplies that cutoff, so the grouping on screen
// means the same thing as the gate the structures already passed.
export function averageLinkageClusters(matrix, cutoff) {
  const n = matrix.length;
  let clusters = Array.from({ length: n }, (_, i) => [i]);
  const distance = (a, b) => {
    let sum = 0;
    a.forEach((i) => b.forEach((j) => { sum += matrix[i][j]; }));
    return sum / (a.length * b.length);
  };
  while (clusters.length > 1) {
    let best = null;
    for (let i = 0; i < clusters.length; i += 1) {
      for (let j = i + 1; j < clusters.length; j += 1) {
        const d = distance(clusters[i], clusters[j]);
        if (!best || d < best.d) best = { d, i, j };
      }
    }
    if (!best || best.d > cutoff) break;
    clusters[best.i] = clusters[best.i].concat(clusters[best.j]);
    clusters.splice(best.j, 1);
  }
  return clusters
    .map((members) => members.slice().sort((a, b) => a - b))
    .sort((a, b) => b.length - a.length || a[0] - b[0]);
}

// The member closest to the rest of its own cluster stands for the cluster.
export function clusterRepresentative(members, matrix) {
  if (!members.length) return -1;
  if (members.length === 1) return members[0];
  let best = members[0];
  let bestMean = Infinity;
  members.forEach((i) => {
    const total = members.reduce((sum, j) => (i === j ? sum : sum + matrix[i][j]), 0);
    const avg = total / (members.length - 1);
    if (avg < bestMean) {
      bestMean = avg;
      best = i;
    }
  });
  return best;
}

export function radiusOfGyration(trace) {
  if (!Array.isArray(trace) || !trace.length) return null;
  const c = centroid(trace);
  const sum = trace.reduce(
    (acc, p) => acc + (p[0] - c[0]) ** 2 + (p[1] - c[1]) ** 2 + (p[2] - c[2]) ** 2,
    0
  );
  return Math.sqrt(sum / trace.length);
}

// Every structure fitted onto the first one, then the spread of each residue
// about the ensemble mean.
export function ensembleRmsf(traces) {
  if (!traces.length) return { rmsf: [], fitted: [] };
  const reference = centered(traces[0]);
  const length = Math.min(...traces.map((trace) => trace.length));
  const fitted = traces.map((trace) => {
    const fit = superposeTrace(trace.slice(0, length), reference.slice(0, length));
    return fit ? fit.fitted : centered(trace.slice(0, length));
  });
  const rmsf = [];
  for (let i = 0; i < length; i += 1) {
    const mx = mean(fitted.map((f) => f[i][0]));
    const my = mean(fitted.map((f) => f[i][1]));
    const mz = mean(fitted.map((f) => f[i][2]));
    const sq = fitted.reduce(
      (acc, f) => acc + (f[i][0] - mx) ** 2 + (f[i][1] - my) ** 2 + (f[i][2] - mz) ** 2,
      0
    );
    rmsf.push(Math.sqrt(sq / fitted.length));
  }
  return { rmsf, fitted };
}

// Deviation of one member from the ensemble mean, residue by residue: the solid
// line the RMSF chart draws over the dashed ensemble line.
export function memberDeviation(fitted, index) {
  if (!Array.isArray(fitted) || !fitted.length || !fitted[index]) return [];
  const length = fitted[index].length;
  const out = [];
  for (let i = 0; i < length; i += 1) {
    const mx = mean(fitted.map((f) => f[i][0]));
    const my = mean(fitted.map((f) => f[i][1]));
    const mz = mean(fitted.map((f) => f[i][2]));
    const p = fitted[index][i];
    out.push(Math.sqrt((p[0] - mx) ** 2 + (p[1] - my) ** 2 + (p[2] - mz) ** 2));
  }
  return out;
}

// Classical multidimensional scaling of the pairwise RMSD matrix: the plane
// that keeps as much of the spread between structures as two axes can hold.
export function principalCoordinates(matrix) {
  const n = matrix.length;
  if (n < 2) return { points: matrix.map(() => [0, 0]), explained: [0, 0] };
  const rowMean = matrix.map((row) => mean(row.map((v) => v * v)) || 0);
  const grand = mean(rowMean) || 0;
  const b = Array.from({ length: n }, (_, i) =>
    Array.from({ length: n }, (_, j) => -0.5 * (matrix[i][j] ** 2 - rowMean[i] - rowMean[j] + grand))
  );
  const { values, vectors } = jacobiEigen(b);
  const positive = values.map((v) => Math.max(0, v));
  const total = positive.reduce((sum, v) => sum + v, 0) || 1;
  const points = Array.from({ length: n }, (_, i) => [
    vectors[0][i] * Math.sqrt(positive[0] || 0),
    vectors[1] ? vectors[1][i] * Math.sqrt(positive[1] || 0) : 0,
  ]);
  return {
    points,
    explained: [(positive[0] / total) * 100, ((positive[1] || 0) / total) * 100],
  };
}

// Everything the BioEmu2 card needs from the structures themselves.
export function analyzeEnsemble(entries, cutoff = 2) {
  const usable = entries.filter((entry) => Array.isArray(entry.trace) && entry.trace.length >= 3);
  if (!usable.length) return null;
  const traces = usable.map((entry) => entry.trace);
  const matrix = pairwiseRmsdMatrix(traces);
  const clusters = averageLinkageClusters(matrix, cutoff);
  const { rmsf, fitted } = ensembleRmsf(traces);
  const { points, explained } = principalCoordinates(matrix);
  const pairs = [];
  for (let i = 0; i < matrix.length; i += 1) {
    for (let j = i + 1; j < matrix.length; j += 1) pairs.push(matrix[i][j]);
  }
  const clusterOfMember = new Array(usable.length).fill(0);
  clusters.forEach((members, index) => {
    members.forEach((i) => {
      clusterOfMember[i] = index;
    });
  });
  return {
    ids: usable.map((entry) => entry.id),
    matrix,
    clusters: clusters.map((members, index) => ({
      index,
      members,
      representative: clusterRepresentative(members, matrix),
      share: (members.length / usable.length) * 100,
    })),
    clusterOfMember,
    rmsf,
    fitted,
    points,
    explained,
    radii: traces.map((trace) => radiusOfGyration(trace)),
    meanPairwiseRmsd: mean(pairs),
    maxPairwiseRmsd: pairs.length ? Math.max(...pairs) : null,
    residueCount: rmsf.length,
  };
}

// ---------------------------------------------------------------------------
// Sequence design (ProteinMPNN / LigandMPNN)
// ---------------------------------------------------------------------------

const AMINO_ACID_CLASS = (() => {
  const map = {};
  const put = (letters, name) => {
    letters.split("").forEach((letter) => {
      map[letter] = name;
    });
  };
  put("AVLIMFWC", "hydrophobic");
  put("STNQY", "polar");
  put("KRH", "positive");
  put("DE", "negative");
  put("GP", "special");
  return map;
})();

export function aminoAcidClass(letter) {
  return AMINO_ACID_CLASS[String(letter || "").toUpperCase()] || "other";
}

function headerNumber(meta, key) {
  const match = new RegExp(`\\b${key}=([0-9.eE+-]+)`).exec(meta);
  if (!match) return null;
  const value = Number(match[1]);
  return Number.isFinite(value) ? value : null;
}

// The design stage writes one FASTA for the whole tier, and each header carries
// the numbers its designer reported. ProteinMPNN reports a negative log
// likelihood, LigandMPNN the matching probability, so the two are kept apart.
export function parseDesignFasta(text) {
  const rows = [];
  let current = null;
  for (const rawLine of String(text || "").split("\n")) {
    const line = rawLine.trim();
    if (!line) continue;
    if (line.startsWith(">")) {
      const header = line.slice(1);
      const id = header.split(/\s+/, 1)[0] || "";
      const meta = header.slice(id.length);
      const ligand = /\boverall_confidence=/.test(meta);
      current = {
        id,
        sequence: "",
        designer: ligand ? "ligandmpnn" : "proteinmpnn",
        backbone: (/\bbackbone=([^|\s]+)/.exec(meta) || [])[1] || "",
        source: (/\bsource=([^|\s]+)/.exec(meta) || [])[1] || "",
        score: headerNumber(meta, "score"),
        globalScore: headerNumber(meta, "global_score"),
        confidence: headerNumber(meta, "overall_confidence"),
        ligandConfidence: headerNumber(meta, "ligand_confidence"),
        recovery: headerNumber(meta, "seq_recovery") ?? headerNumber(meta, "seq_rec"),
      };
      rows.push(current);
      continue;
    }
    if (current) current.sequence += line;
  }
  return rows.filter((row) => row.id && row.sequence);
}

// A sequence drawn at random would score ln(20) per residue, so that is the
// number the likelihood bands are placed against: 1.00 leaves roughly a 37%
// chance per residue, 2.00 roughly 14%, and 3.00 is no better than guessing.
export const DESIGN_RANDOM_NLL = Math.log(20);

export function designSummary(rows, designer) {
  const kept = rows.filter((row) => row.designer === designer);
  if (!kept.length) return null;
  const pick = (key) => kept.map((row) => row[key]).filter((v) => Number.isFinite(v));
  const scores = pick("score");
  const globals = pick("globalScore");
  const confidences = pick("confidence");
  const ligands = pick("ligandConfidence");
  const recoveries = pick("recovery");
  const bySource = {};
  kept.forEach((row) => {
    const key = row.source || "other";
    bySource[key] = (bySource[key] || 0) + 1;
  });
  return {
    designer,
    rows: kept,
    count: kept.length,
    bySource,
    score: { best: scores.length ? Math.min(...scores) : null, median: median(scores), values: scores },
    globalScore: {
      best: globals.length ? Math.min(...globals) : null,
      median: median(globals),
      values: globals,
    },
    confidence: {
      best: confidences.length ? Math.max(...confidences) : null,
      median: median(confidences),
      values: confidences,
    },
    ligandConfidence: {
      best: ligands.length ? Math.max(...ligands) : null,
      median: median(ligands),
      values: ligands,
    },
    recovery: {
      best: recoveries.length ? Math.max(...recoveries) : null,
      median: median(recoveries),
      values: recoveries,
    },
  };
}

export function designMetrics(summary) {
  if (!summary) return [];
  // The likelihood bands, written once as a negative log likelihood and once as
  // the probability it corresponds to, so both designers are judged the same.
  const nllBand = { better: "lower", good: 1, fair: 2 };
  const probabilityBand = { better: "higher", good: Math.exp(-1), fair: Math.exp(-2) };
  // ProteinMPNN's paper reports about 52% native sequence recovery, so half is
  // the mark a redesign is read against; well under it means the sequence has
  // moved a long way from the one the backbone came with.
  const recoveryBand = { better: "higher", good: 0.5, fair: 0.3 };
  const metrics = [];
  if (summary.designer === "ligandmpnn") {
    metrics.push({
      key: "confidence",
      value: summary.confidence.median,
      digits: 3,
      unit: "",
      band: probabilityBand,
    });
    metrics.push({
      key: "ligandConfidence",
      value: summary.ligandConfidence.median,
      digits: 3,
      unit: "",
      band: probabilityBand,
    });
  } else {
    metrics.push({ key: "score", value: summary.score.median, digits: 2, unit: "", band: nllBand });
    metrics.push({
      key: "globalScore",
      value: summary.globalScore.median,
      digits: 2,
      unit: "",
      band: nllBand,
    });
  }
  metrics.push({
    key: "recovery",
    value: summary.recovery.median,
    digits: 3,
    unit: "",
    band: recoveryBand,
  });
  return metrics.map((metric) => ({ ...metric, verdict: metricVerdict(metric.value, metric.band) }));
}

// Which positions each design moved away from the reference, and how often each
// position was touched across the whole set.
export function mutationMatrix(reference, rows) {
  const ref = String(reference || "");
  const length = ref.length;
  if (!length || !rows.length) return null;
  const perPosition = new Array(length).fill(0);
  const designs = rows.map((row) => {
    const sequence = String(row.sequence || "");
    const changed = [];
    for (let i = 0; i < length; i += 1) {
      const letter = sequence[i];
      if (letter && letter !== ref[i]) {
        changed.push(i);
        perPosition[i] += 1;
      }
    }
    return { id: row.id, sequence, changed, changedCount: changed.length };
  });
  const usable = designs.filter((design) => design.sequence.length >= length).length || designs.length;
  return {
    reference: ref,
    length,
    designs,
    perPosition,
    perPositionRate: perPosition.map((count) => count / usable),
    meanChanged: mean(designs.map((design) => design.changedCount)),
    untouched: perPosition.filter((count) => count === 0).length,
  };
}

// ---------------------------------------------------------------------------
// SoluProt
// ---------------------------------------------------------------------------

// SoluProt returns the probability that a sequence is soluble, and the run
// records the gate it applied. A probability is read the usual way: a confident
// call above 0.70, a weak one down to the gate, a negative below it.
export function soluprotSummary(scores, wt = null) {
  if (!scores || typeof scores !== "object") return null;
  const byId = scores.scores && typeof scores.scores === "object" ? scores.scores : {};
  const ids = Object.keys(byId);
  if (!ids.length) return null;
  const values = ids.map((id) => finite(byId[id])).filter((v) => v !== null);
  if (!values.length) return null;
  const cutoff = finite(scores.cutoff) ?? 0.5;
  const passed = Array.isArray(scores.passed_ids) ? scores.passed_ids : [];
  return {
    cutoff,
    ids,
    scoreById: byId,
    passedIds: passed.slice(),
    count: values.length,
    best: Math.max(...values),
    worst: Math.min(...values),
    median: median(values),
    passCount: values.filter((v) => v >= cutoff).length,
    passRate: (values.filter((v) => v >= cutoff).length / values.length) * 100,
    wtScore: finite(wt?.score),
  };
}

export function soluprotMetrics(summary) {
  if (!summary) return [];
  // A confident call sits at 0.70, but a run may set a stricter gate than that,
  // and a score the run itself rejects must never be called good, so the good
  // mark is never allowed below the gate.
  const band = { better: "higher", good: Math.max(0.7, summary.cutoff), fair: summary.cutoff };
  return [
    { key: "best", value: summary.best, digits: 3, unit: "", band },
    { key: "median", value: summary.median, digits: 3, unit: "", band },
    {
      key: "passRate",
      value: summary.passRate,
      digits: 1,
      unit: "%",
      band: { better: "higher", good: 80, fair: 50 },
    },
  ].map((metric) => ({ ...metric, verdict: metricVerdict(metric.value, metric.band) }));
}

// ---------------------------------------------------------------------------
// PLACER
// ---------------------------------------------------------------------------

// PLACER scores a predicted structure, not a measured one, so in this pipeline
// even the wild type sits above the 2 A mark. Its numbers are reported without
// a verdict: no band is attached, and the cutoff is drawn only as a reference.
export function placerSummary(tier) {
  if (!tier || typeof tier !== "object") return null;
  const candidates = Array.isArray(tier.candidates) ? tier.candidates : [];
  if (!candidates.length) return null;
  const bests = [];
  const every = [];
  const rows = [];
  candidates.forEach((candidate) => {
    const summary = candidate && typeof candidate.summary === "object" ? candidate.summary : null;
    const best = finite(summary?.prmsd_best);
    if (best !== null) bests.push(best);
    const scores = Array.isArray(candidate?.scores) ? candidate.scores : [];
    scores.forEach((score) => {
      const value = finite(score?.prmsd);
      if (value !== null) every.push(value);
    });
    rows.push({
      id: String(candidate?.id || "-"),
      ligand: String(candidate?.ligand || ""),
      best,
      mean: finite(summary?.prmsd_mean),
      modelCount: finite(summary?.model_count),
      plddt: finite(summary?.best?.plddt),
      lddt: finite(summary?.best?.lddt),
      error: candidate?.error ? String(candidate.error) : "",
    });
  });
  if (!bests.length && !every.length) return null;
  rows.sort((a, b) => (a.best ?? Infinity) - (b.best ?? Infinity));
  return {
    cutoff: finite(tier.prmsd_cutoff) ?? 2,
    candidateCount: finite(tier.candidate_count) ?? candidates.length,
    scoredCount: finite(tier.scored_count) ?? bests.length,
    sampleCount: finite(tier.n_samples),
    rows,
    bests,
    allPrmsd: every,
    bestOfAll: bests.length ? Math.min(...bests) : null,
    medianBest: median(bests),
    medianAll: median(every),
  };
}

// No bands: these tiles carry the number and say plainly that it is a reference.
export function placerMetrics(summary) {
  if (!summary) return [];
  return [
    { key: "best", value: summary.bestOfAll, digits: 2, unit: "\u00c5", band: null, reference: true },
    { key: "medianBest", value: summary.medianBest, digits: 2, unit: "\u00c5", band: null, reference: true },
    { key: "medianAll", value: summary.medianAll, digits: 2, unit: "\u00c5", band: null, reference: true },
  ].map((metric) => ({ ...metric, verdict: "" }));
}
