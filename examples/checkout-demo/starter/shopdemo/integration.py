"""合并后显式运行。独立分支尚未提供其他两个模块，单模块验收不加载此文件。"""

import unittest

from .checkout import checkout


class CheckoutTest(unittest.TestCase):
    def test_discount_crosses_shipping_threshold(self):
        # 运费会让实付恰好回到 50 元，但会员积分应按 47 元计算。
        self.assertEqual(checkout(5500, " save8 ", False, True),
                         {"saved": 800, "fee": 300, "total": 5000, "points": 94})

    def test_free_delivery_boundary(self):
        # 抵扣后正好 50 元，包邮且普通用户不翻倍。
        self.assertEqual(checkout(5800, "SAVE8", False, False),
                         {"saved": 800, "fee": 0, "total": 5000, "points": 50})

    def test_pickup_below_coupon_threshold(self):
        # 自提免运费，不足整元的部分不产生积分。
        self.assertEqual(checkout(4999, "SAVE8", True, True),
                         {"saved": 0, "fee": 0, "total": 4999, "points": 98})

    def test_unknown_code(self):
        # 同时防止未知券生效和把配送费用计入积分。
        self.assertEqual(checkout(999, "OTHER", False, False),
                         {"saved": 0, "fee": 300, "total": 1299, "points": 9})
