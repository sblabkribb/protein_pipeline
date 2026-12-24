# GPU worker request fields

The workers in `deploy/gpu/` check request fields with `http_worker_inputs.py`
(standard library only). A field that is not accepted fails the job with a
message naming it; nothing is started.

| Worker | Accepted |
|---|---|
| BioEmu, BioEmu2, RFD3 | `env`: `PYTORCH_CUDA_ALLOC_CONF`, `XLA_PYTHON_CLIENT_PREALLOCATE` |
| BioEmu | `steering_config_text`, `denoiser_config_text` whose `_target_` entries are BioEmu denoisers or steering terms; configs are sent as text, not as a path |
| BioEmu2 | `checkpoint`: a model name |
| RFD3 | `cli_args`: `key=value` overrides other than `ckpt_path`, `inputs`, `out_dir` and `hydra.*`, which the worker sets |
| DiffDock | `out_dir`: one directory name; `extra_args`: flags with plain values |
| ColabFold, Rosetta relax | `extra_flags`: flags with plain values (no paths) |
| ProteinMPNN | `model_name`: a bundled model |
| AlphaFold 3 | `af3_json` with MSAs, templates and CCD inline rather than as `...Path` |

`pipeline_mcp/net_guard.py` keeps the same `env` and `_target_` lists;
`test_gpu_worker_inputs.py` fails if they differ. To accept another setting,
add it in both places.

## Updating a GPU host

1. Copy `http_worker_inputs.py` next to the workers **first**. They import it at start-up.
2. Copy the changed workers: `af3`, `bioemu`, `bioemu2`, `colabfold`, `diffdock`,
   `mmseqs`, `proteinmpnn`, `rfdiffusion`, `rosetta_relax`. If the host's copy has
   local changes, merge instead of overwriting.
3. Restart those workers one at a time while they are idle, since a restart drops
   running jobs, and check `/healthz` and one small job after each.

`http_worker_jobs.py` and the other workers are unchanged. The order of worker and
orchestrator updates does not matter.
