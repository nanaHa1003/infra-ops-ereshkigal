"""Require every discovered real-engine recovery case to pass without skips."""
import os
from pathlib import Path
import unittest


def require_matrix(result, discovered):
    if not discovered or result.testsRun != discovered or result.skipped or not result.wasSuccessful():
        raise RuntimeError(
            f"recovery integration must run every discovered case without skips "
            f"(discovered={discovered}, ran={result.testsRun}, skipped={len(result.skipped)})"
        )


if __name__ == "__main__":
    if os.environ.get("HOMELAB_RECOVERY_INTEGRATION") != "1":
        raise SystemExit("explicit integration flag required")
    suite = unittest.TestLoader().discover(str(Path(__file__).parent), "test_recovery_*integration.py")
    discovered = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    require_matrix(result, discovered)
