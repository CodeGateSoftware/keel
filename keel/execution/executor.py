"""The order executor (P3 Task 4) -- turns a `Signal` into a guarded live order.

`execute()` is the only path from a strategy `Signal` to a real order: it sizes the candidate
(`execution.sizing`), runs the twenty-one un-overridable §14 hard rails (`execution.guards.check`)
**before** anything reaches the broker, previews the order, honors the confirm/autonomous mode gate,
places it, and writes a full audit trail to the `orders` table both before and after the broker
call (so a crash mid-placement, or a broker-side rejection, still leaves a record). No path in
this module calls `broker.place_order` (or even `broker.preview_order`) without `guards.check`
having passed first -- that ordering is safety-critical and is exercised directly by
`tests/execution/test_executor.py`'s `NoNetworkBroker` (raises on any call at all).

**Sizing.** ENTER signals size via `sizing.size` (fixed-fractional risk, off the setup's
entry/stop) for risk-defined rules, or `sizing.dca_size` (budget/price, no stop) for the DCA
order class (`setup.context["order_class"] == "dca"` or `["no_stop"]`, matching
`strategy/engine.py`'s own class test). A DCA budget is the RULE's `setup.context["size_usd"]`,
with `config.dca.budget_usd` only as the fallback for a setup carrying no `size_usd` at all
(`_dca_budget`, #840). A `size_usd` that is present but not usable does not fall back to the
config -- it skips the buy instead (`DcaSizeInvalid`, orchestrator ruling 2026-09-27), since a
rule meant to buy less must never spend more. `execution/guards.py`
documents the same design choice this module reuses: `config.caps.max_exposure_usd` stands in
for account equity in fixed-fractional sizing, since neither module has a separate equity oracle
-- it is the funded trading-capital ceiling (§2.8) `max_per_asset_pct` is already a fraction of.

**EXIT signals** carry no `setup` (`strategy/rules/base.Signal` docstring: `setup` is `None` for
EXIT/NONE) -- the position being closed is reconstructed from the orders audit log
(`_held_position`), the same source of truth `guards.py` uses for exposure/averaging. An EXIT
signal for a product with no recorded open position is a deliberate no-op (`ExecutionResult`
with `placed=False`, `vetoed_by=[]` -- there is nothing to veto, just nothing to sell).

**Exit bracket.** A filled entry that carries a stop *and* target (i.e. not DCA) automatically
gets an exchange-side exit bracket (`place_bracket`): ONE native Coinbase trigger-bracket
order carrying both the take-profit (`limit_price`) and the stop (`stop_trigger_price`), so the
exchange itself owns the race between them. An earlier design placed two independent SELL legs
and paired them client-side in `agent_state`; that required us to observe a fill and cancel the
survivor, and a missed fill left a live order able to sell an already-closed position. It also
committed a 1x position 2x, since both legs carried the full qty. The native bracket removes
both problems by construction. It still runs through `guards.check` like any other order
(un-overridable); a vetoed bracket is simply never placed and `place_bracket` returns `None`.

**Stop management -- wired on the live cycle, DEFAULT OFF per rule (#442 wired the policy;
#502 stage 2 wired the live step; the port migration that once blocked this is DONE -- the
bracket has been an `OrderSpec` (`BracketGTC`) since #569, reaching the venue through
`place_order` like every other order, and the port flip finished in #582).**
`roll_to_break_even` / `trail_stop_atr` cancel the existing protective bracket and replace
it at a new price, never widening it: both delegate to `_roll_stop`, which refuses (returns
`None`, leaving the existing stop in force) if the proposed new stop is below the
last-recorded `open_stop:<product_id>` -- the same "only ratchet toward profit" invariant
rail 9 enforces on entries, applied directly here since the replacement order's own
`guards.check` call (still mandatory) can't reuse rail 9 as-is: rail 9 is paired with the
min-move/anti-scalping rail, which has no meaning for a stop-replacement order that has no
separate entry price of its own. Ratchet-only is rail-9-safe BY CONSTRUCTION (`_roll_stop`
refuses a widening proposal before `guards.check` ever runs; pinned by
`tests/execution/test_executor.py::test_a_ratchet_only_trail_can_never_trip_rail_9`).
`roll_stop_to` is the general single-roll form the agent's per-cycle step drives (see its
docstring for why one roll, not one per arm). The live caller is `agent.run_once`'s
stop-management step (#502): per held tranche whose owning rule carries `trail_atr_mult` /
`be_roll_rr` (the `pullback_continuation` / `rsi_meanrev` knobs), it applies the same
`strategy/exit_policy` the sim/backtest engines apply and rolls the resting bracket to the
ratcheted level. A rule whose params carry NEITHER knob is never managed -- the #442
experiment (docs/experiments/2026-08-22-trailing-vs-static-exits.md) measured trailing
WORSE and the break-even roll no better than the static exit at the 120 bp fee, so the
capability ships and the operator opts in per rule; `turtle_breakout` deliberately offers
neither knob (its real exit is the Donchian channel, and a trail would cut the long winners
the system exists to let run). `scale_out` is the partial profit-take, and since #502 it is
COMPLETE rather than merely present: it cancels the resting bracket, sells the fraction,
books it against the `positions` ledger and re-places a bracket for the remainder, all
behind #519's crash ledger. It carried a tripwire test for as long as those two
prerequisites were unbuilt -- a partial SELL beside a bracket committing the full position,
and a scaled-out winner rail 16 counted as a loss; both are now discharged INSIDE the
function, where no future caller can forget them. It still has no live rule driving it: the
rule-side "sell half at T1" knob is separate work.

**USDC-funding balance (rail 13, Issue #59).** For a BUY `_build_intent` fetches the live
available balance of the PRODUCT's quote leg from `broker.get_balances()` and hands
it to `guards.check` via `OrderIntent.available_quote` -- guards itself has no broker access, by
design. This happens *before* `guards.check` runs (the balance is an input to the rail, not
something guarded itself), so it is the one broker call this module makes ahead of the guard
gate; `_fetch_available_quote` swallows any exception from the call and returns `None`, which
rail 13 then treats as fail-closed (vetoes the BUY) exactly like an unknown balance from a
missing quote-currency account. SELL intents never fetch a balance (the rail exempts them).

**Entry routing is unconditional market (#258, #260).** Every signal -- whatever its
`Setup.entry` encodes -- is routed as an immediate market order; the rule's entry price is
recorded on the order row as `expected_fill` and then not used to execute. #258 pinned that as
the faithful-engine decision; #260 records the cost (`pullback_continuation`, whose
`signal_candle.high + buffer_ticks` entry is a follow-through filter, took 124 trades
market-filled where the rule intended 58, at gross PF 0.7736 vs 0.9219) and deliberately
defers resting-order routing until a price-conditional rule earns it. What is NOT deferred is
visibility: `_warn_if_market_routing_overrides_entry` logs at WARNING whenever a routed entry
sits materially off the venue's own book, so the override is visible rather than silent.

**The routing-time max-spread entry gate (#350).** A live BUY whose previewed book is too
wide to enter is REFUSED after the preview and before the confirm gate/placement:
`(best_ask - best_bid) / mid` at or beyond `execution.max_entry_spread_pct` (default 0.005,
50bp -- until #523 numerically #334's slippage cap; now an independent threshold that #523
deliberately left where it was) refuses the order, and a preview with no readable
bid/ask fails closed with a distinct reason. It sits BESIDE the twenty-one rails, not among
them: `guards.check` is broker-less by design, and the book exists only in the preview this
module just fetched -- the same preview #332's warning reads (`_preview_book`: one helper,
two consumers). BUY-only (exits must execute, like rail 17 halting entries not exits) and
live-only (paper fills are synthetic, see no book, and accrue no evidence about it).

**Sleeve reductions (preview) -- `reduce` (#857, plan P7, R17).** A sleeve-sell rule's
`Reduction` is not a `Signal` and never reaches `execute`: its one path is `reduce`, which in
this build runs the SELL's front half only -- cap to the ledger's holding, clamp to the venue's
(`_clamped_sell_qty`), slice to rail 2 (`sleeve.slice_qty`), `guards.check` unmodified, express
the spec, `preview_order` -- and records a `sell_proposals` row. It never cancels a resting
bracket, never writes an `orders` row and never places; `tests/execution/test_sell_side_
invariants.py` pins that it is not a caller of any of them, so the pinned placement sets stay
exactly the four pre-existing paths. It swallows a preview failure into the proposal, because a
cycle must not die on one. Placement arrives only in P18, behind the sells window and a typed
`yes`.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from keel_broker_api.orders import (
    BracketGTC,
    MarketIOCByBase,
    MarketIOCByQuote,
    OrderSpec,
)
from keel_broker_api.port import TradeScopeDenied
from keel_broker_api.results import (
    CancelOutcome,
    OrderStatus,
    PlaceResult,
    Preview,
    coerce_cancel_outcome,
)
from keel_core.credential_identity import current_credential_fingerprint
from keel_core.products import parse_spot_product_id, quote_currency_of
from keel_core.quote_provenance import provenance_of
from keel_core.telemetry import current_venue, log_event, log_exception, log_venue_failure
from keel_core.trade_scope import TradeScopeState, VenueTradeScope

from keel.config import Config
from keel.data.repository import Repository
from keel.execution import guards, sizing, sleeve, streak
from keel.execution.guards import OrderIntent
from keel.strategy.reduction import Holding, Reduction, SellCosts
from keel.strategy.rules.base import Action, Signal
from keel.types import Side

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionResult:
    """The outcome of `execute()` (or one of the management actions below).

    `vetoed_by` is non-empty when `guards.check` rejected the intent (the specific rail
    names, verbatim from `GuardResult.violations`) OR when the routing-time entry spread gate
    refused a live BUY (#350 -- the tokens `max_entry_spread` / `book_unreadable`, see
    `_entry_spread_gate`; not a `guards.check` rail, but reported the same way so a caller
    reading `vetoed_by` sees one legible shape for "this order was refused before
    placement"). A confirm-gate rejection or a broker-side failure leaves it `[]` and
    explains itself via `reason` instead.
    """

    placed: bool
    order_id: int | None
    vetoed_by: list[str]
    # Whatever `broker.preview_order` handed back, verbatim -- the port's `Preview` since #524
    # finished the broker-port migration: every broker the live path can construct answers in
    # that type, so there is no second shape to branch on anywhere downstream.
    preview: Preview | None
    reason: str
    # The local `orders.id` of the exit bracket this entry left resting, when one was placed.
    # `execute` places the bracket itself, so this is the ONLY way a caller can learn its id --
    # and `agent.run_once` needs it to point the new `positions` row at its bracket. Discarding
    # it (as this did until Task 3) left the tranche with no way to name its own protective
    # order, which is what made `roll_to_break_even`/`trail_stop_atr` unreachable by
    # construction. `None` when no bracket was placed OR when it was vetoed.
    bracket_order_id: int | None = None


#: The human confirm gate for `mode="confirm"`. One shape: the port's `Preview`, the only thing
#: `broker.preview_order` returns since the migration finished. `Preview` is what carries
#: `synthetic` -- the flag that tells a human whether they are approving a venue's quote or an
#: estimate keel computed (issue #199) -- so a gate typed to anything less has nowhere to
#: render that distinction.
ConfirmFn = Callable[[Preview], bool]


# -- main entry point -----------------------------------------------------------------------


def execute(
    signal: Signal,
    broker: Any,
    repo: Repository,
    config: Config,
    mode: Literal["confirm", "autonomous"],
    confirm_fn: ConfirmFn | None = None,
    now_ts: int | None = None,
) -> ExecutionResult:
    """Turn `signal` into a guarded order: size -> guards (veto on any violation) -> preview ->
    confirm|autonomous -> place -> log (before and after).

    `mode="confirm"` requires `confirm_fn(preview) -> bool`; a missing or rejecting `confirm_fn`
    means the order is not placed (fails closed, never silently proceeds). `mode="autonomous"`
    places without a prompt but is *not* exempt from `guards.check` -- rails run before every
    order in every mode, un-overridable, per the main spec §14.

    A DCA setup whose `size_usd` is PRESENT but not usable raises `DcaSizeInvalid` out of
    `_build_intent`/`_dca_budget`; caught here, before any broker call, and reported as a
    not-placed `ExecutionResult` rather than allowed to propagate -- `None` already means "EXIT
    with nothing open" for this function's return, so a distinct exception is the signal that
    does not collide with that meaning (orchestrator ruling 2026-09-27).

    Only `ENTER` and `EXIT` are executable here (`EXECUTABLE_ACTIONS`). Any other action --
    `REDUCE` (#857) above all -- raises `ActionNotExecutable` out of `_build_intent` and is
    caught the same way: not placed, before any broker call.
    """
    if now_ts is None:
        now_ts = int(time.time())

    try:
        intent = _build_intent(signal, broker, repo, config, now_ts)
    except ActionNotExecutable as exc:
        log_event(
            logger,
            logging.WARNING,
            "executor.action_not_executable",
            product=signal.product_id,
            rule=signal.rule_name,
            rule_id=signal.rule_id,
            action=exc.action.value,
        )
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=str(exc),
        )
    except DcaSizeInvalid as exc:
        log_event(
            logger,
            logging.WARNING,
            "executor.dca_size_invalid",
            product=signal.product_id,
            rule=signal.rule_name,
            rule_id=signal.rule_id,
            size_usd=repr(exc.size_usd),
        )
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=(
                f"dca: rule computed an invalid size_usd={exc.size_usd!r}; buy skipped, "
                "not sized from config"
            ),
        )
    if intent is None:
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=f"no open {signal.product_id} position to exit",
        )

    if intent.side == Side.SELL and not _clear_resting_bracket(
        broker, repo, intent.product_id, now_ts
    ):
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=(
                f"could not cancel the resting exit bracket for {intent.product_id} -- "
                "refusing to place a SELL that would be rejected for insufficient funds, or "
                "would fill and leave a live bracket able to sell inventory we no longer hold"
            ),
        )

    result = _run_order(intent, broker, repo, config, mode, confirm_fn, now_ts)

    if (
        result.placed
        and intent.side == Side.BUY
        and not intent.is_dca
        and intent.stop is not None
        and signal.setup is not None
    ):
        bracket_order_id = place_bracket(
            broker,
            repo,
            config,
            product_id=intent.product_id,
            # #900: what the venue DELIVERED, when it said. A quote-sized BUY receives less base
            # than `intent.qty` whenever the fee comes out of the quote, and a bracket SELL for
            # more than was received is #446's oversized-bracket condition. The ordered size is
            # the fallback only when no terminal fill was observed, which
            # `executor.fill_quantity_unobserved` has already logged.
            qty=delivered_qty(repo.get_order(result.order_id) if result.order_id else None)
            or intent.qty,
            stop=intent.stop,
            target=signal.setup.target,
            rule_name=signal.rule_name,
            now_ts=now_ts,
            rule_id=signal.rule_id,  # #803 -- the same id the ENTRY order was written with
        )
        # Surfaced rather than discarded so `run_once` can point the tranche at its bracket.
        # See `ExecutionResult.bracket_order_id`.
        result = replace(result, bracket_order_id=bracket_order_id)

    return result


# -- intent construction ---------------------------------------------------------------------


#: The locally-recorded statuses in which an exit bracket is still RESTING at the exchange
#: (#446). `pending` is "placed, nothing observed yet"; `partially_filled` is "the venue has
#: begun executing it and the unfilled REMAINDER is still working". Both commit base currency
#: that a replacement order would double-commit, so BOTH cancel-before-place sites below
#: (`_clear_resting_bracket`, `_roll_stop`) must query both. Pre-#446 a partial stayed
#: `pending`, which made a single-status query correct by accident; the distinct partial state
#: reintroduced the two-status reality, and skipping either status leaves a live bracket
#: beside a SELL for the same inventory (base-locked rejection, or an oversell after the fact).
#: `execution.reconcile._POLLED_STATUSES` is this same tuple under its other name: the sweep
#: that OBSERVES partials and the cancels that CLEAR them must never drift apart.
RESTING_STATUSES = ("pending", "partially_filled")


def _clear_resting_bracket(broker: Any, repo: Repository, product_id: str, now_ts: int) -> bool:
    """Cancel any resting exchange-side exit bracket for `product_id`. `False` if one could not
    be cleared, in which case the caller MUST NOT place its SELL.

    `place_bracket` leaves a native trigger bracket committing the ENTIRE base position, so a
    voluntary rule exit selling the same inventory collides with it: on spot the base is locked
    and the SELL is rejected, so `position_rule` is never cleared, no outcome is recorded, and
    the agent retries the same doomed sell every cycle while the position rides a stale stop. If
    it DID fill, the still-live bracket could later sell inventory we no longer hold.

    A `partially_filled` bracket counts as resting here (#446): its unfilled remainder is
    working at the exchange exactly like a `pending` bracket's whole size, so leaving it live
    reproduces the same base-locked rejection (or post-fill oversell) this function exists to
    prevent. Pre-#446 the partial case was caught only because a partial stayed `pending`.

    This lives in the executor rather than in `agent._handle_exits` so every SELL path gets it
    by construction rather than by each caller remembering: `execute` calls it for the rule
    exit, and `scale_out` calls it directly for the partial one (it runs `_run_order`, the
    pipeline BELOW `execute`, and bypassing this was exactly the defect #502 closed).

    Failing closed (refuse the exit) is right: an uncancellable bracket means
    we do not know what the exchange will do with that inventory, and adding a second order to
    that uncertainty is strictly worse than waiting a cycle.
    """
    rows: list[dict[str, Any]] = []
    for status in RESTING_STATUSES:
        rows.extend(repo.get_orders(mode="live", product_id=product_id, status=status))
    for row in sorted(rows, key=lambda r: r["id"]):
        if str(row["side"]).upper() != Side.SELL.value.upper():
            continue
        try:
            _cancel_at_exchange(broker, repo, row)
        except CancelPending:
            # NOT a failure, and logged at INFO so it does not read as one: the venue took the
            # cancel and settles it asynchronously. The exit still waits -- placing now would
            # commit inventory the venue may still hold -- but an operator reading this line
            # should see a cancel in flight, not a position at risk.
            log_event(
                logger,
                logging.INFO,
                "executor.bracket_cancel_pending",
                product=product_id,
                order_id=row["id"],
            )
            return False
        except CancelUnavailable:
            log_exception(
                logger,
                "executor.bracket_cancel_failed",
                product=product_id,
                order_id=row["id"],
            )
            return False
        repo.update_order(row["id"], status="canceled", updated_at=now_ts)
        log_event(
            logger,
            logging.INFO,
            "executor.resting_bracket_cleared",
            product=product_id,
            order_id=row["id"],
        )
    return True


def _is_dca_setup(context: dict[str, Any]) -> bool:
    return bool(context.get("no_stop")) or context.get("order_class") == "dca"


#: The actions `execute` (and `agent._paper_enter`, which sizes through the same
#: `_build_intent`) has a path for. Everything else is refused before sizing.
EXECUTABLE_ACTIONS: frozenset[Action] = frozenset({Action.ENTER, Action.EXIT})


class ActionNotExecutable(ValueError):
    """`_build_intent` was handed an action outside `EXECUTABLE_ACTIONS` (#857).

    Until `Action.REDUCE` existed, `_build_intent` read every non-ENTER action as an EXIT and
    sized a SELL of the WHOLE held position. A `REDUCE` taking that fall-through would turn a
    partial sleeve sale into a full exit, through the rule ENTER/EXIT path, with no sells window
    and no `sell_proposals` row -- the exact placement S1 forbids. A `REDUCE` is carried by a
    `strategy.reduction.Reduction`, never by a `Signal`, and its one executor is
    `executor.reduce` (plan P7), so reaching here with one is a programming error. It is refused
    loudly rather than mapped to `None`, which means "an EXIT with nothing open".
    """

    def __init__(self, action: Action) -> None:
        self.action = action
        super().__init__(
            f"{action.value} is not executable by execute(): only ENTER and EXIT are; "
            "a sleeve sale is a Reduction, and executor.reduce is its only path"
        )


class DcaSizeInvalid(Exception):
    """Raised by `_dca_budget` when `setup.context["size_usd"]` is PRESENT but not a usable
    amount (orchestrator ruling 2026-09-27, follow-up to #840).

    A `size_usd` that is merely ABSENT (the key missing, or explicitly `None`) means the rule
    left no opinion, and `config.dca.budget_usd` fills in exactly as it always has. But a rule
    that computed a size_usd of 0, negative, non-finite, or otherwise garbage HAD an opinion: it
    meant to buy less, or not at all. Falling back to the config in that case would spend MORE
    than the rule asked for, and a rule meant to buy less must never spend more. So this is not
    a fallback case -- it is a refusal, caught by `execute()` (live) and `agent._paper_enter`
    (paper), both of which skip the buy entirely rather than resize it. Carries the raw
    offending value so the caller can log/report it without re-deriving it.
    """

    def __init__(self, size_usd: Any) -> None:
        self.size_usd = size_usd
        super().__init__(f"invalid size_usd={size_usd!r}")


def _dca_budget(context: dict[str, Any], fallback: Decimal) -> tuple[Decimal, str]:
    """`(USD to spend, where it came from)` for a DCA setup -- `"rule"` or `"config"` (#840).

    The RULE's amount wins: `context["size_usd"]`, which `Dca.detect` computes as
    `budget_usd x (1 + dip bonus)`. `fallback` (the config's `dca.budget_usd`) is used ONLY when
    that key is ABSENT -- missing, or explicitly `None`. A size_usd that is PRESENT but not a
    positive, finite number raises `DcaSizeInvalid` instead of falling back (see that class's
    docstring for why): "positive" alone is not enough, since `Decimal('Infinity') > 0`, and an
    infinite `budget_usd` becomes an infinite `size_usd` with nothing raising
    (`commands/rules.py`'s non-finite-param check says why). A `bool` is an `int` to Python and
    is refused too -- `True` is not an amount of dollars.

    The fallback ITSELF is not checked here: a zero or negative config budget still reaches
    `sizing.dca_size` exactly as it always did, and the rails see whatever notional it yields.
    That is unchanged from before this ruling -- only a PRESENT, invalid `size_usd` newly skips
    instead of falling back.
    """
    size_usd = context.get("size_usd")
    if size_usd is None:
        return fallback, "config"
    if isinstance(size_usd, bool) or not isinstance(size_usd, Decimal | int | float):
        raise DcaSizeInvalid(size_usd)
    amount = Decimal(str(size_usd)) if isinstance(size_usd, float) else Decimal(size_usd)
    if not amount.is_finite() or amount <= 0:
        raise DcaSizeInvalid(size_usd)
    return amount, "rule"


def _stored_suspension(repo: Any) -> bool | None:
    """The stored `--suspended` brake: `True` (set), `False` (not set), `None` (unreadable).

    `True` iff the stored `withdrawals_enabled` is exactly `False`. No timestamp is read: the
    attestation no longer carries a TTL (#1010) because the VENUE is the source of truth for
    whether withdrawals work -- this flag is only the one-way brake that reduces capability.
    """
    try:
        return repo.get_state("withdrawals_enabled", default=None) is False
    except Exception:
        log_exception(logger, "executor.withdrawal_attestation_read_failed")
        return None


def manual_withdrawal_suspension(repo: Any) -> bool:
    """Display helper: is a manual suspension stored? An unreadable store reads as `False` here.

    NOT for the rail path: there, not knowing whether a suspension is stored is not evidence
    that none is, so `_withdrawal_capability` fails closed on an unreadable store itself.
    """
    return _stored_suspension(repo) is True


def _withdrawal_capability(broker: Any, repo: Any, product_id: str) -> tuple[bool | None, str]:
    """Rail 17's input: `(verdict, detail)` for whether `product_id` is withdrawable (§65.4).

    Read LIVE from the venue on every BUY -- never cached -- so a freeze takes effect on the very
    next order and its lifting on the next one after, the same posture rail 14 takes with the
    subscription record. The operator's manual suspension is checked first and wins without
    touching the venue.

    `True` means every requested wallet answered allowed; `False` means one answered disabled;
    `None` (UNKNOWN, which fails rail 17 closed) means the venue could not be asked or could not
    answer for the QUOTE leg. The requested wallets are the product's quote leg (what the order
    spends) and its base leg (what it acquires). A missing BASE wallet is normal -- the first
    buy of an asset the account has never held -- and does not decide; a missing QUOTE wallet is
    not, because then the account cannot be funded from a wallet we can verify.

    `detail` says why, for the veto message; it is `""` on a pass.
    """
    suspended = _stored_suspension(repo)
    if suspended is None:
        return None, "suspension state unreadable"
    if suspended:
        return False, "manual suspension (keel withdrawals attest --suspended)"

    reader = getattr(broker, "withdrawals_allowed", None)
    if reader is None:
        return None, "venue adapter cannot report withdrawals"

    quote = quote_currency_of(product_id)
    if not quote:
        return None, f"no quote currency in {product_id!r}"
    base = product_id.rpartition("-")[0].upper()
    currencies = [quote] if not base or base == quote else [quote, base]

    try:
        answers = reader(currencies)
    except Exception as exc:
        log_venue_failure(logger, "executor.withdrawal_read_failed", product=product_id)
        return None, f"venue unreadable: {type(exc).__name__}"

    if answers.get(quote) is None:
        return None, f"no {quote} wallet reported"
    for currency in currencies:
        if answers.get(currency) is False:
            return False, f"{currency} withdrawals disabled at venue"
    return True, ""


#: `agent_state` key prefix for a product's venue-declared `base_increment` (#516).
BASE_INCREMENT_PREFIX = "base_increment:"

#: How long a cached increment is trusted. Increments change rarely -- a venue re-scaling a
#: product is an announced event -- so this is long, and the cost of being wrong is bounded:
#: a stale increment is still a multiple the venue accepts unless it got FINER, and a finer one
#: only means we round a little more than needed. 7 days.
BASE_INCREMENT_TTL_SEC = 7 * 24 * 60 * 60


def _base_increment_for(
    broker: Any, repo: Repository, product_id: str, now_ts: int, *, force_refresh: bool = False
) -> Decimal | None:
    """The venue's finest acceptable `base_size` for `product_id`, cached, or `None` if unknown.

    `None` means UNKNOWN and, for a SELL, means "send the quantity unquantized" -- NOT "refuse".
    See `_order_spec`. This function therefore **never raises**: every failure path
    (no broker in paper mode, a venue error, a malformed or absent field) returns `None`, and the
    exit proceeds exactly as it did before #516.

    **The venue is asked for ONE product, and that is a change from how this read began (#524).**
    It called `list_products()` -- about 900 rows on Coinbase -- and cached exactly one of them,
    because `Repository.set_state` commits per call and caching all of them would have meant ~900
    fsyncs inside the order-placement path, the most latency-sensitive moment in the engine. The
    argument was sound and the shape was not: the port's `get_instrument` asks the venue for the
    product the caller actually wants, so there is no longer a catalogue to decline to cache.
    """
    key = f"{BASE_INCREMENT_PREFIX}{product_id}"
    cached = repo.get_state(key)
    if not force_refresh and isinstance(cached, dict):
        fetched_at = cached.get("fetched_at")
        raw = cached.get("increment")
        if isinstance(fetched_at, int) and now_ts - fetched_at < BASE_INCREMENT_TTL_SEC:
            return _coerce_increment(raw)

    # `force_refresh` skips the freshness check, never the record: a caller uses it when the
    # record is fresh but INCOMPLETE (`_price_increment_for`, for a record predating
    # `quote_increment`). Deleting the row first would be the shorter way to force a miss and the
    # wrong one -- a venue call that then fails would have thrown away a perfectly good
    # `base_increment` and put SELL sizes back on the wire unquantized, which is #513.

    if broker is None:
        # Paper mode passes no broker; expected, not an error (same reasoning as
        # `_fetch_available_quote`).
        return None
    try:
        instrument = broker.get_instrument(product_id)
    except Exception:
        # Every failure is the same answer here -- unknown, send the quantity unquantized, never
        # refuse the exit. `NotImplementedError` from an adapter that has not written the read
        # (keel-broker-alpaca) lands here too, and correctly: it is unknown to THIS deployment.
        log_venue_failure(logger, "executor.base_increment_fetch_failed", product=product_id)
        return None

    if instrument is None:
        return None
    increment = instrument.base_increment
    # Both increments ride ONE fetch and ONE cached record. Splitting them would double the
    # venue round-trips inside the order-placement path -- the latency the per-product read in
    # `get_instrument` exists to avoid -- for two fields of the same response (#802).
    # `quote_increment` is written ALWAYS, explicitly `None` when the venue reports none. The
    # key's PRESENCE is what tells `_price_increment_for` this record was written by a build that
    # knew to ask; writing it only when there is a value would make "venue has no tick"
    # indistinguishable from "record predates the field", and the two need opposite handling --
    # honour the first, refetch the second.
    record: dict[str, object] = {
        "increment": str(increment),
        "fetched_at": now_ts,
        "quote_increment": (
            None if instrument.quote_increment is None else str(instrument.quote_increment)
        ),
    }
    repo.set_state(key, record)
    # Through the same coercion the cached path uses, so a fresh answer and a cached one can
    # never disagree: `Instrument` refuses a non-positive increment but not an infinite one.
    return _coerce_increment(increment)


def _price_increment_for(
    broker: Any, repo: Repository, product_id: str, now_ts: int
) -> Decimal | None:
    """The venue's PRICE tick for `product_id`, or `None` if unknown -- never raises.

    Reads the record `_base_increment_for` writes, and warms it through that function on a miss
    so the two never issue separate fetches. `None` means UNKNOWN: prices go on the wire
    unrounded, exactly as they did before #802. That is deliberately NOT a refusal -- refusing
    here would leave a filled position with no stop at all, which is the outcome #799 documents.

    **A record that predates the field is a MISS, not an "unknown"** -- and the first cut of this
    function got that wrong. It treated the absent key as unknown and let the 7-day TTL run, so a
    deployment upgraded mid-TTL kept sending unrounded prices for up to a week, with the position
    the fix was cut for sitting unprotected the whole time (live, 2026-09-17: a record written 24
    hours earlier by the previous build counted as fresh, and the venue rejected the bracket
    exactly as it had before the upgrade).

    The two cases are distinguishable because the writer above always records the key, explicitly
    `None` when the venue reports no tick. So `quote_increment` **absent** means "written before
    anyone asked" -> refetch once; **present and null** means "the venue was asked and has none"
    -> honour it, and do NOT re-ask on every cycle, which would put a venue round-trip back into
    the order path this cache exists to keep out of it.

    A returned `None` still means UNKNOWN: prices go on the wire unrounded, exactly as they did
    before #802. That is deliberately NOT a refusal -- refusing here would leave a filled position
    with no stop at all, which is the outcome #799 documents.
    """
    key = f"{BASE_INCREMENT_PREFIX}{product_id}"
    cached = repo.get_state(key)
    if isinstance(cached, dict) and "quote_increment" in cached:
        fetched_at = cached.get("fetched_at")
        if isinstance(fetched_at, int) and now_ts - fetched_at < BASE_INCREMENT_TTL_SEC:
            return _coerce_increment(cached.get("quote_increment"))

    _base_increment_for(broker, repo, product_id, now_ts, force_refresh=True)
    refreshed = repo.get_state(key)
    if isinstance(refreshed, dict):
        return _coerce_increment(refreshed.get("quote_increment"))
    return None


def _coerce_increment(raw: object) -> Decimal | None:
    """A positive, FINITE `Decimal` from the venue's string, or `None` -- never raises.

    Finite first, and the order matters twice over. `Infinity > 0` is true, and an infinite
    increment then raises `decimal.InvalidOperation` inside `quantize_down` -- an
    `ArithmeticError`, not a `ValueError` -- which is the #799 shape: a bracket leg raising after
    the entry filled. And `NaN > 0` does not answer at all: it RAISES, which broke this function's
    own "never raises" contract. A degenerate increment is UNKNOWN, like a missing one.
    """
    if raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation, TypeError, ValueError:
        return None
    return value if value.is_finite() and value > 0 else None


def _fetch_available_quote(broker: Any, quote_currency: str | None) -> Decimal | None:
    """Live available balance of `quote_currency`, from the port's `get_balances()`.

    `quote_currency` is the **product's own settlement leg** (`BTC-USD` -> `USD`), not
    `config.quote_currency`: the currency an order spends is a property of the product. Checking
    the configured currency instead could report a healthy balance for a currency the order never
    touches, letting rail 13 PASS an order the account cannot fund -- precisely the "never draw
    from a linked bank/ACH source" case the rail exists to prevent.

    `None` on any failure -- a broker error, a malformed response, an unresolvable product id, or
    simply no account for that currency -- so rail 13 fails closed rather than guessing. This is
    the one broker call `execute()` makes *before* `guards.check` runs: it's an input the rail
    needs, not itself something the guard gate protects (no funds move, no order is placed).
    """
    if not quote_currency:
        return None
    if broker is None:
        # Paper mode passes no broker. That is not an error and must not be logged as one --
        # an ERROR per paper entry would fill the operator's log with noise about a condition
        # that is expected and already handled (rail 13 is skipped offline).
        return None
    try:
        balances = broker.get_balances()
    except Exception:
        # `log_venue_failure`, not `log_exception`: an unreachable venue outside a trade cycle
        # is a dashboard balance refresh on a sleeping laptop, and this line is the SECOND
        # record for that one failure (`cb_client.get_balances` logs it first) -- two full
        # tracebacks per poll, every 30s, for as long as the machine is offline. Inside a cycle
        # it escalates back to ERROR on its own: there it means rail 13 failed closed and an
        # order did not go out. Kept as its own event rather than dropped because it carries
        # `quote_currency`, and because a non-Coinbase broker may not log anything itself.
        log_venue_failure(logger, "executor.quote_fetch_failed", quote_currency=quote_currency)
        return None

    # ONE shape, since #524. This probed for two -- a dict key or an attribute, `currency` or
    # `.currency`, `available_balance` or `.available_balance` -- because it did not know whether
    # it held the pre-port `CoinbaseClient` or a port adapter. `CoinbaseClient.get_balances` now
    # answers in the port's `Balance` type as well, so there is one question and one answer, and
    # the fork that existed only to bridge them is gone.
    for balance in balances or []:
        if balance.currency.upper() == quote_currency.upper():
            return balance.available

    return None


def _fetch_quote_balance_pair(broker: Any, currency: str) -> tuple[Decimal | None, Decimal | None]:
    """Live `(available, total)` for `currency`, from the port's `get_balances()` (#719).

    A SIBLING of `_fetch_available_quote`, not a refactor of it. That function is rail 13's
    input -- its every-failure-is-`None` contract is called out as pinned byte-identical, its
    tests are the load-bearing guard, and duplicating its dozen lines here is cheaper than
    risking it. This one exists because the write site that persists a cycle's OBSERVED balance
    (`agent._mark_to_market_parts`, called from the live branch of `agent.run_once`) needs
    `Balance.total` too -- the field `_fetch_available_quote` reads off `Balance` and discards.

    `(None, None)` when the broker is `None` (paper has no venue to observe -- same reasoning as
    `_fetch_available_quote`), on any exception fetching balances, or when `currency` has no
    matching account: the same three fail-closed cases, because this reads the same endpoint the
    same way. Once a `Balance` IS matched, whatever it reports for either leg passes straight
    through, `None` included -- a venue can genuinely answer one side and not the other, and this
    function's job is to relay that observation, never to invent a value for the side it did
    not see.

    Not reachable through a conforming adapter TODAY: `Balance.available` and
    `Balance.total` are both non-optional at the port, so a real broker answers both legs
    or neither. The relay is written this way for the duck-typed case (`broker` is `Any`
    here) and for the day the port widens -- not because any shipped venue does it.
    """
    if not currency:
        return (None, None)
    if broker is None:
        # Paper mode passes no broker. Not an error, and not logged as one -- see
        # `_fetch_available_quote`'s identical guard.
        return (None, None)
    try:
        balances = broker.get_balances()
    except Exception:
        log_venue_failure(logger, "executor.balance_pair_fetch_failed", quote_currency=currency)
        return (None, None)

    for balance in balances or []:
        if balance.currency.upper() == currency.upper():
            # `getattr` on `total`, not attribute access. `broker` is `Any` at this seam and
            # brokers are plugins: a balance object carrying `currency`/`available` but no
            # `total` is answerable by `_fetch_available_quote` and would raise `AttributeError`
            # here -- and this runs inside `_mark_to_market_parts` on the live cycle, so the
            # raise would abort the cycle BEFORE order placement. A diagnostic read must not be
            # able to do that; the missing leg is simply not observed.
            return (balance.available, getattr(balance, "total", None))

    return (None, None)


#: `agent_state` key prefix for a recorded divergence between keel's ledger and the venue's own
#: holding (#667). Written whenever a SELL is clamped, read by `keel doctor` -- the drift is a
#: fact about the ACCOUNT, so it outlives the order that discovered it and must not live only in
#: a log line an operator has to know to grep for.
BALANCE_DRIFT_PREFIX = "balance_drift:"


def _held_base(broker: Any, product_id: str) -> Decimal | None:
    """What the venue says the account HOLDS of `product_id`'s base leg, or `None` if unknown.

    ⚠️ **`Balance.total`, never `Balance.available`, and this is the load-bearing line of #667.**
    `available` excludes base committed to resting orders, and keel's own protective bracket
    commits the ENTIRE position -- so for exactly the products keel is protecting, `available`
    reads ~0. Clamping or vetoing on that number would refuse every stop roll and every exit
    keel has ever placed, which is the one outcome worse than the oversell being fixed here.
    `total` is `available + hold` on the venue that trades live (see the coinbase adapter), and
    ownership -- not encumbrance -- is what *bay' ma la yamlik* asks about.

    The STRICT parse, unlike `guards._asset`: this string is matched against the venue's own
    currency code, and a loose reduction of a futures id (`ADA-28AUG26-CDE` -> `ADA`) would match
    a real balance for an instrument rail 19 refuses. A product id that is not a spot pair has no
    base balance to read, and says so by returning `None`.

    Never raises -- every failure is the same answer, UNKNOWN, which does not veto and does not
    clamp (rail 21, `_clamp_to_held`). An exit must not become less likely to go out because a
    balance endpoint was slow.
    """
    parsed = parse_spot_product_id(product_id)
    if parsed is None:
        return None
    base = parsed[0]
    if broker is None:
        # Paper mode passes no broker; expected, not an error -- the same reasoning
        # `_fetch_available_quote` and `_base_increment_for` both record.
        return None
    try:
        balances = broker.get_balances()
    except Exception:
        log_venue_failure(logger, "executor.held_base_fetch_failed", product=product_id)
        return None
    for balance in balances or []:
        if balance.currency.upper() == base.upper():
            return balance.total
    # No account row for this currency at all. Deliberately UNKNOWN rather than zero: a venue
    # that omits empty accounts and a venue that reports `0` are saying different things, and
    # only the second is an affirmative statement about the holding. Rail 21 vetoes on the
    # second; guessing it from the first would refuse exits on a venue whose only fault is a
    # sparse response.
    return None


def _clamp_to_held(
    qty: Decimal, held: Decimal | None, repo: Repository, product_id: str, now_ts: int
) -> Decimal:
    """`qty`, reduced to what the account actually holds. Never raises, never RAISES the quantity.

    Three inputs, three answers, and the asymmetry is the point:

    | venue says | answer |
    |---|---|
    | unknown (`None`) | `qty` unchanged -- an unreadable balance must not strand an exit |
    | at least `qty` | `qty` unchanged -- never rounds UP to the balance |
    | less than `qty` | the holding -- sell what is there, not what the ledger remembers |

    A zero-or-less holding is deliberately NOT clamped to zero and NOT refused here: rail 21
    owns that refusal, so it arrives as a `GuardResult` violation with an audit trail like every
    other veto, instead of as a malformed zero-size order or a second refusal path in the sizing
    code. This function's job is to shrink a real order, not to decide there is no order.

    **Why the ledger drifts, which is the whole of #667.** A venue that takes its taker fee out
    of the received base leaves 0.9985 where the order said 1.0000; a partial fill leaves less
    still, and `orders.filled_quantity` is only written when the venue's post-fill status was
    observable; an operator who moves coins out of the account tells keel nothing at all. Each
    one makes the ledger say more than the account holds, and a SELL sized from the ledger then
    asks the venue for base that is not there. On a cash account that is a rejected exit; on a
    margin-enabled account (#666) the venue fills the difference by opening a short -- *bay' ma
    la yamlik* arrived at by arithmetic rather than by anyone's intent.

    Clamping is NOT the auto-resize `_record_observed_fill_quantity` declines to do, and the
    distinction matters because that refusal is well argued and still stands. What it refuses is
    CANCELLING A PROTECTIVE ORDER on the strength of a settling snapshot. This cancels nothing.
    It only declines to ask for more than is there, which is the one thing no snapshot ambiguity
    can make wrong: whatever the true holding turns out to be, it is not larger than the
    venue's own report of it plus keel's own hold.
    """
    if held is None or held <= 0 or qty <= held:
        return qty
    log_event(
        logger,
        logging.WARNING,
        "executor.sell_clamped_to_held",
        product=product_id,
        ordered=str(qty),
        held=str(held),
        drift=str(qty - held),
        detail=(
            "keel's ledger expected more base than the venue reports holding -- the SELL is "
            "reduced to the held quantity. Fee taken in the base asset, a partial fill the "
            "venue never reported, or an out-of-band transfer; reconcile the position"
        ),
    )
    repo.set_state(
        f"{BALANCE_DRIFT_PREFIX}{product_id}",
        {"ordered": str(qty), "held": str(held), "drift": str(qty - held), "observed_at": now_ts},
    )
    return held


def _clamped_sell_qty(
    broker: Any, repo: Repository, product_id: str, qty: Decimal, now_ts: int
) -> tuple[Decimal, Decimal | None]:
    """`(quantity to sell, what the venue says is held)` -- the one entry point every SELL uses.

    Returned as a pair because both halves travel onward and they answer different questions:
    the clamped quantity sizes the order, and the raw holding rides on the intent for rail 21,
    which refuses the case the clamp deliberately will not (see `_clamp_to_held`).
    """
    held = _held_base(broker, product_id)
    return _clamp_to_held(qty, held, repo, product_id, now_ts), held


def _build_intent(
    signal: Signal,
    broker: Any,
    repo: Repository,
    config: Config,
    now_ts: int,
    equity_override: Decimal | None = None,
) -> OrderIntent | None:
    """Size `signal` into an `OrderIntent`, or `None` for an EXIT with nothing open to sell.

    `equity_override`, when given, replaces `config.caps.max_exposure_usd` as the equity input
    to fixed-fractional sizing on the ENTER/non-DCA path -- used by the paper-trading enter path
    (Task 6) to size off the paper account's real equity instead of the live exposure cap. `None`
    (the default) preserves the live-path behavior exactly.

    Raises `ActionNotExecutable` for any action outside `EXECUTABLE_ACTIONS`, BEFORE anything is
    read: the EXIT branch below is reached only by an actual `EXIT`, never by fall-through.
    """
    if signal.action not in EXECUTABLE_ACTIONS:
        raise ActionNotExecutable(signal.action)
    if signal.action == Action.ENTER:
        setup = signal.setup
        if setup is None:
            raise ValueError("execute: an ENTER signal must carry a setup to size an order from")

        is_dca = _is_dca_setup(setup.context)
        if is_dca:
            # CAREFUL: DCA is sized from the RULE's amount -- `setup.context["size_usd"]`, which
            # `Dca.detect` computes from the rule's own `budget_usd` -- and the config's
            # `dca.budget_usd` is only the FALLBACK for a setup whose `size_usd` is ABSENT
            # (#840). This reverses the earlier design, where live always spent the config value
            # on the grounds that "the config is the operator-facing dial and a rule row is not
            # reviewed on every deploy". Paper sizes through this same function, and the account
            # sim (`sim/portfolio_sim.py`) shares `_dca_budget` too, so all three agree. Which
            # source sized the order is logged (`executor.dca_sized`), because a fallback means a
            # setup arrived without the rule's number and deserves a look. The rails are
            # unchanged: `notional` below is computed from this qty, so rail 14 and every other
            # guard see the smaller, real order.
            #
            # A `size_usd` that is PRESENT but not usable (0, negative, non-finite, a bool, or
            # not a number) does NOT fall back to the config either (orchestrator ruling
            # 2026-09-27): `_dca_budget` raises `DcaSizeInvalid`, which propagates out of this
            # function and is caught by `execute()`, which skips the buy entirely -- no order,
            # no broker call. A rule meant to buy less must never spend more, and falling back
            # to a config value the rule never referenced would do exactly that.
            budget, source = _dca_budget(setup.context, config.dca.budget_usd)
            log_event(
                logger,
                logging.INFO if source == "rule" else logging.WARNING,
                "executor.dca_sized",
                product=signal.product_id,
                rule=signal.rule_name,
                rule_id=signal.rule_id,
                source=source,
                budget_usd=str(budget),
            )
            qty = sizing.dca_size(budget, setup.entry)
            stop = None
        else:
            equity = (
                equity_override if equity_override is not None else config.caps.max_exposure_usd
            )
            qty = sizing.size(equity, config.risk_pct, setup.entry, setup.stop)
            stop = setup.stop

        # The PRODUCT's quote leg -- what this order actually spends.
        available_quote = _fetch_available_quote(broker, quote_currency_of(signal.product_id))
        # Live only: paper passes no broker and rail 17 is skipped offline, so there is nothing
        # to ask. The read is per BUY and never cached (see `_withdrawal_capability`).
        if broker is None:
            withdrawals, withdrawals_detail = None, "no venue read (offline)"
        else:
            withdrawals, withdrawals_detail = _withdrawal_capability(
                broker, repo, signal.product_id
            )
            log_event(
                logger,
                logging.INFO if withdrawals else logging.WARNING,
                "executor.withdrawal_capability",
                product=signal.product_id,
                verdict=withdrawals,
                detail=withdrawals_detail,
            )

        return OrderIntent(
            product_id=signal.product_id,
            side=Side.BUY,
            qty=qty,
            entry=setup.entry,
            stop=stop,
            notional=sizing.spend(qty, setup.entry),
            is_dca=is_dca,
            rule_kind=signal.rule_name,
            rule_id=signal.rule_id,
            available_quote=available_quote,
            withdrawals_enabled=withdrawals,
            withdrawals_detail=withdrawals_detail,
        )

    # EXIT: sell the currently held position, reconstructed from the orders audit log.
    qty, avg_cost = _held_position(repo, signal.product_id)
    if qty <= 0:
        return None

    entry = signal.setup.entry if signal.setup is not None else avg_cost
    # #667. `qty` above is what the ORDERS AUDIT LOG says is held; this is what the VENUE says.
    # They diverge through fees taken in the base asset, partial fills the venue never reported,
    # and out-of-band transfers -- and the ledger is the one that runs high.
    qty, held = _clamped_sell_qty(broker, repo, signal.product_id, qty, now_ts)
    return OrderIntent(
        product_id=signal.product_id,
        side=Side.SELL,
        qty=qty,
        entry=entry,
        stop=None,
        notional=sizing.spend(qty, entry),
        is_dca=False,
        rule_kind=signal.rule_name,
        rule_id=signal.rule_id,
        # #516. Fetched here, like `available_quote` above, so `_order_spec` stays a
        # pure function of the intent. `None` is fine and means "send unquantized".
        base_increment=_base_increment_for(broker, repo, signal.product_id, now_ts),
        available_base=held,
        # #1028: the one SELL rail 2 does not gate -- see `OrderIntent.is_rule_exit`.
        is_rule_exit=True,
    )


def _held_position(repo: Repository, product_id: str) -> tuple[Decimal, Decimal]:
    """Net held qty + average cost basis for `product_id`, from filled live orders.

    Each row counts what the venue DELIVERED (`filled_quantity`) when it said, the ordered `qty`
    otherwise (#900) -- the reading `sleeve.orders_qty` and `guards._open_exposure_by_asset`
    share. A quote-sized BUY receives the fee's worth of base less than it ordered, and an exit
    sized from the ordered figure would ask the venue for base it never delivered."""
    buy_qty = Decimal("0")
    buy_cost = Decimal("0")
    sell_qty = Decimal("0")
    for order in repo.get_orders(mode="live", product_id=product_id, status="filled"):
        price = order.get("actual_fill") or order.get("limit_price") or order.get("expected_fill")
        qty = order.get("filled_quantity") or order["qty"] or Decimal("0")
        if order["side"] == Side.BUY.value:
            buy_qty += qty
            buy_cost += qty * (price or Decimal("0"))
        elif order["side"] == Side.SELL.value:
            sell_qty += qty

    net_qty = buy_qty - sell_qty
    avg_cost = (buy_cost / buy_qty) if buy_qty > 0 else Decimal("0")
    return (net_qty if net_qty > 0 else Decimal("0")), avg_cost


# -- shared guard -> preview -> confirm/autonomous -> place -> log pipeline ------------------------


# -- #233: the venue's half of the trade-scope record ------------------------------------------
#
# `keel scope attest` is the operator's writer. These two functions are the VENUE's, and they are
# the reason the record can ever correct itself. Before them this module stood exactly where
# venue truth arrived and threw it away: a `place_order` failure was `log_exception` + re-raise,
# recorded nowhere, so a confidently wrong attestation stayed wrong forever and the next cycle
# could not tell a read-only credential from a healthy venue. That was the 2026-08-19 incident's
# real cost -- not the 403 itself, which moved no money, but that nothing wrote it down.
#
# Both are reached ONLY from `_run_order`, which is the live path by construction (`_order_row`
# hardcodes `mode="live"`; paper fills synthetically through `_paper_enter` and never previews or
# places). So there is no mode check here: a paper fill cannot reach these lines to record a
# confirmation the venue never gave.

#: How much of a venue's refusal survives into `venue_trade_scopes.refuted_reason`.
#:
#: The message is the venue's own words and is printed to a terminal by `doctor` and
#: `keel scope show`. Robinhood's is one sentence and Coinbase's is a short JSON object, but a
#: venue answering a 403 with an HTML error page is an ordinary thing for a venue to do, and a
#: page in this column would be a page in that output. Truncated, and MARKED truncated with an
#: ellipsis, so nobody reads the cut as the venue's complete answer.
_REFUTED_REASON_MAX = 500


def _trade_scope_venue() -> str:
    """The venue key both writers and rail 20 agree on.

    Identical to rail 20's own `current_venue() or DEFAULT_VENUE` (`guards.py`), and that
    identity is load-bearing rather than tidy: a writer keyed differently from the reader would
    refute a venue that refused nothing while leaving the venue that did refuse still permitted
    -- wrong in both directions at once, and silent in both.
    """
    return current_venue() or guards.DEFAULT_VENUE


def _record_trade_scope_confirmed(repo: Repository, now_ts: int) -> None:
    """The venue proved this credential can trade, by accepting a placement.

    Stronger evidence than the attestation it replaces, because the venue supplied it. Every
    accepted live placement re-confirms, which is why this record needs no TTL: the subscription
    record expires on a clock because nothing observes it, and this one is observed by every
    order that lands.

    `attested_scope`/`attested_ts` and the refusal history are carried FORWARD unchanged.
    Confirmation is a new fact, not a reset: what a human claimed and what a previous credential
    on this venue once did are both still true, and `doctor` renders both. `apply_scope_attest`
    carries the same fields forward in the other direction for the same reason.

    `credential_fingerprint` (#633) is the ONE exception to "carry forward": it is stamped with
    the CURRENT credential's fingerprint, replacing whatever was there. Unlike `attested_scope`
    or the refusal history, a fingerprint is not a fact about the past that should survive
    untouched -- it is a NEW fact about which credential just produced THIS evidence, and this
    placement is proof about the credential that placed it, not about whichever one an earlier
    write happened to be stamped with. `current_credential_fingerprint` never raises, so this
    call needs no guard the way the refute path's write does.
    """
    venue = _trade_scope_venue()
    existing = repo.get_venue_trade_scope(venue)
    repo.upsert_venue_trade_scope(
        VenueTradeScope(
            venue=venue,
            state=TradeScopeState.CONFIRMED,
            attested_scope=existing.attested_scope if existing is not None else None,
            attested_ts=existing.attested_ts if existing is not None else None,
            confirmed_ts=now_ts,
            refuted_ts=existing.refuted_ts if existing is not None else None,
            refuted_reason=existing.refuted_reason if existing is not None else None,
            credential_fingerprint=current_credential_fingerprint(venue),
        )
    )


def _record_trade_scope_refuted(repo: Repository, reason: str, now_ts: int) -> None:
    """The venue refused a placement on permission grounds. Rail 20 vetoes live ENTRIES on this
    venue from here until a human re-attests at a terminal.

    **"Until a human" is literal, and it is the confirm side that has to keep it true.** Nothing
    on the SELL side of this pipeline can clear this row -- exits, brackets, scale-outs and stop
    rolls all run through `_run_order` on a credential rail 20 never gated, and `_manage_stops`
    walks it every cycle on any open position, so a confirmation from any of them would erase the
    venue's own refusal unattended within hours. `_run_order` therefore confirms only from a BUY.
    The one path that CAN move this row forward automatically is a successful live ENTRY, and
    rail 20 refuses to let an entry be placed while this row stands -- so the loop is closed:
    a refutation is cleared by `keel scope attest`, or not at all.

    ⚠️ **Only ever called for a `TradeScopeDenied`.** Every adapter that raises it has already
    narrowed to that venue's observed permission refusal, and everything else -- a 5xx, a
    timeout, a 429, a 401, an unparseable body -- reaches `_run_order` as a plain exception and
    never arrives here. That is the single most important property of this PR: this write LATCHES,
    and a transient network failure that latched it would take a healthy live deployment off the
    market and require an operator at a terminal to restore it. A missed refusal costs one more
    refused order; a false one costs an outage.

    `attested_scope`/`attested_ts` and any earlier `confirmed_ts` survive, so `doctor` can say
    the sentence that actually helps -- "you attested this for trading and the venue then refused
    it" -- rather than presenting a bare refusal with no history behind it.

    `credential_fingerprint` (#633) is stamped with the CURRENT credential's fingerprint, same as
    the confirm side and for the same reason: this refusal is evidence about whichever credential
    the venue just refused, not about whatever fingerprint an earlier write happened to carry.
    `current_credential_fingerprint` never raises -- `_try_record_trade_scope_refuted`'s own
    reasoning applies here too: losing the venue's REFUSAL to a fingerprinting error would be
    strictly worse than writing a `None` fingerprint alongside it, and this function never has to
    choose between the two.
    """
    venue = _trade_scope_venue()
    existing = repo.get_venue_trade_scope(venue)
    if len(reason) > _REFUTED_REASON_MAX:
        reason = reason[: _REFUTED_REASON_MAX - 3] + "..."
    repo.upsert_venue_trade_scope(
        VenueTradeScope(
            venue=venue,
            state=TradeScopeState.REFUTED,
            attested_scope=existing.attested_scope if existing is not None else None,
            attested_ts=existing.attested_ts if existing is not None else None,
            confirmed_ts=existing.confirmed_ts if existing is not None else None,
            refuted_ts=now_ts,
            refuted_reason=reason,
            credential_fingerprint=current_credential_fingerprint(venue),
        )
    )


def _try_record_trade_scope_refuted(
    repo: Repository, reason: str, now_ts: int, intent: OrderIntent, order_id: int | None
) -> None:
    """`_record_trade_scope_refuted`, but a failed WRITE must never replace the venue's REFUSAL.

    Without this, a `sqlite3.OperationalError` raised while recording the refusal would propagate
    in place of the `TradeScopeDenied` the caller is in the middle of re-raising -- so the one
    signal an operator needs ("the venue says this credential may not trade") would be swapped
    for a database error, and the ERROR log below would never fire either.

    Failing to record costs one repeated refusal next cycle, which is exactly the pre-#233
    behaviour and survivable. Losing the venue's answer is not.
    """
    try:
        _record_trade_scope_refuted(repo, reason, now_ts)
    except Exception:
        log_exception(
            logger,
            "executor.trade_scope_refute_write_failed",
            product=intent.product_id,
            venue=_trade_scope_venue(),
            order_id=order_id,
        )


def _log_trade_scope_refusal(intent: OrderIntent, order_id: int | None) -> None:
    """The refusal, once, at ERROR with the traceback.

    ERROR because this is the event an operator greps for when entries stop: rail 20 will veto
    every live entry on this venue from the next cycle, and the reason must not be filed at INFO
    among the ordinary vetoes it causes.
    """
    log_exception(
        logger,
        "executor.trade_scope_refuted",
        product=intent.product_id,
        side=intent.side,
        venue=_trade_scope_venue(),
        order_id=order_id,
    )


def _run_order(
    intent: OrderIntent,
    broker: Any,
    repo: Repository,
    config: Config,
    mode: str,
    confirm_fn: ConfirmFn | None,
    now_ts: int,
    spec: OrderSpec | None = None,
) -> ExecutionResult:
    guard_result = guards.check(intent, repo, config, now_ts)
    if not guard_result.ok:
        log_event(
            logger,
            logging.INFO,
            "executor.order_vetoed",
            product=intent.product_id,
            side=intent.side,
            violations=guard_result.violations,
        )
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=guard_result.violations,
            preview=None,
            reason="vetoed by guards: " + "; ".join(guard_result.violations),
        )

    if spec is None:
        # A size that cannot be expressed in the venue's units REFUSES THIS ORDER, and refuses
        # only this order (#513). `agent.run_once` does not wrap its `executor.execute` call, so
        # letting `SizePrecisionUnavailable` escape here would abort the whole cycle and skip
        # every product after this one -- turning a single unserialisable order into a silent
        # outage. Refuse-and-log is what every other unknown in this engine does; a raise here
        # would be the one that behaves differently.
        try:
            spec = _order_spec(intent)
        except SizePrecisionUnavailable as exc:
            log_event(
                logger,
                logging.WARNING,
                "executor.size_precision_unavailable",
                product=intent.product_id,
                side=intent.side,
                notional=str(intent.notional),
                detail=str(exc),
            )
            return ExecutionResult(
                placed=False,
                order_id=None,
                vetoed_by=[],
                preview=None,
                reason=f"size precision unavailable: {exc}",
            )
    try:
        preview = broker.preview_order(spec)
    except TradeScopeDenied as exc:
        # #233. Coinbase's preview IS a trade-scoped venue call, and this deployment's venue is
        # coinbase -- a credential with View but not Trade is refused HERE and never reaches
        # `place_order`. Handling only placement would leave the record's second writer
        # unreachable on the one venue that trades live.
        _try_record_trade_scope_refuted(repo, str(exc), now_ts, intent, None)
        _log_trade_scope_refusal(intent, None)
        raise
    except Exception:
        log_exception(
            logger, "executor.preview_failed", product=intent.product_id, side=intent.side
        )
        raise
    log_event(
        logger,
        logging.INFO,
        "executor.order_previewed",
        product=intent.product_id,
        side=intent.side,
        notional=intent.notional,
        mode=mode,
    )

    # #260: ROUTING AN ENTRY AS MARKET OVERRIDES WHATEVER CONDITION THE RULE ENCODED IN ITS
    # ENTRY PRICE. That is deliberate twice over. It is the behavior #258's faithful-engine
    # decision pinned -- live and the simulator agree that every signal becomes an immediate
    # market order, and the rule's own entry is recorded as `expected_fill` and then not used
    # to execute. And it is deliberately unchanged here, because #260's full remediation
    # (resting limit/stop orders, reconciliation across cycles, a cancel/replace policy) is
    # deferred until a price-conditional rule earns it -- the only rule whose entry currently
    # encodes a condition (`pullback_continuation`) is independently measured dead, and
    # upgrading money-moving order routing to rescue it is a bad trade. What is NOT deferred
    # is visibility: the landmine is the NEXT rule, which would be silently mis-executed the
    # same way. So the moment the venue's own book -- the `best_ask` in the preview just
    # fetched, no extra call -- says the intended entry is materially off the market, say so
    # at WARNING, before the confirm gate and before placement.
    _warn_if_market_routing_overrides_entry(intent, preview, spec)

    # #350: THE ROUTING-TIME MAX-SPREAD ENTRY GATE. A live BUY whose book -- read from the
    # same preview the warning above just consumed -- is too wide (or unreadable) is refused
    # HERE, before the confirm gate and before placement. See `_entry_spread_gate` for the
    # full rationale; the ordering (warning first, gate second) is deliberate and pinned by
    # #332's tests.
    spread_refusal = _entry_spread_gate(intent, preview, config.execution.max_entry_spread_pct)
    if spread_refusal is not None:
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[spread_refusal.veto],
            preview=preview,
            reason=spread_refusal.reason,
        )

    if mode == "confirm":
        approved = confirm_fn(preview) if confirm_fn is not None else False
        if not approved:
            log_event(
                logger,
                logging.INFO,
                "executor.confirm_declined",
                product=intent.product_id,
                side=intent.side,
                confirm_fn_present=confirm_fn is not None,
                approved=approved,
            )
            return ExecutionResult(
                placed=False,
                order_id=None,
                vetoed_by=[],
                preview=preview,
                reason="rejected at confirm gate",
            )
    elif mode != "autonomous":
        raise ValueError(f"execute: unknown mode {mode!r} -- must be 'confirm' or 'autonomous'")

    order_id = repo.insert_order(_order_row(intent, mode, now_ts, preview))

    try:
        place_result = broker.place_order(spec)
    except TradeScopeDenied as exc:
        # #233's whole point: the venue has just falsified the record, and this is the only place
        # in the engine that hears it.
        #
        # Written BEFORE the re-raise, and that ordering is the whole mechanism. NOTHING upstream
        # catches this except `place_bracket` for the bracket leg specifically (#799, R5): its
        # dedicated `TradeScopeDenied` handler (#945) and broad `Exception` handler around this
        # same call swallow the re-raise on purpose, already having read this write via
        # `_try_record_trade_scope_refuted` before doing so, so nothing is lost by the catch.
        # Every OTHER caller is unguarded -- `agent.run_once`
        # does not wrap `executor.execute`, and neither does the `run_loop` above it, so the
        # exception leaves the process. (#233's design says a "cycle-survival handler" catches
        # it -- that handler is `_manage_stops`' per-tranche one, which this path does not pass
        # through. Verified against `agent.py`.) A write deferred to a caller would therefore
        # never happen at all, which is precisely the state before this PR: the venue answered
        # and nothing wrote it down.
        #
        # For every OTHER caller the refusal still aborts the cycle, exactly as every other
        # placement failure has always done -- deliberately unchanged here. But it now aborts it
        # ONCE: the row this writes means the next cycle is vetoed cleanly by rail 20, with the
        # venue's own words in `doctor`, instead of walking into the same refusal again every
        # day. For the bracket leg specifically, `place_bracket`'s catch means the cycle is NOT
        # aborted -- the entry it already filled is not lost -- and the position downgrades to
        # `unbracketed` instead (see `place_bracket`'s docstring).
        _try_record_trade_scope_refuted(repo, str(exc), now_ts, intent, order_id)
        _log_trade_scope_refusal(intent, order_id)
        raise
    except Exception:
        log_exception(
            logger,
            "executor.place_failed",
            product=intent.product_id,
            side=intent.side,
            order_id=order_id,
        )
        raise
    success = place_result.success
    status = _initial_status(spec) if success else "rejected"
    # `fee` was previously left NULL forever: nothing else in the live path ever wrote it, so
    # `streak.record_closed_trade` was always handed `fees=0` and every `pnl_net` was GROSS.
    # That defeats rail 16 precisely where it matters -- fees dominate small moves, so a trade
    # that is up gross and down net was recorded as a WIN and reset the loss counter.
    #
    # The PREVIEWED commission, and `actual_fill` the EXPECTED price -- the only figures
    # available at placement time. Both are upgraded to the exchange's observed values a few
    # lines below (`_upgrade_to_observed_economics`) for an immediate fill, and by
    # `execution.reconcile` for an order that fills later. These remain the fallback when the
    # status endpoint is unavailable.
    fee = preview.est_fee
    repo.update_order(
        order_id,
        status=status,
        actual_fill=intent.entry if status == "filled" else None,
        fee=fee if status == "filled" else None,
        # The venue's own id for this order, which is what `_native_order_id` reads back to
        # cancel it. It was `json.dumps(place_result)` -- the whole pre-port response dict -- and
        # the id was dug out of that blob afterwards. `PlaceResult.broker_order_id` names it
        # directly, so the column now stores the one field anything ever read from it.
        raw_response=json.dumps({"order_id": place_result.broker_order_id}),
        # #715: the id the adapter actually SENT the venue for this attempt (`PlaceResult`'s own
        # docstring names the distinction from `broker_order_id` above), recorded whether or not
        # the venue accepted the order -- see `status`/`success` above, computed before this call
        # and unaffected by it. `None` when the adapter never populated it, never a guessed or
        # empty-string value.
        client_order_id=place_result.client_order_id,
        updated_at=now_ts,
    )

    # #233. AFTER `update_order`: the order row is the audit record of money that moved and is
    # written first; the scope record is metadata about the credential that moved it.
    #
    # TWO gates, and the second one is a safety property rather than a nicety.
    #
    # `success`, not merely "no exception": `PlaceResult(success=False)` is the venue refusing
    # THIS ORDER -- no funds, a size out of band -- which proves nothing about permissions.
    #
    # `intent.side == Side.BUY`, spelled exactly as rail 20's own `is_buy`, because THIS PIPELINE
    # IS SHARED. `_run_order` serves entries, exits, brackets, scale-outs and stop rolls, and
    # rail 20 gates only entries -- so every SELL-side path here reaches the venue on a credential
    # the rail would have refused an ENTRY on. Confirming from one of those would let the engine
    # clear its own safety latch with nobody in the loop: a venue that REFUSED a placement, or a
    # credential an operator deliberately attested `--read-only` (ungated precisely because it
    # only ever REDUCES capability), would be silently promoted back to CONFIRMED by the next
    # successful exit -- and `_manage_stops` rolls a stop through here EVERY CYCLE on any open
    # position, so "the next successful exit" is hours away, not hypothetical.
    #
    # It is also simply what the record means. `may_place_live_entry` is the question; a
    # successful SELL is evidence about SELL scope and says nothing about BUY scope. Reading it
    # as proof is a category error that happens to unlatch the safety state.
    if success and intent.side == Side.BUY:
        # Unguarded, this would abort the cycle AFTER a live fill and BEFORE the caller places
        # the protective bracket -- a locked database costing a real position its stop. Every
        # other write on this path is an audit record of money that moved; this one is metadata
        # about the credential that moved it, and metadata must never outrank a bracket.
        try:
            _record_trade_scope_confirmed(repo, now_ts)
        except Exception:
            log_exception(
                logger,
                "executor.trade_scope_confirm_write_failed",
                product=intent.product_id,
                venue=_trade_scope_venue(),
                order_id=order_id,
            )

    if success and status == "filled":
        _upgrade_to_observed_economics(broker, repo, order_id, place_result, now_ts, intent)

    if not success:
        log_event(
            logger,
            logging.INFO,
            "executor.order_rejected",
            product=intent.product_id,
            side=intent.side,
            order_id=order_id,
            error=place_result.reason,
        )
        return ExecutionResult(
            placed=False,
            order_id=order_id,
            vetoed_by=[],
            preview=preview,
            reason=f"broker rejected order: {place_result.reason}",
        )

    # `open_stop`/`open_target` are written by `place_bracket` ONLY, once the exchange has
    # actually accepted the bracket that establishes them. Writing `open_stop` here (before the
    # bracket is placed, and regardless of whether it is then vetoed) asserted a protective stop
    # that might not exist, and never wrote its `open_target` partner -- which later made
    # `_roll_stop` refuse with "no open_target recorded". The two are a pair; one writer.

    log_event(
        logger,
        logging.INFO,
        "executor.order_placed",
        product=intent.product_id,
        side=intent.side,
        order_id=order_id,
        status=status,
    )
    return ExecutionResult(
        placed=True, order_id=order_id, vetoed_by=[], preview=preview, reason="placed"
    )


#: The venue's statuses for an order it is DONE with (#900): `FILLED`, or dead. A dead market
#: IOC may still have filled part of itself -- its remainder is what was cancelled -- so a dead
#: status with `filled_size > 0` is a final, partial fill, not a failure to observe one. The same
#: pair `execution.reconcile` sweeps by (`_FILLED`, `_DEAD`); reconcile imports this module, so it
#: is restated here and a test pins the two equal.
TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELLED", "CANCELED", "EXPIRED", "FAILED"})

#: Seconds between re-reads of an immediately-filled market order's status (#900) -- at most
#: 3.5s in all, once per market order, on a loop that trades once a day.
#:
#: WHY THE EXECUTOR RE-READS AT ALL, when `CancelPending` says the next cycle's reconcile "is
#: where establishing [a settled state] belongs -- not on an exit path that would have to
#: sleep": that reasoning holds because a cancel's outcome can wait a cycle. This one cannot.
#: A market order is written `filled` at placement, so `reconcile` (which polls only
#: `RESTING_STATUSES`) never reads it again -- and the two things sized from its quantity, the
#: protective bracket and the ledger tranche, are both written within this same call. The one
#: status read that existed happened in the same instant as the placement; Coinbase answered
#: it `PENDING` with nothing filled, the observation was dropped without a word, and every live
#: BUY kept `filled_quantity` NULL and a tranche at the ORDERED size (#900). Bounded, because
#: an answer that never settles must not hold the cycle; after the last pause the ordered size
#: stands, as it always did, and the gap is logged.
FILL_OBSERVATION_PAUSES: tuple[float, ...] = (0.5, 1.0, 2.0)

#: The sleep between re-reads, a module attribute so tests record the pauses instead of taking
#: them.
_pause = time.sleep


def _observe_until_terminal(
    get_order: Any, native_id: str, order_id: int
) -> tuple[OrderStatus | None, bool]:
    """`(last observation, whether it is terminal)` -- re-reading on `FILL_OBSERVATION_PAUSES`.

    Fails soft like its caller: a read that raises ends the polling and keeps whatever the last
    successful read said (`None` when there was none), because the order is already placed and
    this only refines numbers about it.
    """
    observed: OrderStatus | None = None
    for pause in (None, *FILL_OBSERVATION_PAUSES):
        if pause is not None:
            _pause(pause)
        try:
            observed = get_order(native_id)
        except Exception:
            log_exception(logger, "executor.observed_economics_unavailable", order_id=order_id)
            return observed, False
        if (observed.status or "").upper() in TERMINAL_ORDER_STATUSES:
            return observed, True
    return observed, False


def _upgrade_to_observed_economics(
    broker: Any,
    repo: Repository,
    order_id: int,
    place_result: PlaceResult,
    now_ts: int,
    intent: OrderIntent | None = None,
) -> None:
    """Replace an immediately-filled order's ESTIMATED economics with the exchange's observed ones.

    A market order is marked `filled` at placement, so it never appears in
    `get_orders(status="pending")` and `execution.reconcile` never sees it. Without this, rail 16
    would count two different kinds of number: a bracket exit carrying the observed
    `average_filled_price`/`total_fees`, and a voluntary rule exit carrying the expected price
    and the PREVIEWED commission. A breaker swept on one definition and enforced on the other is
    miscalibrated by construction.

    Fails SOFT, unlike the cancel path: the order is already placed and we already hold a usable
    estimate, so a missing or broken status endpoint keeps the estimate rather than aborting the
    cycle. This is a refinement of a number, not a safety gate.

    The status is re-read until the venue says it is done with the order (#900,
    `FILL_OBSERVATION_PAUSES`). The quantity, price and fee are recorded only from that terminal
    answer: a
    snapshot of an order still executing is not what was delivered, and the bracket and tranche
    sized from `filled_quantity` next must never be sized from a number the venue may still
    grow. When no terminal answer arrives, `filled_quantity` stays NULL -- "not observed", never
    a guess -- and `executor.fill_quantity_unobserved` says so once, carrying `side` as a field
    and choosing its `detail` by it (#907 review): a BUY's bracket-and-tranche wording has no
    referent on a market SELL exit, which takes this same path (`_record_observed_fill_quantity`
    below runs it for both sides) and gets its own sentence instead.
    """
    get_order = getattr(broker, "get_order", None)
    native_id = place_result.broker_order_id
    observed, terminal = (
        _observe_until_terminal(get_order, native_id, order_id)
        if get_order is not None and native_id
        else (None, False)
    )

    # #667: the QUANTITY observation goes first, and no longer sits behind the price guard.
    # `filled_quantity` and `average_filled_price` are two independent facts the venue may
    # report independently, and the `fill <= 0` test belongs to the second one -- it is there
    # because overwriting a good estimate with a zero price makes the row worse. Behind it, a
    # venue that answered with a filled size and no average price lost the size too, and the
    # size is the one that tells `_clamp_to_held` how far the ledger has drifted. Recording it
    # first costs nothing when both are present and keeps the more useful half when they are not.
    recorded = (
        terminal
        and observed is not None
        and _record_observed_fill_quantity(repo, order_id, observed, intent, now_ts)
    )
    if not recorded:
        # Entry-only wording, exactly the rule `_record_observed_fill_quantity` states for
        # `executor.entry_partially_filled`: a market SELL exit takes this same unobserved path,
        # and "bracket and tranche" is entry language that has no referent on a sale (#907
        # review). `side` unknown (no `intent`) reads as an exit too -- silence about which side
        # this was must not default to the entry sentence.
        side = intent.side if intent is not None else None
        detail = (
            "the venue never reported this filled order's delivered size, so its bracket and "
            "tranche are sized from the ORDERED quantity -- which overstates what is held by "
            "the fee when the venue took it out of the quote (#900). Check the venue's fill for "
            "this order"
            if side == Side.BUY
            else "the venue never reported this filled exit's sold size, so it is booked at the "
            "ORDERED quantity; check the venue's fill for this order"
        )
        log_event(
            logger,
            logging.WARNING,
            "executor.fill_quantity_unobserved",
            order_id=order_id,
            product=intent.product_id if intent is not None else None,
            status=observed.status if observed is not None else None,
            side=side,
            detail=detail,
        )
    # #900 review: price and fee come from the SAME terminal observation as the quantity, or
    # the estimates stand. A still-executing snapshot's average and fees describe only part of
    # the order, and the fee recorded here becomes the tranche's `entry_fee`.
    if observed is None or not terminal:
        return
    fill = observed.average_filled_price
    fees = observed.total_fees
    if not fill or fill <= 0:
        return
    repo.update_order(order_id, actual_fill=fill, fee=fees, updated_at=now_ts)
    _log_intent_divergence(order_id, intent, fill)


def delivered_qty(order: dict[str, Any] | None) -> Decimal | None:
    """The base quantity the venue reported delivering on `order`, or `None` when it reported
    none (#900) -- the one reading of `filled_quantity` the bracket and the tranche share.

    `None`, never a substitute: the caller chooses its own fallback and owns saying so, because
    a fallback here would be indistinguishable from an observation."""
    if order is None:
        return None
    filled = order.get("filled_quantity")
    return filled if filled is not None and filled > 0 else None


def _record_observed_fill_quantity(
    repo: Repository,
    order_id: int,
    observed: OrderStatus,
    intent: OrderIntent | None,
    now_ts: int,
) -> bool:
    """Record the venue-observed `filled_size` on an immediately-filled order (#446, #900);
    return whether one was recorded.

    Called only with a TERMINAL observation (`_observe_until_terminal`). A market IOC that only
    partly filled has its remainder cancelled at the venue, so this observation IS final -- but
    `qty` still says the ordered size.

    **What sizes from it since #900.** The protective bracket `execute` places next, and the
    ledger tranche `agent._open_tranche` books, both read `filled_quantity` in preference to
    `qty`. For a quote-sized BUY the two differ on EVERY fill, not only a partial one: `qty` is
    `quote / expected price`, and Coinbase Advanced takes the fee out of the quote, so a complete
    fill delivers about `(quote - fee) / fill price`. A bracket for `qty` would be a SELL for more
    base than was received -- #446's oversized-bracket condition, on every entry.

    **The partial-fill WARNING is read off the STATUS, not off `filled < qty`.** For the reason
    just given, `filled < qty` is the ordinary case for a quote-sized BUY, and a warning on every
    entry trains the alert to be ignored. The venue says "only part" by ending the order dead
    (`CANCELLED`/`EXPIRED`/`FAILED`) with `filled_size > 0`; `FILLED` is the venue saying "all of
    it", whatever `qty` estimated. Entry-only, as before: an immediately-filled market SELL exit
    takes this same path, and the exit-side over-booking is #502's to flag. The observation
    itself is recorded for BOTH sides.

    **Still no auto-resize of a protective order that EXISTS** -- that ruling stands. Auto-
    cancelling a resting bracket on the strength of a snapshot is a wrong auto-action on live
    money, and nothing here does it: the terminal observation arrives BEFORE the entry's bracket
    is placed, so sizing that bracket from it cancels nothing and resizes nothing. It is the
    same decision `scale_out` makes (#502) -- the quantity is known before the venue is touched.
    """
    filled = observed.filled_size
    if not filled or filled <= 0:
        return False
    row = repo.get_order(order_id) or {}
    ordered = intent.qty if intent is not None else row.get("qty")
    if ordered is None or ordered <= 0:
        return False
    repo.update_order(order_id, filled_quantity=filled, updated_at=now_ts)
    side_value = (intent.side.value if intent is not None else row.get("side")) or ""
    if side_value.upper() != Side.BUY.value:
        # An exit partial stays silent (above); a side we cannot determine at all cannot
        # claim to be an entry either, so it stays silent too.
        return True
    if (observed.status or "").upper() != "FILLED":
        log_event(
            logger,
            logging.WARNING,
            "executor.entry_partially_filled",
            order_id=order_id,
            product=intent.product_id if intent is not None else None,
            status=observed.status,
            filled=str(filled),
            ordered=str(ordered),
            detail=(
                "the venue executed only part of this order and cancelled the rest -- the "
                "bracket and the tranche are sized to the filled quantity. Verify the "
                "remainder at the venue; nothing re-attempts it"
            ),
        )
    return True


def _log_intent_divergence(order_id: int, intent: OrderIntent | None, realized: Any) -> None:
    """Report how far the achieved fill sat from the price the RULE asked for.

    Both numbers were already persisted on the order row -- `expected_fill` at placement and
    `actual_fill` from the venue -- and nothing compared them. That gap is exactly how #257 went
    unnoticed: the executor places MARKET orders (`order_type="market"`, `limit_price=None`), so a
    rule's `Setup.entry` is recorded and then not used to execute. For a rule entering at the
    signal-bar close (`turtle_breakout`, `rsi_meanrev`) that is nearly free; for one whose entry
    encodes a CONDITION (`pullback_continuation` uses `signal_candle.high + buffer_ticks` to demand
    follow-through) production silently takes trades the rule meant to decline (#260).

    Logged UNCONDITIONALLY rather than past a threshold. A basis-point threshold that is right for
    BTC is wrong for a thin book -- the per-asset liquidity model that would set it now exists
    (#259, `strategy/backtest.slippage_for_quote_volume`) but lives on the RESEARCH side; the
    live path has no such statistic in hand at fill time, and gating on the cheap half behind
    the expensive half was declined when this shipped. This follows what #247 did with the fee
    rate: make the number visible first, act on it second. `divergence_bps` is signed, so
    direction is legible without recomputing it: positive means the fill came in ABOVE the
    rule's intended entry.

    Never raises. This is telemetry attached to an order that has already been placed and settled;
    a formatting problem here must not fail a cycle.
    """
    if intent is None:
        return
    try:
        expected = Decimal(str(intent.entry))
        actual = Decimal(str(realized))
        if expected <= 0:
            return
        divergence_bps = (actual - expected) / expected * Decimal(10_000)
    except InvalidOperation, TypeError, ValueError:
        log_exception(logger, "executor.intent_divergence_uncomputable", order_id=order_id)
        return

    log_event(
        logger,
        logging.INFO,
        "executor.intent_divergence",
        order_id=order_id,
        product=intent.product_id,
        intent_entry=str(expected),
        realized_fill=str(actual),
        divergence_bps=f"{divergence_bps:.2f}",
    )


#: The routing-time entry-override visibility threshold, in basis points (#260).
#:
#: A VISIBILITY threshold, not a correctness one: crossing it changes no order, only whether
#: the operator is told. Anchored in this repo's own cost model, where a fill is priced at a
#: 1.2% taker fee per leg (`strategy/backtest.TAKER_FEE_PCT`) plus a slippage FLOOR of 5bp
#: (`strategy/backtest.SLIPPAGE_FLOOR_PCT`; #259 scales it up on thin books, to a cap #523 then
#: moved from 50bp to the corpus tail at 183.8bp -- so "10x the slippage assumption" below holds
#: at the liquid end and inverts on the thin end, where the model now assumes MORE per leg than
#: this threshold and a firing says less than it used to). Against that, a deviation of a few bp is
#: microstructure -- the
#: drift any enter-at-close rule (`turtle_breakout`, `rsi_meanrev`) accumulates by routing one
#: cycle after its signal bar -- while tens of bp means the rule's entry encodes a CONDITION:
#: `pullback_continuation` enters at `signal_candle.high + buffer_ticks`, which sits above
#: the market by however much follow-through the rule demands, and THAT gap is what market
#: routing silently removes (#260 measured it: 124 trades taken where the rule intended 58).
#: 50bp sits between the two: 10x the slippage assumption, so ordinary conditions do not
#: trip it, yet small enough that any deliberate entry condition -- at least a fraction of
#: a bar's range from spot, by construction -- does. A genuine >50bp gap-up between an
#: enter-at-close rule's signal and the next cycle's ask CAN exceed the line in volatile
#: stretches; that firing is truthful (the fill really is that far off intent) and
#: informative, not spurious. This is a VISIBILITY threshold, not a correctness one.
#: (Its 50bp is COINCIDENTALLY equal to #259's slippage CAP -- different constants, different
#: modules, no coupling; do not retune one on the other's reasoning.)
#: The comparison is strictly greater: a deviation exactly at the line is "at", not
#: "beyond", and logs nothing.
ENTRY_OVERRIDE_WARN_BP = Decimal("50")


def _preview_book(preview: Preview) -> tuple[Decimal | None, Decimal | None]:
    """The venue's book out of a preview, as `(best_bid, best_ask)`, each field read
    INDEPENDENTLY and safely.

    One helper, two consumers (#350): #332's entry-override warning needs only the ask, and
    the routing-time max-spread gate needs both sides plus their midpoint. The book lives in
    `Preview.detail` as strings -- the port's one shape since #524 finished the migration, so
    there is no dict arm to keep in agreement with it.

    Each side is `None` when THE VENUE returned no usable value for that field -- absent key,
    non-numeric string, or a non-finite/non-positive number -- a degraded response, not an
    error. Per-field independence is load-bearing: the warning's contract (#332) is ask-only,
    so a book with a readable ask but no bid must still hand the warning its reference while
    telling the spread gate (which refuses on a half-readable book) that it cannot compute.
    Nothing downstream may compute against a guessed side.

    `is_finite()` is checked FIRST, deliberately outside any try: `Decimal('NaN') > 0`
    RAISES InvalidOperation, and a venue string of "nan" parses into exactly that
    (`cb_client` does `Decimal(value)` on venue strings with no finiteness check, so the
    input is reachable). A non-finite side is a degraded preview, not a routing failure.

    `getattr` rather than `preview.detail`, because this helper feeds #332's warning whose
    contract is NEVER-RAISES: an object without a `detail` -- a contract-violating broker, a
    stale dict from a pre-port fake -- reads as no book at all, which is already this
    function's answer to "cannot know". No shape is probed back into existence; garbage just
    falls into the same fail-closed arm as an absent key.
    """
    raw = getattr(preview, "detail", None) or {}

    def _side(key: str) -> Decimal | None:
        value = raw.get(key)
        if value is None:
            return None
        try:
            parsed = Decimal(str(value))
        except InvalidOperation, TypeError, ValueError:
            return None
        return parsed if parsed.is_finite() and parsed > 0 else None

    return _side("best_bid"), _side("best_ask")


def _preview_best_ask(preview: Preview) -> Decimal | None:
    """The venue's best ask out of a preview.

    A thin consumer of `_preview_book` (above): same read, same per-field safety, ask only.
    """
    return _preview_book(preview)[1]


def _submit_book(preview: Preview | None) -> tuple[Decimal | None, Decimal | None]:
    """The book to RECORD on the order row (#626) -- `(best_bid, best_ask)`, and NEVER raising.

    #626 option 1: at this deployment's clip sizes spread IS the cost, and nothing stored it.
    keel already has the number -- `_run_order` previews before every live placement and #350's
    max-entry-spread gate reads exactly these two fields out of that preview -- so this is
    persistence of a value already in hand, not a new venue call.

    **Recorded on EVERY live row, deliberately wider than the gate that fetches it.** #350
    gates BUYs only, because trapping an exit in a wide book strands a position the rule said
    to leave. Measurement has the opposite requirement: a round trip costs the entry
    half-spread AND the exit half-spread, so recording only the entry would hand #523 half a
    number and call it whole. A SELL is never refused on its book here -- it is written down.

    **A resting order records the book it was SUBMITTED into, which is not the book it fills
    in.** `place_bracket` comes through `_run_order` too, and its `BracketGTC` waits at the
    exchange for hours or days. That is why the columns are named `submit_`. `order_type`
    cannot be the discriminator -- `_order_row` writes `'market'` on every row it produces --
    so a reader measuring realised spread cost excludes the bracket legs by their id in
    `positions.bracket_order_id`. Recorded rather than suppressed because one uniform rule
    ("whatever the preview carried, on every live row") is easier to reason about than a
    per-side allowlist, and because a bracket's submit-time book is real data about the venue.

    **The wrapper, not the `try` inside `_preview_book`.** `_preview_book` is safe against the
    fields it reads but not against a `detail` that is not a mapping at all (a list would raise
    `AttributeError` on `.get`) -- and until now nothing called it on the SELL path, so this
    change would newly expose exits to that. The precedent is `_record_trade_scope_confirmed`,
    wrapped so a failing metadata write could not cost a live position its protective bracket:
    a DIAGNOSTIC column must never be able to decide whether an order is placed. `(None, None)`
    is the same "not observed" this column already means, and the failure is logged rather than
    swallowed silently, because a preview shape that stopped being readable is a venue change
    an operator needs to see.
    """
    if preview is None:
        return None, None
    try:
        return _preview_book(preview)
    except Exception:
        log_exception(logger, "executor.submit_book_unreadable")
        return None, None


def _safe_provenance(preview: Preview | None) -> str | None:
    """`provenance_of(preview)`, wrapped so it can never decide whether an order is placed.

    `_order_row` runs BEFORE `broker.place_order`, so anything that raises here aborts a
    placement that would otherwise have gone through. `provenance_of` compares a venue-supplied
    size against zero, and `Decimal("NaN") <= 0` raises `InvalidOperation` -- so a single
    malformed field in a preview could have stopped a live entry.

    The rule is `_submit_book`'s, thirty lines up, and it is quoted rather than re-derived:
    "a DIAGNOSTIC column must never be able to decide whether an order is placed." `None` is the
    same "not recorded" this column already means for every paper row, and the failure is logged
    rather than swallowed, because a preview shape that stopped being classifiable is a venue
    change an operator needs to see.
    """
    try:
        return provenance_of(preview)
    except Exception:
        log_exception(logger, "executor.quote_provenance_unreadable")
        return None


def _warn_if_market_routing_overrides_entry(
    intent: OrderIntent,
    preview: Preview | None,
    spec: OrderSpec | None = None,
) -> None:
    """WARNING, at routing time, when a BUY's intended entry is materially off the market.

    #260's minimum viable mitigation. Every entry is routed `market_market_ioc` (#258's
    faithful-engine decision), so a rule whose `Setup.entry` encodes a condition has that
    condition bypassed in production -- `pullback_continuation` demands follow-through via
    `signal_candle.high + buffer_ticks`, and the faithful measurement showed live taking 124
    trades the rule meant to decline at gross PF 0.7736 (vs 0.9219 intended). This reclaims
    only the VISIBILITY, the same principle as #247 printing the fee rate: the operator can
    see, order by order, which rule's design the routing overrode.

    The market reference is the venue's own `best_ask` from the preview `_run_order` JUST
    fetched -- the price a market BUY actually pays, drawn from the one book quote already in
    the hot path (no new broker call; a mid would misstate the gap by half the spread either
    way). Below `ENTRY_OVERRIDE_WARN_BP` nothing is logged: a warning that fires every
    order is a warning nobody reads.

    Scoped to BUYs on the market configuration only. SELL intents (exits, brackets, stop
    rolls) either carry no entry condition or hand their prices to the venue verbatim, and a
    caller passing its own non-market spec -- a future resting order out of
    #260's remediation plan -- is not on the override path at all. Never raises: telemetry
    must not be able to fail a routing. `deviation_bps` is signed, positive meaning the rule
    intended to enter ABOVE the market (follow-through demanded, pullback's case), negative
    below it (a dip the market has not offered) -- the OPPOSITE sense of
    `executor.intent_divergence`'s `divergence_bps`, which measures the venue's fill against
    the intent; for one overridden trade the two readings have opposite signs, and a
    dashboard must not average across them.
    """
    if preview is None or intent.side != Side.BUY:
        return
    if spec is None:
        # Same resolution `_run_order` performs: no explicit spec means the default routing,
        # which today is always market.
        try:
            spec = _order_spec(intent)
        except SizePrecisionUnavailable:
            # This function is a DIAGNOSTIC (it records how far the venue's book sat from the
            # intent). An order whose size cannot be serialised has already been refused
            # upstream, so there is nothing to measure and nothing to report -- and a diagnostic
            # must never be the thing that raises out of the order path.
            return
    # The KIND, off the spec, rather than the first key of a wire dict. `market_ioc_by_quote`
    # and `market_ioc_by_base` are the two market kinds; a limit, stop or bracket spec is not on
    # the override path.
    if not spec.kind.startswith("market_"):
        return
    ref = _preview_best_ask(preview)
    if ref is None:
        return
    try:
        expected = Decimal(str(intent.entry))
    except InvalidOperation, TypeError, ValueError:
        return
    if not expected.is_finite() or expected <= 0:
        return
    # The arithmetic stays INSIDE a try, matching `_log_intent_divergence`: `is_finite()`
    # admits extreme exponents (a rule bug like 1E+999999999 parses and compares fine), and
    # Decimal division/multiplication on such magnitudes raises ArithmeticError -- which
    # telemetry must swallow, never propagate into the routing it observes.
    try:
        deviation_bps = (expected - ref) / ref * Decimal(10_000)
    except ArithmeticError:
        return
    if abs(deviation_bps) <= ENTRY_OVERRIDE_WARN_BP:
        return
    log_event(
        logger,
        logging.WARNING,
        "executor.entry_override_market_routed",
        rule=intent.rule_kind,
        product=intent.product_id,
        expected_fill=str(expected),
        market_ref=str(ref),
        market_ref_source="preview_best_ask",
        deviation_bps=f"{deviation_bps:.2f}",
        threshold_bps=f"{ENTRY_OVERRIDE_WARN_BP:.2f}",
        detail=(
            "the rule's conditional entry price was OVERRIDDEN -- entries are always routed "
            "as market orders (#258), so the condition this rule encoded in its entry price "
            "was bypassed and the order is going out at the venue's price instead (#260)"
        ),
    )


# -- #350: the routing-time max-spread entry gate -------------------------------------------------


#: The `ExecutionResult.vetoed_by` token recorded when a live BUY is refused because the
#: previewed book's spread is at/beyond `execution.max_entry_spread_pct`. Deliberately the
#: same "one legible token" shape `GuardResult.violations` uses for rail vetoes, so a caller
#: (or operator) reading `vetoed_by` cannot confuse a gate refusal with a rail violation.
SPREAD_GATE_VETO = "max_entry_spread"

#: The same, for the fail-closed case: the preview carried no readable bid/ask, so the spread
#: is not "too wide" but UNKNOWN -- a different fact, reported differently on purpose.
SPREAD_GATE_BOOK_UNREADABLE_VETO = "book_unreadable"


@dataclass(frozen=True)
class _SpreadGateRefusal:
    """Why `_entry_spread_gate` refused a BUY: the `vetoed_by` token plus the human sentence
    for `ExecutionResult.reason` -- one return value so the two can never disagree."""

    veto: str
    reason: str


def _entry_spread_gate(
    intent: OrderIntent,
    preview: Preview | None,
    max_entry_spread_pct: Decimal,
) -> _SpreadGateRefusal | None:
    """Refuse a live BUY whose previewed book is too wide to enter (#350). `None` = proceed.

    **What it decides.** For a BUY on the live path, `(best_ask - best_bid) / mid` at or
    beyond `execution.max_entry_spread_pct` (default 0.005 = 50bp) refuses the order BEFORE
    the confirm gate and placement. 50bp was chosen (#334) as the backtest's slippage cap:
    the backtest then assumed no more than 50bp of per-leg slippage even on the thinnest book,
    so a spread AT the threshold had already consumed the model's entire worst-case cost while
    the taker fee rode outside it.

    #523 moved that cap to the corpus tail (183.8bp) and deliberately did NOT move this gate,
    which is why the two are now separate numbers rather than one. Loosening a live entry rail
    is its own decision, not a side effect of correcting a research cost model, and the drift
    runs in the safe direction: the gate is now STRICTER than the model's worst case rather
    than equal to it, refusing books the model would be willing to price. 50bp remains the
    per-leg cost the model assumes for a $5M/day book -- a spread that wide is already several
    times what any liquid book charges, and the fill economics are materially worse than
    anything the rule was measured on. The
    comparison is `>=`, the fail-closed side of the line, UNLIKE #332's visibility-only
    strictly-greater: at the threshold the spread alone equals the model's worst case, which
    is already too wide to enter on this reasoning.

    **Where it sits, and why.** AFTER `guards.check` and AFTER the preview: guards are
    broker-less by design (this module's docstring), so the book -- which only
    `broker.preview_order` returns -- cannot reach a `guards.check` rail. The gate is a
    routing-time check BESIDE the twenty-one rails, not a numbered rail, and it consumes the
    SAME preview #332's `_warn_if_market_routing_overrides_entry` reads (one helper,
    `_preview_book`, two consumers). It runs after that warning so the warning's position --
    pinned by #332's tests -- is unchanged; on a wide book both facts are true at routing
    time (the entry was market-routed, AND the book is too wide), and the refusal event below
    is the terminal record. Paper mode never runs it at all: `_paper_enter` fills
    synthetically without a preview, so the paper-hourly profile accrues NO evidence about
    this gate -- which is why it ships before any live resumption rather than being validated
    on paper first.

    **SELLs are never gated** (`intent.side != Side.BUY` returns immediately): exits, exit
    brackets, stop rolls and scale-outs must execute -- the same principle that makes rail 17
    halt entries, not exits. A spread gate that trapped an exit would strand a position in
    exactly the book conditions the rule said to leave.

    **Fail-closed on an unreadable book.** A preview with no readable bid AND ask (missing
    keys, NaN, non-numeric, non-finite, non-positive, or a spread whose arithmetic
    overflows -- the extreme-exponent hazard #336 taught the warning about, refused rather
    than swallowed here because this is a money gate) is refused with the DISTINCT
    `book_unreadable` token: "cannot know" is a different fact from "too wide", and a gate
    that guessed a spread from half a book would be a gate that sometimes trades on fiction.
    The real venue's preview carries both sides for market orders (the Coinbase adapter maps
    `best_bid`/`best_ask` into `Preview.detail`), so an unreadable book on the live path means
    a degraded response -- exactly the moment not to spend.

    Every BUY routes market today (#258), so "every live BUY" and "every market-routed live
    BUY" are the same set; if #260's remediation ever lands resting BUY orders, revisit the
    scope -- a resting limit does not cross the spread it sits inside.
    """
    if intent.side != Side.BUY:
        return None
    if preview is None:
        # Unreachable from `_run_order` (it just previewed), but the function stays honest
        # standalone: no preview, no book, fail closed.
        return _book_unreadable_refusal(intent, "the preview response was empty")

    bid, ask = _preview_book(preview)
    if bid is None or ask is None:
        return _book_unreadable_refusal(
            intent,
            f"no readable {'best_bid' if bid is None else 'best_ask'} in the preview response",
        )
    # The arithmetic stays INSIDE a try, matching `_warn_if_market_routing_overrides_entry`:
    # `is_finite()` admits extreme exponents (1E+999999999 parses and compares fine), and
    # Decimal add/div on such magnitudes raises Overflow -- an ArithmeticError. Telemetry
    # swallows that (#336); a money gate refuses on it: an uncomputable spread is an
    # unreadable book, not a pass.
    try:
        mid = (bid + ask) / Decimal(2)
        spread_pct = (ask - bid) / mid
    except ArithmeticError:
        return _book_unreadable_refusal(
            intent, "spread uncomputable (extreme magnitudes in the book)"
        )
    if spread_pct < max_entry_spread_pct:
        return None
    log_event(
        logger,
        logging.WARNING,
        "executor.entry_spread_refused",
        rule=intent.rule_kind,
        product=intent.product_id,
        side=intent.side.value,
        best_bid=str(bid),
        best_ask=str(ask),
        mid=str(mid),
        spread_pct=str(spread_pct),
        threshold_pct=str(max_entry_spread_pct),
        veto=SPREAD_GATE_VETO,
        detail=(
            "refused at routing: the live book's spread alone is at/beyond "
            "execution.max_entry_spread_pct, so the spread by itself costs more per leg than "
            "the model assumes for a $5M/day book (#334 set this at the backtest's slippage "
            "cap; #523 moved that cap and left this threshold where it was) -- entries into "
            "this book wait for it to tighten (#350)"
        ),
    )
    return _SpreadGateRefusal(
        veto=SPREAD_GATE_VETO,
        reason=(
            f"refused by the routing-time entry spread gate: spread {spread_pct} of mid "
            f"{mid} is at/beyond execution.max_entry_spread_pct {max_entry_spread_pct}"
        ),
    )


def _book_unreadable_refusal(intent: OrderIntent, why: str) -> _SpreadGateRefusal:
    """The fail-closed arm of `_entry_spread_gate`, logged loudly: an unreadable book is a
    DEGRADED venue response, and an operator seeing repeated refusals here needs to know it
    is the preview shape that changed, not the market."""
    log_event(
        logger,
        logging.WARNING,
        "executor.entry_book_unreadable",
        rule=intent.rule_kind,
        product=intent.product_id,
        side=intent.side.value if isinstance(intent.side, Side) else str(intent.side),
        veto=SPREAD_GATE_BOOK_UNREADABLE_VETO,
        detail=(
            f"refused at routing: {why} -- the spread is UNKNOWN, not merely wide, and a "
            f"live BUY must not be sized against a book it cannot read (#350)"
        ),
    )
    return _SpreadGateRefusal(
        veto=SPREAD_GATE_BOOK_UNREADABLE_VETO,
        reason=f"refused by the routing-time entry spread gate: {why}",
    )


def _order_row(
    intent: OrderIntent, mode: str, now_ts: int, preview: Preview | None = None
) -> dict[str, Any]:
    # Routed MARKET unconditionally (#258's faithful-engine decision): `expected_fill` below
    # records the rule's intended entry even though execution ignores it -- the override
    # #260's routing-time warning (`_warn_if_market_routing_overrides_entry` in `_run_order`)
    # exists to make visible rather than silent.
    submit_best_bid, submit_best_ask = _submit_book(preview)
    return dict(
        mode="live",
        product_id=intent.product_id,
        side=intent.side.value if isinstance(intent.side, Side) else intent.side,
        order_type="market",
        qty=intent.qty,
        limit_price=None,
        status="pending",
        fee=None,
        expected_fill=intent.entry,
        actual_fill=None,
        # #626: the venue's own book at submit, from the preview `_run_order` JUST fetched --
        # the same one #350's spread gate read. Written on the INSERT that already precedes
        # placement, so this adds no statement, no round trip and no failure mode to the order
        # path: the row either goes in with two more columns or the order was never placed,
        # exactly as today. `_submit_book` cannot raise. The RAW PAIR, never a spread: see the
        # column comment in `data/db.py` for why a derivation would be the lossy choice.
        submit_best_bid=submit_best_bid,
        submit_best_ask=submit_best_ask,
        # #715: WHERE this order's price came from, classified off the same `preview` above --
        # `provenance_of` is pure and lives in `keel_core` precisely so this module can call it
        # without importing `keel.commands.confirm` (which pulls in `click`). A property of the
        # PREVIEW, not of the confirm gate, so it is written here regardless of `mode` -- an
        # autonomous order gets exactly the same classification a confirm-gate banner would have
        # shown for it. `tests/test_confirm_gate.py` pins the two against each other.
        quote_provenance=_safe_provenance(preview),
        raw_response=None,
        # NOTE: rows written before 2026-07-21 carry `confirmation='bypass'` for what is now
        # called `'autonomous'`. Nothing reads this column back -- it is an audit trail only --
        # so the rows are deliberately left as-written rather than rewritten by a migration.
        confirmation=mode,
        rule_id=intent.rule_id,
        created_at=now_ts,
        updated_at=now_ts,
    )


class BracketPricesUnplaceable(RuntimeError):
    """A bracket's two prices cannot be expressed on the venue's tick (#802).

    Raised only when quantization COLLAPSES the pair -- rounding moves a long's stop up and its
    target down, toward each other, so a coarse enough tick can invert a pair that was valid
    before it. `BracketGTC.__post_init__` refuses the inverted pair; this names why, and gives
    `place_bracket` something to catch so the failure takes the unbracketed-retry path rather
    than escaping the call (the shape that stranded a position in #799).
    """


class SizePrecisionUnavailable(RuntimeError):
    """No quote increment is known for this product, so no size can be safely serialised (#513).

    Raised rather than guessing a precision. An order whose size cannot be expressed in the
    venue's units is not an order that should be sent with a plausible-looking number instead.
    """


def _order_spec(intent: OrderIntent) -> OrderSpec:
    """Serialise the order's size at the VENUE's precision, not the engine's (#513).

    Everything upstream computes in full `Decimal` precision -- `sizing.size()` returns
    `(equity * risk_pct) / stop_distance`, which is essentially never round -- and `str(Decimal)`
    faithfully emits every digit of it. Coinbase answers `INVALID_SIZE_PRECISION` to anything
    finer than the product's increment, which is how the first live `turtle_breakout` entry was
    rejected (order 3, 2026-08-22, `quote_size: "23.00803473938010547532738517"`).

    DCA never tripped this only because its budget was a round constant: `"50.000...0"` is
    26 decimal places too, and the venue accepts it because the VALUE is exactly 50. Since #840
    the budget is the rule's `size_usd`, which a non-zero dip bonus makes non-round; the BUY
    quantization below covers it like any other entry.

    **SELL is quantized too (#516), but its UNKNOWN case is the opposite of BUY's, deliberately.**

    | increment | BUY | SELL |
    |---|---|---|
    | known | quantize down, send | quantize down, send |
    | unknown | REFUSE | send as-is, log |

    A refused BUY costs nothing -- the opportunity passes and no position is affected. A refused
    SELL strands a position that wanted to exit. Sending full precision at least *sometimes*
    works (a round quantity is accepted), so refusing would replace "sometimes exits" with
    "never exits" and make the engine worse than before the fix. **Do not "fix" this asymmetry
    into consistency.**

    Down, not nearest, on both sides: selling slightly less than held leaves dust, while selling
    more is rejected for insufficient funds anyway.

    **The quantity arriving here is already clamped to the venue's holding (#667).** That is a
    change of INPUT, not of contract: this function still only quantizes, still never refuses,
    and the sentence above still describes it exactly. What changed is upstream -- "rejected for
    insufficient funds anyway" was the whole answer to overselling only for as long as every
    account was a cash account, and on a margin-enabled one the venue fills the difference by
    opening a short instead of rejecting it. `_clamp_to_held` closes that at intent-construction
    time, where a repo and a broker are in hand; refusing an empty holding outright is rail 21's.
    """
    if intent.side == Side.BUY:
        increment = sizing.quote_increment_for(intent.product_id)
        if increment is None:
            raise SizePrecisionUnavailable(
                f"no quote increment known for {intent.product_id!r} -- refusing to guess a "
                "size precision for a live order"
            )
        notional = sizing.quantize_down(intent.notional, increment)
        if notional <= 0:
            raise SizePrecisionUnavailable(
                f"{intent.product_id!r} notional {intent.notional} quantizes to {notional} at "
                f"increment {increment} -- refusing to send a zero-size order"
            )
        return MarketIOCByQuote(product_id=intent.product_id, side=Side.BUY, quote_size=notional)
    return MarketIOCByBase(
        product_id=intent.product_id, side=Side.SELL, base_size=_sell_base_size(intent)
    )


def _sell_base_size(intent: OrderIntent) -> Decimal:
    """The SELL quantity at the venue's precision, or unchanged if we cannot know it (#516).

    Never raises and never returns zero-or-less: both would strand an exit, and this function's
    whole contract is that it can only ever make an exit MORE likely to be accepted.
    """
    increment = intent.base_increment
    if increment is None or increment <= 0:
        log_event(
            logger,
            logging.INFO,
            "executor.base_increment_unknown",
            product=intent.product_id,
            qty=str(intent.qty),
            detail="sending base_size unquantized -- refusing an exit is worse than imprecision",
        )
        return intent.qty
    quantized = sizing.quantize_down(intent.qty, increment)
    if quantized <= 0:
        # The whole position is smaller than one increment -- dust the venue cannot express. Send
        # the original and let the venue answer; suppressing the order would silently retire a
        # holding keel still believes it has, and an audited rejection beats a silent no-op.
        log_event(
            logger,
            logging.WARNING,
            "executor.base_size_quantizes_to_zero",
            product=intent.product_id,
            qty=str(intent.qty),
            increment=str(increment),
        )
        return intent.qty
    return quantized


def _initial_status(spec: OrderSpec) -> str:
    """A market (IOC) order fills immediately; a limit/stop-limit/bracket order rests as
    `pending` on the exchange until a later fill event. `execution.reconcile`, run at the top of
    every cycle, observes that fill and marks it `filled` with the observed price and fees.

    **Driven off `spec.kind`, and deliberately NOT off `spec.initial_status` (#524).** Every
    `OrderSpec` carries an `initial_status` ClassVar, and reaching for it here is the obvious
    move and the wrong one: the port's vocabulary is the VENUE's (`filled_or_rejected`, `open`)
    and this column is KEEL's (`filled`, `pending`). They describe the same moment in different
    words, and the words are not interchangeable -- `reconcile` sweeps for `pending`, so writing
    `open` into this column would leave every resting order invisible to the sweep that exists to
    observe its fill. A bracket recorded as `open` is a protective order keel would never look at
    again.

    The dict inspection this replaced (`next(iter(order_configuration), "")`) is gone either way;
    what stays is keel's own status vocabulary, mapped explicitly.
    """
    return "filled" if spec.kind.startswith("market_") else "pending"


class CancelUnavailable(RuntimeError):
    """Raised when a resting order cannot be cancelled AT THE EXCHANGE.

    Never downgrade this to a no-op. Both cancel sites used to do
    `cancel = getattr(broker, "cancel_order", None)` and skip when absent -- and at the time the
    real client had no `cancel_order` at all, only the test fakes did, so in production the
    cancel was always skipped while the row was still marked `canceled`, leaving a LIVE resting
    SELL on the exchange that our own records said was gone.

    `CoinbaseClient.cancel_order` exists now, but the guard still matters and now covers a
    second case: the port's `cancel_order` answers `CancelOutcome`, and a REFUSED (already
    filled, unknown id) recorded as a success is the same lie by a different route.

    Failing loudly is the safe direction: our state must never claim a cancel that did not
    happen. A caller that cannot tolerate the raise must reconcile with the exchange, not
    swallow it.
    """


class CancelPending(CancelUnavailable):
    """The venue ACCEPTED the cancel and has not settled it yet (#412).

    A SUBCLASS, deliberately, so every existing `except CancelUnavailable` keeps catching this
    and the control flow is provably unchanged by this distinction. What changes is only what the
    caller can say about it -- and that matters, because the two are not the same event and were
    being reported as though they were.

    Robinhood's cancel endpoint answers `200` with the order still `open`; the matching engine
    settles it about a second later. Under the old boolean contract that arrived as "the exchange
    did not confirm cancellation -- it may still be live", which told an operator a position was
    at risk when the cancel had in fact landed.

    It is still not safe to ACT on: until the venue settles it, the order can consume inventory,
    and the next thing both cancel sites do is place another order against that same inventory.
    So this still stops the caller. The reconciliation poll at the top of the next cycle
    (`keel.execution.reconcile.reconcile_open_orders`) reads the terminal state from the venue,
    which is where establishing it belongs -- not on an exit path that would have to sleep.
    """


def _cancel_at_exchange(broker: Any, repo: Repository, order_row: dict[str, Any]) -> None:
    """Cancel `order_row` at the exchange, or raise. Never marks local state on failure.

    The order of operations is the whole point: the exchange is the source of truth, so the
    cancel must SUCCEED before any caller records it. Every failure mode -- no `cancel_order` on
    the broker, no broker-side id to name, or the call itself raising -- propagates.
    """
    native_id = _native_order_id(order_row)
    if native_id is None:
        raise CancelUnavailable(
            f"order {order_row.get('id')} has no broker-side id in its placement response, so "
            "it cannot be cancelled at the exchange -- refusing to record it as canceled"
        )

    cancel = getattr(broker, "cancel_order", None)
    if cancel is None:
        raise CancelUnavailable(
            f"broker {type(broker).__name__} exposes no cancel_order, so resting order "
            f"{native_id} cannot be cancelled -- refusing to record it as canceled while it is "
            "still live at the exchange"
        )

    # The RETURN VALUE is the confirmation, not the absence of an exception. Coinbase's
    # batch_cancel answers per order, so a refused cancel (already filled, unknown id) comes back
    # `success: false` on a 200. Discarding it recorded a cancel that never happened -- the exact
    # failure this module exists to prevent.
    #
    # `coerce_cancel_outcome` also absorbs an adapter still written against the older boolean
    # contract, mapping `True`/`False`/anything-else to CONFIRMED/REFUSED/UNKNOWN. Only CONFIRMED
    # lets the caller proceed, which is the same bar `is not True` set -- so no adapter, old or
    # new, can turn an unconfirmed cancel into a permitted one.
    outcome = coerce_cancel_outcome(cancel(native_id))
    if outcome.settled:
        return
    if outcome is CancelOutcome.ACCEPTED:
        raise CancelPending(
            f"exchange accepted the cancellation of {native_id} but has not settled it yet -- "
            "waiting rather than placing against inventory it may still hold; the next "
            "reconciliation poll will read the terminal state"
        )
    if outcome is CancelOutcome.REFUSED:
        raise CancelUnavailable(
            f"exchange REFUSED to cancel {native_id} (already filled, already terminal, or an "
            "id it never issued) -- refusing to record it as canceled while it may still be live"
        )
    raise CancelUnavailable(
        f"exchange said nothing usable about cancelling {native_id} -- refusing to record it as "
        "canceled while it may still be live"
    )


def _native_order_id(order_row: dict[str, Any]) -> str | None:
    """The broker-native order id for a repo order row, read back out of `raw_response` -- used
    to cancel a specific broker order.

    Rows written before #524 hold the entire pre-port placement response; rows written since hold
    `{"order_id": ...}` alone. Both are read by the same `data.get("order_id")`, which is why the
    narrowing needed no migration: the key that mattered is the key that was kept."""
    raw = order_row.get("raw_response")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except TypeError, ValueError:
        return None
    return data.get("order_id")


def _bracket_spec(
    product_id: str,
    qty: Decimal,
    target: Decimal,
    stop: Decimal,
    base_increment: Decimal | None = None,
    price_increment: Decimal | None = None,
) -> BracketGTC:
    """The exit bracket as a port value: ONE order carrying both protective prices.

    **This used to render Coinbase's wire dict itself.** #502 stage 1 added `BracketGTC` to the
    port and shipped a test pinning the two byte-identical, because two renderers of one order
    existed and had to be kept in agreement. #524 removed the second one: the spec goes to
    the broker's `place_order`, which renders it through the adapter package's own
    `to_order_configuration`, and the parity test goes with the duplicate it was pinning.

    What the port adds beyond a shared renderer is REFUSAL. `BracketGTC.__post_init__` rejects a
    non-positive price and a stop that does not sit on the losing side of the target -- equal legs
    as firmly as inverted ones, because an equal-leg "bracket" is a stop and a target racing at
    the same price. The dict this replaced checked none of that; `_roll_stop` grew its own guard
    for the same hazard (#560) and now has a second line behind it.

    #516's quantization is unchanged and still happens HERE, before the spec is built: quantize
    down when the increment is known, send unchanged when it is not. A bracket the venue refuses
    leaves a position unprotected, so this path must never become more likely to fail than it was.

    **#802 gave the same treatment to the two PRICES, and in OPPOSITE directions.** Sending them
    at the engine's precision is what had every bracket rejected ("Too many decimals in order
    price"), so the tick applies here too -- but `quantize_down`'s reasoning is about SIZES
    (rounding one up spends more than the rails authorised) and does not transfer. A long's
    protective stop rounded DOWN sits further from price and widens the loss the position was
    sized against; its target rounded UP becomes less reachable. So the stop rounds UP and the
    target rounds DOWN -- each toward the safer answer, which means toward each other.

    Because they move toward each other, a coarse tick can invert a pair that was valid before
    it. That is `BracketPricesUnplaceable`, raised rather than sent, and caught by `place_bracket`.
    """
    size = (
        qty
        if base_increment is None or base_increment <= 0
        else _floor_or_original(qty, base_increment)
    )
    if price_increment is not None and price_increment > 0:
        stop = sizing.quantize_up(stop, price_increment)
        target = sizing.quantize_down(target, price_increment)
        if stop >= target:
            raise BracketPricesUnplaceable(
                f"{product_id!r}: at tick {price_increment} the stop quantizes to {stop} and the "
                f"target to {target}, which is not a bracket -- refusing to send it"
            )
    return BracketGTC(
        product_id=product_id,
        # A bracket keel places always EXITS a long: keel enters with a market IOC and protects
        # afterwards, so the protective order is a SELL. `BracketGTC` derives the stop's trigger
        # direction from this rather than taking it as a field.
        side=Side.SELL,
        base_size=size,
        take_profit_price=target,
        stop_trigger_price=stop,
    )


def _floor_or_original(qty: Decimal, increment: Decimal) -> Decimal:
    """`qty` floored to `increment`, or `qty` unchanged if that would be zero-or-less."""
    quantized = sizing.quantize_down(qty, increment)
    return quantized if quantized > 0 else qty


# -- exit bracket ------------------------------------------------------------------------------

#: `agent_state` key prefix for a bracket that was ATTEMPTED and refused, holding the levels the
#: retry needs (`{"stop", "target", "qty"}`).
#:
#: ⚠️ Deliberately NOT `open_stop:`/`open_target:`. Those mean "this is resting at the exchange"
#: -- rail 9 reads `open_stop` as its no-widening reference and `_roll_stop` re-places from the
#: pair -- so writing them for an order that does not exist would tell rail 9 a stop is protecting
#: a position when none is, and would let a later roll "replace" a bracket that was never there.
#: The retry still needs the levels, because `_rebracket_or_escalate` refuses to invent them
#: ("silently re-risk the position on a level no rule produced"), so they get a key of their own.
UNBRACKETED_PREFIX = "unbracketed:"

#: Logged when a bracket leg failed AFTER its `orders` row was written (plan R5, #799): the venue
#: may or may not be holding it, so nothing re-places it and the row stays `pending` for a human.
BRACKET_STATE_UNKNOWN_EVENT = "executor.bracket_state_unknown"

#: #945: the bracket leg was refused OUTRIGHT on permissions -- a DEFINITE refusal, no order at
#: the venue. Unlike `BRACKET_STATE_UNKNOWN_EVENT` there is nothing for a human to reconcile: the
#: row is `rejected`, the `unbracketed:` retry is armed, and the sweep retries next cycle.
BRACKET_REFUSED_EVENT = "executor.bracket_refused"


def place_bracket(
    broker: Any,
    repo: Repository,
    config: Config,
    product_id: str,
    qty: Decimal,
    stop: Decimal,
    target: Decimal,
    rule_name: str,
    now_ts: int,
    rule_id: int | None = None,
) -> int | None:
    """Place the exchange-side exit bracket for an open long position, or `None` if vetoed.

    ONE native trigger-bracket order (see `_bracket_spec`), so the exchange owns
    the stop-vs-target race and the position is committed exactly once. It runs through
    `guards.check` like any other order (un-overridable).

    Two pieces of state are recorded: `open_stop:<product_id>` is rail 9's no-widening reference
    for future entries and rolls, and `open_target:<product_id>` is needed because a single order
    now carries both prices -- rolling the stop means re-placing the bracket, and the target is
    no longer recoverable from a separate leg.

    **A bracket-LEG failure never raises past this function (#799, plan R5) -- but that is
    narrower than "this function never raises".** Its callers run it after an entry has already
    FILLED, so an exception escaping here costs a real position its ledger row. Two specific
    failure paths are guarded: spec construction is caught narrowly, `(BracketPricesUnplaceable,
    ArithmeticError, ValueError)` -- `ArithmeticError` because a quantize that cannot be computed
    raises `decimal.InvalidOperation`, which is not a `ValueError` -- and everything
    `_run_order` can raise -- a venue refusal, `TradeScopeDenied`, a network error -- is caught
    broadly around that one call. Both return `None`, and the stage
    decides what is left behind:

    - before the bracket's `orders` row exists (the spec cannot be built, or `_run_order` raised
      before writing one): the `unbracketed:` retry record, exactly as for a veto or a venue
      refusal;
    - after it exists, with `TradeScopeDenied` (#945): a permissions refusal is DEFINITE -- the
      venue did not take the order. The row is marked `rejected` (the status a broker-rejected
      placement already takes in `_run_order`), the `unbracketed:` retry record is ARMED, and a
      CRITICAL `executor.bracket_refused` names it: the position is unprotected, but nothing is
      unknown, and the sweep retries next cycle instead of parking the product's exits behind a
      pending row no venue order backs;
    - after it exists (any other `place_order` raise): NO retry record -- one already standing
      from an earlier attempt is CLEARED -- the `pending` row stays, and a CRITICAL
      `executor.bracket_state_unknown` names it. The venue may be holding that bracket, so a
      retry could double-commit the base; exits on the product fail closed on the row until a
      human reconciles it.

    What is NOT guarded: the bookkeeping around both returns above -- the `repo.set_state` and
    `log_event` calls that record which of the two happened -- runs outside either `try`/`except`.
    A database failure there (a locked file, a disk error) raises out of this function exactly as
    it would anywhere else in the module; only the bracket LEG itself -- the price math and the
    venue call -- is swallowed.
    """
    # #667, and this is the site the fee-dust case actually bites: `qty` here is the size the
    # ENTRY was placed for, and a venue that takes its taker fee out of the received base leaves
    # less than that in the account. A bracket for the ordered size is then a protective order
    # able to sell more than is held -- the "oversized-bracket condition"
    # `_record_observed_fill_quantity` names and declines to fix by cancelling. Sizing it down
    # before it is ever placed cancels nothing.
    qty, held = _clamped_sell_qty(broker, repo, product_id, qty, now_ts)
    intent = OrderIntent(
        product_id=product_id,
        side=Side.SELL,
        qty=qty,
        entry=stop,
        stop=None,
        # The trigger price again, this time where rail 9 can read it. `stop` stays None so rail
        # 7 does not measure a 0% entry-to-stop move and veto the bracket (issue #206).
        protective_stop=stop,
        notional=sizing.spend(qty, stop),
        is_dca=False,
        rule_kind=rule_name,
        # #803: `rule_kind` is the KIND, and it is not an identity. Without the id the row this
        # order belongs to is unrecoverable from the orders ledger, so every protective SELL
        # read "unattributed" while its entry read the rule's name. Callers that hold a position
        # pass `position["rule_id"]`; `None` stays None rather than being guessed from the kind.
        rule_id=rule_id,
        available_base=held,
    )
    # Built BEFORE the call, and inside a try, deliberately. As an inline argument to
    # `_run_order` any exception from here escaped `place_bracket` entirely -- past the
    # `if not result.placed` recovery below -- which is exactly how #799 stranded a filled
    # position: the entry was already on the books and the bookkeeping never ran. A bracket that
    # cannot be BUILT is the same event as a bracket the venue REFUSES, and takes the same path.
    try:
        spec = _bracket_spec(
            product_id,
            qty,
            target,
            stop,
            _base_increment_for(broker, repo, product_id, now_ts),
            _price_increment_for(broker, repo, product_id, now_ts),
        )
    except (BracketPricesUnplaceable, ArithmeticError, ValueError) as exc:
        repo.set_state(
            f"{UNBRACKETED_PREFIX}{product_id}",
            {"stop": stop, "target": target, "qty": qty},
        )
        log_event(
            logger,
            logging.WARNING,
            "executor.bracket_not_placed",
            product=product_id,
            reason=f"the bracket could not be expressed for this venue: {exc}",
            vetoed_by=[],
        )
        return None

    # #799 proposal 2 (plan R5). The ENTRY has already filled when this runs, so NOTHING raised
    # by the bracket leg may escape: an exception here used to unwind through `execute` and
    # `run_once` past `_open_tranche`, and a funded position was left with no ledger row, no exit
    # and no stop for three weeks. The stage decides the recovery. Before the row exists (the
    # preview threw) nothing reached the venue: record the retry exactly like a refusal. After it
    # exists (`place_order` threw) the venue's state is unknown: a retry could double-commit the
    # base, so leave the `pending` row -- `_clear_resting_bracket` fails closed on it -- and say
    # so. `TradeScopeDenied` is included on purpose: `_run_order` has already written the
    # refutation before re-raising, so swallowing it here loses nothing.
    before = {o["id"] for o in repo.get_orders(mode="live", product_id=product_id)}
    try:
        result = _run_order(
            intent,
            broker,
            repo,
            config,
            "autonomous",
            None,
            now_ts,
            spec=spec,
        )
    except TradeScopeDenied as exc:
        # #945: a permissions refusal is DEFINITE -- the venue did not take the order, so there
        # is nothing at the exchange and no unknown to reconcile. The generic handler below books
        # ambiguity (a raise after the row was written MIGHT mean the venue is holding it); this
        # exception says it is not. `_run_order` has already written the trade-scope refutation
        # before re-raising, so nothing is lost by catching it here.
        written = [
            o
            for o in repo.get_orders(mode="live", product_id=product_id)
            if o["id"] not in before and o["side"] == Side.SELL.value
        ]
        if not written:
            # Refused at the PREVIEW, before any row existed: the pre-row refusal of the
            # docstring's first bullet, whatever the exception -- nothing to reject.
            repo.set_state(
                f"{UNBRACKETED_PREFIX}{product_id}",
                {"stop": stop, "target": target, "qty": qty},
            )
            log_event(
                logger,
                logging.WARNING,
                "executor.bracket_not_placed",
                product=product_id,
                reason=f"the venue refused the bracket leg on permissions before it was "
                f"placed: {exc!r}",
                vetoed_by=[],
            )
        else:
            # The row this wrote is `pending`; the venue refused it outright, so `rejected` is
            # the fact (the same status a broker-rejected placement takes). ARM the retry -- the
            # sweep is driven from the ledger and `unbracketed:`, and a `rejected` row is not a
            # resting one, so nothing blocks it from re-placing next cycle.
            repo.update_order(written[-1]["id"], status="rejected", updated_at=now_ts)
            repo.set_state(
                f"{UNBRACKETED_PREFIX}{product_id}",
                {"stop": stop, "target": target, "qty": qty},
            )
            log_event(
                logger,
                logging.CRITICAL,
                BRACKET_REFUSED_EVENT,
                product=product_id,
                order_id=written[-1]["id"],
                reason=repr(exc),
                detail=(
                    "the venue refused the bracket leg outright on permissions: no order "
                    "rests at the exchange. The row is rejected and the sweep retries next "
                    "cycle; until one is accepted, the position has no stop"
                ),
            )
        return None
    except Exception as exc:  # noqa: BLE001 -- see the comment above
        written = [
            o
            for o in repo.get_orders(mode="live", product_id=product_id)
            if o["id"] not in before and o["side"] == Side.SELL.value
        ]
        if not written:
            repo.set_state(
                f"{UNBRACKETED_PREFIX}{product_id}",
                {"stop": stop, "target": target, "qty": qty},
            )
            log_event(
                logger,
                logging.WARNING,
                "executor.bracket_not_placed",
                product=product_id,
                reason=f"the bracket leg raised before reaching the venue: {exc!r}",
                vetoed_by=[],
            )
        else:
            # CLEARED, not merely left unwritten. When this call IS the sweep's retry
            # (`reconcile.reconcile_unbracketed_positions`), the record from the first attempt is
            # still standing, and the tranche still names no bracket -- so the next sweep would
            # place a second bracket against base the first may already commit.
            repo.set_state(f"{UNBRACKETED_PREFIX}{product_id}", None)
            log_event(
                logger,
                logging.CRITICAL,
                BRACKET_STATE_UNKNOWN_EVENT,
                product=product_id,
                order_id=written[-1]["id"],
                reason=repr(exc),
                detail=(
                    "the entry filled and its bracket's placement raised after the order row "
                    "was written: the venue may be holding it. Nothing will re-place it; "
                    "exits on this product wait until a human reconciles the row"
                ),
            )
        return None
    if not result.placed:
        # The entry has ALREADY filled by the time we get here, so this is a real position with
        # no stop at the exchange -- not a trade that simply did not happen. Record the levels so
        # `reconcile.reconcile_unbracketed_positions` can retry next cycle from the numbers the
        # rule actually produced; without them the retry has nothing to place and the position
        # stays naked until a human intervenes (issue #195).
        repo.set_state(
            f"{UNBRACKETED_PREFIX}{product_id}",
            {"stop": stop, "target": target, "qty": qty},
        )
        log_event(
            logger,
            logging.WARNING,
            "executor.bracket_not_placed",
            product=product_id,
            reason=result.reason,
            vetoed_by=result.vetoed_by,
        )
        return None

    repo.set_state(f"open_stop:{product_id}", stop)
    repo.set_state(f"open_target:{product_id}", target)
    # Retire the retry trigger, if this call WAS the retry. Left set, the sweep would re-place a
    # bracket the position already holds on every later cycle -- rejected for insufficient funds,
    # since the resting bracket already commits the inventory.
    repo.set_state(f"{UNBRACKETED_PREFIX}{product_id}", None)
    log_event(
        logger,
        logging.INFO,
        "executor.bracket_placed",
        product=product_id,
        order_id=result.order_id,
        stop=stop,
        target=target,
    )
    return result.order_id


# -- partial scale-out --------------------------------------------------------------------------


def scale_out(
    broker: Any,
    repo: Repository,
    config: Config,
    product_id: str,
    qty: Decimal,
    exit_price: Decimal,
    rule_name: str,
    now_ts: int,
    rule_id: int | None = None,
) -> ExecutionResult:
    """Sell `qty` of an open position and RESIZE its protective bracket down to the remainder.

    The rule-driven profit-take -- "sell half at the first target, let the rest run" -- and the
    one primitive in this module that changes how much a position is worth AND how much of it is
    protected in the same breath. Both halves happen here, because a caller that did one without
    the other would be worse than a caller that did neither.

    **Why the sell alone was never enough.** Until #502 this function placed the SELL through
    `_run_order` and stopped. `_run_order` is the pipeline BELOW `execute`, so the partial sell
    skipped `_clear_resting_bracket` -- and the resting native bracket commits the ENTIRE base
    position. On spot the base is locked and the partial SELL is simply rejected; if it did fill,
    a bracket sized for the whole position is left able to sell inventory no longer held. Nor
    was any outcome recorded, so the profit taken here vanished and the runner's eventual
    break-even stop-out was booked as the trade's only result: rail 16 counting a net winner as
    a loss. `test_scale_out_has_no_production_caller` was the tripwire holding the door shut on
    all of that, and it is retired with this change rather than by it.

    **The choreography, and why it is in this order.**

    1. The crash ledger is written FIRST, before any venue call (#519's pattern -- see
       `_roll_stop`, which this deliberately mirrors line for line). Everything after it can die
       mid-flight, and the cancel below removes the position's only protection.
    2. The resting bracket is CANCELLED. It has to go first: it already commits the whole
       position, so a partial SELL placed beside it is the base-locked rejection above.
    3. The partial SELL is placed, through the same guard -> preview -> place -> log pipeline as
       every other order (autonomous because it is system-initiated, never guard-exempt).
    4. The sold fraction is BOOKED against the `positions` ledger -- FIFO, the tranche it stops
       inside reduced rather than closed (`streak.book_exit`). This must happen before the
       re-place, because the sweep sizes a healing bracket from the tranche's `qty`.
    5. A bracket for the REMAINDER is placed at the levels the position already had.

    **Re-placing SMALLER is the genuinely new behaviour.** `_roll_stop` cancels and re-places at
    the SAME quantity at a new price; this re-places at the same price at a NEW quantity. The
    order itself needs nothing new -- `BracketGTC` has expressed it since #569 -- but no path
    before this one asked the venue to protect less than it did a moment ago.

    **Refusals, all before the venue is touched.** A non-positive `qty`; a `qty` at or above what
    is held (that is a full exit, and a full exit is `execute`'s EXIT path, which also retires
    `position_rule:` and the rest of the per-position state this function does not own); and a
    position with no recorded `open_stop`/`open_target`. The last is the subtle one: without
    levels there is nothing to re-place, so cancelling would leave the remainder naked with no
    ledger entry saying so -- and that silence is worse than not scaling out at all.
    """
    if qty <= 0:
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=f"scale_out: qty must be positive, got {qty}",
        )

    held, _avg_cost = _held_position(repo, product_id)
    if qty >= held:
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=(
                f"scale_out: {qty} is not a fraction of the {held} held in {product_id} -- a "
                "full exit must go through execute()'s EXIT path, which also retires the "
                "position's rule ownership and levels"
            ),
        )
    # #667. `held` above is the LEDGER's holding; clamp the partial to the VENUE's before the
    # remainder is derived from it, so the crash-ledger record and the log both describe the
    # sequence that is actually about to run. Under no drift this changes nothing at all -- a
    # scale-out is a fraction of the position by construction, so the clamp binds only when the
    # books and the account genuinely disagree.
    qty, venue_held = _clamped_sell_qty(broker, repo, product_id, qty, now_ts)
    remainder = held - qty

    stop = repo.get_state(f"open_stop:{product_id}")
    target = repo.get_state(f"open_target:{product_id}")
    if stop is None or target is None:
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=(
                f"scale_out: no open_stop/open_target recorded for {product_id} -- refusing to "
                "cancel a bracket that could not then be re-placed for the remainder, which "
                "would leave the rest of the position unprotected and with no levels to heal "
                "from"
            ),
        )

    log_event(
        logger,
        logging.INFO,
        "executor.scale_out_requested",
        product=product_id,
        qty=qty,
        exit_price=exit_price,
        rule=rule_name,
        remainder=remainder,
    )

    # THE CRASH LEDGER, written BEFORE the venue is touched (#519), for the same reason and with
    # the same key as `_roll_stop`: the cancel below is not atomic with the re-place at the end,
    # and a process that dies in the gap must leave behind something the next cycle's sweep can
    # converge -- not a live position that looks exactly like a DCA holding with no stop.
    #
    # The `qty` recorded is the REMAINDER, the size this sequence intends to end at. Note the
    # sweep does not read it: `reconcile_unbracketed_positions` sizes from the TRANCHE ("the
    # ledger is what is actually held now") and takes only the levels from here. That is what
    # makes the record correct in BOTH crash windows rather than only one -- die before the sell
    # and the tranche still says the full size, so the sweep heals the full position; die after
    # the sell is booked and the tranche says the remainder, so it heals the remainder.
    repo.set_state(
        f"{UNBRACKETED_PREFIX}{product_id}",
        {"stop": stop, "target": target, "qty": remainder},
    )

    if not _clear_resting_bracket(broker, repo, product_id, now_ts):
        # Nothing was cancelled, so the bracket is still resting and the position is still fully
        # protected. The ledger record just written is LEFT STANDING and is harmless for exactly
        # the reason `_roll_stop` documents: the sweep skips any product whose bracket is still
        # resting, and the levels it holds are the ones already in force.
        return ExecutionResult(
            placed=False,
            order_id=None,
            vetoed_by=[],
            preview=None,
            reason=(
                f"could not cancel the resting exit bracket for {product_id} -- refusing to "
                "place a partial SELL that would be rejected for insufficient funds, or would "
                "fill and leave a live bracket able to sell inventory we no longer hold"
            ),
        )

    intent = OrderIntent(
        product_id=product_id,
        side=Side.SELL,
        qty=qty,
        entry=exit_price,
        stop=None,
        notional=sizing.spend(qty, exit_price),
        is_dca=False,
        rule_kind=rule_name,
        rule_id=rule_id,  # #803, as in `place_bracket` above
        available_base=venue_held,
    )
    result = _run_order(intent, broker, repo, config, "autonomous", None, now_ts)

    if not result.placed:
        # The bracket is already cancelled and the sell did not happen, so the FULL position is
        # naked right now. The ledger record stays standing -- it is what the sweep re-places
        # from -- and the sweep will size it from the tranche, which still says the full
        # quantity because nothing was booked. The CRITICAL is not downgraded on the strength of
        # that automatic recovery: this deployment cycles once per UTC day.
        log_event(
            logger,
            logging.CRITICAL,
            "executor.position_unprotected",
            product=product_id,
            reason=result.reason,
            attempted_qty=str(qty),
            detail=(
                "the resting bracket was cancelled for a partial scale-out and the SELL was "
                "then REJECTED -- the whole position currently has no protective stop at the "
                "exchange. The unbracketed record is retained so the next cycle's sweep "
                "re-places it at the full held size."
            ),
        )
        return result

    _book_scale_out(repo, config, product_id, result.order_id, now_ts)

    # #893: size the replacement bracket from what the ledger ACTUALLY holds after
    # `_book_scale_out`, never from the pre-sale `remainder`. `_book_scale_out` reduces the
    # tranche by `filled_quantity or qty`: hold 0.2, scale out 0.1, and fill only 0.06, and the
    # ledger holds 0.14 while pre-sale `remainder` is 0.1. `place_bracket` only clamps down, so
    # passing `remainder` leaves the 0.04 unsold excess unprotected AND unrecorded (a resting
    # bracket makes `reconcile_unbracketed_positions` skip the product). Reading
    # `get_open_positions` first also preserves `_book_scale_out`'s conservative full-tranche
    # fallback when an exit has no observed fill price; `_held_position` covers legacy
    # orders-only callers that carry no `positions` rows. Retiring pre-ledger orders-only support
    # would drop the fallback here to `sum` over `open_positions` alone.
    open_positions = repo.get_open_positions(product_id)
    rebracket_qty = (
        sum((p["qty"] for p in open_positions), Decimal("0"))
        if open_positions
        else _held_position(repo, product_id)[0]
    )
    if rebracket_qty <= 0:
        # Only reachable if the venue filled >= the whole holding on a partial SELL; `BracketGTC`
        # rejects a non-positive size, so retire the bracket state cleanly rather than failing
        # `_bracket_spec` on qty=0.
        repo.set_state(f"position_rule:{product_id}", None)
        repo.set_state(f"open_stop:{product_id}", None)
        repo.set_state(f"open_target:{product_id}", None)
        repo.set_state(f"{UNBRACKETED_PREFIX}{product_id}", None)
        return replace(result, bracket_order_id=None)

    # The remainder's bracket, at the levels the position already had. `place_bracket` owns the
    # rest of the protocol on both outcomes: it writes `open_stop`/`open_target` and clears the
    # crash ledger on success, and re-writes the ledger (now sized from the tranche the booking
    # just shrank) and warns on a veto or rejection.
    bracket_order_id = place_bracket(
        broker,
        repo,
        config,
        product_id=product_id,
        qty=rebracket_qty,
        stop=stop,
        target=target,
        rule_name=rule_name,
        now_ts=now_ts,
        rule_id=rule_id,  # #803 -- the resized bracket belongs to the same rule as the scale-out
    )
    if bracket_order_id is None:
        # #892. `place_bracket` CLEARS the `unbracketed:` record on its way out when
        # `place_order` itself raised (#799, plan R5) -- the venue may be holding that bracket,
        # so it deliberately leaves no retry trigger behind. A plain veto or rejection, by
        # contrast, re-writes the record so the next sweep retries. Reading the record back
        # after the call is the only way this caller can tell which of the two happened -- it
        # already returned, and both outcomes report the same `bracket_order_id is None`.
        retry_scheduled = repo.get_state(f"{UNBRACKETED_PREFIX}{product_id}") is not None
        detail = (
            (
                "the partial SELL filled but the REMAINDER's bracket was vetoed or rejected -- "
                "the rest of the position has no protective stop at the exchange. The "
                "unbracketed record is retained so the next cycle's sweep re-places it."
            )
            if retry_scheduled
            else (
                "the partial SELL filled but the REMAINDER's bracket leg raised after its order "
                "row was written -- the venue may be holding it, so the bracket's state is "
                "unknown. Nothing will re-place it; a human must reconcile the pending row."
            )
        )
        log_event(
            logger,
            logging.CRITICAL,
            "executor.position_unprotected",
            product=product_id,
            attempted_qty=str(rebracket_qty),
            retry_scheduled=retry_scheduled,
            detail=detail,
        )
    else:
        # Repoint the surviving tranche at the new bracket, for the reason `_roll_stop`
        # documents: `get_position_for_bracket` is the ONE linkage direction reconciliation has,
        # and a tranche still naming the bracket cancelled above would orphan this one's
        # eventual fill -- dropping the `trade_outcomes` row that closes the scaled-out trade,
        # which is the very row this function exists to make correct.
        for position in repo.get_open_positions(product_id):
            repo.set_position_bracket(position["id"], bracket_order_id)

    return replace(result, bracket_order_id=bracket_order_id)


def _book_scale_out(
    repo: Repository,
    config: Config,
    product_id: str,
    order_id: int | None,
    now_ts: int,
) -> None:
    """Attribute a filled partial SELL to the `positions` ledger (#502).

    Booking lives INSIDE `scale_out` rather than in its caller so that wiring a rule to this
    primitive cannot get half of it. The tripwire that used to stand here said "before wiring
    it: cancel/resize the resting bracket, AND record a trade outcome" -- two obligations on a
    caller that does not exist yet. A caller cannot forget an obligation it does not carry.

    The quantity booked is the VENUE's (`filled_quantity`, falling back to the ordered size when
    the status endpoint said nothing), never the requested one: a scale-out the venue filled
    short must reduce the tranche by what actually sold, or the ledger claims base was released
    that the account still holds.

    A sell with no observed fill PRICE is not booked, matching `_handle_exits` and
    `record_closed_trade`: inventing an exit price would fabricate the P&L that feeds rail 16.
    The tranche then keeps its full size, which is the conservative direction -- the sweep will
    size a healing bracket for MORE than is held and be refused loudly, rather than for less and
    leave part of the position quietly unprotected.
    """
    exit_order = repo.get_order(order_id) if order_id is not None else None
    if exit_order is None or exit_order["actual_fill"] is None:
        log_event(
            logger,
            logging.WARNING,
            "executor.scale_out_unbooked",
            product=product_id,
            order_id=order_id,
            detail=(
                "the partial SELL was placed but carries no observed fill price, so no ledger "
                "attribution was made -- the tranche keeps its full size and its outcome will "
                "be computed against a quantity larger than is now held"
            ),
        )
        return

    sold = exit_order.get("filled_quantity") or exit_order["qty"]
    streak.book_exit(
        repo,
        config,
        product_id=product_id,
        exit_order=exit_order,
        sold_qty=sold,
        # A scale-out is a rule-driven profit-take and never DCA: the `OrderIntent` above already
        # commits to that (`is_dca=False`), so deriving a different answer here would have the
        # rails and the streak disagree about the same order. DCA accumulates on a fixed budget
        # and has no target to take half off at.
        is_dca=False,
        now_ts=now_ts,
    )


# -- sleeve reductions, preview only (#857, plan P7) -------------------------------------------


@dataclass(frozen=True)
class ReduceResult:
    """What `reduce` did with one `Reduction`: the proposal it recorded and why.

    `decision` is the proposal row's (`preview` or `vetoed` in this build); `vetoed_by` is the
    rails' violations, empty for a sleeve-level refusal such as `below_one_increment`, whose
    reason is on the row's `rails.sleeve`; `legs` is how many per-order legs (one per cycle)
    the sale needs under rail 2 (R11), `0` when no leg can be expressed.

    `total_qty` is the WHOLE sale -- capped at the ledger's holding and clamped to the venue's
    -- of which the row's `qty` is only the first leg (also recorded as the row's
    `rails.total_qty`). Without it a sliced proposal reads "sell one leg, N legs" and nowhere says
    how much the sale is. `None` when no sale was sized at all (`nothing_held`, `superseded`).

    `repeats_previous` is set by the cycle (`agent._handle_reductions`), never here: `True` when
    this row is a refusal that repeats its product's previous one
    (`sleeve.repeats_previous_refusal`). The row is recorded either way; `sleeve.proposal` is
    sent only when it is `False`, so a veto repeated daily is one alert, not one per day.
    """

    product_id: str
    rule_kind: str
    proposal_id: int | None
    decision: str
    vetoed_by: list[str]
    legs: int
    reason: str
    total_qty: Decimal | None = None
    repeats_previous: bool = False


def reduce(
    reduction: Reduction,
    *,
    broker: Any,
    repo: Repository,
    config: Config,
    holding: Holding,
    costs: SellCosts,
    rule_id: int | None,
    rule_status: str,
    now_ts: int,
    offline: bool = False,
) -> ReduceResult:
    """A sleeve `Reduction`, taken as far as the venue's quote and no further (plan R17).

    PREVIEW ONLY IN THIS BUILD. The order is `scale_out`'s front half and nothing of its back
    half: size to what is held, clamp to what the VENUE holds (#667, the one entry point every
    SELL uses), slice to rail 2 (R11), build the SELL intent, `guards.check`, express the spec,
    `preview_order` -- then RECORD one proposal (`sleeve.record_proposal`) and stop.

    It never calls `_clear_resting_bracket` (that CANCELS at the exchange), `insert_order`, or
    `place_order`/`_run_order`: a proposal must not touch the venue's order book or keel's
    `orders` table. `tests/execution/test_sell_side_invariants.py` pins that by AST scan, and
    `tests/execution/test_reduce.py` with spies for every decision.

    **Never more than is held (#900).** The sale is capped at the ledger's `holding.qty`, then
    clamped to the venue's `Balance.total`, so a tranche booked before #905 at its ORDERED size
    cannot size a sale the account cannot fill. The proposal's `rails.unverified_fill_orders`
    names the filled BUYs the venue never sized, which such a tranche was booked from.

    **Never raises for a venue failure (Review Focus 4).** A preview that throws is recorded
    with the fallback fee and `rails.preview_error`, because a cycle must not die on a proposal
    -- the DCA buy after it in the same cycle is the operator's plan. A `TradeScopeDenied` is
    recorded the same way and nowhere else (R79, #944): writing the trade-scope refutation here,
    as R-P7-2 first had it, let a rule that can place nothing halt the next day's DCA buys over a
    fee quote; if the scope is really gone, the next BUY's own preview refuses on its own, and
    #233's refutation stays what it was -- a placement-path fact. A venue answer whose fee is
    not a fact -- zero, a synthetic estimate, or one carrying errors -- also falls back, and
    says why in `rails.fee_fallback_reason`.

    `offline=True` (a paper cycle, R18, or a paper-STATUS rule on a live one, R78) touches no
    broker: the offline rails run, their skipped list is
    recorded, and the fee is the fallback. `broker=None` with `offline=False` is a DIFFERENT
    case -- every rail still runs (nothing is skipped) -- and is recorded with
    `rails.fee_fallback_reason` set to say the venue was never asked, so the row cannot be read
    as a preview that merely fell back on its own.
    """
    product_id = reduction.product_id
    live = not offline and broker is not None
    rails: dict[str, Any] = {
        "violations": [],
        "skipped": [],
        "preview_error": None,
        "fee_fallback_reason": None,
        "unverified_fill_orders": sleeve.unverified_fill_orders(repo, product_id),
    }

    def _record(sale: Reduction, decision: str, fee: Decimal, source: str, legs: int) -> int:
        return sleeve.record_proposal(
            repo,
            reduction=sale,
            rule_id=rule_id,
            rule_status=rule_status,
            holding=holding,
            costs=costs,
            decision=decision,
            rails=rails,
            expected_fee=fee,
            fee_source=source,
            legs=legs,
            now_ts=now_ts,
        )

    def _sleeve_veto(why: str, reason: str, sale: Reduction | None = None) -> ReduceResult:
        # `sale` is the CAPPED reduction (post holding-cap, post venue-clamp) when one exists --
        # `below_one_increment` is reached only after `total` is computed, so the row must record
        # what was actually being sold, not the rule's uncapped ask (#911). `nothing_held` is
        # reached BEFORE any cap is meaningful (`total <= 0`), and a `Reduction` of qty <= 0
        # cannot even be built, so it falls back to the original `reduction` -- its net is NULL
        # regardless, since there is no lot for `record_proposal` to consume.
        priced = reduction if sale is None else sale
        rails["sleeve"] = why
        fee = priced.qty * priced.expected_price * costs.fee_pct
        pid = _record(priced, "vetoed", fee, costs.fee_source, 0)
        return ReduceResult(
            product_id,
            reduction.reason,
            pid,
            "vetoed",
            [],
            0,
            reason,
            None if sale is None else sale.qty,
        )

    total = min(reduction.qty, holding.qty)
    if total <= 0:
        return _sleeve_veto("nothing_held", "the ledger holds nothing of this product to sell")

    increment: Decimal | None = None
    held: Decimal | None = None
    if live:
        increment = _base_increment_for(broker, repo, product_id, now_ts)
        total, held = _clamped_sell_qty(broker, repo, product_id, total, now_ts)
    # The whole sale, of which the row's `qty` is one leg (see `ReduceResult.total_qty`). Text,
    # like every other figure in this JSON column's siblings: exact, never a float.
    rails["total_qty"] = str(total)
    leg_qty, legs = sleeve.slice_qty(
        total,
        reduction.expected_price,
        max_per_order_usd=config.caps.max_per_order_usd,
        base_increment=increment,
    )
    if legs == 0:
        return _sleeve_veto(
            "below_one_increment",
            "one leg cannot be expressed in the venue's increment",
            replace(reduction, qty=total),
        )

    leg = replace(reduction, qty=leg_qty)
    fallback_fee = leg_qty * reduction.expected_price * costs.fee_pct
    intent = OrderIntent(
        product_id=product_id,
        side=Side.SELL,
        qty=leg_qty,
        entry=reduction.expected_price,
        stop=None,
        notional=sizing.spend(leg_qty, reduction.expected_price),
        is_dca=False,  # no rail reads `is_dca` on a sell (spec §3.2)
        rule_kind=reduction.reason,
        rule_id=rule_id,
        base_increment=increment,
        available_base=held,
    )
    verdict = guards.check(intent, repo, config, now_ts, offline=offline)
    rails["violations"] = list(verdict.violations)
    rails["skipped"] = list(verdict.skipped_rails)
    if not verdict.ok:
        pid = _record(leg, "vetoed", fallback_fee, costs.fee_source, legs)
        return ReduceResult(
            product_id,
            reduction.reason,
            pid,
            "vetoed",
            list(verdict.violations),
            legs,
            "vetoed by guards",
            total,
        )

    fee, source = fallback_fee, costs.fee_source
    if live:
        try:
            preview = broker.preview_order(_order_spec(intent))
        except TradeScopeDenied as exc:
            # R79 (#944): the refusal stays on THIS row. R-P7-2's refutation write here let a
            # rule that can place nothing -- a preview is a fee quote, not an order -- refute
            # the credential rail 20 reads and halt the next day's DCA buys. If the trade scope
            # is really gone, the next BUY's own preview refuses on its own, exactly as it did
            # before any sleeve rule existed; #233's refutation stays a placement-path fact.
            # Logged at WARNING, not through `_log_trade_scope_refusal`: that event is ERROR
            # because it is the one an operator greps for when entries STOP, and a proposal's
            # refusal must not file itself among causes of that.
            log_event(
                logger,
                logging.WARNING,
                "executor.reduce_preview_denied",
                product=product_id,
                reason=repr(exc),
            )
            rails["preview_error"] = repr(exc)
        except Exception as exc:  # noqa: BLE001 -- see the docstring: never die on a proposal
            log_venue_failure(logger, "executor.reduce_preview_failed", product=product_id)
            rails["preview_error"] = repr(exc)
        else:
            if preview.synthetic:
                rails["fee_fallback_reason"] = "preview is a synthetic estimate"
            elif preview.errors:
                rails["fee_fallback_reason"] = "venue preview reported errors: " + "; ".join(
                    preview.errors
                )
            elif not preview.est_fee.is_finite() or preview.est_fee <= 0:
                rails["fee_fallback_reason"] = "venue preview carried no commission"
            else:
                fee, source = preview.est_fee, sleeve.VENUE_FEE_SOURCE
    elif not offline:
        # `broker is None` with `offline=False`: `live` is False for lack of a broker, not
        # because the caller asked to skip the venue (that is `offline=True`, which already
        # skips every state rail and needs no further explanation). Every rail above still ran
        # in full -- `rails["skipped"]` is empty, unlike the offline path -- so without this the
        # row reads exactly like a preview that fell back on its own, when the venue was in fact
        # never asked at all.
        rails["fee_fallback_reason"] = "no broker: the venue was not asked for a quote"

    pid = _record(leg, "preview", fee, source, legs)
    log_event(
        logger,
        logging.INFO,
        "executor.reduction_proposed",
        product=product_id,
        rule=reduction.reason,
        rule_id=rule_id,
        proposal_id=pid,
        legs=legs,
        fee_source=source,
    )
    return ReduceResult(
        product_id,
        reduction.reason,
        pid,
        "preview",
        [],
        legs,
        "preview only: nothing placed",
        total,
    )


# -- stop management: break-even roll + ATR trailing -------------------------------------------


def _roll_stop(
    broker: Any,
    repo: Repository,
    config: Config,
    product_id: str,
    old_stop_order_id: int,
    new_stop: Decimal,
    qty: Decimal,
    rule_name: str,
    now_ts: int,
) -> int | None:
    """Cancel the existing protective stop leg and replace it at `new_stop`.

    Refuses (returns `None`, the existing stop stays in force) if `new_stop` would widen the
    last-recorded `open_stop:<product_id>` -- ratchet-only, mirroring rail 9's invariant for
    entries. The replacement order still runs through `guards.check` (allowlist/caps/kill-switch/
    etc. -- every order, no exceptions) before it is placed.

    **The kill-switch window inside a roll.** A cancel is not rail-gated -- it REMOVES risk, and
    there is nothing for a guard to veto -- so a kill switch that engages mid-roll, AFTER the
    cancel, fails only the REPLACEMENT: rail 12 fails every order closed and the position is left
    unbracketed until the switch clears. Never trading against a thrown switch is the correct
    failure direction, but the window must be understood, not discovered: the CRITICAL below is
    loud, and `reconcile_unbracketed_positions` heals from the crash ledger when cycles resume.

    **The cancel-then-place window is not atomic and cannot be made so** (see the comment at the
    cancel below). What it CAN be is recoverable: an `unbracketed:<product_id>` record is written
    before the venue is touched and cleared only once the replacement rests, so a process that
    dies anywhere in between leaves levels the next cycle's sweep re-places from. Before #519 that
    record did not exist here and one crash window was not merely unprotected but SILENT --
    indistinguishable from a DCA tranche, which legitimately carries no stop.
    """
    prior_stop = repo.get_state(f"open_stop:{product_id}")
    if prior_stop is not None and new_stop < prior_stop:
        log_event(
            logger,
            logging.INFO,
            "executor.stop_roll_refused",
            product=product_id,
            new_stop=new_stop,
            prior_stop=prior_stop,
        )
        return None

    # Read BEFORE the cancel-and-replace below, while the tranche still names the OLD bracket:
    # the success path repoints it to the replacement, after which this id resolves to nothing.
    rolled_position = repo.get_position_for_bracket(old_stop_order_id)

    target = repo.get_state(f"open_target:{product_id}")
    if target is None:
        log_event(
            logger,
            logging.WARNING,
            "executor.stop_roll_refused",
            product=product_id,
            reason="no open_target recorded -- cannot re-place the bracket",
        )
        return None

    # A stop AT OR ABOVE the target is not a tighter stop; it is a coin flip.
    #
    # The replacement is a single native bracket carrying both prices, so a stop that has caught
    # up with the target describes two exits racing at the same level, where whichever side the
    # venue evaluates first decides whether this position took a profit or a loss.
    # `keel_broker_api.orders.BracketGTC` refuses exactly this shape at construction -- "a coin
    # flip wearing a protective order's name" -- and the spec built below IS one of those
    # (#524/#569: every order this module places is a port value now), so the construction check
    # itself is one line behind this guard. #560 added this earlier, explicit refusal for the
    # same hazard because it predates the spec-shaped live path; it stays because it refuses
    # BEFORE the cancel, leaving the existing bracket in force.
    #
    # Reachable rather than theoretical: `trail_stop_atr` computes `price - atr * multiplier` and
    # the live agent cycles ONCE A DAY, so a gap through the target that has not yet been
    # reconciled leaves a position whose recorded target sits below the newly computed stop.
    #
    # Refusing here is the conservative half: the roll is abandoned and the EXISTING bracket stays
    # in force, so the position keeps the protection it already had. Placing the inverted pair
    # instead would cancel a working bracket to install a coin flip -- and if the venue refused it,
    # leave the position naked until the next sweep.
    if new_stop >= target:
        log_event(
            logger,
            logging.WARNING,
            "executor.stop_roll_refused",
            product=product_id,
            new_stop=new_stop,
            target=target,
            reason="new_stop is at or above the target -- the existing bracket stays in force",
        )
        return None

    # THE CRASH LEDGER, written BEFORE the venue is touched (#519).
    #
    # Everything below this line can die mid-flight, and until this record existed one of those
    # deaths was SILENT. `_run_order` marks the old bracket `canceled` locally and then places the
    # replacement; a process that dies in between left no resting bracket, no `unbracketed:`
    # record, and therefore nothing for `reconcile_unbracketed_positions` to act on -- it took the
    # skip branch that exists for DCA and the position stayed naked with no CRITICAL, looking
    # exactly like a holding that carries no stop by design.
    #
    # Writing the intent first turns every one of those deaths into a state the existing sweep
    # already converges: next cycle it finds no resting bracket, finds these levels, and re-places
    # from them. The record is deliberately the SAME key `place_bracket` uses rather than a new
    # `roll_intent:` one -- the sweep, its ledger-sized qty, its escalation and its
    # clear-on-success semantics are written and tested once, and a second key would mean a second
    # healer to keep correct.
    #
    # A record left behind by an aborted roll is harmless: the sweep skips any product whose
    # bracket is still resting, and the levels it holds are ratchet-consistent either way.
    repo.set_state(
        f"{UNBRACKETED_PREFIX}{product_id}",
        {"stop": new_stop, "target": target, "qty": qty},
    )

    # CANCEL FIRST, then place. This inverts the old two-leg order of operations, and it has to:
    # the resting native bracket already commits the whole position, so placing a replacement
    # first would be rejected for insufficient funds. `edit_order` cannot avoid the inversion
    # either -- it accepts only limit-GTC orders and edits only size/price, never
    # `stop_trigger_price`. The cost is a brief window in which the position has NO protective
    # stop; that is the trade-off the native bracket imposes, and the failure path below is why
    # it must never be silent.
    old_order = repo.get_order(old_stop_order_id)
    # BOTH resting statuses (#446): a `partially_filled` old bracket still commits its unfilled
    # remainder at the venue, and placing the replacement without cancelling it is the same
    # double-commit (or base-locked rejection) the cancel-first inversion exists to avoid.
    # Pre-#446 this `== "pending"` test was correct only because a partial stayed `pending`.
    if old_order is not None and old_order["status"] in RESTING_STATUSES:
        _cancel_at_exchange(broker, repo, old_order)
        repo.update_order(old_stop_order_id, status="canceled", updated_at=now_ts)

    # #667, read AFTER the cancel above -- which is free, and worth saying why it is free. The
    # holding is `Balance.total`, so it does not move when a resting bracket is cancelled; had
    # this used `Balance.available` the number would jump from ~0 to the full position across
    # that line, and every roll would depend on which side of the cancel it was read.
    qty, held = _clamped_sell_qty(broker, repo, product_id, qty, now_ts)
    intent = OrderIntent(
        product_id=product_id,
        side=Side.SELL,
        qty=qty,
        entry=new_stop,
        stop=None,
        # Belt and braces: this function already refuses a widening roll above, but that check is
        # local and overridable by a future caller, whereas rail 9 is not (issue #206).
        protective_stop=new_stop,
        notional=sizing.spend(qty, new_stop),
        is_dca=False,
        rule_kind=rule_name,
        # #803: resolved HERE rather than threaded through `_roll_stop`'s three public wrappers,
        # because this function already holds the one thing that identifies the owner --
        # `old_stop_order_id`, the bracket the tranche currently names. Reading the ledger is
        # also the more honest source than a `rule_id` passed down a call chain: it is the same
        # lookup the success path below already does to repoint the tranche. `None` (a tranche
        # predating v21, or a bracket no tranche names) stays None, exactly as `rule_kind` alone
        # behaved before -- a roll must never fail over missing attribution.
        rule_id=(rolled_position or {}).get("rule_id"),
        available_base=held,
    )
    # Built BEFORE the call and inside a try, for the same reason `place_bracket` is -- and more
    # urgently. The old bracket is ALREADY CANCELLED by the time we get here, so an exception
    # escaping this line leaves the position naked AND skips the CRITICAL below, which is
    # strictly worse than the #799 shape it shares. A replacement that cannot be BUILT is the
    # same event as one the venue REJECTS, and takes the same path.
    try:
        spec = _bracket_spec(
            product_id,
            qty,
            target,
            new_stop,
            _base_increment_for(broker, repo, product_id, now_ts),
            _price_increment_for(broker, repo, product_id, now_ts),
        )
    except (BracketPricesUnplaceable, ArithmeticError, ValueError) as exc:
        log_event(
            logger,
            logging.CRITICAL,
            "executor.position_unprotected",
            product=product_id,
            reason=f"the replacement bracket could not be expressed for this venue: {exc}",
            attempted_stop=new_stop,
            cancelled_order_id=old_stop_order_id,
            detail=(
                "the previous bracket was cancelled and its replacement could not be BUILT -- "
                "this position currently has no protective stop at the exchange. The "
                "unbracketed record is retained so the next cycle's sweep re-places it."
            ),
        )
        return None

    result = _run_order(
        intent,
        broker,
        repo,
        config,
        "autonomous",
        None,
        now_ts,
        spec=spec,
    )
    if not result.placed:
        # The old bracket is already cancelled, so the position is NAKED right now. The
        # `unbracketed:` record written before the cancel is DELIBERATELY LEFT STANDING: it is
        # what `reconcile_unbracketed_positions` re-places from on the next cycle (#519).
        #
        # The CRITICAL stays regardless. Automatic recovery next cycle is not a reason to
        # downgrade an alert about a position that is unprotected RIGHT NOW -- the deployment
        # cycles once per UTC day, so "next cycle" can be up to a day away. Never downgrade this.
        log_event(
            logger,
            logging.CRITICAL,
            "executor.position_unprotected",
            product=product_id,
            reason=result.reason,
            attempted_stop=new_stop,
            cancelled_order_id=old_stop_order_id,
            detail=(
                "the previous bracket was cancelled and its replacement was REJECTED -- this "
                "position currently has no protective stop at the exchange. The unbracketed "
                "record is retained so the next cycle's sweep re-places it."
            ),
        )
        return None

    repo.set_state(f"open_stop:{product_id}", new_stop)
    repo.set_state(f"open_target:{product_id}", target)
    # The replacement is resting, so the crash ledger has served its purpose. Clearing it matches
    # `place_bracket`'s own success path; leaving it would have the sweep re-place a bracket that
    # already exists on the next cycle.
    repo.set_state(f"{UNBRACKETED_PREFIX}{product_id}", None)
    # Repoint the owning tranche at the replacement (#502). `get_position_for_bracket` is the
    # ONE linkage direction reconciliation has: it resolves a bracket FILL back to the trade it
    # closed. Until rolls were reachable this link could not go stale here -- `place_bracket`
    # and the sweep's re-place both set it -- but a roll that cancels the bracket a tranche
    # names and leaves the name behind orphans the replacement: when it eventually fills, the
    # fill resolves to no tranche, its `trade_outcomes` row is dropped, and rail 16 miscounts a
    # managed winner as nothing at all. `None` (no tranche names the old order -- e.g. a tranche
    # predating the ledger) is skipped silently: the roll is still correct, only the attribution
    # is absent, exactly as it was before the ledger existed.
    position = repo.get_position_for_bracket(old_stop_order_id)
    if position is not None:
        repo.set_position_bracket(position["id"], result.order_id)
    log_event(
        logger,
        logging.INFO,
        "executor.stop_rolled",
        product=product_id,
        prior_stop=prior_stop,
        new_stop=new_stop,
        order_id=result.order_id,
    )
    return result.order_id


def roll_stop_to(
    broker: Any,
    repo: Repository,
    config: Config,
    product_id: str,
    old_stop_order_id: int,
    new_stop: Decimal,
    qty: Decimal,
    rule_name: str,
    now_ts: int,
) -> int | None:
    """Roll the protective bracket's stop to `new_stop` -- the GENERAL, single-roll entry point.

    `roll_to_break_even` and `trail_stop_atr` are the two named special cases (a level derived
    from the entry, a level derived from an ATR multiple), and each performs its own full
    cancel-and-replace. A rule carrying BOTH exit knobs can win on both in one cycle, and
    calling the two named primitives back-to-back would walk #519's cancel-before-place window
    TWICE against the same position for no benefit. The caller that faces that case --
    `agent.run_once`'s live stop-management step (#502) -- therefore computes ONE ratcheted
    level (`strategy.exit_policy.next_stop`, the max over the arms, the same function the
    sim/backtest engines apply) and hands it here, so exactly one replacement is placed.

    Every `_roll_stop` guarantee applies unchanged: refusal on widening, refusal at/above the
    target, the crash ledger before the venue is touched, cancel before place, and the
    tranche-bracket repoint on success. `None` means the existing bracket stays in force.
    """
    return _roll_stop(
        broker, repo, config, product_id, old_stop_order_id, new_stop, qty, rule_name, now_ts
    )


def roll_to_break_even(
    broker: Any,
    repo: Repository,
    config: Config,
    product_id: str,
    old_stop_order_id: int,
    entry_price: Decimal,
    qty: Decimal,
    rule_name: str,
    now_ts: int,
) -> int | None:
    """Roll the protective stop to break-even (the position's entry price), typically once a
    favorable move has covered enough ground to de-risk the trade. `None` if the roll would
    widen the existing stop (see `_roll_stop`)."""
    return _roll_stop(
        broker, repo, config, product_id, old_stop_order_id, entry_price, qty, rule_name, now_ts
    )


def trail_stop_atr(
    broker: Any,
    repo: Repository,
    config: Config,
    product_id: str,
    old_stop_order_id: int,
    current_price: Decimal,
    atr: Decimal,
    qty: Decimal,
    rule_name: str,
    now_ts: int,
    multiplier: Decimal = Decimal("1.5"),
) -> int | None:
    """Trail the protective stop `multiplier * atr` behind `current_price`. `None` if the
    computed trail level would widen the existing stop (see `_roll_stop`) -- naturally
    one-directional, so a temporary price dip never loosens a stop that already ratcheted up.
    """
    new_stop = current_price - (atr * multiplier)
    return _roll_stop(
        broker, repo, config, product_id, old_stop_order_id, new_stop, qty, rule_name, now_ts
    )
