"""ONNX 模型来源、自动下载与路径独立性测试。"""

from __future__ import annotations

import hashlib
import io
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from send_gate.onnx_rhythm import (  # noqa: E402
    MIN_FILE_BYTES,
    MODELSCOPE_FILE_URL,
    MODELSCOPE_PATHS,
    MODELSCOPE_REPOS,
    REQUIRED_FILES,
    OnnxRhythm,
)


class FakeLogger:
    def debug(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


class FakeConfig:
    def __init__(self, values: dict | None = None) -> None:
        self.values = values or {}

    def get(self, key, default=None):
        return self.values.get(key, default)


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes = b"", headers: dict | None = None) -> None:
        super().__init__(data)
        self.headers = headers or {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class OnnxSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "attention"
        self.config = FakeConfig(
            {
                "send_gate_onnx_enable": True,
                "send_gate_onnx_model_type": "normal",
                "send_gate_onnx_auto_download": True,
            }
        )
        self.rhythm = OnnxRhythm(
            config_getter=self.config.get,
            data_dir_getter=lambda: self.data_dir,
            logger=FakeLogger(),
        )
        self.payloads: dict[str, bytes] = {}
        self.digests: dict[str, str] = {}
        for relative in REQUIRED_FILES:
            size = max(MIN_FILE_BYTES[relative], 1)
            seed = relative.encode("utf-8") + b"-"
            repeats = (size + len(seed) - 1) // len(seed)
            self.payloads[relative] = (seed * repeats)[:size]
            self.digests[relative] = hashlib.sha256(self.payloads[relative]).hexdigest()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _fake_urlopen(self, request, timeout=0):
        url = request.full_url
        remote = url.split("/resolve/master/", 1)[1]
        local = next(key for key, value in MODELSCOPE_PATHS.items() if value == remote)
        data = self.payloads[local]
        if request.get_header("Range"):
            return FakeResponse(
                headers={
                    "Content-Range": f"bytes 0-0/{len(data)}",
                    "X-Linked-Etag": self.digests[local],
                }
            )
        return FakeResponse(data)

    def test_model_path_never_falls_back_to_other_plugin(self) -> None:
        legacy = Path(self.tmp.name) / "astrbot_plugin_debounce" / "models" / "normal"
        legacy.mkdir(parents=True)
        (legacy / "model.onnx").write_bytes(b"x" * 1_000_001)
        path = self.rhythm._model_path()
        self.assertEqual(path, self.data_dir / "models" / "normal")
        self.assertNotIn("debounce", path.as_posix())

    def test_custom_path_is_respected(self) -> None:
        custom = Path(self.tmp.name) / "custom-model"
        self.config.values["send_gate_onnx_model_path"] = str(custom)
        self.assertEqual(self.rhythm._model_path(), custom)

    def test_download_uses_modelscope_files_and_upstream_checksum(self) -> None:
        target = self.data_dir / "models" / "normal"
        seen_urls: list[str] = []

        def fake_urlopen(request, timeout=0):
            seen_urls.append(request.full_url)
            return self._fake_urlopen(request, timeout)

        with patch("urllib.request.urlopen", fake_urlopen):
            self.rhythm._download_all(target)

        self.assertIn(MODELSCOPE_REPOS["normal"], seen_urls[0])
        self.assertIn("/model/model.onnx", " ".join(seen_urls))
        self.assertNotIn("/master/model.onnx", " ".join(seen_urls))
        for relative in REQUIRED_FILES:
            self.assertTrue((target / relative).is_file(), relative)
            self.assertEqual((target / relative).read_bytes(), self.payloads[relative])
        self.assertTrue(self.rhythm._model_complete(target))

    def test_hash_mismatch_redownloads_existing_file(self) -> None:
        target = self.data_dir / "models" / "normal"
        for relative in REQUIRED_FILES:
            bad = target / relative
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_bytes(b"y" * len(self.payloads[relative]))

        with patch("urllib.request.urlopen", self._fake_urlopen):
            self.rhythm._download_all(target)
            self.assertTrue(self.rhythm._model_valid(target))
            self.assertEqual(
                (target / "model.onnx").read_bytes(), self.payloads["model.onnx"]
            )

    def test_remote_metadata_is_read_from_headers(self) -> None:
        url = MODELSCOPE_FILE_URL.format(
            repo=MODELSCOPE_REPOS["normal"], path="model/model.onnx"
        )
        with patch("urllib.request.urlopen", self._fake_urlopen):
            size, digest = self.rhythm._remote_file_meta(url)
        self.assertEqual(size, len(self.payloads["model.onnx"]))
        self.assertEqual(digest, self.digests["model.onnx"])

    def test_incomplete_default_path_is_not_ready(self) -> None:
        self.assertFalse(self.rhythm._model_complete())
        self.assertIsNone(self.rhythm._classifier)
        # 未下载完成时不会读取其它插件目录，也不会伪造分类器。
        self.assertFalse(self.rhythm._model_complete())


class AsyncValidationTests(unittest.IsolatedAsyncioTestCase):
    """校验必须离开事件循环线程，否则会阻塞发送窗口。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "attention"
        self.config = FakeConfig(
            {
                "send_gate_onnx_enable": True,
                "send_gate_onnx_model_type": "normal",
                "send_gate_onnx_auto_download": True,
            }
        )
        self.rhythm = OnnxRhythm(
            config_getter=self.config.get,
            data_dir_getter=lambda: self.data_dir,
            logger=FakeLogger(),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_complete(self) -> Path:
        root = self.rhythm._model_path()
        for relative, minimum in MIN_FILE_BYTES.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x" * max(minimum, 1))
        return root

    async def test_model_valid_async_runs_off_loop_thread(self) -> None:
        self._make_complete()
        seen: list[int] = []
        loop_thread = threading.get_ident()

        def fake_valid(path=None):
            seen.append(threading.get_ident())
            return True

        self.rhythm._model_valid = fake_valid  # type: ignore[method-assign]
        self.assertTrue(await self.rhythm._model_valid_async())
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0], loop_thread)

    async def test_incomplete_model_skips_network_thread(self) -> None:
        seen: list[int] = []

        def fake_valid(path=None):
            seen.append(1)
            return True

        self.rhythm._model_valid = fake_valid  # type: ignore[method-assign]
        self.assertFalse(await self.rhythm._model_valid_async())
        self.assertEqual(seen, [])

    async def test_custom_path_skips_remote_check(self) -> None:
        custom = Path(self.tmp.name) / "custom"
        self.config.values["send_gate_onnx_model_path"] = str(custom)
        for relative, minimum in MIN_FILE_BYTES.items():
            target = custom / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x" * max(minimum, 1))
        seen: list[int] = []

        def fake_valid(path=None):
            seen.append(1)
            return True

        self.rhythm._model_valid = fake_valid  # type: ignore[method-assign]
        self.assertTrue(await self.rhythm._model_valid_async())
        self.assertEqual(seen, [])

    async def test_score_awaits_async_validation(self) -> None:
        self._make_complete()
        calls: list[str] = []

        async def fake_async(path=None):
            calls.append("async")
            return False

        def fake_sync(path=None):  # 不应再被直接调用
            calls.append("sync")
            return True

        self.rhythm._model_valid_async = fake_async  # type: ignore[method-assign]
        self.rhythm._model_valid = fake_sync  # type: ignore[method-assign]
        self.assertIsNone(await self.rhythm.score("你好"))
        self.assertEqual(calls, ["async"])

    async def test_ensure_ready_awaits_async_validation(self) -> None:
        self._make_complete()
        calls: list[str] = []

        async def fake_async(path=None):
            calls.append("async")
            return True

        self.rhythm._model_valid_async = fake_async  # type: ignore[method-assign]

        def fake_load(model_path, tokenizer_path):
            # _load_classifier 在线程里同步执行，测试替身也必须是同步函数。
            return object()

        with patch("send_gate.onnx_rhythm._load_classifier", fake_load):
            await self.rhythm._ensure_ready()
        self.assertEqual(calls, ["async"])


if __name__ == "__main__":
    unittest.main()
