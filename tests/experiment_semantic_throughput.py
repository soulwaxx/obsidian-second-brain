"""Manual timings for deterministic semantic cache safety fixtures."""
import unittest

import test_semantic_batching as batching
import test_semantic_config as config


def measure(case, method):
    case.setUp()
    try:
        return getattr(case, method)()
    finally:
        try:
            case.tearDown()
        finally:
            case.doCleanups()


class SemanticThroughputTests(unittest.TestCase):
    def test_doctor_legacy_cache_throughput(self):
        case = batching.SemanticBatchingTests("test_doctor_never_parses_a_cache_without_the_coverage_header_and_reports_unknown")
        self.assertLess(measure(case, "check_doctor_legacy_cache"), 2.0)

    def test_sparse_cache_skip_throughput(self):
        case = config.HybridRecallTests("test_the_owners_430_mb_legacy_cache_skips_hybrid_without_being_read")
        self.assertLess(measure(case, "check_sparse_cache_skip"), 1.0)


if __name__ == "__main__":
    unittest.main()
