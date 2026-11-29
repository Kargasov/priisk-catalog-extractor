from app.auth import check_new_password, hash_password, new_session_token, token_hash, verify_password


def test_password_hash():
    h = hash_password("правильный пароль", iterations=1000)
    assert h.startswith("pbkdf2_sha256$1000$")
    assert verify_password("правильный пароль", h)
    assert not verify_password("неправильный", h)
    assert hash_password("x", iterations=1000) != hash_password("x", iterations=1000)   # разная соль
    assert not verify_password("x", "мусор")


def test_tokens():
    a, b = new_session_token(), new_session_token()
    assert a != b and len(a) >= 40
    assert token_hash(a) != a and len(token_hash(a)) == 64


def test_password_rules():
    assert check_new_password("short")
    assert check_new_password("long enough") is None


def test_codes():
    from app.auth import code_hash, code_matches, new_code
    codes = {new_code() for _ in range(50)}
    assert all(len(c) == 6 and c.isdigit() for c in codes) and len(codes) > 40
    h = code_hash("A@x.ru", "register", "123456")
    assert code_matches(h, "a@x.ru", "register", "123456")
    assert not code_matches(h, "a@x.ru", "reset", "123456")      # код для регистрации не сменит пароль
    assert not code_matches(h, "a@x.ru", "register", "123457")
    assert "123456" not in h
