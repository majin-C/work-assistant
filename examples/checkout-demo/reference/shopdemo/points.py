def rewards(net, member):
    """先舍去不足一元的部分，再给会员翻倍。参数不包含运费。"""
    return (net // 100) * (2 if member else 1)
