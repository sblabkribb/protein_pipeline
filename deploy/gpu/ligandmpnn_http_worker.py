#!/usr/bin/env python3
"""LigandMPNN as an HTTP worker, speaking the ProteinMPNN worker's contract.

LigandMPNN designs sequences with the context the PDB file carries around the
protein -- ligands, metals, nucleic acids -- which ProteinMPNN never sees. On a
binding pocket or a metal site that is the difference between designing the
fold and designing the site.

The payload and the reply are deliberately the SAME SHAPE as the ProteinMPNN
worker's, so the pipeline can pool what the two models design without the
steps downstream knowing which one wrote a sequence:

    in : pdb_base64 | pdb_text, pdb_name, num_seq_per_target, batch_size,
         sampling_temp, seed, fixed_positions {"A": [1, 2]}, plus this model's
         own model_type / checkpoint / use_atom_context / ligand_cutoff /
         pdb_path_chains.
    out: {"native": {...}, "samples": [{"sample": 1, "sequence": ...}, ...]}

The score columns are NOT mapped onto ProteinMPNN's. This model reports
`overall_confidence` and `ligand_confidence`, mean probabilities where HIGHER
is better, while ProteinMPNN's `score` is a loss where LOWER is better. A
number that reads like `score` but points the other way would be read
backwards by anyone comparing two tables, so each keeps the name its own model
gives it and no `score` key is emitted at all.

The model itself is never downloaded here: --ligandmpnn-dir and the Python of
its virtual environment are the installation that is already on this host.
"""
from __future__ import annotations

import argparse
import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import traceback
from typing import Any

try:
    from http_worker_jobs import (
        worker_gpu_pool,
        ConcurrencyLimiter,
        JobManager,
        job_id_from_query,
        job_id_from_request,
    )
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_jobs import (
        worker_gpu_pool,
        ConcurrencyLimiter,
        JobManager,
        job_id_from_query,
        job_id_from_request,
    )


JOBS = JobManager()

#: Concurrent LigandMPNN jobs. It is the ProteinMPNN network with ligand atoms
#: added to the graph, so the footprint is the same order: ~8GB each.
#: Tune with LIGANDMPNN_MAX_CONCURRENCY.
_LIMITER = ConcurrencyLimiter(
    "LIGANDMPNN",
    4,
    gpu_pool=worker_gpu_pool("LIGANDMPNN"),
    gpu_cost=2,
)

#: The checkpoint each model_type is run with when none is named -- the files
#: get_model_params.sh downloads. The flag that carries one differs per type,
#: which is why the type picks both.
DEFAULT_CHECKPOINTS = {
    "ligand_mpnn": "ligandmpnn_v_32_010_25.pt",
    "protein_mpnn": "proteinmpnn_v_48_020.pt",
    "soluble_mpnn": "solublempnn_v_48_020.pt",
    "global_label_membrane_mpnn": "global_label_membrane_mpnn_v_48_020.pt",
    "per_residue_label_membrane_mpnn": "per_residue_label_membrane_mpnn_v_48_020.pt",
}

#: 'id=1, T=0.1, overall_confidence=0.47' -> the pairs.
_PAIR = re.compile(r"([A-Za-z_]+)=([^,\s]+)")

#: The numbers this model reports, under its own names. See the module
#: docstring for why they are not mapped onto ProteinMPNN's `score`.
_SCORE_FIELDS = ("overall_confidence", "ligand_confidence", "seq_rec", "T")

NAME = "input"  # the structure is copied under this name, so the output path is known

#: LigandMPNN takes 0 as a seed like any other, so a run left at the default
#: would silently always be the same one. 0 means "draw one", and the drawn
#: value is reported back so the design can be repeated.
_SEED_SENTINEL = 0


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _python() -> str:
    return os.getenv(
        "LIGANDMPNN_PYTHON", "/home/pipeline/models/venvs/ligandmpnn/bin/python"
    )


def _ligandmpnn_dir() -> Path:
    return Path(
        os.getenv("LIGANDMPNN_DIR", "/home/pipeline/models/src/LigandMPNN")
    ).expanduser()


def _required_token() -> str | None:
    return os.getenv("LIGANDMPNN_WORKER_TOKEN", "").strip() or None


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "input")).strip("._")
    return cleaned or "input"


def _decode_pdb(payload: dict[str, Any]) -> str:
    raw = payload.get("pdb_base64")
    if isinstance(raw, str) and raw.strip():
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    text = payload.get("pdb_text") or payload.get("pdb_content")
    if isinstance(text, str) and text.strip():
        return text
    raise ValueError("'pdb_base64' or 'pdb_text' is required")


def _resolve_seed(seed: int) -> int:
    value = int(seed)
    if value != _SEED_SENTINEL:
        return value
    return secrets.randbelow(2**31 - 1) + 1


def _chain_residue_numbers(pdb_text: str) -> dict[str, list[str]]:
    """Per chain, the PDB residue numbers of its ATOM residues, in file order.

    Position i of the list is the (i+1)-th residue of that chain, which is what
    the pipeline counts in; the value is what the file calls it.
    """
    chains: dict[str, list[str]] = {}
    seen: dict[str, set[tuple[int, str]]] = {}
    for line in pdb_text.splitlines():
        if not line.startswith("ATOM"):
            continue
        chain = line[21:22].strip() or " "
        try:
            resseq = int(line[22:26])
        except ValueError:
            continue
        icode = line[26:27].strip()
        key = (resseq, icode)
        if key in seen.setdefault(chain, set()):
            continue
        seen[chain].add(key)
        chains.setdefault(chain, []).append(f"{resseq}{icode}")
    return chains


def _fixed_tokens(fixed: object, pdb_text: str, numbering: str) -> str:
    """{"A": [1, 2]} -> "A7 A8", the form this model takes (--fixed_residues).

    The two models do NOT count the same way, and getting this wrong fails
    silently -- the run succeeds and simply designs over the residues that were
    meant to be kept:

    * ProteinMPNN's fixed-positions file counts the residues of a chain from 1
      in file order, and that is what the pipeline hands over.
    * LigandMPNN's --fixed_residues takes the residue NUMBER the PDB file
      itself carries. 4GYT's chain A starts at 7, so "A1" names nothing there
      and the model quietly designs the whole chain.

    So the sequential positions are translated through the file's own
    numbering. `numbering="resseq"` says the caller already counted the file's
    way and passes the tokens through untranslated.
    """
    if not fixed:
        return ""
    if not isinstance(fixed, dict):
        raise ValueError('fixed_positions must be an object such as {"A": [1, 2]}')
    if numbering not in {"index", "resseq"}:
        raise ValueError('fixed_positions_numbering must be "index" or "resseq"')
    by_chain = _chain_residue_numbers(pdb_text) if numbering == "index" else {}
    tokens: list[str] = []
    for chain in sorted(fixed):
        positions = fixed[chain] or []
        if not isinstance(positions, list):
            raise ValueError(f"fixed_positions: chain {chain!r} must hold a list")
        for position in sorted({int(p) for p in positions}):
            if position < 1:
                raise ValueError(f"fixed_positions: chain {chain!r}: positions start at 1")
            if numbering == "resseq":
                tokens.append(f"{chain}{position}")
                continue
            residues = by_chain.get(chain)
            if not residues:
                raise ValueError(
                    f"fixed_positions: chain {chain!r} has no ATOM residues in this structure"
                )
            if position > len(residues):
                raise ValueError(
                    f"fixed_positions: chain {chain!r} has {len(residues)} residues, "
                    f"so position {position} does not exist"
                )
            tokens.append(f"{chain}{residues[position - 1]}")
    return " ".join(tokens)


def _chains_argument(value: object) -> str:
    """'A B' or ['A', 'B'] -> 'A,B': this model separates chains with a comma,
    where ProteinMPNN separates them with a space."""
    if value is None:
        return ""
    parts = value if isinstance(value, list) else re.split(r"[\s,]+", str(value))
    return ",".join(str(p).strip() for p in parts if str(p).strip())


def _checkpoint_flag(model_type: str, checkpoint: str) -> tuple[str, Path]:
    name = (checkpoint or "").strip() or DEFAULT_CHECKPOINTS[model_type]
    if os.path.basename(name) != name:
        raise ValueError(
            "checkpoint: give the file's name, not a path; it is read from the "
            "model's own model_params folder"
        )
    path = _ligandmpnn_dir() / "model_params" / name
    if not path.is_file():
        raise ValueError(f"checkpoint: {path} does not exist (get_model_params.sh downloads it)")
    return f"--checkpoint_{model_type}", path


def _iter_fasta(text: str):
    header: str | None = None
    parts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                yield header, "".join(parts)
            header = line[1:].strip()
            parts = []
            continue
        parts.append(line)
    if header is not None:
        yield header, "".join(parts)


def _join_chains(sequence: str) -> str:
    """This model separates chains with ':', ProteinMPNN's handler writes one
    continuous sequence. Both separators are removed so a design reads the same
    whichever model wrote it."""
    return sequence.replace(":", "").replace("/", "")


def _parse_output_fasta(text: str, *, limit: int) -> dict[str, Any]:
    """The model's seqs/<name>.fa -> the ProteinMPNN worker's reply shape.

    The file holds the input sequence first and then one record per design,
    headed `id=1, T=0.1, overall_confidence=...`.
    """
    records = list(_iter_fasta(text))
    if not records:
        raise RuntimeError("LigandMPNN wrote an empty FASTA file")
    native_header, native_seq = records[0]
    samples: list[dict[str, Any]] = []
    for index, (header, sequence) in enumerate(records[1:], start=1):
        if index > limit:
            # number_of_batches is rounded up when num_seq_per_target is not a
            # multiple of batch_size, so the model may design a few more than
            # were asked for. The caller gets what it asked for.
            break
        fields = _PAIR.findall(header)
        parsed = {key: value for key, value in fields}
        record: dict[str, Any] = {
            "name": f"sample_{index}",
            "sample": index,
            "header": header,
            "sequence": _join_chains(sequence),
        }
        for field in _SCORE_FIELDS:
            if field in parsed:
                try:
                    record[field] = float(parsed[field])
                except ValueError:
                    record[field] = parsed[field]
        samples.append(record)
    if not samples:
        raise RuntimeError("LigandMPNN wrote the input sequence but no design")
    return {
        "native": {
            "name": "native",
            "header": native_header,
            "sequence": _join_chains(native_seq),
        },
        "samples": samples,
        "raw_fasta": text,
    }


def _health_payload() -> dict[str, Any]:
    python = Path(_python())
    model_dir = _ligandmpnn_dir()
    run_py = model_dir / "run.py"
    params = model_dir / "model_params"
    checkpoints = sorted(p.name for p in params.glob("*.pt")) if params.is_dir() else []
    return {
        "ok": True,
        "ready": bool(python.exists() and run_py.is_file() and checkpoints),
        "model": "ligandmpnn",
        "concurrency": _LIMITER.snapshot(),
        "python": str(python),
        "python_exists": python.exists(),
        "ligandmpnn_dir": str(model_dir),
        "run_py_exists": run_py.is_file(),
        "checkpoints": checkpoints,
        "cuda_visible_devices": os.getenv("CUDA_VISIBLE_DEVICES", ""),
    }


@_LIMITER.guard
def _run_design(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    health = _health_payload()
    if not health["ready"]:
        raise RuntimeError(f"LigandMPNN is not ready: {health}")

    model_dir = _ligandmpnn_dir()
    pdb_name = _safe_name(str(payload.get("pdb_name") or "input"))
    pdb_text = _decode_pdb(payload)

    model_type = str(payload.get("model_type") or "ligand_mpnn").strip()
    if model_type not in DEFAULT_CHECKPOINTS:
        raise ValueError("model_type must be one of: " + ", ".join(DEFAULT_CHECKPOINTS))
    flag, checkpoint = _checkpoint_flag(model_type, str(payload.get("checkpoint") or ""))

    num_seq = int(payload.get("num_seq_per_target") or 1)
    batch_size = int(payload.get("batch_size") or 1)
    if num_seq < 1 or batch_size < 1:
        raise ValueError("num_seq_per_target and batch_size must be at least 1")
    # This model asks for batch_size x number_of_batches rather than a total,
    # which cannot express a remainder. Round the batch count up and hand back
    # only as many designs as were asked for (_parse_output_fasta trims).
    number_of_batches = -(-num_seq // batch_size)

    temperature = str(payload.get("sampling_temp") or payload.get("temperature") or "0.1")
    if not re.fullmatch(r"[0-9.]+", temperature):
        raise ValueError("sampling_temp must be a number")
    requested_seed = int(payload.get("seed") or 0)
    effective_seed = _resolve_seed(requested_seed)

    numbering = str(payload.get("fixed_positions_numbering") or "index").strip()
    fixed = _fixed_tokens(payload.get("fixed_positions"), pdb_text, numbering)
    chains = _chains_argument(payload.get("pdb_path_chains") or payload.get("chains_to_design"))

    use_atom_context = bool(payload.get("use_atom_context", True))
    use_side_chain_context = bool(payload.get("use_side_chain_context", False))
    ligand_cutoff = float(payload.get("ligand_cutoff") or 8.0)
    if ligand_cutoff < 0:
        raise ValueError("ligand_cutoff cannot be negative")
    timeout_s = float(payload.get("timeout_s") or os.getenv("LIGANDMPNN_TIMEOUT_S", "7200"))

    with tempfile.TemporaryDirectory(prefix="ligandmpnn-") as tmp_raw:
        tmp = Path(tmp_raw)
        out_dir = tmp / "out"
        out_dir.mkdir()
        # The model runs with its own folder as the working directory, so every
        # path it is handed has to be absolute.
        structure = tmp / f"{NAME}.pdb"
        structure.write_text(pdb_text, encoding="utf-8")

        cmd = [
            _python(),
            str(model_dir / "run.py"),
            "--model_type", model_type,
            flag, str(checkpoint),
            "--pdb_path", str(structure),
            "--out_folder", str(out_dir),
            "--batch_size", str(batch_size),
            "--number_of_batches", str(number_of_batches),
            "--temperature", temperature,
            "--seed", str(effective_seed),
            "--ligand_mpnn_use_atom_context", "1" if use_atom_context else "0",
            "--ligand_mpnn_use_side_chain_context", "1" if use_side_chain_context else "0",
            "--ligand_mpnn_cutoff_for_score", str(ligand_cutoff),
        ]
        if fixed:
            cmd.extend(["--fixed_residues", fixed])
        if chains:
            cmd.extend(["--chains_to_design", chains])

        env = os.environ.copy()
        # Only card 0: the others belong to other people on this host.
        env.setdefault(
            "CUDA_VISIBLE_DEVICES", os.getenv("LIGANDMPNN_CUDA_VISIBLE_DEVICES", "0")
        )

        proc = JOBS.run_command(job_id, cmd, timeout_s=timeout_s, env=env, cwd=str(model_dir))
        if proc.returncode != 0:
            raise RuntimeError(
                f"LigandMPNN failed exit={proc.returncode}: {' '.join(cmd)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )

        fasta_path = out_dir / "seqs" / f"{NAME}.fa"
        if not fasta_path.is_file():
            raise RuntimeError(
                f"LigandMPNN ended without writing seqs/{NAME}.fa. stdout:\n{proc.stdout}"
            )
        output = _parse_output_fasta(
            fasta_path.read_text(encoding="utf-8", errors="replace"), limit=num_seq
        )

    output["pdb_name"] = pdb_name
    output["model_type"] = model_type
    output["checkpoint"] = checkpoint.name
    output["use_atom_context"] = use_atom_context
    output["ligand_cutoff"] = ligand_cutoff
    output["fixed_residues"] = fixed
    output["fixed_positions_numbering"] = numbering
    output["chains_to_design"] = chains
    output["requested_seed"] = requested_seed
    output["effective_seed"] = effective_seed
    output["requested_num_seq_per_target"] = num_seq
    output["sample_count"] = len(output["samples"])
    output["stdout_tail"] = proc.stdout[-4000:]
    output["stderr_tail"] = proc.stderr[-4000:]
    output["command"] = cmd
    return output


class LigandMPNNWorkerHandler(BaseHTTPRequestHandler):
    server_version = "LigandMPNNHTTPWorker/1.0"

    def do_GET(self) -> None:
        route = self.path.split("?", 1)[0].rstrip("/")
        if route == "/healthz":
            _json_response(self, HTTPStatus.OK, _health_payload())
            return
        if route == "/status":
            job_id = job_id_from_query(self.path)
            if not job_id:
                _json_response(self, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "missing id"})
                return
            _json_response(self, HTTPStatus.OK, JOBS.status_response(job_id))
            return
        _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if self.path.rstrip("/") not in {"/run", "/cancel"}:
            _json_response(self, HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        token = _required_token()
        if token and self.headers.get("Authorization") != f"Bearer {token}":
            _json_response(self, HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request JSON must be an object")
            if self.path.rstrip("/") == "/cancel":
                _json_response(self, HTTPStatus.OK, JOBS.cancel(job_id_from_request(request)))
                return
            payload = request.get("input", request)
            if not isinstance(payload, dict):
                raise ValueError("input must be an object")
            job_id = job_id_from_request(request)
            JOBS.submit(job_id, lambda: _run_design(payload, job_id=job_id))
            _json_response(self, HTTPStatus.OK, {"id": job_id, "status": "PENDING"})
        except Exception as exc:
            _json_response(
                self,
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {
                    "ok": False,
                    "status": "FAILED",
                    "error": str(exc),
                    "traceback": traceback.format_exc(limit=8),
                },
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("LIGANDMPNN_WORKER_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port", type=int, default=int(os.getenv("LIGANDMPNN_WORKER_PORT", "18115"))
    )
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), LigandMPNNWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
