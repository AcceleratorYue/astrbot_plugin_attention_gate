import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.core.star.plugin_service import PluginServiceRegistry  # noqa: E402
from astrbot.core.star.star import StarMetadata  # noqa: E402
from astrbot.core.utils.plugin_scope import plugin_scope  # noqa: E402

import main as ag_main  # noqa: E402


class AttentionGateServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_provide_sendgate_control_service(self) -> None:
        reg = PluginServiceRegistry()
        meta = StarMetadata(author="AcceleratorYue", name="astrbot_plugin_attention_gate", version=ag_main.VERSION)

        class FakeCtx:
            service = reg

            def get_config(self, umo=None):
                return {}

        plugin = ag_main.AttentionGatePlugin(FakeCtx(), {"enable": True})
        try:
            with plugin_scope(meta.plugin_id), reg._lifecycle(meta):
                await plugin.initialize()
            self.assertTrue(reg.probe("acceleratoryue/astrbot_plugin_attention_gate", "sendgate-control"))
            handle = await reg.require("acceleratoryue/astrbot_plugin_attention_gate", "sendgate-control", timeout=0)
            self.assertFalse(await handle.drop_buffered_message("g1", "missing"))
            st = await handle.stats()
            self.assertIsInstance(st, dict)
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
