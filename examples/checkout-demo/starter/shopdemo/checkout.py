"""公共入口在派工前固定，模块开发者不需要编辑同一个文件。"""

from .coupon import discount
from .delivery import shipping
from .points import rewards


def checkout(subtotal, code, pickup, member):
    """优惠先抵扣商品价，再计算运费。积分只看优惠后的商品金额。"""
    saved = discount(subtotal, code)
    net = subtotal - saved
    fee = shipping(net, pickup)
    return {"saved": saved, "fee": fee, "total": net + fee, "points": rewards(net, member)}


if __name__ == "__main__":
    # 55 元使用 8 元券后跌破包邮门槛，可同时看到三条规则的效果。
    print(checkout(5500, " save8 ", False, True))
