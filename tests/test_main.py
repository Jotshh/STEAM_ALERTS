import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from steam_alert.alert_manager import AlertStore
from steam_alert.deal_detector import Action, Decision
from steam_alert.discord_client import DiscordError, build_embed
from steam_alert.main import ConfigError, load_games, run
from steam_alert.steam_client import SteamError

T0 = datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc)
WEBHOOK = "https://discord.com/api/webhooks/1/token"


class Env:
    def __init__(self, tmp_path, make_deal, discount=50, enabled=True):
        self.games = tmp_path / "games.json"
        self.alerts = tmp_path / "alerts.json"
        self.games.write_text(json.dumps([
            {"name": "Cyberpunk 2077", "appid": 1091500, "min_discount": 30, "enabled": enabled}]))
        self.make_deal, self.discount, self.now = make_deal, discount, T0
        self.sent, self.fail_send, self.fail_fetch = [], False, False
        self.initial, self.unavailable, self.invalid_price = 19999, False, False
        self.embeds = []
        self.free = self.full_discount = False

    def fetch(self, appid, name, **kw):
        if self.fail_fetch:
            raise SteamError("falhou")
        deal = self.make_deal(self.discount, initial=self.initial, appid=appid)
        if self.unavailable:
            return replace(deal, available=False)
        if self.invalid_price:
            return replace(deal, final_price=0)
        if self.free:
            return replace(deal, is_free=True, initial_price=0, final_price=0, discount_percent=0)
        if self.full_discount:
            return replace(deal, final_price=0, discount_percent=100)
        return deal

    def send(self, url, deal, now, previous=None, **kw):
        if self.fail_send:
            raise DiscordError("falhou")
        self.sent.append((deal.discount_percent, previous))
        self.embeds.append(build_embed(deal, now, previous, kw.get("price_update")))

    def run(self, **kw):
        return run(self.games, self.alerts, kw.pop("webhook", WEBHOOK), fetch=self.fetch,
                   send=self.send, now_fn=lambda: self.now, sleep=lambda s: None,
                   request_delay=0, **kw)

    def state(self):
        store = AlertStore(self.alerts)
        store.load()
        return store.get(1091500)


@pytest.fixture
def env(tmp_path, make_deal):
    return Env(tmp_path, make_deal)


def test_new_sale_notifies_once_then_waits_a_week(env):
    assert env.run() == 0 and len(env.sent) == 1
    env.now = T0 + timedelta(hours=1)
    env.run()
    assert len(env.sent) == 1
    env.now = T0 + timedelta(days=8)
    env.run()
    assert len(env.sent) == 2


def test_state_survives_between_runs(env):
    env.run()
    assert env.state().is_on_sale and env.state().last_notified == T0


def test_discount_change_notifies_again(env):
    env.run()
    env.discount, env.now = 60, T0 + timedelta(hours=1)
    env.run()
    assert env.sent == [(50, None), (60, 50)]


def test_sale_end_then_new_sale(env):
    env.run()
    env.discount, env.now = 0, T0 + timedelta(hours=1)
    env.run()
    assert not env.state().is_on_sale
    env.discount, env.now = 50, T0 + timedelta(hours=2)
    env.run()
    assert len(env.sent) == 2


def test_discord_failure_keeps_state_for_retry(env):
    env.fail_send = True
    assert env.run() == 1
    state = env.state()
    assert state is not None and not state.is_on_sale and state.last_notified is None
    assert state.lowest_prices["BRL"].price == 10000
    env.fail_send = False
    env.now = T0 + timedelta(minutes=30)
    assert env.run() == 0 and len(env.sent) == 1


def test_dry_run_changes_nothing(env):
    assert env.run(dry_run=True, webhook=None) == 0
    assert env.sent == [] and not env.alerts.exists()


def test_steam_failure_returns_error(env):
    env.fail_fetch = True
    assert env.run() == 1 and env.sent == []


def test_minimum_price_updates_below_discount_threshold_without_alert(env):
    env.discount = 15

    assert env.run() == 0

    assert env.sent == []
    assert env.state().lowest_prices["BRL"].price == 17000


def test_steam_failure_preserves_existing_price_history(env):
    store = AlertStore(env.alerts)
    store.load()
    store.record_lowest_price(env.make_deal(50, initial=20000), T0)
    store.save()
    env.fail_fetch = True

    assert env.run() == 1

    assert env.state().lowest_prices["BRL"].price == 10000


def test_unavailable_game_preserves_price_history_and_ends_sale(env):
    assert env.run() == 0
    previous = env.state()
    assert previous.is_on_sale
    env.unavailable = True
    env.now = T0 + timedelta(hours=1)

    assert env.run() == 0

    current = env.state()
    assert current.lowest_prices == previous.lowest_prices
    assert current.last_notified == previous.last_notified
    assert current.is_on_sale is False


def test_invalid_price_preserves_existing_minimum(env):
    assert env.run() == 0
    env.invalid_price = True
    env.now = T0 + timedelta(hours=1)

    assert env.run() == 0

    assert env.state().lowest_prices["BRL"].price == 10000


def test_new_record_alone_does_not_send_duplicate_notification(env):
    assert env.run() == 0
    env.initial = 17999
    env.now = T0 + timedelta(hours=1)

    assert env.run() == 0

    assert len(env.sent) == 1
    assert env.state().lowest_prices["BRL"].price == 9000


def test_failed_new_record_alert_retries_with_highlight_and_clears_pending(env):
    store = AlertStore(env.alerts)
    store.load()
    previous_deal = env.make_deal(50, initial=11980, appid=1091500)
    store.record_lowest_price(previous_deal, T0)
    store.apply(previous_deal, Decision(Action.NEW_SALE), T0)
    store.save()

    env.discount, env.initial = 60, 9975
    env.now = T0 + timedelta(hours=1)
    env.fail_send = True
    assert env.run() == 1

    failed_state = env.state()
    assert failed_state.lowest_prices["BRL"].price == 3990
    pending = failed_state.pending_price_notifications["BRL"]
    assert pending.is_new_record
    assert pending.record.price == 3990 and pending.previous.price == 5990
    assert env.sent == [] and env.embeds == []

    env.fail_send = False
    env.now += timedelta(minutes=30)
    assert env.run() == 0

    assert len(env.sent) == 1
    record_field = next(
        field for field in env.embeds[0]["fields"]
        if field["name"] == "✨ NOVO MENOR PREÇO REGISTRADO!"
    )
    assert "R$ 39,90" in record_field["value"]
    assert "R$ 59,90" in record_field["value"]
    assert env.state().pending_price_notifications == {}

    env.now += timedelta(minutes=30)
    assert env.run() == 0
    assert len(env.sent) == 1


def test_disabled_game_ignored(tmp_path, make_deal):
    e = Env(tmp_path, make_deal, enabled=False)
    assert e.run() == 0 and e.sent == []


def test_max_price_blocks_alert_above_limit(tmp_path, make_deal):
    games = tmp_path / "games.json"
    alerts = tmp_path / "alerts.json"
    games.write_text(json.dumps([
        {"name": "Cyberpunk 2077", "appid": 1091500, "min_discount": 30,
         "max_price": 9000, "enabled": True}
    ]))
    sent = []

    deal = make_deal(50, initial=19999)
    result = run(
        games, alerts, WEBHOOK,
        fetch=lambda appid, name, **kw: deal,
        send=lambda *args, **kw: sent.append(args),
        now_fn=lambda: T0,
        sleep=lambda seconds: None,
    )

    assert result == 0
    assert sent == []


@pytest.mark.parametrize("webhook", [None, "", "http://discord.com/api/webhooks/1/x",
                                     "https://evil.example/api/webhooks/1/x"])
def test_invalid_webhook(env, webhook):
    assert env.run(webhook=webhook) == 2


@pytest.mark.parametrize("content", [
    "{x", "{}", '[1]', '[{"name": "", "appid": 1, "min_discount": 10}]',
    '[{"name": "a", "appid": "1", "min_discount": 10}]',
    '[{"name": "a", "appid": 1, "min_discount": 101}]',
    '[{"name": "a", "appid": 1, "min_discount": 10, "enabled": "yes"}]',
    '[{"name": "a", "appid": 1, "min_discount": 10, "max_price": -1}]',
    '[{"name": "a", "appid": 1, "min_discount": 10, "max_price": "10000"}]',
    '[{"name": "a", "appid": 1, "min_discount": 10}, {"name": "b", "appid": 1, "min_discount": 10}]',
])
def test_invalid_games_config(tmp_path, content):
    path = tmp_path / "games.json"
    path.write_text(content)
    with pytest.raises(ConfigError):
        load_games(path)


def test_default_config_is_valid():
    from steam_alert.main import DEFAULT_GAMES
    games = load_games(DEFAULT_GAMES)
    assert games
    assert all(game.enabled for game in games)


def _field(embed, name):
    return next((f for f in embed["fields"] if f["name"] == name), None)


RECORD = "✨ NOVO MENOR PREÇO REGISTRADO!"


def test_unavailable_then_back_with_same_discount_alerts_again(env):
    env.run()
    env.unavailable, env.now = True, T0 + timedelta(hours=1)
    assert env.run() == 0
    assert env.state().is_on_sale is False

    env.unavailable, env.now = False, T0 + timedelta(hours=2)
    assert env.run() == 0

    assert len(env.sent) == 2
    assert env.state().is_on_sale is True


def test_steam_error_then_back_with_same_discount_does_not_alert_again(env):
    env.run()
    env.fail_fetch, env.now = True, T0 + timedelta(hours=1)
    assert env.run() == 1
    assert env.state().is_on_sale is True

    env.fail_fetch, env.now = False, T0 + timedelta(hours=2)
    assert env.run() == 0

    assert len(env.sent) == 1


def test_free_game_ends_sale_and_return_alerts_again(env):
    env.run()
    previous = env.state()
    env.free, env.now = True, T0 + timedelta(hours=1)
    assert env.run() == 0

    ended = env.state()
    assert ended.is_on_sale is False
    assert ended.lowest_prices == previous.lowest_prices
    assert ended.last_notified == previous.last_notified

    env.free, env.now = False, T0 + timedelta(hours=2)
    assert env.run() == 0
    assert len(env.sent) == 2


def test_zero_price_promotion_alerts_without_touching_price_history(env):
    env.full_discount = True
    assert env.run() == 0

    assert len(env.sent) == 1
    assert env.state().is_on_sale is True
    assert env.state().lowest_prices == {}
    assert not any("PREÇO" in f["name"].upper() for f in env.embeds[0]["fields"])


def test_zero_price_keeps_existing_minimum(env):
    assert env.run() == 0
    env.full_discount, env.now = True, T0 + timedelta(hours=1)
    assert env.run() == 0

    assert len(env.sent) == 2
    assert env.state().lowest_prices["BRL"].price == 10000


def test_new_record_inside_repeat_window_is_pending_and_sent_on_next_alert(env):
    assert env.run() == 0
    env.initial, env.now = 17999, T0 + timedelta(hours=1)
    assert env.run() == 0
    assert len(env.sent) == 1

    pending = env.state().pending_price_notifications["BRL"]
    assert (pending.record.price, pending.previous.price) == (9000, 10000)

    env.now = T0 + timedelta(days=8)
    assert env.run() == 0
    assert len(env.sent) == 2
    value = _field(env.embeds[1], RECORD)["value"]
    assert "R$ 90,00" in value and "R$ 100,00" in value
    assert "Registrado em" in value
    assert env.state().pending_price_notifications == {}


def test_pending_record_keeps_original_previous_price(env):
    env.run()
    env.initial, env.now = 17999, T0 + timedelta(hours=1)
    env.run()
    env.initial, env.now = 15999, T0 + timedelta(hours=2)
    env.run()
    pending = env.state().pending_price_notifications["BRL"]
    assert (pending.record.price, pending.previous.price) == (8000, 10000)

    env.now = T0 + timedelta(days=8)
    env.run()
    value = _field(env.embeds[1], RECORD)["value"]
    assert "R$ 80,00" in value and "R$ 100,00" in value and "R$ 90,00" not in value


def test_failed_send_after_pending_record_keeps_original_previous(env):
    env.run()
    env.initial, env.now = 17999, T0 + timedelta(hours=1)
    env.run()
    env.initial, env.now, env.fail_send = 15999, T0 + timedelta(days=8), True
    assert env.run() == 1
    pending = env.state().pending_price_notifications["BRL"]
    assert (pending.record.price, pending.previous.price) == (8000, 10000)

    env.fail_send = False
    env.now += timedelta(minutes=30)
    assert env.run() == 0
    value = _field(env.embeds[1], RECORD)["value"]
    assert "R$ 80,00" in value and "R$ 100,00" in value
    assert env.state().pending_price_notifications == {}


def test_record_below_discount_threshold_becomes_pending_for_first_alert(env):
    env.discount = 15
    assert env.run() == 0
    env.initial, env.now = 17999, T0 + timedelta(hours=1)
    assert env.run() == 0
    assert env.sent == []
    pending = env.state().pending_price_notifications["BRL"]
    assert (pending.record.price, pending.previous.price) == (15300, 17000)

    env.discount, env.initial, env.now = 50, 19999, T0 + timedelta(hours=2)
    assert env.run() == 0
    assert len(env.sent) == 1
    value = _field(env.embeds[0], RECORD)["value"]
    assert "R$ 100,00" in value and "R$ 170,00" in value
    assert env.state().pending_price_notifications == {}


def test_price_tie_is_not_a_new_record(env):
    env.run()
    env.now = T0 + timedelta(days=8)
    assert env.run() == 0

    assert env.state().pending_price_notifications == {}
    assert env.state().lowest_prices["BRL"].observed_at == T0
    assert _field(env.embeds[1], RECORD) is None
    assert _field(env.embeds[1], "Menor preço observado") is not None


def test_dry_run_leaves_existing_alerts_file_byte_identical(env):
    assert env.run() == 0
    before = env.alerts.read_bytes()

    env.initial, env.now = 17999, T0 + timedelta(days=8)
    assert env.run(dry_run=True, webhook=None) == 0
    env.unavailable = True
    assert env.run(dry_run=True, webhook=None) == 0

    assert env.alerts.read_bytes() == before
    assert len(env.sent) == 1
