from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable

from .local_http import LocalHttpRunClient


def _b64encode_text(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


#: The model's own threshold, from its documentation: a predicted ligand RMSD
#: below 2.0 A is worth trusting. It is the default the tool filters on, not a
#: rule -- a caller may ask for a stricter or looser one.
DEFAULT_PRMSD_CUTOFF = 2.0

RERANK = ("prmsd", "plddt", "plddt_pde")


@dataclass(frozen=True)
class PlacerClient:
    """PLACER through the GPU HTTP worker.

    PLACER places a small molecule -- a ligand, a substrate, a reaction
    intermediate -- in a protein and scores how well the site holds it. The
    number to read is `prmsd`, the predicted RMS deviation of the ligand's
    atoms in angstrom; lower is better.

    The molecule must sit in a CHAIN OF ITS OWN in the file. PLACER parses the
    ligands into chains of their own and then refuses a file whose ligand chain
    name is already a protein chain, so a HETATM written inside the protein's
    chain cannot be used. That is a property of the structure, not of this
    client, so the model's own wording is passed through unchanged.
    """

    gpu_url: str | None = None
    gpu_token: str | None = None
    gpu_timeout_s: float = 21600.0

    def place(
        self,
        *,
        pdb_text: str,
        pdb_name: str = "input",
        ligand: str = "",
        n_samples: int = 50,
        rerank: str = "prmsd",
        include_models: bool = True,
        on_job_id: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if rerank not in RERANK:
            raise ValueError("rerank must be one of " + ", ".join(RERANK))
        if int(n_samples) < 1:
            raise ValueError("n_samples must be at least 1")
        payload: dict[str, Any] = {
            "pdb_base64": _b64encode_text(pdb_text),
            "pdb_name": pdb_name,
            "n_samples": int(n_samples),
            "rerank": rerank,
            "include_models": bool(include_models),
        }
        if ligand:
            payload["ligand"] = ligand

        if not self.gpu_url:
            raise RuntimeError("PLACER GPU URL is not configured")
        output = LocalHttpRunClient(
            self.gpu_url, self.gpu_token, self.gpu_timeout_s
        ).run(payload, on_job_id=on_job_id)
        if not isinstance(output, dict):
            raise RuntimeError(f"PLACER output missing/invalid: {output!r}")
        scores = output.get("scores")
        if not isinstance(scores, list) or not scores:
            raise RuntimeError(f"PLACER returned no scored models: {output!r}")
        return output


def summarize(output: dict[str, Any], *, prmsd_cutoff: float = DEFAULT_PRMSD_CUTOFF) -> dict[str, Any]:
    """The few numbers a reader wants out of a PLACER run.

    `pass_rate` is the share of sampled models whose predicted ligand RMSD is
    under the cutoff -- one confident model among fifty says less about a site
    than forty do.
    """
    rows = [r for r in (output.get("scores") or []) if isinstance(r, dict)]
    values = [r.get("prmsd") for r in rows]
    numeric = [float(v) for v in values if isinstance(v, (int, float))]
    best = output.get("best") if isinstance(output.get("best"), dict) else (rows[0] if rows else {})
    under = [v for v in numeric if v < float(prmsd_cutoff)]
    return {
        "model_count": len(rows),
        "prmsd_best": min(numeric) if numeric else None,
        "prmsd_mean": (sum(numeric) / len(numeric)) if numeric else None,
        "prmsd_cutoff": float(prmsd_cutoff),
        "pass_count": len(under),
        "pass_rate": (len(under) / len(numeric)) if numeric else None,
        "trustworthy": bool(numeric) and min(numeric) < float(prmsd_cutoff),
        "best": best,
    }
