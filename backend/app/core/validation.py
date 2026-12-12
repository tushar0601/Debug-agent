"""Account input rules shared by bootstrap and future create/reset APIs."""

import re


def validate_username(username: str) -> str:
    if not isinstance(username, str) or re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username) is None:
        raise ValueError("Username must be 3–64 ASCII letters, digits, underscores, hyphens or dots")
    return username


def validate_password(password: str) -> str:
    if not isinstance(password, str) or not 6 <= len(password) <= 128:
        raise ValueError("Password must be 6–128 characters")
    return password
