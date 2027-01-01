"""ESM embedding 워커가 받아들이는 모델 이름.

요청의 model_name 은 from_pretrained 로 가고, from_pretrained 는 그 이름의
저장소를 내려받아 연다. 그래서 운영자가 정한 이름만 통과시키고, 나머지는
내려받기 전에 거부한다.
"""

import base64
import importlib.util
import io
import os
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

import numpy as np
import torch


ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = ROOT / "workers" / "esm_embedding"
MODEL_8M = "facebook/esm2_t6_8M_UR50D"
MODEL_150M = "facebook/esm2_t30_150M_UR50D"
MODEL_650M = "facebook/esm2_t33_650M_UR50D"
MODEL_ENV = ("ESM_MODEL_NAME", "ESM_ALLOWED_MODELS")


def _load_worker_module(name):
    spec = importlib.util.spec_from_file_location(name, WORKER_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # http_server 가 `from embedder import ...` 로 찾고, @dataclass 도 여기서 찾는다.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Output:
    def __init__(self, last_hidden_state):
        self.last_hidden_state = last_hidden_state


class _FakeModel:
    def to(self, device):
        return self

    def eval(self):
        return self

    def __call__(self, input_ids, attention_mask):
        return _Output(torch.ones((*input_ids.shape, 4)))


class _FakeTokenizer:
    def __call__(self, sequences, **kwargs):
        ids = torch.ones((len(sequences), 3), dtype=torch.long)
        return {"input_ids": ids, "attention_mask": torch.ones_like(ids)}


class _Hub:
    """from_pretrained 가 요청받은 이름을 적는다. 네트워크는 쓰지 않는다."""

    def __init__(self):
        self.requested = []

    def tokenizer(self, name, **kwargs):
        self.requested.append(name)
        return _FakeTokenizer()

    def model(self, name, **kwargs):
        self.requested.append(name)
        return _FakeModel()


class _WorkerCase(unittest.TestCase):
    def worker(self, **env):
        clean = {k: v for k, v in os.environ.items() if k not in MODEL_ENV}
        clean.update(env, ESM_DEVICE="cpu", ESM_IDLE_UNLOAD_S="0")
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(sys.modules.pop, "embedder", None)
        module = _load_worker_module("embedder")
        self.hub = _Hub()
        for target, loader in (
            (module.AutoTokenizer, self.hub.tokenizer),
            (module.EsmModel, self.hub.model),
        ):
            p = mock.patch.object(target, "from_pretrained", loader)
            p.start()
            self.addCleanup(p.stop)
        return module

    @staticmethod
    def request(**fields):
        return {"sequences": ["ACDEFG"], **fields}


class ModelAllowlistTest(_WorkerCase):
    def assert_refused(self, module, name):
        with self.assertRaises(ValueError) as caught:
            module.embed_payload(self.request(model_name=name))
        self.assertIn("not allowed", str(caught.exception))
        self.assertEqual(self.hub.requested, [], "must refuse before downloading")

    def assert_embeds(self, module, name):
        result = module.embed_payload(self.request(model_name=name))
        self.assertEqual(result["model_name"], name)
        self.assertEqual(self.hub.requested, [name, name])

    def test_unlisted_model_is_refused_before_download(self):
        self.assert_refused(self.worker(), "someone/else")

    def test_local_path_is_refused_before_download(self):
        self.assert_refused(self.worker(), str(ROOT))

    def test_near_miss_of_an_allowed_name_is_refused(self):
        self.assert_refused(self.worker(), MODEL_8M + "/../x")

    def test_refused_request_keeps_the_resident_model(self):
        module = self.worker()
        module.embed_payload(self.request())
        resident = module._MODEL
        self.hub.requested.clear()
        self.assert_refused(module, "someone/else")
        self.assertIs(module._MODEL, resident)

    def test_built_in_model_is_accepted(self):
        self.assert_embeds(self.worker(), MODEL_8M)

    def test_request_without_a_model_uses_the_configured_one(self):
        module = self.worker(ESM_MODEL_NAME=MODEL_650M)
        result = module.embed_payload(self.request())
        self.assertEqual(result["model_name"], MODEL_650M)

    def test_model_named_by_esm_model_name_is_accepted(self):
        self.assert_embeds(self.worker(ESM_MODEL_NAME=MODEL_650M), MODEL_650M)

    def test_built_in_model_stays_accepted_when_another_is_configured(self):
        # RAPID 클라이언트는 워커 설정과 무관하게 늘 8M 이름을 보낸다.
        self.assert_embeds(self.worker(ESM_MODEL_NAME=MODEL_650M), MODEL_8M)

    def test_models_listed_in_esm_allowed_models_are_accepted(self):
        module = self.worker(ESM_ALLOWED_MODELS=f"{MODEL_650M}, {MODEL_150M} ,")
        self.assert_embeds(module, MODEL_150M)

    def test_empty_entries_in_esm_allowed_models_allow_nothing(self):
        self.assert_refused(self.worker(ESM_ALLOWED_MODELS=" , ,"), "someone/else")


class RapidClientModelTest(_WorkerCase):
    def test_every_model_rapid_asks_for_is_accepted(self):
        source = ROOT / "pipeline-mcp" / "src" / "pipeline_mcp"
        asked = {
            re.search(pattern, (source / name).read_text(encoding="utf-8"), re.M).group(1)
            for name, pattern in (
                ("clients/esm_embedding.py", r'^DEFAULT_ESM_MODEL_NAME = "(.+)"$'),
                ("evolution.py", r'^ESM_MODEL_NAME = "(.+)"$'),
            )
        }
        module = self.worker()
        for name in asked:
            result = module.embed_payload(self.request(model_name=name))
            data = io.BytesIO(base64.b64decode(result["embeddings_npz_b64"]))
            with np.load(data) as loaded:
                self.assertEqual(loaded["embeddings"].shape, (1, 4))


class HttpStatusTest(_WorkerCase):
    def test_refused_model_is_a_client_error(self):
        from fastapi import HTTPException

        self.worker()
        self.addCleanup(sys.modules.pop, "http_server", None)
        server = _load_worker_module("http_server")
        with self.assertRaises(HTTPException) as caught:
            server.embed(self.request(model_name="someone/else"))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("not allowed", caught.exception.detail)
        self.assertEqual(self.hub.requested, [])


if __name__ == "__main__":
    unittest.main()
