"""Smoke test for the classifier without making real LLM calls.

Run from project root: .venv/bin/python -m tests.test_classifier
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.classifier import (
    Classifier,
    EVENT_TYPES,
    parse_classification,
)
from catalyst.db import DB
from catalyst.llm import LLMResult, parse_json_object
from catalyst.log import Logger


def test_parse_json_object():
    # Strict JSON
    assert parse_json_object('{"a": 1}') == {"a": 1}
    # Fenced JSON
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    # JSON with prefix/suffix junk
    assert parse_json_object('here is your answer: {"a": 1} hope that helps') == {"a": 1}
    # Malformed
    assert parse_json_object("not json") is None
    # Nested
    assert parse_json_object('{"a": {"b": [1, 2]}}') == {"a": {"b": [1, 2]}}
    print("OK: parse_json_object")


def test_parse_classification_clean():
    raw = json.dumps({
        "event_type": "listing",
        "tokens": ["$blend", "btc"],
        "exchanges": ["UPBIT", "Bybit"],
        "confidence": 92,
        "reasoning": "Upbit announces BLEND with KRW pairing",
    })
    c = parse_classification(raw)
    assert c.event_type == "listing"
    assert c.tokens == ["BLEND", "BTC"]
    assert c.exchanges == ["upbit", "bybit"]
    assert c.confidence == 92
    assert c.tradeable is True
    print("OK: parse_classification clean")


def test_parse_classification_malformed():
    # Unknown event_type -> noise
    c = parse_classification('{"event_type": "alien", "confidence": 100}')
    assert c.event_type == "noise"
    assert c.tradeable is False
    # Missing fields -> safe defaults
    c = parse_classification('{}')
    assert c.event_type == "noise"
    assert c.tokens == []
    assert c.exchanges == []
    assert c.confidence == 0
    # Garbage -> noise
    c = parse_classification("this is not json at all")
    assert c.event_type == "noise"
    # Confidence out of range -> clamped
    c = parse_classification('{"event_type": "listing", "confidence": 9999}')
    assert c.confidence == 100
    c = parse_classification('{"event_type": "listing", "confidence": -50}')
    assert c.confidence == 0
    print("OK: parse_classification malformed")


def test_tradeable_logic():
    # Listing with high conf -> tradeable
    c = parse_classification('{"event_type": "listing", "confidence": 80}')
    assert c.tradeable is True
    # Listing with low conf -> not tradeable
    c = parse_classification('{"event_type": "listing", "confidence": 50}')
    assert c.tradeable is False
    # Partnership with high conf -> NOT tradeable (not in TRADEABLE_TYPES)
    c = parse_classification('{"event_type": "partnership", "confidence": 95}')
    assert c.tradeable is False
    # Hack with high conf -> tradeable
    c = parse_classification('{"event_type": "hack_exploit", "confidence": 70}')
    assert c.tradeable is True
    print("OK: tradeable logic")


def test_classifier_end_to_end_with_mock_llm():
    """Insert events into a real DB, mock the LLM, run classifier.classify_event,
    verify DB is updated correctly."""
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        db = DB(td / "test.db")
        log = Logger(td / "test.log")

        # Mock LLM that returns canned responses
        canned = {
            "upbit-listing": json.dumps({
                "event_type": "listing", "tokens": ["BLEND"],
                "exchanges": ["upbit"], "confidence": 92,
                "reasoning": "explicit listing",
            }),
            "blog-noise": json.dumps({
                "event_type": "noise", "tokens": [],
                "exchanges": [], "confidence": 90,
                "reasoning": "marketing blog post",
            }),
            "hack": json.dumps({
                "event_type": "hack_exploit", "tokens": ["XYZ"],
                "exchanges": [], "confidence": 85,
                "reasoning": "protocol drained",
            }),
        }
        mock_llm = MagicMock()
        mock_llm.model = "claude-haiku-4-5-mock"
        mock_llm.daily_spend.return_value = 0.0
        mock_llm.daily_cap_usd = 5.0

        def fake_call(system, user, **kw):
            # Choose canned response by title keyword
            if "BLEND" in user or "거래지원" in user:
                return LLMResult(text=canned["upbit-listing"], input_tokens=200,
                                 output_tokens=80, cost_usd=0.0005, model=mock_llm.model)
            if "hack" in user.lower() or "exploit" in user.lower():
                return LLMResult(text=canned["hack"], input_tokens=180,
                                 output_tokens=70, cost_usd=0.0004, model=mock_llm.model)
            return LLMResult(text=canned["blog-noise"], input_tokens=150,
                             output_tokens=60, cost_usd=0.0003, model=mock_llm.model)
        mock_llm.call = fake_call

        cls = Classifier(db, log, mock_llm)

        # Insert 3 events
        e1 = db.insert_event("upbit_ann", "u1", "플루언트(BLEND) 신규 거래지원",
                              "", "https://upbit.com/notice?id=1", {})
        e2 = db.insert_event("coinbase_blog", "https://medium.com/p/2",
                              "What Web3 Identity Needs", "marketing copy",
                              "https://medium.com/p/2", {})
        e3 = db.insert_event("cryptopanic", "p3",
                              "Major DeFi protocol XYZ hacked, $40M drained",
                              "exploit thread", "https://x.com/p3", {})
        assert e1 and e2 and e3

        # Verify unclassified queue
        rows = db.get_unclassified_events()
        assert len(rows) == 3

        # Classify each
        c1 = cls.classify_event(e1, "upbit_ann", "플루언트(BLEND) 신규 거래지원", "",
                                 "https://upbit.com/notice?id=1")
        c2 = cls.classify_event(e2, "coinbase_blog", "What Web3 Identity Needs",
                                 "marketing copy", "https://medium.com/p/2")
        c3 = cls.classify_event(e3, "cryptopanic", "DeFi exploit XYZ",
                                 "$40M drained", "https://x.com/p3")

        assert c1.event_type == "listing" and c1.tradeable
        assert c2.event_type == "noise" and not c2.tradeable
        assert c3.event_type == "hack_exploit" and c3.tradeable

        # Verify all marked classified
        rows = db.get_unclassified_events()
        assert len(rows) == 0, f"expected 0 unclassified, got {len(rows)}"

        # Verify action_taken values were written correctly
        import sqlite3
        conn = sqlite3.connect(td / "test.db")
        conn.row_factory = sqlite3.Row
        for ev_id, expected_action in [(e1, "shadow_consider"), (e2, "skip"),
                                         (e3, "shadow_consider")]:
            row = conn.execute("SELECT action_taken FROM events WHERE id = ?",
                               (ev_id,)).fetchone()
            assert row["action_taken"] == expected_action, \
                f"event {ev_id}: action={row['action_taken']}, expected {expected_action}"

        print(f"OK: end-to-end (processed={cls.processed}, errors={cls.errors})")


def test_event_types_closed_set():
    # Sanity check our vocabulary
    assert "listing" in EVENT_TYPES
    assert "noise" in EVENT_TYPES
    assert len(EVENT_TYPES) == 8
    print("OK: event types vocabulary")


if __name__ == "__main__":
    test_parse_json_object()
    test_parse_classification_clean()
    test_parse_classification_malformed()
    test_tradeable_logic()
    test_event_types_closed_set()
    test_classifier_end_to_end_with_mock_llm()
    print("\nALL TESTS PASSED")
