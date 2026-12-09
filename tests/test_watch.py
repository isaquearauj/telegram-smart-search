import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from tgsearch import promo_delivery, promo_menu, watch
from tgsearch.models import Message


def user_alert(label, ceiling, **filters):
    return promo_menu.Alert(1, f"custom:{label.lower()}", label, ceiling, 0, json.dumps(filters))


def offers(text, alert, kind="channel"):
    message = Message("Offers", 1, None, text, link="https://t.me/offers/1")
    return list(watch.promo_matches(message, kind, [(alert, watch.profile_for_alert(alert))]))


def test_fresh_state_has_no_alerts_and_no_built_in_products():
    with sqlite3.connect(":memory:") as db:
        db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(db)
        assert promo_menu.alerts(db) == []
    for name in ("PROFILE", "PHONE_LABELS", "RAM_LABELS", "match_offer", "classify_phone"):
        assert not hasattr(watch, name)


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("Air Fryer Mondial 4L\nR$ 399,90 no Pix", True),
        ("Fritadeira airfryer mondial 4 litros\nR$ 399,90 no Pix", False),  # words are the rule
        ("Air fryer Mondial 4L\nR$ 450,01 no Pix", False),  # above the ceiling
        ("Air fryer Mondial 4L\nR$ 440,00 no Pix\nFrete: R$ 20,00", False),  # freight counts
        ("Air fryer Mondial 4L usada\nR$ 200,00 no Pix", False),  # block_used is on by default
    ],
)
def test_alert_is_the_users_words_and_ceiling(text, matches):
    assert bool(offers(text, user_alert("Air fryer Mondial", 45000))) is matches


def test_user_filters_aliases_exclude_include_and_min_price():
    alert = user_alert(
        "Parafusadeira TB-21PX",
        12000,
        aliases=["tb21px"],
        exclude=["bateria avulsa"],
        include=["21v"],
        min_price=5000,
    )
    good = "Furadeira The Black Tools TB21PX 21V\nPor R$ 99,90 no Pix\nhttps://s.shopee.com.br/1"
    assert [o.price for o in offers(good, alert)] == [9990]
    assert offers(good.replace("21V", "18V"), alert) == []  # include word missing
    assert offers(good + "\nbateria avulsa", alert) == []  # excluded word
    assert offers(good.replace("99,90", "39,90"), alert) == []  # under the minimum price


def test_poll_cursor_queues_only_new_matching_posts():
    class Client:
        messages = [SimpleNamespace(id=10, message="Air fryer Mondial\nR$ 300,00 no Pix")]

        async def get_entity(self, chat):
            return SimpleNamespace(id=12, broadcast=True, username="offers")

        async def get_messages(self, entity, *, limit):
            return self.messages[-limit:]

        async def iter_messages(self, entity, *, min_id, reverse):
            assert reverse
            for item in self.messages:
                if item.id > min_id:
                    yield item

    client = Client()
    with sqlite3.connect(":memory:") as db:
        db.executescript(watch.SCHEMA)
        db.executescript(promo_delivery.SCHEMA)
        promo_menu.init(db)
        with db:
            db.execute(
                "INSERT INTO promo_alerts (product, label, ceiling) VALUES (?, ?, ?)",
                ("custom:air fryer mondial", "Air fryer Mondial", 45000),
            )
        asyncio.run(watch.scan(client, db, ["@offers"]))  # first run only sets the cursor
        assert not db.execute("SELECT * FROM promo_outbox").fetchall()
        client.messages.append(SimpleNamespace(id=11, message="Air fryer Mondial\nR$ 380 no Pix"))
        client.messages.append(SimpleNamespace(id=12, message="Geladeira Brastemp\nR$ 300"))
        asyncio.run(watch.scan(client, db, ["@offers"]))
        assert db.execute("SELECT last_id FROM cursors").fetchone() == (12,)
        assert len(db.execute("SELECT * FROM promo_outbox").fetchall()) == 1
