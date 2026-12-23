from __future__ import annotations

import shutil

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # pragma: no cover - exercised via subprocess test
    def load_dotenv(*_args, **_kwargs) -> bool:
        return False

# Load environment variables early
load_dotenv()

from .clients.alphafold2 import AlphaFold2Client
from .clients.alphafold2_runpod import AlphaFold2RunPodClient
from .clients.bioemu_runpod import BioEmuRunPodClient
from .clients.diffdock_runpod import DiffDockRunPodClient
from .clients.esm_embedding import ESMEmbeddingRunPodClient
from .clients.esm_embedding import LocalHTTPESMEmbeddingClient
from .clients.mmseqs import MMseqsClient
from .clients.proteinmpnn import ProteinMPNNClient
from .clients.rosetta_relax import RosettaRelaxClient
from .clients.rfd3_runpod import RFD3RunPodClient
from .clients.runpod import RunPodClient
from .clients.soluprot import SoluProtClient
from .clients.gemini import GeminiClient
from .clients.local_http import LocalHTTPAlphaFold2Client
from .clients.local_http import LocalHTTPBioEmuClient
from .clients.local_http import LocalHTTPBoltz2Client
from .clients.local_http import LocalHTTPESMFoldClient
from .clients.local_http import LocalHTTPDiffDockClient
from .clients.local_http import LocalHTTPMMseqsClient
from .clients.local_http import LocalHTTPRFD3Client
from .clients.local_http import LocalHTTPRosettaRelaxClient
from .clients.thermomp import LocalHTTPThermoMPNNClient
from .clients.ligandmpnn import LigandMPNNClient
from .clients.placer import PlacerClient
from .queue_eta_hook import record_job_duration
from .config import load_config
from .model_providers import ModelProviderStore
from .model_providers import check_provider_endpoints
from .model_providers import provider_api_base
from .pipeline import PipelineRunner


def _provider(store: ModelProviderStore, model_key: str, provider_user: str | None = None) -> dict:
    provider = store.get_effective(model_key, include_secret=True, user_id=provider_user)
    if provider.get("personal_destination") and not provider.get("trusted_endpoint"):
        # Checked again at use: the name may resolve elsewhere than when saved.
        check_provider_endpoints(provider)
    return provider


def _provider_is_http(provider: dict) -> bool:
    return bool(provider.get("enabled", True)) and provider.get("provider_type") == "http_api" and bool(provider.get("base_url"))


def _provider_is_runpod(provider: dict) -> bool:
    return bool(provider.get("enabled", True)) and provider.get("provider_type") == "runpod" and bool(provider.get("endpoint_id"))


def _runpod_for_provider(default_runpod: RunPodClient, provider: dict) -> RunPodClient:
    api_key = str(provider.get("token") or "").strip()
    api_base = provider_api_base(provider)
    if api_base.rstrip("/") != "https://api.runpod.ai/v2":
        # RunPod 호환 게이트웨이(bio_model_portal 등) 경유. 토큰이 없으면
        # 게이트웨이 인증이 깨지므로 기본 클라이언트로 두지 않고 명시한다.
        if not api_key and provider.get("personal_destination"):
            raise ValueError("a personal RunPod-compatible provider needs its own API key")
        return RunPodClient(
            api_key=api_key or default_runpod.api_key,
            ca_bundle=default_runpod.ca_bundle,
            skip_verify=default_runpod.skip_verify,
            timeout_s=default_runpod.timeout_s,
            poll_interval_s=default_runpod.poll_interval_s,
            on_job_complete=default_runpod.on_job_complete,
            api_base=api_base,
        )
    if not api_key:
        return default_runpod
    return RunPodClient(
        api_key=api_key,
        ca_bundle=default_runpod.ca_bundle,
        skip_verify=default_runpod.skip_verify,
        timeout_s=default_runpod.timeout_s,
        poll_interval_s=default_runpod.poll_interval_s,
        on_job_complete=default_runpod.on_job_complete,
    )


def build_runner(*, provider_user: str | None = None) -> PipelineRunner:
    cfg = load_config()
    provider_store = ModelProviderStore(cfg.output_root)
    runpod = RunPodClient(
        api_key=cfg.runpod.api_key,
        ca_bundle=cfg.runpod.ca_bundle,
        skip_verify=cfg.runpod.skip_verify,
        on_job_complete=lambda eid, data: record_job_duration(cfg.output_root, eid, data),
    )
    mmseqs_provider = _provider(provider_store, "mmseqs", provider_user)
    if _provider_is_http(mmseqs_provider):
        mmseqs = LocalHTTPMMseqsClient(
            base_url=mmseqs_provider["base_url"],
            token=mmseqs_provider.get("token") or None,
            timeout_s=float(mmseqs_provider.get("timeout_s") or 21600),
        )
    else:
        mmseqs_endpoint_id = str(mmseqs_provider.get("endpoint_id") or cfg.runpod.mmseqs_endpoint_id)
        mmseqs = MMseqsClient(runpod=_runpod_for_provider(runpod, mmseqs_provider), endpoint_id=mmseqs_endpoint_id)

    proteinmpnn_provider = _provider(provider_store, "proteinmpnn", provider_user)
    if _provider_is_http(proteinmpnn_provider):
        proteinmpnn = ProteinMPNNClient(
            runpod=None,
            endpoint_id=None,
            gpu_url=proteinmpnn_provider["base_url"],
            gpu_token=proteinmpnn_provider.get("token") or None,
            gpu_timeout_s=float(proteinmpnn_provider.get("timeout_s") or 21600),
        )
    elif _provider_is_runpod(proteinmpnn_provider):
        proteinmpnn = ProteinMPNNClient(
            runpod=_runpod_for_provider(runpod, proteinmpnn_provider),
            endpoint_id=str(proteinmpnn_provider["endpoint_id"]),
        )
    elif cfg.proteinmpnn.provider == "gpu_http":
        proteinmpnn = ProteinMPNNClient(
            runpod=None,
            endpoint_id=None,
            gpu_url=cfg.proteinmpnn.gpu_url,
            gpu_token=cfg.proteinmpnn.gpu_token,
            gpu_timeout_s=cfg.proteinmpnn.gpu_timeout_s,
        )
    else:
        proteinmpnn_endpoint_id = str(proteinmpnn_provider.get("endpoint_id") or cfg.runpod.proteinmpnn_endpoint_id or "")
        proteinmpnn = ProteinMPNNClient(runpod=runpod, endpoint_id=proteinmpnn_endpoint_id)

    soluprot = SoluProtClient(url=cfg.services.soluprot_url) if cfg.services.soluprot_url else None
    colabfold = None
    colabfold_provider = _provider(provider_store, "colabfold", provider_user)
    if _provider_is_http(colabfold_provider):
        colabfold = LocalHTTPAlphaFold2Client(
            base_url=colabfold_provider["base_url"],
            token=colabfold_provider.get("token") or None,
            timeout_s=float(colabfold_provider.get("timeout_s") or 21600),
            endpoint_id="local-http-colabfold",
        )
    elif _provider_is_runpod(colabfold_provider):
        colabfold = AlphaFold2RunPodClient(
            runpod=_runpod_for_provider(runpod, colabfold_provider),
            endpoint_id=str(colabfold_provider["endpoint_id"]),
        )
    elif cfg.runpod.colabfold_endpoint_id:
        colabfold = AlphaFold2RunPodClient(runpod=runpod, endpoint_id=cfg.runpod.colabfold_endpoint_id)

    # ESMFold and Boltz-2 fold without an MSA, so they stand in for the
    # AlphaFold clients wherever a run asks for them as its predictor.
    esmfold = None
    esmfold_provider = _provider(provider_store, "esmfold", provider_user)
    if _provider_is_http(esmfold_provider):
        esmfold = LocalHTTPESMFoldClient(
            base_url=esmfold_provider["base_url"],
            token=esmfold_provider.get("token") or None,
            timeout_s=float(esmfold_provider.get("timeout_s") or 21600),
            endpoint_id="local-http-esmfold",
        )

    boltz2 = None
    boltz2_provider = _provider(provider_store, "boltz2", provider_user)
    if _provider_is_http(boltz2_provider):
        boltz2 = LocalHTTPBoltz2Client(
            base_url=boltz2_provider["base_url"],
            token=boltz2_provider.get("token") or None,
            timeout_s=float(boltz2_provider.get("timeout_s") or 21600),
            endpoint_id="local-http-boltz2",
        )

    af2 = None
    af2_provider = _provider(provider_store, "alphafold2", provider_user)
    if _provider_is_http(af2_provider):
        af2 = LocalHTTPAlphaFold2Client(
            base_url=af2_provider["base_url"],
            token=af2_provider.get("token") or None,
            timeout_s=float(af2_provider.get("timeout_s") or 21600),
            endpoint_id="local-http-af2",
        )
    elif _provider_is_runpod(af2_provider):
        af2 = AlphaFold2RunPodClient(
            runpod=_runpod_for_provider(runpod, af2_provider),
            endpoint_id=str(af2_provider["endpoint_id"]),
        )
    elif cfg.runpod.alphafold2_endpoint_id:
        af2 = AlphaFold2RunPodClient(runpod=runpod, endpoint_id=cfg.runpod.alphafold2_endpoint_id)
    elif cfg.services.af2_url:
        af2 = AlphaFold2Client(url=cfg.services.af2_url)

    esm_embedding = None
    esm_embedding_provider = _provider(provider_store, "esm_embedding", provider_user)
    if _provider_is_http(esm_embedding_provider):
        esm_embedding = LocalHTTPESMEmbeddingClient(
            base_url=esm_embedding_provider["base_url"],
            token=esm_embedding_provider.get("token") or None,
            timeout_s=float(esm_embedding_provider.get("timeout_s") or 21600),
        )
    elif _provider_is_runpod(esm_embedding_provider):
        esm_embedding = ESMEmbeddingRunPodClient(
            runpod=_runpod_for_provider(runpod, esm_embedding_provider),
            endpoint_id=str(esm_embedding_provider["endpoint_id"]),
        )

    rfd3 = None
    rfd3_provider = _provider(provider_store, "rfd3", provider_user)
    if _provider_is_http(rfd3_provider):
        rfd3 = LocalHTTPRFD3Client(
            base_url=rfd3_provider["base_url"],
            token=rfd3_provider.get("token") or None,
            timeout_s=float(rfd3_provider.get("timeout_s") or 21600),
        )
    elif _provider_is_runpod(rfd3_provider):
        rfd3 = RFD3RunPodClient(
            runpod=_runpod_for_provider(runpod, rfd3_provider),
            endpoint_id=str(rfd3_provider["endpoint_id"]),
        )
    elif cfg.runpod.rfd3_endpoint_id:
        rfd3 = RFD3RunPodClient(runpod=runpod, endpoint_id=cfg.runpod.rfd3_endpoint_id)

    # BioEmu2 speaks the v1 worker's payload and reply, so the same client
    # class serves it; only the endpoint differs.  Kept as a separate client
    # rather than swapping the v1 one out, so a run picks a version instead of
    # the whole deployment changing under everybody.
    bioemu2 = None
    bioemu2_provider = _provider(provider_store, "bioemu2", provider_user)
    if _provider_is_http(bioemu2_provider):
        bioemu2 = LocalHTTPBioEmuClient(
            base_url=bioemu2_provider["base_url"],
            token=bioemu2_provider.get("token") or None,
            timeout_s=float(bioemu2_provider.get("timeout_s") or 21600),
        )

    bioemu = None
    bioemu_provider = _provider(provider_store, "bioemu", provider_user)
    if _provider_is_http(bioemu_provider):
        bioemu = LocalHTTPBioEmuClient(
            base_url=bioemu_provider["base_url"],
            token=bioemu_provider.get("token") or None,
            timeout_s=float(bioemu_provider.get("timeout_s") or 21600),
        )
    elif _provider_is_runpod(bioemu_provider):
        bioemu = BioEmuRunPodClient(
            runpod=_runpod_for_provider(runpod, bioemu_provider),
            endpoint_id=str(bioemu_provider["endpoint_id"]),
        )
    elif cfg.runpod.bioemu_endpoint_id:
        bioemu = BioEmuRunPodClient(runpod=runpod, endpoint_id=cfg.runpod.bioemu_endpoint_id)

    diffdock = None
    diffdock_provider = _provider(provider_store, "diffdock", provider_user)
    if _provider_is_http(diffdock_provider):
        diffdock = LocalHTTPDiffDockClient(
            base_url=diffdock_provider["base_url"],
            token=diffdock_provider.get("token") or None,
            timeout_s=float(diffdock_provider.get("timeout_s") or 21600),
        )
    elif _provider_is_runpod(diffdock_provider):
        diffdock = DiffDockRunPodClient(
            runpod=_runpod_for_provider(runpod, diffdock_provider),
            endpoint_id=str(diffdock_provider["endpoint_id"]),
        )
    elif cfg.runpod.diffdock_endpoint_id:
        diffdock = DiffDockRunPodClient(runpod=runpod, endpoint_id=cfg.runpod.diffdock_endpoint_id)

    rosetta_relax = None
    rosetta_docker_bin = cfg.rosetta.docker_bin or shutil.which("docker")
    rosetta_provider = _provider(provider_store, "rosetta_relax", provider_user)

    if _provider_is_http(rosetta_provider):
        rosetta_relax = LocalHTTPRosettaRelaxClient(
            base_url=rosetta_provider["base_url"],
            token=rosetta_provider.get("token") or None,
            timeout_s=float(rosetta_provider.get("timeout_s") or cfg.rosetta.timeout_s),
        )
    elif _provider_is_runpod(rosetta_provider):
        rosetta_relax = RosettaRelaxClient(
            runpod_endpoint_id=str(rosetta_provider["endpoint_id"]),
            runpod_api_key=str(rosetta_provider.get("token") or cfg.runpod.api_key),
            timeout_s=cfg.rosetta.timeout_s,
        )
    elif cfg.runpod.relax_endpoint_id:
        rosetta_relax = RosettaRelaxClient(
            runpod_endpoint_id=cfg.runpod.relax_endpoint_id,
            runpod_api_key=cfg.runpod.api_key,
            timeout_s=cfg.rosetta.timeout_s,
        )
    elif cfg.rosetta.relax_binary and cfg.rosetta.score_binary and cfg.rosetta.database_path:
        rosetta_relax = RosettaRelaxClient(
            relax_binary=cfg.rosetta.relax_binary,
            score_binary=cfg.rosetta.score_binary,
            database_path=cfg.rosetta.database_path,
            timeout_s=cfg.rosetta.timeout_s,
        )
    elif rosetta_docker_bin:
        rosetta_relax = RosettaRelaxClient(
            docker_bin=rosetta_docker_bin,
            docker_image=cfg.rosetta.docker_image or "rosettacommons/rosetta:latest",
            timeout_s=cfg.rosetta.timeout_s,
        )

    thermomp = None
    thermomp_provider = _provider(provider_store, "thermomp", provider_user)
    if _provider_is_http(thermomp_provider):
        thermomp = LocalHTTPThermoMPNNClient(
            base_url=thermomp_provider["base_url"],
            token=thermomp_provider.get("token") or None,
            timeout_s=float(thermomp_provider.get("timeout_s") or 3600),
        )
    elif _provider_is_runpod(thermomp_provider):
        # RunPod 호환 게이트웨이(예: bio_model_portal) 경유.
        thermomp = LocalHTTPThermoMPNNClient(
            base_url=f"{provider_api_base(thermomp_provider)}/{thermomp_provider['endpoint_id']}",
            token=str(thermomp_provider.get("token") or "").strip() or None,
            timeout_s=float(thermomp_provider.get("timeout_s") or 3600),
        )

    gemini = None
    if cfg.gemini.api_key:
        gemini = GeminiClient(api_key=cfg.gemini.api_key, model_name=cfg.gemini.model_name)

    # LigandMPNN and PLACER are GPU HTTP workers only: both read an install
    # that already sits on the lab's GPU host, so there is no serverless image
    # of either to fall back to.
    ligandmpnn = None
    ligandmpnn_provider = _provider(provider_store, "ligandmpnn", provider_user)
    if _provider_is_http(ligandmpnn_provider):
        ligandmpnn = LigandMPNNClient(
            gpu_url=ligandmpnn_provider["base_url"],
            gpu_token=ligandmpnn_provider.get("token") or None,
            gpu_timeout_s=float(ligandmpnn_provider.get("timeout_s") or 21600),
        )

    placer = None
    placer_provider = _provider(provider_store, "placer", provider_user)
    if _provider_is_http(placer_provider):
        placer = PlacerClient(
            gpu_url=placer_provider["base_url"],
            gpu_token=placer_provider.get("token") or None,
            gpu_timeout_s=float(placer_provider.get("timeout_s") or 21600),
        )

    return PipelineRunner(
        output_root=cfg.output_root,
        mmseqs=mmseqs,
        proteinmpnn=proteinmpnn,
        soluprot=soluprot,
        colabfold=colabfold,
        af2=af2,
        esmfold=esmfold,
        boltz2=boltz2,
        rfd3=rfd3,
        bioemu=bioemu,
        bioemu2=bioemu2,
        diffdock=diffdock,
        rosetta_relax=rosetta_relax,
        thermomp=thermomp,
        ligandmpnn=ligandmpnn,
        placer=placer,
        esm_embedding=esm_embedding,
        gemini=gemini,
    )
