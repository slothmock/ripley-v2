import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from core.knowledge import SQLiteKnowledge
from core.history import SQLiteHistory
from core.research import (
    TavilySearch, Source, ResearchError, PendingResearch, analyze, validate_candidate, checked_answer,
)
from pi_client import parse_command

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


Q1 = "The fictional device has a capacity of five units."
Q2 = "Capacity for the fictional device is five units in total."
SOURCES = [
    Source("S1", "https://example.com/manual", "Manual", "example.com", Q1, "2026-12-26"),
    Source("S2", "https://example.org/spec", "Specification", "example.org", Q2, "2026-12-26"),
]
CLAIM = {
    "status": "candidate", "key": "capacity", "statement": "The fictional device has a capacity of five units.",
    "evidence": [{"source_id": "S1", "quote": Q1}, {"source_id": "S2", "quote": Q2}],
}


class ResearchBrain:
    def __init__(self, verdict="supported"):
        self.verdict = verdict
        self.calls = []

    async def stream(self, messages, *, response_format=None):
        self.calls.append((messages, response_format))
        if len(self.calls) % 2:
            yield json.dumps(CLAIM)
        else:
            yield json.dumps({"verdict": self.verdict, "answer": "The excerpts indicate five units [S1] [S2]."})


class FakeSearch:
    def __init__(self):
        self.queries = []

    async def search(self, query):
        self.queries.append(query)
        return SOURCES


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_only_receives_query_and_raw_page_text(self):
        requests = []

        def handler(req):
            requests.append(req)
            return httpx.Response(200, json={"results": [
                {"url": SOURCES[0].url, "title": "manual", "raw_content": Q1,
                 "content": "Generated summary should not appear"},
                {"url": "https://www.example.com/copy", "title": "copy", "raw_content": Q1},
                {"url": SOURCES[1].url, "title": "spec", "raw_content": Q2},
                {"url": "https://no-raw.test", "content": "snippet only"},
            ]})

        search = TavilySearch("test-key", transport=httpx.MockTransport(handler))
        sources = await search.search("device capacity")
        self.assertEqual(len(sources), 2)
        self.assertEqual(sources[0].excerpt, Q1)
        self.assertEqual(requests[0].headers["Authorization"], "Bearer test-key")
        payload = json.loads(requests[0].content)
        self.assertEqual(payload["query"], "device capacity")
        self.assertEqual(payload["include_raw_content"], "text")
        self.assertFalse(payload["include_answer"])
        self.assertEqual(set(payload), {"query", "search_depth", "max_results", "include_raw_content", "include_answer"})

    async def test_missing_key(self):
        with self.assertRaisesRegex(ResearchError, "disabled"):
            await TavilySearch("").search("query")

    async def test_second_pass_can_reject(self):
        brain = ResearchBrain(verdict="insufficient")
        result = await analyze("device capacity", SOURCES, brain)
        self.assertIsNone(result.candidate)
        self.assertIn("couldn't confirm", result.answer)
        self.assertEqual(len(brain.calls), 2)
        self.assertEqual(brain.calls[0][1], "json")


    async def test_single_source_returns_qualified_answer(self):
        class SingleSourceBrain:
            async def stream(self, messages, *, response_format=None):
                yield json.dumps({"verdict": "insufficient", "answer": "The manual says five units [S1]."})
        result = await analyze("device capacity", SOURCES[:1], SingleSourceBrain())
        self.assertIsNone(result.candidate)
        self.assertIn("couldn't confirm", result.answer)
        self.assertIn("five units [S1]", result.answer)

    async def test_no_sources_returns_clear_answer_without_inference(self):
        brain = ResearchBrain()
        result = await analyze("device capacity", [], brain)
        self.assertIsNone(result.candidate)
        self.assertIn("couldn't retrieve", result.answer)
        self.assertEqual(brain.calls, [])


class EvidenceTests(unittest.TestCase):
    def test_valid_quote_identity(self):
        self.assertEqual(validate_candidate(CLAIM, SOURCES).statement, CLAIM["statement"])

    def test_invented_quote_and_source_and_domain_rejected(self):
        for bad in (
            {"source_id": "S2", "quote": "Invented quote never appeared on this web page."},
            {"source_id": "S99", "quote": Q2},
            {"source_id": "S1", "quote": Q1},
        ):
            data = {**CLAIM, "evidence": [CLAIM["evidence"][0], bad]}
            self.assertIsNone(validate_candidate(data, SOURCES))
        copy = Source("S2", "https://sub.example.com/spec", "Copy", "sub.example.com", Q2, "now")
        self.assertIsNone(validate_candidate(CLAIM, [SOURCES[0], copy]))

    def test_invalid_citation_in_conversational_answer_rejected(self):
        self.assertIsNone(checked_answer({"answer": "Five [S1] [S99]"}, SOURCES, None))
        candidate = validate_candidate(CLAIM, SOURCES)
        self.assertIsNone(checked_answer({"answer": "Five [S1]"}, SOURCES, candidate))
        self.assertEqual(checked_answer({"answer": "Five units [S1] [S2]."}, SOURCES, candidate),
                         "Five units [S1] [S2].")

    def test_pending_expiry_and_no_overwrite(self):
        clock = [0]
        pool = PendingResearch(clock=lambda: clock[0], ttl=3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            SQLiteHistory(path)
            knowledge = SQLiteKnowledge(path)
            item = pool.add(validate_candidate(CLAIM, SOURCES))
            self.assertEqual(knowledge.list(), [])
            knowledge.verify("capacity", "Existing", "User reference")
            with self.assertRaises(ValueError):
                pool.approve(item.id, knowledge)
            self.assertEqual(knowledge.list()[0].statement, "Existing")
            clock[0] = 4
            with self.assertRaises(ValueError):
                pool.approve(item.id, knowledge)

    def test_migration_keeps_existing_knowledge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE verified_knowledge (key TEXT PRIMARY KEY, statement TEXT, reference TEXT, reviewed_at TEXT, review_source TEXT)")
                db.execute("INSERT INTO verified_knowledge VALUES ('x','old','ref','time','authenticated_user_review')")
            row = SQLiteKnowledge(path).list()[0]
            self.assertEqual(row.statement, "old")
            self.assertEqual(row.origin, "manual")
            self.assertEqual(row.evidence, ())


class GatewayResearchTests(unittest.TestCase):
    def test_explicit_research_and_approval_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            search = FakeSearch()
            brain = ResearchBrain()
            with TestClient(gateway.create_app("key", path, brain=brain, search_provider=search)) as client:
                headers = {"Authorization": "Bearer key"}
                with client.websocket_connect("/ws", headers=headers) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "memory.remember", "key": "private", "value": "Private personal detail"})
                    ws.receive_json()
                    ws.receive_json()
                    SQLiteHistory(path).append("Earlier private chat", "Private reply")
                    ws.send_json({"type": "research", "query": "device capacity"})
                    self.assertEqual(ws.receive_json()["state"], "thinking")
                    report = ws.receive_json()
                    self.assertEqual(report["type"], "research.result")
                    self.assertIn("five units [S1] [S2]", report["answer"])
                    self.assertEqual(ws.receive_json()["state"], "idle")
                    self.assertEqual(search.queries, ["device capacity"])
                    self.assertNotIn("Private", json.dumps(brain.calls))
                    self.assertEqual(SQLiteKnowledge(path).list(), [])
                    self.assertEqual(SQLiteHistory(path).recent(10), [
                        ("Earlier private chat", "Private reply")
                    ])
                    id = report["draft"]["id"]
                    ws.send_json({"type": "research.approve", "id": id, "statement": "Fake override"})
                    item = ws.receive_json()["item"]
                    self.assertEqual(item["statement"], CLAIM["statement"])
                    self.assertEqual(item["origin"], "research")
                    self.assertEqual(len(item["evidence"]), 2)
                    self.assertEqual(ws.receive_json()["state"], "idle")
                    ws.send_json({"type": "research.approve", "id": id})
                    self.assertEqual(ws.receive_json()["type"], "error")
            saved = SQLiteKnowledge(path).list()[0]
            self.assertEqual(saved.evidence[0]["quote"], Q1)
            self.assertEqual(saved.evidence[1]["url"], SOURCES[1].url)

    def test_reject_research_no_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            with TestClient(gateway.create_app("key", path, brain=ResearchBrain(),
                                               search_provider=FakeSearch())) as client:
                with client.websocket_connect("/ws", headers={"Authorization": "Bearer key"}) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "research", "query": "capacity"})
                    ws.receive_json()
                    draft = ws.receive_json()["draft"]
                    ws.receive_json()
                    ws.send_json({"type": "research.reject", "id": draft["id"]})
                    self.assertEqual(ws.receive_json()["action"], "research.rejected")
                    ws.receive_json()
                    ws.send_json({"type": "research.list"})
                    self.assertEqual(ws.receive_json()["items"], [])
                    ws.receive_json()
            self.assertEqual(SQLiteKnowledge(path).list(), [])

    def test_commands(self):
        self.assertEqual(parse_command("/research How much RAM?"),
                         {"type": "research", "query": "How much RAM?"})
        self.assertEqual(parse_command("/approve-knowledge abc"), {"type": "research.approve", "id": "abc"})
        self.assertEqual(parse_command("/reject-knowledge abc"), {"type": "research.reject", "id": "abc"})
        with self.assertRaises(ValueError):
            parse_command("/research")
