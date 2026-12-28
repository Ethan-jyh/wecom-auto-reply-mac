#!/usr/bin/env python3
"""
Offline unit & integration tests for WeCom Auto-Reply Assistant (macOS).
Uses mocked bridge + classifier calls:
  - Requires ZERO API keys
  - Never touches real WeCom windows or sends real messages
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import server


TARGET_GROUP = "国家舆情报告工作总群"


def make_test_config(send_mode: str = "auto") -> dict[str, Any]:
    return {
        "server": {
            "host": "127.0.0.1",
            "port": 18080,
            "poll_interval_seconds": 0.25,
        },
        "classifier": {
            "provider": "bailian",
            "model": "qwen3.8-flash",
            "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "api_key": "dummy-test-key",
            "bypass_proxy": True,
            "enable_thinking": False,
            "timeout_seconds": 2.5,
            "min_chars": 5,
            "auto_threshold": 0.75,
            "draft_threshold": 0.70,
            "fallback_to_regex": False,
            "fallback_classifier": {
                "provider": "bailian",
                "model": "deepseek-v4.1-flash",
                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "api_key": "",
                "bypass_proxy": True,
                "enable_thinking": False,
                "timeout_seconds": 2.5,
            },
        },
        "agent": {
            "enabled": True,
            "send_mode": send_mode,
            "auto_switch_group": True,
            "wake_on_notification_banner": True,
            "always_watch_banners": True,
            "send_on_direct_banner_match": False,
            "log_only_target_groups": True,
            "auto_rehide_after_wake": True,
            "auto_rehide_on_draft": False,
            "wake_banner_keywords": ["群公告", "@所有人"],
            "cooldown_seconds": 5.0,
            "skip_if_self_replied_below": True,
            "ignore_placeholder_messages": True,
            "self_names": ["小明", "我"],
        },
        "rules": [
            {
                "id": "rule-main",
                "name": "工作总群任务招募自动报名",
                "enabled": True,
                "target_groups": [TARGET_GROUP],
                "min_member_count": 100,
                "required_group_members": ["张老师", "李老师", "同学甲", "同学乙"],
                "allowed_senders": [],
                "blocked_senders": [],
                "only_announcements": False,
                "keywords": [],
                "regex": "(?:需|需要|征集|招募|来|招|要)?\\s*[0-9一二三四五六七八九十两]+\\s*(?:个|位|名)\\s*(?:同学|人)",
                "require_mention": "",
                "exclude_keywords": [
                    "拉前",
                    "拉一下前",
                    "只需要前",
                    "拉进群",
                    "已满",
                    "满员",
                    "人数够",
                    "够啦",
                    "够了",
                    "的聊天记录",
                ],
                "cooldown_seconds": 300,
                "reply_mode": "template",
                "reply_template": "报名",
            }
        ],
    }


class MockBridge:
    def __init__(self) -> None:
        self.snapshot_data: dict[str, Any] = {
            "ok": True,
            "minimized": False,
            "hidden": False,
            "trusted": True,
            "pid": 12345,
            "activeChat": {
                "title": TARGET_GROUP,
                "memberCount": 150,
                "groupMembers": ["张老师", "李老师", "同学甲", "同学乙", "小明"],
            },
            "messages": [],
            "sessions": [],
        }
        self.notifications_data: dict[str, Any] = {
            "ok": True,
            "banners": [],
            "wecomState": {"running": True, "pid": 12345, "minimized": False, "hidden": False, "windowCount": 1},
        }
        self.sent_calls: list[dict[str, Any]] = []
        self.wake_calls: int = 0
        self.rehide_calls: int = 0

    def snapshot(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.snapshot_data))

    def notifications(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.notifications_data))

    def wake(self) -> dict[str, Any]:
        self.wake_calls += 1
        self.snapshot_data["minimized"] = False
        self.snapshot_data["hidden"] = False
        self.notifications_data["wecomState"]["minimized"] = False
        return {"ok": True, "action": "wake", "previousAppBundleId": "com.apple.Safari"}

    def hide(self, style: str = "minimize", restore_app: str | None = None) -> dict[str, Any]:
        self.rehide_calls += 1
        return {"ok": True, "action": "hide", "style": style, "restore_app": restore_app}

    def switch_session(self, name: str) -> dict[str, Any]:
        self.snapshot_data["activeChat"]["title"] = name
        return {"ok": True, "action": "switch_session", "session": name}

    def send_message(
        self,
        text: str,
        mode: str = "draft",
        session_name: str | None = None,
        min_members: int = 0,
        required_members: list[str] | None = None,
    ) -> dict[str, Any]:
        self.sent_calls.append({
            "text": text,
            "mode": mode,
            "session_name": session_name,
            "min_members": min_members,
            "required_members": required_members,
        })
        return {"ok": True, "action": "send", "mode": mode, "text": text}

    def close(self) -> None:
        pass


class TestWeComAutoReply(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmpdir.name) / "config.json"
        self.cfg = make_test_config()
        self.cfg_path.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_exact_group_matching(self) -> None:
        self.assertEqual(server.group_matches_target(TARGET_GROUP, [TARGET_GROUP]), TARGET_GROUP)
        self.assertIsNone(server.group_matches_target("国家舆情报告工作群", [TARGET_GROUP]))
        self.assertIsNone(server.group_matches_target(f"{TARGET_GROUP}-讨论组", [TARGET_GROUP]))
        self.assertIsNone(server.group_matches_target("", [TARGET_GROUP]))

    def test_route_a_roster_title_recovery(self) -> None:
        # Empty header title recovers exact group name via memberCount + 4-member roster overlap
        recovered = server.resolve_effective_active_title(
            self.cfg,
            {"title": "", "memberCount": 140, "groupMembers": ["张老师", "李老师", "同学甲", "同学乙"]},
        )
        self.assertEqual(recovered, TARGET_GROUP)

        # Insufficient member count must refuse recovery
        refused_small = server.resolve_effective_active_title(
            self.cfg,
            {"title": "", "memberCount": 25, "groupMembers": ["张老师", "李老师", "同学甲", "同学乙"]},
        )
        self.assertEqual(refused_small, "")

        # Insufficient roster overlap must refuse recovery
        refused_roster = server.resolve_effective_active_title(
            self.cfg,
            {"title": "", "memberCount": 150, "groupMembers": ["路人A", "路人B"]},
        )
        self.assertEqual(refused_roster, "")

    def test_parse_notification_banner_variants(self) -> None:
        g, s, b = server.parse_notification_banner_header_and_body(
            f"企业微信 | {TARGET_GROUP} | 王老师: 需要5位同学完成专题研判"
        )
        self.assertEqual((g, s, b), (TARGET_GROUP, "王老师", "需要5位同学完成专题研判"))

        # macOS 27 3-line banner layout: [group, sender, body]
        g2, s2, b2 = server.parse_notification_banner_header_and_body(
            f"{TARGET_GROUP} | 王老师 | 【日报】新项目需要8位同学，请大家报名"
        )
        self.assertEqual((g2, s2, b2), (TARGET_GROUP, "王老师", "【日报】新项目需要8位同学，请大家报名"))

    def test_exclude_keywords_and_preconditions(self) -> None:
        rule = self.cfg["rules"][0]
        for msg in [
            "人数够啦，谢谢大家",
            "@同学甲 帮我拉前15位同学进群吧",
            "张老师和李老师的聊天记录",
            "报名",
        ]:
            ok, _ = server.check_group_and_sender_preconditions(
                rule=rule,
                group_name=TARGET_GROUP,
                sender="王老师",
                content=msg,
                is_outgoing=False,
                self_names=["小明", "我"],
                min_chars=5,
                member_count=150,
            )
            self.assertFalse(ok, f"Should have blocked: {msg}")

        # Outgoing / self message must always be blocked
        ok_self, _ = server.check_group_and_sender_preconditions(
            rule=rule,
            group_name=TARGET_GROUP,
            sender="小明",
            content="需要5位同学写简报",
            is_outgoing=False,
            self_names=["小明", "我"],
            min_chars=5,
            member_count=150,
        )
        self.assertFalse(ok_self)

    def test_classifier_failover_and_key_inheritance(self) -> None:
        rule = self.cfg["rules"][0]
        seen_calls: list[tuple[str, str]] = []

        def fake_dispatch(cls_cfg: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
            model = cls_cfg.get("model", "")
            key = cls_cfg.get("api_key", "")
            seen_calls.append((model, key))
            if model == "qwen3.8-flash":
                return {"ok": False, "error": "timeout"}
            return {
                "ok": True,
                "provider": "bailian",
                "is_recruitment": True,
                "confidence": 0.96,
                "reply_text": "报名",
                "reason": "明确招募同学",
                "latency_ms": 480,
            }

        with mock.patch.object(server, "_dispatch_semantic_classifier", side_effect=fake_dispatch):
            res = server.evaluate_rule_with_classifier(
                cfg=self.cfg,
                rule=rule,
                group_name=TARGET_GROUP,
                sender="王老师",
                content="【专报】需要6位同学参与调研，请大家报名",
                is_outgoing=False,
                member_count=150,
            )

        self.assertTrue(res["matched"])
        self.assertEqual(res["recommended_mode"], "auto")
        self.assertEqual(res["reply_text"], "报名")
        self.assertIn("[failover]", res["source"])
        # Verify fallback_classifier inherited primary api_key when its own api_key was empty
        self.assertEqual(seen_calls, [("qwen3.8-flash", "dummy-test-key"), ("deepseek-v4.1-flash", "dummy-test-key")])

    def test_baseline_new_message_and_cooldown(self) -> None:
        bridge = MockBridge()
        # Pre-existing recruitment message before startup must NOT trigger!
        bridge.snapshot_data["messages"] = [
            {"fingerprint": "fp-m0", "sender": "王老师", "content": "历史消息：需要5位同学报名", "isOutgoing": False, "isAnnouncement": False}
        ]
        engine = server.WeComAutoReplyEngine(self.cfg_path, bridge=bridge)

        with mock.patch.object(
            server,
            "_dispatch_semantic_classifier",
            return_value={
                "ok": True,
                "provider": "bailian",
                "is_recruitment": True,
                "confidence": 0.98,
                "reply_text": "报名",
                "reason": "新任务招募",
                "latency_ms": 520,
            },
        ) as mock_cls:
            # Poll 1: establishes baseline only -> zero classifier calls, zero sends
            engine.poll_once()
            self.assertEqual(mock_cls.call_count, 0)
            self.assertEqual(len(bridge.sent_calls), 0)

            # Poll 2: new recruitment message arrives -> sends exactly once
            bridge.snapshot_data["messages"].append(
                {"fingerprint": "fp-m1", "sender": "王老师", "content": "【简报】新课题需要8位同学，请有时间的同学报名", "isOutgoing": False, "isAnnouncement": False}
            )
            engine.poll_once()
            self.assertEqual(mock_cls.call_count, 1)
            self.assertEqual(len(bridge.sent_calls), 1)
            self.assertEqual(bridge.sent_calls[0]["text"], "报名")
            self.assertEqual(bridge.sent_calls[0]["mode"], "auto")
            self.assertEqual(bridge.sent_calls[0]["min_members"], 100)

            # Poll 3: another recruitment message immediately after -> blocked by 300s cooldown
            bridge.snapshot_data["messages"].append(
                {"fingerprint": "fp-m2", "sender": "李老师", "content": "补充：再招3位同学一起整理资料", "isOutgoing": False, "isAnnouncement": False}
            )
            engine.poll_once()
            self.assertEqual(len(bridge.sent_calls), 1)

    def test_manual_reply_below_suppresses_duplicate(self) -> None:
        bridge = MockBridge()
        bridge.snapshot_data["messages"] = [
            {"fingerprint": "fp-m0", "sender": "同学甲", "content": "收到", "isOutgoing": False, "isAnnouncement": False}
        ]
        engine = server.WeComAutoReplyEngine(self.cfg_path, bridge=bridge)
        engine.poll_once()  # baseline

        # Both recruitment notice AND user's own manual reply appear in same snapshot
        bridge.snapshot_data["messages"].extend([
            {"fingerprint": "fp-m1", "sender": "王老师", "content": "紧急专题需要4位同学报名", "isOutgoing": False, "isAnnouncement": False},
            {"fingerprint": "fp-m2", "sender": "我", "content": "报名", "isOutgoing": True, "isAnnouncement": False},
        ])
        with mock.patch.object(
            server,
            "_dispatch_semantic_classifier",
            return_value={
                "ok": True,
                "provider": "bailian",
                "is_recruitment": True,
                "confidence": 0.97,
                "reply_text": "报名",
                "reason": "新任务招募",
                "latency_ms": 500,
            },
        ):
            engine.poll_once()
        self.assertEqual(len(bridge.sent_calls), 0)

    def test_untruncated_banner_skips_redundant_second_llm_call(self) -> None:
        bridge = MockBridge()
        bridge.snapshot_data["minimized"] = True
        bridge.notifications_data["wecomState"]["minimized"] = True
        bridge.snapshot_data["messages"] = [
            {"fingerprint": "fp-m0", "sender": "同学甲", "content": "收到", "isOutgoing": False, "isAnnouncement": False}
        ]
        engine = server.WeComAutoReplyEngine(self.cfg_path, bridge=bridge)
        engine.poll_once()  # baseline (both messages and banners initialized)

        # Untruncated banner arrives while minimized, and after wake the exact same bubble is present
        bridge.notifications_data["banners"] = [
            {
                "fingerprint": "fp-banner-1",
                "combinedText": f"{TARGET_GROUP} | 王老师: 【日报】新选题需要10位同学，请大家报名[玫瑰]",
            }
        ]

        orig_wake = bridge.wake

        def wake_and_populate() -> dict[str, Any]:
            res = orig_wake()
            bridge.snapshot_data["messages"].append(
                {
                    "fingerprint": "fp-m1",
                    "sender": "王老师",
                    "content": "【日报】新选题需要10位同学，请大家报名\ufffc",
                    "isOutgoing": False,
                    "isAnnouncement": False,
                }
            )
            return res

        bridge.wake = wake_and_populate  # type: ignore[method-assign]

        with mock.patch.object(
            server,
            "_dispatch_semantic_classifier",
            return_value={
                "ok": True,
                "provider": "bailian",
                "is_recruitment": True,
                "confidence": 0.96,
                "reply_text": "报名",
                "reason": "明确招募",
                "latency_ms": 450,
            },
        ) as mock_cls:
            engine.poll_once()

        # Exactly 1 LLM call (banner fast-path reused on identical post-wake bubble) and 1 auto-send
        self.assertEqual(mock_cls.call_count, 1)
        self.assertEqual(len(bridge.sent_calls), 1)
        self.assertEqual(bridge.sent_calls[0]["text"], "报名")
        self.assertEqual(bridge.wake_calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
