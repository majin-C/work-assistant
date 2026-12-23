"""本分支只导入自己的模块，其他模块尚未完成也可以独立验收。"""

import unittest

from .points import rewards


class ModuleTest(unittest.TestCase):
    def test_rules(self):
        # 以子用例显示失败的输入，便于区分边界错误和普通路径错误。
        for args, expected in [
            ((0, True), 0),
            ((99, True), 0),
            ((100, False), 1),
            ((199, True), 2),
            ((4700, True), 94),
        ]:
            with self.subTest(args=args):
                self.assertEqual(rewards(*args), expected)
