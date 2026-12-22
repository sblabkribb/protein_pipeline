from __future__ import annotations

import base64
from dataclasses import dataclass
import secrets
from typing import Any
from collections.abc import Callable

from .local_http import LocalHttpRunClient
from ..models import SequenceRecord


def _b64encode_text(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


# LigandMPNN takes 0 as a seed like any other, so a run left at the default
# would silently always be the same one. The pipeline's convention (see
# clients/proteinmpnn.py) is that 0 means "draw one", and the drawn value is
# recorded so the design can be replayed.
_SEED_SENTINEL = 0


def _resolve_seed(seed: int) -> int:
    value = int(seed)
    if value != _SEED_SENTINEL:
        return value
    return secrets.randbelow(2**31 - 1) + 1


#: The numbers LigandMPNN reports, kept under ITS OWN names.
#:
#: `overall_confidence` and `ligand_confidence` are mean probabilities, so
#: HIGHER is better. ProteinMPNN's `score` is a loss, so LOWER is better.
#: Merging them into one column called `score` would be read backwards by
#: anyone comparing the two models on the same backbone, so this client never
#: writes a `score` key and the two sets of numbers stay side by side.
SCORE_FIELDS = ("overall_confidence", "ligand_confidence", "seq_rec", "T")


@dataclass(frozen=True)
class LigandMPNNClient:
    """LigandMPNN through the GPU HTTP worker, alongside ProteinMPNN.

    LigandMPNN designs with the context the PDB file carries around the protein
    -- ligands, metals, nucleic acids -- which ProteinMPNN never sees. It is a
    SECOND design source, not a replacement: when both are on, each designs the
    same backbone under the same fixed positions and the pipeline filters the
    two sets of sequences together.

    The worker answers in the ProteinMPNN worker's shape, so this returns the
    same (native, samples, raw) triple and the stages downstream do not have to
    know which model wrote a sequence. Only the ids differ: they carry an `lm`
    prefix so pooled designs from the two models cannot collide.
    """

    gpu_url: str | None = None
    gpu_token: str | None = None
    gpu_timeout_s: float = 21600.0

    def design(
        self,
        *,
        pdb_text: str,
        pdb_name: str = "input",
        pdb_path_chains: list[str] | str | None = None,
        fixed_positions: dict[str, list[int]] | None = None,
        model_type: str = "ligand_mpnn",
        checkpoint: str = "",
        num_seq_per_target: int = 16,
        batch_size: int = 1,
        sampling_temp: float = 0.1,
        seed: int = 0,
        use_atom_context: bool = True,
        use_side_chain_context: bool = False,
        ligand_cutoff: float = 8.0,
        on_job_id: Callable[[str], None] | None = None,
    ) -> tuple[SequenceRecord | None, list[SequenceRecord], dict[str, Any]]:
        effective_seed = _resolve_seed(seed)
        payload: dict[str, Any] = {
            "pdb_base64": _b64encode_text(pdb_text),
            "pdb_name": pdb_name,
            "model_type": model_type,
            "num_seq_per_target": int(num_seq_per_target),
            "batch_size": int(batch_size),
            "sampling_temp": str(sampling_temp),
            "seed": int(effective_seed),
            "use_atom_context": bool(use_atom_context),
            "use_side_chain_context": bool(use_side_chain_context),
            "ligand_cutoff": float(ligand_cutoff),
            # The pipeline counts a chain's residues from 1 in file order, the
            # way ProteinMPNN's fixed-positions file does. LigandMPNN's own
            # flag wants the number the PDB file carries instead, so the worker
            # is told which of the two it is being handed. Getting this wrong
            # does not fail: it quietly designs over the residues meant to be
            # kept.
            "fixed_positions_numbering": "index",
        }
        if checkpoint:
            payload["checkpoint"] = checkpoint
        if pdb_path_chains is not None:
            payload["pdb_path_chains"] = pdb_path_chains
        if fixed_positions is not None:
            payload["fixed_positions"] = fixed_positions

        result = self._run_payload(payload, on_job_id=on_job_id)
        native, samples, raw = self._parse_result(result)
        out = dict(raw)
        out["requested_seed"] = int(seed)
        out["effective_seed"] = int(effective_seed)
        return native, samples, out

    def _run_payload(
        self,
        payload: dict[str, Any],
        *,
        on_job_id: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if not self.gpu_url:
            raise RuntimeError("LigandMPNN GPU URL is not configured")
        output = LocalHttpRunClient(
            self.gpu_url, self.gpu_token, self.gpu_timeout_s
        ).run(payload, on_job_id=on_job_id)
        if not isinstance(output, dict):
            raise RuntimeError(f"LigandMPNN GPU output missing/invalid: {output!r}")
        return {"status": "COMPLETED", "output": output}

    @staticmethod
    def _parse_result(
        result: dict[str, Any]
    ) -> tuple[SequenceRecord | None, list[SequenceRecord], dict[str, Any]]:
        if result.get("status") != "COMPLETED":
            raise RuntimeError(f"LigandMPNN job not completed: {result}")
        output = result.get("output")
        if not isinstance(output, dict):
            raise RuntimeError(f"LigandMPNN output missing/invalid: {result}")

        native = output.get("native") or {}
        samples = output.get("samples") or []
        if not isinstance(native, dict) or not isinstance(samples, list):
            raise RuntimeError(f"LigandMPNN output malformed: {output}")

        native_rec: SequenceRecord | None = None
        if native.get("sequence"):
            native_rec = SequenceRecord(
                id=str(native.get("name") or "native"),
                header=str(native.get("header") or "native"),
                sequence=str(native.get("sequence") or ""),
                meta={k: v for k, v in native.items() if k not in {"header", "sequence"}},
            )

        sample_recs: list[SequenceRecord] = []
        for i, s in enumerate(samples, start=1):
            if not isinstance(s, dict) or not s.get("sequence"):
                continue
            meta = {k: v for k, v in s.items() if k not in {"header", "sequence"}}
            # Which model wrote this sequence. The sequence itself is
            # indistinguishable from a ProteinMPNN one by design; the report
            # and anyone reading the table still want to know.
            meta["design_source"] = "ligandmpnn"
            sample_recs.append(
                SequenceRecord(
                    # `lm` keeps these apart from ProteinMPNN's 1, 2, 3 ... when
                    # both models design the same backbone and the two sets are
                    # pooled into one tier.
                    id=f"lm{i}",
                    header=str(s.get("header") or f"ligandmpnn sample_{i}"),
                    sequence=str(s.get("sequence") or ""),
                    meta=meta,
                )
            )

        return native_rec, sample_recs, output
