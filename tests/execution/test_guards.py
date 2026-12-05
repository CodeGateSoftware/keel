"""Tests for keel.execution.guards -- the twelve §14 hard rails.

Each rail gets a focused test: a fully compliant baseline intent (`_intent()` against an empty,
freshly-seeded `repo`) passes every rail; each rail test perturbs exactly the dimension that rail
checks (and, where a rail's inputs are shared with another rail -- e.g. exposure/concentration
both read from open positions -- tunes the config/seed data so only the rail under test trips),
so `result.violations` names precisely the rail expected.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any
from unittest import mock

import pytest
from keel_core.products import parse_spot_product_id
from keel_core.subscription import SubscriptionStatus
from keel_core.telemetry import bind_venue, unbind_venue
from keel_core.trade_scope import READ_ONLY, TRADING, TradeScopeState

from keel.config import (
    DEFAULT_SETTLEMENT_CURRENCIES,
    AutoTradeConfig,
    Caps,
    Config,
    MarketDataConfig,
    MoneyMgmtConfig,
    SubscriptionConfig,
)
from keel.data.db import connect, migrate
from keel.data.repository import Repository
from keel.execution import guards
from keel.execution.guards import LIVE_STATE_RAILS, GuardResult, OrderIntent, check
from keel.types import Side
from tests.conftest import attest_cash_posture, attest_subscription, attest_trade_scope

NOW_TS = 1_700_000_000  # 2023-11-14T22:13:20Z -- well inside its UTC day for boundary tests


_LARGE_ALLOWANCE = Decimal("10000000")


@pytest.fixture
def repo() -> Repository:
    """A freshly migrated repo, pre-seeded with a fully compliant `agent_state`.

    The subscription is seeded with a very large, attested allowance so pre-existing rail tests
    (which don't exercise rail 14) aren't incidentally tripped by it; rail-14-specific tests below
    override it with `_attest(...)` to exercise realistic caps.
    """
    conn = connect(":memory:")
    migrate(conn)
    r = Repository(conn)
    r.set_state("kill_switch", False)
    r.set_state("last_feed_ts", NOW_TS)
    attest_subscription(r, now_ts=NOW_TS, free_volume_usd=_LARGE_ALLOWANCE)
    # Rail 20 (#233) fails closed without a trade-scope record, so every test that is not ABOUT
    # rail 20 gets the CONFIRMED shape the v14 backfill produces for an already-live venue --
    # same reason this fixture seeds the kill-switch, feed timestamp and subscription.
    attest_trade_scope(r, now_ts=NOW_TS)
    # Rail 22 (#691) likewise fails closed without a cash-posture record.
    attest_cash_posture(r, now_ts=NOW_TS)
    return r


def _config(
    *,
    allowlist: tuple[str, ...] = ("BTC", "ETH", "PAXG"),
    max_per_order_usd: Decimal = Decimal("100"),
    max_per_day_usd: Decimal = Decimal("300"),
    max_exposure_usd: Decimal = Decimal("1000"),
    max_per_asset_pct: Decimal = Decimal("0.5"),
    max_total_dd_pct: Decimal = Decimal("0.20"),
    max_weekly_dd_pct: Decimal = Decimal("0.08"),
    interval_sec: int = 900,
    unsubscribed_allowance_usd: Decimal = Decimal("0"),
    pacing: str = "opportunistic",
    max_consecutive_losses: int = 0,
    settlement_currencies: frozenset[str] = DEFAULT_SETTLEMENT_CURRENCIES,
) -> Config:
    return Config(
        allowlist=list(allowlist),
        target_weights={},
        risk_pct=Decimal("0.01"),
        caps=Caps(
            max_per_order_usd=max_per_order_usd,
            max_per_day_usd=max_per_day_usd,
            max_exposure_usd=max_exposure_usd,
            max_per_asset_pct=max_per_asset_pct,
        ),
        market_data=MarketDataConfig(granularities=[], history_days=365),
        auto_trade=AutoTradeConfig(interval_sec=interval_sec),
        money_mgmt=MoneyMgmtConfig(
            max_total_dd_pct=max_total_dd_pct,
            max_weekly_dd_pct=max_weekly_dd_pct,
            max_consecutive_losses=max_consecutive_losses,
        ),
        subscription=SubscriptionConfig(
            unsubscribed_allowance_usd=unsubscribed_allowance_usd,
            pacing=pacing,
        ),
        settlement_currencies=settlement_currencies,
    )


def _intent(**overrides: Any) -> OrderIntent:
    base: dict[str, Any] = dict(
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("0.001"),
        entry=Decimal("50000"),
        stop=Decimal("49000"),  # 2% move -- clears the min-move floor
        notional=Decimal("50"),
        is_dca=False,
        rule_kind="pullback_continuation",
        available_quote=_LARGE_ALLOWANCE,  # comfortably covers every notional used below
        # Rail 17 fails closed on None, so every test that is not ABOUT rail 17 supplies a
        # fresh attestation -- same reason this helper supplies `available_quote` for rail 13.
        withdrawals_enabled=True,
    )
    base.update(overrides)
    return OrderIntent(**base)


def _keys(result: GuardResult) -> set[str]:
    return {v.split(":", 1)[0] for v in result.violations}


def _seed_filled_order(
    repo: Repository,
    *,
    product_id: str,
    side: Side,
    qty: Decimal,
    price: Decimal,
    created_at: int,
    fee: Decimal = Decimal("0"),
) -> None:
    repo.insert_order(
        dict(
            mode="live",
            product_id=product_id,
            side=side.value,
            order_type="market",
            qty=qty,
            limit_price=price,
            status="filled",
            fee=fee,
            expected_fill=price,
            actual_fill=price,
            raw_response=None,
            confirmation="auto",
            rule_id=None,
            created_at=created_at,
            updated_at=created_at,
        )
    )


def _seed_partial_buy(
    repo: Repository,
    *,
    ordered_qty: Decimal,
    filled_qty: Decimal,
    price: Decimal,
    limit_price: Decimal,
    created_at: int,
    side: Side = Side.BUY,
) -> None:
    """A live order the venue has only partly executed, as reconciliation now records it
    (#446): the ORDERED size stays in `qty`, the observed fill in `filled_quantity`, and the
    status is the distinct non-terminal `partially_filled`. `side` defaults to BUY (the
    entry case); the SELL case is a partially-executed exit bracket."""
    repo.insert_order(
        dict(
            mode="live",
            product_id="BTC-USD",
            side=side.value,
            order_type="limit",
            qty=ordered_qty,
            limit_price=limit_price,
            status="partially_filled",
            fee=Decimal("0"),
            expected_fill=limit_price,
            actual_fill=price,  # the venue's running average across the fills so far
            filled_quantity=filled_qty,
            raw_response=None,
            confirmation="auto",
            rule_id=None,
            created_at=created_at,
            updated_at=created_at,
        )
    )


# -- compliant baseline -------------------------------------------------------------------------


def test_compliant_intent_passes_all_rails(repo):
    result = check(_intent(), repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 1: halal allowlist ---------------------------------------------------------------------


def test_rail1_halal_allowlist_rejects_non_allowlisted_asset(repo):
    intent = _intent(product_id="DOGE-USD")

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"halal_allowlist"}


# -- rail 2: per-order $ cap ----------------------------------------------------------------------


def test_rail2_per_order_cap_rejects_over_cap(repo):
    intent = _intent(notional=Decimal("150"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_order_cap"}


# -- rail 3: per-day $ cap -------------------------------------------------------------------------


def test_rail3_per_day_cap_rejects_when_running_total_exceeds_cap(repo):
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("2.6"),
        price=Decimal("100"),  # notional 260, spent earlier today
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("50"))  # 260 + 50 = 310 > 300 day cap

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_day_cap"}


def test_rail3_per_day_cap_ignores_spend_from_a_prior_day(repo):
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("2.6"),
        price=Decimal("100"),
        created_at=NOW_TS - 1_000_000,  # a prior UTC day
    )
    intent = _intent(notional=Decimal("50"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail3_counts_a_partially_filled_buy_at_what_was_actually_spent(repo):
    """#446: a partially-filled BUY spent `filled_quantity × average` -- THAT is today's
    spend, not nothing (the row was invisible to the old `("pending", "filled")` status set,
    so the partial bought a day's headroom that was really spent)."""
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.0076"),  # ordered 380 -- deliberately over the cap too
        filled_qty=Decimal("0.0056"),  # actually spent 280 of it
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("50"))  # 280 + 50 = 330 > 300 day cap

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_day_cap"}


def test_rail3_does_not_reserve_the_unfilled_remainder_of_a_partial(repo):
    """The other half of the same decision: the unfilled remainder bought nothing, so it must
    not be reserved against the cap either. Counting the ORDERED size here (380 + 50 = 430)
    would veto an intent the account can afford -- spend is what left the account."""
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.0076"),  # ordered 380
        filled_qty=Decimal("0.002"),  # actually spent 100
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("50"))  # 100 + 50 = 150 <= 300

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 4: total open-exposure cap ---------------------------------------------------------------


def test_rail4_total_exposure_cap_rejects_over_cap(repo):
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.BUY,
        qty=Decimal("9.6"),
        price=Decimal("100"),  # 960 notional already open, a prior day (no day-cap overlap)
        created_at=NOW_TS - 1_000_000,
    )
    intent = _intent(product_id="BTC-USD", notional=Decimal("45"))  # 960 + 45 = 1005 > 1000
    config = _config(max_exposure_usd=Decimal("1000"), max_per_asset_pct=Decimal("0.6"))

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"total_exposure_cap"}


# -- rail 4: DCA is exempt (#841) -- rail 14 bounds DCA, not max_exposure_usd ----------------------


def _seed_open_exposure(repo: Repository, *, product_id: str, notional: Decimal) -> None:
    """Open `notional` of `product_id`, filled well before this UTC month (so it counts toward
    rails 4/6 but not toward rails 3/14's day or month spend)."""
    _seed_filled_order(
        repo,
        product_id=product_id,
        side=Side.BUY,
        qty=notional / Decimal("100"),
        price=Decimal("100"),
        created_at=NOW_TS - 40 * 86_400,
    )


def _dca_intent(**overrides: Any) -> OrderIntent:
    base: dict[str, Any] = dict(is_dca=True, rule_kind="dca", stop=None)
    base.update(overrides)
    return _intent(**base)


def test_rail4_dca_buy_over_max_exposure_is_not_vetoed_by_total_exposure(repo):
    """The operator's decision (#841): DCA is bounded by rail 14's attested monthly buy cap, not
    by `max_exposure_usd`. 960 open + 45 = 1005 > 1000, and nothing else binds."""
    _seed_open_exposure(repo, product_id="ETH-USD", notional=Decimal("960"))
    config = _config(max_exposure_usd=Decimal("1000"), max_per_asset_pct=Decimal("0.6"))

    result = check(_dca_intent(product_id="BTC-USD", notional=Decimal("45")), repo, config, NOW_TS)

    assert result.violations == []
    assert result.ok is True


def test_rail4_the_same_buy_without_is_dca_is_still_vetoed_by_total_exposure(repo):
    """The pairing to the test above: flip `is_dca` and nothing else, and rail 4 binds again."""
    _seed_open_exposure(repo, product_id="ETH-USD", notional=Decimal("960"))
    config = _config(max_exposure_usd=Decimal("1000"), max_per_asset_pct=Decimal("0.6"))

    result = check(
        _dca_intent(product_id="BTC-USD", notional=Decimal("45"), is_dca=False),
        repo,
        config,
        NOW_TS,
    )

    assert result.ok is False
    assert _keys(result) == {"total_exposure_cap"}


# -- rail 6: DCA is exempt too (#853) -- rail 14 and available cash bound DCA's aggregate spend,
# not max_per_asset_pct ------------------------------------------------------------------------


def test_rail6_dca_buy_over_the_per_asset_cap_is_not_vetoed_by_concentration(repo):
    """The operator's decision (#853): DCA is exempt from rail 6 too, mirroring rail 4's #841
    exemption. 960 open + 45 = 1005 > 1000 (0.1 * 10000, the per-asset limit); max_exposure_usd
    is raised out of the way so rail 4 cannot also fire and mask what this test is about."""
    _seed_open_exposure(repo, product_id="BTC-USD", notional=Decimal("960"))
    config = _config(max_exposure_usd=Decimal("10000"), max_per_asset_pct=Decimal("0.1"))

    result = check(_dca_intent(product_id="BTC-USD", notional=Decimal("45")), repo, config, NOW_TS)

    assert result.violations == []
    assert result.ok is True


def test_rail6_the_same_buy_without_is_dca_is_still_vetoed_by_concentration(repo):
    """The pairing to the test above: flip `is_dca` and nothing else, and rail 6 binds again.

    This also proves DCA holdings still count toward the concentration figure a RULE-trading
    entry sees: the 960 already open here was accumulated exactly as `_seed_open_exposure` seeds
    it for the DCA-exempt test above -- the exemption is FROM being gated by rail 6, not a blind
    spot in what it measures."""
    _seed_open_exposure(repo, product_id="BTC-USD", notional=Decimal("960"))
    config = _config(max_exposure_usd=Decimal("10000"), max_per_asset_pct=Decimal("0.1"))

    result = check(
        _dca_intent(product_id="BTC-USD", notional=Decimal("45"), is_dca=False),
        repo,
        config,
        NOW_TS,
    )

    assert result.ok is False
    assert _keys(result) == {"per_asset_concentration_cap"}


@pytest.mark.parametrize("is_dca", [False, True])
def test_rail6_never_gates_a_sell_whatever_the_order_class(repo, is_dca):
    """A SELL reduces exposure; rail 6 has never read one, and the DCA exemption changes that
    for neither class."""
    _seed_open_exposure(repo, product_id="BTC-USD", notional=Decimal("2000"))
    config = _config(max_exposure_usd=Decimal("10000"), max_per_asset_pct=Decimal("0.01"))
    intent = _intent(
        side=Side.SELL,
        stop=None,
        notional=Decimal("50"),
        is_dca=is_dca,
        rule_kind="target_harvest",
    )

    result = check(intent, repo, config, NOW_TS)

    assert _keys(result) == set()
    assert result.ok is True


def test_rail14_dca_buy_over_the_monthly_cap_is_still_vetoed_when_exposure_is_also_over(repo):
    """Rail 14 is now (with rails 4 and 6 both exempt) the binding DCA limit: it still fires.
    PAXG 960 open (a prior month) + BTC 600 = 1560 > 1000; 600 > the attested 500."""
    _attest(repo, free_volume_usd=Decimal("500"))
    _seed_open_exposure(repo, product_id="PAXG-USD", notional=Decimal("960"))
    config = _config(
        max_per_order_usd=Decimal("100000"),
        max_per_day_usd=Decimal("100000"),
        max_exposure_usd=Decimal("1000"),
        max_per_asset_pct=Decimal("0.6"),  # moot for DCA now (rail 6 exempt too), kept generous
    )

    result = check(_dca_intent(product_id="BTC-USD", notional=Decimal("600")), repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"monthly_subscription_allowance"}


# -- rails 2, 3, 5, 13, 14 still bind a DCA buy (#853 only widens rails 4 and 6) -----------------


def test_rail2_per_order_cap_still_binds_dca(repo):
    intent = _dca_intent(notional=Decimal("150"))  # exceeds max_per_order_usd (100 default)

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_order_cap"}


def test_rail3_per_day_cap_still_binds_dca(repo):
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("2.6"),
        price=Decimal("100"),  # notional 260, spent earlier today
        created_at=NOW_TS - 50,
    )
    intent = _dca_intent(notional=Decimal("50"))  # 260 + 50 = 310 > 300 day cap

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_day_cap"}


def test_rail5_correlation_adjusted_sizing_still_binds_dca(repo):
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.BUY,
        qty=Decimal("2"),
        price=Decimal("100"),  # 200 already open in a correlated asset
        created_at=NOW_TS - 1_000_000,
    )
    # correlated cap = max_per_order_usd(100) * 0.5 = 50; 80 exceeds it
    intent = _dca_intent(product_id="BTC-USD", notional=Decimal("80"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"correlation_adjusted_sizing"}


def test_rail13_usdc_funding_still_binds_dca(repo):
    intent = _dca_intent(available_quote=Decimal("0"), notional=Decimal("50"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"usdc_funding"}


@pytest.mark.parametrize("is_dca", [False, True])
def test_rail4_never_gates_a_sell_whatever_the_order_class(repo, is_dca):
    """A SELL reduces exposure; rail 4 has never read one, and the DCA exemption changes that
    for neither class."""
    _seed_open_exposure(repo, product_id="BTC-USD", notional=Decimal("2000"))
    config = _config(max_exposure_usd=Decimal("1000"), max_per_asset_pct=Decimal("1"))
    intent = _intent(
        side=Side.SELL,
        stop=None,
        notional=Decimal("50"),
        is_dca=is_dca,
        rule_kind="target_harvest",
    )

    result = check(intent, repo, config, NOW_TS)

    assert "total_exposure_cap" not in _keys(result)
    assert result.ok is True


# -- rail 5: correlation-adjusted sizing -----------------------------------------------------------


def test_rail5_correlation_adjusted_sizing_rejects_oversized_correlated_add(repo):
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.BUY,
        qty=Decimal("2"),
        price=Decimal("100"),  # 200 already open in a correlated asset
        created_at=NOW_TS - 1_000_000,
    )
    # correlated cap = max_per_order_usd(100) * 0.5 = 50; 80 exceeds it
    intent = _intent(product_id="BTC-USD", notional=Decimal("80"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"correlation_adjusted_sizing"}


def test_rail5_correlation_adjusted_sizing_exempts_uncorrelated_gold(repo):
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.BUY,
        qty=Decimal("2"),
        price=Decimal("100"),
        created_at=NOW_TS - 1_000_000,
    )
    # PAXG (gold) is not "long crypto beta" -- no correlation scale-down applies to it.
    intent = _intent(product_id="PAXG-USD", notional=Decimal("80"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 6: per-asset concentration cap -----------------------------------------------------------


def test_rail6_per_asset_concentration_cap_rejects_over_cap(repo):
    # raise the per-order cap so only concentration (not rail 2) trips at notional=150
    config = _config(max_per_order_usd=Decimal("500"), max_per_asset_pct=Decimal("0.1"))
    intent = _intent(notional=Decimal("150"))  # per-asset limit = 0.1 * 1000 = 100 < 150

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_asset_concentration_cap"}


def test_the_exposure_rails_count_a_partially_filled_buy_at_observed_economics(repo):
    """#446: `_open_exposure_by_asset` read `status="filled"` only, so a partially-filled
    BUY's REAL inventory -- 0.0015 held at the observed average, $75 -- was invisible to
    rails 4/5/6. The venue sold us that base; the exposure figure must see it."""
    config = _config(max_per_order_usd=Decimal("500"), max_per_asset_pct=Decimal("0.1"))
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.0025"),  # ordered 125
        filled_qty=Decimal("0.0015"),  # actually held 75 at the observed average
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("50"))  # 75 + 50 = 125 > 100 per-asset limit

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"per_asset_concentration_cap"}


def test_the_exposure_rails_do_not_count_the_unfilled_remainder(repo):
    """Same seed shape, other direction: on the ORDERED size (125) the partial plus this
    50-notional intent would trip the 100 cap; on the observed fill it is 50 held + 50 new
    = 100 -- exactly at, not over, the cap, so a truthful figure lets the intent through."""
    config = _config(max_per_order_usd=Decimal("500"), max_per_asset_pct=Decimal("0.1"))
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.0025"),  # ordered 125 -- would veto if counted
        filled_qty=Decimal("0.001"),  # actually held 50
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("50"))  # 50 + 50 = 100 <= 100

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_a_partially_filled_sell_releases_only_its_observed_fill(repo):
    """Both sides count at observed economics. A partially-executed exit bracket really sold
    its `filled_quantity`, so the exposure genuinely fell by that much -- but by no more:
    releasing the ORDERED size would hand back cap the venue has not returned (the remainder
    is still resting and can still sell).

    Held 250, partial SELL observed 50 -> exposure 200; +50 intent = 250, exactly at the
    250 cap -> passes. Pre-#446 the partial SELL was invisible (exposure 250, +50 = 300 ->
    vetoed); releasing the ordered 250 instead would leave exposure 0 and pass far too
    easily -- this seed sits between those two wrong answers."""
    config = _config(max_per_order_usd=Decimal("500"), max_per_asset_pct=Decimal("0.25"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("0.005"),  # 250 held, a prior day (keeps rail 3 out of the picture)
        price=Decimal("50000"),
        created_at=NOW_TS - 1_000_000,
    )
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.005"),  # the bracket ordered the whole position
        filled_qty=Decimal("0.001"),  # ...but only 50-worth has sold so far
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
        side=Side.SELL,
    )
    intent = _intent(notional=Decimal("50"))  # 200 + 50 = 250 <= 250 per-asset limit

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_a_partially_filled_sell_still_vetoes_where_ordered_release_would_pass(repo):
    """The veto side of the observed-fill release: same seeds with a tighter cap, where
    counting the observed economics refuses (200 held + 50 intent = 250 > 220) while the
    ordered-release wrong turn (0 + 50 = 50 <= 220) would wave the order through. Pinning
    both directions is what makes "releases ONLY its observed fill" a property of the
    code rather than of the docstring."""
    config = _config(max_per_order_usd=Decimal("500"), max_per_asset_pct=Decimal("0.22"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("0.005"),  # 250 held, a prior day (keeps rail 3 out of the picture)
        price=Decimal("50000"),
        created_at=NOW_TS - 1_000_000,
    )
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.005"),  # the bracket ordered the whole position
        filled_qty=Decimal("0.001"),  # ...but only 50-worth has sold so far
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
        side=Side.SELL,
    )
    intent = _intent(notional=Decimal("50"))  # 200 + 50 = 250 > 220 per-asset limit

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is False
    assert any("per_asset_concentration_cap" in v for v in result.violations)


# -- rail 7: min-move / anti-scalping -------------------------------


def test_rail7_min_move_anti_scalping_rejects_tight_stop(repo):
    intent = _intent(entry=Decimal("50000"), stop=Decimal("49990"))  # 0.02% move

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"min_move_anti_scalping"}


def test_rail7_min_move_anti_scalping_skipped_when_no_stop(repo):
    intent = _intent(stop=None)

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 8: no averaging into losers --------------------------------------------------------------


def test_rail8_no_averaging_into_losers_rejects_add_to_underwater_position(repo):
    config = _config(max_exposure_usd=Decimal("1000000"), max_per_asset_pct=Decimal("1"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("50000"),  # existing average cost basis
        created_at=NOW_TS - 1_000_000,
    )
    # current price 40000 is below the 50000 average cost -- adding here is martingale
    intent = _intent(entry=Decimal("40000"), stop=Decimal("39000"), notional=Decimal("50"))

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"no_averaging_into_losers"}


def test_rail8_dca_exempt_from_averaging_into_losers(repo):
    config = _config(max_exposure_usd=Decimal("1000000"), max_per_asset_pct=Decimal("1"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("50000"),
        created_at=NOW_TS - 1_000_000,
    )
    intent = _intent(
        entry=Decimal("40000"),
        stop=None,
        notional=Decimal("50"),
        is_dca=True,
        rule_kind="dca",
    )

    result = check(intent, repo, config, NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail8_counts_a_partially_filled_entry_in_the_basis(repo):
    """A partially-filled BUY has really bought `filled_quantity` at the observed average.
    Excluding the row leaves the basis at the fully-filled tranche alone and lets a new entry
    slip UNDER the true cost unnoticed -- the wrong-basis decision #446 names.

    Basis on the FILLED quantities: (0.006*50000 + 0.002*50800) / 0.008 = 50200.
    Excluding the partial (the old query, `status="filled"` only) gives 50000, so an entry
    at 50100 discriminated nothing; here it must VETO."""
    config = _config(max_exposure_usd=Decimal("1000000"), max_per_asset_pct=Decimal("1"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("0.006"),
        price=Decimal("50000"),
        created_at=NOW_TS - 2_000_000,
    )
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.01"),
        filled_qty=Decimal("0.002"),
        price=Decimal("50800"),
        limit_price=Decimal("51000"),
        created_at=NOW_TS - 1_000_000,
    )

    result = check(_intent(entry=Decimal("50100"), stop=Decimal("49000")), repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"no_averaging_into_losers"}


def test_rail8_uses_the_FILLED_size_not_the_ordered_size_of_a_partial(repo):
    """Same history, the other direction: the unfilled remainder was never bought, so it must
    not weight the basis. On the ORDERED sizes the basis would be
    (0.006*50000 + 0.01*50800) / 0.016 = 50500, vetoing this 50300 entry; on the filled ones
    it is 50200 and the entry -- ABOVE the true basis -- is not averaging into a loser."""
    config = _config(max_exposure_usd=Decimal("1000000"), max_per_asset_pct=Decimal("1"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("0.006"),
        price=Decimal("50000"),
        created_at=NOW_TS - 2_000_000,
    )
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.01"),
        filled_qty=Decimal("0.002"),
        price=Decimal("50800"),
        limit_price=Decimal("51000"),
        created_at=NOW_TS - 1_000_000,
    )

    result = check(_intent(entry=Decimal("50300"), stop=Decimal("49000")), repo, config, NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 9: no stop-loss widening -----------------------------------------------------------------


def test_rail9_no_stop_widening_rejects_wider_stop_than_prior(repo):
    repo.set_state("open_stop:BTC-USD", Decimal("49500"))
    intent = _intent(stop=Decimal("49000"))  # lower than the recorded 49500 -- widening

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"no_stop_widening"}


def test_rail9_no_stop_widening_allows_tightening_stop(repo):
    repo.set_state("open_stop:BTC-USD", Decimal("49000"))
    intent = _intent(stop=Decimal("49500"))  # ratchets toward profit -- allowed

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 10: sell-only-on-rule -------------------------------------------------------------------


def test_rail10_sell_only_on_rule_rejects_sell_without_rule_kind(repo):
    intent = _intent(side=Side.SELL, stop=None, rule_kind="")

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"sell_only_on_rule"}


def test_rail10_sell_only_on_rule_allows_sell_with_rule_kind(repo):
    intent = _intent(side=Side.SELL, stop=None, rule_kind="target_harvest")

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 11: account-drawdown circuit breaker -----------------------------------------------------


def test_rail11_account_drawdown_breaker_total_rejects_new_entries(repo):
    repo.set_state("drawdown_total_pct", Decimal("0.25"))  # >= 0.20 max_total_dd_pct

    result = check(_intent(), repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"account_dd_breaker_total"}


def test_rail11_account_drawdown_breaker_weekly_rejects_new_entries(repo):
    repo.set_state("drawdown_weekly_pct", Decimal("0.10"))  # >= 0.08 max_weekly_dd_pct

    result = check(_intent(), repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"account_dd_breaker_weekly"}


def test_rail11_dca_exempt_from_drawdown_breaker(repo):
    repo.set_state("drawdown_total_pct", Decimal("0.9"))
    repo.set_state("drawdown_weekly_pct", Decimal("0.9"))
    intent = _intent(is_dca=True, rule_kind="dca", stop=None)

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- P4 Task 8: Rail 11 enforced in PAPER (offline=True) -- the headline acceptance test ---------


def test_paper_drawdown_halt_vetoes_buys(repo):
    """A paper account drawn down past `max_total_dd_pct` gets BUYs vetoed by Rail 11.

    Same shape as `test_rail11_account_drawdown_breaker_total_rejects_new_entries` above, but
    explicit about the two things that distinguish a PAPER check from a live one: `offline=True`
    (paper never has a live broker balance to read) and `equity_state_mode="paper"` (the stamp
    Task 5/6 write so the shared HWM/drawdown keys are known to belong to the synthetic account)
    -- proving Rail 11 still fires on that path, not just on the live one.
    """
    repo.set_state("equity_state_mode", "paper")
    repo.set_state("drawdown_total_pct", Decimal("0.25"))  # 25% > 20% ceiling
    repo.set_state("kill_switch", False)
    repo.set_state("last_feed_ts", NOW_TS)
    intent = _intent()

    verdict = check(intent, repo, _config(), NOW_TS, offline=True)

    assert not verdict.ok
    assert any("account_dd_breaker_total" in v for v in verdict.violations)


def test_paper_weekly_drawdown_halt_vetoes_buys(repo):
    """The weekly twin of the test above: `drawdown_weekly_pct` past `max_weekly_dd_pct` vetoes
    a paper BUY too, not just the total-drawdown scalar."""
    repo.set_state("equity_state_mode", "paper")
    repo.set_state("drawdown_weekly_pct", Decimal("0.10"))  # 10% > 8% ceiling
    repo.set_state("kill_switch", False)
    repo.set_state("last_feed_ts", NOW_TS)
    intent = _intent()

    verdict = check(intent, repo, _config(), NOW_TS, offline=True)

    assert not verdict.ok
    assert any("account_dd_breaker_weekly" in v for v in verdict.violations)


# -- rail 12: stale-data / feed-health + kill-switch -----------------------------------------------


def test_rail12_kill_switch_halts_all_orders_including_dca(repo):
    repo.set_state("kill_switch", True)
    rule_intent = _intent()
    dca_intent = _intent(is_dca=True, rule_kind="dca", stop=None)

    for intent in (rule_intent, dca_intent):
        result = check(intent, repo, _config(), NOW_TS)
        assert result.ok is False
        assert _keys(result) == {"kill_switch"}


def test_rail12_stale_data_rejects_stale_feed(repo):
    repo.set_state("last_feed_ts", NOW_TS - 10_000)  # threshold is 900 * 3 = 2700s

    result = check(_intent(), repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"stale_data"}


def test_rail12_missing_feed_timestamp_treated_as_stale(repo):
    conn = connect(":memory:")
    migrate(conn)
    fresh_repo = Repository(conn)
    fresh_repo.set_state("kill_switch", False)
    # last_feed_ts intentionally never recorded
    # attested so only rail 12 (not rail 14's unattested-fallback) trips
    _attest(fresh_repo, free_volume_usd=_LARGE_ALLOWANCE)
    # confirmed so only rail 12 (not rail 20's missing-record fallback) trips
    attest_trade_scope(fresh_repo, now_ts=NOW_TS)
    attest_cash_posture(fresh_repo, now_ts=NOW_TS)

    result = check(_intent(), fresh_repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"stale_data"}


# -- rail 13: USDC-funding (never draw from bank/ACH) ----------------------------------------------


def test_rail13_usdc_funding_passes_when_balance_covers_notional(repo):
    intent = _intent(available_quote=Decimal("100"), notional=Decimal("50"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail13_usdc_funding_rejects_when_balance_is_short_of_notional(repo):
    intent = _intent(available_quote=Decimal("30"), notional=Decimal("50"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"usdc_funding"}
    assert any("20" in v for v in result.violations)  # shortfall = 50 - 30


def test_rail13_usdc_funding_rejects_zero_balance(repo):
    intent = _intent(available_quote=Decimal("0"), notional=Decimal("50"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"usdc_funding"}


def test_rail13_usdc_funding_fails_closed_when_balance_is_unknown(repo):
    """`available_quote=None` -- broker error or missing quote account -- vetoes the BUY. Silence
    is not consent to draw funds, same fail-closed posture as rail 12's kill-switch."""
    intent = _intent(available_quote=None, notional=Decimal("50"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"usdc_funding"}


def test_rail13_usdc_funding_exempts_sell_even_with_no_balance(repo):
    intent = _intent(side=Side.SELL, stop=None, rule_kind="target_harvest", available_quote=None)

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


# -- rail 14: monthly subscription-allowance -------------------------------------------------------


def _roomy_config() -> Config:
    """A config with every other cap raised out of the way, so only rail 14 can trip."""
    return _config(
        max_per_order_usd=Decimal("100000"),
        max_per_day_usd=Decimal("100000"),
        max_exposure_usd=Decimal("100000000"),
        max_per_asset_pct=Decimal("1"),
    )


def test_rail14_monthly_allowance_passes_under_cap(repo):
    _attest(repo, free_volume_usd=Decimal("500"))
    intent = _intent(notional=Decimal("100"))

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail14_monthly_allowance_rejects_over_cap(repo):
    _attest(repo, free_volume_usd=Decimal("500"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("4.5"),
        price=Decimal("100"),  # notional 450, already spent this month
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("100"))  # 450 + 100 = 550 > 500

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"monthly_subscription_allowance"}


def test_rail14_monthly_allowance_ignores_spend_from_a_prior_month(repo):
    _attest(repo, free_volume_usd=Decimal("500"))
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("10"),
        price=Decimal("100"),  # notional 1000, but in October -- a prior calendar month
        created_at=NOW_TS - 20 * 86400,
    )
    intent = _intent(notional=Decimal("100"))

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail14_counts_a_partially_filled_buy_at_what_was_actually_spent(repo):
    """The month-to-date figure is a SPEND figure, so the partial counts what left the
    account (#446): `filled_quantity × average`, here 200 of a 300-ordered BUY. Invisible
    (the old status set), the month looked 200 under-spent and this intent cleared a cap it
    should not have."""
    _attest(repo, free_volume_usd=Decimal("240"))
    _seed_partial_buy(
        repo,
        ordered_qty=Decimal("0.006"),  # ordered 300
        filled_qty=Decimal("0.004"),  # actually spent 200
        price=Decimal("50000"),
        limit_price=Decimal("50000"),
        created_at=NOW_TS - 50,
    )
    intent = _intent(notional=Decimal("50"))  # 200 + 50 = 250 > 240 allowance

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"monthly_subscription_allowance"}


def test_rail14_updated_subscription_is_read_live_at_the_next_check(repo):
    """The allowance is read fresh from `repo.get_broker_subscription()` on every call -- no
    snapshot, no restart, no config edit needed for a re-attestation to take effect."""
    _attest(repo, free_volume_usd=Decimal("500"))
    intent = _intent(notional=Decimal("150"))
    config = _roomy_config()

    before = check(intent, repo, config, NOW_TS)
    assert before.ok is True

    _attest(repo, free_volume_usd=Decimal("100"))
    after_lowered = check(intent, repo, config, NOW_TS)
    assert after_lowered.ok is False
    assert _keys(after_lowered) == {"monthly_subscription_allowance"}

    _attest(repo, free_volume_usd=Decimal("1000"))
    after_raised = check(intent, repo, config, NOW_TS)
    assert after_raised.ok is True


def test_rail14_even_daily_pacing_vetoes_a_burst_within_the_monthly_cap(repo):
    # NOW_TS (2023-11-14, a Tuesday) is business day 10 of 22 in November -> paced cap =
    # 220 / 22 * 10 = 100, tighter than the 220 flat monthly cap.
    _attest(repo, free_volume_usd=Decimal("220"), pacing="even_daily")
    intent = _intent(notional=Decimal("150"))  # under the 220 monthly cap, over the paced 100

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"monthly_subscription_allowance"}


def test_rail14_even_daily_pacing_allows_spend_within_the_paced_cap(repo):
    _attest(repo, free_volume_usd=Decimal("220"), pacing="even_daily")
    intent = _intent(notional=Decimal("100"))  # exactly at the paced cap (220/22*10 = 100)

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail14_opportunistic_pacing_ignores_the_business_day_pace(repo):
    # Same numbers as the pacing-burst test above, but pacing="opportunistic" -- only the flat
    # monthly cap applies, so the same burst that trips even_daily passes here.
    _attest(repo, free_volume_usd=Decimal("220"), pacing="opportunistic")
    intent = _intent(notional=Decimal("150"))

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail14_dca_is_bound_by_the_monthly_allowance(repo):
    """Unlike rails 8/11, DCA is NOT exempt from the subscription allowance -- DCA orders are
    exactly the recurring "subscription" spend the rail exists to cap."""
    _attest(repo, free_volume_usd=Decimal("500"))
    intent = _intent(notional=Decimal("600"), is_dca=True, rule_kind="dca", stop=None)  # 600 > 500

    result = check(intent, repo, _roomy_config(), NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"monthly_subscription_allowance"}


# -- rail 14: derives its cap from the attested subscription record --------------------------------


def _attest(
    repo: Repository,
    *,
    free_volume_usd: Decimal | None,
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
    pacing: str = "opportunistic",
    attested_at: int = NOW_TS,
    attest_due_ts: int | None = None,
) -> None:
    """Attest a coinbase subscription -- the setup every rail-14 test now needs."""
    attest_subscription(
        repo,
        now_ts=attested_at,
        free_volume_usd=free_volume_usd,
        status=status,
        pacing=pacing,
        attest_due_ts=attest_due_ts,
    )


def _unattested_repo() -> Repository:
    """A compliant repo with NO subscription -- a fresh install, before any attestation."""
    conn = connect(":memory:")
    migrate(conn)
    r = Repository(conn)
    r.set_state("kill_switch", False)
    r.set_state("last_feed_ts", NOW_TS)
    # This helper is about rail 14 (no subscription), not rail 20 -- seed a CONFIRMED trade
    # scope so these tests aren't incidentally vetoed by the rail this module isn't testing.
    attest_trade_scope(r, now_ts=NOW_TS)
    # Rail 22 (#691) is not what any caller of this helper is testing.
    attest_cash_posture(r, now_ts=NOW_TS)
    return r


def test_rail14_refuses_a_buy_when_nothing_has_been_attested() -> None:
    """keel ships inert: no record means no live BUY."""
    result = guards.check(_intent(), _unattested_repo(), _roomy_config(), NOW_TS)
    assert not result.ok
    assert "subscription_unattested" in _keys(result)


def test_rail14_inert_message_tells_the_user_to_attest() -> None:
    """A bare "0 exceeds cap 0" is arithmetically true and practically useless."""
    result = guards.check(_intent(), _unattested_repo(), _roomy_config(), NOW_TS)
    violation = next(v for v in result.violations if v.startswith("subscription_unattested"))
    assert "attest" in violation
    assert "coinbase" in violation


def test_rail14_allows_a_buy_inside_an_attested_allowance(repo: Repository) -> None:
    _attest(repo, free_volume_usd=Decimal("10000"))
    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    assert result.ok


def test_rail14_still_caps_at_the_attested_allowance(repo: Repository) -> None:
    _attest(repo, free_volume_usd=Decimal("40"))
    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    assert "monthly_subscription_allowance" in _keys(result)


def test_rail14_passes_unconditionally_for_an_unlimited_tier(repo: Repository) -> None:
    """Premium has no cap, and pacing a cap that does not exist is meaningless."""
    _attest(repo, free_volume_usd=None, pacing="even_daily")
    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    assert "monthly_subscription_allowance" not in _keys(result)
    assert "subscription_unattested" not in _keys(result)


@pytest.mark.parametrize("status", [SubscriptionStatus.SUSPECT, SubscriptionStatus.LAPSED])
@pytest.mark.parametrize(
    "free_volume_usd",
    [Decimal("10000"), None],
    ids=["finite_allowance", "unlimited_allowance"],
)
def test_rail14_fails_closed_on_a_degraded_subscription(
    repo: Repository, status: SubscriptionStatus, free_volume_usd: Decimal | None
) -> None:
    """The `None` case is the one that would be an actual real-money hole.

    `free_volume_usd is None` means unlimited, and rail 14 skips the cap entirely when the
    allowance is `None` -- so a degraded record whose stored allowance is unlimited must NOT
    reach that branch. The policy closes it in `BrokerSubscription.allowance_usd`, but until
    now that was only pinned upstream in `tests/test_subscription_record.py`; nothing pinned
    the composition at the rail, which is where the spending actually happens.
    """
    _attest(repo, free_volume_usd=free_volume_usd, status=status)
    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    assert "subscription_unattested" in _keys(result)


def test_rail14_fails_closed_on_an_overdue_attestation(repo: Repository) -> None:
    _attest(
        repo,
        free_volume_usd=Decimal("10000"),
        attested_at=NOW_TS - 40_000_000,
        attest_due_ts=NOW_TS - 1,
    )
    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    violation = next(v for v in result.violations if v.startswith("subscription_unattested"))
    assert "overdue" in violation


def test_rail14_reports_lapsed_over_overdue_when_a_record_is_both(repo: Repository) -> None:
    """LAPSED is a definite statement the subscription ended; overdue is merely an unrefreshed
    assertion -- when a record is both, the message must name the more serious one."""
    _attest(
        repo,
        free_volume_usd=Decimal("10000"),
        status=SubscriptionStatus.LAPSED,
        attested_at=NOW_TS - 40_000_000,
        attest_due_ts=NOW_TS - 1,
    )
    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    violation = next(v for v in result.violations if v.startswith("subscription_unattested"))
    assert "lapsed" in violation


def test_rail14_honours_a_raised_unsubscribed_allowance() -> None:
    """A user content to pay fees may raise it -- deliberately, not by accident."""
    config = _config(
        max_per_order_usd=Decimal("10000"),
        max_per_day_usd=Decimal("10000"),
        max_exposure_usd=Decimal("100000"),
        unsubscribed_allowance_usd=Decimal("200"),
    )
    result = guards.check(_intent(notional=Decimal("50")), _unattested_repo(), config, NOW_TS)
    assert "subscription_unattested" not in _keys(result)


def test_rail14_raised_unsubscribed_allowance_still_binds() -> None:
    """The raised allowance is a ceiling, not an escape hatch -- it must still veto once
    exceeded. Otherwise a refactor that made the unattested branch skip the cap comparison
    entirely would pass every existing test."""
    config = _config(
        max_per_order_usd=Decimal("10000"),
        max_per_day_usd=Decimal("10000"),
        max_exposure_usd=Decimal("100000"),
        unsubscribed_allowance_usd=Decimal("200"),
    )
    result = guards.check(_intent(notional=Decimal("250")), _unattested_repo(), config, NOW_TS)
    assert "subscription_unattested" in _keys(result)


def test_rail14_unattested_uses_configured_pacing_not_a_hardcoded_default() -> None:
    """No record means no record-level pacing to read -- the configured pacing is the best
    available statement of intent, so a raised unsubscribed_allowance_usd is still paced when
    the user configured pacing="even_daily", not silently given a flat, unpaced cap."""
    config = _config(
        max_per_order_usd=Decimal("10000"),
        max_per_day_usd=Decimal("10000"),
        max_exposure_usd=Decimal("100000"),
        unsubscribed_allowance_usd=Decimal("220"),
        pacing="even_daily",
    )
    # Same numbers as the attested even_daily pacing test: NOW_TS is business day 10 of 22 in
    # November -> paced cap = 220 / 22 * 10 = 100. 150 is inside the flat 220 cap but outside it.
    result = guards.check(_intent(notional=Decimal("150")), _unattested_repo(), config, NOW_TS)
    assert not result.ok
    violation = next(v for v in result.violations if v.startswith("subscription_unattested"))
    assert "even_daily pacing" in violation


def test_rail14_unattested_opportunistic_pacing_ignores_the_business_day_pace() -> None:
    """Negative control for the test above, mirroring the attested pair at
    `test_rail14_opportunistic_pacing_ignores_the_business_day_pace`.

    Same repo, same allowance, same notional -- only `pacing` differs. Without this, nothing
    pins that the veto above comes from the *pacing* rather than from the flat 220 cap or from
    being unattested at all, and the pair would still pass if the unattested branch ignored
    pacing entirely."""
    config = _config(
        max_per_order_usd=Decimal("10000"),
        max_per_day_usd=Decimal("10000"),
        max_exposure_usd=Decimal("100000"),
        unsubscribed_allowance_usd=Decimal("220"),
        pacing="opportunistic",
    )
    result = guards.check(_intent(notional=Decimal("150")), _unattested_repo(), config, NOW_TS)
    assert result.ok is True
    assert result.violations == []


# -- rail 14: keyed on the DEPLOYMENT'S bound venue, not the hardcoded default (#386 review) -----


def test_rail14_reads_the_bound_venues_record_not_the_default_constants() -> None:
    """On an alpaca deployment (`broker: {name: alpaca}` in config.yaml) the attested record
    is alpaca-keyed; a rail that kept reading the coinbase slot would gate every BUY on a
    record nothing writes -- out of the box that is a $0 allowance and a full veto, on the
    wrong venue, forever. The venue arrives through the SAME binding `_load_cfg` makes for
    telemetry (`bind_venue(config.broker.name)`), so rail 14 and the stamped events can never
    disagree about which venue this process is trading."""
    repo = _unattested_repo()
    # Alpaca is attested and roomy; coinbase (the rail's historical key) is NOT.
    attest_subscription(repo, now_ts=NOW_TS, free_volume_usd=_LARGE_ALLOWANCE, venue="alpaca")
    # `_unattested_repo()` only seeds coinbase's trade scope (rail 20 is not what this test is
    # about) -- attest alpaca's too, or rail 20 vetoes the bound venue for an unrelated reason.
    attest_trade_scope(repo, now_ts=NOW_TS, venue="alpaca")
    attest_cash_posture(repo, now_ts=NOW_TS, venue="alpaca")
    token = bind_venue("alpaca")
    try:
        result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    finally:
        unbind_venue(token)

    assert result.ok, f"rail 14 read a venue other than the bound one: {result.violations}"


def test_rail14_unattested_veto_names_the_bound_venue_in_its_advice() -> None:
    """The veto's advice is actionable only if it names the venue the operator must attest:
    on an unattested alpaca deployment, telling them to `attest --venue coinbase` writes a
    row nothing reads and leaves every BUY vetoed -- the operator follows the instruction and
    nothing changes."""
    repo = _unattested_repo()
    token = bind_venue("alpaca")
    try:
        result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)
    finally:
        unbind_venue(token)

    violation = next(v for v in result.violations if v.startswith("subscription_unattested"))
    assert "alpaca" in violation
    assert "--venue alpaca" in violation
    assert "coinbase" not in violation


def test_rail14_with_no_venue_bound_still_reads_coinbase() -> None:
    """The compatibility pin: nothing bound (every in-process caller, every pre-existing
    test) keeps coinbase as the answer -- even when some OTHER venue's record exists in the
    repo. A rail that keyed on any attested record it could find would spend an alpaca
    allowance on a coinbase deployment."""
    repo = _unattested_repo()
    attest_subscription(repo, now_ts=NOW_TS, free_volume_usd=_LARGE_ALLOWANCE, venue="alpaca")

    result = guards.check(_intent(notional=Decimal("50")), repo, _roomy_config(), NOW_TS)

    assert "subscription_unattested" in _keys(result)


def test_rail14_reads_pacing_from_the_record_not_config(repo: Repository) -> None:
    """even_daily paces the attested allowance across elapsed business days."""
    _attest(repo, free_volume_usd=Decimal("10000"), pacing="even_daily")
    result = guards.check(_intent(notional=Decimal("9000")), repo, _roomy_config(), NOW_TS)
    violation = next(v for v in result.violations if v.startswith("monthly_subscription_allowance"))
    assert "even_daily pacing" in violation


def test_rail14_does_not_gate_sells() -> None:
    """SELL produces quote currency; the rail exists to cap spend, so it must not fire."""
    result = guards.check(_intent(side=Side.SELL), _unattested_repo(), _roomy_config(), NOW_TS)
    assert "subscription_unattested" not in _keys(result)
    assert "monthly_subscription_allowance" not in _keys(result)


# -- collects every violation, never short-circuits ------------------------------------------------


def test_check_collects_multiple_violations_without_short_circuiting(repo):
    repo.set_state("kill_switch", True)
    intent = _intent(product_id="DOGE-USD", notional=Decimal("150"))

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    keys = _keys(result)
    assert {"halal_allowlist", "per_order_cap", "kill_switch"} <= keys
    assert len(result.violations) == 3


# -- rail 16: consecutive-loss circuit breaker -------------------------------------------------


def test_rail16_vetoes_a_buy_while_the_streak_halt_is_active(repo: Repository) -> None:
    repo.set_state("streak_halt_until", NOW_TS + 3600)
    config = _config(max_consecutive_losses=3)

    result = check(_intent(), repo, config, NOW_TS)

    assert result.ok is False
    assert _keys(result) == {"consecutive_loss_breaker"}


def test_rail16_does_not_veto_once_the_halt_has_expired(repo: Repository) -> None:
    """The negative control: same repo, same config, halt one second in the past."""
    repo.set_state("streak_halt_until", NOW_TS - 1)
    config = _config(max_consecutive_losses=3)

    result = check(_intent(), repo, config, NOW_TS)

    assert result.ok is True
    assert result.violations == []


def test_rail16_boundary_halt_expires_exactly_at_now(repo: Repository) -> None:
    """`now_ts < halt_until` -- due-at is the moment it expires, matching rail 14's convention."""
    repo.set_state("streak_halt_until", NOW_TS)
    result = check(_intent(), repo, _config(max_consecutive_losses=3), NOW_TS)
    assert result.ok is True


def test_rail16_never_vetoes_a_sell(repo: Repository) -> None:
    """A breaker that blocked EXITS would trap capital in a losing position, inverting its
    own purpose. Entries only."""
    repo.set_state("streak_halt_until", NOW_TS + 3600)
    result = check(_intent(side=Side.SELL), repo, _config(max_consecutive_losses=3), NOW_TS)
    assert "consecutive_loss_breaker" not in _keys(result)


def test_rail16_never_vetoes_dca(repo: Repository) -> None:
    repo.set_state("streak_halt_until", NOW_TS + 3600)
    result = check(_intent(is_dca=True), repo, _config(max_consecutive_losses=3), NOW_TS)
    assert "consecutive_loss_breaker" not in _keys(result)


def test_rail16_is_inert_when_no_halt_was_ever_set(repo: Repository) -> None:
    """The shipped default: nothing set, nothing vetoed."""
    result = check(_intent(), repo, _config(), NOW_TS)
    assert "consecutive_loss_breaker" not in _keys(result)


def test_rail16_violation_message_names_the_cause_and_the_override(repo: Repository) -> None:
    """A bare veto is arithmetically true and operationally useless (the rail-14 lesson)."""
    repo.set_state("streak_halt_until", NOW_TS + 3600)
    result = check(_intent(), repo, _config(max_consecutive_losses=3), NOW_TS)
    violation = next(v for v in result.violations if v.startswith("consecutive_loss_breaker"))
    assert "consecutive" in violation
    assert "Exits" in violation
    assert "resume-entries" in violation


# -- rail 17: withdrawal capability (§65.4 qabd) --------------------------------


def test_rail17_vetoes_a_buy_when_withdrawals_are_suspended(repo: Repository) -> None:
    result = check(_intent(withdrawals_enabled=False), repo, _config(), NOW_TS)
    assert "withdrawal_capability" in _keys(result)


def test_rail17_fails_CLOSED_on_unknown(repo: Repository) -> None:
    """Silence is not evidence of possession -- same posture as rails 12/13."""
    result = check(_intent(withdrawals_enabled=None), repo, _config(), NOW_TS)
    assert "withdrawal_capability" in _keys(result)


def test_rail17_messages_carry_the_venue_detail_and_no_attestation_advice(
    repo: Repository,
) -> None:
    """The remedy is no longer "attest": the verdict comes from the venue, and says why."""
    for state, word in ((None, "UNKNOWN"), (False, "SUSPENDED")):
        intent = _intent(withdrawals_enabled=state, withdrawals_detail="USD wallet says no")
        result = check(intent, repo, _config(), NOW_TS)
        (msg,) = [v for v in result.violations if v.startswith("withdrawal_capability")]
        assert word in msg
        assert "(USD wallet says no)" in msg
        assert "DCA-exempt" not in msg
        assert "attest" not in msg


def test_rail17_unknown_promises_a_retry_only_to_a_dca_buy(repo: Repository) -> None:
    """F5: catch-up is DCA-only. A DCA buy refused on an unreadable venue is retried within its
    window; any other BUY is not, so its message must not say it is."""
    for is_dca, promised in ((True, True), (False, False)):
        intent = _intent(withdrawals_enabled=None, withdrawals_detail="venue down", is_dca=is_dca)
        result = check(intent, repo, _config(), NOW_TS)
        (msg,) = [v for v in result.violations if v.startswith("withdrawal_capability")]
        assert ("retried" in msg) is promised, msg


def test_rail17_passes_when_withdrawals_are_attested_enabled(repo: Repository) -> None:
    result = check(_intent(withdrawals_enabled=True), repo, _config(), NOW_TS)
    assert "withdrawal_capability" not in _keys(result)


def test_rail17_is_ENTRIES_ONLY_sells_are_never_blocked(repo: Repository) -> None:
    """Existing holdings are already ours; forcing a sale to 'fix' a freeze is strictly worse."""
    for state in (None, False):
        intent = _intent(side=Side.SELL, withdrawals_enabled=state)
        result = check(intent, repo, _config(), NOW_TS)
        assert "withdrawal_capability" not in _keys(result), state


# -- rail 18: settlement currency (instrument admission, every mode, both sides) ----------------
#
# These exist because of `docs/experiments/2026-08-05-coinbase-asset-class-feasibility.md` (R1),
# which established by execution that a SELL of `ADA-28AUG26-CDE` -- a Coinbase futures contract
# -- passed EVERY rail on the real live config. `_asset` reduces it to `ADA`, which is
# allowlisted, so rail 1 waves it through; the only rail that stopped the BUY (rail 13) is
# BUY-only and skipped in paper. Rail 18 is the class gate that was missing.

#: The futures contract from the study. `_asset` -> "ADA" (allowlisted), `quote_currency_of` ->
#: "CDE", which is a Coinbase venue suffix, not a settlement leg.
FUTURES_PRODUCT_ID = "ADA-28AUG26-CDE"
#: A Coinbase EQUITY product id: an opaque 64-char hash with no separator at all, so
#: `quote_currency_of` returns None and the rail must fail CLOSED rather than pass it.
EQUITY_PRODUCT_ID = "ac568fb9e6c5a67da94f065a49fb7b0c59b7b258cfdf0a3b1560849071c3b05e"

#: The live deployment's allowlist verbatim (`~/keel/config.live-sandbox.yaml`) -- the point of
#: the regression tests is that this allowlist does NOT stop the contract, and rail 18 does.
LIVE_ALLOWLIST = ("BTC", "ETH", "PAXG", "ADA", "XLM")


def test_rail18_a_SELL_of_a_futures_contract_on_an_allowlisted_asset_is_vetoed(
    repo: Repository,
) -> None:
    """The exact hole the feasibility study found: SELL `ADA-28AUG26-CDE`, live config, no veto.

    Rail 1 is not the defence here and never was -- assert that too, so a future reader cannot
    mistake this for a duplicate allowlist test.
    """
    intent = _intent(product_id=FUTURES_PRODUCT_ID, side=Side.SELL)
    result = check(intent, repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS)

    assert "settlement_currency" in _keys(result)
    assert "halal_allowlist" not in _keys(result), "rail 1 passes the contract -- that is the hole"
    assert result.ok is False


def test_rail18_a_futures_contract_is_vetoed_offline_too(repo: Repository) -> None:
    """Paper/offline is where the compensating rail (13) is skipped, so rail 18 must NOT be one
    of `LIVE_STATE_RAILS`: it needs no broker and no live account state."""
    intent = _intent(
        product_id=FUTURES_PRODUCT_ID,
        side=Side.SELL,
        available_quote=None,
        withdrawals_enabled=None,
    )
    result = check(intent, repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS, offline=True)

    assert "settlement_currency" in _keys(result)
    assert "settlement_currency" not in result.skipped_rails
    assert "settlement_currency" not in LIVE_STATE_RAILS


def test_rail18_a_futures_contract_is_vetoed_on_a_BUY(repo: Repository) -> None:
    result = check(
        _intent(product_id=FUTURES_PRODUCT_ID), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS
    )
    assert "settlement_currency" in _keys(result)


def test_rail18_an_equity_hash_product_id_fails_CLOSED(repo: Repository) -> None:
    """`quote_currency_of` returns None for a 64-hex equity id. Unknown is not permission."""
    for side in (Side.BUY, Side.SELL):
        for offline in (False, True):
            intent = _intent(product_id=EQUITY_PRODUCT_ID, side=side)
            result = check(intent, repo, _config(), NOW_TS, offline=offline)
            assert "settlement_currency" in _keys(result), (side, offline)


def test_rail18_never_raises_on_a_malformed_product_id(repo: Repository) -> None:
    """A veto, never an exception: the rail machinery also runs over historical filled orders
    (`_open_exposure_by_asset`), where one bad audit row must not crash the agent cycle."""
    for product_id in ("", "-", "BTC-", "-USD", "   ", "BTCUSD"):
        result = check(_intent(product_id=product_id), repo, _config(), NOW_TS)
        assert "settlement_currency" in _keys(result), product_id


def test_rail18_passes_ordinary_usd_and_usdc_spot(repo: Repository) -> None:
    for product_id in ("ADA-USD", "BTC-USDC"):
        result = check(
            _intent(product_id=product_id), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS
        )
        assert "settlement_currency" not in _keys(result), product_id


def test_rail18_passes_a_lowercase_settlement_leg(repo: Repository) -> None:
    """`quote_currency_of` uppercases, and the configured set is uppercased at parse, so the
    comparison is case-insensitive by construction rather than by luck."""
    result = check(_intent(product_id="BTC-usdc"), repo, _config(), NOW_TS)
    assert "settlement_currency" not in _keys(result)


def test_rail18_reads_the_allowed_set_from_config_not_a_hardcode(repo: Repository) -> None:
    """The configured set is the operator's escape hatch -- widening it admits `-EUR` spot, and
    narrowing it below the default takes `-USDC` away. Neither is hardcoded in guards."""
    config = _config(settlement_currencies=frozenset({"EUR"}))

    admitted = check(_intent(product_id="BTC-EUR"), repo, config, NOW_TS)
    rejected = check(_intent(product_id="BTC-USD"), repo, config, NOW_TS)

    assert "settlement_currency" not in _keys(admitted)
    assert "settlement_currency" in _keys(rejected)


def test_rail18_default_rejects_non_usd_usdc_spot(repo: Repository) -> None:
    """A DELIBERATE, accepted behaviour change: ~120 non-USD/USDC spot pairs Coinbase lists are
    now rejected by default. Nothing in the live deployment trades one."""
    for product_id in ("BTC-EUR", "ETH-GBP", "BTC-USDT"):
        result = check(_intent(product_id=product_id), repo, _config(), NOW_TS)
        assert "settlement_currency" in _keys(result), product_id


def test_rail18_violation_names_the_product_the_currency_and_the_allowed_set(
    repo: Repository,
) -> None:
    """An operator must be able to act on the message without reading this module."""
    result = check(
        _intent(product_id=FUTURES_PRODUCT_ID), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS
    )
    violation = next(v for v in result.violations if v.startswith("settlement_currency"))
    assert FUTURES_PRODUCT_ID in violation
    assert "CDE" in violation
    assert "USD" in violation and "USDC" in violation


# -- rail 19: spot instrument shape (instrument admission, every mode, both sides) --------------
#
# Rail 18 closed the CLASS hole the study found by execution. Its residual -- R2 in
# `docs/experiments/2026-08-05-coinbase-asset-class-feasibility.md` -- is that it checks the
# settlement LEG, not the instrument SHAPE. `quote_currency_of("BTC-PERP-USD")` returns `"USD"`,
# which is a configured settlement currency, and `_asset` returns the allowlisted `"BTC"`, so a
# derivative-shaped id with a legitimate final segment passes BOTH shipped defences. Rail 19 is
# the shape gate that was missing.

#: The residual, as one id: derivative-shaped, USD-settled, allowlisted base. Coinbase does not
#: list this product today -- that is the point. Rail 18 is a check on the settlement leg and
#: cannot see the middle segment, so a venue that ever listed one would find keel's rails open.
DERIVATIVE_SHAPED_USD_ID = "BTC-PERP-USD"


def test_rail19_a_usd_settled_derivative_shaped_id_is_vetoed(repo: Repository) -> None:
    """The R2 residual, stated as a test: SELL `BTC-PERP-USD` on the live allowlist.

    Both shipped defences pass it -- rail 1 because `_asset` reduces it to the allowlisted
    `BTC`, rail 18 because its settlement leg really is `USD`. Assert BOTH of those, so a future
    reader cannot mistake this for a duplicate of either, and only rail 19 stops it.
    """
    intent = _intent(product_id=DERIVATIVE_SHAPED_USD_ID, side=Side.SELL)
    result = check(intent, repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS)

    assert "spot_instrument" in _keys(result)
    assert "settlement_currency" not in _keys(result), (
        "rail 18 passes it -- its settlement leg is genuinely USD; that is the residual"
    )
    assert "halal_allowlist" not in _keys(result), "rail 1 passes it too -- `_asset` sees BTC"
    assert result.ok is False


def test_rail19_is_vetoed_offline_too_and_is_never_skipped(repo: Repository) -> None:
    """Like rail 18, this needs no broker and no live account state, so paper cannot skip it.
    A rehearsal that admitted a derivative would prove a track record live trading would veto."""
    intent = _intent(
        product_id=DERIVATIVE_SHAPED_USD_ID,
        side=Side.SELL,
        available_quote=None,
        withdrawals_enabled=None,
    )
    result = check(intent, repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS, offline=True)

    assert "spot_instrument" in _keys(result)
    assert "spot_instrument" not in result.skipped_rails
    assert "spot_instrument" not in LIVE_STATE_RAILS


def test_rail19_vetoes_both_sides_in_every_mode(repo: Repository) -> None:
    for side in (Side.BUY, Side.SELL):
        for offline in (False, True):
            result = check(
                _intent(product_id=DERIVATIVE_SHAPED_USD_ID, side=side),
                repo,
                _config(allowlist=LIVE_ALLOWLIST),
                NOW_TS,
                offline=offline,
            )
            assert "spot_instrument" in _keys(result), (side, offline)


def test_rail19_vetoes_DCA_too(repo: Repository) -> None:
    """DCA is exempt from rails 8 and 11, never from instrument admission (§12.6)."""
    result = check(
        _intent(product_id=DERIVATIVE_SHAPED_USD_ID, is_dca=True, rule_kind="dca"),
        repo,
        _config(allowlist=LIVE_ALLOWLIST),
        NOW_TS,
    )
    assert "spot_instrument" in _keys(result)


def test_rail19_vetoes_a_futures_contract_and_an_equity_hash(repo: Repository) -> None:
    """The two classes rail 18 already stops are stopped here too -- belt and braces, and the
    reason rail 19 can be read on its own without tracing what rail 18 happens to catch."""
    for product_id in (FUTURES_PRODUCT_ID, EQUITY_PRODUCT_ID):
        result = check(
            _intent(product_id=product_id), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS
        )
        assert "spot_instrument" in _keys(result), product_id


def test_rail19_never_raises_on_a_malformed_product_id(repo: Repository) -> None:
    """A veto, never an exception -- same contract as rail 18, for the same reason: the rail
    machinery also walks historical filled orders, where one bad row must not crash the cycle."""
    for product_id in ("", "-", "BTC-", "-USD", "BTC--USD", "btc-usd", "   ", "BTCUSD"):
        result = check(_intent(product_id=product_id), repo, _config(), NOW_TS)
        assert "spot_instrument" in _keys(result), product_id


def test_rail19_passes_every_live_deployment_product(repo: Repository) -> None:
    """The six rules in the live DB verbatim (five turtle + the BTC DCA rule). Rail 19 must be
    invisible to the deployment as it stands -- blast radius nil, exactly as rail 18's was."""
    for product_id in ("BTC-USD", "ETH-USD", "PAXG-USD", "ADA-USD", "XLM-USD"):
        result = check(
            _intent(product_id=product_id), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS
        )
        assert "spot_instrument" not in _keys(result), product_id

    dca = check(
        _intent(product_id="BTC-USD", is_dca=True, rule_kind="dca"),
        repo,
        _config(allowlist=LIVE_ALLOWLIST),
        NOW_TS,
    )
    assert "spot_instrument" not in _keys(dca)


def test_rail19_passes_a_well_formed_spot_pair_rail_18_rejects(repo: Repository) -> None:
    """Shape and settlement are separate questions and must stay separately reported: `BTC-EUR`
    is a perfectly well-formed spot pair, vetoed only by the settlement set."""
    result = check(_intent(product_id="BTC-EUR"), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS)

    assert "spot_instrument" not in _keys(result)
    assert "settlement_currency" in _keys(result)


def test_rail19_does_NOT_close_the_two_segment_derivative_case_rail_18_does(
    repo: Repository,
) -> None:
    """The residual this rail leaves open, pinned so the comment above cannot quietly rot.

    `BTC-PERP` is Coinbase International's real perpetual-futures format, and it PASSES rail
    19's grammar: `PERP` is a legal quote leg by shape, and the grammar cannot know which
    four-letter tokens are currencies without a currency table it deliberately does not carry.
    Rail 18 is what stops it. So for a two-segment derivative id, spot-only is still a property
    of `settlement_currencies` -- and an operator who widened that list to a token their venue
    also uses as an instrument suffix would reopen the hole. Rail 19 makes spot-only structural
    for THREE-or-more-segment ids; that is the honest claim.
    """
    assert parse_spot_product_id("BTC-PERP") == ("BTC", "PERP"), "the grammar admits it"

    result = check(_intent(product_id="BTC-PERP"), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS)

    assert "spot_instrument" not in _keys(result), "rail 19 passes it -- that is the residual"
    assert "settlement_currency" in _keys(result), "rail 18 is the only thing stopping it"
    assert result.ok is False


def test_rail19_violation_names_the_product_and_says_what_shape_is_required(
    repo: Repository,
) -> None:
    """An operator must be able to act on the message without reading this module."""
    result = check(
        _intent(product_id=DERIVATIVE_SHAPED_USD_ID),
        repo,
        _config(allowlist=LIVE_ALLOWLIST),
        NOW_TS,
    )
    violation = next(v for v in result.violations if v.startswith("spot_instrument"))
    assert DERIVATIVE_SHAPED_USD_ID in violation
    assert "BASE-QUOTE" in violation


# -- rail 20: trade scope (#233) -----------------------------------------------------------------
#
# A credential that reads fine is not evidence it can trade: `ROBINHOOD_API_KEY` was
# well-formed, every read succeeded, and the first live order still 403'd with "You do not have
# permission to perform this action." The policy that decides whether that matters lives on the
# record itself (`VenueTradeScope.may_place_live_entry`, `keel_core/trade_scope.py`); this rail's
# job is only to call it on the bound venue's record and fail closed when there is not one.


def _repo_no_trade_scope() -> Repository:
    """A compliant repo like `repo`, but with NO `venue_trade_scopes` row anywhere -- the
    pre-#233 state every existing deployment upgrades from, and the state rail 20 must fail
    closed on. Rail-20-specific tests build their own record with `attest_trade_scope` rather
    than use the shared `repo` fixture, which seeds a CONFIRMED coinbase record by default."""
    conn = connect(":memory:")
    migrate(conn)
    r = Repository(conn)
    r.set_state("kill_switch", False)
    r.set_state("last_feed_ts", NOW_TS)
    attest_subscription(r, now_ts=NOW_TS, free_volume_usd=_LARGE_ALLOWANCE)
    # Rail 22 (#691) is not what any caller of this helper is testing.
    attest_cash_posture(r, now_ts=NOW_TS)
    return r


def test_rail20_vetoes_a_buy_when_the_venue_has_never_attested_or_confirmed() -> None:
    """THE SAFETY-CRITICAL PIN. No record means nobody has ever attested or confirmed this
    venue's credential -- unknown is not evidence it can trade, same fail-closed posture as
    rails 12/13/17."""
    result = check(_intent(), _repo_no_trade_scope(), _config(), NOW_TS)

    assert result.ok is False
    assert "trade_scope" in _keys(result)


def test_rail20_does_NOT_veto_the_v13_backfilled_CONFIRMED_coinbase_record() -> None:
    """THE PRODUCTION-INCIDENT PIN. v14 backfills a CONFIRMED record for the running Coinbase
    deployment with no attestation in the loop at all (`attested_scope=None`) -- rail 20
    vetoing this on upgrade would be a self-inflicted incident on a venue that has been trading
    live the whole time."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(repo, now_ts=NOW_TS)  # CONFIRMED, attested_scope=None -- the backfill shape
    # Rail 22 (#691) is a separate precondition; this test is about rail 20 alone.
    attest_cash_posture(repo, now_ts=NOW_TS)

    result = check(_intent(), repo, _config(), NOW_TS)

    assert result.ok is True, (
        f"rail 20 vetoed the v13-backfilled CONFIRMED coinbase record: {result.violations}"
    )


def test_rail20_passes_when_attested_for_trading() -> None:
    repo = _repo_no_trade_scope()
    attest_trade_scope(repo, now_ts=NOW_TS, state=TradeScopeState.ATTESTED, attested_scope=TRADING)

    result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" not in _keys(result)


def test_rail20_vetoes_when_attested_read_only() -> None:
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.ATTESTED, attested_scope=READ_ONLY
    )

    result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" in _keys(result)
    violation = next(v for v in result.violations if v.startswith("trade_scope"))
    assert "read" in violation.lower()


def test_rail20_vetoes_when_refuted_and_names_the_venues_own_reason() -> None:
    """The refused case is a more useful operator message than a bare read-only veto: the
    venue itself refused, and `refuted_reason` carries its own words."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo,
        now_ts=NOW_TS,
        state=TradeScopeState.REFUTED,
        attested_scope=None,
        refuted_ts=NOW_TS - 1000,
        refuted_reason="insufficient permissions",
    )

    result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" in _keys(result)
    violation = next(v for v in result.violations if v.startswith("trade_scope"))
    assert "insufficient permissions" in violation
    assert "refus" in violation.lower()


def test_rail20_read_only_and_refuted_messages_are_distinguishable() -> None:
    """'never attested' and 'attested read-only/refuted' are different operator situations
    (rail 17's own distinction, `None` vs `False`) -- the two messages here must not read
    identically, or an operator cannot tell which state they are actually in."""
    never_attested = check(_intent(), _repo_no_trade_scope(), _config(), NOW_TS)
    never_attested_violation = next(
        v for v in never_attested.violations if v.startswith("trade_scope")
    )

    refused_repo = _repo_no_trade_scope()
    attest_trade_scope(
        refused_repo,
        now_ts=NOW_TS,
        state=TradeScopeState.REFUTED,
        attested_scope=None,
        refuted_ts=NOW_TS - 1000,
        refuted_reason="insufficient permissions",
    )
    refused = check(_intent(), refused_repo, _config(), NOW_TS)
    refused_violation = next(v for v in refused.violations if v.startswith("trade_scope"))

    assert never_attested_violation != refused_violation


def test_rail20_is_ENTRIES_ONLY_sells_are_never_blocked() -> None:
    """THE DOCTRINE PIN. Existing holdings are already ours; vetoing an EXIT over a fact about
    the credential would strand a position that wanted out -- rails 11/16/17's own reasoning."""
    no_record_repo = _repo_no_trade_scope()
    sell_intent = _intent(side=Side.SELL, stop=None, rule_kind="target_harvest")
    result = check(sell_intent, no_record_repo, _config(), NOW_TS)
    assert "trade_scope" not in _keys(result), "no record at all must still not veto a SELL"

    refused_repo = _repo_no_trade_scope()
    attest_trade_scope(
        refused_repo, now_ts=NOW_TS, state=TradeScopeState.REFUTED, attested_scope=None
    )
    result = check(sell_intent, refused_repo, _config(), NOW_TS)
    assert "trade_scope" not in _keys(result), "a refuted record must still not veto a SELL"


def test_rail20_is_skipped_in_paper_mode_and_the_skip_is_recorded() -> None:
    """Paper has no live account to verify a credential's trade scope against -- but the skip
    is RECORDED, same contract as rails 13/17. A paper track record that silently omitted this
    check would promote a strategy on BUYs live trading would have vetoed for lacking any
    trade-scope evidence at all."""
    repo = _repo_no_trade_scope()
    intent = _intent()

    live = check(intent, repo, _config(), NOW_TS)
    assert "trade_scope" in _keys(live)

    offline = check(intent, repo, _config(), NOW_TS, offline=True)
    assert "trade_scope" not in _keys(offline)
    assert "trade_scope" in offline.skipped_rails
    assert "trade_scope" in LIVE_STATE_RAILS


def test_rail20_reads_the_bound_venues_record_not_a_hardcoded_default() -> None:
    """Venue-keyed exactly like rail 14 (#386): anything else would gate an alpaca deployment
    on a coinbase record nothing writes. Alpaca is confirmed here; coinbase (the rail's
    historical/default key) is NOT."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(repo, now_ts=NOW_TS, venue="alpaca")
    token = bind_venue("alpaca")
    try:
        result = check(_intent(), repo, _config(), NOW_TS)
    finally:
        unbind_venue(token)

    assert "trade_scope" not in _keys(result), (
        f"rail 20 read a venue other than the bound one: {result.violations}"
    )


def test_rail20_unattested_veto_names_the_bound_venue_not_coinbase() -> None:
    """The veto's advice is actionable only if it names the venue the operator must attest."""
    repo = _repo_no_trade_scope()
    token = bind_venue("alpaca")
    try:
        result = check(_intent(), repo, _config(), NOW_TS)
    finally:
        unbind_venue(token)

    violation = next(v for v in result.violations if v.startswith("trade_scope"))
    assert "alpaca" in violation
    assert "coinbase" not in violation


def test_rail20_with_no_venue_bound_still_reads_coinbase() -> None:
    """The compatibility pin: nothing bound (every in-process caller, every pre-existing test)
    keeps coinbase as the answer, even when some OTHER venue's record exists in the repo."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(repo, now_ts=NOW_TS, venue="alpaca")

    result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" in _keys(result)


def test_rail20_never_vetoes_a_sell_on_an_unattested_venue_even_with_alpaca_bound() -> None:
    """Belt-and-braces combination of the entries-only and venue-keying pins."""
    repo = _repo_no_trade_scope()
    token = bind_venue("alpaca")
    try:
        sell_intent = _intent(side=Side.SELL, stop=None, rule_kind="target_harvest")
        result = check(sell_intent, repo, _config(), NOW_TS)
    finally:
        unbind_venue(token)

    assert "trade_scope" not in _keys(result)


def test_rail20_violation_names_the_attest_command() -> None:
    result = check(_intent(), _repo_no_trade_scope(), _config(), NOW_TS)
    violation = next(v for v in result.violations if v.startswith("trade_scope"))
    assert "keel scope attest --trading" in violation
    assert "coinbase" in violation


# -- rail 20's #633 fingerprint check ------------------------------------------------------------
#
# The record's `may_place_live_entry` already carries the fingerprint policy (fully exercised in
# `tests/test_trade_scope_record.py`); these tests are about the RAIL -- that it resolves and
# passes the CURRENT fingerprint through correctly, and that a mismatch gets its own distinct
# message rather than collapsing into "never attested" (#624's exact failure).

_FP_RECORDED = "a" * 32
_FP_CURRENT = "b" * 32


def test_rail20_vetoes_on_a_credential_mismatch_with_the_new_message() -> None:
    """THE #633 PIN. A CONFIRMED record -- the strongest state-machine answer there is -- is
    still vetoed once its recorded fingerprint disagrees with the current credential, and the
    violation must be the NEW wording, not the pre-existing "never attested" one."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=_FP_RECORDED
    )

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=_FP_CURRENT):
        result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" in _keys(result)
    violation = next(v for v in result.violations if v.startswith("trade_scope"))
    assert "different credential" in violation.lower()
    assert "never attested" not in violation.lower(), (
        "a credential-mismatch veto must not read as 'never attested' -- that is precisely the "
        "#624 collapse this message exists to avoid"
    )


def test_rail20_mismatch_advises_reattesting() -> None:
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=_FP_RECORDED
    )

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=_FP_CURRENT):
        result = check(_intent(), repo, _config(), NOW_TS)

    violation = next(v for v in result.violations if v.startswith("trade_scope"))
    assert "keel scope attest --trading --venue coinbase" in violation


def test_rail20_null_recorded_fingerprint_does_not_veto_even_with_a_resolved_current_one() -> None:
    """The v14-backfill shape, driven through the rail: no fingerprint was ever recorded, so
    there is nothing for the current one to disagree with -- must not veto no matter what the
    current credential resolves to."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=None
    )

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=_FP_CURRENT):
        result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" not in _keys(result)


def test_rail20_unresolvable_current_fingerprint_does_not_veto_a_recorded_one() -> None:
    """A recorded fingerprint plus an UNRESOLVABLE current one (locked keychain, unreadable
    `.env`) is `CREDENTIAL_UNREADABLE`, not a mismatch -- a fact about the observer, not the
    credential, and must not take a working deployment off the market."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=_FP_RECORDED
    )

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=None):
        result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" not in _keys(result)


def test_rail20_matching_fingerprint_does_not_veto() -> None:
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=_FP_RECORDED
    )

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=_FP_RECORDED):
        result = check(_intent(), repo, _config(), NOW_TS)

    assert "trade_scope" not in _keys(result)


def test_rail20_mismatch_stays_inert_on_a_sell() -> None:
    """Entries-only, unchanged by #633: a mismatch is a fact about the credential, not the
    position, and must not strand an exit."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=_FP_RECORDED
    )
    sell_intent = _intent(side=Side.SELL, stop=None, rule_kind="target_harvest")

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=_FP_CURRENT):
        result = check(sell_intent, repo, _config(), NOW_TS)

    assert "trade_scope" not in _keys(result)


def test_rail20_mismatch_stays_inert_in_paper_mode() -> None:
    """Paper has no live account and no live credential to mismatch against -- LIVE_STATE_RAILS
    skips it exactly as it does the rest of rail 20."""
    repo = _repo_no_trade_scope()
    attest_trade_scope(
        repo, now_ts=NOW_TS, state=TradeScopeState.CONFIRMED, credential_fingerprint=_FP_RECORDED
    )

    with mock.patch.object(guards, "current_credential_fingerprint", return_value=_FP_CURRENT):
        result = check(_intent(), repo, _config(), NOW_TS, offline=True)

    assert "trade_scope" not in _keys(result)
    assert "trade_scope" in result.skipped_rails


# -- `_asset` and the history walk are total ---------------------------------------------------


def test__asset_is_total(repo: Repository) -> None:
    """`_asset` runs over every historical filled order, so it must never raise on anything the
    audit log can hold. `_asset(None)` used to raise `AttributeError`."""
    for weird in (
        None,
        "",
        "-",
        "BTC-",
        "-USD",
        "BTC--USD",
        "btc-usd",
        "   ",
        EQUITY_PRODUCT_ID,
        FUTURES_PRODUCT_ID,
        42,
        3.5,
        b"BTC-USD",
        ["BTC-USD"],
        {"BTC": "USD"},
    ):
        guards._asset(weird)  # must not raise


def test__asset_still_returns_exactly_what_it_returned_before(repo: Repository) -> None:
    """Totality is the ONLY behaviour change. `_asset` stays the loose parse on purpose.

    Tightening it to `parse_spot_product_id` would silently change rail 1's verdict on a futures
    id -- destroying the "rail 1 passes the contract, that is the hole" assertion above -- and
    would split a derivative's exposure out of its root's bucket, under-stating the figure rails
    4/5/6 cap. Rail 19 is where an unparseable id is refused; this is only a grouping key.
    """
    assert guards._asset("BTC-USD") == "BTC"
    assert guards._asset(FUTURES_PRODUCT_ID) == "ADA"
    assert guards._asset(DERIVATIVE_SHAPED_USD_ID) == "BTC"
    assert guards._asset(EQUITY_PRODUCT_ID) == EQUITY_PRODUCT_ID  # no separator: the whole hash
    assert guards._asset(None) == "None"  # a key, not an AttributeError


def test_open_exposure_walk_survives_a_malformed_history_row(
    repo: Repository, caplog: pytest.LogCaptureFixture
) -> None:
    """One unparseable audit row must not crash the cycle -- and a malformed BUY is COUNTED.

    The direction is what makes this safe, and it is SIDE-DEPENDENT because
    `_open_exposure_by_asset` is a net figure: BUY adds, SELL subtracts. A malformed BUY counted
    can only over-state exposure against caps 4/5/6, which is the closed direction. (A malformed
    SELL is the opposite and is skipped -- see the two tests below.)
    """
    _seed_filled_order(
        repo,
        product_id=FUTURES_PRODUCT_ID,
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("400"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id=EQUITY_PRODUCT_ID,
        side=Side.BUY,
        qty=Decimal("2"),
        price=Decimal("50"),
        created_at=NOW_TS - 86_400,
    )

    with caplog.at_level(logging.WARNING):
        exposure = guards._open_exposure_by_asset(repo)
        result = check(_intent(), repo, _config(allowlist=LIVE_ALLOWLIST), NOW_TS)

    # Counted under `_asset`'s key: the futures contract lands in its root's bucket (merging can
    # only over-state ADA, the closed direction), the separator-less hash under itself.
    assert exposure == {"ADA": Decimal("400"), EQUITY_PRODUCT_ID: Decimal("100")}
    # The WARNING is how an operator finds out -- and it must NAME the row, or it cannot be
    # acted on. `log_event` carries fields in the `keel_fields` extra, not in the message.
    warned = {
        r.keel_fields["product"]
        for r in caplog.records
        if r.getMessage() == "guards.exposure_row_unparseable"
    }
    assert warned == {FUTURES_PRODUCT_ID, EQUITY_PRODUCT_ID}
    assert "guards.exposure_row_unparseable" in caplog.text
    assert isinstance(result, GuardResult)  # no raise


def test_a_malformed_history_row_still_counts_toward_the_exposure_cap(repo: Repository) -> None:
    """The rail that matters: the $400 above is real money at risk, and rail 4 must see it."""
    _seed_filled_order(
        repo,
        product_id=FUTURES_PRODUCT_ID,
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("960"),
        created_at=NOW_TS - 86_400,
    )

    result = check(_intent(notional=Decimal("50")), repo, _config(), NOW_TS)

    assert "total_exposure_cap" in _keys(result), (
        "an unparseable row was dropped from exposure -- that is fail-OPEN"
    )


def test_a_malformed_SELL_history_row_is_SKIPPED_not_counted(
    repo: Repository, caplog: pytest.LogCaptureFixture
) -> None:
    """The other half, and the one the shipped rule originally got backwards.

    `_open_exposure_by_asset` is NET: SELL *subtracts*. So counting an unparseable SELL under
    `_asset`'s key REDUCES the bucket its root is capped by, i.e. it LOOSENS rails 4/5/6 -- the
    fail-OPEN direction the counting rule was chosen to avoid. A futures SELL is precisely the
    row shape the feasibility study found passing every shipped rail, so this is not a
    hypothetical.

    Refusing to let an unreadable row release a cap is the closed answer; the WARNING is still
    how the operator finds out, and it says which way the row went.
    """
    _seed_filled_order(
        repo,
        product_id="ADA-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("900"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id=FUTURES_PRODUCT_ID,  # `_asset` -> "ADA": the same bucket
        side=Side.SELL,
        qty=Decimal("1"),
        price=Decimal("800"),
        created_at=NOW_TS - 86_400,
    )

    with caplog.at_level(logging.WARNING):
        exposure = guards._open_exposure_by_asset(repo)

    assert exposure == {"ADA": Decimal("900")}, (
        "the unparseable SELL relieved ADA's measured exposure -- that is fail-OPEN"
    )
    skipped = [
        r
        for r in caplog.records
        if r.getMessage() == "guards.exposure_row_unparseable"
        and r.keel_fields["product"] == FUTURES_PRODUCT_ID
    ]
    assert skipped, "a skipped row must still be reported, or nobody can act on it"
    assert skipped[0].keel_fields["action"] == "skipped"


def test_a_malformed_SELL_cannot_zero_out_a_bucket_and_release_the_concentration_cap(
    repo: Repository,
) -> None:
    """The rail that matters, stated as money. The trailing `if amt > 0` filter means a large
    enough malformed SELL does not merely shrink a bucket, it deletes it -- and rail 5's
    per-asset concentration cap then admits an order the honest figure refuses."""
    _seed_filled_order(
        repo,
        product_id="ADA-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("900"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id=FUTURES_PRODUCT_ID,
        side=Side.SELL,
        qty=Decimal("1"),
        price=Decimal("5000"),
        created_at=NOW_TS - 86_400,
    )

    result = check(
        _intent(product_id="ADA-USD", notional=Decimal("50")),
        repo,
        _config(allowlist=LIVE_ALLOWLIST, max_exposure_usd=Decimal("1000")),
        NOW_TS,
    )

    assert "per_asset_concentration_cap" in _keys(result), (
        "an unparseable SELL emptied ADA's bucket and bought the agent headroom it has not got"
    )


# -- offline mode (paper trading only) -----------------------------------------


def test_offline_skips_ONLY_the_live_state_rails_and_records_them(repo: Repository) -> None:
    """Paper has no live account, so rails 13/17 cannot be evaluated -- but the skip is RECORDED.

    A paper track record that silently omitted checks would promote a strategy on evidence of
    trades live trading would have vetoed. That is what the proving gate exists to prevent.
    """
    intent = _intent(available_quote=None, withdrawals_enabled=None)

    live = check(intent, repo, _config(), NOW_TS)
    assert "usdc_funding" in _keys(live)
    assert "withdrawal_capability" in _keys(live)
    assert live.skipped_rails == []

    offline = check(intent, repo, _config(), NOW_TS, offline=True)
    assert "usdc_funding" not in _keys(offline)
    assert "withdrawal_capability" not in _keys(offline)
    assert set(offline.skipped_rails) == set(LIVE_STATE_RAILS)


def test_offline_still_enforces_every_other_rail(repo: Repository) -> None:
    """The whole point: offline is not "rails off"."""
    intent = _intent(product_id="DOGE-USD", available_quote=None, withdrawals_enabled=None)
    offline = check(intent, repo, _config(), NOW_TS, offline=True)
    assert "halal_allowlist" in _keys(offline)
    assert offline.ok is False


def test_offline_still_honours_the_kill_switch(repo: Repository) -> None:
    """Killing the agent must stop paper too, or the kill-switch means less than it says."""
    repo.set_state("kill_switch", True)
    offline = check(
        _intent(available_quote=None, withdrawals_enabled=None),
        repo,
        _config(),
        NOW_TS,
        offline=True,
    )
    assert offline.ok is False


def test_a_clean_intent_passes_offline_without_live_state(repo: Repository) -> None:
    intent = _intent(available_quote=None, withdrawals_enabled=None)
    assert check(intent, repo, _config(), NOW_TS, offline=True).ok is True


# -- rail 9 and the protective bracket (issue #206) -------------------------------------------
#
# A bracket's stop travels as `entry` with `stop=None` (see `place_bracket`), because the order
# TRIGGERS at that price -- it is not an entry protected by a stop somewhere else. Rail 9's
# `intent.stop is not None` guard therefore skipped every bracket ever placed, so the one rail
# that enforces ratchet-only saw only entries. `protective_stop` is the field that makes the
# bracket's own trigger visible to it.
#
# It is deliberately a SEPARATE field rather than reusing `stop`: rail 7 (min-move) computes
# `abs(entry - stop) / entry`, and a bracket has `entry == stop` by construction, so populating
# `stop` would compute a 0% move and veto EVERY protective bracket on the anti-scalping floor.


def test_rail9_sees_a_protective_brackets_own_stop(repo):
    """The gap. A replacement bracket trying to trigger BELOW the recorded stop is widening the
    position's risk, and before `protective_stop` nothing checked it -- `_roll_stop` has its own
    ratchet guard, but it has no production caller, so on the live path this was unenforced."""
    repo.set_state("open_stop:BTC-USD", Decimal("49500"))
    intent = _intent(
        side=Side.SELL,
        entry=Decimal("49000"),
        stop=None,
        protective_stop=Decimal("49000"),  # below the recorded 49500 -- widening
        rule_kind="turtle_breakout",
    )

    result = check(intent, repo, _config(), NOW_TS)

    assert result.ok is False
    assert "no_stop_widening" in _keys(result)


def test_rail9_allows_a_bracket_that_ratchets_toward_profit(repo):
    repo.set_state("open_stop:BTC-USD", Decimal("49000"))
    intent = _intent(
        side=Side.SELL,
        entry=Decimal("49500"),
        stop=None,
        protective_stop=Decimal("49500"),
        rule_kind="turtle_breakout",
    )

    result = check(intent, repo, _config(), NOW_TS)

    assert "no_stop_widening" not in _keys(result)


def test_rail9_allows_re_placing_a_bracket_at_the_SAME_stop(repo):
    """The case that must not regress. Re-bracketing after a bracket dies or is rejected
    re-places at the recorded level (`_rebracket_or_escalate` and
    `reconcile_unbracketed_positions` both do exactly this), so an off-by-one to `<=` here would
    veto every recovery and strand the position naked -- the failure #195 just closed."""
    repo.set_state("open_stop:BTC-USD", Decimal("49000"))
    intent = _intent(
        side=Side.SELL,
        entry=Decimal("49000"),
        stop=None,
        protective_stop=Decimal("49000"),
        rule_kind="turtle_breakout",
    )

    result = check(intent, repo, _config(), NOW_TS)

    assert "no_stop_widening" not in _keys(result)


def test_a_protective_bracket_is_not_vetoed_by_the_min_move_floor(repo):
    """Why `protective_stop` is a separate field and not just `stop`. Rail 7 measures
    entry-to-stop distance; a bracket's are the same price, so reusing `stop` would read as a 0%
    move and veto every protective order keel places."""
    intent = _intent(
        side=Side.SELL,
        entry=Decimal("49000"),
        stop=None,
        protective_stop=Decimal("49000"),
        rule_kind="turtle_breakout",
    )

    result = check(intent, repo, _config(), NOW_TS)

    assert "min_move_anti_scalping" not in _keys(result)


def test_an_entry_intent_still_uses_its_own_stop_for_rail9(repo):
    """`protective_stop` must not shadow the entry path rail 9 already covered."""
    repo.set_state("open_stop:BTC-USD", Decimal("49500"))
    intent = _intent(stop=Decimal("49000"))  # a BUY, widening

    result = check(intent, repo, _config(), NOW_TS)

    assert _keys(result) == {"no_stop_widening"}


@pytest.mark.parametrize(
    ("violation", "rail"),
    [
        (
            "account_dd_breaker_weekly: drawdown 0.0863 >= max_weekly_dd_pct 0.08",
            "account_dd_breaker_weekly",
        ),
        ("base_balance: held 0 -- expects 12: refusing", "base_balance"),
        ("max_entry_spread", "max_entry_spread"),
        ("  book_unreadable  ", "book_unreadable"),
    ],
)
def test_rail_name_is_the_leading_clause_of_a_violation(violation: str, rail: str) -> None:
    """#812: every one-line summary of a veto (the cycle line, the activity overlay, `doctor`)
    names the rail, not the arithmetic. A detail with a second colon still splits once, and the
    routing gate's bare tokens are their own name."""
    assert guards.rail_name(violation) == rail


# -- a fully closed product releases all of its exposure (#798, R33) ---------------------------


def test_a_fully_closed_position_reads_zero_exposure_even_at_a_loss(repo: Repository) -> None:
    """#798/#882: a close that exits the FULL held quantity releases all of it, whatever price
    the exit happened at. Net NOTIONAL (BUY $61.69 - SELL $58.08 = $3.61) is not zero when the
    exit priced below the entry -- but net QUANTITY is exactly zero, and a fully closed product
    carries no exposure left to measure. These are PAXG tranche 3's own numbers (#811)."""
    _seed_filled_order(
        repo,
        product_id="PAXG-USD",
        side=Side.BUY,
        qty=Decimal("0.0132"),
        price=Decimal("4673.23"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id="PAXG-USD",
        side=Side.SELL,
        qty=Decimal("0.0132"),
        price=Decimal("4400"),
        created_at=NOW_TS,
    )
    assert "PAXG" not in guards._open_exposure_by_asset(repo)


def test_a_partial_close_still_nets_by_notional(repo: Repository) -> None:
    """Pinned so the fix above cannot regress the existing behaviour: a position only PARTLY
    closed (net qty still > 0) keeps netting by notional, dust and all."""
    _seed_filled_order(
        repo,
        product_id="PAXG-USD",
        side=Side.BUY,
        qty=Decimal("0.02"),
        price=Decimal("4673.23"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id="PAXG-USD",
        side=Side.SELL,
        qty=Decimal("0.0132"),
        price=Decimal("4400"),
        created_at=NOW_TS,
    )
    exposure = guards._open_exposure_by_asset(repo)
    assert exposure == {
        "PAXG": Decimal("0.02") * Decimal("4673.23") - Decimal("0.0132") * Decimal("4400")
    }


def test_a_product_closed_at_a_gain_cannot_shrink_a_sibling_product_in_its_bucket(
    repo: Repository,
) -> None:
    """The one other place the per-product grouping changes the figure, pinned so it is a
    decision rather than an accident: a spot product closed IN FULL at a gain nets to NEGATIVE
    notional, and the flat sum let that negative eat into whatever else shares its asset bucket
    -- here an unparseable ADA BUY that is counted by design. Zero units are held, so the gain
    is not exposure in either direction, and the bucket keeps the sibling's full figure: the
    closed direction for a cap."""
    _seed_filled_order(
        repo,
        product_id="ADA-USD",
        side=Side.BUY,
        qty=Decimal("100"),
        price=Decimal("1"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id="ADA-USD",
        side=Side.SELL,
        qty=Decimal("100"),
        price=Decimal("3"),
        created_at=NOW_TS,
    )
    _seed_filled_order(
        repo,
        product_id="ADA-28AUG26-CDE",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("500"),
        created_at=NOW_TS,
    )
    assert guards._open_exposure_by_asset(repo) == {"ADA": Decimal("500")}


def test_re_entry_after_a_loss_close_counts_only_the_new_notional(repo: Repository) -> None:
    """#943: R33 zeroed a fully closed product only while it STAYED flat -- the close's realized
    loss came straight back with the product's next BUY, and rails 4/5/6 counted exposure nobody
    held for as long as the product was held again. The zero must attach to the MOMENT the
    running quantity passed through zero. Seeded so id order is NOT time order: the reset fires
    between fills at a moment, so walking in id order instead of (created_at, id) would net the
    re-entry against a close that happened after it and keep the phantom alive."""
    _seed_filled_order(  # id 1, the full close at a loss -- seeded FIRST
        repo,
        product_id="PAXG-USD",
        side=Side.SELL,
        qty=Decimal("0.02"),
        price=Decimal("4400"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(  # id 2, the entry that close closed
        repo,
        product_id="PAXG-USD",
        side=Side.BUY,
        qty=Decimal("0.02"),
        price=Decimal("4673.23"),
        created_at=NOW_TS - 2 * 86_400,
    )
    _seed_filled_order(  # id 3, the re-entry -- $100 bought, $100 held
        repo,
        product_id="PAXG-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("100"),
        created_at=NOW_TS,
    )
    # the closed pair's residual (0.02 x 4673.23 - 0.02 x 4400 = $5.46 of loss) is not exposure
    assert guards._open_exposure_by_asset(repo) == {"PAXG": Decimal("100")}


def test_re_entry_after_a_gain_close_is_not_hidden_by_the_gain(repo: Repository) -> None:
    """#943's other edge: a full close at a gain leaves a NEGATIVE residual, which used to eat
    the next position's figure -- $100 really held read as $0 once the closed pair's $200 gain
    was netted against it. A product net long after a flat moment contributes its post-flat
    buys and nothing else."""
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("100"),
        created_at=NOW_TS - 2 * 86_400,
    )
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.SELL,
        qty=Decimal("1"),
        price=Decimal("300"),
        created_at=NOW_TS - 86_400,
    )
    _seed_filled_order(
        repo,
        product_id="ETH-USD",
        side=Side.BUY,
        qty=Decimal("1"),
        price=Decimal("100"),
        created_at=NOW_TS,
    )
    assert guards._open_exposure_by_asset(repo) == {"ETH": Decimal("100")}


# -- #900: a fee-in-quote BUY counts its full quote, fee included --------------------------------


def _seed_fee_in_quote_buy(repo: Repository, *, created_at: int) -> None:
    """A $50 quote BUY at 50,000 as the executor now records it (#900): `qty` the ordered
    quote / price (0.001), `filled_quantity` the base the venue delivered after taking its $0.45
    fee out of the quote ((50 - 0.45) / 50,000 = 0.000991), and the observed fee."""
    repo.insert_order(
        dict(
            mode="live",
            product_id="BTC-USD",
            side=Side.BUY.value,
            order_type="market",
            qty=Decimal("0.001"),
            filled_quantity=Decimal("0.000991"),
            limit_price=None,
            status="filled",
            fee=Decimal("0.45"),
            expected_fill=Decimal("50000"),
            actual_fill=Decimal("50000"),
            raw_response=None,
            confirmation="autonomous",
            rule_id=None,
            created_at=created_at,
            updated_at=created_at,
        )
    )


def test_900_a_fee_in_quote_buy_counts_its_full_quote_on_every_spend_and_exposure_reader(repo):
    """The operator spent $50 -- $49.55 of base plus the $0.45 fee the venue took out of the
    quote. Recording the delivered base (#900) must not shrink what rails 3 and 14 count as
    spent, nor what rails 4/5/6 count as committed: each read $50 before #900 (the ordered
    `qty` x price) and each still reads $50."""
    _seed_fee_in_quote_buy(repo, created_at=NOW_TS - 50)

    assert guards._daily_spend_usd(repo, NOW_TS) == Decimal("50.00")
    assert guards._monthly_buy_spend_usd(repo, NOW_TS) == Decimal("50.00")
    assert guards._open_exposure_by_asset(repo) == {"BTC": Decimal("50.00")}


def test_900_rail3_vetoes_on_the_full_quote_not_the_base_value(repo):
    """Rail 3 end to end: $50 already spent today + a $250.01 intent is over a $300 cap. Counted
    at $49.55 (delivered base x price) the same intent would clear it."""
    _seed_fee_in_quote_buy(repo, created_at=NOW_TS - 50)

    result = check(
        _intent(notional=Decimal("250.01")),
        repo,
        _config(
            max_per_order_usd=Decimal("1000"),
            max_exposure_usd=Decimal("100000"),
            max_per_asset_pct=Decimal("1"),
        ),
        NOW_TS,
    )

    assert _keys(result) == {"per_day_cap"}


def test_900_rail14_vetoes_on_the_full_quote_not_the_base_value(repo):
    """Rail 14 end to end: a $100 allowance, $50 spent, a $50.01 intent -- over by a cent only
    if the fee counts."""
    _attest(repo, free_volume_usd=Decimal("100"))
    _seed_fee_in_quote_buy(repo, created_at=NOW_TS - 50)

    result = check(_intent(notional=Decimal("50.01")), repo, _roomy_config(), NOW_TS)

    assert _keys(result) == {"monthly_subscription_allowance"}


def test_900_an_unsized_buy_counts_its_ordered_quote_once_not_plus_its_fee(repo):
    """On the fallback -- `filled_quantity` NULL, every pre-#900 live row -- `qty x price` IS the
    quote, fee included. Adding the fee again would double-count it."""
    _seed_filled_order(
        repo,
        product_id="BTC-USD",
        side=Side.BUY,
        qty=Decimal("0.001"),
        price=Decimal("50000"),
        created_at=NOW_TS - 50,
        fee=Decimal("0.45"),
    )

    assert guards._daily_spend_usd(repo, NOW_TS) == Decimal("50.000")


def test_900_a_sells_fee_releases_no_exposure(repo):
    """A SELL's fee comes out of its proceeds; it hands back no cap. $50 committed by the
    fee-in-quote BUY, half its base sold at the same price for a $0.10 fee: $25 remains."""
    _seed_fee_in_quote_buy(repo, created_at=NOW_TS - 50)
    repo.insert_order(
        dict(
            mode="live",
            product_id="BTC-USD",
            side=Side.SELL.value,
            order_type="market",
            qty=Decimal("0.0005"),
            filled_quantity=Decimal("0.0005"),
            limit_price=None,
            status="filled",
            fee=Decimal("0.10"),
            expected_fill=Decimal("50000"),
            actual_fill=Decimal("50000"),
            raw_response=None,
            confirmation="autonomous",
            rule_id=None,
            created_at=NOW_TS - 40,
            updated_at=NOW_TS - 40,
        )
    )

    assert guards._open_exposure_by_asset(repo) == {"BTC": Decimal("25.0000")}


# -- rail 2 and rule exits (#1028) -----------------------------------------------------------------
#
# A whole-position rule exit (`_handle_exits` -> `executor._build_intent`'s EXIT branch) is the one
# SELL rail 2 does not gate: a stop or target that fires and is then refused leaves the position
# held with no rule able to close it, asked again and refused every cycle. Every OTHER sell keeps
# rail 2 -- the sleeve sell-side design's Q3 ruling ("slice, one leg per cycle; rail 2 is
# unchanged for sells") still governs `reduce`, and `scale_out` and the protective bracket paths
# are untouched.


def test_rail2_does_not_gate_a_whole_position_rule_exit(repo):
    intent = _intent(
        side=Side.SELL,
        stop=None,
        notional=Decimal("250"),
        rule_kind="turtle_breakout",
        is_rule_exit=True,
    )

    result = check(intent, repo, _config(max_per_order_usd=Decimal("200")), NOW_TS)

    assert result.ok is True, result.violations


def test_rail2_still_gates_every_other_sell_above_the_cap(repo):
    """Q3: a sleeve sell (`reduce`), a `scale_out` leg or a bracket is not a rule exit."""
    intent = _intent(side=Side.SELL, stop=None, notional=Decimal("250"), rule_kind="reverse_dca")

    result = check(intent, repo, _config(max_per_order_usd=Decimal("200")), NOW_TS)

    assert _keys(result) == {"per_order_cap"}


def test_a_buy_cannot_borrow_the_rule_exit_exemption(repo):
    """The flag means nothing on a BUY: only a SELL can be a rule exit."""
    intent = _intent(notional=Decimal("250"), is_rule_exit=True)

    result = check(intent, repo, _config(max_per_order_usd=Decimal("200")), NOW_TS)

    assert "per_order_cap" in _keys(result)


def test_a_rule_exit_still_meets_every_other_sell_rail(repo):
    """Only rail 2 is relaxed: the allowlist and sell-only-on-rule still veto a rule exit."""
    intent = _intent(
        product_id="DOGE-USD",
        side=Side.SELL,
        stop=None,
        notional=Decimal("250"),
        rule_kind="",
        is_rule_exit=True,
    )

    result = check(intent, repo, _config(max_per_order_usd=Decimal("200")), NOW_TS)

    assert _keys(result) == {"halal_allowlist", "sell_only_on_rule"}


def test_a_rule_exit_is_still_stopped_by_the_kill_switch(repo):
    repo.set_state("kill_switch", True)
    intent = _intent(
        side=Side.SELL,
        stop=None,
        notional=Decimal("250"),
        rule_kind="turtle_breakout",
        is_rule_exit=True,
    )

    result = check(intent, repo, _config(max_per_order_usd=Decimal("200")), NOW_TS)

    assert _keys(result) == {"kill_switch"}
