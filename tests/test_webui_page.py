"""WebUI 前端页面（views/attention-gate/index.html）离线完整性测试。

不连接任何模型或网络：用 Node 的最小 DOM mock 跑一遍页面初始化与渲染逻辑，
确保 overview / decision / traces 的返回字段结构都能被正确渲染。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "views" / "attention-gate" / "index.html"


class WebUiHtmlStructureTests(unittest.TestCase):
    def test_all_dollar_id_references_exist_in_dom(self) -> None:
        html = HTML_PATH.read_text(encoding="utf-8")
        ids = set(re.findall(r'id="([^"]+)"', html))
        refs = set(re.findall(r'\$\("([^"]+)"\)', html))
        self.assertEqual(sorted(refs - ids), [])
        self.assertNotIn("starryapi", html)
        self.assertNotIn("glm-5.3", html)

    def test_tabs_present_and_logs_default_collapsed(self) -> None:
        html = HTML_PATH.read_text(encoding="utf-8")
        for key in ("overview", "followup", "gate", "logs"):
            self.assertIn(f'id="tab-{key}"', html)
            self.assertIn(f'id="tab-panel-{key}"', html)
        for did in ("fu-hist-fold", "traces-fold"):
            m = re.search(rf'<details[^>]*id="{did}"[^>]*>', html)
            self.assertIsNotNone(m, did)
            assert m is not None
            self.assertNotIn(" open", m.group(0))  # 默认折叠，不加 open 属性
        self.assertIn('id="live-strip"', html)

    @unittest.skipIf(shutil.which("node") is None, "未安装 Node，跳过 JS 语法检查")
    def test_inline_script_syntax_valid(self) -> None:
        html = HTML_PATH.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
        self.assertEqual(len(scripts), 1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as fh:
            fh.write(scripts[0])
            path = fh.name
        try:
            r = subprocess.run(["node", "--check", path], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            Path(path).unlink(missing_ok=True)


HARNESS = r"""
const fs = require('fs');

class El {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.style = {};
    this.className = '';
    this.textContent = '';
    this.value = '';
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.options = [];
    this._listeners = {};
  }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...cs) { this.children = cs; }
  setAttribute() {}
  addEventListener(ev, fn) { (this._listeners[ev] = this._listeners[ev] || []).push(fn); }
  removeChild(c) { this.children = this.children.filter(x => x !== c); }
  scrollIntoView() {}
  click() {}
}

const htmlText = fs.readFileSync(process.argv[2], 'utf8');
const ids = [...htmlText.matchAll(/id="([^"]+)"/g)].map(m => m[1]);
const elements = {};
for (const id of ids) elements[id] = new El('div');

const overviewPayload = {
  ok: true, version: '0.13.1', mode: 'enforce', window: '24h', now: 1700000000,
  now_text: '2026-12-25 22:30:00',
  funnel: {
    ok: true, pool_not_chosen: 120, prefilter_blocked: 35,
    planner_judged: 50, planner_acts: 14, planner_errors: 0,
    followup_judge_yes: 2, followup_judge_no: 6, followup_judge_error: 1, total_records: 250
  },
  pool_stats: { windows: 160, multi_windows: 40, override_windows: 5 },
  trace_stats: { total: 55, send_ok: 13, send_failed: 1 },
  candidate_pool: { mode: 'enforce', groups: [], window_seconds: 8, merge_seconds: 6, max_candidates: 8, override_margin: 0.5 },
  planner: { provider_id: 'demo_chat', timeout_seconds: 20, context_items: 14, recent_stats: { judged: 50, yes: 14 } },
  followup: {
    config: { enabled: true, after_main_reply: true, backoffs: [30, 60, 90], max_rounds: 4, max_chain_seconds: 900, judge_provider_id: '', judge_provider_label: '跟随当前主聊模型', judge_timeout: 30, respect_quiet_hours: true },
    stats: { windows_opened: 4, windows_closed: 4, judge_yes: 1, judge_no: 2, judge_error: 0, judge_skipped_empty: 3, followup_sent: 1, cancel_direct_bot: 1 },
    active_sessions: [
      { group_id: '1001', chain_depth: 0, segment_index: 0, segment_total: 3, segment_seconds: 30, elapsed_in_segment_s: 12, next_judge_in_s: 18, buffer_count: 3, pending_reply: false },
      { group_id: '1002', chain_depth: 1, segment_index: 1, segment_total: 3, segment_seconds: 60, next_judge_in_s: null, buffer_count: 5, pending_reply: true }
    ]
  },
  judge: { judge_provider_id: 'demo_chat', judge_timeout_seconds: 20, question_count: 0 },
  chat_providers: [{ id: 'demo_chat', model: 'demo-model', enabled: true }]
};

global.document = {
  getElementById(id) { return elements[id] || null; },
  createElement(tag) { return new El(tag); },
  createTextNode(t) { return { textContent: t }; },
  body: new El('body')
};
global.window = {
  confirm: () => false,
  AstrBotPluginPage: {
    ready: () => Promise.resolve(),
    apiGet: (ep, params) => {
      if (ep === 'webui/followup-history') return Promise.resolve({ ok: true, count: 1, total_matched: 1, items: [{ time: '12-26 08:14:09', group_id: '949180063', verdict: 'yes', batch_count: 2, judge_reason: '接梗', provider_id: 'p/d', bot_text_preview: '辛苦了', batch_preview: '过年之前没假了' }] });
      if (ep === 'webui/overview') return Promise.resolve(overviewPayload);
      if (ep === 'webui/decision') return Promise.resolve({ ok: true, provider_id: 'demo_chat', provider_exists: true, timeout_seconds: 20, context_items: 14, providers: [{ id: 'demo_chat', model: 'chat-flash', enabled: true }], note: '统一判词', recent_stats: { judged: 50, yes: 14, no: 36 } });
      if (ep === 'webui/traces') return Promise.resolve({ ok: true, traces: [{ trace_id: 't1', time: '2026-12-25 22:00:00', group_id: '1001', action: 'silence', score: 0.01, reason: 'local_gate_low', event_count: 2 }] });
      if (ep === 'webui/trace') return Promise.resolve({ ok: true, trace_id: 't1', ts: 1700000000, mode: 'enforce', group_id: '1001', action: 'silence', score: 0.01, reason: 'local_gate_low', send_ok: false, events: [{ stage: 'judge', ts: 1700000000, data: { local_gate: { score: 0.01 } } }], extra: { local_gate: { score: 0.01 } } });
      return Promise.resolve({ ok: true });
    },
    apiPost: (ep, body) => Promise.resolve({ ok: true })
  }
};

(async () => {
  try {
    eval(fs.readFileSync(process.argv[3], 'utf8'));
    await new Promise(r => setTimeout(r, 120));
    const assert = require('assert');
    assert.strictEqual(elements['c-pool'].textContent, '120');
    assert.strictEqual(elements['c-fu'].textContent, '2 / 6');
    assert.strictEqual(elements['decision-provider'].value, 'demo_chat');
    assert.ok(String(elements['ver-pill'].textContent).startsWith('v0.13.'));
    assert.ok(elements['fu-sessions'].children.length === 2);
    assert.strictEqual(elements['fu-history-rows'].children.length, 1);
    assert.strictEqual(elements['traces-empty'].hidden, true);
    assert.strictEqual(elements['tab-panel-followup'].hidden, true);
    assert.strictEqual(elements['tab-panel-overview'].hidden, false);
    (elements['tab-followup']._listeners['click'][0])();
    assert.strictEqual(elements['tab-panel-followup'].hidden, false);
    assert.strictEqual(elements['tab-panel-overview'].hidden, true);
    (elements['tab-logs']._listeners['click'][0])();
    assert.strictEqual(elements['tab-panel-logs'].hidden, false);
    assert.strictEqual(elements['tab-panel-followup'].hidden, true);
    (elements['tab-overview']._listeners['click'][0])();
    assert.strictEqual(elements['tab-panel-overview'].hidden, false);
    process.stdout.write('FRONTEND_SMOKE_OK\n');
    process.exit(0);
  } catch (e) {
    console.error(e);
    process.exit(1);
  }
})();
"""


class WebUiRuntimeSmokeTests(unittest.TestCase):
    @unittest.skipIf(shutil.which("node") is None, "未安装 Node，跳过前端渲染冒烟测试")
    def test_page_renders_mock_payloads_without_error(self) -> None:
        html = HTML_PATH.read_text(encoding="utf-8")
        script = re.findall(r"<script>(.*?)</script>", html, flags=re.S)[0]
        with tempfile.TemporaryDirectory() as tmp:
            script_path = Path(tmp) / "page.js"
            html_path = Path(tmp) / "page.html"
            script_path.write_text(script, encoding="utf-8")
            html_path.write_text(html, encoding="utf-8")
            r = subprocess.run(
                ["node", "-", str(html_path), str(script_path)],
                input=HARNESS,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("FRONTEND_SMOKE_OK", r.stdout)


if __name__ == "__main__":
    unittest.main()
