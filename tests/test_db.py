import time

from app.auth import hash_password, token_hash, verify_password
from tests.conftest import IMPL_SUB, NEW_SUB


def test_users_and_sessions(db):
    uid = db.create_user("Mod@Priisk.pro", hash_password("password123"), "Иван")
    user = db.get_user_by_email("mod@priisk.pro")            # логин без учёта регистра
    assert user["id"] == uid and verify_password("password123", user["password_hash"])
    db.create_session(token_hash("tok"), uid, 3600)
    assert db.session_user(token_hash("tok"))["email"] == "Mod@Priisk.pro"
    assert db.session_user(token_hash("other")) is None
    db.set_active("mod@priisk.pro", False)                    # блокировка завершает сессии
    assert db.session_user(token_hash("tok")) is None


def test_expired_session(db):
    uid = db.create_user("a@b.ru", hash_password("password123"))
    db.create_session(token_hash("old"), uid, -1)
    assert db.session_user(token_hash("old")) is None


def test_requests_lifecycle(db):
    uid = db.create_user("a@b.ru", hash_password("password123"))
    r1, r2 = db.add_request(IMPL_SUB), db.add_request(NEW_SUB)
    assert db.counts() == {"new": 2, "review": 0, "approved": 0, "rejected": 0, "withdrawn": 0}

    req = db.get_request(r1)
    assert req["solution_id"] == "qmonitoring-ai" and req["matches"][0]["score"] == 0.37
    assert db.get_request(r2)["new_solution"]["main_type"] == "agent"

    # поиск по кириллице без учёта регистра и без «спецсимволов» LIKE
    assert [r["id"] for r in db.list_requests(query="АВТОПИЛОТ")] == [r2]
    assert db.list_requests(query="%") == []
    assert [r["id"] for r in db.list_requests(status="new")] == [r2, r1]

    assert db.update_request(r1, {"product": "Qmonitoring", "ugt": 8}, uid) is False   # ничего не поменялось
    assert db.update_request(r1, {"product": "Qmonitoring Pro", "status": "approved"}, uid)
    req = db.get_request(r1)
    assert req["product"] == "Qmonitoring Pro" and req["status"] == "new"           # статус так не меняется

    db.set_status(r1, "approved", "", uid)
    req = db.get_request(r1)
    assert req["status"] == "approved" and req["decided_by_email"] == "a@b.ru" and req["decided_at"]
    assert [r["id"] for r in db.approved_requests()] == [r1]

    history = db.events(r1)
    assert [e["action"] for e in history] == ["created", "edited", "status"]
    assert history[1]["details"] == "Изменено: название"


def test_bad_status(db):
    r = db.add_request(IMPL_SUB)
    try:
        db.set_status(r, "deleted", "", None)
        assert False, "должна быть ошибка"
    except ValueError:
        pass


def test_suppliers_see_only_their_requests(db):
    a = db.create_user("a@firm.ru", hash_password("password123"), role="supplier")
    b = db.create_user("b@firm.ru", hash_password("password123"), role="supplier")
    ra, rb = db.add_request(IMPL_SUB, supplier_id=a), db.add_request(NEW_SUB, supplier_id=b)
    assert [r["id"] for r in db.list_requests(supplier_id=a)] == [ra]
    assert db.counts(supplier_id=b)["new"] == 1 and db.counts(supplier_id=a)["new"] == 1
    assert db.get_request(ra)["supplier_email"] == "a@firm.ru"
    # отозвать можно только свою и только новую
    assert db.withdraw(ra, supplier_id=b) is False
    assert db.withdraw(ra, supplier_id=a) is True
    assert db.get_request(ra)["status"] == "withdrawn"
    assert db.withdraw(ra, supplier_id=a) is False          # уже отозвана
    db.set_status(rb, "review", "", None)
    assert db.withdraw(rb, supplier_id=b) is False          # модератор уже проверяет
    assert db.get_request(rb)["review_at"]


def test_internal_note_hidden_from_supplier(db):
    mod = db.create_user("m@priisk.pro", hash_password("password123"))
    r = db.add_request(IMPL_SUB)
    db.update_request(r, {"internal_note": "проверить, не конкуренты ли"}, mod)
    db.set_status(r, "rejected", "Вне профиля каталога", mod)
    assert [e["action"] for e in db.events(r)] == ["created", "note", "status"]
    assert [e["action"] for e in db.events(r, public=True)] == ["created", "status"]
    req = db.get_request(r)
    assert req["reply"] == "Вне профиля каталога" and req["internal_note"] == "проверить, не конкуренты ли"


def test_resubmit_and_roles(db):
    s = db.create_user("s@firm.ru", hash_password("password123"), role="supplier")
    first = db.add_request(IMPL_SUB, supplier_id=s)
    second = db.add_request(IMPL_SUB, supplier_id=s, resubmit_of=first)
    assert db.get_request(second)["resubmit_of"] == first
    assert db.events(second)[0]["details"] == f"Повторная к №{first}"
    assert db.count_users("moderator") == 0 and db.count_users("supplier") == 1


def test_email_codes(db):
    db.save_code("a@x.ru", "register", "h1", 600, "pw-hash")
    row = db.get_code("A@X.RU", "register")                       # почта без учёта регистра
    assert row["code_hash"] == "h1" and row["password_hash"] == "pw-hash"
    assert db.code_failed("a@x.ru", "register") == 1
    db.save_code("a@x.ru", "register", "h2", 600)                 # новый код: попытки с нуля, пароль сохранён
    row = db.get_code("a@x.ru", "register")
    assert row["code_hash"] == "h2" and row["attempts"] == 0 and row["password_hash"] == "pw-hash"
    db.expire_code("a@x.ru", "register")
    assert db.get_code("a@x.ru", "register")["expires_at"] < time.time()
    assert db.get_code("a@x.ru", "reset") is None
    db.delete_code("a@x.ru", "register")
    assert db.get_code("a@x.ru", "register") is None
