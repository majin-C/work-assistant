"""本分支只导入自己的模块，其他模块尚未完成也可以独立验收。"""

import unittest

from .delivery import shipping


class ModuleTest(unittest.TestCase):
    def test_rules(self):
        # 以子用例显示失败的输入，便于区分边界错误和普通路径错误。
        for args, expected in [
            ((4999, False), 300),
            ((5000, False), 0),
            ((5001, False), 0),
            ((1, True), 0),
            ((0, False), 300),
        ]:
            with self.subTest(args=args):
                self.assertEqual(shipping(*args), expected)
