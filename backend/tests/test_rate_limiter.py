from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from backend.app.core import rate_limiter
from shared.config import BackendSettings


def test_concurrent_attempts_share_one_quota():
    limiter = rate_limiter.LoginRateLimiter(5, 60)
    with ThreadPoolExecutor(max_workers=16) as pool:
        waits = list(pool.map(limiter.retry_after, ["a"] * 40))
    assert waits.count(0) == 5
    assert limiter.retry_after("b") == 0


def test_sliding_window_and_bounded_cleanup(monkeypatch):
    now = 0
    monkeypatch.setattr(rate_limiter, "monotonic", lambda: now)
    limiter = rate_limiter.LoginRateLimiter(2, 60, capacity=1)
    assert limiter.retry_after("a") == 0
    now = 10.2
    assert limiter.retry_after("a") == 0
    assert limiter.retry_after("a") == 50
    assert limiter.retry_after("b") == 60
    now = 60
    assert limiter.retry_after("a") == 0
    assert limiter.retry_after("a") == 11
    now = 120
    assert limiter.retry_after("b") == 0


@pytest.mark.parametrize("field", ["login_rate_limit_window_seconds", "login_rate_limit_max_attempts"])
def test_positive_limits_required(field):
    with pytest.raises(ValidationError):
        BackendSettings(_env_file=None, **{field: 0})
