import unittest
from types import SimpleNamespace

from services.model_location_service import (
    estimate_gpus_per_gpu_type,
    infer_weight_bytes_from_name,
    match_gpu_memory,
    auto_fill_weight_bytes,
    measure_weight_bytes_from_path,
)


def _model(weight=None, overhead=15, override=None, path=None, mid=1):
    return SimpleNamespace(
        id=mid,
        name="Qwen3.6-35B-A3B",
        path=path,
        weight_bytes=weight,
        vram_overhead_gb=overhead,
        vram_override_gb=override,
        gpu_required=1,
    )


def _server(sid, gpu_name=None, mem_mi=None):
    return SimpleNamespace(id=sid, gpu_name=gpu_name, gpu_memory_mi=mem_mi)


class InferWeightBytesTest(unittest.TestCase):
    """名字推断保留为可选工具函数，但 auto_fill / prepare_create 不再调用它。"""
    def test_dense_param_b(self):
        self.assertEqual(infer_weight_bytes_from_name("Llama-3-70B"), 140_000_000_000)

    def test_moe_uses_active_params(self):
        self.assertEqual(infer_weight_bytes_from_name("mixtral-8x7B"), 14_000_000_000)

    def test_quant_awq_halves(self):
        self.assertEqual(infer_weight_bytes_from_name("Qwen2.5-32B-Instruct-AWQ"), 16_000_000_000)

    def test_unparseable_returns_none(self):
        self.assertIsNone(infer_weight_bytes_from_name("gpt2"))
        self.assertIsNone(infer_weight_bytes_from_name(""))


class MatchGpuMemoryTest(unittest.TestCase):
    def test_a800(self):
        self.assertEqual(match_gpu_memory("NVIDIA A800-SXM4-80GB", None), 81920)

    def test_h20(self):
        self.assertEqual(match_gpu_memory("H20", None), 96768)

    def test_existing_mi_wins(self):
        self.assertEqual(match_gpu_memory("A800", 40960), 40960)

    def test_unknown_returns_none(self):
        self.assertIsNone(match_gpu_memory("foo-bar", None))
        self.assertIsNone(match_gpu_memory(None, None))


class EstimatePerGpuTypeTest(unittest.TestCase):
    def test_groups_by_gpu_type(self):
        # 70GB 权重 + 15GB overhead = 85GB；A800(80GB)→2 卡；H20(94.5GB)→1 卡；未知机型→None
        m = _model(weight=70_000_000_000)
        servers = [
            _server(1, "NVIDIA A800-SXM4-80GB", 81920),
            _server(2, "NVIDIA A800-SXM4-80GB", 81920),
            _server(3, "H20", 96768),
            _server(4, "Unknown-GPU", None),
        ]
        out = estimate_gpus_per_gpu_type(m, servers)
        self.assertEqual(len(out), 3)
        by_name = {e["gpu_name"]: e for e in out}
        a800 = by_name["A800"]
        self.assertEqual(a800["gpu_name_raw"], "NVIDIA A800-SXM4-80GB")
        self.assertEqual(a800["cards"], 2)
        self.assertEqual(a800["server_ids"], [1, 2])
        h20 = by_name["H20"]
        self.assertEqual(h20["cards"], 1)
        unknown = by_name["Unknown-GPU"]
        self.assertIsNone(unknown["cards"])
        self.assertEqual(unknown["reason"], "gpu_memory_unknown")

    def test_gpu_name_only_still_estimates(self):
        # gpu_memory_mi 缺失但 gpu_name 可识别 → 仍能估算
        m = _model(weight=70_000_000_000)
        out = estimate_gpus_per_gpu_type(m, [_server(9, "NVIDIA A800-SXM4-80GB", None)])
        self.assertEqual(out[0]["cards"], 2)
        self.assertEqual(out[0]["gpu_memory_mi"], 81920)

    def test_override_wins(self):
        m = _model(weight=70_000_000_000, override=60)
        out = estimate_gpus_per_gpu_type(m, [_server(1, "A800", 81920)])
        self.assertEqual(out[0]["cards"], 1)
        self.assertEqual(out[0]["basis"], "override")


class AutoFillWeightBytesTest(unittest.TestCase):
    def test_existing_value_returns_immediately(self):
        m = _model(weight=12345)
        class _DB:
            def query(self, *_a, **_k):
                raise AssertionError("should not query")
        self.assertEqual(auto_fill_weight_bytes(_DB(), m), 12345)

    def test_uses_location_size_when_present(self):
        # 实际查询优先：discovery 历史记录的 size_bytes 反写
        m = _model()
        class _Loc:
            size_bytes = 70_500_000_000
        class _DB:
            def query(self, *_a, **_k):
                class _Q:
                    def filter(self, *a, **k): return self
                    def order_by(self, *a, **k): return self
                    def first(self): return _Loc()
                return _Q()
            def commit(self): pass
            def refresh(self, x): pass
        got = auto_fill_weight_bytes(_DB(), m)
        self.assertEqual(got, 70_500_000_000)
        self.assertEqual(m.weight_bytes, 70_500_000_000)

    def test_no_servers_no_inference(self):
        # 默认（servers=None）且无位置缓存、无本地路径时返回 None，
        # 不再退化到模型名推断——猜测值不能作为部署依据
        m = _model()
        class _DB:
            def query(self, *_a, **_k):
                class _Q:
                    def filter(self, *a, **k): return self
                    def order_by(self, *a, **k): return self
                    def first(self): return None
                return _Q()
            def commit(self): pass
            def refresh(self, x): pass
        self.assertIsNone(auto_fill_weight_bytes(_DB(), m))
        self.assertIsNone(m.weight_bytes)


class EstimateGpusTest(unittest.TestCase):
    """单台服务器的旧估算入口仍要工作。"""
    def test_override_takes_precedence(self):
        from services.model_location_service import estimate_gpus
        m = _model(weight=140_000_000_000, override=80)
        s = _server(2, "A800", 81920)
        result = estimate_gpus(m, s)
        self.assertEqual(result["needed_vram_gb"], 80.0)
        self.assertEqual(result["basis"], "override")
        self.assertEqual(result["cards"], 1)

    def test_weight_plus_overhead(self):
        from services.model_location_service import estimate_gpus
        m = _model(weight=80_000_000_000)
        s = _server(2, "A800", 81920)
        result = estimate_gpus(m, s)
        self.assertEqual(result["basis"], "weight+overhead")
        self.assertEqual(result["needed_vram_gb"], 95.0)
        self.assertEqual(result["cards"], 2)

    def test_unknown_gpu_memory_returns_none(self):
        from services.model_location_service import estimate_gpus
        m = _model(weight=80_000_000_000)
        s = _server(2, None, None)
        result = estimate_gpus(m, s)
        self.assertIsNone(result["cards"])
        self.assertEqual(result["reason"], "server_gpu_memory_unknown")
        self.assertEqual(result["fallback_to_field"], 1)


class MeasureLocalTest(unittest.TestCase):
    def test_missing_path(self):
        self.assertIsNone(measure_weight_bytes_from_path(None))
        self.assertIsNone(measure_weight_bytes_from_path("/nonexistent/path"))


if __name__ == "__main__":
    unittest.main()
