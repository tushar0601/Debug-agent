"""Repository argument validation without a live database."""

from unittest.mock import MagicMock

import pytest

from shared.repositories.user_repository import UserRepository


@pytest.mark.parametrize("arguments", [{"limit": 0}, {"limit": 101}, {"limit": True},
                                      {"offset": -1}, {"offset": 0.5}])
def test_pagination_rejects_invalid_bounds_before_query(arguments):
    session = MagicMock()
    with pytest.raises(ValueError):
        UserRepository(session).list(**arguments)
    session.scalars.assert_not_called()
