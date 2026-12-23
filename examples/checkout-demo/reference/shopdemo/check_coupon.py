"""本分支只导入自己的模块，其他模块尚未完成也可以独立验收。"""

import unittest

from .coupon import discount


class ModuleTest(unittest.TestCase):
    def test_rules(self):
        # 以子用例显示失败的输入，便于区分边界错误和普通路径错误。
        for args, expected in [
            ((4999, "SAVE8"), 0),
            ((5000, "SAVE8"), 800),
            ((5500, " save8 "), 800),
            ((6000, "OTHER"), 0),
            ((8000, ""), 0),
        ]:
            with self.subTest(args=args):
                self.assertEqual(discount(*args), expected)
