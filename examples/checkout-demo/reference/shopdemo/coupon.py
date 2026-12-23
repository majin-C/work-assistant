def discount(subtotal, code):
    """商品满 50 元可用 SAVE8。先处理用户粘贴券码时带入的空格和大小写。"""
    return 800 if subtotal >= 5000 and code.strip().upper() == "SAVE8" else 0
