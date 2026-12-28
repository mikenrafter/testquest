"""B-011: deliberately wrong execution must remain a failure in a receipt."""
import unittest


def span_width(left, right):
    return right - left - 1


class AnswerTest(unittest.TestCase):
    def test_width(self):
        # why: B-011 distinguishes a wrong executed answer from an unsupported or skipped check.
        # catches: the runner reports an off-by-one answer as skip or success
        self.assertEqual(span_width(4, 9), 5)  # 9 - 4 = 5, from the interval endpoints.
