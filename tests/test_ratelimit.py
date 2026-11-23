from app.ratelimit import RateLimiter


def test_limit_and_window():
    rl = RateLimiter(max_requests=10, window_sec=3600)
    assert all(rl.allow("1.1.1.1", now=i) for i in range(10))
    assert not rl.allow("1.1.1.1", now=100)          # 11-й за час — отказ
    assert rl.allow("2.2.2.2", now=100)              # другой IP не затронут
    assert rl.retry_after("1.1.1.1", now=100) == 3501
    assert rl.allow("1.1.1.1", now=3601)             # первая отметка вышла из окна
