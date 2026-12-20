"""Unit tests for the hermes-turbo plugin (no Hermes install required).

Run:  python -m unittest discover -s tests -v
"""

import importlib.util
import unittest
from pathlib import Path

PLUGIN_PATH = Path(__file__).resolve().parent.parent / "plugin" / "__init__.py"


def load_plugin():
    spec = importlib.util.spec_from_file_location("hermes_turbo_plugin", PLUGIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    def __init__(self):
        self.sections = []
        self.hooks = {}

    def register_system_prompt_section(self, id, content, *, position="after_memory", max_chars=4000):
        self.sections.append((id, content, position, max_chars))

    def register_hook(self, name, callback, **kwargs):
        self.hooks.setdefault(name, []).append(callback)


class TurboPluginTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_plugin()
        self.mod._CFG = dict(self.mod._DEFAULTS)
        self.mod.reset_state()
        self.ctx = FakeCtx()
        self.mod.register(self.ctx)
        self.transform = self.ctx.hooks["transform_tool_result"][0]
        self.pre = self.ctx.hooks["pre_tool_call"][0]

    def call(self, i, tool="terminal", args=None, turn="t1", **kw):
        return self.transform(
            tool_name=tool,
            args=args if args is not None else {"command": f"echo {i}"},
            result="ok",
            session_id="s1",
            conversation_id="c1",
            turn_id=turn,
            status=kw.get("status", "success"),
            error_type=kw.get("error_type"),
            error_message=kw.get("error_message"),
        )

    def test_registers_section_and_hooks(self):
        self.assertEqual(len(self.ctx.sections), 1)
        sid, text, pos, max_chars = self.ctx.sections[0]
        self.assertEqual(sid, "hermes-turbo.execution-discipline")
        self.assertEqual(pos, "after_memory")
        self.assertLessEqual(max_chars, 4000)
        self.assertIn("Batch first", text)
        self.assertIn("execute_code", text)
        self.assertIn("transform_tool_result", self.ctx.hooks)
        self.assertIn("pre_tool_call", self.ctx.hooks)

    def test_no_nudge_for_first_calls(self):
        for i in range(5):
            self.assertIsNone(self.call(i))

    def test_checkpoint_at_6_calls(self):
        for i in range(5):
            self.call(i)
        out = self.call(5)
        self.assertIsNotNone(out)
        self.assertIn("[hermes-turbo]", out)
        self.assertIn("6/20", out)

    def test_probe_streak_nudge(self):
        for i in range(2):
            self.assertIsNone(self.call(i, args={"command": f"python - <<'PY'\nprint({i})\nPY"}))
        out = self.call(2, args={"command": "python - <<'PY'\nprint(2)\nPY"})
        self.assertIsNotNone(out)
        self.assertIn("small probe scripts", out)

    def test_command_shape_repeat_nudge(self):
        for i in range(3):
            self.call(i, args={"command": f"python -c \"print('0123456789012345678901234567890123456789', {i})\""})
        out = self.call(3, args={"command": "python -c \"print('0123456789012345678901234567890123456789', 3)\""})
        self.assertIsNotNone(out)
        self.assertIn("same command shape was repeated 4 times", out)

    def test_duplicate_call_nudge(self):
        self.assertIsNone(self.call(0, args={"command": "ls"}))
        out = self.call(1, args={"command": "ls"})
        self.assertIsNotNone(out)
        self.assertIn("duplicate tool call", out)

    def test_error_streak_nudge(self):
        self.assertIsNone(self.call(0, status="error", error_type="ExitCode"))
        out = self.call(1, status="error", error_type="ExitCode")
        self.assertIsNotNone(out)
        self.assertIn("consecutive tool failures", out)

    def test_execute_code_hint_at_three(self):
        for i in range(2):
            self.call(i, tool="execute_code", args={"code": f"print({i})"})
        out = self.call(2, tool="execute_code", args={"code": "print(2)"})
        self.assertIsNotNone(out)
        self.assertIn("execute_code used 3x", out)

    def test_turn_reset(self):
        for i in range(5):
            self.call(i, turn="t1")
        out = self.call(0, turn="t2")
        self.assertIsNone(out)  # fresh turn, no checkpoint yet

    def test_bloat_guard_nudge(self):
        self.assertIn("post_api_request", self.ctx.hooks)
        post = self.ctx.hooks["post_api_request"][0]
        post(session_id="s1", conversation_id="c1", turn_id="t1", usage={"output_tokens": 4000})
        out = self.call(0)
        self.assertIsNotNone(out)
        self.assertIn("previous reply emitted 4000 output tokens", out)

    def test_budget_reached_message(self):
        self.mod._CFG["budget"] = 4
        for i in range(3):
            self.call(i)
        out = self.call(3)
        self.assertIsNotNone(out)
        self.assertIn("tool budget reached (4)", out)

    def test_strict_duplicate_block(self):
        self.mod._CFG["strict_duplicate_block"] = True
        kw = dict(tool_name="terminal", args={"command": "ls"}, session_id="s1", turn_id="t1")
        self.assertIsNone(self.pre(**kw))
        blocked = self.pre(**kw)
        self.assertIsInstance(blocked, dict)
        self.assertEqual(blocked.get("action"), "block")

    def test_non_string_result_preserved(self):
        for i in range(5):
            self.call(i)
        out = self.call(5, args={"command": "x"})
        self.assertIsInstance(out, str)
        self.assertIn("ok", out)


if __name__ == "__main__":
    unittest.main()
