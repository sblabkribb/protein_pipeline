#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import gzip
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import traceback
from typing import Any

try:
    from http_worker_inputs import allowed_env, override_args
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request
except ModuleNotFoundError:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from http_worker_inputs import allowed_env, override_args
    from http_worker_jobs import JobManager, job_id_from_query, job_id_from_request


JOBS = JobManager()
_DEFAULT_RFD3_BIN = Path("/home/pipeline/models/venvs/rfd3/bin/rfd3")
_DEFAULT_RFD3_CKPT = Path("/home/pipeline/models/rfd3/checkpoints/rfd3_latest.ckpt")

_RFD3_INPUT_SPEC_KEYS = {
    "input",
    "atom_array_input",
    "contig",
    "contigs",
    "unindex",
    "length",
    "ligand",
    "cif_parser_args",
    "extra",
    "dialect",
    "select_fixed_atoms",
    "select_unfixed_sequence",
    "select_buried",
    "select_partially_buried",
    "select_exposed",
    "select_hbond_donor",
    "select_hbond_acceptor",
    "select_hotspots",
    "hotspots",
    "hotspot_res",
    "redesign_motif_sidechains",
    "symmetry",
    "ori_token",
    "infer_ori_strategy",
    "plddt_enhanced",
    "is_non_loopy",
    "partial_t",
    "partial_T",
}

_FOUNDRY_ONLY_SPEC_KEYS = {
    "atom_array_input",
    "unindex",
    "ligand",
    "cif_parser_args",
    "extra",
    "dialect",
    "select_fixed_atoms",
    "select_unfixed_sequence",
    "select_buried",
    "select_partially_buried",
    "select_exposed",
    "select_hbond_donor",
    "select_hbond_acceptor",
    "select_hotspots",
    "redesign_motif_sidechains",
    "symmetry",
    "ori_token",
    "infer_ori_strategy",
    "plddt_enhanced",
    "is_non_loopy",
}
_TIMESTEP_ARG = "inference_sampler.num_timesteps"
#: Overrides the worker sets itself.
_RESERVED_OVERRIDES = frozenset({"ckpt_path", "hydra", "inputs", "out_dir"})


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _image() -> str:
    return os.getenv("RFDIFFUSION_IMAGE", "rosettacommons/rfdiffusion:latest")


def _foundry_image() -> str:
    return os.getenv("RFD3_IMAGE", os.getenv("FOUNDRY_RFD3_IMAGE", "")).strip()


def _foundry_bin() -> str | None:
    configured = os.getenv("RFD3_BIN", "").strip()
    if configured:
        return configured if Path(configured).exists() else None
    if _DEFAULT_RFD3_BIN.exists():
        return str(_DEFAULT_RFD3_BIN)
    return shutil.which("rfd3")


def _backend_preference() -> str:
    raw = os.getenv("RFD3_BACKEND", "auto").strip().lower()
    return raw or "auto"


def _has_arg(args: list[str], prefix: str) -> bool:
    return any(arg == prefix or arg.startswith(prefix + "=") for arg in args)


def _coerce_num_timesteps(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return max(2, int(float(str(value).strip())))
    except (TypeError, ValueError):
        return None


def _timesteps_for_preset(value: Any) -> int | None:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in {"smoke", "debug", "smoke_debug", "dev", "development"}:
        return 2
    if raw in {"quick", "test", "fast", "quick_test"}:
        configured = _coerce_num_timesteps(os.getenv("RFD3_QUICK_NUM_TIMESTEPS", "20"))
        if configured is None:
            return 20
        return min(20, max(10, configured))
    if raw in {"", "auto", "default", "design", "real", "production", "foundry_default"}:
        return None
    return _coerce_num_timesteps(raw)


def _payload_num_timesteps(payload: dict[str, Any]) -> int | None:
    for key in ("num_timesteps", "rfd3_num_timesteps"):
        value = _coerce_num_timesteps(payload.get(key))
        if value is not None:
            return value
    return None


def _payload_timestep_preset(payload: dict[str, Any]) -> Any:
    for key in ("timestep_preset", "rfd3_timestep_preset", "quality_preset"):
        if str(payload.get(key) or "").strip():
            return payload.get(key)
    return os.getenv("RFD3_TIMESTEP_PRESET", "")


def _with_timestep_policy(args: list[str], payload: dict[str, Any]) -> list[str]:
    out: list[str] = []
    found = False
    for arg in args:
        if arg.startswith(_TIMESTEP_ARG + "="):
            found = True
            value = _coerce_num_timesteps(arg.split("=", 1)[1])
            out.append(f"{_TIMESTEP_ARG}={value if value is not None else 2}")
        else:
            out.append(arg)
    if found:
        return out

    value = _payload_num_timesteps(payload)
    if value is None:
        value = _timesteps_for_preset(_payload_timestep_preset(payload))
    if value is not None:
        out.append(f"{_TIMESTEP_ARG}={value}")
    return out


def _without_unsupported_batch_args(args: list[str]) -> list[str]:
    # The pipeline's historical RFD3 serverless image accepted these top-level
    # keys. The public RFdiffusion image uses inference.num_designs instead.
    unsupported = {"diffusion_batch_size", "n_batches"}
    return [
        arg
        for arg in args
        if str(arg).split("=", 1)[0].lstrip("-") not in unsupported
    ]


def _json_dict(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(str(text or ""))
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def _payload_inputs(payload: dict[str, Any]) -> dict[str, Any]:
    inputs = payload.get("inputs") if isinstance(payload.get("inputs"), dict) else None
    if inputs is None and str(payload.get("inputs_text") or "").strip():
        inputs = _json_dict(str(payload.get("inputs_text") or ""))
    return dict(inputs or {})


def _looks_like_rfd3_spec(value: dict[str, Any]) -> bool:
    return any(key in value for key in _RFD3_INPUT_SPEC_KEYS)


def _input_specs(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    inputs = _payload_inputs(payload)
    if not inputs:
        return {}
    if _looks_like_rfd3_spec(inputs):
        return {"spec-1": dict(inputs)}
    specs: dict[str, dict[str, Any]] = {}
    for key, value in inputs.items():
        if isinstance(value, dict):
            specs[str(key)] = dict(value)
    return specs


def _first_spec(inputs: dict[str, Any]) -> dict[str, Any]:
    if any(key in inputs for key in {"input", "contig", "contigs", "hotspots", "partial_t", "partial_T", "length"}):
        return inputs
    for value in inputs.values():
        if isinstance(value, dict):
            return dict(value)
    return {}


def _list_arg(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return "[" + ",".join(parts) + "]"
    text = str(value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        return text
    return f"[{text}]"


def _work_input_path(name: Any) -> str:
    basename = Path(str(name or "input.pdb")).name or "input.pdb"
    return f"/work/inputs/{basename}"


def _mounted_input_path(name: Any, *, input_mount: str) -> str:
    raw = str(name or "input.pdb").strip() or "input.pdb"
    if raw.startswith("/work/inputs/"):
        return raw
    basename = Path(raw).name or "input.pdb"
    return f"{str(input_mount).rstrip('/')}/{basename}"


def _build_foundry_inputs(payload: dict[str, Any], *, input_mount: str) -> dict[str, Any]:
    specs = _input_specs(payload)
    if not specs:
        first_input = None
        if isinstance(payload.get("input_files"), dict) and "input.pdb" in payload["input_files"]:
            first_input = "input.pdb"
        specs = {"spec-1": {"input": first_input}} if first_input else {}
    foundry_specs: dict[str, Any] = {}
    for name, spec in specs.items():
        out = dict(spec)
        if "contigs" in out and "contig" not in out:
            out["contig"] = out.pop("contigs")
        if "hotspot_res" in out and "select_hotspots" not in out:
            out["select_hotspots"] = out.pop("hotspot_res")
        if "hotspots" in out and "select_hotspots" not in out:
            out["select_hotspots"] = out.pop("hotspots")
        elif "hotspots" in out:
            out.pop("hotspots", None)
        if "partial_T" in out and "partial_t" not in out:
            out["partial_t"] = out.pop("partial_T")
        else:
            out.pop("partial_T", None)
        if out.get("input"):
            out["input"] = _mounted_input_path(out.get("input"), input_mount=input_mount)
        foundry_specs[str(name)] = out
    return foundry_specs


def _payload_requires_foundry(payload: dict[str, Any]) -> bool:
    for spec in _input_specs(payload).values():
        if any(key in spec for key in _FOUNDRY_ONLY_SPEC_KEYS):
            return True
    return False


def _foundry_cli_args(payload: dict[str, Any], *, num_designs: int) -> list[str]:
    args = _with_timestep_policy(
        override_args(payload.get("cli_args"), field="cli_args", reserved=_RESERVED_OVERRIDES),
        payload,
    )
    if not _has_arg(args, "diffusion_batch_size"):
        args.append(f"diffusion_batch_size={int(num_designs)}")
    if not _has_arg(args, "n_batches"):
        args.append("n_batches=1")
    if not _has_arg(args, "skip_existing"):
        args.append("skip_existing=False")
    ckpt_path = str(os.getenv("RFD3_CKPT_PATH") or "").strip()
    if not ckpt_path and _DEFAULT_RFD3_CKPT.exists():
        ckpt_path = str(_DEFAULT_RFD3_CKPT)
    if ckpt_path:
        args.append(f"ckpt_path={ckpt_path}")
    return args


def _build_foundry_host_command(
    *,
    rfd3_bin: str,
    out_dir: Path,
    inputs_json: Path,
    payload: dict[str, Any],
    num_designs: int,
) -> list[str]:
    args = [
        str(rfd3_bin),
        "design",
        f"out_dir={out_dir}",
        f"inputs={inputs_json}",
    ]
    args.extend(_foundry_cli_args(payload, num_designs=num_designs))
    return args


def _build_foundry_docker_command(
    *,
    image: str,
    work: Path,
    payload: dict[str, Any],
    num_designs: int,
) -> list[str]:
    docker = os.getenv("DOCKER_BIN", "docker")
    command = [
        docker,
        "run",
        "--rm",
        "--gpus",
        "all",
        "-v",
        f"{work}:/work",
    ]
    for key, value in allowed_env(payload.get("env")).items():
        command.extend(["-e", f"{key}={value}"])
    command.extend(
        [
            image,
            "rfd3",
            "design",
            "out_dir=/work/outputs",
            "inputs=/work/rfd3_inputs.json",
        ]
    )
    command.extend(_foundry_cli_args(payload, num_designs=num_designs))
    return command


def _build_inference_args(payload: dict[str, Any], *, output_prefix: str, num_designs: int) -> list[str]:
    args = _without_unsupported_batch_args(shlex.split(str(payload.get("cli_args") or "")))
    spec = _first_spec(_payload_inputs(payload))
    contig = spec.get("contig") or spec.get("contigs")
    input_name = spec.get("input")
    if not input_name and isinstance(payload.get("input_files"), dict) and "input.pdb" in payload["input_files"]:
        input_name = "input.pdb"
    if input_name and not _has_arg(args, "inference.input_pdb"):
        args.append(f"inference.input_pdb={_work_input_path(input_name)}")
    if contig and not _has_arg(args, "contigmap.contigs"):
        args.append(f"contigmap.contigs={_list_arg(contig)}")
    hotspots = spec.get("hotspots") or spec.get("hotspot_res")
    if hotspots and not _has_arg(args, "ppi.hotspot_res"):
        args.append(f"ppi.hotspot_res={_list_arg(hotspots)}")
    partial_t = spec.get("partial_t", spec.get("partial_T"))
    if partial_t is not None and not _has_arg(args, "diffuser.partial_T"):
        args.append(f"diffuser.partial_T={int(float(partial_t))}")
    length = spec.get("length")
    if length and not _has_arg(args, "contigmap.length"):
        args.append(f"contigmap.length={_list_arg(length)}")
    if not _has_arg(args, "inference.output_prefix"):
        args.append(f"inference.output_prefix={output_prefix}")
    if not _has_arg(args, "inference.num_designs"):
        args.append(f"inference.num_designs={int(num_designs)}")
    if not _has_arg(args, "inference.model_directory_path"):
        args.append("inference.model_directory_path=/app/RFdiffusion/models")
    return args


def _write_input_files(root: Path, payload: dict[str, Any]) -> None:
    files = payload.get("input_files")
    if not isinstance(files, dict):
        return
    root.mkdir(parents=True, exist_ok=True)
    for name, value in files.items():
        path = root / Path(str(name)).name
        if isinstance(value, str):
            path.write_text(value, encoding="utf-8")
        elif isinstance(value, dict) and isinstance(value.get("data_b64"), str):
            path.write_bytes(base64.b64decode(value["data_b64"]))


def _write_foundry_inputs_json(path: Path, payload: dict[str, Any], *, input_mount: str) -> dict[str, Any]:
    specs = _build_foundry_inputs(payload, input_mount=input_mount)
    if not specs:
        raise RuntimeError("RFD3 Foundry backend requires inputs or input_files")
    path.write_text(json.dumps(specs, indent=2, sort_keys=True), encoding="utf-8")
    return specs


def _cif_value(value: str | None, default: str = "") -> str:
    if value is None:
        return default
    text = str(value)
    return default if text in {".", "?"} else text


def _cif_to_pdb(cif_text: str) -> str:
    lines = cif_text.splitlines()
    out: list[str] = []
    i = 0
    serial_fallback = 1
    while i < len(lines):
        if lines[i].strip() != "loop_":
            i += 1
            continue
        i += 1
        headers: list[str] = []
        while i < len(lines) and lines[i].strip().startswith("_atom_site."):
            headers.append(lines[i].strip())
            i += 1
        if not headers:
            continue
        header_idx = {name: idx for idx, name in enumerate(headers)}
        while i < len(lines):
            raw = lines[i].strip()
            if not raw or raw == "#" or raw == "loop_" or raw.startswith("_"):
                break
            try:
                values = shlex.split(raw)
            except ValueError:
                values = raw.split()
            if len(values) >= len(headers):
                row = {header: values[idx] for header, idx in header_idx.items()}
                group = _cif_value(row.get("_atom_site.group_PDB"), "ATOM").upper()
                record = "HETATM" if group.startswith("HETATM") else "ATOM"
                try:
                    serial = int(float(_cif_value(row.get("_atom_site.id"), str(serial_fallback))))
                except ValueError:
                    serial = serial_fallback
                serial_fallback = max(serial_fallback + 1, serial + 1)
                atom = _cif_value(
                    row.get("_atom_site.auth_atom_id")
                    or row.get("_atom_site.label_atom_id"),
                    "X",
                )[:4]
                altloc = _cif_value(row.get("_atom_site.label_alt_id"), " ")
                altloc = " " if altloc in {"", "."} else altloc[:1]
                resname = _cif_value(
                    row.get("_atom_site.auth_comp_id")
                    or row.get("_atom_site.label_comp_id"),
                    "UNK",
                )[:3]
                chain = _cif_value(
                    row.get("_atom_site.auth_asym_id")
                    or row.get("_atom_site.label_asym_id"),
                    "A",
                )[:1]
                resseq_raw = _cif_value(
                    row.get("_atom_site.auth_seq_id")
                    or row.get("_atom_site.label_seq_id"),
                    "1",
                )
                try:
                    resseq = int(float(resseq_raw))
                except ValueError:
                    resseq = 1
                icode = _cif_value(row.get("_atom_site.pdbx_PDB_ins_code"), " ")
                icode = " " if icode in {"", "."} else icode[:1]
                x = float(_cif_value(row.get("_atom_site.Cartn_x"), "0"))
                y = float(_cif_value(row.get("_atom_site.Cartn_y"), "0"))
                z = float(_cif_value(row.get("_atom_site.Cartn_z"), "0"))
                occ = float(_cif_value(row.get("_atom_site.occupancy"), "1"))
                b = float(_cif_value(row.get("_atom_site.B_iso_or_equiv"), "0"))
                element = _cif_value(row.get("_atom_site.type_symbol"), atom.strip()[:1]).upper()[:2]
                out.append(
                    f"{record:<6}{serial:5d} {atom:>4}{altloc}{resname:>3} {chain}"
                    f"{resseq:4d}{icode}   {x:8.3f}{y:8.3f}{z:8.3f}"
                    f"{occ:6.2f}{b:6.2f}          {element:>2}\n"
                )
            i += 1
    if not out:
        raise RuntimeError("Foundry RFD3 CIF output did not contain atom_site coordinates")
    out.append("END\n")
    return "".join(out)


def _read_structure_as_pdb(path: Path) -> str:
    suffixes = path.suffixes
    if suffixes[-2:] == [".cif", ".gz"]:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
            return _cif_to_pdb(handle.read())
    if path.suffix == ".cif":
        return _cif_to_pdb(path.read_text(encoding="utf-8", errors="replace"))
    return path.read_text(encoding="utf-8", errors="replace")


def _design_id(path: Path) -> str:
    if path.suffixes[-2:] == [".cif", ".gz"]:
        return path.name[: -len(".cif.gz")]
    return path.stem


def _collect_designs(outputs: Path, *, max_return: int | None = None) -> list[dict[str, Any]]:
    paths = sorted(
        [
            path
            for path in outputs.rglob("*")
            if path.is_file()
            and (
                path.suffix == ".pdb"
                or path.suffix == ".cif"
                or path.suffixes[-2:] == [".cif", ".gz"]
            )
            and "traj" not in path.name.lower()
            and "trajectory" not in path.name.lower()
        ]
    )
    if max_return is not None:
        paths = paths[: int(max_return)]
    return [
        {
            "id": _design_id(path),
            "pdb": _read_structure_as_pdb(path),
            "source": "rfd3" if (path.suffix == ".cif" or path.suffixes[-2:] == [".cif", ".gz"]) else "rfdiffusion",
        }
        for path in paths
    ]


def _output_from_designs(designs: list[dict[str, Any]], *, select_index: int) -> dict[str, Any]:
    if not designs:
        raise RuntimeError("RFdiffusion produced no PDB designs")
    idx = min(max(0, int(select_index)), len(designs) - 1)
    selected = dict(designs[idx])
    return {"selected": selected, "designs": designs, "status": "ok"}


def _health_payload() -> dict[str, Any]:
    docker = shutil.which(os.getenv("DOCKER_BIN", "docker"))
    foundry_bin = _foundry_bin()
    foundry_image = _foundry_image()
    foundry_ready = bool(foundry_bin or (docker and foundry_image))
    return {
        "ok": True,
        "ready": bool(docker or foundry_ready),
        "model": "rfdiffusion/rfd3",
        "docker": docker,
        "docker_exists": bool(docker),
        "image": _image(),
        "backend": _backend_preference(),
        "rfd3_ready": foundry_ready,
        "rfd3_bin": foundry_bin,
        "rfd3_image": foundry_image or None,
    }


def _selected_backend(payload: dict[str, Any]) -> str:
    pref = _backend_preference()
    if pref in {"foundry", "rfd3"}:
        return "foundry"
    if pref in {"legacy", "rfdiffusion"}:
        return "legacy"
    if pref != "auto":
        raise RuntimeError(f"Unsupported RFD3_BACKEND={pref!r}; use auto, foundry, or legacy")
    if _payload_requires_foundry(payload):
        return "foundry"
    if _foundry_bin() or _foundry_image():
        return "foundry"
    return "legacy"


def _run_foundry_design(payload: dict[str, Any], *, job_id: str, timeout_s: int, num_designs: int, max_return: Any, select_index: int) -> dict[str, Any]:
    foundry_bin = _foundry_bin()
    foundry_image = _foundry_image()
    docker = shutil.which(os.getenv("DOCKER_BIN", "docker"))
    if not foundry_bin and not (docker and foundry_image):
        raise RuntimeError(
            "Foundry RFD3 backend is required for this payload, but no RFD3_BIN/rfd3 CLI "
            "or RFD3_IMAGE Docker image is configured. The legacy RFdiffusion image cannot "
            "represent RFD3 fields such as select_fixed_atoms, unindex, ligand, or select_hotspots."
        )
    with tempfile.TemporaryDirectory(prefix="rfd3-", ignore_cleanup_errors=True) as tmp_raw:
        work = Path(tmp_raw)
        inputs = work / "inputs"
        outputs = work / "outputs"
        inputs.mkdir(parents=True, exist_ok=True)
        outputs.mkdir(parents=True, exist_ok=True)
        os.chmod(work, 0o777)
        os.chmod(inputs, 0o777)
        os.chmod(outputs, 0o777)
        _write_input_files(inputs, payload)
        if foundry_image:
            inputs_json = work / "rfd3_inputs.json"
            _write_foundry_inputs_json(inputs_json, payload, input_mount="/work/inputs")
            command = _build_foundry_docker_command(
                image=foundry_image,
                work=work,
                payload=payload,
                num_designs=num_designs,
            )
        else:
            inputs_json = work / "rfd3_inputs.json"
            _write_foundry_inputs_json(inputs_json, payload, input_mount=str(inputs))
            command = _build_foundry_host_command(
                rfd3_bin=str(foundry_bin),
                out_dir=outputs,
                inputs_json=inputs_json,
                payload=payload,
                num_designs=num_designs,
            )
        env = dict(os.environ)
        env.update(allowed_env(payload.get("env")))
        proc = JOBS.run_command(job_id, command, timeout_s=timeout_s, env=env)
        if foundry_image:
            subprocess.run(
                [os.getenv("DOCKER_BIN", "docker"), "run", "--rm", "-v", f"{work}:/work", "--entrypoint", "bash", foundry_image, "-lc", "chmod -R a+rwX /work || true"],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Foundry RFD3 failed exit={proc.returncode}: {' '.join(command)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        output = _output_from_designs(
            _collect_designs(outputs, max_return=int(max_return) if max_return is not None else None),
            select_index=select_index,
        )
        output["stdout_tail"] = proc.stdout[-4000:]
        output["stderr_tail"] = proc.stderr[-4000:]
        output["backend"] = "foundry"
        return output


def _run_legacy_rfdiffusion_design(payload: dict[str, Any], *, job_id: str, timeout_s: int, num_designs: int, max_return: Any, select_index: int) -> dict[str, Any]:
    health = _health_payload()
    if not health["docker_exists"]:
        raise RuntimeError(f"RFdiffusion Docker backend is not ready: {health}")
    with tempfile.TemporaryDirectory(prefix="rfdiffusion-", ignore_cleanup_errors=True) as tmp_raw:
        work = Path(tmp_raw)
        inputs = work / "inputs"
        outputs = work / "outputs"
        inputs.mkdir(parents=True, exist_ok=True)
        outputs.mkdir(parents=True, exist_ok=True)
        os.chmod(work, 0o777)
        os.chmod(inputs, 0o777)
        os.chmod(outputs, 0o777)
        _write_input_files(inputs, payload)
        args = _build_inference_args(payload, output_prefix="/work/outputs/design", num_designs=num_designs)
        docker = os.getenv("DOCKER_BIN", "docker")
        command = [docker, "run", "--rm", "--gpus", "all", "-v", f"{work}:/work", _image(), *args]
        proc = JOBS.run_command(job_id, command, timeout_s=timeout_s)
        subprocess.run(
            [docker, "run", "--rm", "-v", f"{work}:/work", "--entrypoint", "bash", _image(), "-lc", "chmod -R a+rwX /work || true"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"RFdiffusion failed exit={proc.returncode}: {' '.join(command)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        output = _output_from_designs(
            _collect_designs(outputs, max_return=int(max_return) if max_return is not None else None),
            select_index=select_index,
        )
        output["stdout_tail"] = proc.stdout[-4000:]
        output["stderr_tail"] = proc.stderr[-4000:]
        output["backend"] = "legacy"
        return output


def _run_design(payload: dict[str, Any], *, job_id: str = "manual") -> dict[str, Any]:
    timeout_s = int(payload.get("timeout_s") or os.getenv("RFDIFFUSION_TIMEOUT_S", "21600"))
    max_return = payload.get("max_return_designs")
    num_designs = int(max_return or payload.get("num_designs") or 1)
    select_index = int(payload.get("select_index") or 0)
    if _selected_backend(payload) == "foundry":
        return _run_foundry_design(
            payload,
            job_id=job_id,
            timeout_s=timeout_s,
            num_designs=num_designs,
            max_return=max_return,
            select_index=select_index,
        )
    return _run_legacy_rfdiffusion_design(
        payload,
        job_id=job_id,
        timeout_s=timeout_s,
        num_designs=num_designs,
        max_return=max_return,
        select_index=select_index,
    )


class RFDiffusionHTTPWorkerHandler(BaseHTTPRequestHandler):
    server_version = "RFDiffusionHTTPWorker/1.0"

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
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("request JSON must be an object")
            if self.path.rstrip("/") == "/cancel":
                job_id = job_id_from_request(request)
                _json_response(self, HTTPStatus.OK, JOBS.cancel(job_id))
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
                {"ok": False, "status": "FAILED", "error": str(exc), "traceback": traceback.format_exc(limit=8)},
            )

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"{self.address_string()} - {fmt % args}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("RFDIFFUSION_WORKER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("RFDIFFUSION_WORKER_PORT", "18104")))
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), RFDiffusionHTTPWorkerHandler)
    print(f"listening: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
