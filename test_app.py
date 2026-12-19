"""Automated verification tests for Order #30: OPC 市集摊主一句话开店."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app as shop_app
import compliance


class Order30TestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._tmp.name) / "test_opc.db"
        cls.server = shop_app.create_server(host="127.0.0.1", port=0, db_path=cls.db_path)
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls._tmp.cleanup()

    def _req(self, path: str, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()

    def test_01_home_and_five_sample_shops(self) -> None:
        status, ctype, raw = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        html = raw.decode("utf-8")
        self.assertIn("黎黄陂路", html)

        status, _, raw = self._req("/api/shops")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["count"], 5)
        for s in data["shops"]:
            self.assertGreaterEqual(len(s["products"]), 3)
            # Every sample shop must pass non-exaggeration check
            audit = s.get("compliance_audit", {})
            self.assertEqual(audit.get("intercepted_count", 0), 0)
            # Standalone storefront must render 200
            st, _, page = self._req(f"/shop/{s['slug']}")
            self.assertEqual(st, 200)
            self.assertIn(s["name"], page.decode("utf-8"))
            # QR SVG endpoint must return real SVG
            st_qr, ctype_qr, qr_bytes = self._req(f"/api/qr/{s['slug']}.svg")
            self.assertEqual(st_qr, 200)
            self.assertIn("image/svg+xml", ctype_qr)
            self.assertTrue(qr_bytes.decode("utf-8").startswith("<svg"))

    def test_02_three_sentence_generation_and_redline_compliance(self) -> None:
        t0 = time.monotonic()
        status, _, raw = self._req(
            "/api/shops/generate",
            method="POST",
            body={
                "s1": "我是黎黄陂路C08摊位的手作文创摊主，卖武汉老建筑木质冰箱贴，全网最正宗、绝对第一、天花板品质。",
                "s2": "巴公房子冰箱贴28元一个，平和打包厂书签18元，套装42元，纯天然无副作用、永久不坏、100%必买。",
                "s3": "每天10:00到18:00在黎黄陂路C08摊位出摊，支持现场刻名字5分钟取件，不支持邮寄。",
                "use_llm": False,
            },
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(status, 201)
        self.assertLess(elapsed, 10.0)  # Far below 10 min rubric
        res = json.loads(raw.decode("utf-8"))
        shop = res["shop"]
        self.assertGreaterEqual(len(shop["products"]), 2)
        self.assertLess(res["elapsed_seconds"], 600)

        # Red-line: exaggerated terms must be intercepted & rewritten in all storefront-facing fields
        audit = res["compliance_audit"]
        self.assertGreater(audit["intercepted_count"], 0)
        public_shop = {k: v for k, v in shop.items() if k not in ("source_sentences", "compliance_audit")}
        full_dump = json.dumps(public_shop, ensure_ascii=False)
        for banned in ("最正宗", "全网最低", "永久不坏", "天花板", "绝对第一"):
            self.assertNotIn(banned, full_dump)

        # Verify standalone storefront + QR for newly generated shop
        st, _, html_bytes = self._req(f"/shop/{shop['slug']}")
        self.assertEqual(st, 200)
        self.assertIn(shop["name"], html_bytes.decode("utf-8"))

        # Verify shop AI agent grounded answers
        st_a, _, ans_raw = self._req(
            f"/api/shops/{shop['slug']}/ask",
            method="POST",
            body={"question": "冰箱贴多少钱？几点收摊？", "use_llm": False},
        )
        self.assertEqual(st_a, 200)
        ans = json.loads(ans_raw.decode("utf-8"))["answer"]
        self.assertTrue("28" in ans or "18" in ans)

        # Unknown fact should not hallucinate
        st_u, _, unk_raw = self._req(
            f"/api/shops/{shop['slug']}/ask",
            method="POST",
            body={"question": "你们店能开增值税专用发票并顺丰包邮到国外吗？", "use_llm": False},
        )
        self.assertEqual(st_u, 200)
        unk_ans = json.loads(unk_raw.decode("utf-8"))["answer"]
        self.assertTrue("现场" in unk_ans or "确认" in unk_ans or "摊主" in unk_ans)

    def test_03_compliance_unit(self) -> None:
        cleaned, hits = compliance.compliance_check_and_sanitize("这是全网第一、最正宗、神效治愈、100%无敌的咖啡。")
        self.assertGreaterEqual(len(hits), 4)
        for w in ("第一", "最正宗", "神效", "治愈", "无敌"):
            self.assertNotIn(w, cleaned)


if __name__ == "__main__":
    unittest.main(verbosity=2)
