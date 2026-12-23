def shipping(net, pickup):
    """只看券后商品金额。自提和达到包邮门槛的配送订单都免运费。"""
    return 0 if pickup or net >= 5000 else 300
