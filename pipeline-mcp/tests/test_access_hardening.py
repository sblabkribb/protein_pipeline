"""Authorization, credential-scope and input checks that must not regress."""

from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import pytest

from pipeline_mcp import app
from pipeline_mcp import http_server
from pipeline_mcp import net_guard
from pipeline_mcp.access import nested_prefixes
from pipeline_mcp.access import require_feature_access
from pipeline_mcp.access import run_visible
from pipeline_mcp.auth import AuthConfig
from pipeline_mcp.auth import AuthError
from pipeline_mcp.auth import AuthManager
from pipeline_mcp.auth import _hash_password
from pipeline_mcp.clients.diffdock_runpod import DiffDockRunPodClient
from pipeline_mcp.clients.local_http import LocalHttpRunClient
from pipeline_mcp.http_server import Handler
from pipeline_mcp.login_throttle import MAX_PER_ACCOUNT
from pipeline_mcp.login_throttle import WINDOW_S
from pipeline_mcp.login_throttle import LoginThrottle
from pipeline_mcp.model_providers import ModelProviderStore
from pipeline_mcp.pat_store import PatConfig
from pipeline_mcp.pat_store import PatStore
from pipeline_mcp.session_auth import SessionConfig
from pipeline_mcp.session_auth import SessionManager
from pipeline_mcp.storage import load_status
from pipeline_mcp.tools import ToolDispatcher
from pipeline_mcp.tools import pipeline_request_from_args

ALICE = {"username": "alice", "role": "user"}
ADMIN = {"username": "root", "role": "admin"}


@pytest.fixture
def auth(tmp_path):
    users = {
        name: {"username": name, "role": role, "status": "approved",
               "password_hash": _hash_password("correct horse")}
        for name, role in (("root", "admin"), ("alice", "user"), ("alice_lab", "user"))
    }
    config = AuthConfig(True, tmp_path / ".auth" / "users.json", tmp_path / ".auth" / "secret.key", 60)
    return AuthManager(config, users, b"secret")


@pytest.fixture
def server(monkeypatch, tmp_path, auth):
    runner = SimpleNamespace(output_root=str(tmp_path), gemini=None)
    for name in ("alice_one", "alice_lab_two", "bob_three"):
        run = tmp_path / name
        run.mkdir()
        (run / "status.json").write_text(json.dumps({"state": "completed", "stage": name}))
        (run / "summary.json").write_text("{}")
        (run / "request.json").write_text("{}")
    monkeypatch.setattr(http_server, "_DISPATCHER", ToolDispatcher(runner))
    monkeypatch.setattr(http_server, "_AUTH", auth)
    monkeypatch.setattr(http_server, "_OIDC", None)
    monkeypatch.setattr(http_server, "_SESSIONS", None)
    monkeypatch.setattr(http_server, "_PAT_KEYS", None)
    handler = Handler.__new__(Handler)
    handler.headers = {"Host": "rapid.example"}
    return handler


# --- run ownership -----------------------------------------------------------

@pytest.mark.parametrize("name", [
    "pipeline.status", "pipeline.get_hit_list", "pipeline.list_agent_events",
    "pipeline.explain_agent_event", "pipeline.agent_chat", "pipeline.queue_eta",
    "pipeline.preflight", "pipeline.read_artifact", "pipeline.delete_run",
])
@pytest.mark.parametrize("run_id", ["bob_three", "alice_lab_two"])
def test_every_tool_refuses_somebody_elses_run(server, name, run_id):
    with pytest.raises(AuthError):
        server._call_tool_for_user(dict(ALICE), name, {"run_id": run_id})


@pytest.mark.parametrize("name", ["pipeline.status", "pipeline.read_artifact", "pipeline.cancel_run"])
@pytest.mark.parametrize("run_id", ["alice_one/../bob_three", "alice_one\\..\\bob_three"])
def test_own_prefix_does_not_open_a_path_to_another_run(server, name, run_id):
    with pytest.raises(AuthError):
        server._call_tool_for_user(dict(ALICE), name, {"run_id": run_id})


def test_status_is_read_only_from_a_real_run_id(tmp_path):
    (tmp_path / "outputs" / "alice_one").mkdir(parents=True)
    (tmp_path / "outputs" / "bob_three").mkdir()
    (tmp_path / "outputs" / "bob_three" / "status.json").write_text('{"state": "completed"}')
    with pytest.raises(ValueError):
        load_status(str(tmp_path / "outputs"), "alice_one/../bob_three")
    assert load_status(str(tmp_path / "outputs"), "bob_three") == {"state": "completed"}


def test_compare_refuses_a_foreign_baseline_and_never_picks_one(server):
    with pytest.raises(AuthError):
        server._call_tool_for_user(
            dict(ALICE), "pipeline.compare_runs",
            {"run_id": "alice_one", "baseline_run_id": "bob_three"})
    with pytest.raises(ValueError, match="baseline_run_id is required"):
        server._call_tool_for_user(dict(ALICE), "pipeline.compare_runs", {"run_id": "alice_one"})


def test_linked_runs_must_belong_to_the_caller(server):
    with pytest.raises(AuthError):
        server._call_tool_for_user(
            dict(ALICE), "pipeline.save_round", {"linked_run_ids": ["alice_one", "bob_three"]})


def test_list_runs_filters_before_the_limit(server):
    out = server._call_tool_for_user(dict(ALICE), "pipeline.list_runs", {"limit": 1})
    assert out["runs"] == ["alice_one"]
    everything = server._call_tool_for_user(dict(ADMIN), "pipeline.list_runs", {})
    assert set(everything["runs"]) == {"alice_one", "alice_lab_two", "bob_three"}


def test_agent_chat_without_a_run_uses_the_callers_latest(server):
    out = server._call_tool_for_user(dict(ALICE), "pipeline.agent_chat", {"prompt": "status"})
    assert out["run_id"] == "alice_one"


@pytest.mark.parametrize("name", ["pipeline.af2_predict", "pipeline.diffdock"])
def test_single_model_runs_are_filed_under_the_caller(server, monkeypatch, name):
    seen = {}
    monkeypatch.setattr(server, "_dispatcher_for_tool", lambda *_: SimpleNamespace(
        call_tool=lambda _name, args: seen.update(args) or {}))
    server._call_tool_for_user(dict(ALICE), name, {})
    assert seen["run_id"].startswith("alice_")
    server._call_tool_for_user(dict(ALICE), name, {"run_id": "bob_three"})
    assert seen["run_id"] == "alice_bob_three"


def test_nested_username_is_not_a_shared_prefix():
    user = {**ALICE, "nested_run_prefixes": nested_prefixes("alice", ["alice", "alice_lab", "alicex"])}
    assert user["nested_run_prefixes"] == ["alice_lab"]
    assert run_visible(user, "alice_one")
    assert not run_visible(user, "alice_lab_two")
    assert not run_visible(user, "alicex_one")


def test_assistant_tools_follow_the_same_rules(server, monkeypatch):
    results = {}

    def fake_turn(_provider, _model, _key, _messages, execute, system):
        results["runs"] = execute("pipeline_list_runs", {"user": ADMIN})
        results["status"] = execute("pipeline_status", {"run_id": "bob_three"})
        return {"reply": "", "actions": []}

    monkeypatch.setattr("pipeline_mcp.tools.run_chat_turn", fake_turn)
    server._call_tool_for_user(dict(ALICE), "chat.send", {"messages": []})
    assert results["runs"]["runs"] == ["alice_one"]
    assert "not allowed" in results["status"]["error"]


def test_chat_attachments_are_private_to_the_account(server, monkeypatch):
    monkeypatch.setattr("pipeline_mcp.tools.run_chat_turn", lambda *a, **k: {"reply": ""})
    args = {"session_id": "s1", "messages": [{"role": "user", "content": "x"}],
            "attachments": [{"name": "t.pdb", "base64": "QVRPTQ=="}]}
    server._call_tool_for_user(dict(ALICE), "chat.send", args)
    listed = server._call_tool_for_user(dict(ALICE), "chat.list_attachments", {"session_id": "s1"})
    assert [a["name"] for a in listed["attachments"]] == ["t.pdb"]
    other = server._call_tool_for_user(
        {"username": "bob", "role": "user"}, "chat.list_attachments", {"session_id": "s1"})
    assert other["attachments"] == []


def test_a_user_edits_a_personal_charter_not_the_shared_one(server, monkeypatch):
    # Admin-only while goal-based design is unfinished; storage must stay
    # per-user for when it opens up.
    monkeypatch.setattr(http_server, "_ADMIN_ONLY_TOOLS", frozenset())

    def charter(user):
        rows = server._call_tool_for_user(dict(user), "pipeline.list_council_skills", {})["skills"]
        return {r["expert_id"]: r["charter"] for r in rows}["experiment"]

    builtin = charter(ALICE)
    server._call_tool_for_user(dict(ALICE), "pipeline.save_council_skill",
                               {"expert_id": "experiment", "charter": "mine"})
    assert charter(ALICE) == "mine"
    assert charter(ADMIN) == builtin
    server._call_tool_for_user(dict(ADMIN), "pipeline.save_council_skill",
                               {"expert_id": "experiment", "charter": "shared"})
    assert charter({"username": "bob", "role": "user"}) == "shared"
    server._call_tool_for_user(dict(ALICE), "pipeline.reset_council_skill", {"expert_id": "experiment"})
    assert charter(ALICE) == "shared"


# --- identities --------------------------------------------------------------

def test_sso_name_does_not_inherit_a_local_role(auth):
    out = auth.resolve_external_user({"username": "root", "role": "user", "subject": "s"})
    assert out["role"] == "user"
    assert auth.users["root"]["role"] == "admin"
    vouched = auth.resolve_external_user({"username": "root", "role": "admin", "subject": "s"})
    assert vouched["role"] == "admin"


def test_a_reused_sso_name_is_not_the_old_account(auth):
    auth.resolve_external_user({"username": "carol", "role": "admin", "subject": "one"})
    same = auth.resolve_external_user({"username": "carol", "role": "user", "subject": "one"})
    assert (same["role"], same["status"]) == ("admin", "approved")
    other = auth.resolve_external_user({"username": "carol", "role": "user", "subject": "two"})
    assert (other["role"], other["status"]) == ("user", "pending")


def test_colliding_run_prefix_needs_approval(auth):
    auth.resolve_external_user({"username": "a@b.kr", "role": "user", "subject": "1"})
    out = auth.resolve_external_user({"username": "a_b.kr", "role": "user", "subject": "2"})
    assert out["status"] == "pending"


def _keys(tmp_path):
    return PatStore(PatConfig(store_path=tmp_path / "keys.json", default_ttl_days=1))


def test_key_and_session_follow_the_account(server, auth, tmp_path, monkeypatch):
    keys = _keys(tmp_path)
    sessions = SessionManager(SessionConfig(tmp_path / ".auth" / "sessions.json", "kbf", 60, 60, 60))
    monkeypatch.setattr(http_server, "_PAT_KEYS", keys)
    monkeypatch.setattr(http_server, "_SESSIONS", sessions)
    token = keys.create_key({"username": "root", "role": "admin"})["token"]
    cookie = sessions.create_local_session({"username": "root", "role": "admin"})
    for headers in ({"Authorization": f"Bearer {token}"}, {"Cookie": f"kbf={cookie}"}):
        auth.users["root"].update(role="admin", status="approved")
        server.headers = headers
        assert server._require_user()["role"] == "admin"
        auth.update_user(username="root", role="user", status="disabled")
        demoted = server._require_user()
        assert (demoted["role"], server._user_is_approved(demoted)) == ("user", False)
    del auth.users["root"]
    assert server._require_user() is None


def test_credential_files_are_owner_only(auth, tmp_path):
    auth.config.store_path.parent.mkdir()
    auth.config.store_path.write_text("{}")
    auth.config.store_path.chmod(0o644)
    auth.save()
    _keys(tmp_path).create_key(ALICE)
    SessionManager(SessionConfig(tmp_path / "sessions.json", "kbf", 60, 60, 60)).create_local_session(ALICE)
    for path in (auth.config.store_path, tmp_path / "keys.json", tmp_path / "sessions.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_login_throttle_blocks_then_recovers_without_locking_others_out():
    now = [0.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    for _ in range(MAX_PER_ACCOUNT):
        assert throttle.retry_after("1.1.1.1", "root") == 0
        throttle.failed("1.1.1.1", "root")
    assert throttle.retry_after("1.1.1.1", "ROOT") > 0
    assert throttle.retry_after("2.2.2.2", "root") == 0
    now[0] = WINDOW_S + 1
    assert throttle.retry_after("1.1.1.1", "root") == 0


# --- browser origin ----------------------------------------------------------

@pytest.mark.parametrize("headers, refused", [
    ({}, False),
    ({"Origin": "https://rapid.example"}, False),
    ({"Origin": "https://evil.example"}, True),
    ({"Origin": "null"}, True),
    ({"Origin": "https://evil.example", "Authorization": "Bearer x"}, False),
])
def test_cross_site_posts_are_refused(server, headers, refused):
    server.headers = {"Host": "rapid.example", **headers}
    assert server._cross_site_post() is refused


@pytest.mark.parametrize("allow_all, credentials", [(True, False), (False, True)])
def test_wildcard_cors_never_allows_credentials(server, monkeypatch, allow_all, credentials):
    monkeypatch.setattr(http_server, "_ALLOW_ALL_ORIGINS", allow_all)
    monkeypatch.setattr(http_server, "_ALLOWED_ORIGINS", {"https://app.example"})
    server.headers = {"Origin": "https://app.example"}
    sent = {}
    server.send_header = sent.__setitem__
    server._set_cors_headers()
    assert ("Access-Control-Allow-Credentials" in sent) is credentials


# --- model providers ---------------------------------------------------------

@pytest.fixture
def public_dns(monkeypatch):
    table = {"public.example": "93.184.216.34", "inner.example": "10.0.0.5"}
    monkeypatch.setattr(net_guard.socket, "getaddrinfo",
                        lambda host, port, **_k: [(2, 1, 6, "", (table.get(host, host), port))])


@pytest.fixture
def providers(tmp_path, public_dns):
    store = ModelProviderStore(tmp_path)
    store.upsert("esmfold", {"provider_type": "http_api", "base_url": "http://10.0.0.9:1", "token": "shared"})
    return store


@pytest.mark.parametrize("url", [
    "http://public.example", "https://inner.example", "https://127.0.0.1", "https://169.254.169.254",
    "https://[::1]", "https://[::ffff:10.0.0.1]", "https://u:p@public.example", "ftp://public.example",
])
def test_personal_provider_must_be_public_https(providers, url):
    with pytest.raises(ValueError):
        providers.upsert("esmfold", {"provider_type": "http_api", "base_url": url},
                         scope="user", user_id="alice", trusted=False)


def test_shared_token_never_follows_a_personal_address(providers):
    providers.upsert("esmfold", {"base_url": "https://public.example"},
                     scope="user", user_id="alice", trusted=False)
    mine = providers.get_effective("esmfold", include_secret=True, user_id="alice")
    assert (mine["base_url"], mine["token"]) == ("https://public.example", "")
    assert providers.get_effective("esmfold", include_secret=True)["token"] == "shared"
    providers.upsert("esmfold", {"base_url": "https://public.example", "token": "own"},
                     scope="user", user_id="alice", trusted=False)
    assert providers.get_effective("esmfold", include_secret=True, user_id="alice")["token"] == "own"


def test_draft_health_check_does_not_send_the_shared_token(providers, monkeypatch):
    calls = []

    def fake_get(url, headers, **_kwargs):
        calls.append((url, headers))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"ok": True})

    monkeypatch.setattr("pipeline_mcp.model_providers.requests.get", fake_get)
    assert providers.health("esmfold", {"base_url": "https://public.example"}, trusted=False)["ok"]
    assert calls == [("https://public.example/healthz", {})]
    refused = providers.health("esmfold", {"base_url": "https://inner.example"}, trusted=False)
    assert refused["ok"] is False and len(calls) == 1
    providers.health("esmfold", trusted=False)
    assert calls[-1][1] == {"Authorization": "Bearer shared"}


def test_personal_runpod_gateway_does_not_receive_the_shared_key(tmp_path, public_dns):
    store = ModelProviderStore(tmp_path)
    store.upsert("rfd3", {"provider_type": "runpod", "endpoint_id": "e", "api_base": "https://public.example"},
                 scope="user", user_id="alice", trusted=False)
    provider = app._provider(store, "rfd3", "alice")
    with pytest.raises(ValueError, match="own API key"):
        app._runpod_for_provider(SimpleNamespace(api_key="shared"), provider)


def test_worker_redirects_are_not_followed(monkeypatch):
    seen = {}

    def fake_post(url, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(status_code=302, json=lambda: {})

    monkeypatch.setattr("pipeline_mcp.clients.local_http.requests.post", fake_post)
    with pytest.raises(RuntimeError, match="redirect"):
        LocalHttpRunClient("https://public.example").run({})
    assert seen["allow_redirects"] is False


# --- arguments that reach a worker's shell -----------------------------------

@pytest.mark.parametrize("field, value", [
    ("diffdock_config", "x.yaml; id"), ("diffdock_config", "../../etc/passwd"),
    ("diffdock_config", "/etc/passwd"), ("diffdock_extra_args", "--a $(id)"),
    ("diffdock_extra_args", "--a\nid"), ("af2_extra_flags", "--x `id`"),
    ("relax_extra_flags", "-x | id"), ("rfd3_cli_args", "n_batches=1 && id"),
    ("bioemu_env", {"LD_PRELOAD": "/x.so"}), ("rfd3_env", {"PYTHONPATH": "/x"}),
])
def test_shell_syntax_is_refused(field, value):
    with pytest.raises(ValueError, match=field):
        pipeline_request_from_args({"target_fasta": ">a\nACDEFGHIK\n", field: value})


def test_ordinary_flags_still_pass():
    request = pipeline_request_from_args({
        "target_fasta": ">a\nACDEFGHIK\n", "diffdock_config": "conf/default_inference_args.yaml",
        "diffdock_extra_args": "--samples_per_complex 10 --batch_size=5",
        "rfd3_cli_args": "diffusion_batch_size=4 n_batches=1",
        "bioemu_env": {"BIOEMU_COLABFOLD_DIR": "/runpod-volume/bioemu"},
    })
    assert request.diffdock_extra_args == "--samples_per_complex 10 --batch_size=5"


def test_docking_command_is_built_from_safe_parts():
    sent = {}

    class RunPod:
        def run_and_wait_with_job_id(self, _endpoint, payload, on_job_id=None):
            sent.update(payload)
            return "j", {"status": "FAILED"}

    client = DiffDockRunPodClient(RunPod(), "e")
    with pytest.raises(RuntimeError):
        client.dock(protein_pdb="ATOM", ligand_smiles="CC(=O)O", complex_name="../a;id")
    assert sent["pdb_files"][0]["filename"] == "a_id.pdb"
    with pytest.raises(ValueError):
        client.dock(protein_pdb="ATOM", ligand_smiles="CC", config="a.yaml;id")


def test_error_text_hides_internal_addresses_and_paths():
    text = net_guard.public_error_text(RuntimeError(
        "http://127.0.0.1:18101/run failed; see /opt/protein_pipeline/outputs/x.json and https://files.rcsb.org/a"))
    assert "127.0.0.1" not in text and "/opt/" not in text
    assert "https://files.rcsb.org/a" in text


@pytest.mark.parametrize("name", ["pipeline.run", "pipeline.preflight"])
@pytest.mark.parametrize("value", [True, "true", 1, "on"])
def test_evolution_is_admin_only(server, name, value):
    with pytest.raises(AuthError, match="administrators only"):
        server._call_tool_for_user(ALICE, name, {"evolution_mode": value, "target_fasta": ">a\nMKT\n"})


def test_evolution_gate_leaves_normal_requests_and_admins_alone():
    for value in (None, False, "false", 0, ""):
        require_feature_access(ALICE, {"evolution_mode": value})
    require_feature_access(ADMIN, {"evolution_mode": True})


def test_goal_based_tools_are_admin_only(server):
    listed = lambda user: {item["name"] for item in server._list_tools_for_user(user)["tools"]}
    for name in ("pipeline.plan_from_objective", "pipeline.approve_plan", "pipeline.intake_chat"):
        assert name in listed(ADMIN) and name not in listed(ALICE)
        with pytest.raises(AuthError, match="admin required"):
            server._call_tool_for_user(ALICE, name, {})
