import time
import pytest
from app import config, service


@pytest.fixture(autouse=True)
def db(tmp_path):
    service.init(str(tmp_path / "t.db"))
    config.START_PRICE = 1


def mk(word="Привет Бланка"):
    return service.create_order(word, "t.me/x", "Биз", "@user")


def test_phrase_joined():
    assert mk()["word"] == "ПриветБланка"


def test_price_doubles_and_goes_live():
    assert service.next_price() == 1
    o = service.approve(mk()["id"])
    assert o["price"] == 1
    service.confirm_payment(o["id"])
    assert service.current_word()["text"] == "ПриветБланка"
    assert service.next_price() == 2
    o2 = service.approve(mk("Два")["id"])
    service.confirm_payment(o2["id"])
    assert service.next_price() == 4
    assert len(service.history()) == 1


def test_slot_locked_during_pay_window():
    a, b = mk("A"), mk("B")
    service.approve(a["id"])
    with pytest.raises(service.OrderError):
        service.approve(b["id"])
    assert service.state()["locked"]


def test_expiry_frees_slot():
    a, b = mk("A"), mk("B")
    service.approve(a["id"])
    service._conn.execute("UPDATE orders SET expires_at=? WHERE id=?", (time.time() - 1, a["id"]))
    service._conn.commit()
    assert [o["id"] for o in service.sweep_expired()] == [a["id"]]
    service.approve(b["id"])  # слот свободен


def test_claim_freezes_timer_then_deny():
    a = service.approve(mk("A")["id"])
    service.claim_paid(a["token"], "bizum")
    service._conn.execute("UPDATE orders SET expires_at=? WHERE id=?", (time.time() - 1, a["id"]))
    service._conn.commit()
    assert service.sweep_expired() == []
    assert service.slot_lock()
    service.deny_payment(a["id"])
    assert not service.slot_lock()


def test_late_claim_rejected():
    a = service.approve(mk("A")["id"])
    service._conn.execute("UPDATE orders SET expires_at=? WHERE id=?", (time.time() - 1, a["id"]))
    service._conn.commit()
    with pytest.raises(service.OrderError):
        service.claim_paid(a["token"], "bizum")


@pytest.mark.parametrize("bad", ["", "   ", "x" * 50, "<b>x</b>", "http://evil.com"])
def test_bad_words(bad):
    with pytest.raises(service.OrderError):
        service.clean_word(bad)


def test_bad_url():
    with pytest.raises(service.OrderError):
        service.clean_url("javascript:alert(1)")
    assert service.clean_url("https://a.com") == "https://a.com"


def test_anonymous_order():
    o = service.create_order("Секрет", "", "", "")
    assert o["business"] == "" and o["url"] is None and o["contact"] == ""
    o = service.approve(o["id"])
    service.confirm_payment(o["id"])
    assert service.current_word()["text"] == "Секрет"


def _png(size=(300, 200), fmt="PNG"):
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(b, fmt)
    return b.getvalue()


def test_logo_saved_square_and_cleaned(tmp_path):
    from PIL import Image
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    name = images.save_logo(_png())
    im = Image.open(tmp_path / "logos" / name)
    assert im.size == (256, 256) and im.format == "PNG"
    o = service.create_order("Лого", "", "", "", "", name)
    service.reject(o["id"])
    assert not (tmp_path / "logos" / name).exists()


def test_logo_goes_live_and_can_be_dropped(tmp_path):
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    a = service.create_order("А", "", "", "", "", images.save_logo(_png()))
    b = service.create_order("Б", "", "", "", "", images.save_logo(_png()))
    service.drop_logo(b["id"])
    assert service.get_order(b["id"])["logo"] is None
    service.confirm_payment(service.approve(a["id"])["id"])
    assert service.current_word()["logo"]


@pytest.mark.parametrize("data", [b"", b"not an image", b"<svg xmlns='http://www.w3.org/2000/svg'/>"])
def test_logo_rejects_garbage(data, tmp_path):
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    with pytest.raises(images.LogoError):
        images.save_logo(data)


def test_logo_rejects_gif_and_huge(tmp_path):
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    with pytest.raises(images.LogoError):
        images.save_logo(_png(fmt="GIF"))
    config.MAX_LOGO_BYTES = 100
    with pytest.raises(images.LogoError):
        images.save_logo(_png())
    config.MAX_LOGO_BYTES = 2 * 1024 * 1024


def test_reset_all(tmp_path):
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    name = images.save_logo(_png())
    o = service.approve(service.create_order("А", "", "", "", "", name)["id"])
    service.confirm_payment(o["id"])
    service.create_order("Б", "", "", "")
    assert service.reset_all() == (1, 2)
    assert service.current_word() is None and service.next_price() == config.START_PRICE
    assert not (tmp_path / "logos" / name).exists()
    assert service.create_order("В", "", "", "")["id"] == 1


def test_cover_renders_png():
    from app import cover
    for word, biz in [("Привет", "Лимпиеза"), ("ОченьДлинноеСловоДляПроверкиВместимости", ""), ("A", "x" * 200)]:
        png = cover.make_cover(word, 2, 4, biz, "https://example.com/" + "a" * 100, None)
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 5000


def test_post_text_next_price_is_double():
    from app import bot
    t = bot.post_text({"word": "Привет", "price": 2, "business": "", "url": None})
    assert "Заплатили: <b>2 €</b>" in t and "<b>4 €</b>" in t
    t = bot.post_text({"word": "Привет", "price": 1, "business": "", "url": None})
    assert "<b>2 €</b>" in t


def test_backup_zip_contains_db_and_logos(tmp_path):
    import io, sqlite3, zipfile
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    name = images.save_logo(_png())
    o = service.approve(service.create_order("Копия", "", "", "", "", name)["id"])
    service.confirm_payment(o["id"])
    z = zipfile.ZipFile(io.BytesIO(service.make_backup()))
    assert "wordsite.db" in z.namelist() and f"logos/{name}" in z.namelist()
    p = tmp_path / "restored.db"
    p.write_bytes(z.read("wordsite.db"))
    c = sqlite3.connect(p)
    assert c.execute("select text from words").fetchone()[0] == "Копия"
    assert [n for n in service.make_backup(False) and zipfile.ZipFile(io.BytesIO(service.make_backup(False))).namelist()] == ["wordsite.db"]


@pytest.mark.parametrize("raw,want", [
    ("https://t.me/budvkurse_cb", "@budvkurse_cb"),
    ('"https://t.me/budvkurse_cb"', "@budvkurse_cb"),
    ("t.me/budvkurse_cb/", "@budvkurse_cb"),
    ("@budvkurse_cb", "@budvkurse_cb"),
    ("budvkurse_cb", "@budvkurse_cb"),
    ("-1001234567890", "-1001234567890"),
    ("", ""),
])
def test_channel_id_normalized(raw, want):
    assert config._channel_id(raw) == want


@pytest.mark.parametrize("p,want", [(1, "1"), (2, "2"), (999, "999"), (1024, "1 024"), (32768, "32 768"),
                                    (1048576, "1 048 576"), (0.5, "0.5"), (2.25, "2.25")])
def test_price_format(p, want):
    from app import fmt
    assert fmt.price(p) == want


def test_date_ru():
    from app import fmt
    assert fmt.date_ru(0) == "1 января 1970 г. в 01:00"


def test_stats_counts_funnel_and_visitors():
    a = service.approve(service.create_order("А", "", "", "")["id"])
    service.confirm_payment(a["id"])                       # оплачено 1 €
    b = service.approve(service.create_order("Б", "", "", "")["id"])
    service.confirm_payment(b["id"])                       # оплачено 2 €
    c = service.create_order("В", "", "", "")
    service.reject(c["id"])
    d = service.approve(service.create_order("Г", "", "", "")["id"])
    service._conn.execute("UPDATE orders SET expires_at=? WHERE id=?", (time.time() - 1, d["id"]))
    service._conn.commit()
    service.sweep_expired()
    service.ping("v1"); service.ping("v1"); service.ping("v2")
    st = service.stats()
    t = st["all"]
    assert (t["created"], t["approved"], t["paid"], t["rejected"], t["expired"]) == (4, 3, 2, 1, 1)
    assert t["revenue"] == 3 and t["visitors"] == 2 and st["today"]["created"] == 4
    assert st["words"]["total"] == 2 and st["words"]["next_price"] == 4
    from app import bot
    txt = bot.stats_text(st)
    assert "Выручка: <b>3 €</b>" in txt and "Посетителей: 2" in txt


def test_remove_current_word_rolls_back_price_and_previous_returns(tmp_path):
    from app import images
    config.LOGO_DIR = str(tmp_path / "logos")
    a = service.approve(service.create_order("Первое", "", "", "")["id"]); service.confirm_payment(a["id"])
    name = images.save_logo(_png())
    b = service.approve(service.create_order("Board", "", "", "", "", name)["id"]); service.confirm_payment(b["id"])
    assert service.current_word()["text"] == "Board" and service.next_price() == 4
    cur, prev = service.remove_current_word(service.current_word()["id"])
    assert cur["text"] == "Board" and prev["text"] == "Первое"
    assert service.current_word()["text"] == "Первое" and service.next_price() == 2   # снова 2 €
    assert service.get_order(b["id"])["status"] == "removed"
    assert not (tmp_path / "logos" / name).exists()
    # клиент переделал: тот же слот, номер слова без пропуска
    c = service.approve(service.create_order("Board", "", "", "")["id"]); assert c["price"] == 2
    service.confirm_payment(c["id"])
    assert [w["id"] for w in service.all_words()] == [2, 1]
    assert service.stats()["all"]["revenue"] == 3  # 1 + 2: снятая покупка не считается


def test_remove_blocked_when_nothing_or_slot_locked_or_stale():
    with pytest.raises(service.OrderError):
        service.remove_current_word()
    a = service.approve(service.create_order("А", "", "", "")["id"]); service.confirm_payment(a["id"])
    service.approve(service.create_order("Б", "", "", "")["id"])      # слот занят оплатой
    with pytest.raises(service.OrderError):
        service.remove_current_word()
