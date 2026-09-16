import unittest
from types import SimpleNamespace

from services.model_location_service import estimate_gpus


def _model(weight=None, overhead=15, override=None, gpu_required=1):
    return SimpleNamespace(
        id=1,
        weight_bytes=weight,
        vram_overhead_gb=overhead,
        vram_override_gb=override,
        gpu_required=gpu_required,
    )


def _server(memory_mi=None, gpu_name="A800"):
    return SimpleNamespace(id=2, gpu_memory_mi=memory_mi, gpu_name=gpu_name)


class EstimateGpusTest(unittest.TestCase):
    def test_override_takes_precedence(self):
        result = estimate_gpus(_model(weight=140_000_000_000, override=80), _server(memory_mi=81920))
        self.assertEqual(result["needed_vram_gb"], 80.0)
        self.assertEqual(result["basis"], "override")
        self.assertEqual(result["cards"], 1)

    def test_weight_plus_overhead(self):
        # 80GB 权重 + 15GB overhead = 95GB；80GB 单卡 → ceil(95/80)=2
        result = estimate_gpus(_model(weight=80_000_000_000), _server(memory_mi=81920))
        self.assertEqual(result["basis"], "weight+overhead")
        self.assertEqual(result["needed_vram_gb"], 95.0)
        self.assertEqual(result["cards"], 2)

    def test_unknown_gpu_memory_returns_none(self):
        result = estimate_gpus(_model(weight=80_000_000_000), _server(memory_mi=None))
        self.assertIsNone(result["cards"])
        self.assertEqual(result["reason"], "server_gpu_memory_unknown")
        self.assertEqual(result["fallback_to_field"], 1)


if __name__ == "__main__":
    unittest.main()
