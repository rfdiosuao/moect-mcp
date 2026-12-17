"""Offline tests. Run with python -m unittest test_embedding after prepare_models()."""
import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import embedding


class InstallationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "models"
        self.start_patch(patch.object(embedding, "_model_dir", return_value=self.root))
        self.payload = b"verified artifact"
        digest = hashlib.sha256(self.payload).hexdigest()
        self.start_patch(patch.object(embedding, "_FILES", {
            "onnx/test.onnx": (len(self.payload), digest),
            "tokenizer.json": (len(self.payload), digest),
        }))
        self.fetch = self.start_patch(patch("urllib.request.urlopen"))

    def start_patch(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def test_missing_assets_are_never_downloaded_implicitly(self):
        state = embedding.readiness()
        self.assertFalse(state["ready"])
        self.assertEqual(state["model"], embedding.MODEL_ID)
        self.assertFalse(self.root.exists())
        with self.assertRaisesRegex(RuntimeError, "prepare_models"):
            embedding.embed(["模拟输入"])
        self.fetch.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_verified_install_offline_reuse_and_same_size_repair(self):
        self.fetch.side_effect = lambda *_a, **_kw: io.BytesIO(self.payload)
        self.assertTrue(embedding.prepare_models()["ready"])
        self.assertEqual(self.fetch.call_count, 2)
        self.fetch.reset_mock()
        self.assertEqual(embedding.prepare_models()["downloaded"], [])
        self.fetch.assert_not_called()

        path = self.root / "tokenizer.json"
        original = path.stat()
        path.write_bytes(b"x" * len(self.payload))
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns + 10**9))
        self.assertFalse(embedding.readiness()["ready"])
        self.assertEqual(embedding.prepare_models()["downloaded"], ["tokenizer.json"])
        self.fetch.assert_called_once()
        self.assertEqual(path.read_bytes(), self.payload)

    def test_mirror_and_atomic_failure(self):
        self.fetch.side_effect = [OSError("connection failed"), io.BytesIO(self.payload),
                                  io.BytesIO(self.payload)]
        self.assertTrue(embedding.prepare_models()["ready"])
        path = self.root / "tokenizer.json"
        path.write_bytes(b"old")
        self.fetch.side_effect = [io.BytesIO(b"x" * len(self.payload)),
                                  io.BytesIO(self.payload + b"extra")]
        with self.assertRaises(RuntimeError):
            embedding.prepare_models()
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(list(self.root.rglob("*.part")), [])
        self.assertFalse(embedding.readiness()["ready"])


# (query, corresponding message). No overlapping characters within a pair.
SUITES = [
    [
        ("这套怎么卖", "请问全款得付多少钱"),
        ("资金最多能出多少", "我们经费上限是五千元"),
        ("约定交货时间", "周三之前给您送到"),
        ("有意购买", "就选红色那款，我要两件"),
        ("催促尽快发货", "等好久了，麻烦今天务必寄出"),
    ],
    [
        ("报价多少", "你们这边怎么收费"),
        ("费用超支", "我手里的钱已经不够了"),
        ("成品什么时候可以拿到", "周五之前交稿"),
        ("准备下单", "就要这个，付款链接发我"),
        ("催单", "已经过了好几天了，能不能加快进度"),
    ],
    [
        ("打听收费", "这种服务什么价位"),
        ("预算限制", "总共只能花三千块"),
        ("承诺交付日期", "说好下礼拜五把货送到"),
        ("决定要买", "给我留一套，怎么付款"),
        ("催一下物流", "昨天就说寄出，怎么还没到"),
    ],
    [
        ("询价", "做一整套得多少钱"),
        ("预算", "我们能承担的最高费用是两万"),
        ("交付", "明晚之前给您发最终版本"),
        ("购买意向", "我想订两台，能给个支付链接吗"),
        ("催单", "都等一个月了，拜托快点发货"),
    ],
    [
        ("请问如何计费", "能给个报价吗"),
        ("成本控制在一万元内", "我们的预算封顶是九千块钱"),
        ("最晚哪天发我", "周三前把成片交给您"),
        ("我想订购", "就这款，直接帮忙下单吧"),
        ("太慢了麻烦快点", "上周买的还没寄出来，能加急吗"),
    ],
]
DISTRACTORS = [
    "小区门口的树开花了", "下午会议改到楼上", "等车时忘了带伞",
    "下周一起吃饭吧", "发票已开好，请查收",
]


def retrieval_ranks():
    """Rank the paired message among the five intents and five distractors."""
    import numpy as np

    ranks = []
    for suite in SUITES:
        queries = embedding.embed([q for q, _ in suite], query=True)
        messages = embedding.embed([d for _, d in suite] + DISTRACTORS)
        order = (-(queries @ messages.T)).argsort(axis=1)
        ranks.append((order == np.arange(len(suite))[:, None]).argmax(axis=1) + 1)
    return np.asarray(ranks)


class LocalModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not embedding.readiness()["ready"]:
            raise unittest.SkipTest("Run embedding.prepare_models() for local inference tests")

    def setUp(self):
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network")))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("DNS")))

    def test_empty_batch_and_bad_input(self):
        import numpy as np

        empty = embedding.embed([])
        self.assertEqual(empty.shape, (0, embedding.DIM))
        self.assertEqual(empty.dtype, np.float32)
        for bad in ("模拟输入", ["模拟输入", None]):
            with self.assertRaises(TypeError) as caught:
                embedding.embed(bad)
            self.assertNotIn("模拟输入", str(caught.exception))

    def test_batching_order_padding_truncation_and_unit_length(self):
        import numpy as np

        samples = ["", "午饭吃什么", "想买一台", "已经寄出去了", "明天" * 42, "🌞", "\ud800测试"]
        texts = samples * 10 + ["测试" * 5000]
        vectors = embedding.embed(texts)
        self.assertEqual(vectors.shape, (len(texts), embedding.DIM))
        self.assertEqual(vectors.dtype, np.float32)
        np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), 1, atol=1e-6)
        # Dynamic int8 quantization scales can vary slightly across batches.
        ref = np.vstack([embedding.embed([s]) for s in samples])
        self.assertGreater(float(np.min((vectors[:-1] * np.tile(ref, (10, 1))).sum(axis=1))), .96)
        self.assertGreater(float(vectors[-1] @ embedding.embed(["测试" * 256])[0]), .999)

    def test_chinese_retrieval_without_shared_characters(self):
        for suite in SUITES:
            for query, text in suite:
                self.assertTrue(set(query).isdisjoint(text))
        ranks = retrieval_ranks()
        self.assertGreaterEqual(int((ranks == 1).sum()), 10)
        self.assertGreaterEqual(int((ranks <= 3).sum()), 18)
        self.assertTrue(((ranks <= 3).sum(axis=0) >= 3).all())


if __name__ == "__main__":
    unittest.main()
