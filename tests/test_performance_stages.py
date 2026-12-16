import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
if "openai" not in sys.modules:
    openai_stub = types.ModuleType("openai")
    openai_stub.OpenAI = object
    sys.modules["openai"] = openai_stub
if "dotenv" not in sys.modules:
    dotenv_stub = types.ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda: None
    sys.modules["dotenv"] = dotenv_stub


class FakeClient:
    enabled = True

    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def complete_json(self, _system, payload):
        self.payloads.append(payload)
        return self.responses.pop(0)


class PerformanceStagesTest(unittest.TestCase):
    def test_action_stage_sends_compact_context_and_replaces_only_actions(self):
        from src.performance.action import ActionSelectionStage

        actions = [
            SimpleNamespace(action_id="Talk", description="温和说话", compatible_states=["standing"]),
            SimpleNamespace(action_id="Wave", description="挥手", compatible_states=["standing"]),
        ]
        client = FakeClient([{"results": [{
            "event_index": 0,
            "actions": [{"character": "A", "action": "Wave", "motion_detail": "Wave briefly"}],
        }]}])
        script = [{
            "scene information": {"who": ["A"], "what": "A 向朋友道别"},
            "initial position": [{"character": "A", "position": "P1", "state": "standing"}],
            "scene": [{
                "speaker": "A", "content": "再见。", "actions": [{"character": "A", "action": "Talk"}],
                "shot_description": "A 在门口挥手。", "current position": [{"character": "A", "position": "P1"}],
            }],
        }]

        result = ActionSelectionStage(script, actions, client).run()["script"]

        self.assertEqual("Wave", result[0]["scene"][0]["actions"][0]["action"])
        event = client.payloads[0]["events"][0]
        self.assertEqual({"event_index", "characters", "current_actions", "locked_action_characters", "script_description", "visual_description"}, set(event))
        self.assertNotIn("current position", event)

    def test_standing_argument_falls_back_to_a_real_seated_action(self):
        from src.performance.action import ActionSelectionStage
        from src.resource_loader import ResourceLoader

        beat = {"speaker": "捷风", "content": "我想把话说清楚。", "actions": [],
                "shot_description": "捷风坐着和朋友争论。"}
        script = [{"initial position": [{"character": "捷风", "state": "sitting"}], "scene": [beat]}]
        client = FakeClient([{"results": [{"event_index": 0, "actions": [
            {"character": "捷风", "action": "Standing Arguing 2", "motion_detail": "Leaps to her feet"},
        ]}]}])
        progress = []
        result = ActionSelectionStage(script, ResourceLoader(), client, lambda *event: progress.append(event)).run()
        outcome = result["script"][0]["scene"][0]
        expected = {"character": "捷风", "state": "sitting", "action": "sitting_turn_head1.fbx", "motion_detail": ""}
        self.assertEqual({**beat, "actions": [expected]}, outcome)
        self.assertEqual([], beat["actions"])
        self.assertEqual(1, len(client.payloads))
        self.assertEqual("ACTION_FALLBACK", result["warnings"][0]["code"])
        self.assertIn("sitting_turn_head1.fbx", result["warnings"][0]["message"])
        self.assertEqual(("warning", "action_fallback"), progress[0][:2])

    def test_fallback_uses_same_family_after_a_locked_posture_change(self):
        from src.performance.action import ActionSelectionStage

        assets = [
            SimpleNamespace(action_id="Standing Clap 2", description="拍手", compatible_states=["standing"]),
            SimpleNamespace(action_id="sitting_clap1.fbx", description="坐姿拍手", compatible_states=["sitting"]),
            SimpleNamespace(action_id="sitting_turn_head1.fbx", description="转头看", compatible_states=["sitting"]),
        ]
        transition = {"character": "A", "state": "standing", "action": "Sit Down"}
        script = [{"initial position": [{"character": "A", "state": "standing"}], "scene": [
            {"speaker": "A", "content": "我们坐下聊。", "actions": [transition]},
            {"speaker": "A", "content": "说得好。", "actions": []},
        ]}]
        client = FakeClient([{"results": [
            {"event_index": 0, "actions": []},
            {"event_index": 1, "actions": [{"character": "A", "action": "Standing Clap 2"}]},
        ]}])
        result = ActionSelectionStage(script, assets, client).run()["script"][0]["scene"]
        self.assertEqual([transition], result[0]["actions"])
        self.assertEqual("sitting", result[1]["actions"][0]["state"])
        self.assertEqual("sitting_clap1.fbx", result[1]["actions"][0]["action"])

    def test_no_safe_optional_action_keeps_the_scene_and_warns(self):
        from src.performance.action import ActionSelectionStage

        transition = SimpleNamespace(action_id="Stand Up", description="起身", compatible_states=["sitting"])
        unrelated = SimpleNamespace(action_id="sitting_drink_porridge1.fbx", description="喝粥", compatible_states=["sitting"])
        beat = {"speaker": "A", "content": "我还有句话。", "actions": []}
        script = [{"initial position": [{"character": "A", "state": "sitting"}], "scene": [beat]}]
        client = FakeClient([{"results": [{"event_index": 0, "actions": [{"character": "A", "action": "Unknown"}]}]}])
        result = ActionSelectionStage(script, [transition, unrelated], client).run()
        self.assertEqual(script, result["script"])
        self.assertIn("跳过该角色的动画", result["warnings"][0]["message"])

    def test_fallback_preserves_the_existing_action_linked_to_an_interaction(self):
        from src.performance.action import ActionSelectionStage

        assets = [
            SimpleNamespace(action_id="Seat Gesture", description="坐姿手势", compatible_states=["sitting"]),
            SimpleNamespace(action_id="Seat Idle", description="保持坐姿", compatible_states=["sitting"]),
        ]
        original = {"character": "A", "state": "sitting", "action": "Seat Gesture", "motion_detail": "Reach toward the cup",
                    "then-interact": {"target": "Cup", "action": "Pickup"}}
        idle = {"character": "A", "state": "sitting", "action": "Seat Idle"}
        script = [{"initial position": [{"character": "A", "state": "sitting"}], "scene": [
            {"speaker": "A", "content": "把杯子递给我。", "actions": [original, idle]},
        ]}]
        client = FakeClient([{"results": [{"event_index": 0, "actions": [{"character": "A", "action": "Unknown"}]}]}])
        result = ActionSelectionStage(script, assets, client).run()
        self.assertEqual([original], result["script"][0]["scene"][0]["actions"])

    def test_expression_stage_sends_only_expression_and_text_context(self):
        from src.performance.expression import ExpressionSelectionStage
        from src.resource_loader import ResourceLoader

        loader = ResourceLoader()
        client = FakeClient([{"results": [{
            "event_index": 0,
            "emotion": [{"character": "阿福", "emotion": "happy_soft", "emotionStyle": "steady"}],
            "confidence": 0.9,
            "reason": "重逢时克制地高兴",
        }]}])
        script = [{
            "scene information": {"who": ["阿福"], "what": "阿福与家人重逢"},
            "initial position": [],
            "scene": [{
                "speaker": "阿福", "content": "你回来了。", "actions": [{"character": "阿福", "action": "Standing Talking 1"}],
                "emotion": "normal", "shot_description": "阿福望向门口，笑意渐起。",
            }],
        }]

        result = ExpressionSelectionStage(script, loader, client).run()["script"]

        self.assertEqual("pixar_cartoon", result[0]["scene information"]["emotionLibrary"])
        self.assertEqual("happy_soft", result[0]["scene"][0]["emotion"][0]["emotion"])
        event = client.payloads[0]["events"][0]
        self.assertEqual({"event_index", "current_emotion", "script_description", "visual_description"}, set(event))
        self.assertNotIn("actions", event)

    def test_action_stage_clears_stale_actions_from_empty_shots(self):
        from src.performance.action import ActionSelectionStage

        actions = [SimpleNamespace(action_id="Wave", description="挥手", compatible_states=["standing"])]
        client = FakeClient([{"results": [{"event_index": 1, "actions": []}]}])
        script = [{
            "scene information": {"who": ["A"]},
            "initial position": [{"character": "A", "state": "standing"}],
            "scene": [
                {"speaker": "", "content": "窗帘晃动", "actions": [{"character": "A", "action": "Wave"}]},
                {"speaker": "A", "content": "进来了。", "actions": []},
            ],
        }]

        result = ActionSelectionStage(script, actions, client).run()["script"]

        self.assertEqual([], result[0]["scene"][0]["actions"])
        self.assertEqual([1], [event["event_index"] for event in client.payloads[0]["events"]])

    def test_expression_stage_skips_environment_only_empty_shots(self):
        from src.performance.expression import ExpressionSelectionStage
        from src.resource_loader import ResourceLoader

        loader = ResourceLoader()
        client = FakeClient([{"results": [{
            "event_index": 1,
            "emotion": "happy_soft",
            "confidence": 0.8,
            "reason": "人物镜头中露出笑意",
        }]}])
        script = [{
            "scene information": {"who": ["阿福"], "what": "阿福进门"},
            "initial position": [],
            "scene": [
                {"speaker": "", "content": "门缓缓打开。", "actions": [], "emotion": "normal"},
                {"speaker": "阿福", "content": "我回来了。", "actions": [], "emotion": "normal"},
            ],
        }]

        result = ExpressionSelectionStage(script, loader, client).run()["script"]

        self.assertEqual([1], [event["event_index"] for event in client.payloads[0]["events"]])
        self.assertEqual("normal", result[0]["scene"][0]["emotion"])
        self.assertEqual(1.0, result[0]["scene"][0]["confidence"])
        self.assertEqual("happy_soft", result[0]["scene"][1]["emotion"])


if __name__ == "__main__":
    unittest.main()
